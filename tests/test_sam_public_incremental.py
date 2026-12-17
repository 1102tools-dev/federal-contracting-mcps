import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import load_sam_public as loader
import sam_public_incremental as incremental
from test_sam_public_loader import SQLiteD1


class Incremental(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)/'public.csv';self.path.write_text('public')
        self.db=SQLiteD1()
        self.db.execute_file(loader.table_sql('entities')+loader.table_sql('exclusions')+[loader.STATUS_SQL])
        self.metadata=dict(file_name='public.csv',file_date='2026-10-11',source_url='https://sam.gov/public')
    def tearDown(self):self.db.db.close();self.tmp.cleanup()
    def entity(self,uei='ABCDEF123456',cage='12345',date='2026-10-11',naics=None):
        return dict(uei=uei,cage_code=cage,legal_business_name='Example',registration_date=date,naics_codes=naics or ['541611'],business_type_codes=['A2'],sba_business_type_codes=[],record_json={'date':date})
    def seed(self,kind,rows):
        prepared=Path(self.tmp.name)/'seed.sqlite'
        with patch(('sam_entity_extract' if kind=='entities' else 'sam_exclusion_extract')+'.iter_rows',return_value=iter(rows)):
            loader.prepare(kind,self.path,prepared)
        local=sqlite3.connect(prepared)
        tables=[kind]+(['entity_naics','entity_business_types','entity_sba_certs','entity_naics_sorted'] if kind=='entities' else [])
        for table in tables:
            data=local.execute(f'SELECT * FROM {table}').fetchall()
            for row in data:self.db.db.execute(f'INSERT INTO {table} VALUES ({",".join("?" for _ in row)})',row)
        local.close()
        self.db.db.execute('INSERT INTO extract_status(kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES (?,?,?,?,?,?,?,?,?)',(kind,self.metadata['file_name'],self.metadata['file_date'],self.metadata['source_url'],'old',len(rows),loader.file_sha256(self.path),1,1))
        self.db.db.commit()
    def run_load(self,kind,rows,**options):
        with patch(('sam_entity_extract' if kind=='entities' else 'sam_exclusion_extract')+'.iter_rows',return_value=iter(rows)):
            return incremental.incremental_load(self.db,kind,self.path,self.metadata,True,**options)
    def test_unchanged_entity_performs_zero_database_writes(self):
        rows=[self.entity()];self.seed('entities',rows)
        with patch.object(self.db,'execute_file') as ddl,patch.object(self.db,'atomic') as mutations:
            result=self.run_load('entities',rows)
        ddl.assert_not_called();mutations.assert_not_called()
        self.assertEqual(result['actual_record_writes'],0)
    def test_unchanged_legacy_exclusion_hash_does_not_backfill(self):
        rows=[{'exclusion_id':'SAM0001','name':'Example','record_json':{'entityName':'Example'}}];self.seed('exclusions',rows)
        with patch.object(self.db,'execute_file') as ddl,patch.object(self.db,'atomic') as mutations:
            result=self.run_load('exclusions',rows)
        ddl.assert_not_called();mutations.assert_not_called()
        self.assertEqual(result['delta']['unchanged'],1)
    def test_date_only_change_preserves_entity_id_and_children(self):
        self.seed('entities',[self.entity()])
        old=self.db.query('SELECT entity_id FROM entities')[0]['entity_id']
        children=self.db.query('SELECT * FROM entity_naics')
        statements=[];original=self.db.atomic
        def atomic(sql):statements.extend(sql);original(sql)
        with patch.object(self.db,'atomic',side_effect=atomic):result=self.run_load('entities',[self.entity(date='2026-10-12')])
        self.assertEqual(self.db.query('SELECT entity_id FROM entities')[0]['entity_id'],old)
        self.assertEqual(self.db.query('SELECT * FROM entity_naics'),children)
        self.assertFalse(any(s.startswith(('DELETE FROM entity_naics','DELETE FROM entity_business','INSERT INTO entity_naics','INSERT INTO entity_business')) for s in statements))
        self.assertEqual(result['delta']['changed'],1)
        self.assertEqual(self.db.query('SELECT state FROM public_refresh_runs')[0]['state'],'complete')
    def test_add_change_remove_and_membership_diffs(self):
        self.seed('entities',[self.entity(),self.entity(uei='REMOVE000001',cage='99999')])
        result=self.run_load('entities',[self.entity(naics=['541512']),self.entity(uei='NEWNEW000001',cage='54321')])
        self.assertEqual(result['delta'],dict(inserted=1,changed=1,removed=1,unchanged=0))
        self.assertEqual(self.db.query('SELECT COUNT(*) n FROM entities')[0]['n'],2)
        self.assertEqual(self.db.query('SELECT COUNT(*) n FROM entity_naics')[0]['n'],2)

    def test_covering_side_tables_stay_zero_drift_across_all_mutations(self):
        def make_ent(name='Alpha LLC', status='Active', state='VA', naics=None, sba=None, exit_date=None):
            sba_list=[{'sbaBusinessTypeCode':c,'certificationExitDate':exit_date} for c in (sba or [])]
            return dict(
                uei='UEI123456789', cage_code='1ABC2', legal_business_name=name,
                registration_status=status, state=state, country='USA',
                registration_date='2026-10-10', naics_codes=naics or ['541511','541512'],
                business_type_codes=['2X'], sba_business_type_codes=sba or ['A6'],
                record_json={'coreData':{'businessTypes':{'sbaBusinessTypeList':sba_list}}},
            )
        def assert_exact_parity():
            ents={r['entity_id']:r for r in self.db.query('SELECT * FROM entities')}
            exp_naics=sorted((r['code'], ents[r['entity_id']]['registration_status'] or '', ents[r['entity_id']]['legal_business_name'] or '', ents[r['entity_id']]['uei'] or '', r['entity_id'], ents[r['entity_id']]['state']) for r in self.db.query('SELECT * FROM entity_naics'))
            got_naics=sorted((r['code'], r['registration_status'], r['legal_business_name'], r['uei'], r['entity_id'], r['state']) for r in self.db.query('SELECT * FROM entity_naics_sorted'))
            self.assertEqual(got_naics, exp_naics)
            exp_sba=[]
            for r in self.db.query("SELECT * FROM entity_business_types WHERE kind='sba'"):
                e=ents[r['entity_id']]
                ed=loader.sba_exit_dates(e['record_json']).get(r['code'],'')
                exp_sba.append((r['code'], e['registration_status'] or '', ed, e['legal_business_name'] or '', e['uei'] or '', r['entity_id'], e['state']))
            got_sba=sorted((r['code'], r['registration_status'], r['exit_date'], r['legal_business_name'], r['uei'], r['entity_id'], r['state']) for r in self.db.query('SELECT * FROM entity_sba_certs'))
            self.assertEqual(got_sba, sorted(exp_sba))

        self.seed('entities', [make_ent(exit_date='2030-01-01')])
        assert_exact_parity()
        # Case-only rename + state change + exit date lapse + NAICS swap
        self.run_load('entities', [make_ent(name='ALPHA LLC', status='Active', state='CA', naics=['541511','541611'], sba=['A6','A9'], exit_date='2020-05-01')])
        assert_exact_parity()
        # Full rename + status flip + remove one SBA code
        self.run_load('entities', [make_ent(name='Beta Systems Inc', status='Inactive', state='TX', naics=['541611'], sba=['A9'], exit_date='')])
        assert_exact_parity()
        # Add a second entity, delete the first
        second=dict(make_ent(name='Gamma Corp', state='MD', naics=['541511'], sba=['XX'], exit_date='2032-12-31'), uei='UEI999999999', cage_code='9ZZZ9')
        self.run_load('entities', [second])
        assert_exact_parity()

    def test_covering_side_table_deletes_seek_full_primary_key(self):
        """Covering DELETEs must seek all 5 PK columns (NOCASE name), never scan a (code, status) partition."""
        old={f:None for f in loader.ENTITY_FIELDS}
        old.update(entity_id='e1',uei='UEI123456789',legal_business_name='Alpha LLC',registration_status='Active',state='VA',
                   naics_codes_json='["541511"]',business_type_codes_json='[]',sba_business_type_codes_json='["A6"]',record_json='{}')
        new=dict(old,legal_business_name='ALPHA LLC',naics_codes_json='["541512"]',sba_business_type_codes_json='["A9"]')
        indexes={'entities':[],'entity_naics':[],'entity_business_types':[],'entity_sba_certs':[],'entity_naics_sorted':[]}
        statements,_=incremental.record_delta('entities',old,new,loader.ENTITY_FIELDS,indexes,'h2')
        deletes=[s for s in statements if s.startswith(('DELETE FROM entity_sba_certs','DELETE FROM entity_naics_sorted'))]
        self.assertEqual(sorted(s.split()[2] for s in deletes),['entity_naics_sorted','entity_sba_certs'])
        db=sqlite3.connect(':memory:')
        db.executescript('\n'.join(s for s in loader.table_sql('entities') if 'entity_sba_certs' in s or 'entity_naics_sorted' in s))
        for sql in deletes:
            plan=' '.join(r[3] for r in db.execute('EXPLAIN QUERY PLAN '+sql))
            self.assertIn('legal_business_name=? AND uei=? AND entity_id=?',plan,sql)
        # The NOCASE predicate still removes exactly the stored row on a case-only rename.
        db.execute("INSERT INTO entity_naics_sorted VALUES ('541511','Active','Alpha LLC','UEI123456789','e1','VA')")
        db.execute("INSERT INTO entity_naics_sorted VALUES ('541511','Active','Alpha LLC','UEI123456789','e2','VA')")
        db.execute([s for s in deletes if 'entity_naics_sorted' in s][0])
        self.assertEqual(db.execute('SELECT entity_id FROM entity_naics_sorted').fetchall(),[('e2',)])
    def test_completed_refresh_replaces_quarantined_company_list(self):
        self.seed('entities',[self.entity()])
        def rows(skipped):
            def iter_rows(path,audit=None):
                audit.update(source_rows=2,rejected_rows=len(skipped),quarantined=skipped)
                return iter([self.entity(date='2026-10-12')])
            return iter_rows
        bad=dict(uei='BADBAD000001',cage_code='7WTV1',legal_business_name='Garbled LLC',reason='ambiguous_merged_registration')
        with patch('sam_entity_extract.iter_rows',side_effect=rows([bad,bad])):
            incremental.incremental_load(self.db,'entities',self.path,self.metadata,True)
        self.assertEqual(self.db.query('SELECT uei,legal_business_name FROM entity_quarantine'),[dict(uei='BADBAD000001',legal_business_name='Garbled LLC')])
        with patch('sam_entity_extract.iter_rows',side_effect=rows([])):
            incremental.incremental_load(self.db,'entities',self.path,dict(self.metadata,file_date='2026-11-01'),True)
        self.assertEqual(self.db.query('SELECT COUNT(*) n FROM entity_quarantine')[0]['n'],0)
    def test_oversized_legacy_record_is_read_alone(self):
        # Real 2026-10 rows list hundreds of NAICS codes (~111 KB projected), past the 80 KB batch budget.
        big=dict(self.entity('BIGBIG123456','54321'),record_json={'pad':'x'*60_000})
        self.seed('entities',[self.entity(),big])
        ids={r['uei']:r['entity_id'] for r in self.db.query('SELECT uei,entity_id FROM entities')}
        rows=list(incremental.projected_rows(self.db,'entities',[ids['ABCDEF123456'],ids['BIGBIG123456']],loader.ENTITY_FIELDS))
        self.assertEqual(sorted(r['uei'] for r in rows),['ABCDEF123456','BIGBIG123456'])
        with patch.object(incremental,'SINGLE_RECORD_BUDGET',100_000),self.assertRaisesRegex(ValueError,'bounded response budget'):
            list(incremental.projected_rows(self.db,'entities',[ids['BIGBIG123456']],loader.ENTITY_FIELDS))

    def test_oversized_registration_splits_children_before_main_row(self):
        # Real 2026-11 deltas reach 165 KB for entities listing hundreds of NAICS codes.
        many=[f'{n:06d}' for n in range(100000,101000)]
        self.seed('entities',[self.entity(),self.entity('BIGBIG123456','54321',naics=many[:500])])
        result=self.run_load('entities',[self.entity(),self.entity('BIGBIG123456','54321',date='2026-11-01',naics=many[400:]),self.entity('NEWNEW123456','67890',naics=many)])
        self.assertTrue(result['completed'])
        for uei,codes in [('BIGBIG123456',many[400:]),('NEWNEW123456',many)]:
            entity=self.db.query(f"SELECT entity_id FROM entities WHERE uei='{uei}'")[0]['entity_id']
            self.assertEqual(sorted(r['code'] for r in self.db.query(f"SELECT code FROM entity_naics WHERE entity_id='{entity}'")),codes)
        with patch.object(incremental,'split_record',wraps=incremental.split_record) as split:
            self.run_load('entities',[self.entity(),self.entity('BIGBIG123456','54321',naics=many[:200])])
        self.assertTrue(split.called)
        work=sqlite3.connect(':memory:');work.row_factory=sqlite3.Row
        work.execute('CREATE TABLE delta(seq INTEGER PRIMARY KEY,sql_json TEXT,units INTEGER,action TEXT)')
        key='x'*64
        statements=[f"INSERT INTO entities (entity_id) VALUES ('{key}');"]+[f"INSERT INTO entity_naics VALUES ('{key}','{c}');" for c in many]+["INSERT INTO public_record_hashes VALUES ('entities','x','x');"]
        work.execute('INSERT INTO delta(sql_json,units,action) VALUES (?,?,?)',(json.dumps(statements),len(statements),'inserted'))
        pieces=[p for p,_ in incremental.batches(work)]
        self.assertGreater(len(pieces),1)
        self.assertTrue(all(sum(len(s.encode())+1 for s in p)<=incremental.BATCH_BYTES for p in pieces[:-1]))
        self.assertTrue(all(s.startswith('INSERT OR IGNORE INTO entity_naics') for p in pieces[:-1] for s in p))
        self.assertEqual(pieces[-1],[statements[0],statements[-1]])

    def test_historical_account_writes_do_not_block_new_delta(self):
        self.seed('entities',[self.entity()]);self.db.target='remote'
        oracle=SimpleNamespace(db=self.db.db,total=0,round_limit=5000000,
            steps=[],rehearse=lambda *args: {},invalidate=lambda: None)
        with patch.object(incremental,'billing_period',return_value={'start':'2026-10-07T00:00:00+00:00','end':'2026-11-07T00:00:00+00:00'}),patch.object(incremental,'account_month_written',return_value=111_000_000),patch.object(self.db,'atomic',side_effect=RuntimeError('mutation reached')) as mutations:
            with self.assertRaisesRegex(RuntimeError,'mutation reached'):
                self.run_load('entities',[self.entity(date='2026-10-12')],oracle=oracle)
        mutations.assert_called_once()
    def test_entity_monthly_cap_still_blocks_before_mutations(self):
        self.seed('entities',[self.entity()])
        self.db.execute_file([incremental.BUDGET_SQL])
        period=incremental.dt.datetime.now(incremental.dt.timezone.utc).replace(day=1,hour=0,minute=0,second=0,microsecond=0).isoformat()
        self.db.db.execute('INSERT INTO public_write_budget VALUES (?,4000000,0)',(period,));self.db.db.commit()
        with patch.object(self.db,'atomic') as mutations:
            with self.assertRaisesRegex(ValueError,'Public refresh write allocation'):
                self.run_load('entities',[self.entity(date='2026-10-12')])
        mutations.assert_not_called()
    def test_exclusions_daily_cap_still_blocks_before_mutations(self):
        rows=[{'exclusion_id':'SAM0001','name':'Example','record_json':{'entityName':'Example'}}]
        self.seed('exclusions',rows)
        self.db.execute_file([incremental.DAILY_SQL])
        day=incremental.dt.datetime.now(incremental.dt.timezone.utc).date().isoformat()
        self.db.db.execute('INSERT INTO public_daily_budget VALUES (?,190000)',(day,));self.db.db.commit()
        with patch.object(self.db,'atomic') as mutations:
            with self.assertRaisesRegex(ValueError,'Public refresh write allocation'):
                self.run_load('exclusions',[dict(rows[0],name='Changed')])
        mutations.assert_not_called()
    def test_entire_delta_must_fit_diagnostic_limit(self):
        self.seed('entities',[self.entity()])
        with patch.object(self.db,'execute_file') as ddl,patch.object(self.db,'atomic') as mutations:
            with self.assertRaisesRegex(ValueError,'Entire delta estimate'):
                self.run_load('entities',[self.entity(date='2026-10-12')],diagnostic_max_writes=100)
        ddl.assert_not_called();mutations.assert_not_called()
    def test_partial_failure_is_gated_and_same_source_resumes(self):
        self.seed('entities',[self.entity()])
        rows=[self.entity(date='2026-10-12'),self.entity(uei='NEWNEW000001',cage='54321')]
        original=self.db.atomic
        def fail_records(sql):
            if any(s.startswith(('INSERT INTO entities (','UPDATE entities SET')) for s in sql):raise RuntimeError('bounded transaction failed')
            original(sql)
        with patch.object(self.db,'atomic',side_effect=fail_records):
            with self.assertRaisesRegex(RuntimeError,'bounded transaction failed'):self.run_load('entities',rows)
        self.assertEqual(self.db.query('SELECT state FROM public_refresh_runs')[0]['state'],'applying')
        with self.assertRaisesRegex(ValueError,'unexpired lease'):self.run_load('entities',rows)
        self.db.db.execute("UPDATE public_refresh_runs SET owner_expires_at='' ");self.db.db.commit()
        self.path.write_text('different')
        with self.assertRaisesRegex(ValueError,'identical source ZIP'):self.run_load('entities',rows)
        self.path.write_text('public')
        result=self.run_load('entities',rows)
        self.assertTrue(result['completed'])
        self.assertEqual(self.db.query('SELECT state FROM public_refresh_runs')[0]['state'],'complete')
    def test_remote_requires_exact_local_oracle_before_mutations(self):
        self.seed('entities',[self.entity()]);self.db.target='remote'
        with patch.object(self.db,'atomic') as mutations:
            with self.assertRaisesRegex(ValueError,'cost oracle'):self.run_load('entities',[self.entity(date='2026-10-12')])
        mutations.assert_not_called()
    def test_pk_and_changed_index_weights_counted(self):
        fields=loader.ENTITY_FIELDS
        old={f:None for f in fields};old.update(entity_id='stable',uei='ABC',naics_codes_json='[]',business_type_codes_json='[]',sba_business_type_codes_json='[]')
        new=dict(old,uei='DEF')
        sql,units=incremental.record_delta('entities',old,new,fields,{'entities':[{'entity_id'},{'uei'}],'entity_naics':[],'entity_business_types':[]},'hash')
        self.assertEqual(units,5)
        self.assertEqual(len(sql),2)
        self.assertNotIn('entity_id=',sql[0].split(' WHERE ')[0])

    def test_known_dba_partial_index_membership_costs_are_conservative(self):
        self.db.db.execute("DROP INDEX IF EXISTS entities_dba_name")
        self.db.db.execute("CREATE INDEX entities_dba_name ON entities(dba_name,registration_status,entity_id) WHERE dba_name IS NOT NULL AND dba_name<>''")
        indexes=incremental.index_columns(self.db,['entities','entity_naics','entity_business_types'])
        self.assertIn({'dba_name','registration_status','entity_id'},indexes['entities'])
        fields=loader.ENTITY_FIELDS
        old={f:None for f in fields};old.update(entity_id='stable',naics_codes_json='[]',business_type_codes_json='[]',sba_business_type_codes_json='[]')
        for changes,expected in [({'dba_name':'DBA'},5),({'registration_status':'A'},13),({'registration_date':'2026-10-11'},3)]:
            with self.subTest(changes=changes):
                _,units=incremental.record_delta('entities',old,dict(old,**changes),fields,indexes,'hash')
                self.assertEqual(units,expected)
        _,units=incremental.record_delta('entities',dict(old,dba_name='DBA'),old,fields,indexes,'hash')
        self.assertEqual(units,5)

    def test_other_partial_or_expression_indexes_are_refused(self):
        for sql in ["CREATE INDEX other_partial ON entities(dba_name) WHERE dba_name IS NOT NULL", "CREATE INDEX entities_dba_name ON entities(dba_name,registration_status,entity_id) WHERE dba_name IS NOT NULL", "CREATE INDEX expression_name ON entities(lower(dba_name))"]:
            with self.subTest(sql=sql):
                self.db.db.execute("DROP INDEX IF EXISTS entities_dba_name")
                self.db.db.execute(sql)
                with self.assertRaisesRegex(ValueError,'partial/expression'):
                    incremental.index_columns(self.db,['entities'])
                name=sql.split()[2];self.db.db.execute('DROP INDEX '+name)


    def test_exclusions_daily_budget_accumulates_across_runs(self):
        rows=[{'exclusion_id':'SAM0001','name':'Example','record_json':{'entityName':'Example'}}]
        self.seed('exclusions',rows)
        self.run_load('exclusions',[dict(rows[0],name='First')])
        first=self.db.query('SELECT units FROM public_daily_budget')[0]['units']
        self.run_load('exclusions',[dict(rows[0],name='Second')])
        second=self.db.query('SELECT units FROM public_daily_budget')[0]['units']
        self.assertGreater(first,0)
        self.assertGreater(second,first)

    def test_billing_period_allows_short_cloudflare_rollover_lag(self):
        import datetime as dt
        sub={'success':True,'result':[{'rate_plan':{'id':'workers_paid'},'state':'Paid',
             'current_period_start':'2026-11-07T00:00:00Z','current_period_end':'2026-12-07T00:00:00Z'}]}
        class FakeDT(dt.datetime):
            fixed=dt.datetime(2026,12,7,0,15,46,tzinfo=dt.timezone.utc)
            @classmethod
            def now(cls,tz=None):return cls.fixed
        with patch.dict('os.environ',{'CLOUDFLARE_API_TOKEN':'tok'}),patch.object(loader,'cloudflare_json',return_value=sub),patch.object(incremental.dt,'datetime',FakeDT):
            period=incremental.billing_period()
            self.assertEqual(period['start'],'2026-11-07T00:00:00+00:00')
            FakeDT.fixed=dt.datetime(2026,12,7,3,0,0,tzinfo=dt.timezone.utc)
            with self.assertRaisesRegex(RuntimeError,'outside analytics retention'):
                incremental.billing_period()


    def test_failed_exclusions_refresh_can_be_superseded_by_newer_daily_file(self):
        rows=[{'exclusion_id':'SAM0001','name':'Old Name','record_json':{'entityName':'Old Name'}},
              {'exclusion_id':'SAM0002','name':'Keep Me','record_json':{'entityName':'Keep Me'}}]
        self.seed('exclusions',rows)
        # Simulate a failed day-1 refresh that left state='applying' with an expired lease.
        self.db.db.execute(incremental.RUN_SQL)
        self.db.db.execute(
            "INSERT INTO public_refresh_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ('exclusions','applying','deadbeef'*8,'cafebabe'*8,
             '{"file_date":"2026-12-16","file_name":"day1.zip","source_url":"https://sam.gov/public"}',2,100,10,
             '2026-12-01T00:00:00+00:00','2026-12-16T01:00:00+00:00','2026-12-16T01:05:00+00:00',
             'old-owner','2026-12-16T01:10:00+00:00')
        )
        self.db.db.commit()
        # A different ZIP for the same day is still refused.
        self.metadata=dict(file_name='day1.zip',file_date='2026-12-16',source_url='https://sam.gov/public')
        with self.assertRaisesRegex(ValueError,'identical source ZIP'):
            self.run_load('exclusions',[dict(rows[0],name='Wrong'),rows[1]])
        # Next day's newer file supersedes the stuck run cleanly and lifts the gate.
        self.metadata=dict(file_name='day2.zip',file_date='2026-12-17',source_url='https://sam.gov/public')
        res=self.run_load('exclusions',[dict(rows[0],name='Day Two Name'),rows[1]])
        self.assertEqual(res['row_count'],2)
        run=self.db.query("SELECT state FROM public_refresh_runs WHERE kind='exclusions'")[0]
        self.assertEqual(run['state'],'complete')
        names={r['exclusion_id']:r['name'] for r in self.db.query("SELECT exclusion_id,name FROM exclusions")}
        self.assertEqual(names,{'SAM0001':'Day Two Name','SAM0002':'Keep Me'})


if __name__=='__main__':unittest.main()
