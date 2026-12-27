"""USAspending MCP audit regressions (Round 11, silent-error audit, and Dec 2026 P0-P2 fixes)."""

# ===========================================================================
# Consolidated from test_silent_error_audit_1214.py
# ===========================================================================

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
    if tool == "search_subawards" and bad_id == "FA865021C0001":
        pytest.skip("resolved since 1.0.59: test_accepted_inputs.py")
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

    assert "USAspending has no award with that ID" in str(caught.value)
    assert "HTTP 404" not in str(caught.value) and "Not found." not in str(caught.value)
    err = caught.value
    while err is not None and not isinstance(err, srv.UpstreamValidationError):
        err = err.__cause__
    assert isinstance(err, srv.UpstreamValidationError)
    assert isinstance(err, RuntimeError)
    assert isinstance(err, ToolError)


# ===========================================================================
# Consolidated from test_audit_p0_p2_fixes_1214.py
# ===========================================================================

"""Regression tests for the 2026-12-14 USAspending P0-P2 audit (USA-2 through USA-8).

All tests run offline through the real MCP tool pipeline / ASGI app with mocked
upstream transport so no live network traffic is made.
"""
import asyncio
import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

import usaspending_gov_mcp.http as http_mod
import usaspending_gov_mcp.server as srv

AWD_s2 = "CONT_AWD_W912QR25C0022_9700_-NONE-_-NONE-"
IDV_s2 = "CONT_IDV_GS09Q11DLD7008_4732"
HASH_s2 = "b97d19b0-833c-8d8f-3a2c-157d04ea55ef-P"


def _call_s2(tool, **kwargs):
    return asyncio.run(srv.mcp.call_tool(tool, kwargs))


def _payload_s2(result):
    if hasattr(result, "structured_content") and result.structured_content is not None:
        data = result.structured_content
        return data["result"] if isinstance(data, dict) and set(data) == {"result"} else data
    if isinstance(result, tuple):
        return result[1]
    return json.loads(result.content[0].text)


def _expect_error_s2(tool, expected_substrings, **kwargs):
    with pytest.raises(ToolError) as caught:
        _call_s2(tool, **kwargs)
    msg = str(caught.value)
    if isinstance(expected_substrings, str):
        expected_substrings = [expected_substrings]
    for sub in expected_substrings:
        assert sub.lower() in msg.lower(), f"Expected {sub!r} in {msg!r}"
    return msg


def _no_network_s2(monkeypatch):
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
# USA-2: Cap internal auto-pagination (5 pages) + 25s wall-clock budget
# ---------------------------------------------------------------------------

def test_usa2_program_activities_caps_at_5_pages(monkeypatch):
    pages_called = []

    async def fake_get(path, params=None):
        page = params["page"]
        pages_called.append(page)
        return {
            "results": [{"name": f"Prog {page}-{i}"} for i in range(100)],
            "page_metadata": {"page": page, "hasNext": True, "next": page + 1},
        }

    monkeypatch.setattr(srv, "_get", fake_get)
    out = _payload_s2(_call_s2("get_federal_account_program_activities", account_code="097-0100"))
    assert pages_called == [1, 2, 3, 4, 5]
    assert len(out["results"]) == 500
    assert out["program_activity_list_complete"] is False
    assert out["source_pages_retrieved"] == 5
    assert out["page_metadata"]["hasNext"] is True
    assert out["page_metadata"]["next"] == 6
    assert "5 pages" in out["data_note"]


def test_usa2_program_activities_enforces_25s_wall_clock_budget(monkeypatch):
    pages_called = []
    now = [100.0]
    monkeypatch.setattr(srv.time, "monotonic", lambda: now[0])

    async def fake_get(path, params=None):
        page = params["page"]
        pages_called.append(page)
        now[0] += 26.0
        return {
            "results": [{"name": f"Prog {page}"}],
            "page_metadata": {"page": page, "hasNext": True, "next": page + 1},
        }

    monkeypatch.setattr(srv, "_get", fake_get)
    out = _payload_s2(_call_s2("get_federal_account_program_activities", account_code="097-0100"))
    assert pages_called == [1]
    assert len(out["results"]) == 1
    assert out["program_activity_list_complete"] is False
    assert out["stopped_for_time_budget"] is True
    assert out["source_pages_retrieved"] == 1
    assert out["page_metadata"]["hasNext"] is True
    assert "25-second time budget" in out["data_note"]


# ---------------------------------------------------------------------------
# USA-3: Strict allowlist rejecting '?' / '#' and control chars
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_path,hint", [
    ("Service/R?limit=1", "path characters"),
    ("Service/R#frag", "path characters"),
    ("Service/R\nInjected", "control characters"),
    ("Service/\x00R", "control characters"),
    ("..", "path characters"),
    ("Service/../x", "path characters"),
    ("Product%2f5", "path characters"),
    ("a\\b", "path characters"),
])
def test_usa3_psc_filter_tree_rejects_query_fragment_and_control_chars(monkeypatch, bad_path, hint):
    calls = _no_network_s2(monkeypatch)
    _expect_error_s2("get_psc_filter_tree", hint, path=bad_path)
    assert calls == []


@pytest.mark.parametrize("good_path,expected_endpoint", [
    ("", "/api/v2/references/filter_tree/psc/"),
    ("Service/R", "/api/v2/references/filter_tree/psc/Service/R/"),
    ("Research and Development", "/api/v2/references/filter_tree/psc/Research and Development/"),
    ("//Services//", "/api/v2/references/filter_tree/psc/Services/"),
])
def test_usa3_psc_filter_tree_allows_valid_paths(monkeypatch, good_path, expected_endpoint):
    seen = []

    async def fake_get(path, params=None):
        seen.append(path)
        return {"results": []}

    monkeypatch.setattr(srv, "_get", fake_get)
    _call_s2("get_psc_filter_tree", path=good_path)
    assert seen == [expected_endpoint]


@pytest.mark.parametrize("bad_id", [
    "CONT_AWD_W912QR25C0022_9700?foo=bar",
    "CONT_AWD_W912QR25C0022_9700#frag",
    "CONT_AWD_W912QR25C0022 9700",
])
def test_usa3_generated_award_id_rejects_query_and_fragment(monkeypatch, bad_id):
    calls = _no_network_s2(monkeypatch)
    _expect_error_s2("get_award_detail", "path characters", generated_award_id=bad_id)
    _expect_error_s2("get_award_subaward_count", "path characters", award_id=bad_id)
    assert calls == []


# ---------------------------------------------------------------------------
# USA-4: 4 award-depth tools accept numeric internal IDs cleanly
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tool,expected_method,expected_target", [
    ("get_award_funding_rollup", "POST", "/api/v2/awards/funding_rollup/"),
    ("get_award_subaward_count", "GET", "/api/v2/awards/count/subaward/351200629/"),
    ("get_award_federal_account_count", "GET", "/api/v2/awards/count/federal_account/351200629/"),
    ("get_award_transaction_count", "GET", "/api/v2/awards/count/transaction/351200629/"),
])
def test_usa4_award_depth_tools_accept_numeric_id(monkeypatch, tool, expected_method, expected_target):
    seen = []

    async def fake_get(path, params=None):
        seen.append(("GET", path, params))
        return {"count": 1}

    async def fake_post(path, body):
        seen.append(("POST", path, body))
        return {"total_transaction_obligated_amount": 100}

    monkeypatch.setattr(srv, "_get", fake_get)
    monkeypatch.setattr(srv, "_post", fake_post)
    _call_s2(tool, award_id="351200629")
    assert seen[0][0] == expected_method
    assert seen[0][1] == expected_target


def test_usa4_idv_only_error_does_not_contradict_with_numeric_hint(monkeypatch):
    calls = _no_network_s2(monkeypatch)
    msg = _expect_error_s2("get_idv_children", "not a valid generated award id", generated_idv_id="bogus")
    assert "numeric internal award id" not in msg.lower()
    assert calls == []


# ---------------------------------------------------------------------------
# USA-5: No forbidden award_type= instructions on award_type_codes / count tools
# ---------------------------------------------------------------------------

def test_usa5_docstrings_do_not_recommend_forbidden_award_type():
    tools = {t.name: t for t in asyncio.run(srv.mcp.list_tools())}
    assert "award_type=" not in (tools["spending_by_subaward_grouped"].description or "")
    assert "award_type_codes" in (tools["spending_by_subaward_grouped"].description or "")
    assert "award_type=" not in (tools["get_award_count"].description or "")


def test_usa5_spending_by_subaward_grouped_error_references_award_type_codes(monkeypatch):
    calls = _no_network_s2(monkeypatch)
    msg = _expect_error_s2(
        "spending_by_subaward_grouped",
        ["financial assistance", "award_type_codes"],
        award_type_codes=["A"],
        program_numbers=["93.778"],
        time_period_start="2024-10-01",
    )
    assert "award_type=" not in msg
    assert calls == []


def test_usa5_build_filters_default_error_references_award_type_codes():
    with pytest.raises(srv.UserInputError) as caught:
        srv._build_filters(award_type_codes=["A"], program_numbers=["93.778"])
    assert "award_type_codes" in str(caught.value)
    assert "award_type=" not in str(caught.value)


def test_usa5_search_awards_error_still_references_award_type(monkeypatch):
    calls = _no_network_s2(monkeypatch)
    msg = _expect_error_s2(
        "search_awards",
        ["financial assistance", "award_type='grants'"],
        award_type="contracts",
        program_numbers=["93.778"],
        time_period_start="2024-10-01",
    )
    assert "award_type='grants'" in msg
    assert calls == []


# ---------------------------------------------------------------------------
# USA-6: Cap page <= 1000 across all paginated tools
# ---------------------------------------------------------------------------

PAGINATED_TOOL_CASES = [
    ("search_awards", {"award_type": "contracts", "keywords": ["cloud"], "page": 1001}),
    ("spending_by_category", {"category": "awarding_agency", "time_period_start": "2024-10-01", "page": 1001}),
    ("get_transactions", {"generated_award_id": AWD_s2, "page": 1001}),
    ("get_award_funding", {"generated_award_id": AWD_s2, "page": 1001}),
    ("get_idv_children", {"generated_idv_id": IDV_s2, "page": 1001}),
    ("search_subawards", {"award_id": AWD_s2, "page": 1001}),
    ("spending_by_subaward_grouped", {"time_period_start": "2024-10-01", "page": 1001}),
    ("search_recipients", {"keyword": "booz", "page": 1001}),
    ("get_agency_program_activities", {"toptier_code": "097", "page": 1001}),
    ("get_agency_object_classes", {"toptier_code": "097", "page": 1001}),
    ("get_agency_sub_agencies", {"toptier_code": "097", "page": 1001}),
    ("get_agency_federal_accounts", {"toptier_code": "097", "page": 1001}),
    ("spending_by_transaction", {"time_period_start": "2024-10-01", "page": 1001}),
    ("get_idv_activity", {"award_id": IDV_s2, "page": 1001}),
    ("get_idv_funding", {"award_id": IDV_s2, "page": 1001}),
    ("list_federal_accounts", {"page": 1001}),
    ("get_glossary", {"page": 1001}),
]


@pytest.mark.parametrize("tool,kwargs", PAGINATED_TOOL_CASES)
def test_usa6_paginated_tools_reject_page_above_1000(monkeypatch, tool, kwargs):
    calls = _no_network_s2(monkeypatch)
    _expect_error_s2(tool, "exceeds maximum of 1000", **kwargs)
    assert calls == []


def test_usa6_validate_page_bounds():
    assert srv._validate_page(1) == 1
    assert srv._validate_page(1000) == 1000
    with pytest.raises(srv.UserInputError, match=">= 1"):
        srv._validate_page(0)
    with pytest.raises(srv.UserInputError, match="exceeds maximum of 1000"):
        srv._validate_page(1001)


# ---------------------------------------------------------------------------
# USA-7 (Python side): Propagate X-1102tools-Provider-Retry-After on HTTP 429
# ---------------------------------------------------------------------------

def test_usa7_http_propagates_provider_retry_after_header(monkeypatch):
    req = httpx.Request("GET", "https://api.usaspending.gov/api/v2/awards/last_updated/")
    resp = httpx.Response(429, headers={"Retry-After": "42"}, request=req)

    class FakeClient:
        async def get(self, path, params=None):
            return resp

    monkeypatch.setenv("MCP_RESPONSE_CACHE", "0")
    monkeypatch.setattr(srv, "_get_client", lambda: FakeClient())
    monkeypatch.setattr(srv, "_data_version", lambda: asyncio.sleep(0, result=None))

    with TestClient(http_mod.create_app()) as client:
        r = client.post(
            "/mcp",
            headers={
                "host": "localhost:8080",
                "accept": "application/json, text/event-stream",
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "awards_last_updated", "arguments": {}},
            },
        )
        assert r.status_code == 200
        retry_after = r.headers.get("x-1102tools-provider-retry-after")
        assert retry_after is not None
        assert int(retry_after) >= 42


# ---------------------------------------------------------------------------
# USA-8: Wrap non-ToolError RuntimeError in _cached() into ToolError
# ---------------------------------------------------------------------------

def test_usa8_cached_wraps_bare_runtime_error_into_tool_error(monkeypatch):
    async def fake_send(method, path, *, params=None, body=None):
        raise RuntimeError("USAspending pacing state is unreadable")

    monkeypatch.setenv("MCP_RESPONSE_CACHE", "0")
    monkeypatch.setattr(srv, "_send", fake_send)
    monkeypatch.setattr(srv, "_data_version", lambda: asyncio.sleep(0, result=None))

    with pytest.raises(ToolError) as caught:
        _call_s2("awards_last_updated")
    # Internal exception text never reaches the client: plain words instead.
    assert "USAspending pacing state is unreadable" not in str(caught.value)
    assert "Something went wrong reading USAspending's answer" in str(caught.value)


# ===========================================================================
# Consolidated from test_audit_r11.py
# ===========================================================================

# Round 11 (2026-08-18): paced live campaign, ~95 calls, zero throttle events,
# ZERO new defects. These tests pin the API contracts the server depends on
# (discovered or re-stamped live) plus the deprecation posture the server
# deliberately holds. Campaign narrative: testing.md "Round 11".
import asyncio
import json
import os

import httpx
import pytest

import usaspending_gov_mcp.server as srv

from .test_search_and_entity_families import _call_s2 as _call_r11, _payload_s2 as _payload_r11

LIVE = os.environ.get("USASPENDING_LIVE_TESTS") == "1"
live = pytest.mark.skipif(not LIVE, reason="requires USASPENDING_LIVE_TESTS=1")
BASE = "https://api.usaspending.gov"
FY24 = {"time_period": [{"start_date": "2023-10-01", "end_date": "2024-09-30"}]}
CONTRACTS = ["A", "B", "C", "D"]


def _post(path, body):
    with httpx.Client(timeout=60, headers={"User-Agent": "usaspending-mcp-tests/r11"}) as c:
        return c.post(BASE + path, json=body)


# ---------------------------------------------------------------- offline

def test_search_payload_pins_subawards_flag(monkeypatch):
    """Upstream has signaled `subawards` will be superseded by
    `spending_level` (responses already stamp spending_level and the
    subaward-grouped endpoint accepts the param, live-verified r11). The
    server still sends subawards=False deliberately; this test exists so the
    eventual migration is a conscious change, not silent drift."""
    seen = {}

    async def fake_post(path, payload):
        seen["path"] = path
        seen["payload"] = payload
        return {"results": [], "page_metadata": {}}

    monkeypatch.setattr(srv, "_post", fake_post)
    asyncio.run(_call_r11(
        "search_awards", time_period_start="2023-10-01", time_period_end="2024-09-30"))
    assert seen["payload"]["subawards"] is False
    assert "spending_level" not in seen["payload"]


def test_search_returns_upstream_response_unmodified(monkeypatch):
    """search_awards passes the API response through raw, which means the
    API's `messages` advisories (e.g. the 2007-10-01 search floor) reach the
    caller. Pinned so a future normalizer does not silently strip them."""
    upstream = {"results": [{"Award ID": "X"}], "page_metadata": {"page": 1},
                "messages": ["For searches, time period start and end dates are "
                             "currently limited to an earliest date of 2007-10-01."]}

    async def fake_post(path, payload):
        return upstream

    monkeypatch.setattr(srv, "_post", fake_post)
    data = _payload_r11(asyncio.run(_call_r11(
        "search_awards", time_period_start="2023-10-01", time_period_end="2024-09-30")))
    assert data.get("messages"), "upstream messages must survive to the caller"


# ---------------------------------------------------------------- live smoke

@live
@pytest.mark.live_smoke
def test_live_smoke_f_codes_valid_in_award_type_filter():
    # r10 added F001/F002 to the grants group; r11 live-verified the API
    # accepts them (8,542 F-code awards alone in FY24 at campaign time).
    r = _post("/api/v2/search/spending_by_award_count/",
              {"filters": {**FY24, "award_type_codes": ["F001", "F002"]}})
    assert r.status_code == 200
    assert r.json()["results"]["grants"] >= 0


@live
@pytest.mark.live_smoke
def test_live_smoke_page_semantics_one_based_records():
    body = {"filters": {**FY24, "award_type_codes": CONTRACTS},
            "fields": ["Award ID", "Recipient Name", "Award Amount"],
            "sort": "Award Amount", "order": "desc"}
    sup = _post("/api/v2/search/spending_by_award/", {**body, "limit": 4, "page": 1}).json()
    pair = _post("/api/v2/search/spending_by_award/", {**body, "limit": 2, "page": 2}).json()
    sup_ids = [x.get("generated_internal_id") for x in sup.get("results", [])]
    pair_ids = [x.get("generated_internal_id") for x in pair.get("results", [])]
    if len(sup_ids) >= 4 and len(pair_ids) == 2:
        assert pair_ids == sup_ids[2:4], "page semantics changed upstream"


@live
@pytest.mark.live_smoke
def test_live_smoke_past_end_page_is_honest():
    # Contrast with SAM Opportunities (returns phantom rows past the end):
    # USASpending returns an empty page with hasNext=False. r11-verified.
    r = _post("/api/v2/search/spending_by_award/",
              {"filters": {**FY24, "award_type_codes": CONTRACTS,
                           "recipient_search_text": ["KM99JJBNQ9M5"]},
               "fields": ["Award ID", "Award Amount"], "limit": 50, "page": 500,
               "sort": "Award Amount", "order": "desc"}).json()
    # Past-end pages OMIT the results key entirely (None) or send an empty
    # list; both are honest-empty. hasNext goes False either way.
    assert not r.get("results")
    assert r.get("page_metadata", {}).get("hasNext") is False


@live
@pytest.mark.live_smoke
def test_live_smoke_months_partition_fiscal_year():
    m = _post("/api/v2/search/spending_over_time/",
              {"group": "month", "filters": {**FY24, "award_type_codes": CONTRACTS}}).json()
    y = _post("/api/v2/search/spending_over_time/",
              {"group": "fiscal_year", "filters": {**FY24, "award_type_codes": CONTRACTS}}).json()
    ms = sum(float(x.get("aggregated_amount") or 0) for x in m.get("results", []))
    ys = sum(float(x.get("aggregated_amount") or 0) for x in y.get("results", []))
    if ys:
        assert abs(ms - ys) / ys < 0.001, "monthly buckets no longer partition the FY"


@live
@pytest.mark.live_smoke
def test_live_smoke_search_floor_fails_loud():
    # Below the upstream 2007-10-01 search floor the API 422s; it does NOT
    # silently clamp. If this ever flips to 200, re-audit for clamping.
    r = _post("/api/v2/search/spending_by_award_count/",
              {"filters": {"time_period": [{"start_date": "2004-10-01",
                                            "end_date": "2005-09-30"}],
                           "award_type_codes": CONTRACTS}})
    assert r.status_code == 422


@live
@pytest.mark.live_smoke
def test_live_smoke_sub_agency_sort_enum_exact():
    # The API enumerates its valid sorts in the 400 body; the tool's Literal
    # must stay equal to that list (r10 lesson: sweep enums against live).
    with httpx.Client(timeout=60) as c:
        r = c.get(BASE + "/api/v2/agency/097/sub_agency/?sort=bogus_field")
    assert r.status_code == 400
    valid = set(json.loads(r.text)["detail"].split("[")[1].split("]")[0]
                .replace("'", "").replace(" ", "").split(","))
    assert valid == {"name", "total_obligations", "transaction_count", "new_award_count"}


@live
@pytest.mark.live_smoke
def test_live_smoke_recipient_children_still_works():
    # r10's never-worked tool, re-stamped: 217 children for the sample UEI
    # at campaign time. Any 4xx here means the rekeyed endpoint regressed.
    with httpx.Client(timeout=60) as c:
        r = c.get(BASE + "/api/v2/recipient/children/ZFN2JJXBLZT3/")
    assert r.status_code == 200
    assert isinstance(r.json(), list)
