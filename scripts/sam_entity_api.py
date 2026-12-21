"""SAM.gov Entity Management API (v4) extracts for the origin server's daily entity updates.

SAM.gov publishes no daily PUBLIC entity extract file (only monthly; the daily
entity files are FOUO/Sensitive). The Entity Management API's asynchronous JSON
extract (format=JSON) returns public records only, up to 1,000,000 per request,
filtered by updateDate or registrationStatus. One extract costs one request to
ask for it, one per readiness check, and one to download.

Only the loader uses the API key; the hosted tools never call SAM.gov. The key is
never logged or put in an exception message.
"""
from __future__ import annotations

import datetime as dt
import gzip
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

API = 'https://api.sam.gov/entity-information/v4/entities'
DOWNLOAD = 'https://api.sam.gov/entity-information/v4/download-entities'
SECTIONS = 'entityRegistration,coreData,assertions'
MAX_EXTRACT_RECORDS = 1_000_000
# The attachments job stops at 50 remaining; stop well before it.
QUOTA_RESERVE = 150
USER_AGENT = '1102tools-sam-entity-loader'
UEI = re.compile(r'[A-Z0-9]{12}')
DATE = re.compile(r'\d{4}-\d{2}-\d{2}')
COMPACT_DATE = re.compile(r'\d{8}')


class ExtractError(RuntimeError):
    """An extract could not be requested, finished or read. Never carries the key."""


class ExtractNotReady(ExtractError):
    """SAM.gov is still writing the extract: a download poll answered HTTP 400 with errorCode FSP."""


class BadRecord:
    """One record of an extract that is not a readable entity: complete (its braces close) but not valid
    JSON, or not an object. iter_extract yields it in place of the record so one bad record is skipped and
    counted, not the end of the whole extract. uei and name are what could be read from its raw text."""

    def __init__(self, reason, raw=''):
        self.reason = reason
        found = re.search(r'"ueiSAM"\s*:\s*"([^"\\]{1,40})"', raw)
        self.uei = found.group(1).strip() if found else ''
        found = re.search(r'"legalBusinessName"\s*:\s*"([^"\\]{1,200})"', raw)
        self.name = found.group(1).strip() if found else ''
        found = re.search(r'"cageCode"\s*:\s*"([^"\\]{1,10})"', raw)
        self.cage_code = found.group(1).strip() if found else ''


def _record_end(text, pos):
    """Index just past the object starting at text[pos] ('{'), or None if it does not close within text."""
    depth, in_string, escaped = 0, False, False
    for i in range(pos, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == '\\':
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in '{[':
            depth += 1
        elif ch in '}]':
            depth -= 1
            if depth == 0:
                return i + 1
    return None


def _date(value):
    """ISO date from SAM.gov's entity API. The full active extract mixes YYYY-MM-DD and YYYYMMDD (seen 2026-12-21:
    '20240226'). One unreadable date blanks that field; it must not abort an 830,000-record build."""
    if value in (None, ''):
        return None
    text = str(value).strip()
    if COMPACT_DATE.fullmatch(text[:8]) and (len(text) == 8 or not text[8].isdigit()):
        text = f'{text[:4]}-{text[4:6]}-{text[6:8]}'
    text = text[:10]
    if not DATE.fullmatch(text):
        return None
    try:
        dt.date.fromisoformat(text)
    except ValueError:
        return None
    return text


def _text(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def api_row(entity):
    """One API entity -> the row shape sam_entity_extract.parse_row returns, or None when hidden.

    record_json keeps the monthly loader's keys (so answers keep their shape) and adds
    what the monthly file gets wrong or lacks: SAM.gov's own registrationDate (the
    monthly file's is the latest submission), certificationEntryDate, and the API's
    current business types, SBA certifications and exclusion flag."""
    registration = entity.get('entityRegistration') or {}
    core = entity.get('coreData') or {}
    goods = (entity.get('assertions') or {}).get('goodsAndServices') or {}
    uei = _text(registration.get('ueiSAM'))
    if not uei or not UEI.fullmatch(uei):
        raise ValueError('Invalid entity API UEI')
    if str(registration.get('publicDisplayFlag') or '').upper() == 'N':
        return None
    address = core.get('physicalAddress') or {}
    business = [c for c in (_text(b.get('businessTypeCode')) for b in (core.get('businessTypes') or {}).get('businessTypeList') or [] if isinstance(b, dict)) if c]
    sba_items = []
    for item in (core.get('businessTypes') or {}).get('sbaBusinessTypeList') or []:
        code = _text((item or {}).get('sbaBusinessTypeCode'))
        if not code:
            continue
        entry = {'sbaBusinessTypeCode': code}
        for key in ('certificationEntryDate', 'certificationExitDate'):
            if (value := _date(item.get(key))):
                entry[key] = value
        sba_items.append(entry)
    naics = []
    for item in goods.get('naicsList') or []:
        code = _text((item or {}).get('naicsCode'))
        if not code:
            continue
        entry = {'naicsCode': code}
        if item.get('sbaSmallBusiness') in ('Y', 'N'):
            entry['sbaSmallBusiness'] = item['sbaSmallBusiness']
        # The API gives the number of size-standard exceptions ("1".."4"), not the extract's "E".
        if _text(item.get('naicsException')):
            entry['naicsException'] = _text(item.get('naicsException'))
        naics.append(entry)
    flag = str(registration.get('exclusionStatusFlag') or 'N').upper()[:1]
    row = {
        'uei': uei, 'cage_code': _text(registration.get('cageCode')),
        'legal_business_name': _text(registration.get('legalBusinessName')),
        'dba_name': _text(registration.get('dbaName')),
        'purpose_of_registration': _text(registration.get('purposeOfRegistrationCode')),
        'address_line_1': _text(address.get('addressLine1')), 'address_line_2': _text(address.get('addressLine2')),
        'city': _text(address.get('city')), 'state': _text(address.get('stateOrProvinceCode')),
        'zip_code': _text(address.get('zipCode')), 'country': _text(address.get('countryCode')),
        'primary_naics': _text(goods.get('primaryNaics')),
        'entity_structure': _text((core.get('generalInformation') or {}).get('entityStructureCode')),
        'entity_url': _text((core.get('entityInformation') or {}).get('entityURL')),
        'registration_date': _date(registration.get('registrationDate')),
        'expiration_date': _date(registration.get('registrationExpirationDate')),
        'last_update_date': _date(registration.get('lastUpdateDate')),
        'activation_date': _date(registration.get('activationDate')),
        'registration_status': _text(registration.get('registrationStatus')),
        'uei_status': _text(registration.get('ueiStatus')),
        'exclusion_status_flag': 'Y' if flag in ('Y', 'D') else 'N',
        'public_display_flag': 'Y',
        'naics_codes': [n['naicsCode'] for n in naics],
        'business_type_codes': business,
        'sba_business_type_codes': [s['sbaBusinessTypeCode'] for s in sba_items],
    }
    entity_registration = {
        'ueiSAM': row['uei'], 'cageCode': row['cage_code'], 'legalBusinessName': row['legal_business_name'],
        'dbaName': row['dba_name'], 'registrationStatus': row['registration_status'],
        'purposeOfRegistrationCode': row['purpose_of_registration'], 'registrationDate': row['registration_date'],
        'activationDate': row['activation_date'], 'registrationExpirationDate': row['expiration_date'],
        'lastUpdateDate': row['last_update_date'], 'ueiStatus': row['uei_status'],
        'publicDisplayFlag': 'Y', 'exclusionStatusFlag': row['exclusion_status_flag'],
    }
    row['record_json'] = {
        'entityRegistration': entity_registration,
        'coreData': {
            'physicalAddress': {'addressLine1': row['address_line_1'], 'addressLine2': row['address_line_2'],
                'city': row['city'], 'stateOrProvinceCode': row['state'], 'zipCode': row['zip_code'],
                'zipCodePlus4': _text(address.get('zipCodePlus4')), 'countryCode': row['country']},
            'businessTypes': {'businessTypeList': [{'businessTypeCode': c} for c in business], 'sbaBusinessTypeList': sba_items},
        },
        'assertions': {'goodsAndServices': {'primaryNaics': row['primary_naics'], 'naicsList': naics}},
        # Not served (the Worker returns only the sections): marks a record SAM.gov's API wrote.
        'source': 'entity_api',
    }
    return row


def iter_extract(stream, chunk_size=1 << 20, max_buffer=64 << 20):
    """Yield each entity of a {"totalRecords": N, "entityData": [...]} extract without loading it whole.

    A record that is complete but unreadable (not valid JSON, or not an object) is yielded as a BadRecord
    and still counts toward totalRecords. Raises unless the array is complete and its length equals
    totalRecords."""
    decoder = json.JSONDecoder()
    buffer, eof = '', False

    def more():
        nonlocal buffer, eof
        chunk = stream.read(chunk_size)
        if not chunk:
            eof = True
            return False
        buffer += chunk
        if len(buffer) > max_buffer:
            raise ExtractError('Entity extract record exceeds the parser buffer')
        return True

    while '"entityData"' not in buffer:
        if not more():
            raise ExtractError('Entity extract has no entityData array')
    head, _, buffer = buffer.partition('"entityData"')
    total = re.search(r'"totalRecords"\s*:\s*(\d+)', head)
    while ':' not in buffer and more():
        pass
    buffer = buffer.split(':', 1)[1].lstrip() if ':' in buffer else buffer
    while not buffer and more():
        buffer = buffer.lstrip()
    if not buffer.startswith('[') and buffer.startswith('null'):
        buffer = '[]' + buffer[4:]
    if not buffer.startswith('['):
        raise ExtractError('Entity extract entityData is not an array')
    pos, count = 1, 0
    while True:
        while True:
            while pos < len(buffer) and buffer[pos] in ' \t\r\n,':
                pos += 1
            if pos < len(buffer) or not more():
                break
        if pos >= len(buffer):
            raise ExtractError('Entity extract ended inside entityData (truncated)')
        if buffer[pos] == ']':
            buffer = buffer[pos + 1:]
            while more():
                pass
            tail = buffer
            break
        try:
            item, end = decoder.raw_decode(buffer, pos)
        except json.JSONDecodeError:
            # A record whose braces close inside the buffer is complete but unreadable: skip just that one.
            end = _record_end(buffer, pos) if buffer[pos] == '{' else None
            if end is None:
                if more():
                    continue
                raise ExtractError('Entity extract ended inside a record (truncated)')
            item = BadRecord('unreadable_record', buffer[pos:end])
        if not isinstance(item, (dict, BadRecord)):
            item = BadRecord('record_not_an_object')
        count += 1
        yield item
        buffer, pos = buffer[end:], 0
    if not total:
        total = re.search(r'"totalRecords"\s*:\s*(\d+)', tail)
    if not total:
        raise ExtractError('Entity extract has no totalRecords')
    if int(total.group(1)) != count:
        raise ExtractError(f'Entity extract count mismatch: totalRecords {total.group(1)}, read {count}')


def open_extract(path):
    """Text stream over a downloaded extract (gzip or plain JSON)."""
    raw = open(path, 'rb')
    magic = raw.read(2)
    raw.seek(0)
    binary = gzip.GzipFile(fileobj=raw) if magic == b'\x1f\x8b' else raw
    return io.TextIOWrapper(binary, encoding='utf-8')


class ExtractClient:
    """Asks for, waits for and downloads Entity Management API extracts, counting every request."""

    def __init__(self, api_key, *, max_requests=60, poll_seconds=60, max_wait_seconds=4 * 3600,
                 opener=None, sleep=time.sleep):
        if not api_key or not api_key.strip():
            raise ExtractError('SAM_API_KEY is not set')
        self._key = api_key.strip()
        self.max_requests, self.poll_seconds, self.max_wait_seconds = max_requests, poll_seconds, max_wait_seconds
        self._open = opener or (lambda request, timeout: urllib.request.urlopen(request, timeout=timeout))
        self._sleep = sleep
        self.requests = 0
        self.remaining = None

    def _redact(self, text):
        return str(text).replace(self._key, '[key]').replace(urllib.parse.quote(self._key), '[key]')

    def _call(self, url, params, timeout=120):
        if self.requests >= self.max_requests:
            raise ExtractError(f'Stopped at this run\'s cap of {self.max_requests} SAM.gov API requests')
        if self.remaining is not None and self.remaining < QUOTA_RESERVE:
            raise ExtractError(f'SAM.gov API quota left ({self.remaining}) is under the reserve of {QUOTA_RESERVE}; stopped')
        self.requests += 1
        query = urllib.parse.urlencode({'api_key': self._key, **params}, safe='[],/')
        request = urllib.request.Request(f'{url}?{query}', headers={'User-Agent': USER_AGENT})
        try:
            response = self._open(request, timeout)
        except urllib.error.HTTPError as error:
            body = ''
            try:
                body = error.read(500).decode('utf-8', 'replace')
            except Exception:
                pass
            self._note_remaining(error.headers)
            error.close()
            # An unfinished extract is answered 400 errorCode "FSP" ("File Processing in Progress").
            kind = ExtractNotReady if error.code == 400 and re.search(r'"errorCode"\s*:\s*"FSP"', body) else ExtractError
            raise kind(self._redact(f'SAM.gov API HTTP {error.code}: {body[:300]}')) from None
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ExtractError(self._redact(f'SAM.gov API request failed: {type(error).__name__}')) from None
        self._note_remaining(response.headers)
        return response

    def _note_remaining(self, headers):
        remaining = headers.get('X-RateLimit-Remaining') if headers else None
        if remaining and str(remaining).isdigit():
            self.remaining = int(remaining)

    def request(self, filters):
        """Ask for an extract; returns its token."""
        response = self._call(API, {**filters, 'format': 'JSON', 'includeSections': SECTIONS})
        with response:
            text = response.read(4096).decode('utf-8', 'replace')
        match = re.search(r'[?&]token=([A-Za-z0-9_-]+)', text)
        if not match:
            raise ExtractError(self._redact('SAM.gov did not return an extract token: ' + text[:200]))
        return match.group(1)

    def download(self, token, destination):
        """Wait until the extract is ready, then save it; returns the path."""
        started = time.monotonic()
        while True:
            try:
                response = self._call(DOWNLOAD, {'token': token}, timeout=900)
            except ExtractNotReady as not_ready:
                note = str(not_ready)
            else:
                with response:
                    first = response.read(2)
                    if first == b'\x1f\x8b' or first[:1] == b'{':
                        with open(destination, 'wb') as output:
                            output.write(first)
                            while chunk := response.read(1 << 20):
                                output.write(chunk)
                        return destination
                    note = (first + response.read(500)).decode('utf-8', 'replace')
            if time.monotonic() - started > self.max_wait_seconds:
                raise ExtractError(self._redact('Extract not ready in time: ' + note[:200]))
            self._sleep(self.poll_seconds)

    def extract(self, filters, destination):
        token = self.request(filters)
        self._sleep(self.poll_seconds)
        return self.download(token, destination)


def api_day(date):
    """YYYY-MM-DD -> the API's MM/DD/YYYY."""
    return dt.date.fromisoformat(date).strftime('%m/%d/%Y')
