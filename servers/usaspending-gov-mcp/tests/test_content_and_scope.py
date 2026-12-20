"""USAspending MCP content corrections and scope guidance (releases 1.0.13 through 1.0.22)."""
from __future__ import annotations

# ===========================================================================
# Consolidated from test_content_fixes_1013.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Regression suite for the 2026-10-10 content test fixes (1.0.13).

Each test names the finding it covers (findings-usaspending.md, U1-U13) and
pins behavior changed in 1.0.13. Offline: the HTTP plumbing is replaced with recorders that
return trimmed copies of the live API answers seen on 2026-10-10.
"""


import asyncio
import os

import pytest

import usaspending_gov_mcp.server as srv
from usaspending_gov_mcp.server import mcp


LIVE = os.environ.get("USASPENDING_LIVE_TESTS") == "1"
live = pytest.mark.skipif(not LIVE, reason="requires USASPENDING_LIVE_TESTS=1")


@pytest.fixture(autouse=True)
def _reset_client():
    srv._client = None
    yield
    srv._client = None


@pytest.fixture
def fy2027(monkeypatch):
    """Pin 'today' to the content test date: FY2027 began ten days ago."""
    monkeypatch.setattr(srv, "_current_fiscal_year", lambda: 2027)
    return 2027


async def _call(name: str, **kwargs):
    return await mcp.call_tool(name, kwargs)


def _payload(result):
    if hasattr(result, "structured_content"):
        sc = result.structured_content
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    return result[1] if isinstance(result, tuple) else result


class _MockGet:
    def __init__(self, response):
        self.response = response
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        r = self.response(path, params) if callable(self.response) else self.response
        return __import__("copy").deepcopy(r)


class _MockPost:
    def __init__(self, response):
        self.response = response
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, path, json):
        self.calls.append((path, __import__("copy").deepcopy(json)))
        r = self.response(path, json) if callable(self.response) else self.response
        return __import__("copy").deepcopy(r)


# ===========================================================================
# U12 (P1): agency tools default to the last completed fiscal year
# ===========================================================================

# API answer for GET agency/097/obligations_by_award_category/ with no
# fiscal_year on 2026-10-10 (FY2027 to date): no year field at all.
DOD_OBLIGATIONS_FY2026 = {
    "total_aggregated_amount": 389671359952.77,
    "results": [{"category": "contracts", "aggregated_amount": 380016133917.28}],
}


def test_u12_obligations_by_award_category_defaults_to_last_completed_fy(monkeypatch, fy2027):
    mock = _MockGet(DOD_OBLIGATIONS_FY2026)
    monkeypatch.setattr(srv, "_get", mock)
    out = _payload(asyncio.run(_call("get_agency_obligations_by_award_category", toptier_code="097")))
    assert mock.calls[-1][1].get("fiscal_year") == "2026"
    assert out["fiscal_year"] == 2026
    assert "last completed" in out["fiscal_year_note"]


def test_u12_obligations_by_award_category_echoes_explicit_year(monkeypatch, fy2027):
    mock = _MockGet(DOD_OBLIGATIONS_FY2026)
    monkeypatch.setattr(srv, "_get", mock)
    out = _payload(asyncio.run(_call(
        "get_agency_obligations_by_award_category", toptier_code="097", fiscal_year=2025,
    )))
    assert mock.calls[-1][1]["fiscal_year"] == "2025"
    assert out["fiscal_year"] == 2025
    assert "fiscal_year_note" not in out


@pytest.mark.parametrize("tool,endpoint", [
    ("get_agency_overview", "/api/v2/agency/097/"),
    ("get_agency_awards", "/api/v2/agency/097/awards/"),
    ("get_agency_sub_agencies", "/api/v2/agency/097/sub_agency/"),
    ("get_agency_federal_accounts", "/api/v2/agency/097/federal_account/"),
    ("get_agency_object_classes", "/api/v2/agency/097/object_class/"),
    ("get_agency_program_activities", "/api/v2/agency/097/program_activity/"),
    ("get_agency_obligations_by_award_category", "/api/v2/agency/097/obligations_by_award_category/"),
])
def test_u12_every_agency_tool_defaults_to_last_completed_fy(monkeypatch, fy2027, tool, endpoint):
    mock = _MockGet({"results": []})
    monkeypatch.setattr(srv, "_get", mock)
    out = _payload(asyncio.run(_call(tool, toptier_code="097")))
    path, params = mock.calls[-1]
    assert path == endpoint
    assert params.get("fiscal_year") == "2026", f"{tool} sent {params}"
    assert out["fiscal_year"] == 2026


def test_u12_current_fy_still_reachable(monkeypatch, fy2027):
    mock = _MockGet({"fiscal_year": 2027, "obligations": 1000000.0})
    monkeypatch.setattr(srv, "_get", mock)
    out = _payload(asyncio.run(_call("get_agency_awards", toptier_code="097", fiscal_year=2027)))
    assert mock.calls[-1][1]["fiscal_year"] == "2027"
    assert out["fiscal_year"] == 2027


def test_u12_docstrings_say_the_default():
    for name in (
        "get_agency_overview", "get_agency_awards", "get_agency_sub_agencies",
        "get_agency_federal_accounts", "get_agency_object_classes",
        "get_agency_program_activities", "get_agency_obligations_by_award_category",
    ):
        doc = " ".join(getattr(srv, name).__doc__.split())
        assert "last completed fiscal year" in doc, name


# ===========================================================================
# U11 (P1): get_state_profile gets a year, defaults to last completed FY
# ===========================================================================

# API answer for recipient/state/24/?year=2026 (trimmed): no year field.
MD_2026 = {
    "name": "Maryland", "code": "MD", "fips": "24", "type": "state",
    "total_prime_amount": 96666882297.68, "total_prime_awards": 117372,
}


def test_u11_state_profile_defaults_to_last_completed_fy(monkeypatch, fy2027):
    mock = _MockGet(MD_2026)
    monkeypatch.setattr(srv, "_get", mock)
    out = _payload(asyncio.run(_call("get_state_profile", state_fips="24")))
    assert mock.calls[-1] == ("/api/v2/recipient/state/24/", {"year": "2026"})
    assert out["fiscal_year"] == 2026
    assert "year=2027" in out["fiscal_year_note"]


@pytest.mark.parametrize("year,sent,echo", [
    (2025, "2025", 2025), ("2024", "2024", 2024), ("all", "all", "all"), ("latest", "latest", "latest"),
])
def test_u11_state_profile_year_param(monkeypatch, fy2027, year, sent, echo):
    mock = _MockGet(MD_2026)
    monkeypatch.setattr(srv, "_get", mock)
    out = _payload(asyncio.run(_call("get_state_profile", state_fips="24", year=year)))
    assert mock.calls[-1][1] == {"year": sent}
    assert out["fiscal_year"] == echo
    assert "fiscal_year_note" not in out


@pytest.mark.parametrize("bad", ["2007", "2028", "last", "20x6"])
def test_u11_state_profile_rejects_bad_year(fy2027, bad):
    with pytest.raises(Exception):
        asyncio.run(_call("get_state_profile", state_fips="24", year=bad))


def test_u11_state_profile_docstring_no_longer_promises_breakdowns():
    doc = " ".join(srv.get_state_profile.__doc__.split())
    assert "top agencies, top recipients" not in doc
    assert "last completed fiscal year" in doc


@live
@pytest.mark.live_smoke
def test_live_u11_u12_defaults_return_full_year():
    """Live: the no-year answers are the full last-completed-FY figures."""
    fy = srv._last_completed_fiscal_year()

    async def both():
        a = await _call("get_agency_obligations_by_award_category", toptier_code="097")
        b = await _call("get_state_profile", state_fips="24")
        return _payload(a), _payload(b)

    out, st = asyncio.run(both())
    assert out["fiscal_year"] == fy
    assert out["total_aggregated_amount"] > 100e9
    assert st["fiscal_year"] == fy
    assert st["total_prime_amount"] > 10e9


# ===========================================================================
# U2 (P2): lookup_piid is an exact PIID lookup across contracts and IDVs
# ===========================================================================

def _piid_api(exact: dict[str, dict], keyword_rows: dict[str, list]):
    """Fake USAspending: exact[PIID] = {'contracts': [...], 'idvs': [...]} rows
    for the award_ids filter; keyword_rows[group] = rows for keyword search."""
    def respond(path, body):
        f = body.get("filters", {})
        if path.endswith("spending_by_award_count/"):
            hits = {"contracts": 0, "idvs": 0}
            for pid in f.get("award_ids", []):
                for g in hits:
                    hits[g] += len(exact.get(pid, {}).get(g, []))
            return {"results": {**hits, "grants": 0, "loans": 0, "direct_payments": 0, "other": 0}}
        group = "idvs" if f["award_type_codes"][0].startswith("IDV") else "contracts"
        if "award_ids" in f:
            rows = [r for pid in f["award_ids"] for r in exact.get(pid, {}).get(group, [])]
        else:
            rows = keyword_rows.get(group, [])
        lim = body["limit"]
        return {"results": rows[:lim], "page_metadata": {"page": 1, "hasNext": len(rows) > lim}}
    return respond


OASIS_IDV = {"Award ID": "GS00Q14OADU108", "Recipient Name": "BOOZ ALLEN HAMILTON INC",
             "Award Amount": 0.0, "generated_internal_id": "CONT_IDV_GS00Q14OADU108_4732"}
CG_ORDER = {"Award ID": "70Z02319FADW01000", "Award Amount": 5.6e6,
            "generated_internal_id": "CONT_AWD_70Z02319FADW01000_7008_GS00Q14OADU108_4732"}


def test_u2_idv_piid_returns_the_idv_not_keyword_hits(monkeypatch):
    mock = _MockPost(_piid_api({"GS00Q14OADU108": {"idvs": [OASIS_IDV]}}, {"contracts": [CG_ORDER]}))
    monkeypatch.setattr(srv, "_post", mock)
    out = _payload(asyncio.run(_call("lookup_piid", piid="GS00Q14OADU108")))
    assert out["match"] == "exact"
    assert out["award_type"] == "idv"
    assert [r["generated_internal_id"] for r in out["results"]] == ["CONT_IDV_GS00Q14OADU108_4732"]
    assert out["ambiguous"] is False
    # keyword search never ran
    assert not any("keywords" in b.get("filters", {}) for _, b in mock.calls)


def test_u2_lowercase_piid_is_matched_exactly(monkeypatch):
    mock = _MockPost(_piid_api({"GS00Q14OADU108": {"idvs": [OASIS_IDV]}}, {}))
    monkeypatch.setattr(srv, "_post", mock)
    out = _payload(asyncio.run(_call("lookup_piid", piid="gs00q14oadu108")))
    assert out["match"] == "exact" and out["results"][0]["Award ID"] == "GS00Q14OADU108"


def test_u2_repeated_piid_is_flagged_ambiguous(monkeypatch):
    rows = [
        {"Award ID": "0001", "Recipient Name": "THE BOEING COMPANY", "Award Amount": 3.68e9,
         "Awarding Agency": "Department of Defense",
         "generated_internal_id": "CONT_AWD_0001_9700_FA852612D0001_9700"},
        {"Award ID": "0001", "Recipient Name": "V2X SYSTEMS LLC", "Award Amount": 1.22e9,
         "Awarding Agency": "Department of Defense",
         "generated_internal_id": "CONT_AWD_0001_9700_W52P1J05D0003_9700"},
    ] * 4
    mock = _MockPost(_piid_api({"0001": {"contracts": rows}}, {"contracts": [CG_ORDER]}))
    monkeypatch.setattr(srv, "_post", mock)
    out = _payload(asyncio.run(_call("lookup_piid", piid="0001")))
    assert out["match"] == "exact"
    assert out["ambiguous"] is True
    assert out["exact_match_count"]["contracts"] == 8
    assert "Ambiguous" in out["note"]
    assert out["results"][0]["parent_idv_piid"] == "FA852612D0001"
    assert all(r["Award ID"] == "0001" for r in out["results"])
    assert out["page_metadata"]["hasNext"] is True


def test_u2_contract_and_idv_both_checked(monkeypatch):
    order = {"Award ID": "X1234", "generated_internal_id":
             "CONT_AWD_X1234_4732_GS00Q14OADU108_4732"}
    idv = {**OASIS_IDV, "Award ID": "X1234", "generated_internal_id": "CONT_IDV_X1234_4732"}
    mock = _MockPost(_piid_api({"X1234": {"contracts": [order], "idvs": [idv]}}, {}))
    monkeypatch.setattr(srv, "_post", mock)
    out = _payload(asyncio.run(_call("lookup_piid", piid="X1234")))
    assert out["award_type"] == "contract_and_idv"
    assert {r["award_type"] for r in out["results"]} == {"contract", "idv"}
    assert out["ambiguous"] is True


def test_u2_keyword_fallback_is_labeled_fuzzy(monkeypatch):
    mock = _MockPost(_piid_api({}, {"contracts": [CG_ORDER]}))
    monkeypatch.setattr(srv, "_post", mock)
    out = _payload(asyncio.run(_call("lookup_piid", piid="47QTCK18D00")))
    assert out["match"] == "fuzzy"
    assert "keyword" in out["note"].lower()
    assert out["results"][0]["award_type"] == "contract"
    assert out["results"][0]["parent_idv_piid"] == "GS00Q14OADU108"


def test_u2_no_match(monkeypatch):
    mock = _MockPost(_piid_api({}, {}))
    monkeypatch.setattr(srv, "_post", mock)
    out = _payload(asyncio.run(_call("lookup_piid", piid="ZZZ999")))
    assert out["match"] == "none" and out["results"] == []


def test_u2_parent_idv_parser():
    assert srv._parent_idv_piid("CONT_AWD_0001_9700_W52P1J05D0003_9700") == "W52P1J05D0003"
    assert srv._parent_idv_piid("CONT_AWD_N0002417C2100_9700_-NONE-_-NONE-") is None
    assert srv._parent_idv_piid("CONT_IDV_GS00Q14OADU108_4732") is None
    assert srv._parent_idv_piid(None) is None


@live
def test_live_u2_oasis_idv_and_0001():
    async def both():
        a = await _call("lookup_piid", piid="GS00Q14OADU108")
        b = await _call("lookup_piid", piid="0001")
        return _payload(a), _payload(b)

    oasis, dup = asyncio.run(both())
    assert oasis["match"] == "exact" and oasis["award_type"] == "idv"
    assert oasis["results"][0]["generated_internal_id"] == "CONT_IDV_GS00Q14OADU108_4732"
    assert dup["ambiguous"] is True and dup["exact_match_count"]["contracts"] > 1000
    assert all(r["Award ID"] == "0001" for r in dup["results"])


# ===========================================================================
# U3 (P2): date_type (new_awards_only) on the search and aggregation tools
# ===========================================================================

VA_SDVOSB = dict(
    awarding_agency="Department of Veterans Affairs",
    set_aside_type_codes=["SDVOSBC", "SDVOSBS"],
    time_period_start="2025-10-01", time_period_end="2026-09-30",
)

U3_TOOLS = [
    ("get_award_count", {}),
    ("search_awards", {}),
    ("spending_by_category", {"category": "awarding_agency", "award_type": "contracts"}),
    ("spending_over_time", {"award_type": "contracts"}),
]


@pytest.mark.parametrize("tool,extra", U3_TOOLS)
def test_u3_new_awards_only_reaches_the_time_period(monkeypatch, tool, extra):
    mock = _MockPost({"results": []})
    monkeypatch.setattr(srv, "_post", mock)
    kwargs = {**VA_SDVOSB, **extra}
    if tool == "spending_over_time":
        kwargs.pop("set_aside_type_codes")
    asyncio.run(_call(tool, date_type="new_awards_only", **kwargs))
    period = mock.calls[-1][1]["filters"]["time_period"]
    assert period == [{"start_date": "2025-10-01", "end_date": "2026-09-30", "date_type": "new_awards_only"}]


@pytest.mark.parametrize("tool,extra", U3_TOOLS)
def test_u3_default_window_unchanged(monkeypatch, tool, extra):
    mock = _MockPost({"results": []})
    monkeypatch.setattr(srv, "_post", mock)
    kwargs = {**VA_SDVOSB, **extra}
    if tool == "spending_over_time":
        kwargs.pop("set_aside_type_codes")
    asyncio.run(_call(tool, **kwargs))
    assert mock.calls[-1][1]["filters"]["time_period"] == [
        {"start_date": "2025-10-01", "end_date": "2026-09-30"}]


def test_u3_date_type_needs_a_window():
    with pytest.raises(Exception, match="time window"):
        asyncio.run(_call("get_award_count", awarding_agency="Department of Veterans Affairs",
                          date_type="new_awards_only"))


def test_u3_bad_date_type_rejected():
    with pytest.raises(Exception):
        asyncio.run(_call("get_award_count", date_type="signed", **VA_SDVOSB))


@live
def test_live_u3_new_awards_only_is_smaller():
    async def both():
        a = await _call("get_award_count", **VA_SDVOSB)
        b = await _call("get_award_count", date_type="new_awards_only", **VA_SDVOSB)
        return _payload(a), _payload(b)

    any_action, new_only = asyncio.run(both())
    assert 0 < new_only["results"]["contracts"] < any_action["results"]["contracts"]


# ===========================================================================
# U4 (P2): spending_by_subaward_grouped works out hasNext itself
# ===========================================================================

def _grouped_api(total_rows: int):
    """Fake grouped endpoint holding total_rows primes; like the real one, it
    always reports hasNext false."""
    def respond(path, body):
        start = (body["page"] - 1) * body["limit"]
        n = max(0, min(body["limit"], total_rows - start))
        rows = [{"award_id": f"P{start + i}", "subaward_count": 1} for i in range(n)]
        return {"limit": body["limit"], "results": rows,
                "page_metadata": {"page": body["page"], "hasNext": False}}
    return respond


DHS_GROUPED = dict(awarding_agency="Department of Homeland Security",
                   award_type_codes=["A", "B", "C", "D"],
                   time_period_start="2025-10-01", time_period_end="2026-09-30")


def test_u4_full_page_with_more_rows_says_hasnext(monkeypatch):
    mock = _MockPost(_grouped_api(12))
    monkeypatch.setattr(srv, "_post", mock)
    out = _payload(asyncio.run(_call("spending_by_subaward_grouped", limit=5, **DHS_GROUPED)))
    assert len(out["results"]) == 5
    assert out["page_metadata"]["hasNext"] is True
    # the probe asked for exactly the next row
    assert mock.calls[-1][1]["limit"] == 1 and mock.calls[-1][1]["page"] == 6


def test_u4_last_full_page_says_no_more(monkeypatch):
    mock = _MockPost(_grouped_api(10))
    monkeypatch.setattr(srv, "_post", mock)
    out = _payload(asyncio.run(_call("spending_by_subaward_grouped", limit=5, page=2, **DHS_GROUPED)))
    assert len(out["results"]) == 5
    assert out["page_metadata"] == {"page": 2, "hasNext": False}


def test_u4_short_page_needs_no_probe(monkeypatch):
    mock = _MockPost(_grouped_api(3))
    monkeypatch.setattr(srv, "_post", mock)
    out = _payload(asyncio.run(_call("spending_by_subaward_grouped", limit=5, **DHS_GROUPED)))
    assert out["page_metadata"]["hasNext"] is False
    assert len(mock.calls) == 1


@live
def test_live_u4_dhs_grouped_has_next():
    out = _payload(asyncio.run(_call("spending_by_subaward_grouped", limit=5,
                                     sort="subaward_obligation", **DHS_GROUPED)))
    assert len(out["results"]) == 5 and out["page_metadata"]["hasNext"] is True


# ===========================================================================
# U1 (P2): DoD 90-day publication delay is flagged on recent DoD answers
# ===========================================================================

@pytest.fixture
def oct10(monkeypatch):
    import datetime as _dt
    monkeypatch.setattr(srv, "_today", lambda: _dt.date(2026, 10, 10), raising=False)
    monkeypatch.setattr(srv, "_current_fiscal_year", lambda: 2027)


FY26 = dict(time_period_start="2025-10-01", time_period_end="2026-09-30")


def test_u1_spending_over_time_dod_recent_window_has_note(monkeypatch, oct10):
    mock = _MockPost({"results": []})
    monkeypatch.setattr(srv, "_post", mock)
    out = _payload(asyncio.run(_call("spending_over_time", group="month", award_type="contracts",
                                     awarding_agency="Department of Defense", **FY26)))
    assert "90 days" in out["data_note"] and "2026-07-12" in out["data_note"]


def test_u1_agency_obligations_dod_fy2026_has_note(monkeypatch, oct10):
    mock = _MockGet(DOD_OBLIGATIONS_FY2026)
    monkeypatch.setattr(srv, "_get", mock)
    out = _payload(asyncio.run(_call("get_agency_obligations_by_award_category", toptier_code="097")))
    assert "90 days" in out["data_note"]


@pytest.mark.parametrize("tool,kwargs", [
    ("get_agency_awards", {"toptier_code": "097", "fiscal_year": 2026}),
    ("get_agency_sub_agencies", {"toptier_code": "097"}),
    ("spending_by_category", {"category": "awarding_subagency", "awarding_agency": "Department of Defense", **FY26}),
    ("get_award_count", {"awarding_agency": "Department of Defense", **FY26}),
    ("search_awards", {"awarding_agency": "Department of Defense", **FY26}),
    ("spending_over_time", {"award_type": "contracts", **FY26}),  # government-wide includes DoD
])
def test_u1_note_on_other_dod_answers(monkeypatch, oct10, tool, kwargs):
    monkeypatch.setattr(srv, "_get", _MockGet({"results": []}))
    monkeypatch.setattr(srv, "_post", _MockPost({"results": []}))
    out = _payload(asyncio.run(_call(tool, **kwargs)))
    assert "data_note" in out, tool


@pytest.mark.parametrize("tool,kwargs", [
    ("get_agency_obligations_by_award_category", {"toptier_code": "097", "fiscal_year": 2025}),
    ("get_agency_obligations_by_award_category", {"toptier_code": "036"}),
    ("spending_over_time", {"award_type": "contracts", "awarding_agency": "Department of Defense",
                            "time_period_start": "2024-10-01", "time_period_end": "2025-09-30"}),
    ("spending_over_time", {"award_type": "contracts", "awarding_agency": "Department of Veterans Affairs", **FY26}),
    ("spending_over_time", {"award_type": "grants", "awarding_agency": "Department of Defense", **FY26}),
])
def test_u1_no_note_when_dod_lag_does_not_apply(monkeypatch, oct10, tool, kwargs):
    monkeypatch.setattr(srv, "_get", _MockGet({"results": []}))
    monkeypatch.setattr(srv, "_post", _MockPost({"results": []}))
    out = _payload(asyncio.run(_call(tool, **kwargs)))
    assert "data_note" not in out, tool

@pytest.mark.parametrize('tool,extra', [('spending_over_time', {}), ('spending_by_category', {'category': 'awarding_agency'})])
def test_u13_aggregation_filters_reach_upstream(monkeypatch, tool, extra):
    mock = _MockPost({'results': []})
    monkeypatch.setattr(srv, '_post', mock)
    out = _payload(asyncio.run(_call(tool, funding_agency='Department of Defense',
        recipient_name='Lockheed Martin', extent_competed_type_codes=['B', 'C', 'G'],
        contract_pricing_type_codes=['Y', 'Z'], **FY26, **extra)))
    filters = mock.calls[0][1]['filters']
    assert filters['extent_competed_type_codes'] == ['B', 'C', 'G']
    assert filters['contract_pricing_type_codes'] == ['Y', 'Z']
    assert filters['recipient_search_text'] == ['Lockheed Martin']
    assert {'type': 'funding', 'tier': 'toptier', 'name': 'Department of Defense'} in filters['agencies']
    assert '90 days' in out['data_note']


def test_u6_recipient_search_labels_overlap_and_period(monkeypatch):
    monkeypatch.setattr(srv, '_post', _MockPost({'results': [{'id': 'parent-P', 'amount': 123}]}))
    out = _payload(asyncio.run(_call('search_recipients', keyword='Leidos')))
    assert out['results'][0]['amount'] == 123
    assert 'trailing 12 months' in out['data_note'] and 'do not sum' in out['data_note']


def test_u8_detail_preserves_amounts_and_warns_file_c(monkeypatch):
    monkeypatch.setattr(srv, '_get', _MockGet({'total_outlay': -5684.70, 'total_obligation': 1291222928.24}))
    out = _payload(asyncio.run(_call('get_award_detail', generated_award_id='123')))
    assert out['total_outlay'] == -5684.70
    assert 'File C' in out['data_note'] and 'amount paid' in out['data_note']


def test_u8_funding_warns_incomplete_coverage(monkeypatch):
    monkeypatch.setattr(srv, '_post', _MockPost({'results': []}))
    out = _payload(asyncio.run(_call('get_award_funding', generated_award_id='123')))
    assert 'partial or lagged' in out['data_note']


@pytest.mark.parametrize("tool,phrases", [
    ("get_agency_awards", ["all award types", "get_agency_obligations_by_award_category"]),
    ("get_agency_overview", ["no dollar figures"]),
    ("search_awards", ["lifetime", "End Date"]),
    ("spending_over_time", ["FISCAL periods", "clipped", "October"]),
])
def test_u5_u7_u9_u10_descriptions_explain_scope(tool, phrases):
    tools = asyncio.run(mcp.list_tools())
    description = next(t.description for t in tools if t.name == tool)
    for phrase in phrases:
        assert phrase.lower() in description.lower()


@pytest.mark.parametrize("tool,extra", [
    ("search_awards", {}), ("get_award_count", {}),
    ("spending_over_time", {}), ("spending_by_category", {"category": "recipient"}),
])
@pytest.mark.parametrize("awarding,funding", [
    ("Department of Defense", "National Aeronautics and Space Administration"),
    ("General Services Administration", "Department of Defense"),
])
def test_u1_mixed_agency_roles_keep_dod_lag(monkeypatch, oct10, tool, extra, awarding, funding):
    monkeypatch.setattr(srv, "_post", _MockPost({"results": []}))
    out = _payload(asyncio.run(_call(tool, awarding_agency=awarding,
        funding_agency=funding, award_type="contracts", **FY26, **extra)))
    assert "90 days" in out["data_note"]


# ===========================================================================
# Consolidated from test_content_e2e_1014.py
# ===========================================================================

"""Real-user regression cases from the 2026-10-10 end-to-end audit."""
import asyncio
import copy
from datetime import date

import pytest
import usaspending_gov_mcp.server as s
# (_call, _payload are defined in section 1 above)

FY = dict(time_period_start="2025-10-01", time_period_end="2026-09-30")
AWD = "CONT_AWD_47QFCA22F0047_4732_GS00Q14OADU108_4732"
IDV = "CONT_IDV_GS00Q14OADU108_4732"
HASH = "7fe0d08f-685f-a9cc-f9f6-f9e6c6c20e22-P"

@pytest.fixture(autouse=True)
def today(monkeypatch):
    monkeypatch.setattr(s, "_today", lambda: date(2026, 10, 10))

def mock(monkeypatch, raw):
    async def post(path, payload): return copy.deepcopy(raw)
    async def get(path, params=None): return copy.deepcopy(raw)
    monkeypatch.setattr(s, "_post", post)
    monkeypatch.setattr(s, "_get", get)

@pytest.mark.parametrize("tool", ["spending_by_geography", "spending_by_transaction"])
@pytest.mark.parametrize("agencies", [
    {"awarding_agency": "Department of Defense"},
    {"funding_agency": "Department of Defense"},
    {"awarding_agency": "General Services Administration", "funding_agency": "Department of Defense"},
    {"awarding_agency": "Department of Defense", "funding_agency": "General Services Administration"},
    {},
])
def test_recent_geography_and_transaction_results_explain_missing_actions(monkeypatch, tool, agencies):
    raw = {"results": [{"aggregated_amount": 43914699946.74}]}
    mock(monkeypatch, raw)
    out = _payload(asyncio.run(_call(tool, award_type="contracts", **FY, **agencies)))
    assert out["results"] == raw["results"]
    assert "90 days" in out["data_note"] and "2026-07-12" in out["data_note"]

@pytest.mark.parametrize("tool", ["spending_by_geography", "spending_by_transaction"])
@pytest.mark.parametrize("args", [
    {**FY, "award_type": "grants"},
    {**FY, "award_type": "contracts", "awarding_agency": "Department of Veterans Affairs"},
    {"time_period_start": "2024-10-01", "time_period_end": "2025-09-30", "award_type": "contracts"},
])
def test_lag_caveat_not_added_to_unaffected_searches(monkeypatch, tool, args):
    mock(monkeypatch, {"results": []})
    out = _payload(asyncio.run(_call(tool, **args)))
    assert "data_note" not in out

@pytest.mark.parametrize("tool,args", [
    ("spending_by_transaction", {"awarding_agency": "Department of Defense"}),
    ("spending_by_geography", {"awarding_agency": "Department of Defense"}),
    ("search_awards", {"awarding_agency": "Department of Defense"}),
    ("spending_over_time", {"awarding_agency": "Department of Defense"}),
    ("spending_by_category", {"category": "recipient", "awarding_agency": "Department of Defense"}),
])
def test_unbounded_searches_include_recent_withheld_actions(monkeypatch, tool, args):
    mock(monkeypatch, {"results": []})
    out = _payload(asyncio.run(_call(tool, **args)))
    assert "90 days" in out["data_note"]

@pytest.mark.parametrize("agency", ["Corps of Engineers - Civil Works", "USACE", "096"])
def test_usace_public_disclosure_is_covered(agency):
    note = s._dod_lag_note("2026-09-30", agencies=(agency,))
    assert "USACE" in note and "90 days" in note

def test_usace_agency_awards_caveat(monkeypatch):
    mock(monkeypatch, {"obligations": 380016133917.28})
    out = _payload(asyncio.run(_call("get_agency_awards", toptier_code="096", fiscal_year=2026)))
    assert "USACE" in out["data_note"]
    assert out["obligations"] == 380016133917.28

@pytest.mark.parametrize("year", [None, 2026, "all", "latest"])
def test_state_profile_explains_recent_procurement_gap(monkeypatch, year):
    mock(monkeypatch, {"total_prime_amount": 96666882297.68})
    out = _payload(asyncio.run(_call("get_state_profile", state_fips="24", year=year)))
    assert out["total_prime_amount"] == 96666882297.68
    assert "90 days" in out["data_note"]

def test_old_state_year_has_no_recent_caveat(monkeypatch):
    mock(monkeypatch, {"total_prime_amount": 1})
    out = _payload(asyncio.run(_call("get_state_profile", state_fips="24", year=2024)))
    assert "data_note" not in out

@pytest.mark.parametrize("tool,args,raw", [
    ("get_award_funding_rollup", {"award_id": AWD}, {"total_transaction_obligated_amount": 778490164.54}),
    ("get_idv_funding", {"award_id": IDV}, {"results": [{"transaction_obligated_amount": 161859915.66}]}),
    ("get_idv_funding_rollup", {"award_id": IDV}, {"total_transaction_obligated_amount": 5364749829.04}),
    ("get_idv_amounts", {"award_id": IDV}, {"child_award_total_obligation": 7661073473.94, "child_total_account_obligation": 3927488534.08}),
])
def test_file_c_scope_caveat_preserves_actual_dollars(monkeypatch, tool, args, raw):
    mock(monkeypatch, raw)
    out = _payload(asyncio.run(_call(tool, **args)))
    assert all(out[k] == v for k,v in raw.items())
    assert "File C" in out["data_note"] and "partial or lagged" in out["data_note"]
    assert "amount paid" in out["data_note"]

def test_submission_calendar_is_not_agency_completion_evidence(monkeypatch):
    raw = {"available_periods": [{"submission_fiscal_year": 2026, "submission_fiscal_month": 11}]}
    mock(monkeypatch, raw)
    out = _payload(asyncio.run(_call("get_submission_periods")))
    assert out["available_periods"] == raw["available_periods"]
    assert "not records of when individual agencies actually submitted" in out["data_note"]
    assert "does not establish complete" in out["data_note"]

def test_new_award_months_are_fiscal_and_recent_counts_incomplete(monkeypatch):
    raw = {"group": "month", "results": [{"time_period": {"fiscal_year": "2026", "month": "1"}, "new_award_count_in_period": 64}]}
    mock(monkeypatch, raw)
    out = _payload(asyncio.run(_call("new_awards_over_time", recipient_id=HASH, **FY)))
    assert out["results"] == raw["results"]
    assert "month 1 is October" in out["time_period_note"]
    assert "partial year" in out["time_period_note"]
    assert "90 days" in out["data_note"]


# ===========================================================================
# Consolidated from test_published_scope_1015.py
# ===========================================================================

"""Tool-selection guidance must describe the actual upstream datasets."""
import asyncio
from usaspending_gov_mcp.server import mcp

def descriptions():
    return {t.name: " ".join(t.description.split()) for t in asyncio.run(mcp.list_tools())}

def test_submission_calendar_does_not_advertise_agency_completion():
    text = descriptions()["get_submission_periods"]
    assert "reporting calendar" in text
    assert "not records of when individual agencies actually submitted" in text
    assert "does not establish complete agency data coverage" in text
    assert "when each agency last submitted" not in text

def test_idv_file_c_does_not_advertise_complete_child_order_records():
    text = descriptions()["get_idv_funding"]
    assert "File C funding records associated with an IDV" in text
    assert "not a complete list of child orders" in text
    assert "get_idv_amounts()" in text and "get_idv_children()" in text
    assert "for an IDV's child orders" not in text


# ===========================================================================
# Consolidated from test_new_awards_fiscal_year_1016.py
# ===========================================================================

"""Real published API samples reveal annual calendar buckets in a fiscal request."""
import asyncio
import copy
import json
from pathlib import Path

import pytest
import usaspending_gov_mcp.server as s
# (_call, _payload are defined in section 1 above)

FIXTURE = json.loads((Path(__file__).parent / "fixtures/new_awards_fiscal_year_1016.json").read_text())


def mock_api(monkeypatch, sample):
    async def post(path, payload):
        assert path == "/api/v2/search/new_awards_over_time/"
        assert payload["filters"]["time_period"] == [{
            "start_date": sample["args"]["time_period_start"],
            "end_date": sample["args"]["time_period_end"],
        }]
        return copy.deepcopy(sample["raw"][payload["group"]])
    monkeypatch.setattr(s, "_post", post)


@pytest.mark.parametrize("key,expected", [
    ("full_fy", {"2025": 23992}),
    ("partial_cross_fy", {"2024": 2574, "2025": 2190}),
])
def test_fiscal_year_answer_places_new_awards_in_the_correct_federal_year(monkeypatch, key, expected):
    sample = FIXTURE[key]
    mock_api(monkeypatch, sample)
    out = _payload(asyncio.run(_call("new_awards_over_time", group="fiscal_year", **sample["args"])))
    assert out["group"] == "fiscal_year"
    assert {r["time_period"]["fiscal_year"]: r["new_award_count_in_period"] for r in out["results"]} == expected
    assert all(set(r["time_period"]) == {"fiscal_year"} for r in out["results"])
    assert out["messages"] == sample["raw"]["quarter"]["messages"]
    assert sum(r["new_award_count_in_period"] for r in out["results"]) == sum(
        r["new_award_count_in_period"] for r in sample["raw"]["month"]["results"]
    )


@pytest.mark.parametrize("key", ["full_fy", "partial_cross_fy"])
@pytest.mark.parametrize("group", ["quarter", "month"])
def test_quarter_and_month_source_counts_and_periods_are_unchanged(monkeypatch, key, group):
    sample = FIXTURE[key]
    mock_api(monkeypatch, sample)
    out = _payload(asyncio.run(_call("new_awards_over_time", group=group, **sample["args"])))
    assert {k: v for k, v in out.items() if k not in {"data_note", "time_period_note"}} == sample["raw"][group]


# ===========================================================================
# Consolidated from test_subaward_period_scope_1017.py
# ===========================================================================

"""Captured ordinary FY2025 research must separate cumulative and dated reports."""
import asyncio
import copy
import json
from decimal import Decimal
from pathlib import Path

import usaspending_gov_mcp.server as s
# (_call, _payload are defined in section 1 above)

FIXTURE_s5 = json.loads((Path(__file__).parent / "fixtures/subaward_period_scope_1017.json").read_text())


def mock_api_s5(monkeypatch):
    async def post(path, payload):
        for record in FIXTURE_s5["wire"] + FIXTURE_s5["followup_wire"]:
            if record["url"].endswith(path) and record["body"] == payload:
                return copy.deepcopy(record["raw"])
        raise AssertionError((path, payload))
    monkeypatch.setattr(s, "_post", post)


def test_original_fiscal_question_exposes_requested_dates_and_scope_guidance(monkeypatch):
    mock_api_s5(monkeypatch)
    out = _payload(asyncio.run(_call("spending_by_subaward_grouped", **FIXTURE_s5["args"])))
    # Dates make the warning specific to the user's actual fiscal question;
    # exact prose and catalog-description wording are intentionally not frozen.
    note = out["data_note"]
    assert FIXTURE_s5["args"]["time_period_start"] in note
    assert FIXTURE_s5["args"]["time_period_end"] in note
    assert "search_subawards" in note
    assert "action_date" in note


def test_cumulative_counts_amounts_identifiers_and_pagination_are_preserved(monkeypatch):
    mock_api_s5(monkeypatch)
    out = _payload(asyncio.run(_call("spending_by_subaward_grouped", **FIXTURE_s5["args"])))
    assert {key: value for key, value in out.items() if key != "data_note"} == FIXTURE_s5["original_output"]


def test_dated_recovery_completes_the_prime_and_correctly_reports_no_fy2025_subawards(monkeypatch):
    mock_api_s5(monkeypatch)
    out = _payload(asyncio.run(_call("search_subawards", **FIXTURE_s5["followup_args"])))
    assert out == FIXTURE_s5["followup_output"]
    assert out["page_metadata"]["hasNext"] is False
    rows = out["results"]
    prime = FIXTURE_s5["original_output"]["results"][0]
    assert len(rows) == prime["subaward_count"] == 18
    assert sum(Decimal(str(row["amount"])) for row in rows) == Decimal(str(prime["subaward_obligation"]))
    window = [row for row in rows if FIXTURE_s5["args"]["time_period_start"] <= row["action_date"] <= FIXTURE_s5["args"]["time_period_end"]]
    assert len(window) == 0
    assert sum(Decimal(str(row["amount"])) for row in window) == 0


# ===========================================================================
# Consolidated from test_federal_account_program_scope_1018.py
# ===========================================================================

"""Captured Science-account questions disclose source scope and complete the list."""
import asyncio
import copy
import json
from pathlib import Path

import usaspending_gov_mcp.server as s
# (_call, _payload are defined in section 1 above)

FIXTURE_s6 = json.loads((Path(__file__).parent / "fixtures/federal_account_program_scope_1018.json").read_text())


def mock_api_s6(monkeypatch):
    async def get(path, params=None):
        if "fiscal_year_snapshot" in path:
            return copy.deepcopy(FIXTURE_s6["fy_snapshot"])
        assert path == f"/api/v2/federal_accounts/{FIXTURE_s6['account_code']}/program_activities/"
        params = params or {}
        page, limit = int(params.get("page", 1)), int(params.get("limit", 10))
        capture = next(c for c in FIXTURE_s6["source_captures"] if c["params"] == {"page": page, "limit": limit})
        return copy.deepcopy(capture["raw"])
    monkeypatch.setattr(s, "_get", get)


def test_requested_fy2024_does_not_misrepresent_all_year_programs(monkeypatch):
    mock_api_s6(monkeypatch)
    out = _payload(asyncio.run(_call("get_federal_account_program_activities", account_code=FIXTURE_s6["account_code"], fiscal_year=2024)))
    # These output facts express the user's requested scope; no prose is frozen.
    assert out["requested_fiscal_year"] == "2024"
    assert out["fiscal_year_filter_applied"] is False
    assert out["program_activity_scope"] == "all_reported_fiscal_years"
    assert any(row["name"] == "AMERICAN SCIENCE CLOUD (PL 119-21)" for row in out["results"])


def test_complete_program_list_is_retrievable_without_new_schema_arguments(monkeypatch):
    mock_api_s6(monkeypatch)
    out = _payload(asyncio.run(_call("get_federal_account_program_activities", account_code=FIXTURE_s6["account_code"])))
    assert out["results"] == FIXTURE_s6["full_programs"]
    assert len(out["results"]) == 25
    assert out["program_activity_list_complete"] is True
    assert out["page_metadata"]["hasNext"] is False
    assert out["page_metadata"]["total"] == 25


def test_actual_single_year_resource_followup_retains_amounts(monkeypatch):
    mock_api_s6(monkeypatch)
    out = _payload(asyncio.run(_call("get_federal_account_fy_snapshot", account_id=FIXTURE_s6["account_id"], fiscal_year=2024)))
    assert out == FIXTURE_s6["fy_snapshot"]
    assert out["results"]["obligated"] == 9281790861.2


# ===========================================================================
# Consolidated from test_federal_account_available_fy_1020.py
# ===========================================================================

"""Normal current-FY source availability preserves the actual range and recovery."""
import asyncio
import copy
import json
from pathlib import Path

import httpx
import pytest
import usaspending_gov_mcp.server as s
from mcp.server.mcpserver.exceptions import ToolError

FIXTURE_s7 = json.loads((Path(__file__).parent / 'fixtures/federal_account_available_fy_1020.json').read_text())


def provider(monkeypatch, status=400):
    async def data_version():
        return None

    async def send(method, path, *, params=None, body=None):
        assert method == 'POST' and path == '/api/v2/federal_accounts/'
        if 'filters' not in body:
            return json.dumps(copy.deepcopy(FIXTURE_s7['supported_default']['raw']))
        request = httpx.Request(method, 'https://api.usaspending.gov' + path, json=body)
        payload = FIXTURE_s7['source_http400']['raw'] if status == 400 else {'detail': 'service temporarily unavailable'}
        response = httpx.Response(status, json=payload, request=request)
        response.raise_for_status()
        raise AssertionError('Expected source error')

    monkeypatch.setattr(s, '_data_version', data_version)
    monkeypatch.setattr(s, '_send', send)


def test_current_unavailable_fy_preserves_source_range_and_recovery(monkeypatch):
    provider(monkeypatch)
    with pytest.raises(Exception) as caught:
        asyncio.run(s.mcp.call_tool('list_federal_accounts', {'keyword': 'Energy', 'fiscal_year': FIXTURE_s7['year'], 'limit': 5}))
    # The exact authoritative explanation, unavailable requested year and
    # supported parameter recovery must reach the client, not a crash label.
    message = str(caught.value)
    available = re.findall(r"'(\d{4})'", FIXTURE_s7['source_http400']['raw']['detail'])
    assert available and ', '.join(available) in message
    assert "HTTP 400" not in message and "outside valid values" not in message
    assert str(FIXTURE_s7['year']) in message
    assert 'fiscal_year' in message and 'fy' in message


def test_omit_unavailable_fy_recovers_actual_latest_source_year(monkeypatch):
    provider(monkeypatch)
    result = asyncio.run(s.mcp.call_tool('list_federal_accounts', {'keyword': 'Energy', 'limit': 5}))
    out = result.structured_content
    if set(out) == {'result'}:
        out = out['result']
    assert out == FIXTURE_s7['supported_default']['raw']
    assert out['fy'] != str(FIXTURE_s7['year'])


def test_unexpected_503_is_not_relabelled_as_unavailable_year(monkeypatch):
    provider(monkeypatch, status=503)
    with pytest.raises(Exception) as caught:
        asyncio.run(s.mcp.call_tool('list_federal_accounts', {'keyword': 'Energy', 'fiscal_year': FIXTURE_s7['year'], 'limit': 5}))
    chain = caught.value
    errors = []
    while chain is not None:
        errors.append(str(chain))
        chain = chain.__cause__
    # A government outage gets the plain, visible outage message, never the
    # unavailable-year recovery and never the raw response body.
    assert any(
        "The government's USAspending API isn't responding right now (it answered with an error). "
        "This is on the government's side; try again in a few minutes." in error
        for error in errors
    )
    assert isinstance(caught.value, ToolError)
    assert not any('Omit fiscal_year' in error for error in errors)
    assert not any('temporarily unavailable' in error for error in errors)


# ===========================================================================
# Consolidated from test_naics_current_retired_1021.py
# ===========================================================================

"""Current taxonomy status is distinct from active result truncation."""
import asyncio
import copy
import json
import re
from pathlib import Path
import usaspending_gov_mcp.server as s
FIXTURE_s8 = json.loads((Path(__file__).parent / "fixtures/naics_current_retired_1021.json").read_text())


def invoke(monkeypatch, term, limit, exclude_retired=True):
    fixture = FIXTURE_s8["research" if term == "5417" else "construction"]
    async def data_version():
        return None
    async def send(method, path, *, params=None, body=None):
        assert method == fixture["method"]
        assert path == "/api/v2/autocomplete/naics/"
        assert body["search_text"] == term
        return json.dumps(copy.deepcopy(fixture["raw"]))
    monkeypatch.setattr(s, "_data_version", data_version)
    monkeypatch.setattr(s, "_send", send)
    response = asyncio.run(s.mcp.call_tool("autocomplete_naics", {
        "search_text": term, "limit": limit, "exclude_retired": exclude_retired,
    })).structured_content
    return response["result"] if set(response) == {"result"} else response


def test_current_codes_omitted_by_limit_are_not_described_as_retired(monkeypatch):
    out = invoke(monkeypatch, "construction", 5)
    raw = FIXTURE_s8["construction"]["raw"]["results"]
    assert all(row["year_retired"] is None for row in raw)
    assert out["results"] == raw[:5]
    note = out["_note"]
    assert re.search(r"\b0 retired codes\b", note)
    assert re.search(r"\b10 additional current", note)
    assert "limit" in note and "Increase" in note
    recovered = invoke(monkeypatch, "construction", 15)
    assert recovered["results"] == raw
    assert any(row["naics"] == "237310" for row in recovered["results"])


def test_actual_retired_research_codes_remain_excluded_and_correctly_counted(monkeypatch):
    out = invoke(monkeypatch, "5417", 5)
    raw = FIXTURE_s8["research"]["raw"]["results"]
    assert out["results"] == [row for row in raw if row["year_retired"] is None]
    assert re.search(r"\b3 retired codes\b", out["_note"])


def test_include_retired_preserves_source_rows_and_order(monkeypatch):
    out = invoke(monkeypatch, "5417", 15, exclude_retired=False)
    assert out == FIXTURE_s8["research"]["raw"]


# ===========================================================================
# Consolidated from test_award_date_overlap_r6.py
# ===========================================================================

"""Source award envelopes do not prove individual transactions in a month."""
import asyncio
import copy
import json
from pathlib import Path

import usaspending_gov_mcp.server as s

FIXTURE_s9 = json.loads((Path(__file__).parent / 'fixtures/award_date_overlap_r6.json').read_text())
WINDOW = dict(awarding_agency='Department of Energy', naics_codes=['541715'],
              time_period_start='2025-08-01', time_period_end='2025-08-31')


def invoke_s9(monkeypatch, tool, **args):
    capture = FIXTURE_s9['search' if tool == 'search_awards' else 'count']
    async def send(method, path, *, params=None, body=None):
        assert method == 'POST'
        assert path == capture['url'].removeprefix('https://api.usaspending.gov')
        return json.dumps(copy.deepcopy(capture['raw'])).encode()
    monkeypatch.setattr(s, '_send', send)
    response = asyncio.run(s.mcp.call_tool(tool, args)).structured_content
    return response['result'] if set(response) == {'result'} else response


def test_monthly_award_list_explains_interval_match_and_action_recovery(monkeypatch):
    out = invoke_s9(monkeypatch, 'search_awards', limit=100, **WINDOW)
    assert out['results'] == FIXTURE_s9['search']['raw']['results']
    dates = FIXTURE_s9['counterexample_transactions']['raw']
    assert dates['page_metadata']['hasNext'] is False
    assert not any('2025-08-01' <= r['action_date'] <= '2025-08-31' for r in dates['results'])
    assert any(r['Award ID'] == '89243218CNE000001' for r in out['results'])
    note = out['time_period_note'].lower()
    assert 'latest action' in note and 'first' in note and 'not' in note
    assert '2025-08-01' in note and '2025-08-31' in note
    assert 'spending_by_transaction' in note and 'paginat' in note


def test_count_retains_source_population_and_guides_distinct_action_awards(monkeypatch):
    out = invoke_s9(monkeypatch, 'get_award_count', **WINDOW)
    assert out['results'] == FIXTURE_s9['count']['raw']['results']
    assert out['results']['contracts'] == 15
    dated = FIXTURE_s9['dated_transactions']['raw']
    assert dated['page_metadata']['hasNext'] is False
    assert len({r['Award ID'] for r in dated['results']}) == 9
    assert 'spending_by_transaction' in out['time_period_note']
    assert 'distinct' in out['time_period_note'].lower()


def test_explicit_new_awards_and_no_window_do_not_gain_overlap_note(monkeypatch):
    for args in [dict(WINDOW, date_type='new_awards_only'), dict(awarding_agency='Department of Energy')]:
        out = invoke_s9(monkeypatch, 'search_awards', **args)
        assert out == FIXTURE_s9['search']['raw']
