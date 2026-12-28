"""Origin entity copy: SAM.gov Entity Management API records over the monthly public file.

Each test names the sweep finding (December 2026) it guards. Real SAM.gov rows from
tests/fixtures/sam_public; API records are built in the API's own shape.
"""
import contextlib
import pytest
import gzip
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import sam_entity_api as A  # noqa: E402

spec = importlib.util.spec_from_file_location('sam_entities_sync', ROOT / 'deploy/origin/sam-entities/sync.py')
S = importlib.util.module_from_spec(spec)
spec.loader.exec_module(S)

FIXTURES = ROOT / 'tests/fixtures/sam_public'
BASE_UEI = 'VZCLHNYYTGM7'  # first fixture row: registered 2026-05-29 in the monthly file, expires 2027-06-04


def trigrams(word):
    """The Worker's trigramMatch() for an already-compacted name."""
    grams = []
    for i in range(len(word) - 2):
        if word[i:i + 3] not in grams:
            grams.append(word[i:i + 3])
    return ' AND '.join(f'"{g}"' for g in grams)


MATCH_ZEBRA, MATCH_JLBB = trigrams('zebrarenamedholdings'), trigrams('jlbbenterprises')


def api_entity(uei=BASE_UEI, **over):
    registration = {
        'samRegistered': 'Yes', 'ueiSAM': uei, 'cageCode': '21C39', 'legalBusinessName': 'JLBB ENTERPRISES LLC',
        'dbaName': None, 'purposeOfRegistrationCode': 'Z2', 'registrationStatus': 'Active',
        'registrationDate': '2019-05-14', 'lastUpdateDate': '2026-12-18', 'registrationExpirationDate': '2027-12-17',
        'activationDate': '2026-12-18', 'ueiStatus': 'Active', 'publicDisplayFlag': 'Y', 'exclusionStatusFlag': 'N',
    }
    registration.update(over.pop('registration', {}))
    entity = {
        'entityRegistration': registration,
        'coreData': {
            'entityInformation': {'entityURL': None},
            'physicalAddress': {'addressLine1': '226 ARIS AVE APT A', 'addressLine2': None, 'city': 'METAIRIE',
                                'stateOrProvinceCode': 'la', 'zipCode': '70005', 'zipCodePlus4': '3425', 'countryCode': 'USA'},
            'generalInformation': {'entityStructureCode': '2K'},
            'businessTypes': {
                'businessTypeList': [{'businessTypeCode': '2X', 'businessTypeDesc': 'For Profit Organization'},
                                     {'businessTypeCode': '27', 'businessTypeDesc': 'Self Certified Small Disadvantaged Business'}],
                'sbaBusinessTypeList': [{'sbaBusinessTypeCode': 'A6', 'sbaBusinessTypeDesc': '8(a)', 'certificationEntryDate': '2020-02-10', 'certificationExitDate': '2030-02-09'},
                                        {'sbaBusinessTypeCode': 'XX', 'sbaBusinessTypeDesc': 'HUBZone', 'certificationEntryDate': '2026-03-20', 'certificationExitDate': None}],
            },
        },
        'assertions': {'goodsAndServices': {'primaryNaics': '561210', 'naicsList': [
            {'naicsCode': '561210', 'naicsDescription': 'x', 'sbaSmallBusiness': 'Y', 'naicsException': None},
            {'naicsCode': '541330', 'naicsDescription': 'x', 'sbaSmallBusiness': 'N', 'naicsException': '4'}]}},
    }
    for key, value in over.items():
        entity[key] = value
    return entity


def write_extract(path, entities, total=None):
    body = json.dumps({'totalRecords': len(entities) if total is None else total, 'entityData': entities})
    with gzip.open(path, 'wt', encoding='utf-8') as out:
        out.write(body)
    return path


class FakeClient:
    """Stands in for ExtractClient: each extract() writes the next canned list."""

    def __init__(self, by_filter):
        self.by_filter, self.calls, self.requests = by_filter, [], 0

    def extract(self, filters, destination):
        self.calls.append(filters)
        key = filters.get('updateDate') or filters.get('registrationStatus')
        return write_extract(destination, self.by_filter.get(key, []))


def build(tmp, client, with_backfill=True):
    db_path = Path(tmp) / 'db' / 'sam-entities.sqlite'
    db_path.parent.mkdir()
    entities = (FIXTURES / 'entities.dat', {'file_name': 'SAM_PUBLIC_UTF-8_MONTHLY_V2_20261005.ZIP', 'file_date': '2026-10-05', 'source_url': 'https://sam.gov/x'})
    exclusions = (FIXTURES / 'exclusions_v2_26283_slice.csv', {'file_name': 'SAM_Exclusions_Public_Extract_V2_26283.ZIP', 'file_date': '2026-10-10', 'source_url': 'https://sam.gov/y'})
    with mock.patch.dict(os.environ, {'SAM_ENTITIES_ALLOW_SMALL': '1'}), mock.patch.object(S, 'MIN_BACKFILL_ACTIVE', 0), \
            mock.patch.object(S, 'eastern_yesterday', return_value='2026-12-19'):
        result = S.build_base(db_path, client, Path(tmp), entities=entities, exclusions=exclusions, with_backfill=with_backfill)
    return db_path, result


def entity_rows(db_path, uei=BASE_UEI):
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in db.execute('SELECT rowid, * FROM entities WHERE uei=?', (uei,))]
    finally:
        db.close()


class ApiRowTests(unittest.TestCase):
    def test_registration_date_is_sams_first_registration_not_latest_submission(self):
        # UFB4JBAB7365: monthly file 2026-04-29, SAM.gov 2019-05-14.
        row = A.api_row(api_entity())
        self.assertEqual(row['registration_date'], '2019-05-14')
        self.assertEqual(row['record_json']['entityRegistration']['registrationDate'], '2019-05-14')

    def test_business_types_and_sba_certifications_with_dates_come_from_the_api(self):
        row = A.api_row(api_entity())
        self.assertEqual(row['business_type_codes'], ['2X', '27'])
        self.assertEqual(row['sba_business_type_codes'], ['A6', 'XX'])
        sba = row['record_json']['coreData']['businessTypes']['sbaBusinessTypeList']
        self.assertEqual(sba[0], {'sbaBusinessTypeCode': 'A6', 'certificationEntryDate': '2020-02-10', 'certificationExitDate': '2030-02-09'})
        self.assertEqual(sba[1], {'sbaBusinessTypeCode': 'XX', 'certificationEntryDate': '2026-03-20'})

    def test_empty_api_placeholder_lists_are_dropped(self):
        entity = api_entity()
        entity['coreData']['businessTypes']['sbaBusinessTypeList'] = [{'sbaBusinessTypeCode': None, 'certificationEntryDate': None, 'certificationExitDate': None}]
        self.assertEqual(A.api_row(entity)['sba_business_type_codes'], [])

    def test_naics_exception_count_kept_as_the_api_gives_it(self):
        naics = A.api_row(api_entity())['record_json']['assertions']['goodsAndServices']['naicsList']
        self.assertEqual(naics, [{'naicsCode': '561210', 'sbaSmallBusiness': 'Y'}, {'naicsCode': '541330', 'sbaSmallBusiness': 'N', 'naicsException': '4'}])

    def test_hidden_registration_and_bad_identifiers(self):
        self.assertIsNone(A.api_row(api_entity(registration={'publicDisplayFlag': 'N'})))
        with self.assertRaises(ValueError):
            A.api_row(api_entity(uei='short'))
        # An unreadable date blanks that field; it no longer aborts the whole build (2026-12-21).
        row = A.api_row(api_entity(registration={'registrationDate': '05/14/2019'}))
        self.assertIsNotNone(row)
        self.assertIsNone(row['registration_date'])
        self.assertEqual(A.api_row(api_entity(registration={'registrationDate': '20190514'}))['registration_date'], '2019-05-14')


class ExtractStreamTests(unittest.TestCase):
    def stream(self, text, chunk=7):
        return list(A.iter_extract(io.StringIO(text), chunk_size=chunk))

    def test_streams_records_across_small_chunks(self):
        entities = [api_entity(uei=f'ABCDEFGHIJK{i}') for i in range(3)]
        got = self.stream(json.dumps({'totalRecords': 3, 'entityData': entities}))
        self.assertEqual([e['entityRegistration']['ueiSAM'] for e in got], ['ABCDEFGHIJK0', 'ABCDEFGHIJK1', 'ABCDEFGHIJK2'])

    def test_total_after_the_array_and_empty_array(self):
        self.assertEqual(len(self.stream('{"entityData": [{"a": 1}], "totalRecords": 1}')), 1)
        self.assertEqual(self.stream('{"totalRecords": 0, "entityData": []}'), [])

    def test_count_mismatch_and_truncation_refused(self):
        text = json.dumps({'totalRecords': 3, 'entityData': [api_entity(), api_entity()]})
        with self.assertRaisesRegex(A.ExtractError, 'count mismatch'):
            self.stream(text)
        with self.assertRaisesRegex(A.ExtractError, 'truncated'):
            self.stream(json.dumps({'totalRecords': 2, 'entityData': [api_entity(), api_entity()]})[:-200])
        with self.assertRaisesRegex(A.ExtractError, 'no entityData'):
            self.stream('{"message": "not ready"}')


class OriginLoaderTests(unittest.TestCase):
    def test_backfill_corrects_registration_date_business_types_and_sba_certs(self):
        # Sweep: registrationDate is the latest submission (UFB4JBAB7365), business type 27 differs,
        # SBA certifications missing from the monthly file (HUBZone WV, MT Coatings HU6QZUXLELZ8).
        with tempfile.TemporaryDirectory() as tmp:
            db_path, result = build(tmp, FakeClient({'A': [api_entity()], 'E': []}))
            self.assertEqual(result['backfill']['active']['applied'], 1)
            [row] = entity_rows(db_path)
            self.assertEqual(row['registration_date'], '2019-05-14')
            self.assertEqual(json.loads(row['business_type_codes_json']), ['2X', '27'])
            self.assertEqual(row['state'], 'LA')
            db = sqlite3.connect(db_path)
            certs = db.execute('SELECT code, exit_date FROM entity_sba_certs WHERE uei=? ORDER BY code', (BASE_UEI,)).fetchall()
            self.assertEqual(certs, [('A6', '2030-02-09'), ('XX', '')])
            self.assertEqual(db.execute("SELECT code FROM entity_business_types WHERE entity_id=? AND kind='business' AND code='27'", (row['entity_id'],)).fetchall(), [('27',)])
            others = db.execute('SELECT COUNT(*) FROM entities').fetchone()[0]
            self.assertGreaterEqual(others, 30)  # the rest of the monthly file stays

    def test_renewal_after_the_monthly_file_is_active_with_its_new_expiration(self):
        # XZ7NK4Z58W97: renewed after the monthly file, shown Inactive by the expiration override.
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            self.assertEqual(entity_rows(db_path)[0]['expiration_date'], '2027-06-04')
            renewed = api_entity(registration={'lastUpdateDate': '2026-12-20', 'registrationExpirationDate': '2027-12-19'})
            db = sqlite3.connect(db_path, isolation_level=None)
            with mock.patch.object(S, 'eastern_yesterday', return_value='2026-12-20'):
                days = S.apply_days(db, FakeClient({'12/20/2026': [renewed]}), Path(tmp))
            db.close()
            self.assertEqual([d['date'] for d in days], ['2026-12-19', '2026-12-20'])
            db = sqlite3.connect(db_path, isolation_level=None)
            with mock.patch.object(S, 'eastern_yesterday', return_value='2026-12-20'):
                self.assertEqual(S.apply_days(db, FakeClient({}), Path(tmp)), [], 'nothing new: no request')
            db.close()
            [row] = entity_rows(db_path)
            self.assertEqual((row['registration_status'], row['expiration_date']), ('Active', '2027-12-19'))

    def test_daily_updates_go_day_by_day_and_stamp_the_name_index(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            renamed = api_entity(registration={'legalBusinessName': 'ZEBRA RENAMED HOLDINGS LLC', 'lastUpdateDate': '2026-12-21'})
            client = FakeClient({'12/21/2026': [renamed]})
            db = sqlite3.connect(db_path, isolation_level=None)
            with mock.patch.object(S, 'eastern_yesterday', return_value='2026-12-22'):
                days = S.apply_days(db, client, Path(tmp))
            # 12/19 (the last applied day) once more, then each new day.
            self.assertEqual([c['updateDate'] for c in client.calls], ['12/19/2026', '12/20/2026', '12/21/2026', '12/22/2026'])
            self.assertEqual([d['applied'] for d in days], [0, 0, 1, 0])
            status = db.execute("SELECT sha256, loaded_at, updates_through FROM extract_status WHERE kind='entities'").fetchone()
            self.assertEqual(status[2], '2026-12-22')
            self.assertEqual(db.execute("SELECT source_sha, source_loaded_at FROM name_index_status WHERE kind='entities'").fetchone(), status[:2])
            rowid = db.execute('SELECT rowid FROM entities WHERE uei=?', (BASE_UEI,)).fetchone()[0]
            hits = [r[0] for r in db.execute("SELECT rowid FROM entities_name_index WHERE entities_name_index MATCH ?", (MATCH_ZEBRA,))]
            self.assertEqual(hits, [rowid])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM entities_name_index WHERE entities_name_index MATCH ?", (MATCH_JLBB,)).fetchone()[0], 0)
            db.close()

    def test_older_api_record_never_replaces_a_newer_row_and_hidden_ones_leave(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            db = sqlite3.connect(db_path, isolation_level=None)
            older = A.api_row(api_entity(registration={'lastUpdateDate': '2026-01-01'}))
            self.assertEqual(S.replace_entity(db, older), 'older')
            self.assertEqual(entity_rows(db_path)[0]['registration_date'], '2026-05-29')
            self.assertEqual(S.replace_entity(db, {'uei': BASE_UEI, 'public_display_flag': 'N'}), 'hidden')
            self.assertEqual(entity_rows(db_path), [])
            db.close()

    def test_api_key_is_read_alone_from_a_shared_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / '.env'
            env_file.write_text('SAM_ENTITIES_TEST_OTHER_SECRET=other\nexport SAM_API_KEY="sam-test"\nSAM_API_KEY_EXPIRES=2027-03-01\n')
            self.assertEqual(S.api_key({'SAM_API_KEY_FILE': str(env_file)}), 'sam-test')
            self.assertEqual(S.api_key({'SAM_API_KEY': 'direct', 'SAM_API_KEY_FILE': str(env_file)}), 'direct')
            env_file.write_text('SAM_ENTITIES_TEST_OTHER_SECRET=other\n')
            self.assertEqual(S.api_key({'SAM_API_KEY_FILE': str(env_file)}), '')
            self.assertEqual(S.api_key({}), '')
            # The key's expiry goes into status.json for the origin alarm (Wave 1, group 9).
            env_file.write_text('SAM_API_KEY=sam-test\nSAM_API_KEY_EXPIRES=2027-02-28\n')
            self.assertEqual(S.api_key_expires({'SAM_API_KEY_FILE': str(env_file)}), '2027-02-28')
            self.assertIsNone(S.api_key_expires({'SAM_API_KEY_EXPIRES': 'soon'}))
            self.assertIsNone(S.api_key_expires({}))
            # Never print the environment on failure: it can hold real secrets.
            self.assertFalse('SAM_ENTITIES_TEST_OTHER_SECRET' in os.environ, 'the other line entered the environment')

    def test_every_cage_code_of_a_uei_is_kept(self):
        # SAM.gov lists one registration per UEI and CAGE (2026-12-18 extract: T-Mobile USA ZVW2T2CCG7V9 three times).
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            branches = [api_entity(registration={'cageCode': cage}) for cage in ('3BQL1', '4KGZ6', '4X1G4')]
            path = write_extract(Path(tmp) / 'x.json.gz', branches)
            db = sqlite3.connect(db_path, isolation_level=None)
            self.assertEqual(S.apply_extract(db, path)['applied'], 3)
            db.close()
            self.assertEqual(sorted(r['cage_code'] for r in entity_rows(db_path)), ['3BQL1', '4KGZ6', '4X1G4'])

    def test_gap_and_missing_backfill_refuse_daily_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({}), with_backfill=False)
            db = sqlite3.connect(db_path, isolation_level=None)
            with self.assertRaisesRegex(RuntimeError, 'build the base'):
                S.apply_days(db, FakeClient({}), Path(tmp))
            db.execute("UPDATE extract_status SET updates_through='2026-10-01' WHERE kind='entities'")
            with self.assertRaisesRegex(RuntimeError, 'rebuild'):
                S.apply_days(db, FakeClient({}), Path(tmp), through='2026-12-20')
            db.close()

    def test_active_backfill_too_small_is_refused_and_live_copy_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            before = db_path.stat().st_ino
            with mock.patch.dict(os.environ, {'SAM_ENTITIES_ALLOW_SMALL': '1'}), mock.patch.object(S, 'MIN_BACKFILL_ACTIVE', 5):
                with self.assertRaisesRegex(RuntimeError, 'refusing'):
                    S.build_base(db_path, FakeClient({'A': [api_entity()]}), Path(tmp),
                                 entities=(FIXTURES / 'entities.dat', {'file_name': 'f', 'file_date': '2026-11-01', 'source_url': 'u'}),
                                 exclusions=(FIXTURES / 'exclusions_v2_26283_slice.csv', {'file_name': 'g', 'file_date': '2026-11-01', 'source_url': 'u'}))
            self.assertEqual(db_path.stat().st_ino, before)
            self.assertFalse(db_path.with_name(db_path.name + '.new').exists(), 'the partial copy is removed')

    def test_a_failed_monthly_rebuild_waits_while_daily_updates_continue(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            newer = {'file_name': 'SAM_PUBLIC_UTF-8_MONTHLY_V2_20261206.ZIP', 'file_date': '2026-12-06', 'source_url': 'u'}
            with mock.patch.object(S.L, 'newest', return_value=newer), \
                    mock.patch.object(S, 'build_base', side_effect=RuntimeError('extract not ready')) as rebuild, \
                    mock.patch.object(S, 'refresh_exclusions', return_value={'skipped': 'source unchanged'}), \
                    mock.patch.object(S, 'apply_days', return_value=[]) as days:
                with self.assertRaises(RuntimeError):
                    S.daily(db_path, FakeClient({}), Path(tmp))
                output = S.daily(db_path, FakeClient({}), Path(tmp))
            self.assertEqual(rebuild.call_count, 1)
            self.assertIn('retrying later', output['base']['skipped'])
            self.assertEqual(days.call_count, 1)

    def test_unchanged_exclusions_file_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            db = sqlite3.connect(db_path, isolation_level=None)
            meta = {'file_name': 'SAM_Exclusions_Public_Extract_V2_26283.ZIP', 'file_date': '2026-10-10', 'source_url': 'u'}
            self.assertEqual(S.refresh_exclusions(db, Path(tmp), metadata=meta)['skipped'], 'source unchanged')
            db.close()

    def test_exclusion_cross_reference_names_are_indexed_and_an_older_index_is_rebuilt_with_them(self):
        # December 2026: a search found records by their names only, never by the cross-reference ("also") names
        # SAM.gov lists on them (Skycom Tech, "also Huawei Technologies"). 103 BRONETANKOVY REMONTNY ZAVOD PAO is
        # listed "also JOINT STOCK COMPANY 103 ARSENAL" in the fixture.
        def hits(db, text):
            grams = ' AND '.join(f'"{text[i:i + 3]}"' for i in range(len(text) - 2))
            return [r[0] for r in db.execute(f"SELECT e.name FROM exclusions_name_index i JOIN exclusions e ON e.rowid = i.rowid WHERE exclusions_name_index MATCH '{grams}'")]

        def marked(db):
            return [r for r in db.execute("SELECT kind, source_sha, source_loaded_at FROM name_index_status WHERE kind LIKE 'exclusions%' ORDER BY kind")]

        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            db = sqlite3.connect(db_path, isolation_level=None)
            try:
                self.assertIn('103 BRONETANKOVY REMONTNY ZAVOD PAO', hits(db, 'jointstock103arsenal'))
                (_, sha, loaded), xref = marked(db)
                self.assertEqual(xref, ('exclusions_xref', sha, loaded))
                # A copy whose index was built before the cross-reference names: rebuilt, marked, data unchanged.
                db.executescript("DROP TABLE exclusions_name_index; DELETE FROM name_index_status WHERE kind='exclusions_xref';"
                                 "CREATE VIRTUAL TABLE exclusions_name_index USING fts5(name, full_name, short_name, tokenize='trigram', content='', contentless_delete=1, detail='none');")
                rows = db.execute('SELECT COUNT(*) FROM exclusions').fetchone()[0]
                S.ensure_schema(db)
                self.assertIn('103 BRONETANKOVY REMONTNY ZAVOD PAO', hits(db, 'jointstock103arsenal'))
                self.assertEqual(marked(db), [('exclusions', sha, loaded), ('exclusions_xref', sha, loaded)])
                self.assertEqual(db.execute('SELECT COUNT(*) FROM exclusions').fetchone()[0], rows)
                self.assertFalse(S.add_xref_index(db), 'a current index is left alone')
            finally:
                db.close()


class BadRecordTests(unittest.TestCase):
    """Wave 1 (group 9): one bad UEI or unreadable record in a day's extract used to roll that day back, and
    every later run retried the same day, so vendor updates stopped for good."""

    def day_extract_text(self, records):
        return '{"totalRecords": %d, "entityData": [%s]}' % (len(records), ', '.join(records))

    def apply_day(self, tmp, text):
        db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
        path = Path(tmp) / 'day.json'

        class Client(FakeClient):
            def extract(self, filters, destination):
                self.calls.append(filters)
                if filters.get('updateDate') == '12/20/2026':
                    destination.write_text(text)
                    return destination
                return write_extract(destination, [])
        db = sqlite3.connect(db_path, isolation_level=None)
        try:
            with mock.patch.object(S, 'eastern_yesterday', return_value='2026-12-20'):
                return db_path, S.apply_days(db, Client({}), Path(tmp))
        finally:
            db.close()

    def test_one_bad_uei_is_quarantined_and_the_day_still_applies(self):
        renamed = api_entity(registration={'legalBusinessName': 'ZEBRA RENAMED HOLDINGS LLC', 'lastUpdateDate': '2026-12-20'})
        bad = api_entity(uei='NOT A UEI', registration={'legalBusinessName': 'BAD UEI LLC', 'cageCode': '1ABC2'})
        with tempfile.TemporaryDirectory() as tmp:
            db_path, days = self.apply_day(tmp, self.day_extract_text([json.dumps(bad), json.dumps(renamed)]))
            self.assertEqual([(d['date'], d['applied'], d['quarantined']) for d in days], [('2026-12-19', 0, 0), ('2026-12-20', 1, 1)])
            self.assertEqual(entity_rows(db_path)[0]['legal_business_name'], 'ZEBRA RENAMED HOLDINGS LLC')
            db = sqlite3.connect(db_path)
            self.assertEqual(db.execute("SELECT updates_through FROM extract_status WHERE kind='entities'").fetchone()[0], '2026-12-20')
            self.assertEqual(db.execute("SELECT uei, cage_code, legal_business_name, reason FROM entity_quarantine WHERE reason LIKE 'entity_api_%'").fetchall(),
                             [('NOT A UEI', '1ABC2', 'BAD UEI LLC', 'entity_api_invalid_uei')])
            self.assertEqual(db.execute("SELECT quarantined_rows FROM entity_api_runs WHERE update_date='2026-12-20'").fetchone()[0], 1)
            db.close()

    def test_unreadable_record_is_skipped_and_a_later_good_record_clears_it(self):
        broken = '{"entityRegistration": {"ueiSAM": "ABCDEFGHJKL1", "legalBusinessName": "BROKEN JSON LLC", "publicDisplayFlag": tru}}'
        renamed = api_entity(registration={'legalBusinessName': 'ZEBRA RENAMED HOLDINGS LLC', 'lastUpdateDate': '2026-12-20'})
        with tempfile.TemporaryDirectory() as tmp:
            db_path, days = self.apply_day(tmp, self.day_extract_text([broken, json.dumps(renamed)]))
            self.assertEqual((days[-1]['extract_rows'], days[-1]['applied'], days[-1]['quarantined']), (2, 1, 1))
            db = sqlite3.connect(db_path, isolation_level=None)
            self.assertEqual(db.execute("SELECT uei, legal_business_name, reason FROM entity_quarantine WHERE reason LIKE 'entity_api_%'").fetchall(),
                             [('ABCDEFGHJKL1', 'BROKEN JSON LLC', 'entity_api_unreadable_record')])
            # The next day's extract has a readable record for it: the note goes.
            fixed = api_entity(uei='ABCDEFGHJKL1', registration={'legalBusinessName': 'BROKEN JSON LLC', 'cageCode': '9ZZZ9'})
            path = write_extract(Path(tmp) / 'next.json.gz', [fixed])
            db.execute('BEGIN')
            self.assertEqual(S.apply_extract(db, path)['applied'], 1)
            db.execute('COMMIT')
            self.assertEqual(db.execute("SELECT COUNT(*) FROM entity_quarantine WHERE reason LIKE 'entity_api_%'").fetchone()[0], 0)
            db.close()

    def test_mostly_bad_extract_is_refused_and_the_day_rolled_back(self):
        renamed = api_entity(registration={'legalBusinessName': 'ZEBRA RENAMED HOLDINGS LLC', 'lastUpdateDate': '2026-12-20'})
        bad = [json.dumps(api_entity(uei=f'BAD{i}')) for i in range(6)]
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, '6 of 7 extract records unreadable.*refusing'):
                self.apply_day(tmp, self.day_extract_text(bad + [json.dumps(renamed)]))
            db_path = Path(tmp) / 'db' / 'sam-entities.sqlite'
            self.assertEqual(entity_rows(db_path)[0]['legal_business_name'], 'JLBB ENTERPRISES LLC', 'nothing of the day applied')
            db = sqlite3.connect(db_path)
            self.assertEqual(db.execute("SELECT updates_through FROM extract_status WHERE kind='entities'").fetchone()[0], '2026-12-19')
            self.assertEqual(db.execute("SELECT COUNT(*) FROM entity_quarantine WHERE reason LIKE 'entity_api_%'").fetchone()[0], 0)
            db.close()

    def test_bad_row_limit(self):
        self.assertEqual([S.bad_row_limit(n) for n in (0, 7, 499, 1000, 4000, 900_000)], [5, 5, 5, 10, 40, 50])
        self.assertEqual(S.bad_row_limit(830_000, S.BACKFILL_QUARANTINE_MAX_ROWS), 1000)

    def test_stream_yields_a_bad_record_across_chunks(self):
        good = json.dumps(api_entity(uei='ABCDEFGHIJK0'))
        text = '{"totalRecords": 3, "entityData": [%s, {"entityRegistration": {"ueiSAM": "ABCDEFGHIJK1", "x": "a}b\\"c", "y": nope}}, %s]}' % (good, good)
        for chunk in (5, 7, 4096):
            got = list(A.iter_extract(io.StringIO(text), chunk_size=chunk))
            self.assertEqual(len(got), 3)
            self.assertIsInstance(got[1], A.BadRecord)
            self.assertEqual((got[1].uei, got[1].reason), ('ABCDEFGHIJK1', 'unreadable_record'))
            self.assertEqual(got[2]['entityRegistration']['ueiSAM'], 'ABCDEFGHIJK0')


WAL_WRITER = r"""
import importlib.util, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('sam_entities_sync_writer', sys.argv[1])
S = importlib.util.module_from_spec(spec)
spec.loader.exec_module(S)
db = S.connect_writer(Path(sys.argv[2]))
db.execute('PRAGMA cache_size=10')  # spill to the file mid-transaction, as the 170,000-row exclusions swap does
db.execute('BEGIN IMMEDIATE')
db.execute('CREATE TABLE IF NOT EXISTS filler (x)')
db.executemany('INSERT INTO filler VALUES (?)', (('x' * 300,) for _ in range(20000)))
db.execute("UPDATE extract_status SET row_count = 424242 WHERE kind = 'exclusions'")
print('writing', flush=True)
sys.stdin.readline()
db.execute('COMMIT')
S.close_writer(db)
print('committed', flush=True)
"""


class WalReaderTests(unittest.TestCase):
    """Wave 1 (group 9): the copy used the DELETE journal with a 5 s reader wait, so the daily exclusions swap
    (one long write transaction) could answer readers "database is locked". WAL keeps readers going, the
    read-only query server must still read it, and the answer cache must still clear on a WAL commit."""

    COUNT_SQL = {'sql': "SELECT row_count FROM extract_status WHERE kind = 'exclusions'", 'params': []}

    def server_for(self, db_path):
        TestClient = __import__('starlette.testclient', fromlist=['TestClient']).TestClient
        with mock.patch.dict(os.environ, {'SAM_ENTITIES_DB': str(db_path), 'SAM_ENTITIES_BUSY_TIMEOUT_MS': '2000'}):
            spec = importlib.util.spec_from_file_location('sam_entities_server_wal', ROOT / 'deploy/origin/sam-entities/server.py')
            server = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(server)
        return server, TestClient(server.app)

    def count(self, client):
        response = client.post('/query', json=self.COUNT_SQL)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['results'][0]['row_count'], response.headers['x-answer-cache']

    def test_build_and_daily_writers_leave_a_wal_copy_with_its_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            names = sorted(p.name for p in db_path.parent.iterdir())
            self.assertEqual(names, ['sam-entities.sqlite', 'sam-entities.sqlite-shm', 'sam-entities.sqlite-wal'])
            self.assertEqual(Path(f'{db_path}-wal').stat().st_size, 0, 'checkpointed before the swap')
            with contextlib.closing(sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)) as ro:
                self.assertEqual(ro.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
            db = S.connect_writer(db_path)
            db.execute("UPDATE extract_status SET row_count = 7 WHERE kind = 'exclusions'")
            S.close_writer(db)
            self.assertTrue(Path(f'{db_path}-wal').exists() and Path(f'{db_path}-shm').exists(), 'closing keeps the WAL files')
            # A rebuild swaps in a new file with its own (empty) WAL files; the old file's are never paired with it.
            before = db_path.stat().st_ino
            build_again = (FIXTURES / 'entities.dat', {'file_name': 'f2', 'file_date': '2026-11-05', 'source_url': 'u'})
            with mock.patch.dict(os.environ, {'SAM_ENTITIES_ALLOW_SMALL': '1'}), mock.patch.object(S, 'MIN_BACKFILL_ACTIVE', 0):
                S.build_base(db_path, FakeClient({'A': [], 'E': []}), Path(tmp), entities=build_again,
                             exclusions=(FIXTURES / 'exclusions_v2_26283_slice.csv', {'file_name': 'g2', 'file_date': '2026-11-05', 'source_url': 'u'}))
            self.assertNotEqual(db_path.stat().st_ino, before)
            self.assertEqual(sorted(p.name for p in db_path.parent.iterdir()), names, 'no .new files left')
            with contextlib.closing(sqlite3.connect(f'file:{db_path}?mode=ro', uri=True)) as ro:
                self.assertNotEqual(ro.execute("SELECT row_count FROM extract_status WHERE kind='exclusions'").fetchone()[0], 7)
                self.assertEqual(ro.execute("SELECT file_name FROM extract_status WHERE kind='entities'").fetchone()[0], 'f2')

    def test_answer_cache_clears_after_a_wal_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            _server, client = self.server_for(db_path)
            with client:
                first, _ = self.count(client)
                self.assertEqual(self.count(client), (first, 'hit'))
                db = S.connect_writer(db_path)
                db.execute('BEGIN IMMEDIATE')
                db.execute("UPDATE extract_status SET row_count = 99 WHERE kind = 'exclusions'")
                self.assertEqual(self.count(client), (first, 'hit'), 'not committed yet')
                db.execute('COMMIT')
                db.close()  # no checkpoint: the commit is only in the -wal file
                self.assertEqual(self.count(client), (99, 'miss'))
                self.assertEqual(self.count(client), (99, 'hit'))

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'file modes do not bind root')
    def test_answer_cache_keeps_answers_in_a_read_only_folder(self):
        # As in the query server's container. PRAGMA data_version changed on every read there, so nothing was ever kept.
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            folder = db_path.parent
            try:
                for path in folder.iterdir():
                    path.chmod(0o444)
                folder.chmod(0o555)
                _server, client = self.server_for(db_path)
                with client:
                    first, how = self.count(client)
                    self.assertEqual(how, 'miss')
                    self.assertEqual(self.count(client), (first, 'hit'))
                    self.assertEqual(self.count(client), (first, 'hit'))
            finally:
                folder.chmod(0o755)
                for path in folder.iterdir():
                    path.chmod(0o644)

    @unittest.skipIf(hasattr(os, 'geteuid') and os.geteuid() == 0, 'file modes do not bind root')
    def test_read_only_server_answers_during_a_long_write(self):
        import subprocess
        import time
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            writer = subprocess.Popen([sys.executable, '-c', WAL_WRITER, str(ROOT / 'deploy/origin/sam-entities/sync.py'), str(db_path)],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            folder = db_path.parent
            try:
                self.assertEqual(writer.stdout.readline().strip(), 'writing')
                # As in the query server's container: its data folder and files are read-only to it.
                for path in folder.iterdir():
                    path.chmod(0o444)
                folder.chmod(0o555)
                _server, client = self.server_for(db_path)
                with client:
                    started = time.monotonic()
                    before, _ = self.count(client)
                    self.assertNotEqual(before, 424242)
                    self.assertLess(time.monotonic() - started, 1.5, 'the reader did not wait for the writer')
                    writer.stdin.write('commit\n')
                    writer.stdin.flush()
                    self.assertEqual(writer.stdout.readline().strip(), 'committed')
                    self.assertEqual(self.count(client), (424242, 'miss'))
                    health = client.get('/health')
                    self.assertEqual(health.status_code, 200, health.text)
            finally:
                folder.chmod(0o755)
                for path in folder.iterdir():
                    path.chmod(0o644)
                writer.kill()
                writer.wait()
                writer.stdin.close()
                writer.stdout.close()


class GatewayTests(unittest.TestCase):
    def test_entity_query_bodies_stay_in_memory(self):
        # Wave 1 (group 9): nginx's default 16k body buffer wrote larger entity/exclusion queries to disk.
        import re
        text = (ROOT / 'deploy/origin/gateway.conf.template').read_text()
        block = re.search(r'location = /entities/query \{(.*?)\n    \}', text, re.S).group(1)
        self.assertRegex(block, r'\n\s*client_body_buffer_size 128k;')
        server = text.split('server_name sam-history-origin.1102tools.com;', 1)[1]
        self.assertIn('client_max_body_size 128k;', server.split('location', 1)[0], 'the buffer holds the largest allowed body')


class ExclusionCopyTests(unittest.TestCase):
    """Exclusions on the origin copy: keyless, never held back by the entity updates, and indexed as D1 indexes them."""

    def test_exclusions_refresh_without_an_api_key_and_before_a_failed_entity_rebuild(self):
        # Exclusions move off D1 with no fallback, so a stuck entity rebuild (a new monthly file whose extract
        # SAM.gov has not finished) or a missing SAM_API_KEY must not leave the exclusions on an old file.
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            newer_monthly = {'file_name': 'SAM_PUBLIC_UTF-8_MONTHLY_V2_20261206.ZIP', 'file_date': '2026-12-06', 'source_url': 'u'}
            newer_exclusions = {'file_name': 'SAM_Exclusions_Public_Extract_V2_26355.ZIP', 'file_date': '2026-12-21', 'source_url': 'u'}

            def newest(kind):
                return newer_monthly if kind == 'entities' else newer_exclusions

            def download(metadata, destination):  # SAM.gov's public ZIP: one CSV named like the file
                with zipfile.ZipFile(destination, 'w') as archive:
                    archive.write(FIXTURES / 'exclusions_v2_26283_firms.csv', metadata['file_name'][:-4] + '.CSV')

            def file_date():
                with contextlib.closing(sqlite3.connect(db_path)) as db:
                    return db.execute("SELECT file_date FROM extract_status WHERE kind='exclusions'").fetchone()[0]

            with mock.patch.dict(os.environ, {'SAM_ENTITIES_ALLOW_SMALL': '1'}), \
                    mock.patch.object(S.L, 'newest', side_effect=newest), mock.patch.object(S.L, 'download', side_effect=download), \
                    mock.patch.object(S, 'build_base', side_effect=RuntimeError('extract not ready')):
                output = {}
                with self.assertRaisesRegex(RuntimeError, 'extract not ready'):
                    S.daily(db_path, FakeClient({}), Path(tmp), output)
                self.assertEqual(output['exclusions'].get('rows'), 60, output['exclusions'])
                self.assertEqual(file_date(), '2026-12-21')
                # No key at all: the exclusions still refresh; the entity part fails the run.
                newer_exclusions.update(file_name='SAM_Exclusions_Public_Extract_V2_26356.ZIP', file_date='2026-12-22')
                with self.assertRaisesRegex(RuntimeError, 'SAM_API_KEY is not set'):
                    S.daily(db_path, None, Path(tmp))
                self.assertEqual(file_date(), '2026-12-22')
            with contextlib.closing(sqlite3.connect(db_path)) as db:
                status = db.execute("SELECT sha256, loaded_at FROM extract_status WHERE kind='exclusions'").fetchone()
                self.assertEqual(db.execute("SELECT source_sha, source_loaded_at FROM name_index_status WHERE kind='exclusions'").fetchone(), status)

    def test_a_failed_exclusions_refresh_still_lets_the_entity_days_run_and_fails_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            same_monthly = {'file_name': 'SAM_PUBLIC_UTF-8_MONTHLY_V2_20261005.ZIP', 'file_date': '2026-10-05', 'source_url': 'u'}
            with mock.patch.object(S.L, 'newest', return_value=same_monthly), \
                    mock.patch.object(S, 'refresh_exclusions', side_effect=ValueError('Only 12 exclusions; refusing to replace data')), \
                    mock.patch.object(S, 'apply_days', return_value=[{'date': '2026-12-20'}]) as days:
                output = {}
                with self.assertRaisesRegex(RuntimeError, 'Exclusions refresh failed: Only 12'):
                    S.daily(db_path, FakeClient({}), Path(tmp), output)
            self.assertEqual(days.call_count, 1)
            self.assertEqual(output['entity_days'], [{'date': '2026-12-20'}])
            self.assertIn('refusing', output['exclusions']['error'])

    def test_status_reports_the_exclusions_file_date_and_runs_keyless(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path, _ = build(tmp, FakeClient({'A': [], 'E': []}))
            env = {'SAM_ENTITIES_DB': str(db_path), 'SAM_API_KEY': '', 'SAM_API_KEY_FILE': ''}
            unchanged = {'file_name': 'SAM_Exclusions_Public_Extract_V2_26283.ZIP', 'file_date': '2026-10-10', 'source_url': 'u'}
            with mock.patch.dict(os.environ, env), mock.patch.object(S.L, 'newest', return_value=unchanged), \
                    contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                S.main(['--daily'])
            report = json.loads((Path(tmp) / 'status.json').read_text())
            self.assertEqual((report['ok'], report['exclusions_file_date'], report['api_requests']), (False, '2026-10-10', 0))
            self.assertEqual(report['exclusions'], {'skipped': 'source unchanged', 'file_name': unchanged['file_name']})
            self.assertIn('SAM_API_KEY is not set', report['error'])


class ExclusionParityTests(unittest.TestCase):
    """The origin copy's exclusions and name index against the D1 loader's, built from the same rows
    (tests/sam_exclusion_parity_dbs.py; deploy/sam-gov/test/exclusion-origin.test.ts compares the Worker's answers)."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('sam_exclusion_parity_dbs', ROOT / 'tests/sam_exclusion_parity_dbs.py')
        cls.parity = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.parity)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.built = cls.parity.build(Path(cls.tmp.name))
        spec = importlib.util.spec_from_file_location('sam_entities_server', ROOT / 'deploy/origin/sam-entities/server.py')
        cls.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.server)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_rows_and_name_index_match_the_d1_copy(self):
        origin, d1, names = (sqlite3.connect(self.built[k]) for k in ('origin', 'd1', 'names'))
        try:
            columns = ','.join(r[1] for r in d1.execute('PRAGMA table_info(exclusions)'))
            rows = lambda db: sorted(db.execute(f'SELECT {columns} FROM exclusions').fetchall())  # noqa: E731
            self.assertEqual(rows(origin), rows(d1))
            self.assertEqual(len(rows(origin)), 78)
            for name in ['2msolutions', 'coronado', 'robertedwardjones', 'robertjones', 'gueringer', '0day', '101dayscampaign',
                         '247express', '1111lifestyle', 'jlbbenterprises', 'robert', 'pharmacy', 'xyzzy']:
                match = trigrams(name)
                ids = lambda db, index: sorted(r[0] for r in db.execute(  # noqa: E731
                    f'SELECT exclusion_id FROM exclusions WHERE rowid IN (SELECT rowid FROM {index} WHERE exclusions_name_index MATCH ?)', (match,)))
                d1.execute('ATTACH DATABASE ? AS n', (self.built['names'],))
                try:
                    from_d1 = ids(d1, 'n.exclusions_name_index')
                finally:
                    d1.execute('DETACH DATABASE n')
                with self.subTest(name=name):
                    self.assertEqual(ids(origin, 'exclusions_name_index'), from_d1)
                    self.assertEqual(bool(from_d1), name != 'xyzzy', 'every fixture name but the made-up one is found')
        finally:
            for db in (origin, d1, names):
                db.close()

    def test_query_server_answers_every_statement_the_worker_sends_for_exclusions(self):
        # Kept current by exclusion-origin.test.ts: each distinct statement the origin path sent.
        statements = json.loads((ROOT / 'deploy/sam-gov/test/fixtures/exclusion-origin-sql.json').read_text())
        self.assertGreater(len(statements), 10)
        plain = sqlite3.connect(self.built['origin'])
        conn = self.server.connect(self.built['origin'])
        try:
            for item in statements:
                with self.subTest(sql=item['sql'][:120]):
                    # The size and shape checks a real request passes first ("Last, First" exclusion names once
                    # exceeded the SQL length limit: HTTP 400 on every such search).
                    self.server.validate_statement({'sql': item['sql'], 'params': item['params']})
                    [out] = self.server.run_statements(conn, [(item['sql'], item['params'])], item['batch'])
                    cursor = plain.execute(item['sql'], item['params'])
                    names = [d[0] for d in cursor.description]
                    self.assertEqual(out['results'], [dict(zip(names, row)) for row in cursor.fetchall()])
        finally:
            conn.close()
            plain.close()

    def test_query_server_answers_every_statement_the_worker_sends_for_entities(self):
        # Kept current by entity-origin-sql.test.ts: each distinct statement search_entities sent the origin.
        # 1.3.49's name search counted matched_keys without reading a column, which the authorizer refused (HTTP 400).
        statements = json.loads((ROOT / 'deploy/sam-gov/test/fixtures/entity-origin-sql.json').read_text())
        self.assertGreater(len(statements), 20)
        self.assertTrue(any('FROM matched_keys LIMIT' in item['sql'] for item in statements))
        plain = sqlite3.connect(self.built['origin'])
        conn = self.server.connect(self.built['origin'])
        try:
            for item in statements:
                with self.subTest(sql=item['sql'][:120]):
                    # The size and shape checks a real request passes first ("Last, First" exclusion names once
                    # exceeded the SQL length limit: HTTP 400 on every such search).
                    self.server.validate_statement({'sql': item['sql'], 'params': item['params']})
                    [out] = self.server.run_statements(conn, [(item['sql'], item['params'])], item['batch'])
                    cursor = plain.execute(item['sql'], item['params'])
                    names = [d[0] for d in cursor.description]
                    self.assertEqual(out['results'], [dict(zip(names, row)) for row in cursor.fetchall()])
        finally:
            conn.close()
            plain.close()

    def test_query_server_answers_the_status_count_of_missing_quarantined_registrations(self):
        # get_data_status counts only skipped registrations missing from the copy (wave 3: 4 skipped, 3 back from the
        # API). Its SQL, read from the Worker source, must pass the origin query server's authorizer.
        source = (ROOT / 'deploy/sam-gov/src/exclusion-tools.ts').read_text()
        sql = re.search(r'const MISSING_QUARANTINE_SQL = "([^"]+)";', source).group(1)
        path = Path(self.tmp.name) / 'status-copy.sqlite'
        shutil.copy(self.built['origin'], path)
        plain = sqlite3.connect(path)
        try:
            present = plain.execute('SELECT uei FROM entities LIMIT 1').fetchone()[0]
            plain.executemany('INSERT INTO entity_quarantine VALUES (?,?,?,?)',
                              [(present, '', 'IN THE COPY', 'ambiguous_merged_registration'), ('RC9LFKC1MFU3', '', 'MISSING', 'ambiguous_merged_registration')])
            plain.commit()
        finally:
            plain.close()
        conn = self.server.connect(str(path))
        try:
            self.server.validate_statement({'sql': sql, 'params': []})
            [out] = self.server.run_statements(conn, [(sql, [])], False)
            self.assertEqual(out['results'], [{'missing': 1}])
        finally:
            conn.close()

    def test_authorizer_still_refuses_other_tables_schema_and_writes(self):
        plain = sqlite3.connect(self.built['origin'])
        tables = {r[0] for r in plain.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
        plain.close()
        self.assertFalse(tables & self.server.WORKER_CTES, 'no CTE name the authorizer allows is a real table')
        conn = self.server.connect(self.built['origin'])
        try:
            for sql in ['SELECT 1 FROM sqlite_master', 'SELECT name FROM sqlite_master', 'SELECT COUNT(*) FROM sqlite_schema',
                        'SELECT 1 FROM sqlite_stat1', 'PRAGMA table_info(entities)', 'SELECT * FROM pragma_table_info(\'entities\')',
                        "ATTACH DATABASE ':memory:' AS x", 'DELETE FROM entities', 'CREATE TABLE matched_keys (x)',
                        'WITH matched_keys AS (SELECT name FROM sqlite_master) SELECT 1 FROM matched_keys']:
                with self.subTest(sql=sql), self.assertRaises(self.server.ClientQueryError):
                    self.server.run_statements(conn, [(sql, [])], False)
        finally:
            conn.close()


class ClientTests(unittest.TestCase):
    KEY = 'SECRETKEY1234567890'

    def test_errors_never_carry_the_key(self):
        def opener(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 403, 'Forbidden', {}, io.BytesIO(f'bad key {self.KEY}'.encode()))
        client = A.ExtractClient(self.KEY, opener=opener, sleep=lambda s: None)
        with self.assertRaises(A.ExtractError) as caught:
            client.request({'updateDate': '12/18/2026'})
        self.assertNotIn(self.KEY, str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    def test_request_cap_and_quota_reserve_stop_the_run(self):
        class Response(io.BytesIO):
            headers = {'X-RateLimit-Remaining': '100'}
        client = A.ExtractClient(self.KEY, max_requests=1, opener=lambda r, t: Response(b'url ...&token=abc123 in some time'), sleep=lambda s: None)
        self.assertEqual(client.request({}), 'abc123')
        with self.assertRaisesRegex(A.ExtractError, 'cap of 1'):
            client.request({})
        client.max_requests = 9
        with self.assertRaisesRegex(A.ExtractError, 'reserve'):
            client.request({})

    def test_download_waits_until_the_file_is_ready(self):
        ready = gzip.compress(b'{"totalRecords":0,"entityData":[]}')
        replies = [io.BytesIO(b'Extract file is not ready yet'), io.BytesIO(ready)]
        for reply in replies:
            reply.headers = {}
        client = A.ExtractClient(self.KEY, opener=lambda r, t: replies.pop(0), sleep=lambda s: None)
        with tempfile.TemporaryDirectory() as tmp:
            path = client.download('tok', Path(tmp) / 'x.json.gz')
            self.assertEqual(path.read_bytes(), ready)
        self.assertEqual(client.requests, 2)

    def test_download_keeps_polling_while_sam_says_file_processing_in_progress(self):
        # SAM.gov answers a download poll for an unfinished extract with HTTP 400 errorCode FSP
        # (seen on the first full build); that is "not ready yet", not a failure.
        ready = gzip.compress(b'{"totalRecords":0,"entityData":[]}')
        fsp = (b'{"detail":"File Processing in Progress. Please check again later ","errorCode":"FSP",'
               b'"httpStatus":"400","title":"Extract File Generation is Still in Progress","type":"Still in Progress"}')
        calls = []

        def opener(request, timeout):
            calls.append(request)
            if len(calls) < 3:
                raise urllib.error.HTTPError(request.full_url, 400, 'Bad Request', {}, io.BytesIO(fsp))
            reply = io.BytesIO(ready)
            reply.headers = {}
            return reply
        slept = []
        client = A.ExtractClient(self.KEY, opener=opener, sleep=slept.append, poll_seconds=7)
        with tempfile.TemporaryDirectory() as tmp:
            path = client.download('tok', Path(tmp) / 'x.json.gz')
            self.assertEqual(path.read_bytes(), ready)
        self.assertEqual(client.requests, 3)
        self.assertEqual(slept, [7, 7])

    def test_other_http_400_still_fails_and_fsp_past_the_wait_limit_stops(self):
        def bad(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 400, 'Bad Request', {}, io.BytesIO(b'{"errorCode":"400","detail":"Invalid token"}'))
        client = A.ExtractClient(self.KEY, opener=bad, sleep=lambda s: None)
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(A.ExtractError, 'HTTP 400'):
            client.download('tok', Path(tmp) / 'x.json.gz')
        self.assertEqual(client.requests, 1)

        def fsp(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 400, 'Bad Request', {}, io.BytesIO(b'{"errorCode":"FSP","title":"Extract File Generation is Still in Progress"}'))
        client = A.ExtractClient(self.KEY, opener=fsp, sleep=lambda s: None, max_wait_seconds=0)
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(A.ExtractError, 'not ready in time'):
            client.download('tok', Path(tmp) / 'x.json.gz')


@unittest.skipUnless(importlib.util.find_spec('starlette'), 'starlette not installed')
class QueryServerTests(unittest.TestCase):
    """The query server must answer the Worker's entity SQL and nothing that writes or leaves its tables."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('sam_entities_server', ROOT / 'deploy/origin/sam-entities/server.py')
        cls.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.server)
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db_path, _ = build(cls.tmp.name, FakeClient({'A': [api_entity()], 'E': []}))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_sql(self, sql, params=(), batch=False):
        conn = self.server.connect(str(self.db_path))
        try:
            return self.server.run_statements(conn, [(sql, list(params))], batch)
        finally:
            conn.close()

    def test_entity_search_shapes_are_allowed(self):
        sql = """WITH matches AS NOT MATERIALIZED (SELECT e.rowid AS matched_rowid, e.* FROM entities e WHERE e.uei = ?
          AND NOT EXISTS(SELECT 1 FROM public_refresh_runs WHERE kind='entities' AND state='applying'))
          SELECT (SELECT json_group_array(json_object('uei', uei)) FROM matches) AS records,
          (SELECT COUNT(*) FROM json_each(coalesce(json_extract((SELECT record_json FROM matches), '$.coreData.businessTypes.sbaBusinessTypeList'), '[]'))) AS sba,
          s.* FROM extract_status s WHERE s.kind='entities'"""
        [out] = self.run_sql(sql, [BASE_UEI], batch=True)
        row = out['results'][0]
        self.assertEqual(json.loads(row['records']), [{'uei': BASE_UEI}])
        self.assertEqual((row['sba'], row['updates_through']), (2, '2026-12-19'))
        [hits] = self.run_sql("SELECT s.source_sha, (SELECT json_group_array(rowid) FROM (SELECT rowid FROM entities_name_index WHERE entities_name_index MATCH ? LIMIT 5)) AS ids FROM name_index_status s WHERE s.kind='entities'", [MATCH_JLBB])
        self.assertEqual(len(json.loads(hits['results'][0]['ids'])), 1)
        self.assertTrue(self.run_sql("SELECT uei FROM exclusions LIMIT 1")[0]['results'])

    def test_writes_schema_and_other_files_are_refused(self):
        for sql in ["DELETE FROM entities", "SELECT name FROM sqlite_master", "ATTACH DATABASE '/tmp/x' AS x",
                    "PRAGMA table_info(entities)", "CREATE TABLE t(x)", "SELECT load_extension('x')"]:
            with self.subTest(sql=sql), self.assertRaises((self.server.ClientQueryError, sqlite3.Error)):
                self.run_sql(sql)


if __name__ == '__main__':
    unittest.main()


def test_busy_lock_skips_cleanly(tmp_path, capsys):
    """While a longer run (the monthly rebuild) holds the lock, a timer run exits 0 instead of failing."""
    lock = tmp_path / 'sync.lock'
    with S.locked(lock):
        with pytest.raises(SystemExit) as stop:
            with S.locked(lock):
                pass
    assert stop.value.code == 0
    assert 'skipped' in capsys.readouterr().out
