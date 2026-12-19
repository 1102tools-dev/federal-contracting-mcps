"""Regulations.gov MCP audit regressions (Round 7, silent-error audit, and Dec 2026 fixes)."""
from __future__ import annotations

# ===========================================================================
# Consolidated from test_audit_r7.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Round 7 regression tests.

Headline finding: open_comment_periods sorted DESCENDING by deadline and took
one page of 50, silently dropping the soonest-closing documents (live-proven
with FDA: 71 open, the ones closing in 2 days absent). These tests pin the
ascending sort, the API-true totals, the 40-page reality, comma-separated
multi-agency and multi-sort support, the withinCommentPeriod=False local
rejection, the empty-string filter guards, and the commentOnId objectId shape
guard.

Offline tests mock srv._get. Live tests gate on REGULATIONS_LIVE_TESTS=1 to
match the rest of this suite.
"""


import asyncio
import os

import pytest

import regulationsgov_mcp.server as srv
from regulationsgov_mcp.server import mcp

LIVE = os.environ.get("REGULATIONS_LIVE_TESTS") == "1"
live = pytest.mark.skipif(
    not LIVE, reason="requires REGULATIONS_LIVE_TESTS=1 + REGULATIONS_GOV_API_KEY"
)


@pytest.fixture(autouse=True)
def _reset_client():
    srv._client = None
    yield
    srv._client = None


async def _call(name: str, **kwargs):
    return await mcp.call_tool(name, kwargs)


async def _call_expect_error(name: str, match: str, **kwargs):
    try:
        await mcp.call_tool(name, kwargs)
    except Exception as e:
        assert match.lower() in str(e).lower(), f"expected {match!r} in error, got: {e}"
        return
    raise AssertionError(f"expected error matching {match!r}, call succeeded")


def _payload(result):
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


def _doc(doc_id: str, end_date: str | None, agency: str = "FAR"):
    return {
        "id": doc_id,
        "attributes": {
            "agencyId": agency,
            "title": f"Title {doc_id}",
            "documentType": "Proposed Rule",
            "commentEndDate": end_date,
            "docketId": "-".join(doc_id.split("-")[:3]),
        },
    }


def _patch_get(monkeypatch, responder, calls: list | None = None):
    async def fake_get(path, params=None):
        if calls is not None:
            calls.append({"path": path, "params": dict(params or {})})
        return responder(path, dict(params or {}))

    monkeypatch.setattr(srv, "_get", fake_get)


# ---------------------------------------------------------------------------
# Validators
# ---------------------------------------------------------------------------

def test_multi_field_sort_accepted():
    out = srv._validate_sort(
        "lastModifiedDate,documentId", field="sort",
        valid_fields=srv._COMMENT_SORT_FIELDS,
    )
    assert out == "lastModifiedDate,documentId"


def test_multi_field_sort_bad_part_rejected():
    with pytest.raises(ValueError, match="not a valid sort field"):
        srv._validate_sort(
            "postedDate,bogusField", field="sort",
            valid_fields=srv._COMMENT_SORT_FIELDS,
        )


def test_multi_agency_comma_accepted():
    assert srv._validate_agency_id("FAR,GSA") == "FAR,GSA"
    assert srv._validate_agency_id(" FAR , GSA ") == "FAR,GSA"


def test_multi_agency_empty_token_rejected():
    for bad in ("FAR,,GSA", "FAR,", ",FAR"):
        with pytest.raises(ValueError, match="empty"):
            srv._validate_agency_id(bad)


def test_clamp_str_len_removed():
    assert not hasattr(srv, "_clamp_str_len")


# ---------------------------------------------------------------------------
# within_comment_period=False (finding 2)
# ---------------------------------------------------------------------------

def test_within_comment_period_false_rejected_locally_with_guidance():
    asyncio.run(_call_expect_error(
        "search_documents", "not supported by the API",
        agency_id="FAR", within_comment_period=False,
    ))


def test_within_comment_period_true_sends_true(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, lambda p, q: {"data": [], "meta": {"totalElements": 0}}, calls)
    asyncio.run(_call("search_documents", agency_id="FAR", within_comment_period=True))
    assert calls[0]["params"]["filter[withinCommentPeriod]"] == "true"


# ---------------------------------------------------------------------------
# Empty-string filter guards (finding 7)
# ---------------------------------------------------------------------------

def test_empty_docket_id_rejected_documents():
    asyncio.run(_call_expect_error(
        "search_documents", "cannot be empty", docket_id="",
    ))


def test_empty_docket_id_rejected_comments():
    asyncio.run(_call_expect_error(
        "search_comments", "cannot be empty", docket_id="  ",
    ))


def test_empty_comment_on_id_rejected():
    asyncio.run(_call_expect_error(
        "search_comments", "cannot be empty", comment_on_id="",
    ))


# ---------------------------------------------------------------------------
# commentOnId objectId shape guard (finding 8)
# ---------------------------------------------------------------------------

def test_comment_on_id_document_id_shape_rejected():
    asyncio.run(_call_expect_error(
        "search_comments", "objectId", comment_on_id="FAR-2023-0008-0024",
    ))


def test_comment_on_id_hex_accepted(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, lambda p, q: {"data": [], "meta": {"totalElements": 0}}, calls)
    asyncio.run(_call("search_comments", comment_on_id="0900006486531e6b"))
    assert calls[0]["params"]["filter[commentOnId]"] == "0900006486531e6b"


def test_no_data_context_includes_comment_on_id(monkeypatch):
    _patch_get(monkeypatch, lambda p, q: {"data": [], "meta": {"totalElements": 0}})
    data = _payload(asyncio.run(_call(
        "search_comments", comment_on_id="0900006486531e6b")))
    assert data.get("no_data") is True
    assert "0900006486531e6b" in data["no_data_reason"]


# ---------------------------------------------------------------------------
# Page cap 40 (finding 3)
# ---------------------------------------------------------------------------

def test_page_40_accepted(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, lambda p, q: {"data": [], "meta": {"totalElements": 0}}, calls)
    asyncio.run(_call("search_documents", agency_id="FAR", page_number=40))
    assert calls[0]["params"]["page[number]"] == 40


def test_page_41_rejected():
    asyncio.run(_call_expect_error(
        "search_documents", "exceeds maximum of 40",
        agency_id="FAR", page_number=41,
    ))


# ---------------------------------------------------------------------------
# open_comment_periods (finding 1)
# ---------------------------------------------------------------------------

def test_open_comment_periods_ascending_single_call_truncation(monkeypatch):
    calls: list = []

    def responder(path, params):
        assert path == "documents"
        return {
            "data": [
                _doc("FDA-2026-N-0002-0001", "2050-02-22", "FDA"),
                _doc("FDA-2026-N-0001-0001", "2026-08-18", "FDA"),
                _doc("FDA-2026-N-0003-0001", "2026-09-16", "FDA"),
                _doc("FDA-2026-N-0004-0001", None, "FDA"),
            ],
            "meta": {"totalElements": 71},
        }

    _patch_get(monkeypatch, responder, calls)
    data = _payload(asyncio.run(_call("open_comment_periods", agency_ids=["FDA"])))

    assert len(calls) == 1, "should be one comma-joined call, not per-agency loops"
    params = calls[0]["params"]
    assert params["sort"] == "commentEndDate", "ascending: soonest deadlines first"
    assert params["page[size]"] == 25, "small default page keeps the result token-frugal"
    assert params["filter[agencyId]"] == "FDA"

    assert data["total_open"] == 71
    assert data["returned"] == 4
    assert "truncated" not in data, "a short page is the last page"
    dates = [d["comment_end_date_utc"] for d in data["documents"] if d["comment_end_date_utc"]]
    assert dates == sorted(dates), "documents must be sorted soonest-closing first"
    assert data["documents"][0]["comment_end_date_utc"] == "2026-08-18"
    assert data["documents"][-1]["comment_end_date_utc"] is None, "undated kept, listed last"
    assert "undated_note" in data


def test_open_comment_periods_pages_with_next_page_metadata(monkeypatch):
    calls: list = []

    def responder(path, params):
        size, page = params["page[size]"], params["page[number]"]
        start = (page - 1) * size
        return {
            "data": [_doc(f"FAR-2026-{start + i:04d}-0001", f"2026-10-{1 + (start + i) % 28:02d}", "FAR")
                     for i in range(max(0, min(size, 70 - start)))],
            "meta": {"totalElements": 70},
        }

    _patch_get(monkeypatch, responder, calls)
    first = _payload(asyncio.run(_call("open_comment_periods")))
    assert (first["returned"], first["page_number"], first["page_size"]) == (25, 1, 25)
    assert first["truncated"] is True and first["next_page_number"] == 2
    assert "documents 1-25 of 70" in first["truncated_note"]
    assert all(doc["comment_deadline_verification"]["controlling_deadline_established"] is False
               for doc in first["documents"])
    assert "page_number=2" in first["truncated_note"]
    last = _payload(asyncio.run(_call("open_comment_periods", page_size=50, page_number=2)))
    assert calls[-1]["params"]["page[size]"] == 50 and calls[-1]["params"]["page[number]"] == 2
    assert last["returned"] == 20 and "truncated" not in last and "next_page_number" not in last


def test_last_reachable_page_still_reports_truncation(monkeypatch):
    _patch_get(monkeypatch, _paged_responder(5000))
    data = _payload(asyncio.run(_call(
        "far_case_history", docket_id="EPA-HQ-OAR-2009-0171", page_size=100, page_number=40)))
    assert data["returned"] == 100 and data["truncated"] is True
    assert "next_page_number" not in data and "narrow the search" in data["truncated_note"]


def test_open_comment_periods_page_size_is_bounded(monkeypatch):
    _patch_get(monkeypatch, lambda p, q: {"data": [], "meta": {"totalElements": 0}}, [])
    asyncio.run(_call_expect_error("open_comment_periods", "exceeds maximum of 100", page_size=101))


def test_open_comment_periods_default_agencies_comma_joined(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, lambda p, q: {"data": [], "meta": {"totalElements": 0}}, calls)
    data = _payload(asyncio.run(_call("open_comment_periods")))
    assert calls[0]["params"]["filter[agencyId]"] == "FAR,DARS,GSA,SBA,OFPP,DOD,NASA,VA"
    assert data["total_open"] == 0
    assert "truncated" not in data


# ---------------------------------------------------------------------------
# far_case_history pagination (finding 6)
# ---------------------------------------------------------------------------

def _paged_responder(total: int):
    def responder(path, params):
        if path.startswith("dockets/"):
            return {"data": {"attributes": {
                "title": "Big Docket", "dkAbstract": "A", "rin": "2060-AP86",
                "agencyId": "EPA",
            }}}
        page, size = params.get("page[number]", 1), params["page[size]"]
        start = (page - 1) * size
        count = max(0, min(size, total - start))
        return {
            "data": [
                _doc(f"EPA-HQ-OAR-2009-0171-{start + i:05d}", "2010-01-01", "EPA")
                for i in range(count)
            ],
            "meta": {"totalElements": total, "aggregations": {
                "documentType": [{"docCount": total - 2, "label": "Rule"},
                                 {"docCount": 2, "label": "Proposed Rule"}],
                "withinCommentPeriod": [{"docCount": 1, "label": "true"},
                                        {"docCount": total - 1, "label": "false"}],
            }},
        }

    return responder


def test_far_case_history_is_summary_first_with_one_page(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, _paged_responder(553), calls)
    data = _payload(asyncio.run(_call(
        "far_case_history", docket_id="EPA-HQ-OAR-2009-0171")))
    assert data["total_documents"] == 553
    assert data["documents_by_type"] == {"Rule": 551, "Proposed Rule": 2}
    assert data["open_for_comment"] == 1
    assert len(data["documents"]) == data["returned"] == 25
    assert data["truncated"] is True and data["next_page_number"] == 2
    assert [c["path"] for c in calls].count("documents") == 1, "one page, not the whole docket"


def test_far_case_history_pages_on_request(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, _paged_responder(553), calls)
    data = _payload(asyncio.run(_call(
        "far_case_history", docket_id="EPA-HQ-OAR-2009-0171", page_size=100, page_number=6)))
    assert calls[-1]["params"]["page[size]"] == 100 and calls[-1]["params"]["page[number]"] == 6
    assert data["returned"] == 53 and data["documents"][0]["document_id"].endswith("-00500")
    assert "truncated" not in data and "next_page_number" not in data


def test_far_case_history_small_docket_single_page(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, _paged_responder(12), calls)
    data = _payload(asyncio.run(_call("far_case_history", docket_id="FAR-2023-0008")))
    assert len(data["documents"]) == 12
    doc_calls = [c for c in calls if c["path"] == "documents"]
    assert len(doc_calls) == 1, "12 docs need one page, not four"


# ---------------------------------------------------------------------------
# Live confirmations
# ---------------------------------------------------------------------------

@live
def test_live_multi_agency_comma_filter():
    data = _payload(asyncio.run(_call(
        "search_documents", agency_id="FAR,GSA", page_size=25)))
    agencies = {
        (item.get("attributes") or {}).get("agencyId")
        for item in data.get("data", [])
    }
    assert agencies, "expected results for FAR,GSA"
    assert agencies <= {"FAR", "GSA"}


@live
def test_live_page_21_reachable():
    data = _payload(asyncio.run(_call(
        "search_documents", search_term="FAR", page_size=5, page_number=21)))
    assert data.get("data"), "page 21 should return real data (live API allows 40 pages)"


@live
def test_live_multi_field_sort_accepted_by_api():
    data = _payload(asyncio.run(_call(
        "search_comments", docket_id="FAR-2023-0008",
        sort="lastModifiedDate,documentId", page_size=5)))
    assert "data" in data


@live
def test_live_open_comment_periods_soonest_first():
    data = _payload(asyncio.run(_call("open_comment_periods", agency_ids=["FDA"])))
    dates = [d["comment_end_date_utc"] for d in data["documents"] if d["comment_end_date_utc"]]
    assert dates == sorted(dates)
    assert data["total_open"] >= data["returned"] - len(
        [d for d in data["documents"] if not d["comment_end_date_utc"]]
    )


# ===========================================================================
# Consolidated from test_silent_error_audit.py
# ===========================================================================

"""Regression tests for the 2026-12-14 silent-error audit (2.0.11)."""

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


def _call_s2(name: str, **arguments):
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
        _call_s2(tool, **kwargs)


def test_far_case_history_flags_missing_or_bool_comment_total(monkeypatch):
    for bad_total in (None, True, "12"):
        async def fake_get(path, params=None, _bad=bad_total):
            if path.startswith("dockets/"):
                return {"data": {"id": "FAR-2023-0008", "attributes": {"title": "Case"}}}
            if path == "documents":
                return {"data": [], "meta": {"totalElements": 0}}
            return {"data": [], "meta": {"totalElements": _bad}}

        monkeypatch.setattr(srv, "_get", fake_get)
        out = _call_s2("far_case_history", docket_id="FAR-2023-0008")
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
    out = _call_s2("far_case_history", docket_id="FAR-2023-0008")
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
        _call_s2("open_comment_periods", agency_ids=["FAR,GSA"])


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
    open_out = _call_s2("open_comment_periods", agency_ids=["FAR"])
    assert "url" not in open_out["documents"][0]

    hist_out = _call_s2("far_case_history", docket_id="FAR-2023-0008")
    assert "url" not in hist_out["documents"][0]


def test_html_to_text_li_spacing_and_eastern_deadline_310_iso():
    assert srv._html_to_text("one<li>two") == "one\ntwo"
    assert srv._html_to_text("<ul><li>one</li><li>two</li></ul>") == "one\n\ntwo"
    assert srv._eastern_deadline("2026-10-23T03:59:59+0000") == "Oct 22, 2026 11:59 PM ET"
    assert srv._eastern_deadline("2026-10-23T03:59:59.5Z") == "Oct 22, 2026 11:59 PM ET"


# ===========================================================================
# Consolidated from test_audit_fixes_20261214.py
# ===========================================================================

"""Regression tests for Regulations.gov audit fixes (REG-1, REG-3, REG-4, REG-5, REG-7)."""

import asyncio
import time
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from regulationsgov_mcp import server
from regulationsgov_mcp._pacing import government_limited_message, government_unavailable_message
from regulationsgov_mcp._response_cache import ResponseCache
from regulationsgov_mcp.http import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_reg1_systemic_lookup_error_recognizes_government_messages_and_subclasses():
    assert server._is_systemic_lookup_error(
        ToolError(government_limited_message("Regulations.gov"))
    ) is True
    assert server._is_systemic_lookup_error(
        ToolError(government_unavailable_message("Regulations.gov", "error 503"))
    ) is True
    assert server._is_systemic_lookup_error(server.RateLimitError("limited")) is True
    assert server._is_systemic_lookup_error(server.GovernmentApiError("down")) is True
    assert server._is_systemic_lookup_error(server.UserInputError("bad id")) is False


def test_reg1_add_organizations_short_circuits_on_actual_429_message(monkeypatch):
    calls = 0

    async def fake_get(path: str, params=None):
        nonlocal calls
        calls += 1
        raise server.RateLimitError(government_limited_message("Regulations.gov"))

    monkeypatch.setattr(server, "_get", fake_get)
    response = {
        "data": [{"id": f"FAR-2026-0001-000{i}", "attributes": {}} for i in range(1, 6)]
    }
    asyncio.run(server._add_organizations(response))
    assert calls == 1
    assert response["organization_lookup"]["lookups_failed"] == 5
    assert all(r["attributes"].get("organizationLookupFailed") is True for r in response["data"])


def test_reg3_html_to_text_no_redos_on_unclosed_li_and_preserves_breaks():
    payload = "<li" + (" " * 10000)
    t0 = time.monotonic()
    out = server._html_to_text(payload)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2, f"_html_to_text took {elapsed:.3f}s (ReDoS regression)"
    assert isinstance(out, str)

    html_sample = '<p>First</p><br/><li class="x">Item 1</li><div>Second</div>'
    plain = server._html_to_text(html_sample)
    assert "First" in plain and "Item 1" in plain and "Second" in plain
    assert "\n" in plain
    assert "<" not in plain


def test_reg4_add_organizations_enforces_wall_clock_budget(monkeypatch):
    clock = [100.0]
    calls = 0

    async def fake_get(path: str, params=None):
        nonlocal calls
        calls += 1
        clock[0] += 12.0  # 3 calls = 36s > 30s budget
        return {"data": {"attributes": {"organization": f"Org {calls}"}}}

    monkeypatch.setattr(server.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(server, "_ORG_LOOKUP_BUDGET_SECONDS", 30.0)
    monkeypatch.setattr(server, "_get", fake_get)

    response = {
        "data": [{"id": f"FAR-2026-0001-000{i}", "attributes": {}} for i in range(1, 7)]
    }
    asyncio.run(server._add_organizations(response))
    assert calls == 3
    assert response["organization_lookup"]["rows_with_organization"] == 3
    assert response["organization_lookup"]["lookups_failed"] == 3


def test_reg5_origin_entrypoint_uses_suppress_noisy_loggers_and_hourly_cap_guard(monkeypatch):
    # The Origin entry point was removed when the hosted server was retired (Dec 19, 2026).
    origin_path = REPO_ROOT / "deploy/origin/regulations_key.py"
    if origin_path.exists():
        origin_src = origin_path.read_text()
        assert "logging.disable" not in origin_src
        assert "_suppress_noisy_loggers()" in origin_src
        assert 'log_level="warning"' in origin_src

    # Guard against HOURLY_UPSTREAM_CAP <= 0 (must not raise IndexError).
    monkeypatch.setattr(server, "HOURLY_UPSTREAM_CAP", 0)
    monkeypatch.setattr(server, "_upstream_starts", server.collections.deque())
    server._reserve_hourly_upstream()  # first call allowed (cap clamped to 1)
    assert len(server._upstream_starts) == 1
    with pytest.raises(server.RateLimitError):
        server._reserve_hourly_upstream()  # second call rejected cleanly, no IndexError


def test_reg7_http_propagates_provider_retry_after_header_on_429(monkeypatch):
    monkeypatch.setenv("REGULATIONS_GOV_API_KEY", "test-key-1234567890")
    monkeypatch.setenv("FEDERAL_API_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setattr(server, "_cache", ResponseCache(enabled=False, max_bytes=1024, max_entry_bytes=1024))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "120"}, text="OVER_RATE_LIMIT")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_client", client)
    try:
        with TestClient(create_app()) as tc:
            resp = tc.post(
                "/mcp",
                headers={"host": "localhost:8080", "accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_docket_detail", "arguments": {"docket_id": "FAR-2023-0008"}},
                },
            )
            assert resp.status_code == 200
            assert resp.headers.get("x-1102tools-provider-retry-after") == "120"
            body = resp.json()
            assert body["result"]["isError"] is True
    finally:
        asyncio.run(client.aclose())
        server._client = None
