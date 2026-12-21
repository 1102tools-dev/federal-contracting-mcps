"""Load keyless SAM public entities/exclusions into their own D1 database.

Complete source validation and exact SQL cost rehearsal happen locally before
remote incremental writes. Bounded record transactions preserve registration
identity and update only changed rows and memberships. An unfinished generation
is hidden until resumed and verified. Never targets the opportunities database.
The historical full-copy loader remains available for local safety fixtures only.

Run only one loader per database (the Actions workflow enforces this). After a
hard runner termination, orphan stage tables can remain. With no loader active,
inspect sqlite_master and remove only verified leftover staging tables.
Never delete stable tables or *_previous without inspecting their generation.
Every reload refuses leftover controlled stage/previous tables before any write.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

ROOT = Path(__file__).resolve().parents[1]
WORKER_DIR = ROOT / 'deploy/sam-gov'
MIN_KEEP_RATIO = 0.6
MIN_ROWS = {'entities': 100000, 'exclusions': 10000}
MAX_DATABASE_BYTES = 10_000_000_000
CHUNK_BYTES = 8_000_000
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


CLOUDFLARE_RETRY_ATTEMPTS = 9
CLOUDFLARE_MAX_RETRY_AFTER = 300


def cloudflare_json(request, *, timeout=120, retry_transient=False, attempts=CLOUDFLARE_RETRY_ATTEMPTS, sleep=time.sleep):
    """Fetch JSON from Cloudflare's API with backoff on HTTP 429 (and 5xx/network errors on reads)."""
    retryable_codes = (429, 500, 502, 503, 504) if retry_transient else (429,)
    for attempt in range(attempts):
        last = attempt == attempts - 1
        wait = min(60, 2 ** (attempt + 1))
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code not in retryable_codes or last:
                raise
            retry_after = (error.headers or {}).get('Retry-After', '').strip()
            if retry_after:
                try:
                    wait = max(wait, min(int(float(retry_after)), CLOUDFLARE_MAX_RETRY_AFTER))
                except ValueError:
                    pass
            error.close()
            print(f'Cloudflare API HTTP {error.code}; retrying in {wait}s (attempt {attempt + 1}/{attempts})',
                  file=sys.stderr, flush=True)
        except (urllib.error.URLError, TimeoutError) as error:
            if not retry_transient or last:
                raise
            print(f'Cloudflare API transient error ({error}); retrying in {wait}s (attempt {attempt + 1}/{attempts})',
                  file=sys.stderr, flush=True)
        sleep(wait)
    raise AssertionError('unreachable')


class D1:
    def __init__(self, target, database):
        if 'opportunit' in database.lower() or database == '8875076f-cbb2-4ce8-9ea1-b152323fbbb0':
            raise ValueError('Refusing to target opportunities database')
        self.target, self.database = target, database

    def run(self, *args):
        result = subprocess.run(['npx','--no-install','wrangler','d1','execute',self.database,f'--{self.target}','--yes',*args],cwd=WORKER_DIR,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        if result.returncode:
            # Keep CLI output to one readable error; raw imports can contain data.
            diagnostic = subprocess.CalledProcessError(result.returncode,result.args,output=result.stdout,stderr=result.stderr)
            output = re.sub(r'\x1b\[[0-9;]*m','',result.stderr+'\n'+result.stdout)
            match = re.search(r'\[ERROR\][ \t]*([^\n]*)',output)
            detail = match[1].strip() if match else ''
            if match and not detail:
                tail = output[match.end():].lstrip('\n ')
                detail = tail.split('\n',1)[0].strip() if tail else ''
            # Never echo SQL, request payloads, stack traces, or auth headers.
            if re.search(r'\b(?:INSERT|UPDATE|DELETE|SELECT|CREATE|ALTER|DROP|Authorization|Bearer)\b|https?://|[{}]|Logs were written|^at ',detail,re.I):
                detail = ''
            code = re.search(r'\[code:\s*\d+\]',output)
            detail = detail[:300] or 'Cloudflare provided no readable error detail'
            if code and code[0] not in detail:
                detail += ' '+code[0]
            raise RuntimeError(f'D1 execute failed (exit {result.returncode}): {detail}') from diagnostic
        return result.stdout

    def query(self, sql):
        if self.target=='remote':
            return self.api({'sql':sql}, retry_transient=True)[0]['results']
        output = json.loads(self.run('--json','--command',sql))
        return output[0]['results']

    def execute_file(self, statements):
        with tempfile.NamedTemporaryFile('w',suffix='.sql',encoding='utf-8') as output:
            output.write('\n'.join(statements)); output.flush()
            self.run('--file',output.name)

    def identifier(self):
        config = (WORKER_DIR / 'wrangler.jsonc').read_text()
        clean = re.sub(r'^\s*//[^\n]*', '', config, flags=re.M)
        try:
            bindings = json.loads(clean)['d1_databases']
            return next(b['database_id'] for b in bindings if b.get('database_name') == self.database or b.get('binding') == self.database)
        except (ValueError,KeyError,StopIteration):
            if re.fullmatch(r'[0-9a-f-]{36}',self.database):
                return self.database
            raise ValueError('Database UUID unavailable; use --database UUID')

    def api(self, payload=None, *, retry_transient=False):
        account = os.environ.get('CLOUDFLARE_ACCOUNT_ID') or '846d3e41e48446abcd3570c0959f9fb5'
        token = os.environ['CLOUDFLARE_API_TOKEN']
        url = f'https://api.cloudflare.com/client/v4/accounts/{account}/d1/database/{self.identifier()}' + ('/query' if payload is not None else '')
        request = urllib.request.Request(url, data=json.dumps(payload).encode() if payload is not None else None,
            headers={'Authorization':f'Bearer {token}','Content-Type':'application/json'})
        result = cloudflare_json(request, timeout=120, retry_transient=retry_transient)
        if not result.get('success'):
            raise RuntimeError('D1 API rejected request: ' + json.dumps(result.get('errors',[])))
        return result['result']

    def size(self):
        if self.target == 'local':
            return self.query('PRAGMA page_count')[0]['page_count'] * self.query('PRAGMA page_size')[0]['page_size']
        return int(self.api(retry_transient=True)['file_size'])

    def atomic(self, statements):
        """One D1 query batch: verified rollback including table renames."""
        if self.target == 'local':
            self.execute_file(statements)
            return
        result = self.api({'sql':'\n'.join(statements)})
        if any(not r.get('success',True) for r in result):
            raise RuntimeError('Atomic promotion rejected')
        return result


def stage_statements(local_path, kind, suffix):
    db = sqlite3.connect(local_path)
    try:
        tables = [kind] + (['entity_naics','entity_business_types','entity_sba_certs','entity_naics_sorted'] if kind == 'entities' else [])
        for table in tables:
            prefix = f'INSERT INTO {table}{suffix} VALUES '
            values, size = [], len(prefix)
            for row in db.execute(f'SELECT * FROM {table}'):
                value = '(' + ','.join(quote(v) for v in row) + ')'
                length = len(value.encode()) + 1
                if values and size + length >= MAX_STATEMENT_BYTES - 1000:
                    yield prefix + ','.join(values) + ';'
                    values, size = [], len(prefix)
                values.append(value); size += length
            if values:
                yield prefix + ','.join(values) + ';'
    finally:
        db.close()


def chunks(statements):
    batch, size = [], 0
    for statement in statements:
        length = len(statement.encode()) + 1
        if length > MAX_STATEMENT_BYTES:
            raise ValueError('Statement exceeds D1 limit')
        if batch and size + length > CHUNK_BYTES:
            yield batch
            batch, size = [], 0
        batch.append(statement); size += length
    if batch:
        yield batch


QUARANTINE_SQL = '''CREATE TABLE IF NOT EXISTS entity_quarantine (
uei TEXT NOT NULL, cage_code TEXT NOT NULL, legal_business_name TEXT NOT NULL, reason TEXT NOT NULL,
PRIMARY KEY(uei,cage_code));'''


def quarantine_sql(rows):
    """Replace the list of companies whose source rows this generation skipped."""
    unique = {(r['uei'], r['cage_code']): r for r in rows}
    return ['DELETE FROM entity_quarantine;'] + [
        f"INSERT INTO entity_quarantine VALUES ({quote(r['uei'])},{quote(r['cage_code'])},{quote(r['legal_business_name'])},{quote(r['reason'])});"
        for r in unique.values()]


def promotion_sql(kind, suffix, status, quarantined=()):
    tables = [kind] + (['entity_naics','entity_business_types','entity_sba_certs','entity_naics_sorted'] if kind == 'entities' else [])
    statements = []
    for table in tables:
        statements += [f'ALTER TABLE {table} RENAME TO {table}_previous;', f'ALTER TABLE {table}{suffix} RENAME TO {table};']
    fields = list(status)
    statements.append(f'INSERT OR REPLACE INTO extract_status ({",".join(fields)}) VALUES ({",".join(quote(status[k]) for k in fields)});')
    if kind == 'entities':
        statements += [QUARANTINE_SQL] + quarantine_sql(quarantined)
    statements.extend(f'DROP TABLE {table}_previous;' for table in tables)
    return statements


def ensure_audit_columns(db):
    columns = {row['name'] for row in db.query('PRAGMA table_info(extract_status)')}
    additions = [f'ALTER TABLE extract_status ADD COLUMN {key} INTEGER NOT NULL DEFAULT 0;' for key in ['source_rows','rejected_rows','opted_out_rows','duplicate_rows'] if key not in columns]
    if additions:
        db.execute_file(additions)


def file_sha256(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source,'sha256').hexdigest()


def refuse_leftovers(db):
    pattern = re.compile(r'^(?:entities|entity_naics|entity_business_types|entity_sba_certs|entity_naics_sorted|exclusions)_(?:stage_[0-9a-f]{12}|previous(?:_[0-9a-f]{12})?)$')
    names = sorted(row['name'] for row in db.query("SELECT name FROM sqlite_master WHERE type='table'") if pattern.fullmatch(row['name']))
    if names:
        raise ValueError('Reload refused: leftover tables require inspected cleanup: ' + ', '.join(names))


def load(db, kind, path, metadata, allow_small=False, prepared=None):
    if getattr(db,'target',None)=='remote' and kind=='exclusions' and not zipfile.is_zipfile(path):
        raise ValueError('Remote exclusions require intact source ZIP')
    if getattr(db,'target',None)=='remote':
        raise ValueError('Full-copy remote reloads are disabled; use incremental public loader')
    refuse_leftovers(db)
    start = time.monotonic()
    if getattr(db,'target',None) == 'remote' and kind == 'exclusions' and not zipfile.is_zipfile(path):
        raise ValueError('Remote exclusions require intact source ZIP; standalone CSV has no full-file count trailer')
    with tempfile.TemporaryDirectory(prefix='sam-public-') as directory:
        local_path = Path(directory) / 'prepared.sqlite'
        audit = {}
        if prepared is None:
            count, size = prepare(kind,path,local_path,audit)
        else:
            # Internal reuse of a completed full-file validation checkpoint.
            # Still verify the source bytes, schema and SQLite integrity before D1 writes.
            cached = Path(prepared['path'])
            if prepared.get('parser_sha256') != file_sha256(ROOT / 'scripts' / ('sam_entity_extract.py' if kind == 'entities' else 'sam_exclusion_extract.py')):
                raise ValueError('Prepared checkpoint parser changed')
            if file_sha256(path) != prepared['sha256']:
                raise ValueError('Prepared checkpoint source SHA mismatch')
            connection = sqlite3.connect(cached)
            try:
                fields = ENTITY_FIELDS if kind == 'entities' else EXCLUSION_FIELDS
                if [r[1] for r in connection.execute(f'PRAGMA table_info({kind})')] != fields:
                    raise ValueError('Prepared checkpoint schema mismatch')
                if connection.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('Prepared checkpoint SQLite integrity failure')
                count = connection.execute(f'SELECT COUNT(*) FROM {kind}').fetchone()[0]
                if count != prepared['count']:
                    raise ValueError('Prepared checkpoint row count mismatch')
            finally:
                connection.close()
            size = cached.stat().st_size
            audit.update(prepared['audit'])
            start -= prepared.get('prepare_seconds',0)
            local_path = cached
        child_counts = {}
        if kind == 'entities':
            connection = sqlite3.connect(local_path)
            try:
                child_counts = {table:connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] for table in ['entity_naics','entity_business_types','entity_sba_certs','entity_naics_sorted']}
            finally:
                connection.close()
        db.execute_file([STATUS_SQL] + [s.replace('CREATE TABLE ', 'CREATE TABLE IF NOT EXISTS ') for s in table_sql(kind) if not s.startswith('CREATE INDEX')])
        ensure_audit_columns(db)
        current = db.query(f'SELECT COUNT(*) AS n FROM {kind}')[0]['n']
        validate_count(kind,count,current,allow_small)
        existing_bytes = db.size()
        if existing_bytes + size > MAX_DATABASE_BYTES * .9:
            raise ValueError('Insufficient D1 capacity for live plus staged copy')
        suffix = '_stage_' + uuid.uuid4().hex[:12]
        tables = [kind] + (['entity_naics','entity_business_types','entity_sba_certs','entity_naics_sorted'] if kind == 'entities' else [])
        phase = 'creating empty staging tables'
        try:
            stage_schema = table_sql(kind,suffix)
            db.execute_file([s for s in stage_schema if not s.startswith('CREATE INDEX')])
            indexes = [s for s in stage_schema if s.startswith('CREATE INDEX')]
            for index,statement in enumerate(indexes,1):
                # Create indexes on empty staging tables, before indexed uploads.
                phase = f'creating empty-stage index {index}/{len(indexes)}: {statement}'
                print(f'{kind}: {phase}',file=sys.stderr,flush=True)
                db.execute_file([statement])
            for index,batch in enumerate(chunks(stage_statements(local_path,kind,suffix)),1):
                phase = f'uploading indexed chunk {index}'
                print(f'{kind}: importing indexed chunk {index} ({sum(len(s.encode()) for s in batch)} bytes)', file=sys.stderr,flush=True)
                db.execute_file(batch)
            phase = 'checking staged row counts'
            staged_count = db.query(f'SELECT COUNT(*) AS n FROM {kind}{suffix}')[0]['n']
            if staged_count != count:
                raise ValueError('Staged count differs from validated count')
            for table,expected in child_counts.items():
                actual = db.query(f'SELECT COUNT(*) AS n FROM {table}{suffix}')[0]['n']
                if actual != expected:
                    raise ValueError(f'{table} staged count {actual} differs from validated {expected}')
            # Observe D1 while the complete old and staged copies coexist.
            # These diagnostics are output-only, not extract_status columns.
            peak_bytes = db.size()
            status = dict(kind=kind,**metadata,loaded_at=dt.datetime.now(dt.timezone.utc).isoformat(),row_count=count,sha256=file_sha256(path),database_bytes=size,load_seconds=round(time.monotonic()-start,3))
            status.update(source_rows=int(audit.get('source_rows',count)), rejected_rows=int(audit.get('rejected_rows',0)), opted_out_rows=int(audit.get('opted_out_rows',0)),duplicate_rows=int(audit.get('duplicate_rows',0)))
            phase = 'atomic promotion'
            db.atomic(promotion_sql(kind,suffix,status,audit.get('quarantined',())))
        except BaseException as failure:
            failure.add_note(f'{kind}: failed while {phase}')
            committed = False
            if phase == 'atomic promotion':
                try:
                    observed = db.query(f"SELECT loaded_at,sha256,row_count FROM extract_status WHERE kind={quote(kind)}")
                    stable_indexes = db.query("SELECT name,tbl_name FROM sqlite_master WHERE type='index'")
                    committed = bool(observed and all(observed[0][key]==status[key] for key in ['loaded_at','sha256','row_count']) and sum(row['name'].endswith(suffix) and row['tbl_name'] in tables for row in stable_indexes)==len(indexes))
                except Exception:
                    pass
                if committed:
                    status['promotion_warning'] = 'Promotion committed, confirmed by source metadata and stable index generation despite lost acknowledgement'
                else:
                    failure.add_note('Promotion outcome may be unknown after a transport failure; inspect stable source metadata before retrying')
            if not committed:
                try:
                    db.execute_file([f'DROP TABLE IF EXISTS {table}{suffix};' for table in tables])
                except Exception:
                    failure.add_note('Stage cleanup also failed; the next reload will refuse leftover tables')
                raise
        status['promoted'] = True
        status['load_seconds'] = round(time.monotonic()-start,3)
        measured_final_size = False
        try:
            status['database_bytes'] = db.size()
            measured_final_size = True
            status['load_seconds'] = round(time.monotonic()-start,3)
            db.atomic([f"UPDATE extract_status SET database_bytes={status['database_bytes']}, load_seconds={status['load_seconds']} WHERE kind={quote(kind)};"])
        except Exception as diagnostic_failure:
            # Promotion already committed. Do not misreport a successful swap as
            # a failed reload or run stage cleanup because a metric query failed.
            status['diagnostics_warning'] = readable_error(diagnostic_failure)
            if not measured_final_size:
                status['database_bytes'] = None
        status.update(existing_database_bytes=existing_bytes, prepared_database_bytes=size,
                      peak_database_bytes=peak_bytes, database_limit_bytes=MAX_DATABASE_BYTES,
                      peak_headroom_bytes=MAX_DATABASE_BYTES-peak_bytes,
                      peak_headroom_percent=round(100*(MAX_DATABASE_BYTES-peak_bytes)/MAX_DATABASE_BYTES,3))
        return status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    targets = parser.add_mutually_exclusive_group(required=True)
    targets.add_argument('--remote',dest='target',action='store_const',const='remote')
    targets.add_argument('--local',dest='target',action='store_const',const='local')
    parser.add_argument('--database',default='sam-gov-entities')
    parser.add_argument('--kind',choices=['entities','exclusions','all'],default='all')
    parser.add_argument('--file',type=Path)
    parser.add_argument('--file-date')
    parser.add_argument('--file-name')
    parser.add_argument('--allow-small',action='store_true')
    parser.add_argument('--force',action='store_true')
    parser.add_argument('--cost-report-directory',type=Path)
    parser.add_argument('--local-production-snapshot',type=Path)
    args = parser.parse_args(argv)
    if args.allow_small and args.target != 'local':
        parser.error('--allow-small is restricted to local fixtures')
    if args.file and (args.kind == 'all' or not args.file_date):
        parser.error('--file requires one --kind and --file-date')
    if args.target == 'remote' and args.file and not re.fullmatch(PATTERNS[args.kind],args.file_name or args.file.name,re.I):
        parser.error('Remote local-file loads require the expected public ZIP filename (use --file-name for extracted entities)')
    db = D1(args.target,args.database)
    refuse_leftovers(db)
    output = [];oracle=None
    snapshot_directory=tempfile.TemporaryDirectory(prefix='sam-production-snapshot-')
    try:
        for kind in ['entities','exclusions'] if args.kind == 'all' else [args.kind]:
            metadata = {'file_name':args.file_name or args.file.name,'file_date':args.file_date,'source_url': BASE + 'download/' + urllib.parse.quote(DOMAINS[kind],safe='/') + '/' + urllib.parse.quote(args.file_name or args.file.name) + '?privacy=Public'} if args.file else newest(kind)
            current = db.query(f"SELECT file_name,file_date FROM extract_status WHERE kind={quote(kind)}")
            if not args.force and current and (metadata['file_date'],metadata['file_name']) <= (current[0]['file_date'],current[0]['file_name']):
                output.append({'kind':kind,'skipped':'source unchanged','file_name':metadata['file_name']}); continue
            with tempfile.TemporaryDirectory(prefix='sam-download-') as directory:
                path = args.file or Path(directory) / metadata['file_name']
                if not args.file:
                    download(metadata,path)
                from sam_public_incremental import incremental_load
                if args.target=='remote' and oracle is None:
                    from sam_public_cost_oracle import CostOracle,export_snapshot
                    report=args.cost_report_directory or Path.home()/'.cache'/'1102tools'/'sam-public-cost'/(dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S')+'-'+os.urandom(6).hex())
                    snapshot=args.local_production_snapshot or export_snapshot(db,Path(snapshot_directory.name)/'production.sqlite')
                    oracle=CostOracle(snapshot,report)
                output.append(incremental_load(db,kind,path,metadata,args.allow_small,oracle=oracle))
    finally:
        if oracle:oracle.close()
        snapshot_directory.cleanup()
    print(json.dumps(output,indent=2))


def readable_error(failure):
    message = '; '.join([str(failure),*getattr(failure,'__notes__',[])])
    for secret in [os.environ.get('CLOUDFLARE_API_TOKEN'),os.environ.get('CLOUDFLARE_D1_TOKEN')]:
        if secret:
            message = message.replace(secret,'[redacted]')
    message = re.sub(r'\x1b\[[0-9;]*m','',message)
    return 'SAM public load failed: ' + ' '.join(message.split())[:1500]


if __name__ == '__main__':
    try:
        main()
    except Exception as failure:
        print(readable_error(failure),file=sys.stderr)
        sys.exit(1)
