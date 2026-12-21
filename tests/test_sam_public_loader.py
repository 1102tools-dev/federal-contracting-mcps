"""Checks for the SAM.gov public file reader the origin server's entity and exclusion copy is built with."""
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import load_sam_public as loader


class PublicFileReader(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'fixture.csv'
        self.path.write_text('test public source\n')

    def tearDown(self):
        self.tmp.cleanup()

    def test_empty_and_much_smaller_refused(self):
        for count, existing in [(0,0),(59,100),(10,0)]:
            with self.assertRaises(ValueError):
                loader.validate_count('entities', count, existing)
        with self.assertRaises(ValueError):
            loader.validate_count('exclusions',59,100,allow_small=True)
        loader.validate_count('exclusions',60,100,allow_small=True)

    def test_entity_duplicates_and_multiple_cage_assertion_scope(self):
        rows = [dict(uei='DJFGWZADMU16',cage_code='5QRC1',legal_business_name='CITY',naics_codes=['541611'],business_type_codes=['A2'],sba_business_type_codes=[]),
                dict(uei='DJFGWZADMU16',cage_code='8Y3E7',legal_business_name='CITY',naics_codes=['541512'],business_type_codes=['QF'],sba_business_type_codes=[])]
        rows.append(dict(rows[0]))
        audit = {}
        prepared = Path(self.tmp.name) / 'entities.sqlite'
        with patch('sam_entity_extract.iter_rows',return_value=iter(rows)):
            count,_ = loader.prepare('entities',self.path,prepared,audit)
        self.assertEqual(count,2)
        self.assertEqual(audit['duplicate_rows'],1)
        db=sqlite3.connect(prepared)
        try:
            results=db.execute('SELECT e.cage_code,n.code FROM entities e JOIN entity_naics n ON n.entity_id=e.entity_id ORDER BY e.cage_code').fetchall()
            self.assertEqual(results,[('5QRC1','541611'),('8Y3E7','541512')])
        finally:
            db.close()

    def test_corrupt_zip_rejected(self):
        path = Path(self.tmp.name) / 'bad.zip'
        with zipfile.ZipFile(path,'w',compression=zipfile.ZIP_STORED) as archive:
            archive.writestr('public.dat','original public text')
        content = path.read_bytes().replace(b'original public text',b'corrupt! public text')
        path.write_bytes(content)
        with self.assertRaises((ValueError,zipfile.BadZipFile)):
            loader.validate_zip(path)

    def test_entity_file_date_uses_snapshot_not_previous_day_modified(self):
        payload={'_embedded':{'customS3ObjectSummaryList':[{'displayKey':'SAM_PUBLIC_UTF-8_MONTHLY_V2_20261005.ZIP','dateModified':'Oct 04,2026'}]}}
        with patch.object(loader,'fetch_json',return_value=payload):
            self.assertEqual(loader.newest('entities')['file_date'],'2026-10-05')

    def test_sensitive_listing_entry_refused_even_with_public_style_name(self):
        payload={'_embedded':{'customS3ObjectSummaryList':[{'displayKey':'SAM_PUBLIC_UTF-8_MONTHLY_V2_20261005.ZIP','dateModified':'Oct 04,2026','privacy':'FOUO'}]}}
        with patch.object(loader,'fetch_json',return_value=payload):
            with self.assertRaises(ValueError):
                loader.newest('entities')

    def test_list_real_service_envelope(self):
        payload = {'_embedded':{'customS3ObjectSummaryList':[
            {'displayKey':'SAM_Exclusions_Public_Extract_V2_26283.ZIP','dateModified':'Oct 10,2026'},
            {'displayKey':'SAM_Exclusions_Public_Extract_V2_26282.ZIP','dateModified':'Oct 09,2026'},
        ]}}
        with patch.object(loader,'fetch_json',return_value=payload):
            result = loader.newest('exclusions')
        self.assertEqual(result['file_date'],'2026-10-10')
        self.assertIn('privacy=Public',result['source_url'])


if __name__ == '__main__':
    unittest.main()
