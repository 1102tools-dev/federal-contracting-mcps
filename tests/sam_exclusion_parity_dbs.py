"""Build the two copies of the same SAM.gov public exclusions file that the hosted exclusion tools can read.

  d1.sqlite + names.sqlite  the D1 path: rows parsed by the D1 loader (load_sam_public.prepare) into the
                            D1 schema (entity-schema.sql), and the trigram name index written by the D1
                            name-index sync (sync_sam_name_index.sync) into the name-index schema.
  origin.sqlite             the origin path: the origin server's loader (deploy/origin/sam-entities/sync.py
                            build_base, then refresh_exclusions with a newer file), with its own name index.

Both start from the same real rows (tests/fixtures/sam_public), plus rows derived from them in memory for
what the saved slices lack: inactive and terminated records, a person stored "First Middle Last" in Texas,
and active and inactive exclusions of a UEI from the entity fixture (the entity search's cross-reference).
extract_status is copied from the origin to D1 so the two answers can be compared whole.

Used by deploy/sam-gov/test/exclusion-origin.test.ts (stdlib only):
  python3 tests/sam_exclusion_parity_dbs.py OUT_DIR
"""
from __future__ import annotations

import csv
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import load_sam_public as L  # noqa: E402
import sync_sam_name_index as N  # noqa: E402

FIXTURES = ROOT / 'tests/fixtures/sam_public'
WORKER = ROOT / 'deploy/sam-gov'
CROSS_UEI = 'VZCLHNYYTGM7'  # first row of entities.dat
ENTITIES_META = {'file_name': 'SAM_PUBLIC_UTF-8_MONTHLY_V2_20261005.ZIP', 'file_date': '2026-10-05', 'source_url': 'https://sam.gov/x'}
OLD_META = {'file_name': 'SAM_Exclusions_Public_Extract_V2_26282.ZIP', 'file_date': '2026-10-09', 'source_url': 'https://sam.gov/y'}
NEW_META = {'file_name': 'SAM_Exclusions_Public_Extract_V2_26283.ZIP', 'file_date': '2026-10-10', 'source_url': 'https://sam.gov/z'}


def _load_sync():
    spec = importlib.util.spec_from_file_location('sam_entities_sync', ROOT / 'deploy/origin/sam-entities/sync.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def exclusions_csv(path: Path) -> Path:
    """The two real slices (duplicates once), plus derived rows."""
    with (FIXTURES / 'exclusions_v2_26283_slice.csv').open(newline='', encoding='utf-8') as f:
        reader = csv.reader(f)
        header = next(reader)
        rows = list(reader)
    with (FIXTURES / 'exclusions_v2_26283_firms.csv').open(newline='', encoding='utf-8') as f:
        reader = csv.reader(f)
        next(reader)
        rows += [r for r in reader if r not in rows]
    col = {name: i for i, name in enumerate(header)}

    def derived(base, sam_number, **values):
        row = list(base)
        row[col['SAM Number']] = sam_number
        for key, value in values.items():
            row[col[key]] = value
        return row

    firm = next(r for r in rows if r[col['Name']] == '2M Solutions, Inc.')
    person = next(r for r in rows if r[col['Last']] == 'Carson')
    rows += [
        # A terminated past exclusion beside 2M Solutions' active one (same UEI and name).
        derived(firm, 'parity-inactive-2m', **{'Record Status': 'Inactive', 'Active Date': '2015-01-05', 'Termination Date': '2018-01-04'}),
        # "Jones, Robert Edward" in Texas, searched as written in lists and by state name.
        derived(person, 'parity-person-tx', **{'First': 'Robert', 'Middle': 'Edward', 'Last': 'Jones', 'State / Province': 'TX', 'City': 'Austin',
                                                 'Zip Code': '78701', 'Excluding Agency': 'HHS', 'Exclusion Program': 'NonProcurement'}),
        derived(person, 'parity-person-tx-old', **{'First': 'Robert', 'Middle': '', 'Last': 'Jones', 'State / Province': 'TX', 'City': 'Dallas',
                                                     'Record Status': 'Inactive', 'Active Date': '2010-03-01', 'Termination Date': '2013-03-01'}),
        # The entity fixture's first registration: one active and one terminated exclusion of its UEI.
        derived(firm, 'parity-cross-active', **{'Name': 'JLBB ENTERPRISES LLC', 'Unique Entity ID': CROSS_UEI, 'CAGE': '21C39',
                                                  'State / Province': 'LA', 'Active Date': '2026-09-30', 'Termination Date': 'Indefinite'}),
        derived(firm, 'parity-cross-inactive', **{'Name': 'JLBB ENTERPRISES LLC', 'Unique Entity ID': CROSS_UEI, 'CAGE': '21C39',
                                                    'State / Province': 'LA', 'Record Status': 'Inactive', 'Active Date': '2019-01-02', 'Termination Date': '2020-01-02'}),
    ]
    with path.open('w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f, quoting=csv.QUOTE_ALL, lineterminator='\n')
        writer.writerow(header)
        writer.writerows(rows)
    return path


def build_origin(out: Path, source: Path, work: Path) -> Path:
    """The origin loader: a base build with an older exclusions file, then the daily refresh to the newer one."""
    S = _load_sync()
    db_path = out / 'origin.sqlite'
    older = work / 'older.csv'
    with source.open(newline='', encoding='utf-8') as f:
        rows = list(csv.reader(f))
    with older.open('w', newline='', encoding='utf-8') as f:
        csv.writer(f, quoting=csv.QUOTE_ALL, lineterminator='\n').writerows(rows[:-3])  # the refresh adds the last three
    with mock.patch.dict(os.environ, {'SAM_ENTITIES_ALLOW_SMALL': '1'}):
        S.build_base(db_path, None, work, entities=(FIXTURES / 'entities.dat', ENTITIES_META),
                     exclusions=(older, OLD_META), with_backfill=False)
        db = sqlite3.connect(db_path, isolation_level=None)
        try:
            result = S.refresh_exclusions(db, work, metadata=NEW_META, path=source)
        finally:
            db.close()
    assert result.get('rows'), result
    return db_path


class LocalD1:
    """The D1 client surface sync_sam_name_index uses (query, api), over a local SQLite file."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row

    def query(self, sql):
        return [dict(r) for r in self.db.execute(sql)]

    def api(self, payload):
        before = self.db.total_changes
        self.db.executescript(payload['sql'])
        return [{'meta': {'rows_written': self.db.total_changes - before}}]


def build_d1(out: Path, source: Path, work: Path, origin: Path) -> tuple[Path, Path]:
    """The D1 path: the D1 loader's parse into the D1 schema, then the D1 name-index sync."""
    d1_path, names_path = out / 'd1.sqlite', out / 'names.sqlite'
    db = sqlite3.connect(d1_path, isolation_level=None)
    try:
        db.executescript((WORKER / 'entity-schema.sql').read_text())
        for kind, path in (('entities', FIXTURES / 'entities.dat'), ('exclusions', source)):
            prepared = work / f'd1-{kind}.sqlite'
            L.prepare(kind, path, prepared)
            db.execute('ATTACH DATABASE ? AS p', (str(prepared),))
            tables = [kind] + (['entity_naics', 'entity_business_types', 'entity_sba_certs', 'entity_naics_sorted'] if kind == 'entities' else [])
            for table in tables:
                columns = ','.join(r[1] for r in db.execute(f'PRAGMA p.table_info({table})'))
                db.execute(f'INSERT INTO main.{table} ({columns}) SELECT {columns} FROM p.{table}')
            db.execute('DETACH DATABASE p')
        # The same load as the origin's, so the answers' source fields compare equal.
        db.execute('ATTACH DATABASE ? AS o', (str(origin),))
        columns = ','.join(r[1] for r in db.execute('PRAGMA main.table_info(extract_status)'))
        db.execute(f'INSERT INTO main.extract_status ({columns}) SELECT {columns} FROM o.extract_status')
        db.execute('DETACH DATABASE o')
    finally:
        db.close()
    index = LocalD1(names_path)
    index.api({'sql': '\n'.join(line for line in (WORKER / 'name-index-schema.sql').read_text().splitlines() if not line.startswith('--'))})
    source_db = LocalD1(d1_path)
    for kind in ('entities', 'exclusions'):
        result = N.sync(source_db, index, kind, max_rows=10_000_000, allow_paid_rows=0, written_so_far=0, account=0)
        assert result.get('current'), result
    return d1_path, names_path


def build(out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='sam-exclusion-parity-') as tmp:
        work = Path(tmp)
        source = exclusions_csv(work / 'exclusions.csv')
        origin = build_origin(out, source, work)
        d1, names = build_d1(out, source, work, origin)
    return {'origin': str(origin), 'd1': str(d1), 'names': str(names), 'cross_uei': CROSS_UEI}


if __name__ == '__main__':
    print(json.dumps(build(Path(sys.argv[1]))))
