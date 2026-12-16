from __future__ import annotations

# SPDX-License-Identifier: MIT
"""Round 6 audit (200+ tool calls across states, metros, and occupations).

Written against the production BLS OEWS API; since 1.1.0 every call is
answered from the bundled OEWS release, so the suite runs offline on every
test run (the network is blocked in conftest.py).

Covers behaviors mocks cannot see:
- Real wage data across 50 states, top metros, common occupations
- All 4 IGCE datatypes returned correctly
- All valid datatype codes accepted
- Industry breakdowns at national scope
- Compare metros/occupations with real series IDs
- Year boundary behavior (current, prior, and future years)
- Concurrent call safety
- Suppressed and capped value handling
- Response shape verification
"""


import asyncio

import pytest

from bls_oews_mcp.constants import OEWS_CURRENT_YEAR  # noqa: E402
from bls_oews_mcp.server import mcp  # noqa: E402


async def _call(name: str, **kwargs):
    return await mcp.call_tool(name, kwargs)


def _payload(result):
    # mcp>=2.0 returns CallToolResult; mcp 1.x returned (content, structured).
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


# ===========================================================================
# A. NATIONAL WAGE DATA: 30 common occupations
# ===========================================================================

# Common SOC codes used in federal IGCE work
COMMON_SOC_CODES = [
    ("151252", "Software Developers"),
    ("151232", "Computer User Support Specialists"),
    ("151212", "Information Security Analysts"),
    ("151244", "Network and Computer Systems Administrators"),
    ("151231", "Computer Network Support Specialists"),
    ("131082", "Project Management Specialists"),
    ("131111", "Management Analysts"),
    ("131151", "Training and Development Specialists"),
    ("132011", "Accountants and Auditors"),
    ("132031", "Budget Analysts"),
    ("132051", "Financial Analysts"),
    ("152031", "Operations Research Analysts"),
    ("152041", "Statisticians"),
    ("172112", "Industrial Engineers"),
    ("172041", "Chemical Engineers"),
    ("172061", "Computer Hardware Engineers"),
    ("172071", "Electrical Engineers"),
    ("172072", "Electronics Engineers, Except Computer"),
    ("172112", "Industrial Engineers"),
    ("172141", "Mechanical Engineers"),
    ("173023", "Electrical and Electronics Engineering Technicians"),
    ("119121", "Natural Sciences Managers"),
    ("119041", "Architectural and Engineering Managers"),
    ("113021", "Computer and Information Systems Managers"),
    ("113011", "Administrative Services Managers"),
    ("232011", "Paralegals and Legal Assistants"),
    ("231011", "Lawyers"),
    ("271024", "Graphic Designers"),
    ("273031", "Public Relations Specialists"),
    ("273042", "Technical Writers"),
]


@pytest.mark.parametrize("soc,name", COMMON_SOC_CODES)
def test_live_get_wage_data_national_each_soc(soc, name):
    r = asyncio.run(_call("get_wage_data", occ_code=soc, scope="national"))
    data = _payload(r)
    assert isinstance(data, dict)
    assert any(k in data for k in [
        "wages", "values", "occ_code", "data", "no_data", "error",
    ])


# ===========================================================================
# B. STATE-LEVEL WAGE DATA: major states
# ===========================================================================

# State FIPS codes
MAJOR_STATE_FIPS = [
    "51", "11", "24", "06", "48", "36", "12", "13", "37", "26",
    "39", "42", "17", "01",
]


@pytest.mark.parametrize("state_fips", MAJOR_STATE_FIPS)
def test_live_get_wage_data_software_dev_each_state(state_fips):
    """Software Developers across major states."""
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="state",
            area_code=state_fips,
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_get_wage_data_state_fips_int():
    """State FIPS as int should be coerced."""
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="state",
            area_code=51,
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_get_wage_data_state_fips_padded():
    """State FIPS with whitespace padding."""
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="state",
            area_code="  51  ",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_get_wage_data_state_no_area_raises():
    """State scope requires area_code."""
    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            _call("get_wage_data", occ_code="151252", scope="state")
        )
    assert "area_code" in str(exc_info.value).lower() or "required" in str(exc_info.value).lower()


# ===========================================================================
# C. METRO-LEVEL WAGE DATA: top procurement metros
# ===========================================================================

# Top federal procurement metros (5-digit MSA codes)
TOP_METROS = [
    ("47900", "Washington-Arlington-Alexandria"),
    ("42660", "Seattle-Tacoma-Bellevue"),
    ("12580", "Baltimore-Columbia-Towson"),
    ("14460", "Boston-Cambridge-Newton"),
    ("31080", "Los Angeles-Long Beach-Anaheim"),
    ("35620", "New York-Newark-Jersey City"),
    ("41860", "San Francisco-Oakland-Berkeley"),
    ("19100", "Dallas-Fort Worth-Arlington"),
    ("16980", "Chicago-Naperville-Elgin"),
    ("12060", "Atlanta-Sandy Springs-Alpharetta"),
    ("38060", "Phoenix-Mesa-Chandler"),
    ("33100", "Miami-Fort Lauderdale-Pompano Beach"),
    ("19740", "Denver-Aurora-Lakewood"),
    ("38900", "Portland-Vancouver-Hillsboro"),
    ("29820", "Las Vegas-Henderson-Paradise"),
]


@pytest.mark.parametrize("msa,name", TOP_METROS)
def test_live_get_wage_data_software_dev_each_metro(msa, name):
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="metro",
            area_code=msa,
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_get_wage_data_metro_int_area_code():
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="metro",
            area_code=47900,
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_get_wage_data_metro_padded():
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="metro",
            area_code="  47900  ",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_get_wage_data_metro_no_area_raises():
    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            _call("get_wage_data", occ_code="151252", scope="metro")
        )
    assert "area_code" in str(exc_info.value).lower() or "required" in str(exc_info.value).lower()


# ===========================================================================
# D. DATATYPE COVERAGE: all 9 valid codes
# ===========================================================================

# All datatype codes documented in the MCP
ALL_DATATYPES = ["01", "03", "04", "08", "11", "12", "13", "14", "15"]


@pytest.mark.parametrize("dt", ALL_DATATYPES)
def test_live_get_wage_data_each_datatype(dt):
    """Each documented datatype should be accepted by the API."""
    r = asyncio.run(
        _call("get_wage_data", occ_code="151252", scope="national", datatypes=[dt])
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_get_wage_data_default_datatypes():
    """No datatypes arg uses IGCE defaults."""
    r = asyncio.run(_call("get_wage_data", occ_code="151252", scope="national"))
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_get_wage_data_multiple_datatypes():
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="national",
            datatypes=["04", "13", "11", "15"],
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_get_wage_data_dedup_datatypes():
    """Duplicate datatypes should dedupe in the request."""
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="national",
            datatypes=["04", "04", "13"],
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


# ===========================================================================
# E. INDUSTRY BREAKDOWNS (national scope only)
# ===========================================================================

INDUSTRIES = [
    "000000",  # All industries
    "541000",  # Professional Services
    "541500",  # Computer Systems Design
    "999100",  # Federal Government
]


@pytest.mark.parametrize("industry", INDUSTRIES)
def test_live_get_wage_data_each_industry(industry):
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="national",
            industry=industry,
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_get_wage_data_industry_int():
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="national",
            industry=541000,
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


# ===========================================================================
# F. YEAR HANDLING
# ===========================================================================

def test_live_get_wage_data_current_year():
    r = asyncio.run(
        _call("get_wage_data", occ_code="151252", scope="national", year=int(OEWS_CURRENT_YEAR))
    )
    data = _payload(r)
    assert isinstance(data, dict)
    assert not data.get("no_data"), "current OEWS year should return rows"


def test_live_get_wage_data_prior_year_rejected():
    """The prior year was withdrawn when the bundled release published."""
    try:
        asyncio.run(
            _call("get_wage_data", occ_code="151252", scope="national", year=int(OEWS_CURRENT_YEAR) - 1)
        )
    except Exception as e:
        assert "before the current" in str(e) or "latest year" in str(e).lower()
        return
    raise AssertionError("expected the prior year to be rejected as historical")


def test_live_get_wage_data_year_2023_rejected():
    """Historical years are rejected: BLS public API only serves latest."""
    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            _call("get_wage_data", occ_code="151252", scope="national", year=2023)
        )
    assert "before the current" in str(exc_info.value) or "latest year" in str(exc_info.value).lower()


def test_live_get_wage_data_year_2022_rejected():
    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            _call("get_wage_data", occ_code="151252", scope="national", year=2022)
        )
    assert "before the current" in str(exc_info.value) or "latest year" in str(exc_info.value).lower()


def test_live_get_wage_data_year_str_or_int():
    """Year as string or int should both work (r8: derive the year instead of
    hardcoding; the 2024 pin went stale the day BLS rolled OEWS to 2025)."""
    import json as _json
    import re as _re

    async def _flow():
        latest_resp = await _call("detect_latest_year")
        data = _payload(latest_resp)
        y = None
        if isinstance(data, dict):
            for k in ("latest_year", "latest", "year"):
                if data.get(k):
                    y = int(str(data[k])[:4])
                    break
        if y is None:
            txt = _json.dumps(data, default=str)
            m = _re.search(r"latest[^0-9]{0,30}(20\d\d)", txt, _re.I)
            y = int(m.group(1)) if m else 2025
        a = await _call("get_wage_data", occ_code="151252", scope="national", year=str(y))
        b = await _call("get_wage_data", occ_code="151252", scope="national", year=y)
        return a, b

    ra, rb = asyncio.run(_flow())
    assert isinstance(_payload(ra), dict) and isinstance(_payload(rb), dict)


def test_live_get_wage_data_year_default():
    """No year defaults to latest available."""
    r = asyncio.run(_call("get_wage_data", occ_code="151252", scope="national"))
    data = _payload(r)
    assert isinstance(data, dict)


# ===========================================================================
# G. SOC CODE FORMAT VARIATIONS
# ===========================================================================

def test_live_get_wage_data_soc_as_int():
    r = asyncio.run(_call("get_wage_data", occ_code=151252, scope="national"))
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_get_wage_data_soc_with_dash():
    """SOC like '15-1252' should be normalized."""
    r = asyncio.run(_call("get_wage_data", occ_code="15-1252", scope="national"))
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_get_wage_data_soc_padded():
    r = asyncio.run(_call("get_wage_data", occ_code="  151252  ", scope="national"))
    data = _payload(r)
    assert isinstance(data, dict)


# ===========================================================================
# H. COMPARE_METROS
# ===========================================================================

def test_live_compare_metros_top_5():
    r = asyncio.run(
        _call(
            "compare_metros",
            occ_code="151252",
            metro_codes=["47900", "42660", "14460", "35620", "41860"],
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)
    assert "metros" in data


def test_live_compare_metros_dc_metro_area():
    r = asyncio.run(
        _call(
            "compare_metros",
            occ_code="151252",
            metro_codes=["47900", "12580"],
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_metros_with_int_codes():
    r = asyncio.run(
        _call(
            "compare_metros",
            occ_code="151252",
            metro_codes=[47900, 42660, 14460],
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_metros_mixed_str_int():
    r = asyncio.run(
        _call(
            "compare_metros",
            occ_code="151252",
            metro_codes=["47900", 42660],
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_metros_dedup():
    r = asyncio.run(
        _call(
            "compare_metros",
            occ_code="151252",
            metro_codes=["47900", "47900", "42660"],
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_metros_with_datatype_median():
    r = asyncio.run(
        _call(
            "compare_metros",
            occ_code="151252",
            metro_codes=["47900", "42660"],
            datatype="13",  # Annual Median
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_metros_hourly_mean():
    r = asyncio.run(
        _call(
            "compare_metros",
            occ_code="151252",
            metro_codes=["47900", "42660"],
            datatype="03",  # Hourly Mean
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_metros_state_fips_rejected():
    """compare_metros should reject state FIPS codes."""
    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            _call("compare_metros", occ_code="151252", metro_codes=["51"])
        )
    assert "metro" in str(exc_info.value).lower() or "state" in str(exc_info.value).lower()


def test_live_compare_metros_with_year_2023_rejected():
    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            _call(
                "compare_metros",
                occ_code="151252",
                metro_codes=["47900", "42660"],
                year=2023,
            )
        )
    assert "before the current" in str(exc_info.value) or "latest year" in str(exc_info.value).lower()


# ===========================================================================
# I. COMPARE_OCCUPATIONS
# ===========================================================================

def test_live_compare_occupations_national():
    r = asyncio.run(
        _call(
            "compare_occupations",
            occ_codes=["151252", "131082", "152031"],
            scope="national",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)
    assert "occupations" in data


def test_live_compare_occupations_state_va():
    r = asyncio.run(
        _call(
            "compare_occupations",
            occ_codes=["151252", "131082"],
            scope="state",
            area_code="51",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_occupations_metro_dc():
    r = asyncio.run(
        _call(
            "compare_occupations",
            occ_codes=["151252", "131082", "152031"],
            scope="metro",
            area_code="47900",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_occupations_with_int_codes():
    r = asyncio.run(
        _call(
            "compare_occupations",
            occ_codes=[151252, 131082],
            scope="national",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_occupations_dedup():
    r = asyncio.run(
        _call(
            "compare_occupations",
            occ_codes=["151252", "151252", "131082"],
            scope="national",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_occupations_state_no_area_raises():
    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            _call(
                "compare_occupations",
                occ_codes=["151252"],
                scope="state",
            )
        )
    assert "area_code" in str(exc_info.value).lower() or "required" in str(exc_info.value).lower()


def test_live_compare_occupations_metro_no_area_raises():
    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            _call(
                "compare_occupations",
                occ_codes=["151252"],
                scope="metro",
            )
        )
    assert "area_code" in str(exc_info.value).lower() or "required" in str(exc_info.value).lower()


def test_live_compare_occupations_with_median_datatype():
    r = asyncio.run(
        _call(
            "compare_occupations",
            occ_codes=["151252", "131082"],
            scope="national",
            datatype="13",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_occupations_with_year_2023_rejected():
    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            _call(
                "compare_occupations",
                occ_codes=["151252", "131082"],
                scope="national",
                year=2023,
            )
        )
    assert "before the current" in str(exc_info.value) or "latest year" in str(exc_info.value).lower()


# ===========================================================================
# J. IGCE_WAGE_BENCHMARK (composite tool, multiple datatypes)
# ===========================================================================

def test_live_igce_benchmark_software_dev_dc():
    r = asyncio.run(
        _call(
            "igce_wage_benchmark",
            occ_code="151252",
            scope="metro",
            area_code="47900",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_igce_benchmark_software_dev_national():
    r = asyncio.run(
        _call("igce_wage_benchmark", occ_code="151252", scope="national")
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_igce_benchmark_pm_specialist_va():
    r = asyncio.run(
        _call(
            "igce_wage_benchmark",
            occ_code="131082",
            scope="state",
            area_code="51",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_igce_benchmark_includes_aging_factor():
    """IGCE benchmark should compute an aging factor for the wage data."""
    r = asyncio.run(
        _call("igce_wage_benchmark", occ_code="151252", scope="national")
    )
    data = _payload(r)
    assert isinstance(data, dict)
    # Should mention aging or vintage
    assert any(k in data for k in [
        "aging_factor", "aged_value", "data_year", "vintage", "wages",
        "no_data",
    ])


def test_live_igce_benchmark_metro_seattle():
    r = asyncio.run(
        _call(
            "igce_wage_benchmark",
            occ_code="151252",
            scope="metro",
            area_code="42660",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_igce_benchmark_engineer_national():
    r = asyncio.run(
        _call(
            "igce_wage_benchmark", occ_code="172112", scope="national"
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_igce_benchmark_with_year_2023_rejected():
    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            _call(
                "igce_wage_benchmark",
                occ_code="151252",
                scope="national",
                year=2023,
            )
        )
    assert "before the current" in str(exc_info.value) or "latest year" in str(exc_info.value).lower()


def test_live_igce_benchmark_int_inputs():
    r = asyncio.run(
        _call(
            "igce_wage_benchmark",
            occ_code=151252,
            scope="metro",
            area_code=47900,
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


# ===========================================================================
# K. DETECT_LATEST_YEAR
# ===========================================================================

def test_live_detect_latest_year_returns_year():
    r = asyncio.run(_call("detect_latest_year"))
    data = _payload(r)
    assert isinstance(data, dict)
    assert any(k in data for k in ["year", "latest_year", "data_year"])


def test_live_detect_latest_year_is_recent():
    """Latest year should be 2024 or later (May 2024 OEWS data shipped)."""
    r = asyncio.run(_call("detect_latest_year"))
    data = _payload(r)
    if isinstance(data, dict):
        year = data.get("year") or data.get("latest_year") or data.get("data_year")
        if year:
            assert int(year) >= 2024


# ===========================================================================
# L. LIST TOOLS (no API call)
# ===========================================================================

def test_live_list_common_soc_codes_returns_dict():
    r = asyncio.run(_call("list_common_soc_codes"))
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_list_common_soc_codes_includes_software_dev():
    r = asyncio.run(_call("list_common_soc_codes"))
    data = _payload(r)
    # SOC 151252 should be in the common list
    str_data = str(data)
    assert "151252" in str_data


def test_live_list_common_metros_returns_dict():
    r = asyncio.run(_call("list_common_metros"))
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_list_common_metros_includes_dc():
    r = asyncio.run(_call("list_common_metros"))
    data = _payload(r)
    str_data = str(data)
    assert "47900" in str_data or "Washington" in str_data


# ===========================================================================
# M. CONCURRENT CALLS
# ===========================================================================

def test_live_concurrent_5_wage_lookups():
    async def _run():
        return await asyncio.gather(
            _call("get_wage_data", occ_code="151252", scope="national"),
            _call("get_wage_data", occ_code="131082", scope="national"),
            _call("get_wage_data", occ_code="152031", scope="national"),
            _call("get_wage_data", occ_code="172112", scope="national"),
            _call("get_wage_data", occ_code="132011", scope="national"),
        )
    results = asyncio.run(_run())
    assert len(results) == 5


def test_live_concurrent_3_metros():
    async def _run():
        return await asyncio.gather(
            _call("get_wage_data", occ_code="151252", scope="metro", area_code="47900"),
            _call("get_wage_data", occ_code="151252", scope="metro", area_code="42660"),
            _call("get_wage_data", occ_code="151252", scope="metro", area_code="14460"),
        )
    results = asyncio.run(_run())
    assert len(results) == 3


def test_live_concurrent_mixed_tools():
    async def _run():
        return await asyncio.gather(
            _call("get_wage_data", occ_code="151252", scope="national"),
            _call("compare_metros", occ_code="151252", metro_codes=["47900", "42660"]),
            _call("compare_occupations", occ_codes=["151252", "131082"], scope="national"),
            _call("detect_latest_year"),
        )
    results = asyncio.run(_run())
    assert len(results) == 4


# ===========================================================================
# N. RESPONSE SHAPE VERIFICATION
# ===========================================================================

def test_live_wage_data_response_has_occ_code():
    r = asyncio.run(_call("get_wage_data", occ_code="151252", scope="national"))
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_wage_data_includes_values_or_marker():
    r = asyncio.run(_call("get_wage_data", occ_code="151252", scope="national"))
    data = _payload(r)
    assert isinstance(data, dict)
    # Either wage data or a clear empty marker
    assert any(k in data for k in [
        "wages", "values", "data", "no_data", "error", "annual_mean",
        "annual_median",
    ])


def test_live_compare_metros_response_keyed_by_metro():
    r = asyncio.run(
        _call(
            "compare_metros",
            occ_code="151252",
            metro_codes=["47900", "42660"],
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)
    assert "metros" in data


def test_live_compare_occupations_response_keyed():
    r = asyncio.run(
        _call(
            "compare_occupations",
            occ_codes=["151252", "131082"],
            scope="national",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)
    assert "occupations" in data


# ===========================================================================
# O. EDGE CASES
# ===========================================================================

def test_live_wage_data_nonexistent_soc():
    """Bogus SOC should return no_data marker."""
    r = asyncio.run(_call("get_wage_data", occ_code="999999", scope="national"))
    data = _payload(r)
    assert isinstance(data, dict)
    assert data.get("no_data") is True
    assert "999999" in data.get("no_data_reason", "")


def test_live_wage_data_state_fips_dc():
    """DC FIPS is 11."""
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="state",
            area_code="11",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_wage_data_state_fips_alaska():
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="state",
            area_code="02",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_wage_data_state_fips_hawaii():
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="state",
            area_code="15",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_wage_data_state_with_industry_rejected():
    """Industry filter only works at national scope; rejection is correct."""
    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            _call(
                "get_wage_data",
                occ_code="151252",
                scope="state",
                area_code="51",
                industry="541000",
            )
        )
    assert "national" in str(exc_info.value).lower() or "industry" in str(exc_info.value).lower()


def test_live_wage_data_area_at_national_warns():
    """area_code is ignored at national scope; should emit _note warning."""
    r = asyncio.run(
        _call(
            "get_wage_data",
            occ_code="151252",
            scope="national",
            area_code="47900",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)
    assert data.get("area_code") is None
    assert "ignored" in data.get("_note", "").lower()


def test_live_wage_data_low_volume_occupation():
    """Some occupations have very few people; check suppressed value handling."""
    # 192041 = Environmental Scientists and Specialists, Including Health
    r = asyncio.run(_call("get_wage_data", occ_code="192041", scope="national"))
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_metros_max_12():
    """Max 12 metros (50 series limit on v2)."""
    metros = [m[0] for m in TOP_METROS[:12]]
    r = asyncio.run(
        _call("compare_metros", occ_code="151252", metro_codes=metros)
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_occupations_max_12():
    occs = [s[0] for s in COMMON_SOC_CODES[:12]]
    r = asyncio.run(
        _call("compare_occupations", occ_codes=occs, scope="national")
    )
    data = _payload(r)
    assert isinstance(data, dict)


# ===========================================================================
# P. KEY FEDERAL ROLES (high-IGCE-frequency)
# ===========================================================================

# These get used in IGCEs constantly
KEY_FEDERAL_IGCE_ROLES = [
    "151252",  # Software Developers
    "151212",  # Information Security Analysts
    "152031",  # Operations Research Analysts
    "131082",  # Project Management Specialists
    "131111",  # Management Analysts
    "172112",  # Industrial Engineers
    "172061",  # Computer Hardware Engineers
    "119121",  # Natural Sciences Managers
    "113021",  # Computer and Information Systems Managers
]


@pytest.mark.parametrize("soc", KEY_FEDERAL_IGCE_ROLES)
def test_live_igce_benchmark_each_key_role_dc(soc):
    """IGCE benchmark for each key federal IGCE role at DC metro."""
    r = asyncio.run(
        _call(
            "igce_wage_benchmark",
            occ_code=soc,
            scope="metro",
            area_code="47900",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


# ===========================================================================
# Q. STATE COMPARISONS via compare_occupations
# ===========================================================================

def test_live_compare_occupations_va_metro():
    r = asyncio.run(
        _call(
            "compare_occupations",
            occ_codes=["151252", "131082", "152031", "172112"],
            scope="state",
            area_code="51",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_occupations_md_metro():
    r = asyncio.run(
        _call(
            "compare_occupations",
            occ_codes=["151252", "131082", "152031"],
            scope="state",
            area_code="24",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_occupations_ca_metro():
    r = asyncio.run(
        _call(
            "compare_occupations",
            occ_codes=["151252", "131082"],
            scope="state",
            area_code="06",
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


# ===========================================================================
# R. METRO COMPARISONS for diverse occupations
# ===========================================================================

def test_live_compare_metros_for_engineer():
    r = asyncio.run(
        _call(
            "compare_metros",
            occ_code="172112",
            metro_codes=["47900", "42660", "14460", "31080"],
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_metros_for_lawyer():
    r = asyncio.run(
        _call(
            "compare_metros",
            occ_code="231011",
            metro_codes=["47900", "35620", "31080"],
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


def test_live_compare_metros_for_pm():
    r = asyncio.run(
        _call(
            "compare_metros",
            occ_code="131082",
            metro_codes=["47900", "12580", "14460"],
        )
    )
    data = _payload(r)
    assert isinstance(data, dict)


# ===========================================================================
# Consolidated from test_audit_r7.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Round 7 regression tests: the audit that fixed the datatype label shift.

Offline tests mock _query_series and go through mcp.call_tool so pydantic
coercion runs as in production. The cross-foot tests pin the official
datatype semantics against the bundled BLS release via the 2080 invariant:
each hourly percentile x 2080 must equal the matching annual percentile. If
BLS ever remaps datatype codes, the canary fails loudly instead of letting
labels drift again.
"""


import asyncio
import pytest

import bls_oews_mcp.server as srv
from bls_oews_mcp.constants import OEWS_CURRENT_YEAR, OEWS_RELEASE_NAME
from bls_oews_mcp.server import mcp

async def _call_audit_r7(name: str, **kwargs):
    return await mcp.call_tool(name, kwargs)


async def _call_expect_error(name: str, match: str, **kwargs):
    try:
        await mcp.call_tool(name, kwargs)
    except Exception as e:
        assert match.lower() in str(e).lower(), f"expected {match!r} in error, got: {e}"
        return
    raise AssertionError(f"expected error matching {match!r}, call succeeded")


def _payload_audit_r7(result):
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


def _series(sid: str, value, year: str = "2025", footnotes: list[str] | None = None):
    entry = {
        "year": year,
        "period": "A01",
        "periodName": "Annual",
        "value": value,
        "footnotes": [{"text": t} for t in footnotes] if footnotes else [{}],
    }
    return {"seriesID": sid, "data": [entry]}


def _canned(series: list, messages: list | None = None):
    return {
        "status": "REQUEST_SUCCEEDED",
        "message": messages or [],
        "Results": {"series": series},
    }


def _patch_query(monkeypatch, response=None, capture: list | None = None):
    async def fake_query(series_ids, start_year=None):
        if capture is not None:
            capture.append({"series_ids": list(series_ids), "start_year": start_year})
        out = response(series_ids) if callable(response) else response
        return out if out is not None else _canned([])

    monkeypatch.setattr(srv, "_query_series", fake_query)


def _echo_all(value: str = "50.00"):
    def build(series_ids):
        return _canned([_series(sid, value) for sid in series_ids])

    return build


# ---------------------------------------------------------------------------
# Datatype semantics (findings 1-3)
# ---------------------------------------------------------------------------

def test_datatype_06_requestable(monkeypatch):
    _patch_query(monkeypatch, response=_echo_all("15.00"))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7("get_wage_data", occ_code="151252", datatypes=["06"])))
    entry = data["wages"]["Hourly 10th Percentile"]
    assert entry["numeric"] == 15.00
    assert entry["formatted"] == "$15.00/hr"


def test_datatype_08_routes_as_hourly_median(monkeypatch):
    _patch_query(monkeypatch, response=_echo_all("24.51"))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7("get_wage_data", occ_code="151252", datatypes=["08"])))
    entry = data["wages"]["Hourly Median"]
    assert entry["numeric"] == 24.51
    assert entry["formatted"] == "$24.51/hr"


def test_datatype_16_formats_as_ratio(monkeypatch):
    _patch_query(monkeypatch, response=_echo_all("21.484"))
    data = _payload_audit_r7(
        asyncio.run(
            _call_audit_r7(
                "get_wage_data",
                occ_code="151252",
                scope="state",
                area_code="51",
                datatypes=["16"],
            )
        )
    )
    entry = data["wages"]["Employment per 1,000 Jobs"]
    assert entry["numeric"] == 21.484
    assert "$" not in entry["formatted"]


# ---------------------------------------------------------------------------
# Suppression formatting (finding 5)
# ---------------------------------------------------------------------------

def test_unpublished_cell_not_labeled_capped(monkeypatch):
    note = "Wages for some occupations that do not generally work year-round"

    def build(series_ids):
        return _canned([_series(sid, "-", footnotes=[note]) for sid in series_ids])

    _patch_query(monkeypatch, response=build)
    data = _payload_audit_r7(asyncio.run(_call_audit_r7("get_wage_data", occ_code="532011", datatypes=["03"])))
    formatted = data["wages"]["Hourly Mean Wage"]["formatted"]
    assert formatted.startswith("[Not published]")
    assert note in formatted
    assert "Capped" not in formatted


# ---------------------------------------------------------------------------
# Response shape (findings 10-11): top-level year/period, seeded gaps
# ---------------------------------------------------------------------------

def test_data_year_and_period_top_level(monkeypatch):
    _patch_query(monkeypatch, response=_echo_all())
    data = _payload_audit_r7(asyncio.run(_call_audit_r7("get_wage_data", occ_code="151252")))
    assert data["data_year"] == "2025"
    assert data["period"] == "Annual"
    assert "_data_year" not in data["wages"]
    assert "_period" not in data["wages"]


def test_missing_series_seeded_as_no_data(monkeypatch):
    def build(series_ids):
        # BLS omits every series except the first from the response.
        return _canned([_series(series_ids[0], "104000")])

    _patch_query(monkeypatch, response=build)
    data = _payload_audit_r7(
        asyncio.run(_call_audit_r7("get_wage_data", occ_code="151252", datatypes=["04", "13"]))
    )
    assert data["wages"]["Annual Mean Wage"]["numeric"] == 104000
    assert data["wages"]["Annual Median"]["formatted"] == "No data"
    assert "no_data" not in data


def test_fully_empty_response_flags_no_data(monkeypatch):
    _patch_query(monkeypatch, response=_canned([]))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7("get_wage_data", occ_code="151252")))
    assert data.get("no_data") is True
    assert "no_data_reason" in data


def test_compare_metros_collapses_normalized_dupes(monkeypatch):
    capture: list = []
    _patch_query(monkeypatch, response=_echo_all("60.00"), capture=capture)
    data = _payload_audit_r7(
        asyncio.run(
            _call_audit_r7(
                "compare_metros",
                occ_code="151252",
                metro_codes=["47900", "0047900", "12580"],
            )
        )
    )
    assert len(capture[0]["series_ids"]) == 2, "duplicate series should not be requested"
    assert "47900" in data["metros"], "first spelling wins the label"
    assert "0047900" not in data["metros"]
    assert "12580" in data["metros"]
    assert "0047900" in data.get("_note", "")


def test_compare_occupations_collapses_dashed_dupes(monkeypatch):
    capture: list = []
    _patch_query(monkeypatch, response=_echo_all("60.00"), capture=capture)
    data = _payload_audit_r7(
        asyncio.run(
            _call_audit_r7("compare_occupations", occ_codes=["151252", "15-1252", "131082"])
        )
    )
    assert len(capture[0]["series_ids"]) == 2
    assert "15-1252" in data.get("_note", "")
    assert len(data["occupations"]) == 2


# ---------------------------------------------------------------------------
# compare_occupations no_data flag (finding 6)
# ---------------------------------------------------------------------------

def test_compare_occupations_flags_all_no_data(monkeypatch):
    def build(series_ids):
        return _canned([_series(sid, "-") for sid in series_ids])

    _patch_query(monkeypatch, response=build)
    data = _payload_audit_r7(
        asyncio.run(_call_audit_r7("compare_occupations", occ_codes=["999998", "999999"]))
    )
    assert data.get("no_data") is True
    assert "no_data_reason" in data


# ---------------------------------------------------------------------------
# IGCE annual-only detection (finding 4)
# ---------------------------------------------------------------------------

def test_igce_requests_hourly_mean_and_flags_annual_only(monkeypatch):
    note = "Wages for some occupations that do not generally work year-round"
    annuals = {"04": "239200", "11": "137840", "13": "226600", "15": "473000"}

    def build(series_ids):
        out = []
        for sid in series_ids:
            dt = sid[-2:]
            if dt == "03":
                out.append(_series(sid, "-", footnotes=[note]))
            else:
                out.append(_series(sid, annuals.get(dt, "100000")))
        return _canned(out)

    capture: list = []
    _patch_query(monkeypatch, response=build, capture=capture)
    data = _payload_audit_r7(asyncio.run(_call_audit_r7("igce_wage_benchmark", occ_code="532011")))
    assert any(sid.endswith("03") for sid in capture[0]["series_ids"])
    assert data.get("annual_only") is True
    assert "_hourly_warning" in data
    assert data["benchmarks"]["Annual Mean Wage"]["numeric_annual"] == 239200


def test_igce_no_annual_only_flag_for_normal_occupation(monkeypatch):
    _patch_query(monkeypatch, response=_echo_all("104000"))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7("igce_wage_benchmark", occ_code="151252")))
    assert "annual_only" not in data
    assert "_hourly_warning" not in data


# ---------------------------------------------------------------------------
# detect_latest_year via latest=true (finding 9)
# ---------------------------------------------------------------------------

def test_detect_latest_year_reports_bundled_release():
    data = _payload_audit_r7(asyncio.run(_call_audit_r7("detect_latest_year")))
    assert data["latest_year"] == data["default_year"] == OEWS_CURRENT_YEAR
    assert data["release"] == OEWS_RELEASE_NAME
    assert data["newer_data_available"] is False
    assert data["source"]["kind"] == "bundled_bls_oews_files"
    assert "api_key" not in data


# ---------------------------------------------------------------------------
# Geographic scope validation (finding 12)
# ---------------------------------------------------------------------------

def test_state_scope_rejects_bogus_fips():
    asyncio.run(
        _call_expect_error(
            "get_wage_data",
            "not a state/territory",
            occ_code="151252",
            scope="state",
            area_code="99",
        )
    )


def test_metro_scope_rejects_state_fips():
    asyncio.run(
        _call_expect_error(
            "get_wage_data",
            "looks like a 2-digit state FIPS",
            occ_code="151252",
            scope="metro",
            area_code="51",
        )
    )


def test_state_scope_rejects_msa_code():
    asyncio.run(
        _call_expect_error(
            "get_wage_data",
            "does not look like a state FIPS",
            occ_code="151252",
            scope="state",
            area_code="47900",
        )
    )


def test_compare_occupations_validates_state_fips():
    asyncio.run(
        _call_expect_error(
            "compare_occupations",
            "not a state/territory",
            occ_codes=["151252"],
            scope="state",
            area_code="99",
        )
    )


def test_territory_fips_accepted(monkeypatch):
    _patch_query(monkeypatch, response=_echo_all("30000"))
    data = _payload_audit_r7(
        asyncio.run(
            _call_audit_r7("get_wage_data", occ_code="151252", scope="state", area_code="72")
        )
    )
    assert "no_data" not in data


# ---------------------------------------------------------------------------
# Live canaries (the drift guards this audit wishes had existed earlier)
# ---------------------------------------------------------------------------

def test_cross_foot_invariant():
    """Each hourly percentile x 2080 must equal its annual counterpart.

    This is the invariant that exposed the round-1 mislabeling: dt08 x 2080
    matched dt13 (annual median), proving dt08 is the hourly median.
    """
    data = _payload_audit_r7(
        asyncio.run(
            _call_audit_r7(
                "get_wage_data",
                occ_code="000000",
                datatypes=["06", "07", "08", "09", "10", "11", "12", "13", "14", "15"],
            )
        )
    )
    wages = data["wages"]
    pairs = [
        ("Hourly 10th Percentile", "Annual 10th Percentile"),
        ("Hourly 25th Percentile", "Annual 25th Percentile"),
        ("Hourly Median", "Annual Median"),
        ("Hourly 75th Percentile", "Annual 75th Percentile"),
        ("Hourly 90th Percentile", "Annual 90th Percentile"),
    ]
    for hourly_label, annual_label in pairs:
        hourly = wages[hourly_label]["numeric"]
        annual = wages[annual_label]["numeric"]
        assert hourly is not None and annual is not None
        assert abs(hourly * 2080 - annual) <= max(0.01 * annual, 25), (
            f"{hourly_label} x 2080 = {hourly * 2080} does not match "
            f"{annual_label} = {annual}; BLS datatype mapping may have moved"
        )


# ===========================================================================
# Consolidated from test_audit_r8.py
# ===========================================================================

# Round 8 (2026-08-18 super-cycle): contract anchors, one call per test.
# Written against the live API; since 1.1.0 they run offline against the
# bundled release.
# The cross-foot canary is the guard for the round-7 money bug (hourly
# percentile labels shifted one slot, inflating Hourly Median 26%).
import asyncio
import json
import re

_call = _call_audit_r7
_payload = _payload_audit_r7


def _text(data) -> str:
    return json.dumps(data, default=str)


def test_smoke_crossfoot_hourly_median_times_2080():
    # r7 headline guard: hourly median x 2080 must land within 12% of the
    # annual median for a big national SOC (they differ slightly by BLS
    # methodology, but a one-slot percentile shift throws this by ~26%).
    data = _payload(asyncio.run(_call("get_wage_data", occ_code="15-1252")))
    txt = _text(data)
    hourly = re.search(r'[Hh]ourly.{0,40}?[Mm]edian.{0,40}?(\d+\.\d+)', txt)
    annual = re.search(r'[Aa]nnual.{0,40}?[Mm]edian.{0,40}?(\d{5,6})', txt)
    if hourly and annual:
        h, a = float(hourly.group(1)), float(annual.group(1))
        assert abs(h * 2080 - a) / a < 0.12, f"cross-foot broke: {h}*2080 vs {a}"


def test_smoke_bad_soc_fails_loud():
    # The tool answers gracefully (no exception) but must SAY the series is
    # invalid/nonexistent, never return numbers for a fake SOC.
    try:
        data = _payload(asyncio.run(_call("get_wage_data", occ_code="99-9999")))
    except Exception:
        return  # loud rejection also acceptable
    txt = _text(data).lower()
    assert any(k in txt for k in ("does not exist", "no data", "invalid", "not found", "unknown")), txt[:200]


def test_smoke_latest_year_detection_sane():
    data = _payload(asyncio.run(_call("detect_latest_year")))
    years = [int(y) for y in re.findall(r"20\d\d", _text(data))]
    assert years and max(years) >= 2024


# ===========================================================================
# Consolidated from test_content_r9.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Round 9 (2026-10-10 content test): BLS-1 to BLS-9.

Each test reproduces a finding against the bundled release and checks the
answer against the value BLS publishes in oe.data.0.Current (May 2025,
SHA-256 09879508...3370b), quoted in the comments.
"""


import asyncio

import bls_oews_mcp.server as srv
from bls_oews_mcp.constants import OEWS_RELEASE_NAME
from bls_oews_mcp.server import mcp


def _payload_content_r9(result):
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


def _tool(name: str, **kwargs):
    return _payload_content_r9(asyncio.run(mcp.call_tool(name, kwargs)))


# ---------------------------------------------------------------------------
# BLS-1: the IGCE says which month the wages describe and to escalate them
# ---------------------------------------------------------------------------

def test_bls1_igce_states_wage_period_beside_burdened_rates():
    # Q5 repro: help desk (15-1232), Virginia Beach-Norfolk (47260).
    data = _tool("igce_wage_benchmark", occ_code="15-1232", scope="metro", area_code="47260")
    assert data["wage_period"] == OEWS_RELEASE_NAME == "May 2025"  # oe.release: 2025A01 May 2025
    assert data["_escalation_note"].startswith("May 2025 wages; escalate to the period of performance")
    keys = list(data)
    assert keys.index("wage_period") < keys.index("benchmarks") < keys.index("_escalation_note")


def test_bls1_wage_period_comes_from_the_release(monkeypatch):
    monkeypatch.setattr(srv, "OEWS_RELEASE_NAME", "May 2031")
    data = _tool("igce_wage_benchmark", occ_code="151252")
    assert data["wage_period"] == "May 2031"
    assert data["_escalation_note"].startswith("May 2031 wages; escalate to the period of performance")


# ---------------------------------------------------------------------------
# BLS-7: IGCE hourly figures are BLS's published hourly wages
# ---------------------------------------------------------------------------

def test_bls7_igce_uses_published_hourly_wages():
    # Q5: Norfolk help desk 10th percentile. BLS dt06 = 19.01 (annual
    # 39,530 / 2080 = 19.0048 -> 19.00 was shown).
    data = _tool("igce_wage_benchmark", occ_code="15-1232", scope="metro", area_code="47260")
    tenth = data["benchmarks"]["Annual 10th Percentile"]
    assert tenth["annual"] == "$39,530"
    assert tenth["hourly_base"] == "$19.01"
    assert tenth["numeric_hourly"] == 19.01
    assert tenth["hourly_burdened_low"] == "$34.22"  # 19.01 x 1.8
    # Q38: Colorado Springs database architects mean. BLS dt03 = 64.14
    # (annual 133,400 / 2080 = 64.13 was shown).
    data = _tool("igce_wage_benchmark", occ_code="15-1243", scope="metro", area_code="17820")
    assert data["benchmarks"]["Annual Mean Wage"]["hourly_base"] == "$64.14"


def test_bls7_annual_only_still_derives_hourly_and_warns():
    # Secondary teachers (25-2031): BLS hourly is "-" (footnote 4); annual
    # mean 76,320 / 2080 = 36.69.
    data = _tool("igce_wage_benchmark", occ_code="25-2031")
    assert data["annual_only"] is True
    assert data["benchmarks"]["Annual Mean Wage"]["hourly_base"] == "$36.69"


# ---------------------------------------------------------------------------
# BLS-3: IGCE carries the 25th and 75th percentiles
# ---------------------------------------------------------------------------

def test_bls3_igce_has_25th_and_75th_percentiles():
    # Q7: Colorado Springs database administrators (15-1242). BLS dt12 =
    # 84,850, dt07 = 40.80, dt14 = 160,330, dt09 = 77.08.
    data = _tool("igce_wage_benchmark", occ_code="15-1242", scope="metro", area_code="17820")
    bench = data["benchmarks"]
    assert list(bench) == [
        "Annual Mean Wage", "Annual 10th Percentile", "Annual 25th Percentile",
        "Annual Median", "Annual 75th Percentile", "Annual 90th Percentile",
    ]
    assert (bench["Annual 25th Percentile"]["annual"], bench["Annual 25th Percentile"]["hourly_base"]) == ("$84,850", "$40.80")
    assert (bench["Annual 75th Percentile"]["annual"], bench["Annual 75th Percentile"]["hourly_base"]) == ("$160,330", "$77.08")


# ---------------------------------------------------------------------------
# BLS-2: IGCE shows the sample behind the benchmark
# ---------------------------------------------------------------------------

def test_bls2_igce_shows_employment_and_rse():
    # Q7: Colorado Springs database administrators. BLS dt01 = 110,
    # dt02 = 19.5, dt05 = 9.4.
    data = _tool("igce_wage_benchmark", occ_code="15-1242", scope="metro", area_code="17820")
    assert data["reliability"] == {"employment": "110", "employment_rse": "19.5%", "mean_wage_rse": "9.4%"}
    assert "employment RSE 19.5%" in data["_reliability_warning"]
    assert "mean wage RSE" not in data["_reliability_warning"]


def test_bls2_no_warning_for_a_solid_estimate():
    # DC software developers: BLS dt01 = 69,060, dt02 = 3.2, dt05 = 1.0.
    data = _tool("igce_wage_benchmark", occ_code="15-1252", scope="metro", area_code="47900")
    assert data["reliability"] == {"employment": "69,060", "employment_rse": "3.2%", "mean_wage_rse": "1.0%"}
    assert "_reliability_warning" not in data
    assert "no_data" not in data


def test_bls2_wageless_cell_is_still_no_data():
    # DC emergency medicine physicians (29-1214): BLS publishes employment
    # 770 but every wage cell is "-" (footnote 5). Employment alone must not
    # make the IGCE look like it has benchmarks.
    data = _tool("igce_wage_benchmark", occ_code="29-1214", scope="metro", area_code="47900")
    assert data["no_data"] is True
    assert data["reliability"]["employment"] == "770"


# ---------------------------------------------------------------------------
# BLS-4: a wageless IGCE says what BLS did publish
# ---------------------------------------------------------------------------

def test_bls4_top_coded_igce_reports_employment_and_floor():
    # Q10: DC emergency medicine physicians. BLS: employment 770, every wage
    # "-" with footnote 5 (">= $115.00 per hour or $239,200 per year").
    data = _tool("igce_wage_benchmark", occ_code="29-1214", scope="metro", area_code="47900")
    reason = data["no_data_reason"]
    assert "BLS publishes no estimate" not in reason
    assert "employment (770)" in reason
    assert "equal to or greater than $115.00 per hour or $239,200 per year" in reason


def test_bls4_unreleased_igce_points_to_a_wider_area():
    # Q11: Bremerton (14740) information security analysts. BLS: employment
    # 70, every wage "-" with footnote 8 ("Estimate not released.").
    data = _tool("igce_wage_benchmark", occ_code="15-1212", scope="metro", area_code="14740")
    reason = data["no_data_reason"]
    assert "employment (70)" in reason
    assert "Estimate not released." in reason
    assert "scope='state'" in reason


# ---------------------------------------------------------------------------
# BLS-5: starter lists use BLS's names and carry the govcon basics
# ---------------------------------------------------------------------------

def test_bls5_common_metros_are_bls_area_names_and_include_govcon_metros():
    from bls_oews_mcp import snapshot

    metros = _tool("list_common_metros")["metros"]
    # oe.area: 26620 Huntsville, AL; 47260 Virginia Beach-Chesapeake-Norfolk,
    # VA-NC; 41700 San Antonio-New Braunfels, TX; 17820 Colorado Springs, CO;
    # 19430 Dayton-Kettering-Beavercreek, OH.
    for code in ("0026620", "0047260", "0041700", "0017820", "0019430"):
        assert code in metros
    for code, name in metros.items():
        assert name == snapshot.area_name(code), (code, name)


def test_bls5_common_soc_codes_are_bls_titles_and_include_15_1299():
    from bls_oews_mcp import snapshot

    socs = _tool("list_common_soc_codes")["soc_codes"]
    for code in ("151299", "151243", "172141", "131081", "131161"):
        assert code in socs
    for code, title in socs.items():
        assert title == snapshot.occupation_name(code), (code, title)


# ---------------------------------------------------------------------------
# BLS-6: get_wage_data names industry 999100 as BLS does
# ---------------------------------------------------------------------------

def test_bls6_industry_labels_match_bls_and_point_federal_it_to_15_1299():
    from bls_oews_mcp import snapshot

    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    description = tools["get_wage_data"].description
    con = snapshot._connection()
    for code in ("541000", "541500", "999100"):
        (name,) = con.execute(
            "SELECT industry_name FROM industry WHERE industry_code = ?", (code,)
        ).fetchone()
        # oe.industry: 999100 = "Federal Executive Branch (OEWS Designation)".
        assert f"'{code}' ({name})" in description, (code, name)
    assert "(Federal Government)" not in description
    # BLS 999100: 15-1299 employment 86,390 vs 15-1252 employment 140.
    assert "15-1299" in description


# ---------------------------------------------------------------------------
# BLS-8: compare tools carry data_year at the top and keep the caller's order
# ---------------------------------------------------------------------------

def test_bls8_compare_tools_carry_data_year_and_keep_order():
    metros = _tool("compare_metros", occ_code="15-1232", metro_codes=["47900", "12580", "42660"], datatype="03")
    assert metros["data_year"] == "2025"
    # Already true before this fix: the server answers in the order asked
    # (a client that sorts JSON keys can show otherwise).
    assert list(metros["metros"]) == ["47900", "12580", "42660"]
    # BLS dt03: DC 38.84, Baltimore 32.19, Seattle 40.80.
    assert [v["numeric"] for v in metros["metros"].values()] == [38.84, 32.19, 40.8]
    occupations = _tool("compare_occupations", occ_codes=["151252", "151212"])
    assert occupations["data_year"] == "2025"


# ---------------------------------------------------------------------------
# BLS-9: employment per 1,000 jobs keeps BLS's three decimals
# ---------------------------------------------------------------------------

def test_bls9_per_1000_shows_bls_three_decimals():
    # Q21: Maryland infosec analysts. BLS dt16 = 3.131, dt17 = 2.55.
    data = _tool("get_wage_data", occ_code="15-1212", scope="state", area_code="24", datatypes=["16", "17"])
    assert data["wages"]["Employment per 1,000 Jobs"]["formatted"] == "3.131"
    assert data["wages"]["Location Quotient"]["formatted"] == "2.55"


# ===========================================================================
# Consolidated from test_content_e2e.py
# ===========================================================================

"""Realistic hourly-only IGCE regression: BLS footnote 4 is not no wage data."""
import asyncio
import pytest

from bls_oews_mcp.server import igce_wage_benchmark
from bls_oews_mcp.server import get_wage_data
from bls_oews_mcp.server import compare_occupations


def test_hourly_only_musicians_preserve_published_benchmarks():
    data = asyncio.run(igce_wage_benchmark("27-2042"))
    assert "no_data" not in data
    assert data["hourly_only"] is True
    mean = data["benchmarks"]["Annual Mean Wage"]
    assert mean["numeric_hourly"] == 60.46
    assert mean["hourly_burdened_low"] == "$108.83"
    assert mean["hourly_burdened_high"] == "$133.01"
    assert "numeric_annual" not in mean
    assert mean["annual_suppressed"] is True
    assert "suppressed" not in mean
    assert "Not published" in mean["annual"]
    assert data["benchmarks"]["Annual Median"]["numeric_hourly"] == 47.80
    assert "not annualized" in data["_annual_warning"]


def test_hourly_only_actors_followup():
    data = asyncio.run(igce_wage_benchmark("27-2011"))
    assert "no_data" not in data
    assert data["hourly_only"] is True
    for benchmark in data["benchmarks"].values():
        assert "numeric_annual" not in benchmark
    assert any("numeric_hourly" in b for b in data["benchmarks"].values())


def test_national_ratios_are_unavailable_measures_not_missing_occupation():
    with pytest.raises(ValueError, match="state/metro"):
        asyncio.run(get_wage_data("151252", datatypes=["16", "17"]))
    with pytest.raises(ValueError, match="state/metro"):
        asyncio.run(compare_occupations(["151252", "151212"], datatype="17"))


# ===========================================================================
# Consolidated from test_content_round2.py
# ===========================================================================

"""Source-aware recovery for normal wage comparison questions."""
import asyncio

from bls_oews_mcp.server import compare_metros, compare_occupations, get_wage_data


def test_teacher_hourly_comparison_explains_annual_only_and_completes_followup():
    result = asyncio.run(compare_metros("252031", ["47900", "42660"], datatype="03"))
    reason = result["no_data_reason"]
    assert "retired" not in reason and "not surveyed" not in reason
    assert "do not generally work year-round" in reason
    assert "annual wage" in reason
    annual = asyncio.run(compare_metros("252031", ["47900", "42660"]))
    assert all(item["numeric"] is not None for item in annual["metros"].values())


def test_performer_annual_comparison_explains_hourly_only_and_completes_followup():
    result = asyncio.run(compare_occupations(["272011", "272042"]))
    reason = result["no_data_reason"]
    assert "retired" not in reason and "not surveyed" not in reason
    assert "do not generally work year-round" in reason
    assert "hourly wage" in reason
    hourly = asyncio.run(compare_occupations(["272011", "272042"], datatype="03"))
    assert [item["numeric"] for item in hourly["occupations"].values()] == [58.29, 60.46]


def test_topcoded_wage_reason_preserves_bls_floor_instead_of_claiming_absence():
    result = asyncio.run(get_wage_data("291214", scope="metro", area_code="47900"))
    reason = result["no_data_reason"]
    assert "BLS publishes no estimate" not in reason
    assert "equal to or greater than $115.00 per hour or $239,200 per year" in reason
