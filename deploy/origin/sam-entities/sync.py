#!/usr/bin/env python3
"""Keep the origin server's SAM.gov public entity and exclusion copy current.

SAM.gov's monthly public entity file lags SAM.gov by up to a month (renewals shown
Inactive, registrationDate is the latest submission, business types and SBA
certifications out of date). SAM.gov publishes no daily public entity file, so:

  base     the monthly public entity file and the daily public exclusions file
           (keyless), parsed by the same code that loads D1 (load_sam_public.py),
           then every active registration and every one expired in the last
           EXPIRED_BACKFILL_DAYS replaced by SAM.gov's Entity Management API record
           (two asynchronous extracts). Built into a new file and swapped in only
           when complete, so readers never see half a build.
  daily    a newer exclusions file replaces the exclusions first, in one transaction,
           keyless and apart from the entity updates (a failed entity update, or no
           SAM_API_KEY, never holds the exclusions back); then each finished US
           Eastern day's updated registrations (one extract per day, updateDate=that
           day) replace their rows in place, one short transaction per day. A newer
           monthly file rebuilds the base.

The copy is kept in WAL mode, so readers are never locked out by a write (the daily exclusions swap
rebuilds about 170,000 rows and their name index in one transaction). The query server reads it from a
read-only mount, where SQLite needs the -wal and -shm files to exist already: every connection this
loader opens to write keeps them (SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE) and checkpoints the WAL into the file
before it closes. Do not open the live file read-write with anything else that could delete them (the
sqlite3 shell, a plain Python connection): if it is the last connection open, closing it deletes them and
the query server cannot open the file until the next run of this loader puts them back.

Only this loader uses SAM_API_KEY, and only for entities (from the environment, or the one
SAM_API_KEY line of the env file named by SAM_API_KEY_FILE; never logged). The exclusions
come from the same keyless public file the D1 loader uses, with the same parser, and get
the same trigram name index. The hosted tools read this file through the origin's
read-only query server.

Usage: sync.py --daily | --build-base   (SAM_ENTITIES_DB names the database file)
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
# On the origin server the helper scripts sit beside this one; in the repo they are in scripts/.
for _candidate in (HERE, HERE.parent.parent.parent / 'scripts'):
    if (_candidate / 'load_sam_public.py').exists():
        sys.path.insert(0, str(_candidate))
        break
import load_sam_public as L  # noqa: E402
import sam_entity_api as A  # noqa: E402
from sync_sam_name_index import compact  # noqa: E402

EASTERN = ZoneInfo('America/New_York')
EXPIRED_BACKFILL_DAYS = 190      # the monthly file keeps registrations expired in the last 6 months
MAX_DAYS_PER_RUN = 10            # a longer gap catches up over the next runs
MAX_GAP_DAYS = 45                # past this the daily updates cannot be trusted to cover it: rebuild
MIN_BACKFILL_ACTIVE = 300_000    # SAM.gov has about 830,000 active registrations
BACKFILL_POLL_SECONDS = 300
REBUILD_RETRY_HOURS = 12         # after a failed rebuild, keep updating the current copy this long
# Unreadable API records are skipped and listed in entity_quarantine (reason entity_api_*), unless an
# extract has more than max(QUARANTINE_MIN_ROWS, 1%) of them, capped at QUARANTINE_MAX_ROWS (a day) or
# BACKFILL_QUARANTINE_MAX_ROWS (the 830,000-record backfill): then it is broken and refused whole.
QUARANTINE_PREFIX = 'entity_api_'
QUARANTINE_MAX_SHARE = 0.01
QUARANTINE_MIN_ROWS = 5
QUARANTINE_MAX_ROWS = 50
BACKFILL_QUARANTINE_MAX_ROWS = 1000

# xref: each record's cross-reference ("also") names, so a search finds a record by them (December 2026: "Huawei"
# missed Skycom Tech, listed "also Huawei Technologies"). An index built before it is rebuilt by ensure_schema.
EXCLUSIONS_INDEX_SQL = "CREATE VIRTUAL TABLE IF NOT EXISTS exclusions_name_index USING fts5(name, full_name, short_name, xref, tokenize='trigram', content='', contentless_delete=1, detail='none');"
# Written beside the exclusions' name_index_status row when their index holds the cross-reference names. Without it
# the Worker does not use the index for an exclusion name search and reads the table itself.
XREF_MARKER = 'exclusions_xref'

EXTRA_SQL = [
    L.STATUS_SQL,
    L.QUARANTINE_SQL,
    '''CREATE TABLE IF NOT EXISTS public_refresh_runs (
 kind TEXT PRIMARY KEY, state TEXT NOT NULL, target_sha TEXT NOT NULL, parser_sha TEXT NOT NULL,
 target_metadata_json TEXT NOT NULL, base_row_count INTEGER NOT NULL, planned_write_units INTEGER NOT NULL,
 committed_write_units INTEGER NOT NULL DEFAULT 0, budget_month TEXT NOT NULL, started_at TEXT NOT NULL,
 updated_at TEXT NOT NULL, owner_token TEXT NOT NULL, owner_expires_at TEXT NOT NULL);''',
    "CREATE VIRTUAL TABLE IF NOT EXISTS entities_name_index USING fts5(legal, dba, tokenize='trigram', content='', contentless_delete=1, detail='none');",
    EXCLUSIONS_INDEX_SQL,
    'CREATE TABLE IF NOT EXISTS name_index_status (kind TEXT PRIMARY KEY, source_sha TEXT NOT NULL, source_loaded_at TEXT NOT NULL, row_count INTEGER NOT NULL, synced_at TEXT NOT NULL);',
    'CREATE TABLE IF NOT EXISTS entity_api_runs (update_date TEXT PRIMARY KEY, extract_rows INTEGER NOT NULL, applied_rows INTEGER NOT NULL, applied_at TEXT NOT NULL, quarantined_rows INTEGER NOT NULL DEFAULT 0);',
    # Their keys start with code; replacing one registration deletes by entity_id.
    'CREATE INDEX IF NOT EXISTS entity_sba_certs_entity ON entity_sba_certs (entity_id);',
    'CREATE INDEX IF NOT EXISTS entity_naics_sorted_entity ON entity_naics_sorted (entity_id);',
]
# Columns the D1 copy does not have. The Worker reads extract_status with s.*, so
# these reach it: updates_through names the last SAM.gov day applied.
STATUS_COLUMNS = {'updates_through': 'TEXT', 'api_backfill_at': 'TEXT', 'base_sha256': 'TEXT', 'api_rows': 'INTEGER NOT NULL DEFAULT 0'}


def now_iso():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def eastern_yesterday(now=None):
    return ((now or dt.datetime.now(dt.timezone.utc)).astimezone(EASTERN).date() - dt.timedelta(days=1)).isoformat()


def keep_wal_files(db):
    """Closing db never deletes the -wal and -shm files (the read-only query server cannot recreate them)."""
    config = getattr(sqlite3, 'SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE', None)
    if config is None or not hasattr(db, 'setconfig'):
        raise RuntimeError('Python 3.12+ (sqlite3 setconfig) is needed to keep the WAL files for the read-only query server')
    db.setconfig(config, True)


def connect_writer(db_path, timeout=60):
    """A read-write connection to the live copy, in WAL mode (switching a DELETE-mode file over on first use)."""
    db = sqlite3.connect(db_path, isolation_level=None, timeout=timeout)
    try:
        keep_wal_files(db)
        db.execute(f'PRAGMA busy_timeout={int(timeout * 1000)}')
        mode = db.execute('PRAGMA journal_mode=WAL').fetchone()[0]
        if mode != 'wal':
            raise RuntimeError(f'Could not put the entity copy in WAL mode (journal_mode is {mode})')
    except BaseException:
        db.close()
        raise
    return db


def close_writer(db):
    """Checkpoint the WAL into the file and empty it (as far as readers allow), then close, keeping the files."""
    try:
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    except sqlite3.Error:
        pass  # a reader held it: the next writer or an automatic checkpoint finishes it
    finally:
        db.close()


def swap_in(new, db_path):
    """Put a finished build (WAL mode, its -wal empty and -shm beside it) in place of the live copy.

    The live copy is checkpointed first, so its -wal holds nothing the old file still needs. The new -wal and
    -shm go in before the new file: a reader that opens in between pairs the old file with an empty WAL (it
    reads the file itself), never the new file with the old file's WAL or wal-index. Readers still on the old
    file keep their open handles to its unlinked files."""
    if db_path.exists():
        live = sqlite3.connect(db_path, isolation_level=None, timeout=60)
        try:
            keep_wal_files(live)
            if live.execute('PRAGMA journal_mode').fetchone()[0] == 'wal':
                for _ in range(30):
                    if live.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0:
                        break
                    time.sleep(1)
        finally:
            live.close()
    for suffix in ('-wal', '-shm'):
        os.replace(f'{new}{suffix}', f'{db_path}{suffix}')
    os.replace(new, db_path)


def ensure_schema(db):
    for statement in EXTRA_SQL:
        db.execute(statement)
    have = {row[1] for row in db.execute('PRAGMA table_info(extract_status)')}
    for name, kind in STATUS_COLUMNS.items():
        if name not in have:
            db.execute(f'ALTER TABLE extract_status ADD COLUMN {name} {kind}')
    add_xref_index(db)


def add_xref_index(db):
    """Rebuild an exclusions name index made before it held cross-reference names, in one transaction, and mark it
    as describing the load its status row names. The data is unchanged; a new exclusions file rebuilds it anyway."""
    if 'xref' in {row[1] for row in db.execute('PRAGMA table_info(exclusions_name_index)')}:
        return False
    loaded = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='exclusions'").fetchone()
    own = not db.in_transaction
    if own:
        db.execute('BEGIN IMMEDIATE')
    try:
        db.execute('DROP TABLE exclusions_name_index')
        db.execute(EXCLUSIONS_INDEX_SQL)
        if loaded:
            rebuild_name_index(db, 'exclusions')
            db.execute('INSERT OR REPLACE INTO name_index_status SELECT ?, source_sha, source_loaded_at, row_count, synced_at '
                       "FROM name_index_status WHERE kind='exclusions'", (XREF_MARKER,))
        if own:
            db.execute('COMMIT')
    except BaseException:
        if own:
            db.execute('ROLLBACK')
        raise
    return True
    if 'quarantined_rows' not in {row[1] for row in db.execute('PRAGMA table_info(entity_api_runs)')}:
        db.execute('ALTER TABLE entity_api_runs ADD COLUMN quarantined_rows INTEGER NOT NULL DEFAULT 0')


def entity_index_values(legal, dba):
    return compact(legal), compact(dba)


def exclusion_index_values(row):
    first, middle, last = (row[k] or '' for k in ('first_name', 'middle_name', 'last_name'))
    xref = (row['xref'] or '').replace('(also ', '')
    return compact(row['name']), compact(f'{first} {middle} {last}'), compact(f'{first} {last}'), compact(xref)


def replace_entity(db, row, seen=None):
    """Put one API registration in place of the rows for its UEI. Returns applied, older or hidden.

    SAM.gov lists one registration per UEI and CAGE code (T-Mobile USA has three), as the monthly file
    does. seen carries this extract's decision per UEI: its first record clears the UEI's old rows,
    the later ones are added beside it."""
    seen = {} if seen is None else seen
    uei = row['uei']
    if uei in seen:
        decision = seen[uei]
    else:
        existing = db.execute('SELECT rowid, entity_id, last_update_date FROM entities WHERE uei=?', (uei,)).fetchall()
        newest = max((e[2] or '' for e in existing), default='')
        if row.get('public_display_flag') == 'Y' and existing and (row.get('last_update_date') or '') < newest:
            decision = 'older'
        else:
            for rowid, entity_id, _ in existing:
                for table in ('entity_naics', 'entity_business_types', 'entity_sba_certs', 'entity_naics_sorted'):
                    db.execute(f'DELETE FROM {table} WHERE entity_id=?', (entity_id,))
                db.execute('DELETE FROM entities WHERE rowid=?', (rowid,))
                db.execute('DELETE FROM entities_name_index WHERE rowid=?', (rowid,))
            decision = 'applied'
        seen[uei] = decision
    if decision == 'older':
        return 'older'
    if row.get('public_display_flag') != 'Y':
        return 'hidden'
    entity_id = L.insert_row(db, 'entities', row)
    if entity_id is None:  # the same registration twice in one extract
        return 'applied'
    rowid = db.execute('SELECT rowid FROM entities WHERE entity_id=?', (entity_id,)).fetchone()[0]
    db.execute('INSERT INTO entities_name_index(rowid, legal, dba) VALUES (?,?,?)',
               (rowid, *entity_index_values(row.get('legal_business_name'), row.get('dba_name'))))
    return 'applied'


def bad_row_limit(extract_rows, max_rows=QUARANTINE_MAX_ROWS):
    """How many unreadable records an extract may skip. More than this means a broken extract: refuse it."""
    return min(max_rows, max(QUARANTINE_MIN_ROWS, int(extract_rows * QUARANTINE_MAX_SHARE)))


def quarantine(db, uei, cage_code, name, reason):
    """Record a skipped API record where the monthly loader records its skipped rows (entity_quarantine)."""
    db.execute('INSERT OR REPLACE INTO entity_quarantine VALUES (?,?,?,?)',
               ((uei or '')[:40], (cage_code or '')[:10], (name or '')[:200], f'{QUARANTINE_PREFIX}{reason}'))


def apply_extract(db, path, max_bad_rows=QUARANTINE_MAX_ROWS):
    """Apply one downloaded extract (caller owns the transaction). Counts by outcome.

    A record that cannot be read (bad UEI, unreadable JSON, a shape api_row cannot handle) is skipped,
    counted as quarantined and listed in entity_quarantine; the registration keeps its current row. If
    more than bad_row_limit() records are bad the extract is refused (ValueError): that is a broken
    extract, not a bad row."""
    counts = {'extract_rows': 0, 'applied': 0, 'older': 0, 'hidden': 0, 'quarantined': 0}
    seen = {}
    bad = []
    with A.open_extract(path) as stream:
        for entity in A.iter_extract(stream):
            counts['extract_rows'] += 1
            if isinstance(entity, A.BadRecord):
                bad.append((entity.uei, entity.cage_code, entity.name, entity.reason))
                continue
            registration = entity.get('entityRegistration') if isinstance(entity.get('entityRegistration'), dict) else {}
            try:
                row = A.api_row(entity)
            except Exception as failure:  # noqa: BLE001 - one record's shape must not stop the day
                reason = 'invalid_uei' if 'UEI' in str(failure) else f'bad_record_{type(failure).__name__}'
                bad.append((str(registration.get('ueiSAM') or ''), str(registration.get('cageCode') or ''),
                            str(registration.get('legalBusinessName') or ''), reason))
                continue
            if row is None:
                uei = (registration.get('ueiSAM') or '').strip()
                row = {'uei': uei, 'public_display_flag': 'N'}
            outcome = replace_entity(db, row, seen)
            if outcome == 'applied' and row.get('public_display_flag') == 'Y':
                # A readable record now in place: an earlier skipped one for this registration no longer applies.
                db.execute('DELETE FROM entity_quarantine WHERE uei=? AND reason LIKE ?', (row['uei'], QUARANTINE_PREFIX + '%'))
            counts[outcome] += 1
    limit = bad_row_limit(counts['extract_rows'], max_bad_rows)
    if len(bad) > limit:
        reasons = sorted({b[3] for b in bad})
        raise ValueError(f'{len(bad)} of {counts["extract_rows"]} extract records unreadable (limit {limit}: '
                         f'{", ".join(reasons)[:120]}); refusing the extract as broken')
    for item in bad:
        quarantine(db, *item)
    counts['quarantined'] = len(bad)
    return counts


def rebuild_name_index(db, kind):
    db.execute(f'DELETE FROM {kind}_name_index')
    if kind == 'entities':
        rows = db.execute('SELECT rowid, legal_business_name, dba_name FROM entities')
        db.executemany('INSERT INTO entities_name_index(rowid, legal, dba) VALUES (?,?,?)',
                       ((r[0], *entity_index_values(r[1], r[2])) for r in rows))
    else:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT rowid, name, first_name, middle_name, last_name, "
                          "json_extract(record_json, '$.publicExtract.crossReference') AS xref FROM exclusions").fetchall()
        db.row_factory = None
        db.executemany('INSERT INTO exclusions_name_index(rowid, name, full_name, short_name, xref) VALUES (?,?,?,?,?)',
                       ((r['rowid'], *exclusion_index_values(r)) for r in rows))


def stamp(db, kind, **fields):
    """Record a new data version for kind, and mark its name index as describing it."""
    current = db.execute('SELECT sha256, base_sha256, row_count FROM extract_status WHERE kind=?', (kind,)).fetchone()
    loaded_at = now_iso()
    count = db.execute(f'SELECT COUNT(*) FROM {kind}').fetchone()[0]
    base = fields.pop('base_sha256', None) or (current[1] if current and current[1] else current[0] if current else '')
    version = hashlib.sha256(json.dumps([base, loaded_at, count, fields.get('updates_through')]).encode()).hexdigest()
    sets = {'loaded_at': loaded_at, 'row_count': count, 'sha256': version, 'base_sha256': base, **fields}
    db.execute(f'UPDATE extract_status SET {", ".join(f"{k}=?" for k in sets)} WHERE kind=?', (*sets.values(), kind))
    for marked in [kind] + ([XREF_MARKER] if kind == 'exclusions' else []):
        db.execute('INSERT OR REPLACE INTO name_index_status VALUES (?,?,?,?,?)', (marked, version, loaded_at, count, loaded_at))


def insert_status(db, kind, metadata, path, count, audit):
    db.execute('INSERT OR REPLACE INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds,source_rows,rejected_rows,opted_out_rows,duplicate_rows,base_sha256) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
               (kind, metadata['file_name'], metadata['file_date'], metadata['source_url'], now_iso(), count,
                L.file_sha256(path), 0, 0, int(audit.get('source_rows', count)), int(audit.get('rejected_rows', 0)),
                int(audit.get('opted_out_rows', 0)), int(audit.get('duplicate_rows', 0)), L.file_sha256(path)))


def backfill(db, client, work, today=None):
    """Replace every active and recently expired registration with SAM.gov's API record."""
    today = today or dt.datetime.now(dt.timezone.utc).astimezone(EASTERN).date()
    since = (today - dt.timedelta(days=EXPIRED_BACKFILL_DAYS)).strftime('%m/%d/%Y')
    totals = {}
    # A full extract takes SAM.gov a while to write; poll sparingly so waiting costs few requests.
    poll = getattr(client, 'poll_seconds', None)
    if poll is not None:
        client.poll_seconds = max(poll, BACKFILL_POLL_SECONDS)
    for label, filters in [('active', {'registrationStatus': 'A'}),
                           ('expired', {'registrationStatus': 'E', 'registrationExpirationDate': f'[{since},{today.strftime("%m/%d/%Y")}]'})]:
        path = client.extract(filters, work / f'{label}.json.gz')
        counts = apply_extract(db, path, max_bad_rows=BACKFILL_QUARANTINE_MAX_ROWS)
        if label == 'active' and counts['extract_rows'] < MIN_BACKFILL_ACTIVE:
            raise RuntimeError(f'Active backfill returned only {counts["extract_rows"]} registrations; refusing it')
        totals[label] = counts
        path.unlink()
    if poll is not None:
        client.poll_seconds = poll
    return totals


def build_base(db_path, client, work, entities=None, exclusions=None, with_backfill=True):
    """Build a complete copy beside the live one, then swap it in. entities/exclusions: (path, metadata).

    On failure the partial copy is removed and the live one is untouched."""
    new = db_path.with_name(db_path.name + '.new')
    try:
        return _build_base(db_path, new, client, work, entities, exclusions, with_backfill)
    except BaseException:
        for suffix in ('', '-journal', '-wal', '-shm'):
            Path(f'{new}{suffix}').unlink(missing_ok=True)
        raise


def _build_base(db_path, new, client, work, entities, exclusions, with_backfill):
    for suffix in ('', '-journal', '-wal', '-shm'):
        Path(f'{new}{suffix}').unlink(missing_ok=True)
    started = time.monotonic()
    result = {}
    for kind, given in (('entities', entities), ('exclusions', exclusions)):
        if given is None:
            metadata = L.newest(kind)
            path = work / metadata['file_name']
            L.download(metadata, path)
        else:
            path, metadata = given
        audit = {}
        count, _ = L.prepare(kind, path, new, audit)
        L.validate_count(kind, count, 0, allow_small=os.environ.get('SAM_ENTITIES_ALLOW_SMALL') == '1')
        db = sqlite3.connect(new, isolation_level=None)
        try:
            ensure_schema(db)
            insert_status(db, kind, metadata, path, count, audit)
            if kind == 'entities':
                db.execute('DELETE FROM entity_quarantine')
                db.executemany('INSERT OR REPLACE INTO entity_quarantine VALUES (?,?,?,?)',
                               [(q['uei'], q['cage_code'], q['legal_business_name'], q['reason']) for q in audit.get('quarantined', ())])
        finally:
            db.close()
        result[kind] = {'file_name': metadata['file_name'], 'rows': count}
        if given is None:
            path.unlink()
    db = sqlite3.connect(new, isolation_level=None)
    try:
        db.execute('PRAGMA journal_mode=OFF')  # a private file until the swap
        db.execute('PRAGMA cache_size=-262144')
        db.execute('BEGIN')
        fields = {}
        if with_backfill:
            result['backfill'] = backfill(db, client, work)
            fields = {'updates_through': eastern_yesterday(), 'api_backfill_at': now_iso(),
                      'api_rows': sum(v['applied'] for v in result['backfill'].values())}
        rebuild_name_index(db, 'entities')
        rebuild_name_index(db, 'exclusions')
        stamp(db, 'entities', **fields)
        stamp(db, 'exclusions')
        db.execute('COMMIT')
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise RuntimeError('Built database failed quick_check')
    finally:
        db.close()
    # WAL mode with its -wal (empty) and -shm kept, ready for the read-only query server.
    close_writer(connect_writer(new))
    for suffix in ('', '-wal', '-shm'):
        os.chmod(f'{new}{suffix}', 0o644)
    swap_in(new, db_path)
    result['seconds'] = round(time.monotonic() - started, 1)
    return result


def refresh_exclusions(db, work, metadata=None, path=None):
    """Replace the exclusions with a newer daily file, in one transaction."""
    current = db.execute("SELECT file_name, file_date FROM extract_status WHERE kind='exclusions'").fetchone()
    metadata = metadata or L.newest('exclusions')
    if current and (metadata['file_date'], metadata['file_name']) <= (current[1], current[0]):
        return {'skipped': 'source unchanged', 'file_name': metadata['file_name']}
    if path is None:
        path = work / metadata['file_name']
        L.download(metadata, path)
    staged = work / 'exclusions.sqlite'
    staged.unlink(missing_ok=True)
    audit = {}
    count, _ = L.prepare('exclusions', path, staged, audit)
    existing = db.execute('SELECT COUNT(*) FROM exclusions').fetchone()[0]
    L.validate_count('exclusions', count, existing, allow_small=os.environ.get('SAM_ENTITIES_ALLOW_SMALL') == '1')
    db.execute('ATTACH DATABASE ? AS staged', (str(staged),))
    try:
        db.execute('BEGIN IMMEDIATE')
        try:
            db.execute('DELETE FROM main.exclusions')
            db.execute('INSERT INTO main.exclusions SELECT * FROM staged.exclusions')
            rebuild_name_index(db, 'exclusions')
            insert_status(db, 'exclusions', metadata, path, count, audit)
            stamp(db, 'exclusions', base_sha256=L.file_sha256(path))
            db.execute('COMMIT')
        except BaseException:
            db.execute('ROLLBACK')
            raise
    finally:
        db.execute('DETACH DATABASE staged')
        staged.unlink(missing_ok=True)
    return {'file_name': metadata['file_name'], 'rows': count}


def apply_days(db, client, work, through=None, max_days=MAX_DAYS_PER_RUN):
    """Apply each finished SAM.gov day after updates_through, oldest first, one transaction a day.

    When there is a new day, the last applied day is fetched once more first: a registration SAM.gov
    finished processing after that day's extract was taken still arrives (applying a record twice is a no-op)."""
    row = db.execute("SELECT updates_through FROM extract_status WHERE kind='entities'").fetchone()
    if not row or not row[0]:
        raise RuntimeError('No updates_through: build the base with its API backfill first (--build-base)')
    last = dt.date.fromisoformat(row[0])
    through = dt.date.fromisoformat(through or eastern_yesterday())
    if (through - last).days > MAX_GAP_DAYS:
        raise RuntimeError(f'Daily updates stopped at {last}; more than {MAX_GAP_DAYS} days behind, rebuild with --build-base')
    applied = []
    day = last if last < through else last + dt.timedelta(days=1)
    while day <= through and len(applied) < max_days + 1:
        path = client.extract({'updateDate': A.api_day(day.isoformat())}, work / f'{day}.json.gz')
        db.execute('BEGIN IMMEDIATE')
        try:
            counts = apply_extract(db, path)
            db.execute('INSERT OR REPLACE INTO entity_api_runs (update_date, extract_rows, applied_rows, applied_at, quarantined_rows) VALUES (?,?,?,?,?)',
                       (day.isoformat(), counts['extract_rows'], counts['applied'], now_iso(), counts['quarantined']))
            api_rows = db.execute("SELECT api_rows FROM extract_status WHERE kind='entities'").fetchone()[0] or 0
            stamp(db, 'entities', updates_through=day.isoformat(), api_rows=api_rows + counts['applied'])
            db.execute('COMMIT')
        except BaseException:
            db.execute('ROLLBACK')
            raise
        path.unlink(missing_ok=True)
        applied.append({'date': day.isoformat(), **counts})
        day += dt.timedelta(days=1)
    return applied


@contextlib.contextmanager
def locked(path):
    with open(path, 'a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # A longer run (the monthly rebuild) holds the lock and does this run's work too: skip cleanly so the
            # timer doesn't report a failure every 2 hours while it runs.
            print('Another SAM entities sync is running; skipped', flush=True)
            raise SystemExit(0) from None
        yield


def daily_exclusions(db_path, work):
    """Refresh the exclusions alone (keyless). Needs a built copy; a first build loads them with the entities."""
    db = connect_writer(db_path)
    try:
        ensure_schema(db)
        return refresh_exclusions(db, work)
    finally:
        close_writer(db)


def daily(db_path, client, work, output=None):
    """One scheduled run: exclusions first, then the entities. output (filled in place) survives a failure.

    A failed exclusions refresh does not stop the entity updates, and the reverse; the run fails if either did."""
    output = {} if output is None else output
    exclusions_error = None
    if db_path.exists():
        try:
            output['exclusions'] = daily_exclusions(db_path, work)
        except Exception as failure:
            exclusions_error = failure
            output['exclusions'] = {'error': str(failure)[:300]}
    daily_entities(db_path, client, work, output)
    if exclusions_error is not None:
        raise RuntimeError(f'Exclusions refresh failed: {exclusions_error}')
    return output


def daily_entities(db_path, client, work, output):
    if client is None:
        raise RuntimeError('SAM_API_KEY is not set: entity updates need it (exclusions are keyless)')
    base_date = None
    if db_path.exists():
        with contextlib.closing(sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)) as ro:
            found = ro.execute("SELECT file_date, file_name FROM extract_status WHERE kind='entities'").fetchone()
            base_date = found and (found[0], found[1])
    newest = L.newest('entities')
    if base_date is None or (newest['file_date'], newest['file_name']) > base_date:
        marker = db_path.parent.parent / 'rebuild-attempt.json'
        try:
            attempt = json.loads(marker.read_text())
        except (OSError, ValueError):
            attempt = {}
        recent = attempt.get('file_name') == newest['file_name'] and \
            time.time() - float(attempt.get('at', 0)) < REBUILD_RETRY_HOURS * 3600
        if base_date is None or not recent:
            marker.write_text(json.dumps({'file_name': newest['file_name'], 'at': time.time()}))
            output['base'] = build_base(db_path, client, work)
            marker.unlink(missing_ok=True)
            return output
        output['base'] = {'skipped': f'rebuild for {newest["file_name"]} failed within {REBUILD_RETRY_HOURS} hours; retrying later'}
    db = connect_writer(db_path)
    try:
        ensure_schema(db)
        output['entity_days'] = apply_days(db, client, work)
    finally:
        close_writer(db)
    return output


def key_file_value(wanted, env=os.environ):
    """wanted from the environment, else only that line of the file SAM_API_KEY_FILE names.

    Reading one line, rather than loading the whole file into the environment, keeps any other
    secret in a shared env file out of this job."""
    if env.get(wanted, '').strip():
        return env[wanted].strip()
    path = env.get('SAM_API_KEY_FILE', '').strip()
    if not path:
        return ''
    for line in Path(path).read_text().splitlines():
        name, sep, value = line.strip().removeprefix('export ').partition('=')
        if sep and name.strip() == wanted:
            return value.strip().strip('\'"')
    return ''


def api_key(env=os.environ):
    return key_file_value('SAM_API_KEY', env)


def api_key_expires(env=os.environ):
    """SAM_API_KEY_EXPIRES (YYYY-MM-DD) beside the key, for the origin alarm's expiry warning; None if unknown."""
    try:
        value = key_file_value('SAM_API_KEY_EXPIRES', env)
        return dt.date.fromisoformat(value).isoformat() if value else None
    except (OSError, ValueError):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--daily', action='store_true')
    mode.add_argument('--build-base', action='store_true')
    parser.add_argument('--max-requests', type=int, default=int(os.environ.get('SAM_ENTITIES_MAX_REQUESTS', '120')))
    args = parser.parse_args(argv)
    db_path = Path(os.environ['SAM_ENTITIES_DB'])
    key = api_key()
    # Without a key the exclusions still refresh (keyless); the entity part then fails the run.
    client = A.ExtractClient(key, max_requests=args.max_requests) if key else None
    status_path = db_path.parent.parent / 'status.json'
    started = now_iso()
    output = {}
    with locked(db_path.parent.parent / 'sync.lock'), tempfile.TemporaryDirectory(prefix='sam-entities-', dir=db_path.parent.parent) as tmp:
        try:
            if args.build_base:
                if client is None:
                    raise RuntimeError('SAM_API_KEY is not set: the entity backfill needs it')
                output = build_base(db_path, client, Path(tmp))
            else:
                daily(db_path, client, Path(tmp), output)
            ok, error = True, None
        except Exception as failure:
            ok, error = False, str(failure)[:500]
    updates_through = exclusions_file_date = None
    with contextlib.suppress(Exception), contextlib.closing(sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)) as ro:
        dates = dict(ro.execute("SELECT kind, CASE kind WHEN 'entities' THEN updates_through ELSE file_date END FROM extract_status").fetchall())
        updates_through, exclusions_file_date = dates.get('entities'), dates.get('exclusions')
    report = {'ok': ok, 'started_at': started, 'finished_at': now_iso(), 'updates_through': updates_through,
              'exclusions_file_date': exclusions_file_date,
              'api_requests': client.requests if client else 0, 'key_expires': api_key_expires(),
              **output, **({'error': error} if error else {})}
    tmp_status = status_path.with_suffix('.tmp')
    tmp_status.write_text(json.dumps(report, indent=2))
    os.replace(tmp_status, status_path)
    print(json.dumps(report, indent=2))
    if not ok:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
