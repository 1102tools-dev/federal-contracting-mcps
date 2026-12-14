"""Regression tests for the 2026-12-14 USAspending silent-error audit (Findings #5-#13).

All tests run offline through the real MCP tool pipeline (mcp.call_tool) with
mocked upstream transport so no network traffic is made.
"""
import asyncio
import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import usaspending_gov_mcp.server as srv

IDV = "CONT_IDV_GS09Q11DLD7008_4732"
AWD = "CONT_AWD_W912QR25C0022_9700_-NONE-_-NONE-"
HASH = "b97d19b0-833c-8d8f-3a2c-157d04ea55ef-P"
UEI = "ZFN2JJXBLZT3"


def _call(tool, **kwargs):
    return asyncio.run(srv.mcp.call_tool(tool, kwargs))


def _payload(result):
    if hasattr(result, "structured_content") and result.structured_content is not None:
        data = result.structured_content
        return data["result"] if isinstance(data, dict) and set(data) == {"result"} else data
    if isinstance(result, tuple):
        return result[1]
    return json.loads(result.content[0].text)


def _expect_error(tool, expected_substrings, **kwargs):
    with pytest.raises(ToolError) as caught:
        _call(tool, **kwargs)
    msg = str(caught.value)
    if isinstance(expected_substrings, str):
        expected_substrings = [expected_substrings]
    for sub in expected_substrings:
        assert sub.lower() in msg.lower(), f"Expected {sub!r} in {msg!r}"
    return msg


def _no_network(monkeypatch):
    calls = []

    async def fail_get(path, params=None):
        calls.append(("GET", path, params))
        raise AssertionError(f"Unexpected GET {path}")

    async def fail_post(path, body):
        calls.append(("POST", path, body))
        raise AssertionError(f"Unexpected POST {path}")

    monkeypatch.setattr(srv, "_get", fail_get)
    monkeypatch.setattr(srv, "_post", fail_post)
    return calls


# ---------------------------------------------------------------------------
# Finding #5: get_idv_children unconditional resolution + lowercase cont_idv_
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_id,hint", [
    ("bogus", "generated award id"),
    ("CONT_AWD_TEST_9700_-NONE-_-NONE-", "is not an idv award id"),
    ("ASST_NON_TEST_075", "is not an idv award id"),
    ("CONT_IDV_a/../b", "path characters"),
])
def test_get_idv_children_rejects_invalid_and_non_idv_ids(monkeypatch, bad_id, hint):
    calls = _no_network(monkeypatch)
    _expect_error("get_idv_children", hint, generated_idv_id=bad_id)
    assert calls == []


def test_get_idv_children_rejects_short_4char_piid(monkeypatch):
    calls = _no_network(monkeypatch)
    _expect_error("get_idv_children", "not a valid generated award id", generated_idv_id="A001")
    assert calls == []


def test_get_idv_children_normalizes_lowercase_cont_idv_prefix(monkeypatch):
    sent = []

    async def fake_post(path, body):
        sent.append((path, body))
        return {"results": [{"piid": "TO1"}], "page_metadata": {"hasNext": False}}

    monkeypatch.setattr(srv, "_post", fake_post)
    out = _payload(_call("get_idv_children", generated_idv_id="cont_idv_gs09q11dld7008_4732"))
    assert sent == [("/api/v2/idvs/awards/", {
        "award_id": IDV,
        "type": "child_awards",
        "limit": 50,
        "page": 1,
        "sort": "period_of_performance_start_date",
        "order": "desc",
    })]
    assert len(out["results"]) == 1


# ---------------------------------------------------------------------------
# Finding #6: award_id validation on get_transactions, get_award_funding,
#             search_subawards(award_id=...)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tool,param", [
    ("get_transactions", "generated_award_id"),
    ("get_award_funding", "generated_award_id"),
    ("search_subawards", "award_id"),
])
@pytest.mark.parametrize("bad_id,hint", [
    ("FA865021C0001", ["not a valid generated award id", "lookup_piid()", "search_awards()"]),
    ("bogus_id", ["not a valid generated award id", "lookup_piid()"]),
    ("../references/toptier_agencies", ["path characters"]),
])
def test_award_subtools_reject_bare_piid_and_bogus_ids(monkeypatch, tool, param, bad_id, hint):
    calls = _no_network(monkeypatch)
    _expect_error(tool, hint, **{param: bad_id})
    assert calls == []


@pytest.mark.parametrize("tool,param,valid_id", [
    ("get_transactions", "generated_award_id", AWD),
    ("get_transactions", "generated_award_id", "351200629"),
    ("get_award_funding", "generated_award_id", AWD),
    ("get_award_funding", "generated_award_id", "351200629"),
    ("search_subawards", "award_id", AWD),
    ("search_subawards", "award_id", "351200629"),
])
def test_award_subtools_accept_generated_and_numeric_ids(monkeypatch, tool, param, valid_id):
    sent = []

    async def fake_post(path, body):
        sent.append((path, body))
        return {"results": [], "page_metadata": {"hasNext": False}}

    monkeypatch.setattr(srv, "_post", fake_post)
    _call(tool, **{param: valid_id})
    assert sent[-1][1]["award_id"] == valid_id


# ---------------------------------------------------------------------------
# Finding #7: spending_by_transaction guards & sort-in-fields
# ---------------------------------------------------------------------------

def test_spending_by_transaction_rejects_no_filters(monkeypatch):
    calls = _no_network(monkeypatch)
    _expect_error("spending_by_transaction", "at least one filter", limit=2)
    assert calls == []


@pytest.mark.parametrize("kwargs", [
    {"award_amount_min": -100, "time_period_start": "2024-10-01"},
    {"award_amount_max": -1, "time_period_start": "2024-10-01"},
])
def test_spending_by_transaction_rejects_negative_amounts(monkeypatch, kwargs):
    calls = _no_network(monkeypatch)
    _expect_error("spending_by_transaction", ">= 0", **kwargs)
    assert calls == []


@pytest.mark.parametrize("bad_uei,hint", [
    ("", "cannot be empty"),
    ("   ", "cannot be empty"),
    ("AB", "12-character UEI"),
    ("ZFN2JJXBLZT\x00", "control characters"),
])
def test_spending_by_transaction_validates_recipient_uei(monkeypatch, bad_uei, hint):
    calls = _no_network(monkeypatch)
    _expect_error("spending_by_transaction", hint, recipient_uei=bad_uei, time_period_start="2024-10-01")
    assert calls == []


def test_spending_by_transaction_appends_sort_to_fields(monkeypatch):
    sent = []

    async def fake_post(path, body):
        sent.append((path, body))
        return {"results": [], "page_metadata": {"hasNext": False}}

    monkeypatch.setattr(srv, "_post", fake_post)
    _call("spending_by_transaction", recipient_uei=UEI.lower(), sort="Award Type")
    body = sent[-1][1]
    assert "Award Type" in body["fields"]
    assert body["sort"] == "Award Type"
    assert body["filters"]["recipient_search_text"] == [UEI]


def test_spending_by_transaction_rejects_control_chars_in_sort(monkeypatch):
    calls = _no_network(monkeypatch)
    _expect_error("spending_by_transaction", "control characters", sort="Action\nDate", time_period_start="2024-10-01")
    assert calls == []


# ---------------------------------------------------------------------------
# Finding #8: _build_filters whitespace stripping, award_ids uppercase, control chars
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_kw", [["   "], [" a "], ["ab "]])
def test_build_filters_strips_keywords_before_length_check(monkeypatch, bad_kw):
    calls = _no_network(monkeypatch)
    _expect_error("search_awards", "at least 3 characters", keywords=bad_kw)
    assert calls == []


@pytest.mark.parametrize("field", [
    "awarding_agency",
    "awarding_subagency",
    "funding_agency",
    "recipient_name",
])
def test_build_filters_rejects_whitespace_only_text_filters(monkeypatch, field):
    calls = _no_network(monkeypatch)
    _expect_error("search_awards", "cannot be empty", **{field: "   ", "time_period_start": "2024-10-01"})
    assert calls == []


def test_build_filters_uppercases_award_ids(monkeypatch):
    sent = []

    async def fake_post(path, body):
        sent.append(body)
        return {"results": [], "page_metadata": {"hasNext": False}}

    monkeypatch.setattr(srv, "_post", fake_post)
    _call("search_awards", award_type="idvs", award_ids=["gs00q14oadu108"])
    assert sent[-1]["filters"]["award_ids"] == ["GS00Q14OADU108"]


@pytest.mark.parametrize("tool,kwargs", [
    ("get_award_count", {"awarding_agency": "DoD\x00"}),
    ("spending_over_time", {"funding_agency": "VA\n", "time_period_start": "2024-10-01"}),
    ("spending_by_category", {"category": "awarding_agency", "awarding_agency": "GSA\t", "time_period_start": "2024-10-01"}),
    ("spending_by_transaction", {"awarding_agency": "NASA\r", "time_period_start": "2024-10-01"}),
    ("spending_by_geography", {"funding_agency": "DHS\x07", "time_period_start": "2024-10-01"}),
    ("spending_by_subaward_grouped", {"awarding_agency": "DoD\x00", "time_period_start": "2024-10-01"}),
])
def test_centralized_control_char_rejection_across_filter_tools(monkeypatch, tool, kwargs):
    calls = _no_network(monkeypatch)
    _expect_error(tool, "control characters", **kwargs)
    assert calls == []


# ---------------------------------------------------------------------------
# Finding #9: spending_by_subaward_grouped no-filter & award_type_codes=[]
# ---------------------------------------------------------------------------

def test_spending_by_subaward_grouped_rejects_no_filters(monkeypatch):
    calls = _no_network(monkeypatch)
    _expect_error("spending_by_subaward_grouped", "at least one filter", limit=2)
    assert calls == []


def test_spending_by_subaward_grouped_rejects_empty_award_type_codes(monkeypatch):
    calls = _no_network(monkeypatch)
    _expect_error("spending_by_subaward_grouped", "empty array", award_type_codes=[], time_period_start="2024-10-01")
    assert calls == []


def test_spending_by_subaward_grouped_rejects_only_award_type_codes(monkeypatch):
    calls = _no_network(monkeypatch)
    _expect_error("spending_by_subaward_grouped", "at least one filter", award_type_codes=["A", "B"])
    assert calls == []


# ---------------------------------------------------------------------------
# Finding #10: Federal accounts negative account_id + empty data_notes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_id", [-5, "-5"])
def test_federal_account_fy_snapshot_rejects_negative_account_id(monkeypatch, bad_id):
    calls = _no_network(monkeypatch)
    _expect_error("get_federal_account_fy_snapshot", "positive numeric", account_id=bad_id)
    assert calls == []


def test_federal_account_fy_snapshot_attaches_note_on_empty_explicit_fy(monkeypatch):
    async def fake_get(path, params=None):
        return {}

    monkeypatch.setattr(srv, "_get", fake_get)
    out = _payload(_call("get_federal_account_fy_snapshot", account_id=4595, fiscal_year=2027))
    assert "data_note" in out
    assert "FY2027" in out["data_note"]
    assert "list_federal_accounts" in out["data_note"]


def test_federal_account_object_classes_attaches_verification_note_when_empty(monkeypatch):
    async def fake_post(path, body):
        return {"results": []}

    monkeypatch.setattr(srv, "_post", fake_post)
    out = _payload(_call("get_federal_account_object_classes", account_code="999-9999"))
    assert "data_note" in out
    assert "get_federal_account_detail" in out["data_note"]


def test_federal_account_program_activities_attaches_verification_note_when_empty(monkeypatch):
    async def fake_get(path, params=None):
        return {"results": [], "page_metadata": {"hasNext": False}}

    monkeypatch.setattr(srv, "_get", fake_get)
    out = _payload(_call("get_federal_account_program_activities", account_code="999-9999"))
    assert "get_federal_account_detail" in out["data_note"]


# ---------------------------------------------------------------------------
# Finding #11: _normalize_year bounds on recipient profile & children
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tool,kwargs", [
    ("get_recipient_profile", {"recipient_hash": HASH, "year": 1999}),
    ("get_recipient_profile", {"recipient_hash": HASH, "year": 2035}),
    ("get_recipient_profile", {"recipient_hash": HASH, "year": "bogus"}),
    ("get_recipient_children", {"uei_or_duns": UEI, "year": 1999}),
    ("get_recipient_children", {"uei_or_duns": UEI, "year": 2035}),
    ("get_recipient_children", {"uei_or_duns": UEI, "year": "bogus"}),
])
def test_recipient_tools_reject_out_of_range_years(monkeypatch, tool, kwargs):
    calls = _no_network(monkeypatch)
    _expect_error(tool, ["2008" if kwargs["year"] == 1999 else ("fiscal_year" if isinstance(kwargs["year"], int) else "fiscal year")], **kwargs)
    assert calls == []


@pytest.mark.parametrize("year_in,expected", [
    (2024, "2024"),
    ("2024", "2024"),
    ("ALL", "all"),
    ("Latest", "latest"),
    (None, None),
])
def test_normalize_year_valid_values(year_in, expected):
    assert srv._normalize_year(year_in) == expected


# ---------------------------------------------------------------------------
# Finding #12: unchecked indexing & truncation disclosure
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("upstream_resp", [
    {},
    {"results": None},
    {"results": [{"bad": "row"}, {"time_period": None, "new_award_count_in_period": 5}]},
])
def test_new_awards_over_time_fiscal_year_tolerates_malformed_results(monkeypatch, upstream_resp):
    async def fake_post(path, body):
        return dict(upstream_resp)

    monkeypatch.setattr(srv, "_post", fake_post)
    out = _payload(_call("new_awards_over_time", recipient_id=HASH, group="fiscal_year"))
    assert out["group"] == "fiscal_year"
    assert out["results"] == []


def test_program_activities_tolerates_null_page_metadata_and_preserves_pages(monkeypatch):
    responses = [
        {"results": [{"name": "Prog A"}], "page_metadata": {"hasNext": True, "next": 2}},
        {"unexpected": "payload", "page_metadata": None},
    ]

    async def fake_get(path, params=None):
        return responses.pop(0)

    monkeypatch.setattr(srv, "_get", fake_get)
    out = _payload(_call("get_federal_account_program_activities", account_code="097-0100"))
    assert out["results"] == [{"name": "Prog A"}]
    assert out["program_activity_list_complete"] is False
    assert out["source_pages_retrieved"] == 1


def test_program_activities_tolerates_null_page_metadata_on_page_1(monkeypatch):
    async def fake_get(path, params=None):
        return {"results": [{"name": "Prog A"}], "page_metadata": None}

    monkeypatch.setattr(srv, "_get", fake_get)
    out = _payload(_call("get_federal_account_program_activities", account_code="097-0100"))
    assert out["results"] == [{"name": "Prog A"}]
    assert out["program_activity_list_complete"] is True


def test_autocomplete_naics_discloses_upstream_500_cap_truncation(monkeypatch):
    # 500 upstream rows: 498 retired + 2 active, while caller asked for limit=10
    rows = [{"naics": f"54{i:04d}", "year_retired": 2017} for i in range(498)] + [
        {"naics": "541511", "year_retired": None},
        {"naics": "541512", "year_retired": None},
    ]
    seen = []

    async def fake_post(path, body):
        seen.append(body)
        return {"results": list(rows)}

    monkeypatch.setattr(srv, "_post", fake_post)
    out = _payload(_call("autocomplete_naics", search_text="54", limit=10, exclude_retired=True))
    assert seen[-1]["limit"] == 500
    assert len(out["results"]) == 2
    assert "upstream cap (500)" in out["_note"].lower()
    assert "498 retired codes" in out["_note"]


# ---------------------------------------------------------------------------
# Finding #13: _cached raises UpstreamValidationError(RuntimeError, ToolError)
# ---------------------------------------------------------------------------

def test_cached_4xx_raises_visible_tool_error(monkeypatch):
    req = httpx.Request("GET", "https://api.usaspending.gov/api/v2/awards/CONT_AWD_X/")
    resp = httpx.Response(404, json={"detail": "Not found."}, request=req)

    async def fake_send(method, path, *, params=None, body=None):
        raise httpx.HTTPStatusError("404", request=req, response=resp)

    monkeypatch.setenv("MCP_RESPONSE_CACHE", "0")
    monkeypatch.setattr(srv, "_send", fake_send)
    monkeypatch.setattr(srv, "_data_version", lambda: asyncio.sleep(0, result=None))

    with pytest.raises(ToolError) as caught:
        _call("get_award_detail", generated_award_id=AWD)

    assert "HTTP 404" in str(caught.value)
    assert "Not found." in str(caught.value)
    err = caught.value
    while err is not None and not isinstance(err, srv.UpstreamValidationError):
        err = err.__cause__
    assert isinstance(err, srv.UpstreamValidationError)
    assert isinstance(err, RuntimeError)
    assert isinstance(err, ToolError)
