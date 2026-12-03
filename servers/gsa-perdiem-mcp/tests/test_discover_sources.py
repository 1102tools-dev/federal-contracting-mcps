# SPDX-License-Identifier: MIT
"""Source discovery: GSA files-page HTML parsing and archived-year retention."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_SPEC = importlib.util.spec_from_file_location(
    "discover_sources", Path(__file__).resolve().parents[1] / "scripts" / "discover_sources.py"
)
ds = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ds)


LEGACY_PAGE = """
<ul>
  <li><a href="https://www.gsa.gov/system/files/FY2027_PerDiemRates_Validated090126.xlsx">FY 27 Per Diem Rates [XLSX - 36 KB]</a></li>
  <li><a href="https://www.gsa.gov/system/files/FY2026_PerDiemMasterRatesFile.xlsx">FY 26 Per Diem Rates [XLSX - 41 KB]</a></li>
  <li><a href="https://www.gsa.gov/system/files/FY%202025%20MIE%20Breakdown.docx">FY 25-Present M&amp;IE Breakdown [DOCX - 18 KB]</a></li>
  <li><a href="https://www.gsa.gov/system/files/FY2027PerDiemZipCode_Validated090126.xlsx">FY 27 Per Diem ZIP Code [XLSX - 3 MB]</a> - published 9/03/2026</li>
  <li><a href="https://www.gsa.gov/system/files/FY2026_ZipCodeFile.xlsx">FY 26 Per Diem ZIP Code [XLSX - 3 MB]</a> - published 8/14/2025</li>
</ul>
"""

CURRENT_PAGE = """
<ul>
  <li><a href="https://www.gsa.gov/system/files/FY2027_PerDiemRates_Validated090126.xlsx">FY27 per diem rates [XLSX - 36 KB]</a></li>
  <li><a href="https://www.gsa.gov/system/files/FY2026_PerDiemMasterRatesFile.xlsx">FY26 per diem rates [XLSX - 41 KB]</a></li>
  <li><a href="https://www.gsa.gov/system/files/FY2021_PerDiemMasterRatesFile.xlsx">FY 21 per diem rates [XLSX - 42 KB]</a></li>
  <li><a href="https://www.gsa.gov/system/files/FY%202025%20MIE%20Breakdown.docx">FY25-present M&amp;IE breakdown [DOCX - 18 KB]</a></li>
  <li><a href="https://www.gsa.gov/system/files/FY2027PerDiemZipCode_Validated090126.xlsx">FY27 per diem ZIP code [XLSX - 3 MB]</a> — published 9/03/2026</li>
  <li><a href="https://www.gsa.gov/system/files/FY2026_ZipCodeFile.xlsx">FY26 per diem ZIP code [XLSX - 3 MB]</a> — published 8/14/2025</li>
</ul>
"""


def test_parses_legacy_and_sentence_case_formats_identically():
    legacy = ds.derive(LEGACY_PAGE, 2021)
    current = ds.derive(CURRENT_PAGE, 2021)
    assert legacy == current
    assert sorted(current["fiscal_years"]) == ["2026", "2027"]
    assert current["fiscal_years"]["2027"]["zip_published"] == "2026-09-03"


def test_merge_archived_preserves_older_years_and_mie_covers():
    current_sources = {
        "fiscal_years": {
            "2021": {
                "rates": "https://www.gsa.gov/system/files/FY2021_PerDiemMasterRatesFile.xlsx",
                "zip": "https://www.gsa.gov/system/files/Zip_Code_at_7-10-2020_91805_AM.xls",
                "zip_published": "2020-07-10",
                "mie": "https://www.gsa.gov/system/files/MIE_Breakdown_FY2019-present.docx",
            },
            **ds.derive(CURRENT_PAGE, 2021)["fiscal_years"],
        },
        "mie_covers": {
            "https://www.gsa.gov/system/files/MIE_Breakdown_FY2019-present.docx": "FY2019-FY2021",
            "https://www.gsa.gov/system/files/FY%202025%20MIE%20Breakdown.docx": "FY2025-present",
        },
    }
    derived = ds.derive(CURRENT_PAGE, 2021)
    merged = ds.merge_archived(current_sources, derived)
    assert merged == current_sources
    assert ds.diff(current_sources, merged) == []


def test_main_still_fails_if_active_middle_year_disappears(tmp_path, monkeypatch):
    current_sources = {
        "fiscal_years": {
            "2025": {
                "rates": "https://www.gsa.gov/system/files/FY2025_PerDiemMasterRatesFile.xlsx",
                "zip": "https://www.gsa.gov/system/files/FY2025_ZipCodeFile_080824.xlsx",
                "zip_published": "2024-08-16",
                "mie": "https://www.gsa.gov/system/files/FY%202025%20MIE%20Breakdown.docx",
            },
            "2026": {
                "rates": "https://www.gsa.gov/system/files/FY2026_PerDiemMasterRatesFile.xlsx",
                "zip": "https://www.gsa.gov/system/files/FY2026_ZipCodeFile.xlsx",
                "zip_published": "2025-08-14",
                "mie": "https://www.gsa.gov/system/files/FY%202025%20MIE%20Breakdown.docx",
            },
            "2027": {
                "rates": "https://www.gsa.gov/system/files/FY2027_PerDiemRates_Validated090126.xlsx",
                "zip": "https://www.gsa.gov/system/files/FY2027PerDiemZipCode_Validated090126.xlsx",
                "zip_published": "2026-09-03",
                "mie": "https://www.gsa.gov/system/files/FY%202025%20MIE%20Breakdown.docx",
            },
        },
        "mie_covers": {
            "https://www.gsa.gov/system/files/FY%202025%20MIE%20Breakdown.docx": "FY2025-present",
        },
    }
    # Page has 2025 and 2027, missing 2026 (a middle year >= oldest_listed).
    missing_middle = """
    <ul>
      <li><a href="https://www.gsa.gov/system/files/FY2027_PerDiemRates_Validated090126.xlsx">FY27 per diem rates [XLSX - 36 KB]</a></li>
      <li><a href="https://www.gsa.gov/system/files/FY2025_PerDiemMasterRatesFile.xlsx">FY25 per diem rates [XLSX - 41 KB]</a></li>
      <li><a href="https://www.gsa.gov/system/files/FY%202025%20MIE%20Breakdown.docx">FY25-present M&amp;IE breakdown [DOCX - 18 KB]</a></li>
      <li><a href="https://www.gsa.gov/system/files/FY2027PerDiemZipCode_Validated090126.xlsx">FY27 per diem ZIP code [XLSX - 3 MB]</a> — published 9/03/2026</li>
      <li><a href="https://www.gsa.gov/system/files/FY2025_ZipCodeFile_080824.xlsx">FY25 per diem ZIP code [XLSX - 3 MB]</a> — published 8/16/2024</li>
    </ul>
    """
    sources_path = tmp_path / "sources.json"
    sources_path.write_text(json.dumps(current_sources))
    page_path = tmp_path / "page.html"
    page_path.write_text(missing_middle)
    monkeypatch.setattr(ds, "SOURCES_FILE", sources_path)
    assert ds.main(["--page", str(page_path)]) == 2
