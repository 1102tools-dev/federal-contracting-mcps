"""Read SAM.gov's keyless public entity and exclusion files into SQLite.

Finds the newest public file (newest), downloads and checks it (download, validate_zip), and parses it into a
local SQLite database with the hosted schema (prepare, validate_count). The origin server's entity and exclusion
copy is built with these (deploy/origin/sam-entities/sync.py). The old loader that pushed these files into
Cloudflare D1 is retired (December 2026).
"""
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
WORKER_DIR = ROOT / 'deploy/sam-gov'
MIN_KEEP_RATIO = 0.6
MIN_ROWS = {'entities': 100000, 'exclusions': 10000}
# A normalized row past this is refused (it was D1's SQL statement limit; the origin copy keeps the same rows).
MAX_STATEMENT_BYTES = 90_000
BASE = 'https://sam.gov/api/prod/fileextractservices/v1/api/'
DOMAINS = {'entities': 'Entity Registration/Public V2', 'exclusions': 'Exclusions/Public V2'}
PATTERNS = {'entities': r'SAM_PUBLIC_UTF-8_MONTHLY_V2_\d{8}\.ZIP',
            'exclusions': r'SAM_Exclusions_Public_Extract_V2_\d{5}\.ZIP'}
ENTITY_FIELDS = 'entity_id uei cage_code legal_business_name dba_name registration_status purpose_of_registration registration_date activation_date expiration_date last_update_date uei_status exclusion_status_flag public_display_flag address_line_1 address_line_2 city state zip_code country primary_naics entity_structure entity_url naics_codes_json business_type_codes_json sba_business_type_codes_json record_json'.split()
EXCLUSION_FIELDS = 'exclusion_id uei cage_code name first_name middle_name last_name suffix classification exclusion_type exclusion_program excluding_agency_code excluding_agency_name record_status activation_date termination_date creation_date last_update_date address_line_1 address_line_2 city state zip_code country description record_json'.split()


def sba_exit_dates(record_json):
    """Return {sba_code: max valid YYYY-MM-DD certificationExitDate} matching entity-tools.ts."""
    if not record_json:
        return {}
    data = json.loads(record_json) if isinstance(record_json, str) else record_json
    items = (((data or {}).get('coreData') or {}).get('businessTypes') or {}).get('sbaBusinessTypeList') or []
    best = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        code = item.get('sbaBusinessTypeCode')
        if not code:
            continue
        raw = str(item.get('certificationExitDate') or '')[:10]
        if len(raw) == 10 and re.fullmatch(r'\d{4}-\d{2}-\d{2}', raw):
            try:
                dt.date.fromisoformat(raw)
            except ValueError:
                continue
            if raw > best.get(code, ''):
                best[code] = raw
    return best


def table_sql(kind, suffix=''):
    if kind == 'entities':
        columns = ', '.join(f'{f} TEXT' + (' PRIMARY KEY NOT NULL' if f == 'entity_id' else '') for f in ENTITY_FIELDS)
        sql = [f'CREATE TABLE entities{suffix} ({columns});',
               f'CREATE TABLE entity_naics{suffix} (entity_id TEXT NOT NULL, code TEXT NOT NULL, PRIMARY KEY(entity_id,code));',
               f"CREATE TABLE entity_business_types{suffix} (entity_id TEXT NOT NULL, code TEXT NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('business','sba')), PRIMARY KEY(entity_id,code,kind));",
               f"CREATE TABLE entity_sba_certs{suffix} (code TEXT NOT NULL, registration_status TEXT NOT NULL, exit_date TEXT NOT NULL DEFAULT '', legal_business_name TEXT NOT NULL, uei TEXT NOT NULL, entity_id TEXT NOT NULL, state TEXT, PRIMARY KEY(code, registration_status, legal_business_name COLLATE NOCASE, uei, entity_id)) WITHOUT ROWID;",
               f'CREATE TABLE entity_naics_sorted{suffix} (code TEXT NOT NULL, registration_status TEXT NOT NULL, legal_business_name TEXT NOT NULL, uei TEXT NOT NULL, entity_id TEXT NOT NULL, state TEXT, PRIMARY KEY(code, registration_status, legal_business_name COLLATE NOCASE, uei, entity_id)) WITHOUT ROWID;',
               f'CREATE INDEX entities_0{suffix} ON entities{suffix} (uei);',
               f'CREATE INDEX entities_1{suffix} ON entities{suffix} (cage_code);',
               f'CREATE INDEX entities_4{suffix} ON entities{suffix} (primary_naics);',
               f'CREATE INDEX entities_7{suffix} ON entity_naics{suffix} (code, entity_id);',
               f'CREATE INDEX entities_8{suffix} ON entity_business_types{suffix} (kind, code, entity_id);',
               f"CREATE INDEX entities_dba_name{suffix} ON entities{suffix} (dba_name, registration_status, entity_id) WHERE dba_name IS NOT NULL AND dba_name<>'';",
               f'CREATE INDEX entities_status_name{suffix} ON entities{suffix} (registration_status, legal_business_name COLLATE NOCASE, uei, entity_id);',
               f'CREATE INDEX entities_state_status_name{suffix} ON entities{suffix} (state, registration_status, legal_business_name COLLATE NOCASE, uei, entity_id);',
               f'CREATE INDEX entities_state_naics{suffix} ON entities{suffix} (state, primary_naics, registration_status, legal_business_name COLLATE NOCASE, uei, entity_id);',
               f'CREATE INDEX entities_purpose_status{suffix} ON entities{suffix} (purpose_of_registration, registration_status, legal_business_name COLLATE NOCASE, uei, entity_id);']
        return sql
    columns = ', '.join(f'{f} TEXT' + (' PRIMARY KEY NOT NULL' if f == 'exclusion_id' else '') for f in EXCLUSION_FIELDS)
    return [f'CREATE TABLE exclusions{suffix} ({columns});',
            f'CREATE INDEX exclusions_0{suffix} ON exclusions{suffix} (uei);',
            f'CREATE INDEX exclusions_1{suffix} ON exclusions{suffix} (cage_code);',
            f'CREATE INDEX exclusions_2{suffix} ON exclusions{suffix} (name COLLATE NOCASE, exclusion_id);',
            f'CREATE INDEX exclusions_3{suffix} ON exclusions{suffix} (state);',
            f'CREATE INDEX exclusions_program_name{suffix} ON exclusions{suffix} (exclusion_program COLLATE NOCASE, name COLLATE NOCASE, exclusion_id);',
            f'CREATE INDEX exclusions_class_name{suffix} ON exclusions{suffix} (classification COLLATE NOCASE, name COLLATE NOCASE, exclusion_id);',
            f'CREATE INDEX exclusions_agency_name{suffix} ON exclusions{suffix} (excluding_agency_code COLLATE NOCASE, name COLLATE NOCASE, exclusion_id);',
            f'CREATE INDEX exclusions_country_name{suffix} ON exclusions{suffix} (country COLLATE NOCASE, name COLLATE NOCASE, exclusion_id);']


STATUS_SQL = '''CREATE TABLE IF NOT EXISTS extract_status (
kind TEXT PRIMARY KEY, file_name TEXT NOT NULL, file_date TEXT NOT NULL,
source_url TEXT NOT NULL, loaded_at TEXT NOT NULL, row_count INTEGER NOT NULL,
sha256 TEXT NOT NULL, database_bytes INTEGER NOT NULL, load_seconds REAL NOT NULL,
source_rows INTEGER NOT NULL DEFAULT 0, rejected_rows INTEGER NOT NULL DEFAULT 0, opted_out_rows INTEGER NOT NULL DEFAULT 0, duplicate_rows INTEGER NOT NULL DEFAULT 0);'''


def quote(value):
    if value is None:
        return 'NULL'
    if isinstance(value, (int, float)):
        return str(value)
    if '\x00' in str(value):
        raise ValueError('NUL in normalized source field')
    return "'" + str(value).replace("'", "''") + "'"


def fetch_json(url):
    with urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent':'1102tools-sam-public-loader'}), timeout=120) as response:
        return json.load(response)


def newest(kind):
    url = BASE + 'listfiles?' + urllib.parse.urlencode({'domain':DOMAINS[kind], 'privacy':'Public'})
    payload = fetch_json(url)
    # The fileextract service has returned both bare lists and list envelopes.
    if isinstance(payload, dict):
        payload = payload.get('_embedded', {}).get('customS3ObjectSummaryList') or next((payload[k] for k in ('fileList','files','data') if isinstance(payload.get(k), list)), [])
    candidates = []
    for entry in payload:
        if entry.get('privacy','Public') != 'Public':
            continue
        name = entry.get('displayKey') or entry.get('fileName') or entry.get('name')
        if name and re.fullmatch(PATTERNS[kind], name, re.I):
            modified = str(entry.get('dateModified') or '')
            try:
                date = dt.datetime.fromisoformat(modified.replace('Z','+00:00')).date()
            except ValueError:
                date = dt.datetime.strptime(modified, '%b %d,%Y').date()
            candidates.append((date.isoformat(), name))
    if not candidates:
        raise ValueError(f'No expected public {kind} file in listing')
    modified, name = max(candidates)
    # SAM service dateModified is ISO; normalize rather than assuming host date.
    date = dt.datetime.strptime(re.search(r'(\d{8})\.ZIP$',name,re.I).group(1),'%Y%m%d').date().isoformat() if kind == 'entities' else dt.datetime.strptime('20'+re.search(r'(\d{5})\.ZIP$',name,re.I).group(1),'%Y%j').date().isoformat()
    source = BASE + 'download/' + urllib.parse.quote(DOMAINS[kind], safe='/') + '/' + urllib.parse.quote(name) + '?privacy=Public'
    return {'file_name':name, 'file_date':date, 'source_url':source}


def download(metadata, destination):
    with urllib.request.urlopen(urllib.request.Request(metadata['source_url'], headers={'User-Agent':'1102tools-sam-public-loader'}), timeout=600) as response, destination.open('wb') as output:
        while chunk := response.read(1024 * 1024):
            output.write(chunk)


def validate_zip(path):
    if not zipfile.is_zipfile(path):
        return
    with zipfile.ZipFile(path) as archive:
        if archive.testzip() is not None:
            raise ValueError('ZIP CRC integrity failed')
        for member in archive.infolist():
            if member.filename.startswith('/') or '..' in Path(member.filename).parts or member.flag_bits & 1:
                raise ValueError('Unsafe or encrypted ZIP member')


def validate_count(kind, count, existing, allow_small=False):
    if count == 0 or (count < MIN_ROWS[kind] and not allow_small):
        raise ValueError(f'Only {count} {kind}; refusing to replace data')
    if existing and count < existing * MIN_KEEP_RATIO:
        raise ValueError(f'{count} {kind} below {MIN_KEEP_RATIO} keep ratio of {existing}')


def insert_row(db, kind, source, audit=None):
    """Normalize one parsed source row and insert it with its side-table rows.

    Returns the entity_id (exclusion_id for exclusions), or None for a duplicate
    entity row. Shared by the monthly loader and the origin server's daily updates."""
    row = dict(source)
    if kind == 'entities':
        row['entity_id'] = hashlib.sha256(json.dumps(row,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        if db.execute('SELECT 1 FROM entities WHERE entity_id=?',(row['entity_id'],)).fetchone():
            if audit is not None:
                audit['duplicate_rows'] = audit.get('duplicate_rows',0) + 1
            return None
    if isinstance(row.get('record_json'), (dict,list)):
        row['record_json'] = json.dumps(row['record_json'], ensure_ascii=False, separators=(',',':'))
    state=row.get('state') or ''
    if row.get('country')=='USA' and len(state)==2 and state.isascii() and state.isalpha():
        row['state']=state.upper()
    if kind == 'entities':
        for key in ['naics_codes','business_type_codes','sba_business_type_codes']:
            row[key + '_json'] = json.dumps(row.get(key, []), separators=(',',':'))
        reg_status = row.get('registration_status') or ''
        legal_name = row.get('legal_business_name') or ''
        uei_val = row.get('uei') or ''
        state_val = row.get('state')
        for code in set(row.get('naics_codes', [])):
            db.execute('INSERT INTO entity_naics VALUES (?,?)', (row['entity_id'],code))
            db.execute('INSERT INTO entity_naics_sorted VALUES (?,?,?,?,?,?)', (code, reg_status, legal_name, uei_val, row['entity_id'], state_val))
        exits = sba_exit_dates(row.get('record_json'))
        for key, group in [('business_type_codes','business'), ('sba_business_type_codes','sba')]:
            for code in set(row.get(key, [])):
                db.execute('INSERT INTO entity_business_types VALUES (?,?,?)', (row['entity_id'],code,group))
                if group == 'sba':
                    db.execute('INSERT INTO entity_sba_certs VALUES (?,?,?,?,?,?,?)', (code, reg_status, exits.get(code, ''), legal_name, uei_val, row['entity_id'], state_val))
    fields = ENTITY_FIELDS if kind == 'entities' else EXCLUSION_FIELDS
    values = [row.get(f) for f in fields]
    statement = f'INSERT INTO {kind} ({",".join(fields)}) VALUES ({",".join(quote(v) for v in values)});'
    if len(statement.encode()) > MAX_STATEMENT_BYTES:
        raise ValueError('Normalized row exceeds D1 SQL statement limit')
    db.execute(f'INSERT INTO {kind} ({",".join(fields)}) VALUES ({",".join("?" for _ in fields)})', values)
    return row.get('entity_id' if kind == 'entities' else 'exclusion_id')


def prepare(kind, path, local_path, audit=None):
    """Fully parse into bounded-memory SQLite. Duplicate IDs are rejected."""
    validate_zip(path)
    if kind == 'entities':
        from sam_entity_extract import iter_rows
    else:
        from sam_exclusion_extract import iter_rows
    db = sqlite3.connect(local_path)
    try:
        db.executescript('\n'.join(table_sql(kind)))
        count = 0
        iterator = iter_rows(path, audit=audit) if kind == 'entities' else iter_rows(path)
        for source in iterator:
            if insert_row(db, kind, source, audit) is None and kind == 'entities':
                continue
            count += 1
        db.commit()
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Prepared SQLite integrity failure')
        return count, Path(local_path).stat().st_size
    finally:
        db.close()


QUARANTINE_SQL = '''CREATE TABLE IF NOT EXISTS entity_quarantine (
uei TEXT NOT NULL, cage_code TEXT NOT NULL, legal_business_name TEXT NOT NULL, reason TEXT NOT NULL,
PRIMARY KEY(uei,cage_code));'''


def file_sha256(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source,'sha256').hexdigest()
