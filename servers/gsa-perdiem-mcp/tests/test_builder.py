from __future__ import annotations

# SPDX-License-Identifier: MIT
"""Snapshot builder: schema-drift detection and location-definition parsing."""


import datetime as dt
import importlib.util
import io
from pathlib import Path

import pytest

openpyxl = pytest.importorskip("openpyxl")

from gsa_perdiem_mcp._geo import parse_location_defined  # noqa: E402

_SPEC = importlib.util.spec_from_file_location(
    "build_snapshot", Path(__file__).resolve().parents[1] / "scripts" / "build_snapshot.py")
bs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bs)


def _xlsx(rows):
    wb = openpyxl.Workbook()
    for r in rows:
        wb.active.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return bs.read_rows(buf.getvalue(), "test.xlsx")


FY26_RATES = [
    [None, "FY2026 Per Diem Rates - Effective October 1, 2025"],
    ["ID", "STATE", "DESTINATION", "COUNTY/LOCATION DEFINED", "SEASON BEGIN", "SEASON END",
     "FY26 Lodging Rate", "FY26 M&IE", None, None, None],
    [None, None, "Standard CONUS rate applies to all counties not specifically listed.", None, None, None, 110, 68],
    [1, "AL", "Birmingham", "Jefferson", "", "", 126, 80],
    [2, "AL", "Gulf Shores", "Baldwin", "October 1", "February 28", 134, 74],
    [2, "AL", "Gulf Shores", "Baldwin", "March 1", "May 31", 170, 74],
    [2, "AL", "Gulf Shores", "Baldwin", "June 1", "July 31", 222, 74],
    [2, "AL", "Gulf Shores", "Baldwin", "August 1", dt.datetime(2026, 9, 30), 170, 74],
]
FY27_RATES = [
    ["FY2027 Per Diem Rates - Effective October 1, 2026"],
    ["STATE", "DESTINATION", "COUNTY/LOCATION DEFINED", "SEASON BEGIN", "SEASON END",
     "FY27 Lodging Rate", "FY27 M&IE"],
    [None, "Standard CONUS rate applies to all counties not specifically listed.",
     None, "October 1, 2026", "September 30, 2027", 113, 68],
    ["AL", "Birmingham", "Jefferson", "October 1, 2026", "September 30, 2027", 135, 80],
]


def test_parses_fy26_layout_with_seasons():
    out = bs.parse_rate_workbook(_xlsx(FY26_RATES), 2026, "t")
    assert out["standard"] == {"lodging": 110, "meals": 68}
    gs = out["destinations"][("AL", "Gulf Shores")]["months"]
    assert gs["Oct"] == 134 and gs["Apr"] == 170 and gs["Jul"] == 222 and gs["Sep"] == 170


def test_parses_fy27_layout():
    out = bs.parse_rate_workbook(_xlsx(FY27_RATES), 2027, "t")
    assert out["standard"] == {"lodging": 113, "meals": 68}
    assert set(out["destinations"][("AL", "Birmingham")]["months"].values()) == {135}


def test_header_drift_fails_loudly():
    rows = [list(r) for r in FY27_RATES]
    rows[1][1] = "LOCATION"
    with pytest.raises(bs.BuildError, match="DESTINATION"):
        bs.parse_rate_workbook(_xlsx(rows), 2027, "t")


def test_wrong_fiscal_year_header_fails():
    with pytest.raises(bs.BuildError, match="FY28"):
        bs.parse_rate_workbook(_xlsx(FY27_RATES), 2028, "t")


def test_mid_month_season_fails():
    rows = [list(r) for r in FY26_RATES]
    rows[4][4:6] = ["October 1", "February 14"]
    with pytest.raises(bs.BuildError, match="mid-month"):
        bs.parse_rate_workbook(_xlsx(rows), 2026, "t")


def test_zip_workbook_rejects_lost_leading_zero():
    hdr = ["DestinationID", "Name", "County", "LocationDefined", "State", "ZIP", "FiscalYear",
           *bs.MONTHS, "Meals"]
    rows = _xlsx([hdr, [271, "Riverhead", "Suffolk County, NY", "Suffolk", "NY", 501, 2027, *([163] * 12), 86]])
    with pytest.raises(bs.BuildError, match="leading zeros"):
        bs.parse_zip_workbook(rows, 2027, "t")


def test_zip_workbook_accepts_fy26_header_spelling():
    hdr = ["DestinationID", "Name", "County", "LocationDefined", "State", "Zip", "FiscalYear",
           *bs.MONTHS, "Meals"]
    rows = _xlsx([hdr, [271, "Riverhead", "Suffolk County, NY", "Suffolk", "NY", "00501", 2026, *([155] * 12), 86]])
    out = bs.parse_zip_workbook(rows, 2026, "t")
    assert out[0]["zip"] == "00501"


@pytest.mark.parametrize("state,text,counties", [
    ("VA", "City of Charlottesville / Albemarle", ["VA|charlottesville city", "VA|albemarle"]),
    ("VA", "City limits of Roanoke", ["VA|roanoke city"]),
    ("MO", "St. Louis / St. Louis City / St. Charles", ["MO|st louis", "MO|st louis city", "MO|st charles"]),
    ("LA", "Orleans / Jefferson Parishes", ["LA|orleans", "LA|jefferson"]),
    ("MD", "Queen Anne", ["MD|queen annes"]),
])
def test_location_definitions(state, text, counties):
    definition, unparsed = parse_location_defined(state, text)
    assert unparsed == []
    assert definition["counties"] == counties


def test_unknown_sub_county_wording_requires_a_pin():
    _, unparsed = parse_location_defined("CO", "Denver less the city of Glendale")
    assert unparsed


def test_census_utf8_names_remain_usable_with_plain_and_accented_counties():
    # Actual Census 2020 code files use UTF-8; Latin-1 produced doã±a ana.
    raw = "STATE|COUNTYNAME\nNM|Doña Ana County\n".encode("utf-8")
    assert bs._read_pipe(raw)[0]["COUNTYNAME"] == "Doña Ana County"
    from gsa_perdiem_mcp._geo import county_key
    assert county_key("NM", bs._read_pipe(raw)[0]["COUNTYNAME"]) == county_key("NM", "Dona Ana")


# ===========================================================================
# Consolidated from test_build_snapshot.py
# ===========================================================================

"""Regression tests for scripts/build_snapshot.py cache revalidation (PD-2)."""

import importlib.util
import io
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "build_snapshot.py"
spec = importlib.util.spec_from_file_location("build_snapshot", SCRIPT)
assert spec and spec.loader
build_snapshot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_snapshot)


class _FakeResponse:
    def __init__(self, body: bytes, headers: dict[str, str]):
        self._buf = io.BytesIO(body)
        self.headers = headers

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_fetch_revalidates_cached_workbook_via_head_and_honors_no_cache(tmp_path: Path):
    url = "https://www.gsa.gov/test/FY2027_PerDiemMasterRatesFile.xls"
    calls: list[str] = []
    state = {
        "body": b"v1-workbook-bytes",
        "etag": '"etag-v1"',
        "last_mod": "Wed, 01 Oct 2026 00:00:00 GMT",
    }

    def fake_urlopen(req, timeout=60):
        calls.append(req.get_method())
        headers = {
            "Content-Length": str(len(state["body"])),
            "ETag": state["etag"],
            "Last-Modified": state["last_mod"],
        }
        return _FakeResponse(b"" if req.get_method() == "HEAD" else state["body"], headers)

    with patch.object(build_snapshot.urllib.request, "urlopen", side_effect=fake_urlopen):
        # First fetch downloads via GET and records validators.
        data1, meta1 = build_snapshot.fetch(url, tmp_path)
        assert data1 == b"v1-workbook-bytes"
        assert meta1["bytes"] == len(data1)
        assert calls == ["GET"]

        # Second fetch revalidates via HEAD and reuses cache without GET.
        calls.clear()
        data2, _ = build_snapshot.fetch(url, tmp_path)
        assert data2 == b"v1-workbook-bytes"
        assert calls == ["HEAD"]

        # Upstream changes ETag/content -> HEAD detects staleness and re-downloads via GET.
        calls.clear()
        state["body"] = b"v2-updated-workbook-bytes"
        state["etag"] = '"etag-v2"'
        data3, _ = build_snapshot.fetch(url, tmp_path)
        assert data3 == b"v2-updated-workbook-bytes"
        assert calls == ["HEAD", "GET"]

        # --no-cache skips HEAD and forces a fresh GET.
        calls.clear()
        data4, _ = build_snapshot.fetch(url, tmp_path, no_cache=True)
        assert data4 == b"v2-updated-workbook-bytes"
        assert calls == ["GET"]


# ===========================================================================
# Consolidated from test_discover_sources.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Source discovery: GSA files-page HTML parsing and archived-year retention."""


import importlib.util
import json
from pathlib import Path

_SPEC_discover_sources = importlib.util.spec_from_file_location(
    "discover_sources", Path(__file__).resolve().parents[1] / "scripts" / "discover_sources.py"
)
ds = importlib.util.module_from_spec(_SPEC_discover_sources)
_SPEC_discover_sources.loader.exec_module(ds)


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
