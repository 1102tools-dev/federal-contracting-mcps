"""Regression tests for the 2026-12-14 silent-error audit (2.0.11)."""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

import regulationsgov_mcp.http as http_mod
import regulationsgov_mcp.server as srv


def _set_key(monkeypatch, key: str = "test-key", hosted: str | None = None):
    monkeypatch.setenv("REGULATIONS_GOV_API_KEY", key)
    if hosted is None:
        monkeypatch.delenv("REGULATIONS_HOSTED", raising=False)
    else:
        monkeypatch.setenv("REGULATIONS_HOSTED", hosted)


def _call(name: str, **arguments):
    return asyncio.run(srv.mcp.call_tool(name, arguments)).structured_content


# ---------------------------------------------------------------------------
# #1: HTTP 200 JSON null (_EmptyBody) and detail/lookup validation
# ---------------------------------------------------------------------------

def test_http_200_null_body_raises_tool_error(monkeypatch):
    _set_key(monkeypatch)
    monkeypatch.setattr(srv, "_upstream_starts", srv.collections.deque())
    monkeypatch.setattr(srv, "_cache", srv.ResponseCache(max_bytes=1024 * 1024, max_entry_bytes=64 * 1024))
    transport = httpx.MockTransport(lambda req: httpx.Response(200, text="null"))
    monkeypatch.setattr(srv, "_client", httpx.AsyncClient(transport=transport))
    with pytest.raises(ToolError, match="empty response"):
        asyncio.run(srv._get("dockets/FAR-2023-0008"))


@pytest.mark.parametrize("tool,kwargs", [
    ("get_document_detail", {"document_id": "FAR-2023-0008-0001"}),
    ("get_comment_detail", {"comment_id": "FAR-2023-0008-0025"}),
    ("get_docket_detail", {"docket_id": "FAR-2023-0008"}),
])
def test_detail_tools_reject_empty_dict_without_data(monkeypatch, tool, kwargs):
    async def fake_get(path, params=None):
        return {}

    monkeypatch.setattr(srv, "_get", fake_get)
    with pytest.raises(Exception, match="empty response"):
        _call(tool, **kwargs)


def test_far_case_history_flags_missing_or_bool_comment_total(monkeypatch):
    for bad_total in (None, True, "12"):
        async def fake_get(path, params=None, _bad=bad_total):
            if path.startswith("dockets/"):
                return {"data": {"id": "FAR-2023-0008", "attributes": {"title": "Case"}}}
            if path == "documents":
                return {"data": [], "meta": {"totalElements": 0}}
            return {"data": [], "meta": {"totalElements": _bad}}

        monkeypatch.setattr(srv, "_get", fake_get)
        out = _call("far_case_history", docket_id="FAR-2023-0008")
        assert "posted_comments" not in out
        assert "posted_comments_error" in out


# ---------------------------------------------------------------------------
# #3 & #4: X-1102tools-Release header and scoped logger suppression in http.py
# ---------------------------------------------------------------------------

def test_http_emits_release_header_on_mcp_and_omits_when_unset(monkeypatch):
    monkeypatch.setenv("RELEASE_SHA", "abc123def")
    with TestClient(http_mod.create_app()) as client:
        r = client.get("/mcp")  # 405/406 from MCP app still runs ASGI send wrapper
        assert r.headers.get("x-1102tools-release") == "abc123def"

    monkeypatch.delenv("RELEASE_SHA", raising=False)
    with TestClient(http_mod.create_app()) as client:
        r = client.get("/mcp")
        assert "x-1102tools-release" not in r.headers


def test_suppress_noisy_loggers_preserves_pacing_warnings(caplog):
    http_mod._suppress_noisy_loggers()
    for name in http_mod._NOISY_LOGGERS:
        logger = logging.getLogger(name)
        assert logger.level == logging.CRITICAL
        assert logger.propagate is False
    # Global logging must NOT be disabled so _pacing warnings still emit.
    assert logging.root.manager.disable < logging.WARNING
    pacing_logger = logging.getLogger("regulationsgov_mcp._pacing")
    with caplog.at_level(logging.WARNING, logger="regulationsgov_mcp._pacing"):
        pacing_logger.warning("corrupt pacing state reset")
    assert "corrupt pacing state reset" in caplog.text


# ---------------------------------------------------------------------------
# #6: _flag_no_data off-by-one and bool exclusion
# ---------------------------------------------------------------------------

def test_flag_no_data_page_1_empty_with_total_is_not_paged_past_end():
    out = srv._flag_no_data(
        {"data": [], "meta": {"totalElements": 10}},
        context="agency_id='FAR'",
        page_size=25,
        page_number=1,
    )
    assert out.get("paged_past_end") is not True
    assert out.get("no_data") is not True
    assert "empty_page_warning" in out


def test_flag_no_data_exact_multiple_boundary():
    # Page 2 of 25 covers records 26..50 (not past end when total=50)
    page2 = srv._flag_no_data(
        {"data": [], "meta": {"totalElements": 50}},
        context="agency_id='FAR'",
        page_size=25,
        page_number=2,
    )
    assert page2.get("paged_past_end") is not True
    assert "empty_page_warning" in page2

    # Page 3 of 25 starts at record 51 >= 50 -> paged past end
    page3 = srv._flag_no_data(
        {"data": [], "meta": {"totalElements": 50}},
        context="agency_id='FAR'",
        page_size=25,
        page_number=3,
    )
    assert page3.get("paged_past_end") is True
    assert "Last page with data is page 2" in page3["paged_past_end_reason"]


def test_flag_no_data_ignores_bool_total():
    out = srv._flag_no_data(
        {"data": [], "meta": {"totalElements": True}},
        context="agency_id='FAR'",
        page_size=25,
        page_number=2,
    )
    assert out.get("paged_past_end") is not True


# ---------------------------------------------------------------------------
# #9: _add_organizations attributes=None, systemic short-circuit, missing IDs
# ---------------------------------------------------------------------------

def test_add_organizations_handles_null_attributes_and_missing_ids(monkeypatch):
    async def fake_get(path, params=None):
        if path.endswith("FAR-2023-0008-0001"):
            return {"data": {"id": "FAR-2023-0008-0001", "attributes": {"organization": "Acme Corp"}}}
        return {}  # non-dict data -> lookup failed

    monkeypatch.setattr(srv, "_get", fake_get)
    response = {
        "data": [
            {"id": "FAR-2023-0008-0001", "attributes": None},
            {"id": "FAR-2023-0008-0002", "attributes": {}},
            {"id": None, "attributes": {}},
        ]
    }
    asyncio.run(srv._add_organizations(response))
    assert response["data"][0]["attributes"]["organization"] == "Acme Corp"
    assert response["data"][1]["attributes"]["organizationLookupFailed"] is True
    assert response["data"][2]["attributes"]["organizationLookupFailed"] is True
    assert response["organization_lookup"]["rows_with_organization"] == 1
    assert response["organization_lookup"]["lookups_failed"] == 2


def test_add_organizations_short_circuits_on_systemic_429(monkeypatch):
    calls = 0

    async def fake_get(path, params=None):
        nonlocal calls
        calls += 1
        raise ToolError("The government's Regulations.gov API is rate-limiting requests (HTTP 429).")

    monkeypatch.setattr(srv, "_get", fake_get)
    response = {
        "data": [
            {"id": f"FAR-2023-0008-000{i}", "attributes": None}
            for i in range(1, 6)
        ]
    }
    asyncio.run(srv._add_organizations(response))
    assert calls == 1
    assert response["organization_lookup"]["lookups_failed"] == 5
    assert all(row["attributes"]["organizationLookupFailed"] is True for row in response["data"])


# ---------------------------------------------------------------------------
# #11: _compact_listing meta pop, False facet, open_for_comment default 0
# ---------------------------------------------------------------------------

def test_compact_listing_drops_empty_meta_and_preserves_false_facet():
    # When aggregations is the only key in meta and produces no facets, meta is popped
    only_agg = {
        "data": [],
        "meta": {"aggregations": {"agencyId": [{"value": "FAR", "docCount": 0}]}},
    }
    compacted = srv._compact_listing(only_agg)
    assert "meta" not in compacted

    # Boolean False value is preserved (not dropped by `or`)
    with_bool = {
        "data": [],
        "meta": {
            "totalElements": 3,
            "aggregations": {
                "withinCommentPeriod": [{"value": False, "docCount": 3}],
                "badBoolCount": [{"value": "X", "docCount": True}],
            },
        },
    }
    compacted2 = srv._compact_listing(with_bool)
    assert compacted2["meta"]["facets"]["withinCommentPeriod"] == {"False": 3}
    assert "badBoolCount" not in compacted2["meta"]["facets"]


def test_far_case_history_defaults_open_for_comment_to_zero_when_empty(monkeypatch):
    async def fake_get(path, params=None):
        if path.startswith("dockets/"):
            return {"data": {"id": "FAR-2023-0008", "attributes": {"title": "Empty"}}}
        if path == "documents":
            return {
                "data": [],
                "meta": {
                    "totalElements": 0,
                    "aggregations": {"withinCommentPeriod": [{"value": "true", "docCount": 0}]},
                },
            }
        return {"data": [], "meta": {"totalElements": 0}}

    monkeypatch.setattr(srv, "_get", fake_get)
    out = _call("far_case_history", docket_id="FAR-2023-0008")
    assert out["open_for_comment"] == 0


# ---------------------------------------------------------------------------
# #13: _format_error 401/403/3xx, _clean_error_body(""), _fetch 3xx & OSError
# ---------------------------------------------------------------------------

def test_format_error_401_and_403_context_and_3xx(monkeypatch):
    assert srv._clean_error_body("") == "(empty body)"
    assert srv._clean_error_body("   ") == "(empty body)"

    _set_key(monkeypatch, key="local-key", hosted=None)
    assert "REGULATIONS_GOV_API_KEY" in srv._format_error(401, "Unauthorized", "local-key")

    _set_key(monkeypatch, key="pub-key", hosted="1")
    msg401 = srv._format_error(401, "Unauthorized", "pub-key")
    assert "HTTP 401" in msg401 and "REGULATIONS_GOV_API_KEY" not in msg401

    msg403_detail = srv._format_error(
        403, "Forbidden by policy", "pub-key", has_search_terms=False
    )
    assert "search terms" not in msg403_detail
    assert "HTTP 403" in msg403_detail

    msg302 = srv._format_error(302, "", "pub-key")
    assert "HTTP 302" in msg302 and "redirect" in msg302.lower()


def test_fetch_rejects_3xx_and_guards_pacing_oserror(monkeypatch):
    _set_key(monkeypatch)
    monkeypatch.setattr(srv, "_upstream_starts", srv.collections.deque())
    monkeypatch.setattr(srv, "_cache", srv.ResponseCache(max_bytes=1024 * 1024, max_entry_bytes=64 * 1024))
    transport = httpx.MockTransport(lambda req: httpx.Response(302, headers={"Location": "https://example.com"}))
    monkeypatch.setattr(srv, "_client", httpx.AsyncClient(transport=transport))
    with pytest.raises(ToolError, match="HTTP 302"):
        asyncio.run(srv._get("dockets/FAR-2023-0008"))

    class BrokenPacer:
        def request_slot(self):
            raise OSError("/secret/internal/path/lockfile permission denied")

    monkeypatch.setattr(srv, "_pacer", lambda key: BrokenPacer())
    with pytest.raises(ToolError) as exc_info:
        asyncio.run(srv._get("dockets/FAR-2023-0008"))
    assert "/secret/internal/path" not in str(exc_info.value)


# ---------------------------------------------------------------------------
# #14: Empty strings rejected, agency_ids commas, document/None URLs, <li>, ISO 3.10
# ---------------------------------------------------------------------------

def test_empty_strings_rejected_consistently():
    for fn, kwargs in (
        (srv._validate_search_term, {"value": ""}),
        (srv._validate_search_term, {"value": "   "}),
        (srv._validate_date_ymd, {"value": "", "field": "posted_date_ge"}),
        (srv._validate_datetime_ymdhms, {"value": "  ", "field": "last_modified_date_ge"}),
        (srv._validate_sort, {"value": "", "field": "sort", "valid_fields": srv._DOCUMENT_SORT_FIELDS}),
    ):
        with pytest.raises(srv.UserInputError, match="cannot be empty"):
            fn(**kwargs)


def test_open_comment_periods_rejects_commas_in_agency_ids():
    with pytest.raises(Exception, match="without commas"):
        _call("open_comment_periods", agency_ids=["FAR,GSA"])


def test_workflow_tools_omit_url_when_id_missing(monkeypatch):
    async def fake_get(path, params=None):
        if path.startswith("dockets/"):
            return {"data": {"id": "FAR-2023-0008", "attributes": {"title": "Case"}}}
        if path == "documents":
            return {
                "data": [{"id": None, "attributes": {"title": "No ID doc"}}],
                "meta": {"totalElements": 1},
            }
        return {"data": [], "meta": {"totalElements": 0}}

    monkeypatch.setattr(srv, "_get", fake_get)
    open_out = _call("open_comment_periods", agency_ids=["FAR"])
    assert "url" not in open_out["documents"][0]

    hist_out = _call("far_case_history", docket_id="FAR-2023-0008")
    assert "url" not in hist_out["documents"][0]


def test_html_to_text_li_spacing_and_eastern_deadline_310_iso():
    assert srv._html_to_text("one<li>two") == "one\ntwo"
    assert srv._html_to_text("<ul><li>one</li><li>two</li></ul>") == "one\n\ntwo"
    assert srv._eastern_deadline("2026-10-23T03:59:59+0000") == "Oct 22, 2026 11:59 PM ET"
    assert srv._eastern_deadline("2026-10-23T03:59:59.5Z") == "Oct 22, 2026 11:59 PM ET"
