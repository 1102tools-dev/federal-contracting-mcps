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

AWD = "CONT_AWD_W912QR25C0022_9700_-NONE-_-NONE-"
IDV = "CONT_IDV_GS09Q11DLD7008_4732"
HASH = "b97d19b0-833c-8d8f-3a2c-157d04ea55ef-P"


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
    out = _payload(_call("get_federal_account_program_activities", account_code="097-0100"))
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
    out = _payload(_call("get_federal_account_program_activities", account_code="097-0100"))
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
    calls = _no_network(monkeypatch)
    _expect_error("get_psc_filter_tree", hint, path=bad_path)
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
    _call("get_psc_filter_tree", path=good_path)
    assert seen == [expected_endpoint]


@pytest.mark.parametrize("bad_id", [
    "CONT_AWD_W912QR25C0022_9700?foo=bar",
    "CONT_AWD_W912QR25C0022_9700#frag",
    "CONT_AWD_W912QR25C0022 9700",
])
def test_usa3_generated_award_id_rejects_query_and_fragment(monkeypatch, bad_id):
    calls = _no_network(monkeypatch)
    _expect_error("get_award_detail", "path characters", generated_award_id=bad_id)
    _expect_error("get_award_subaward_count", "path characters", award_id=bad_id)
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
    _call(tool, award_id="351200629")
    assert seen[0][0] == expected_method
    assert seen[0][1] == expected_target


def test_usa4_idv_only_error_does_not_contradict_with_numeric_hint(monkeypatch):
    calls = _no_network(monkeypatch)
    msg = _expect_error("get_idv_children", "not a valid generated award id", generated_idv_id="bogus")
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
    calls = _no_network(monkeypatch)
    msg = _expect_error(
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
    calls = _no_network(monkeypatch)
    msg = _expect_error(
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
    ("get_transactions", {"generated_award_id": AWD, "page": 1001}),
    ("get_award_funding", {"generated_award_id": AWD, "page": 1001}),
    ("get_idv_children", {"generated_idv_id": IDV, "page": 1001}),
    ("search_subawards", {"award_id": AWD, "page": 1001}),
    ("spending_by_subaward_grouped", {"time_period_start": "2024-10-01", "page": 1001}),
    ("search_recipients", {"keyword": "booz", "page": 1001}),
    ("get_agency_program_activities", {"toptier_code": "097", "page": 1001}),
    ("get_agency_object_classes", {"toptier_code": "097", "page": 1001}),
    ("get_agency_sub_agencies", {"toptier_code": "097", "page": 1001}),
    ("get_agency_federal_accounts", {"toptier_code": "097", "page": 1001}),
    ("spending_by_transaction", {"time_period_start": "2024-10-01", "page": 1001}),
    ("get_idv_activity", {"award_id": IDV, "page": 1001}),
    ("get_idv_funding", {"award_id": IDV, "page": 1001}),
    ("list_federal_accounts", {"page": 1001}),
    ("get_glossary", {"page": 1001}),
]


@pytest.mark.parametrize("tool,kwargs", PAGINATED_TOOL_CASES)
def test_usa6_paginated_tools_reject_page_above_1000(monkeypatch, tool, kwargs):
    calls = _no_network(monkeypatch)
    _expect_error(tool, "exceeds maximum of 1000", **kwargs)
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
        _call("awards_last_updated")
    assert "USAspending pacing state is unreadable" in str(caught.value)
