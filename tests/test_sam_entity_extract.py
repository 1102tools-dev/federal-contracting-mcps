import importlib.util
from pathlib import Path
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('sam_entity_extract',ROOT/'scripts/sam_entity_extract.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
FIXTURE = ROOT/'tests/fixtures/sam_public/entities.dat'

class EntityExtractTests(unittest.TestCase):
    def parse(self,text):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'entity.dat';p.write_text(text)
            return list(m.iter_rows(p))

    def test_real_slice(self):
        rows=list(m.iter_rows(FIXTURE))
        self.assertGreaterEqual(len(rows),20)
        first=rows[0]
        self.assertEqual(first['uei'],'VZCLHNYYTGM7')
        self.assertEqual(first['business_type_codes'],['2X','LJ','A5'])
        self.assertEqual(first['primary_naics'],'561210')
        self.assertEqual(len(first['naics_codes']),25)
        self.assertEqual(first['expiration_date'],'2027-06-04')
        self.assertEqual(first['exclusion_status_flag'],'N')
        self.assertEqual(first['record_json']['entityRegistration']['registrationDate'],'2026-05-29')
        self.assertEqual(first['record_json']['assertions']['goodsAndServices']['naicsList'][0],{'naicsCode':'238220','sbaSmallBusiness':'Y'})

    def test_real_sba_certification_dates(self):
        rows=list(m.iter_rows(FIXTURE.with_name('entities-sba.dat')))
        self.assertEqual(len(rows),3)
        for row in rows:
            sba=row['record_json']['coreData']['businessTypes']['sbaBusinessTypeList']
            self.assertTrue(any('certificationExitDate' in item for item in sba))
            self.assertEqual(row['sba_business_type_codes'],[item['sbaBusinessTypeCode'] for item in sba])

    def test_truncated_and_malformed_never_pass(self):
        text=FIXTURE.read_text()
        for bad in [text.rsplit('EOF',1)[0], text.replace('!end','!broken',1),text.replace('0025|','0026|',1),text.replace('0905712','0000000',1)+'trailing']:
            with self.subTest(bad=bad[-80:]),self.assertRaises(ValueError):self.parse(bad)

    def test_no_public_display_filtered(self):
        lines=FIXTURE.read_text().splitlines(True)
        a=lines[1].rstrip('\n').split('|');a[118]='NPDY';lines[1]='|'.join(a)+'\n'
        self.assertEqual(len(self.parse(''.join(lines))),len(lines)-3)

    def test_exclusion_flag_v2_to_v3(self):
        row=FIXTURE.read_text().splitlines()[1].split('|')
        row[115]='D'
        self.assertEqual(m.parse_row('|'.join(row))['record_json']['entityRegistration']['exclusionStatusFlag'],'Y')
        row[115]='unknown'
        with self.assertRaisesRegex(ValueError,'exclusion flag'):m.parse_row('|'.join(row))

    def test_header_count_and_trailer(self):
        text=FIXTURE.read_text()
        with self.assertRaises(ValueError):self.parse(text.replace('0000035','0000034'))
        with self.assertRaises(ValueError):self.parse(text.replace('BOF PUBLIC V2','BOF FOUO V2'))

    def test_nested_public_zip(self):
        with tempfile.TemporaryDirectory() as td:
            inner=Path(td)/'inner.zip';outer=Path(td)/'outer.zip'
            with zipfile.ZipFile(inner,'w') as z:z.write(FIXTURE,'entities.dat')
            with zipfile.ZipFile(outer,'w') as z:z.write(inner,'entities.zip')
            self.assertEqual(len(list(m.iter_rows(outer))),35)


    def test_quarantine_is_bounded_and_audited(self):
        # Public real row duplicated only to create enough records for 0.1% cap.
        row=FIXTURE.read_text().splitlines()[1]
        bad=row.replace('|!end','|extra|!end')
        h='PUBLIC V2 00000000 20261005 0001000 0008359'
        audit={}
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'entities.dat'
            p.write_text('BOF '+h+'\n'+(row+'\n')*999+bad+'\nEOF '+h+'\n')
            self.assertEqual(len(list(m.iter_rows(p,audit=audit))),999)
            self.assertEqual(audit['source_rows'],1000)
            self.assertEqual(audit['rejected_rows'],1)
            self.assertEqual(audit['quarantine_reasons'],{'unescaped_pipe_expanded_row':1})
            self.assertEqual(audit['quarantined'][0]['uei'],row.split('|')[0])
            p.write_text(p.read_text().replace(row,bad,1))
            with self.assertRaisesRegex(ValueError,'0.1%'):list(m.iter_rows(p))

    def test_merged_registration_rows_quarantined_for_any_status(self):
        # Shapes from the real 2026-11 source: status A, A~E; two dates joined by ~.
        row=FIXTURE.read_text().splitlines()[1]
        merged=[]
        for status,dates in [('A',{8:'20261106~20271027',9:'20261027~20251110'}),('A~E',{8:'20261029~20271014'}),('E',{10:'20261009~20261029'})]:
            a=row.split('|');a[5]=status
            for i,v in dates.items():a[i]=v
            merged.append('|'.join(a))
        h='PUBLIC V2 00000000 20261101 0003000 0008387'
        audit={}
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'entities.dat'
            p.write_text('BOF '+h+'\n'+(row+'\n')*2997+'\n'.join(merged)+'\nEOF '+h+'\n')
            self.assertEqual(len(list(m.iter_rows(p,audit=audit))),2997)
            self.assertEqual(audit['quarantine_reasons'],{'ambiguous_merged_registration':3})
            self.assertEqual([(q['uei'],q['legal_business_name'],q['reason']) for q in audit['quarantined']],[(row.split('|')[0],row.split('|')[11],'ambiguous_merged_registration')]*3)

    def test_unsafe_zip_path(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/'bad.zip'
            with zipfile.ZipFile(p,'w') as z:z.writestr('../entities.dat',FIXTURE.read_bytes())
            with self.assertRaises(ValueError):list(m.iter_rows(p))


def test_naics_exception_suffix_is_small_with_exception_marker():
    import importlib.util, sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("sam_entity_extract", root / "scripts/sam_entity_extract.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    assert mod._naics_entry("541519E", {"541519": "YY"}) == {"naicsCode": "541519", "sbaSmallBusiness": "Y", "naicsException": "Y",
        "sizeStandardExceptions": [{"exception": 1, "sbaSmallBusiness": "Y"}, {"exception": 2, "sbaSmallBusiness": "Y"}]}
    assert mod._naics_entry("541330Y") == {"naicsCode": "541330", "sbaSmallBusiness": "Y"}
    assert mod._naics_entry("236220N") == {"naicsCode": "236220", "sbaSmallBusiness": "N"}
    assert mod._naics_entry("561210") == {"naicsCode": "561210"}


def test_naics_exception_flag_comes_from_the_exception_string_not_assumed_small():
    """E only says the code has size-standard exceptions; the exception string holds one Y/N per standard.
    Real rows (December 2026): VWER, JV LLC 562910E with "562910NN" and BG INS, LLC 531120E/531190E with
    "NN" were served as small (Y); SAM.gov's entity API says N for every standard (Booz Allen 541330 too)."""
    rows = {row['uei']: row for row in m.iter_rows(FIXTURE)}
    def entry(uei, code):
        return next(e for e in rows[uei]['record_json']['assertions']['goodsAndServices']['naicsList'] if e['naicsCode'] == code)
    assert entry('HC3VN1NAZNJ6', '562910') == {'naicsCode': '562910', 'sbaSmallBusiness': 'N', 'naicsException': 'Y',
        'sizeStandardExceptions': [{'exception': 1, 'sbaSmallBusiness': 'N'}, {'exception': 2, 'sbaSmallBusiness': 'N'}]}
    assert entry('LUAXW8SV5FL6', '531190')['sbaSmallBusiness'] == 'N'
    small = entry('LUAXBCNV8CX6', '541330')
    assert small['sbaSmallBusiness'] == 'Y' and [x['sbaSmallBusiness'] for x in small['sizeStandardExceptions']] == ['Y'] * 4
    # Mixed: small only under the second standard (e.g. 541519's IT value-added reseller).
    assert m._naics_entry('541519E', {'541519': 'NY'}) == {'naicsCode': '541519', 'sbaSmallBusiness': 'N', 'naicsException': 'Y',
        'sizeStandardExceptions': [{'exception': 1, 'sbaSmallBusiness': 'N'}, {'exception': 2, 'sbaSmallBusiness': 'Y'}]}
    # No exception string for the code: unknown, never assumed small.
    assert m._naics_entry('541519E', {}) == {'naicsCode': '541519', 'naicsException': 'Y'}


def test_entity_api_dates_accept_compact_form_and_never_abort_the_build():
    import importlib.util
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("sam_entity_api", root / "scripts/sam_entity_api.py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    assert mod._date("20240226") == "2024-02-26"
    assert mod._date("2024-02-26") == "2024-02-26"
    assert mod._date("2024-02-26T00:00:00") == "2024-02-26"
    assert mod._date(None) is None and mod._date("") is None
    assert mod._date("2024-13-40") is None
    assert mod._date("not a date") is None
    assert mod._date("20241340") is None
