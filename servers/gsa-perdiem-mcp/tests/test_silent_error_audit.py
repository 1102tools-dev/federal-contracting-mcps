# SPDX-License-Identifier: MIT
# Copyright (c) James Jenrette / 1102tools
"""Regression tests for the 2026-12-14 silent-error audit findings (#5-#14)."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from gsa_perdiem_mcp import server as srv


def _run(coro):
    return asyncio.run(coro)


def test_reserve_hourly_upstream_guards_zero_cap(monkeypatch):
    """#5: HOURLY_UPSTREAM_CAP <= 0 raises ToolError instead of IndexError."""
    monkeypatch.setattr(srv, "HOURLY_UPSTREAM_CAP", 0)
    monkeypatch.setattr(srv, "_upstream_starts", srv.collections.deque())
    with pytest.raises(ToolError, match="hourly budget of 0"):
        srv._reserve_hourly_upstream()


@pytest.mark.parametrize("city,state,county", [
    ("Chester", "MA", "Chester"),
    ("McLean", "VA", "McLean"),
])
def test_area_for_county_rejects_town_or_city_names(city, state, county):
    """#6: Non-county Census places/towns must not be accepted as counties."""
    r = _run(srv.lookup_city_perdiem(city, state, 2027, county=county))
    assert r["status"] == "invalid_county"


def test_lookup_zip_rejects_city_name_as_county():
    """#6: Passing a city name (Boston) as county for a ZIP returns invalid_county."""
    r = _run(srv.lookup_zip_perdiem("01054", 2027, county="Boston"))
    assert r["status"] == "invalid_county"


def test_area_for_county_rejects_contradictory_city_and_county():
    """#7: Contradictory city vs county outside place_map carve-outs is rejected."""
    r = _run(srv.lookup_city_perdiem("Dallas", "TX", 2027, county="Harris"))
    assert r["status"] == "invalid_county"


def test_unlisted_installation_still_resolves_by_county():
    """#7: Unlisted bases/installations without Census records still resolve by county."""
    r = _run(srv.lookup_city_perdiem("White Sands Missile Range", "NM", 2027, county="Dona Ana"))
    assert r["status"] == "resolved"
    assert r["is_standard_rate"] is True


def test_multistate_zip_does_not_collide_on_standard_rate():
    """#8: Cross-state 'S' collision must not match another state's Standard Rate."""
    # 13850 spans NY (269) and PA ('S'); Allegany is a NY Standard-Rate county.
    r = _run(srv.lookup_zip_perdiem("13850", 2027, county="Allegany"))
    assert "error" in r
    assert "No rate area for this ZIP matches the supplied county" in r["error"]
    # 20135 spans WV ('S') and VA (Loudoun); Clarke is a VA Standard-Rate county.
    r2 = _run(srv.lookup_zip_perdiem("20135", 2027, county="Clarke"))
    assert "error" in r2
    assert "No rate area for this ZIP matches the supplied county" in r2["error"]


@pytest.mark.parametrize("zip_code,county,expected_city", [
    ("02138", "Middlesex", "Boston / Cambridge"),
    ("90401", "Los Angeles", "Santa Monica"),
    ("17033", "Dauphin", "Hershey"),
])
def test_zip_county_includes_subcounty_carveout_destinations(zip_code, county, expected_city):
    """#9: Carve-out ZIPs accept their true Census county."""
    r = _run(srv.lookup_zip_perdiem(zip_code, 2027, county=county))
    assert r["status"] == "resolved"
    assert r["matched_city"] == expected_city


def test_unbundled_county_normalization_and_empty_guard(monkeypatch):
    """#10: Unbundled county filtering strips County/Parish, folds accents, guards empty cq."""
    async def fake_get(path: str):
        if path.startswith("zip/"):
            return {"rates": [{"rate": [{
                "city": "District of Columbia",
                "county": "Fairfax County",
                "meals": 76,
                "months": {"month": [{"short": "Jan", "value": 250}]},
            }]}]}
        return {"rates": [{"rate": [{
            "city": "Las Cruces",
            "county": "Doña Ana",
            "meals": 60,
            "months": {"month": [{"short": "Jan", "value": 120}]},
        }]}]}

    monkeypatch.setattr(srv, "_get", fake_get)
    # Punctuation-only county normalizes to "" and must not match everything.
    dot = _run(srv.lookup_zip_perdiem("22030", 2020, county="."))
    assert "error" in dot
    assert "No rate area for this ZIP matches" in dot["error"]

    # County suffix & accent folding work on unbundled years.
    ffx = _run(srv.lookup_zip_perdiem("22030", 2020, county="Fairfax County"))
    assert ffx["status"] == "resolved"
    assert ffx["matched_city"] == "District of Columbia"

    lc = _run(srv.lookup_city_perdiem("Las Cruces", "NM", 2020, county="Dona Ana County"))
    assert lc["status"] == "resolved"
    assert lc["matched_city"] == "Las Cruces"


def test_is_full_state_list_unbundled_and_single_nsa_states():
    """#11: Unbundled 2-NSA ambiguous cities and 1-NSA states are not treated as full-state dumps."""
    two_nsa_plus_std = {"rates": [{"rate": [
        {"city": "Alpha", "county": "A", "meals": 70, "months": {"month": [{"short": "Jan", "value": 150}]}},
        {"city": "Beta", "county": "B", "meals": 75, "months": {"month": [{"short": "Jan", "value": 160}]}},
        {"city": "Standard Rate", "county": "N/A", "standardRate": "true", "meals": 68, "months": {"month": [{"short": "Jan", "value": 110}]}},
    ]}]}
    # Unbundled year (2020): ambiguous with candidates, not unresolved.
    res_unbundled = srv._resolve_city(two_nsa_plus_std, "BorderTown", "VA", 2020)
    assert res_unbundled["status"] == "ambiguous"
    assert len(res_unbundled["candidates"]) == 3

    # 1-NSA state (AR has only Hot Springs in FY2027): [1 NSA, Standard Rate] is not a full-state dump.
    ar_resp = {"rates": [{"rate": [
        {"city": "Hot Springs", "county": "Garland", "meals": 74, "months": {"month": [{"short": "Jan", "value": 140}]}},
        {"city": "Standard Rate", "county": "N/A", "standardRate": "true", "meals": 68, "months": {"month": [{"short": "Jan", "value": 113}]}},
    ]}]}
    res_ar = srv._resolve_city(ar_resp, "Hot Springs Village", "AR", 2027)
    assert res_ar["status"] == "ambiguous"
    assert len(res_ar["candidates"]) == 2


def test_compare_locations_rejects_unknown_keys_and_preserves_full_error(monkeypatch):
    """#12: Unknown keys in locations[i] raise UserInputError; per-row errors aren't truncated at 200 chars."""
    with pytest.raises(srv.UserInputError, match=r"locations\[0\] has unknown key\(s\): conty"):
        _run(srv.compare_locations([{"city": "Austin", "state": "TX", "conty": "Travis"}], 2027))

    long_msg = "X" * 320
    async def fail_get(path: str):
        raise ToolError(long_msg)

    monkeypatch.setattr(srv, "_get", fail_get)
    r = _run(srv.compare_locations([{"city": "Boise", "state": "VA"}], 2027))
    assert r["locations"][0]["error"] == long_msg


def test_safe_int_catches_overflow():
    """#12: _safe_int catches OverflowError on inf / 1e400 instead of crashing."""
    assert srv._safe_int("inf") == 0
    assert srv._safe_int("-inf", default=7) == 7
    assert srv._safe_int("1e400", default=9) == 9
    assert srv._safe_int(float("inf"), default=5) == 5


def test_get_mie_breakdown_unbundled_fallback_filters_and_notes(monkeypatch):
    """#13: Unbundled M&IE skips non-positive totals, computes 75% when FirstLastDay is blank/0, and notes empty."""
    async def fake_tiers(path: str):
        return [
            None,
            {"total": 0},
            {"total": 68, "FirstLastDay": ""},
            {"total": 80, "FirstLastDay": "null"},
            {"total": 86, "FirstLastDay": 0},
        ]

    monkeypatch.setattr(srv, "_get", fake_tiers)
    r = _run(srv.get_mie_breakdown(2020))
    assert [t["total"] for t in r["tiers"]] == [68.0, 80.0, 86.0]
    assert [t["first_last_day_75pct"] for t in r["tiers"]] == [51.0, 60.0, 64.5]
    assert "note" not in r

    async def fake_empty(path: str):
        return []

    monkeypatch.setattr(srv, "_get", fake_empty)
    empty = _run(srv.get_mie_breakdown(2020))
    assert empty["tiers"] == []
    assert "no M&IE breakdown data" in empty["note"]


def test_check_sources_matches_two_digit_and_four_digit_fy():
    """#14: check_sources.py detects 2-digit FY28 as well as 4-digit FY2028 labels."""
    src = Path(__file__).resolve().parents[1] / "scripts" / "check_sources.py"
    text = src.read_text()
    m = re.search(r're\.findall\(r"([^"]+)"', text)
    assert m is not None
    pattern = m.group(1)
    sample = "<a>FY 28 Per Diem Rates</a> <a>FY29 Per Diem ZIP</a> <a>FY2030 Rates</a>"
    found = sorted({
        2000 + int(y) if len(y) == 2 else int(y)
        for y in re.findall(pattern, sample, re.IGNORECASE)
    })
    assert found == [2028, 2029, 2030]
