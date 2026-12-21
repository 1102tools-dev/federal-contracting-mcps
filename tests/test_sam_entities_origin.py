"""Origin entity copy: SAM.gov Entity Management API records over the monthly public file.

Each test names the sweep finding (December 2026) it guards. Real SAM.gov rows from
tests/fixtures/sam_public; API records are built in the API's own shape.
"""
import gzip
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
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
        with self.assertRaises(ValueError):
            A.api_row(api_entity(registration={'registrationDate': '05/14/2019'}))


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
