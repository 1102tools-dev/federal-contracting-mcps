"""Federal Register MCP: input validation, SDK 2.3 error recovery, and government error wording."""
from __future__ import annotations

# ===========================================================================
# Section: test_validation.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Regression tests for 0.2.0 hardening fixes.

These invoke tools through the MCPServer registry (mcp.call_tool) rather than
awaiting the decorated coroutines directly. That matters: the prior stress
tests awaited raw coroutines and bypassed the tool pipeline, missing whole
classes of bugs. The list_agencies pydantic crash slipped through the
raw-coroutine tests in 0.1.x.
"""


import asyncio
import os

import pytest

import federal_register_mcp.server as srv  # noqa: E402
from federal_register_mcp.server import mcp


LIVE = os.environ.get("FR_LIVE_TESTS") == "1"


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
    # mcp>=2.0 returns CallToolResult; mcp 1.x returned (content, structured).
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


# ---------------------------------------------------------------------------
# Date validation
# ---------------------------------------------------------------------------

def test_search_rejects_non_iso_date():
    asyncio.run(_call_expect_error(
        "search_documents", "YYYY-MM-DD", pub_date_gte="2026/01/01"
    ))


def test_search_rejects_datetime_string():
    asyncio.run(_call_expect_error(
        "search_documents", "YYYY-MM-DD", pub_date_gte="2026-01-01T00:00:00Z"
    ))


def test_search_rejects_bad_month():
    asyncio.run(_call_expect_error(
        "search_documents", "valid calendar date", pub_date_gte="2026-13-01"
    ))


def test_search_rejects_reversed_date_range():
    asyncio.run(_call_expect_error(
        "search_documents", "is after",
        pub_date_gte="2026-06-01", pub_date_lte="2026-01-01",
    ))


def test_search_rejects_reversed_comment_range():
    asyncio.run(_call_expect_error(
        "search_documents", "is after",
        comment_date_gte="2026-06-01", comment_date_lte="2026-01-01",
    ))


# ---------------------------------------------------------------------------
# Empty-list validation
# ---------------------------------------------------------------------------

def test_search_rejects_empty_agencies_list():
    asyncio.run(_call_expect_error(
        "search_documents", "silently ignored", agencies=[]
    ))


def test_search_rejects_empty_doc_types_list():
    asyncio.run(_call_expect_error(
        "search_documents", "silently ignored", doc_types=[]
    ))


def test_open_comment_periods_rejects_empty_agencies():
    asyncio.run(_call_expect_error(
        "open_comment_periods", "silently ignored", agencies=[]
    ))


# ---------------------------------------------------------------------------
# Clamp validation
# ---------------------------------------------------------------------------

def test_search_rejects_per_page_below_one():
    asyncio.run(_call_expect_error(
        "search_documents", "per_page", per_page=0
    ))


def test_search_rejects_per_page_above_cap():
    asyncio.run(_call_expect_error(
        "search_documents", "per_page", per_page=1001
    ))


def test_search_rejects_page_below_one():
    asyncio.run(_call_expect_error(
        "search_documents", "page", page=0
    ))


def test_public_inspection_rejects_limit_zero():
    asyncio.run(_call_expect_error(
        "get_public_inspection", "limit", limit=0
    ))


def test_public_inspection_rejects_limit_too_high():
    asyncio.run(_call_expect_error(
        "get_public_inspection", "limit", limit=501
    ))


def test_open_comment_periods_rejects_limit_too_high():
    asyncio.run(_call_expect_error(
        "open_comment_periods", "limit", limit=101
    ))


# ---------------------------------------------------------------------------
# get_document empty input
# ---------------------------------------------------------------------------

def test_get_document_rejects_empty_string():
    asyncio.run(_call_expect_error(
        "get_document", "cannot be empty", document_number=""
    ))


def test_get_documents_batch_rejects_empty_list():
    asyncio.run(_call_expect_error(
        "get_documents_batch", "cannot be empty", document_numbers=[]
    ))


def test_get_documents_batch_rejects_over_twenty():
    asyncio.run(_call_expect_error(
        "get_documents_batch", "Max 20",
        document_numbers=[f"2026-0{i:04d}" for i in range(21)],
    ))


def test_far_case_history_rejects_empty():
    asyncio.run(_call_expect_error(
        "far_case_history", "at least 3", docket_id=""
    ))


def test_far_case_history_rejects_single_char():
    asyncio.run(_call_expect_error(
        "far_case_history", "at least 3", docket_id="x"
    ))


def test_far_case_history_rejects_whitespace_padded_short():
    asyncio.run(_call_expect_error(
        "far_case_history", "at least 3", docket_id="  a  "
    ))


# ---------------------------------------------------------------------------
# P1 fixes: new in round 2 of 0.2.0
# ---------------------------------------------------------------------------

def test_get_documents_batch_rejects_empty_string_entries():
    asyncio.run(_call_expect_error(
        "get_documents_batch", "cannot be empty",
        document_numbers=["", "", ""],
    ))


def test_get_documents_batch_rejects_bogus_format_entry():
    asyncio.run(_call_expect_error(
        "get_documents_batch", "invalid format",
        document_numbers=["2026-07731", "../../admin"],
    ))


def test_get_documents_batch_rejects_whitespace_entries():
    asyncio.run(_call_expect_error(
        "get_documents_batch", "cannot be empty",
        document_numbers=["  ", "  "],
    ))


def test_search_rejects_10k_char_term():
    asyncio.run(_call_expect_error(
        "search_documents", "maximum length", term="a" * 10_000
    ))


def test_search_clamps_per_page_above_100():
    asyncio.run(_call_expect_error(
        "search_documents", "per_page", per_page=101
    ))


# ---------------------------------------------------------------------------
# P2 fixes: get_facet_counts gets same validators as search_documents
# ---------------------------------------------------------------------------

def test_facet_counts_requires_filter():
    asyncio.run(_call_expect_error(
        "get_facet_counts", "requires at least one filter", facet="agency"
    ))


def test_facet_counts_rejects_bad_date_format():
    asyncio.run(_call_expect_error(
        "get_facet_counts", "YYYY-MM-DD",
        facet="type", pub_date_gte="2026/01/01"
    ))


def test_facet_counts_rejects_empty_agencies():
    asyncio.run(_call_expect_error(
        "get_facet_counts", "silently ignored",
        facet="type", agencies=[]
    ))


def test_facet_counts_rejects_reversed_date_range():
    asyncio.run(_call_expect_error(
        "get_facet_counts", "is after",
        facet="type", pub_date_gte="2026-06-01", pub_date_lte="2026-01-01"
    ))


# ---------------------------------------------------------------------------
# P2 fixes: whitespace-only strings, long strings
# ---------------------------------------------------------------------------

def test_search_docket_id_long_string_rejected():
    asyncio.run(_call_expect_error(
        "search_documents", "maximum length",
        docket_id="A" * 500,
    ))


def test_search_regulation_id_number_long_string_rejected():
    asyncio.run(_call_expect_error(
        "search_documents", "maximum length",
        regulation_id_number="B" * 100,
    ))


def test_search_whitespace_term_normalized_to_none():
    """Whitespace-only term becomes None (no filter applied), not 'All Documents' match."""
    # Without filter, we need SOMETHING that won't hit the network. Use a bad page to raise.
    # Goal: confirm the whitespace term doesn't raise on its own (it gets stripped to None).
    asyncio.run(_call_expect_error(
        "search_documents", "per_page", term="   ", per_page=0
    ))


def test_search_whitespace_docket_normalized_to_none():
    asyncio.run(_call_expect_error(
        "search_documents", "per_page", docket_id="   ", per_page=0
    ))



# ---------------------------------------------------------------------------
# P3 fixes: polish
# ---------------------------------------------------------------------------

def test_search_rejects_pre_1994_date():
    asyncio.run(_call_expect_error(
        "search_documents", "predates",
        pub_date_gte="1800-01-01",
    ))


def test_get_document_rejects_hash_in_number():
    asyncio.run(_call_expect_error(
        "get_document", "invalid format", document_number="2026#07731"
    ))


def test_get_document_rejects_slash_in_number():
    asyncio.run(_call_expect_error(
        "get_document", "invalid format", document_number="2026/07731"
    ))


def test_get_document_rejects_spaces_in_number():
    asyncio.run(_call_expect_error(
        "get_document", "invalid format", document_number="2026 07731"
    ))


def test_get_document_accepts_valid_format(monkeypatch):
    """Sanity: well-formed number passes validation without hitting the live network."""
    seen = []

    async def fake_get(url):
        seen.append(url)
        return {"document_number": "9999-99999", "title": "Test"}

    monkeypatch.setattr(srv, "_get", fake_get)
    result = _payload(asyncio.run(_call("get_document", document_number="9999-99999")))
    assert result["document_number"] == "9999-99999"
    assert len(seen) == 1 and seen[0].endswith("/documents/9999-99999.json")


def test_get_document_accepts_correction_prefix(monkeypatch):
    seen = []

    async def fake_get(url):
        seen.append(url)
        return {"document_number": "C1-2026-01234", "title": "Correction"}

    monkeypatch.setattr(srv, "_get", fake_get)
    result = _payload(asyncio.run(_call("get_document", document_number="C1-2026-01234")))
    assert result["document_number"] == "C1-2026-01234"
    assert len(seen) == 1 and seen[0].endswith("/documents/C1-2026-01234.json")


def test_user_agent_version_matches():
    from federal_register_mcp.constants import USER_AGENT
    # Derived from package metadata so it cannot silently drift.
    from importlib.metadata import version as _pkg_version
    _expected = _pkg_version("federal-register-mcp")
    assert USER_AGENT.endswith(f"/{_expected}"), (
        f"USER_AGENT {USER_AGENT!r} does not match packaged version {_expected!r}"
    )


def test_clean_error_body_strips_html():
    from federal_register_mcp.server import _clean_error_body
    html = '<!DOCTYPE html><html><head><title>404 Not Found</title></head><body><h1>Not Found</h1></body></html>'
    result = _clean_error_body(html)
    assert "<" not in result, f"HTML leaked: {result}"
    assert "404 Not Found" in result or "Not Found" in result


def test_clean_error_body_passthrough_non_html():
    from federal_register_mcp.server import _clean_error_body
    assert _clean_error_body('{"error":"nope"}') == '{"error":"nope"}'


def test_list_agencies_whitespace_query_normalized():
    """Empty-string and whitespace-only queries should both normalize to None (no filter).

    In 0.1.x, query='   ' returned 0 results (substring matching whitespace)
    while query='' returned all 470. After the fix they behave the same.
    """
    # No network, just confirm the normalizer returns None
    from federal_register_mcp.server import _strip_or_none
    assert _strip_or_none("") is None
    assert _strip_or_none("   ") is None
    assert _strip_or_none(None) is None
    assert _strip_or_none("defense") == "defense"
    assert _strip_or_none("  defense  ") == "defense"


# ---------------------------------------------------------------------------
# Live tests (opt-in via FR_LIVE_TESTS=1)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not LIVE, reason="Set FR_LIVE_TESTS=1 to run live API calls")
def test_list_agencies_live_returns_dict_not_list():
    """Regression: in 0.1.x the tool returned a raw list which crashed pydantic."""
    result = asyncio.run(_call("list_agencies"))
    payload = _payload(result)
    assert isinstance(payload, dict), f"expected dict, got {type(payload).__name__}"
    assert "agencies" in payload
    assert "total_agencies" in payload
    assert isinstance(payload["agencies"], list)


@pytest.mark.skipif(not LIVE, reason="Set FR_LIVE_TESTS=1 to run live API calls")
def test_list_agencies_live_slim_by_default():
    result = asyncio.run(_call("list_agencies"))
    payload = _payload(result)
    agencies = payload["agencies"]
    assert agencies, "expected non-empty list"
    sample = agencies[0]
    assert "description" not in sample, "slim mode should strip description"
    assert "slug" in sample


@pytest.mark.skipif(not LIVE, reason="Set FR_LIVE_TESTS=1 to run live API calls")
def test_list_agencies_live_query_filter():
    result = asyncio.run(_call("list_agencies", query="defense"))
    payload = _payload(result)
    assert payload["returned"] > 0
    assert payload["returned"] < payload["total_agencies"]


# ---------------------------------------------------------------------------
# 0.2.1: extra='forbid' applied to every tool
# ---------------------------------------------------------------------------

def test_unknown_param_rejected():
    """Typo'd param names must raise, not silently drop."""
    async def _run():
        try:
            await mcp.call_tool(
                "search_documents", {"term": "acquisition", "bogus_typo": "x"}
            )
        except Exception as e:
            assert "extra inputs are not permitted" in str(e).lower()
            return
        raise AssertionError("expected extra-param rejection")
    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 0.2.2: live-audit fixes (rounds 1-4)
# ---------------------------------------------------------------------------

def test_search_documents_no_filters_rejected():
    """P1: unfiltered search used to return 10,000 "most recent" FR docs."""
    asyncio.run(_call_expect_error(
        "search_documents", "at least one filter",
    ))


def test_search_documents_empty_term_alone_rejected():
    """Empty string via term shouldn't be silently accepted as no filter."""
    asyncio.run(_call_expect_error(
        "search_documents", "at least one filter",
        term="",
    ))


def test_search_documents_whitespace_term_alone_rejected():
    asyncio.run(_call_expect_error(
        "search_documents", "at least one filter",
        term="   ",
    ))


def test_search_documents_null_byte_in_term_rejected():
    asyncio.run(_call_expect_error(
        "search_documents", "control characters",
        term="x\x00y",
    ))


def test_search_documents_newline_in_term_rejected():
    asyncio.run(_call_expect_error(
        "search_documents", "control characters",
        term="x\ny",
    ))


def test_search_documents_tab_in_term_rejected():
    asyncio.run(_call_expect_error(
        "search_documents", "control characters",
        term="x\ty",
    ))


def test_search_documents_cr_in_term_rejected():
    asyncio.run(_call_expect_error(
        "search_documents", "control characters",
        term="x\ry",
    ))


def test_search_documents_all_empty_agencies_rejected():
    """P1: agencies=[''] used to return 10,000 default results."""
    asyncio.run(_call_expect_error(
        "search_documents", "contains only empty",
        agencies=[""],
    ))


def test_search_documents_whitespace_agencies_rejected():
    asyncio.run(_call_expect_error(
        "search_documents", "contains only empty",
        agencies=["   ", ""],
    ))


def test_search_documents_null_byte_in_docket_id_rejected():
    asyncio.run(_call_expect_error(
        "search_documents", "control characters",
        docket_id="x\x00y",
    ))


def test_search_documents_null_byte_in_rin_rejected():
    asyncio.run(_call_expect_error(
        "search_documents", "control characters",
        regulation_id_number="x\x00y",
    ))


def test_get_public_inspection_null_byte_in_keyword_filter():
    asyncio.run(_call_expect_error(
        "get_public_inspection", "control characters",
        keyword_filter="x\x00y",
    ))


def test_get_public_inspection_null_byte_in_agency_filter():
    asyncio.run(_call_expect_error(
        "get_public_inspection", "control characters",
        agency_filter="x\x00y",
    ))


def test_get_facet_counts_null_byte_in_term():
    asyncio.run(_call_expect_error(
        "get_facet_counts", "control characters",
        facet="type", term="x\x00y",
    ))


def test_get_facet_counts_empty_agencies_rejected():
    asyncio.run(_call_expect_error(
        "get_facet_counts", "contains only empty",
        facet="type", agencies=[""],
    ))


# --- Response shape guard ---

UNREADABLE = (
    "The government's Federal Register API isn't responding right now (sent an "
    "unreadable response). This is on the government's side; try again in a few minutes."
)

def test_ensure_json_container_rejects_none():
    class FakeResp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return None
        @property
        def content(self): return __import__('json').dumps(self.json()).encode()
        @property
        def text(self): return ""
    class FakeClient:
        is_closed = False
        async def get(self, url, **kw): return FakeResp()
    srv._client = FakeClient()
    try:
        asyncio.run(srv.search_documents(term="test"))
    except RuntimeError as e:
        assert str(e) == UNREADABLE and isinstance(e, srv.GovernmentApiError)
        return
    raise AssertionError("expected RuntimeError")


def test_ensure_json_container_rejects_int():
    class FakeResp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return 42
        @property
        def content(self): return __import__('json').dumps(self.json()).encode()
        @property
        def text(self): return "42"
    class FakeClient:
        is_closed = False
        async def get(self, url, **kw): return FakeResp()
    srv._client = FakeClient()
    try:
        asyncio.run(srv.search_documents(term="test"))
    except RuntimeError as e:
        assert str(e) == UNREADABLE and isinstance(e, srv.GovernmentApiError)
        return
    raise AssertionError("expected RuntimeError")


def test_ensure_json_container_accepts_list():
    """/agencies.json returns a list. Shape guard must allow it."""
    class FakeResp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return [{"id": 1, "name": "A", "slug": "a"}]
        @property
        def content(self): return __import__('json').dumps(self.json()).encode()
        @property
        def text(self): return "[]"
    class FakeClient:
        is_closed = False
        async def get(self, url, **kw): return FakeResp()
    srv._client = FakeClient()
    r = asyncio.run(srv.list_agencies())
    assert r.get("total_agencies") == 1


def test_ensure_json_container_rejects_string():
    class FakeResp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return "oops"
        @property
        def content(self): return __import__('json').dumps(self.json()).encode()
        @property
        def text(self): return "oops"
    class FakeClient:
        is_closed = False
        async def get(self, url, **kw): return FakeResp()
    srv._client = FakeClient()
    try:
        asyncio.run(srv.search_documents(term="test"))
    except RuntimeError as e:
        assert str(e) == UNREADABLE and isinstance(e, srv.GovernmentApiError)
        return
    raise AssertionError("expected RuntimeError")


def test_user_agent_matches_version():
    from federal_register_mcp.constants import USER_AGENT
    # Derived from package metadata so it cannot silently drift.
    from importlib.metadata import version as _pkg_version
    _expected = _pkg_version("federal-register-mcp")
    assert USER_AGENT.endswith(f"/{_expected}"), (
        f"USER_AGENT {USER_AGENT!r} does not match packaged version {_expected!r}"
    )


def test_polish_date_strip_facet_error_list_agencies_and_far_case_note(monkeypatch):
    # 1. _validate_date trims surrounding whitespace
    assert srv._validate_date("  2026-01-15  ", "pub_date_gte") == "2026-01-15"

    # 2. get_facet_counts error mentions presidential_document_type
    asyncio.run(_call_expect_error(
        "get_facet_counts", "presidential_document_type", facet="type"
    ))

    # 3. list_agencies rejects control chars and overly long query
    asyncio.run(_call_expect_error(
        "list_agencies", "control characters", query="defense\x00dept"
    ))
    asyncio.run(_call_expect_error(
        "list_agencies", "maximum length", query="a" * 201
    ))

    # 4. far_case_history includes guidance note when truncated=True
    async def fake_search(**_kwargs):
        return {"count": 150, "results": [{"document_number": "2026-00001", "publication_date": "2026-01-01"}]}

    monkeypatch.setattr(srv, "search_documents", fake_search)
    res = asyncio.run(srv.far_case_history("FAR Case 2023-008"))
    assert res["truncated"] is True
    assert "note" in res and "100-document cap" in res["note"]


# ---- LIVE tests ----


def _payload(result):
    # mcp>=2.0 returns CallToolResult; mcp 1.x returned (content, structured).
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


@pytest.mark.skipif(not LIVE, reason="requires FR_LIVE_TESTS=1")
def test_live_search_with_term_returns_data():
    r = asyncio.run(_call("search_documents", term="cybersecurity", per_page=5))
    data = _payload(r)
    assert (data.get("count") or 0) > 0
    assert len(data.get("results", [])) > 0


@pytest.mark.skipif(not LIVE, reason="requires FR_LIVE_TESTS=1")
def test_live_search_compound_filter_narrows():
    r = asyncio.run(_call(
        "search_documents",
        term="cybersecurity",
        agencies=["defense-department"],
        doc_types=["RULE"],
        pub_date_gte="2024-01-01", pub_date_lte="2024-12-31",
        per_page=3,
    ))
    data = _payload(r)
    # Compound filter should return <1000 vs unfiltered 10,000
    assert (data.get("count") or 0) < 1000


@pytest.mark.skipif(not LIVE, reason="requires FR_LIVE_TESTS=1")
def test_live_get_document_real():
    """Two calls on one event loop so the shared httpx client stays valid."""
    async def _run():
        r1 = await _call("search_documents", term="cybersecurity", per_page=1)
        doc_num = _payload(r1)["results"][0]["document_number"]
        r2 = await _call("get_document", document_number=doc_num)
        return doc_num, _payload(r2)
    doc_num, data = asyncio.run(_run())
    assert data.get("document_number") == doc_num


@pytest.mark.skipif(not LIVE, reason="requires FR_LIVE_TESTS=1")
def test_live_list_agencies_returns_many():
    r = asyncio.run(_call("list_agencies"))
    data = _payload(r)
    # There are ~470 FR agencies
    assert data.get("total_agencies", 0) > 100


@pytest.mark.skipif(not LIVE, reason="requires FR_LIVE_TESTS=1")
def test_live_facet_counts():
    r = asyncio.run(_call("get_facet_counts", facet="type", term="cybersecurity"))
    data = _payload(r)
    # Facet response has type codes as top-level keys
    assert isinstance(data, dict) and len(data) > 0


@pytest.mark.skipif(not LIVE, reason="requires FR_LIVE_TESTS=1")
def test_live_public_inspection():
    r = asyncio.run(_call("get_public_inspection", limit=5))
    data = _payload(r)
    assert "total_pi_documents" in data


@pytest.mark.skipif(not LIVE, reason="requires FR_LIVE_TESTS=1")
def test_live_far_case_history():
    r = asyncio.run(_call("far_case_history", docket_id="FAR-2023-0008"))
    data = _payload(r)
    assert data.get("total_documents", 0) > 0


@pytest.mark.skipif(not LIVE, reason="requires FR_LIVE_TESTS=1")
def test_live_date_range_works():
    r = asyncio.run(_call(
        "search_documents",
        pub_date_gte="2024-06-01", pub_date_lte="2024-06-30",
        term="rule", per_page=3,
    ))
    data = _payload(r)
    assert isinstance(data.get("results"), list)


@pytest.mark.skipif(not LIVE, reason="requires FR_LIVE_TESTS=1")
def test_live_concurrent_searches():
    async def _run():
        return await asyncio.gather(*[
            _call("search_documents", term=t, per_page=3)
            for t in ("cyber", "grant", "contract", "rule", "notice")
        ])
    rs = asyncio.run(_run())
    assert all(_payload(r).get("results") is not None for r in rs)


@pytest.mark.skipif(not LIVE, reason="requires FR_LIVE_TESTS=1")
def test_live_boolean_filter_significant():
    r = asyncio.run(_call(
        "search_documents", term="cyber", significant=True, per_page=3,
    ))
    data = _payload(r)
    # significant=True should still return some results
    assert isinstance(data.get("results"), list)


# ===========================================================================
# Section: test_sdk23_guidance.py
# ===========================================================================

"""Ordinary corrective guidance stays visible; unrelated faults stay unexpected."""
import asyncio
import copy
import json
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError
import mcp.server.mcpserver.exceptions as sdk_errors
import federal_register_mcp.server as srv
from .test_workflows_and_deadlines import _call, _payload, _qs

FIXTURE = json.loads((Path(__file__).parent / "fixtures/sdk23_recovery_published15.json").read_text())

@pytest.mark.parametrize("bad,hint,recovery_index", [
    ({"cfr_part": "52", "pub_date_gte": "2026-01-01", "per_page": 5}, "requires cfr_title", 0),
    ({"cfr_title": 48, "cfr_part": "52.212-4", "term": "commercial", "per_page": 5}, "pass the part ('52')", 1),
    ({"agencies": ["federal-motor-carrier-safety-administration"], "pub_date_gte": "2024-01-01", "page": 51, "per_page": 5}, "50-page limit", 2),
])
def test_visible_guidance_then_valid_recovery(monkeypatch, bad, hint, recovery_index):
    seen = []
    recovery = FIXTURE[recovery_index]
    async def source(url):
        seen.append(url)
        return copy.deepcopy(recovery["response"])
    monkeypatch.setattr(srv, "_get", source)
    with pytest.raises(ToolError) as failure:
        asyncio.run(_call("search_documents", **bad))
    assert hint in str(failure.value)
    assert type(failure.value) is ToolError
    assert seen == []
    data = _payload(asyncio.run(_call("search_documents", **recovery["arguments"])))
    assert data["count"] == recovery["response"]["count"] > 0
    assert [x["document_number"] for x in data["results"]] == [x["document_number"] for x in recovery["response"]["results"]]
    assert len(seen) == 1
    wire = _qs(seen[0])
    if recovery_index < 2:
        assert wire["conditions[cfr][title]"] == ["48"]
        assert wire["conditions[cfr][part]"] == ["52"]
    else:
        assert wire["conditions[publication_date][gte]"] == ["2026-10-01"]
        assert wire["conditions[publication_date][lte]"] == ["2026-10-10"]
        assert wire["per_page"] == ["100"]


def test_direct_validator_keeps_valueerror_compatibility():
    with pytest.raises(ValueError, match="requires cfr_title"):
        srv._validate_cfr(None, "52")


@pytest.mark.parametrize("fault", [ValueError("untrusted parser detail"), RuntimeError("untrusted source detail")])
def test_unknown_source_fault_not_anticipated(monkeypatch, fault):
    async def source(url):
        raise fault
    monkeypatch.setattr(srv, "_get", source)
    with pytest.raises(ToolError) as failure:
        asyncio.run(_call("search_documents", term="commercial"))
    assert failure.value.__cause__ is fault
    # SDK2.0 predates crash masking; keep its existing behavior, and enforce
    # the SDK2.3 client contract wherever UnexpectedToolError is available.
    if hasattr(sdk_errors, "UnexpectedToolError"):
        assert type(failure.value) is sdk_errors.UnexpectedToolError
        assert str(failure.value) == "Error executing tool search_documents"
        assert "untrusted" not in str(failure.value)


# ===========================================================================
# Section: test_government_errors_1027.py
# ===========================================================================

"""Government-side failures reach the client as plain, visible messages.

Every case goes through the real paced request path (_fetch/_get) with a fake
HTTP client, so no network is used and the exact wording is pinned.
"""
import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import federal_register_mcp.server as srv

RAW = "RAW-UPSTREAM-DETAIL-123"


def _down(reason):
    return (
        f"The government's Federal Register API isn't responding right now ({reason}). "
        "This is on the government's side; try again in a few minutes."
    )


def _limited(wait):
    return (
        "The government's Federal Register API is limiting requests right now. "
        f"This is on the government's side. {wait}"
    )


class _Client:
    is_closed = False

    def __init__(self, outcome):
        self.outcome = outcome

    async def get(self, url, **kwargs):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        status, body, headers = self.outcome
        request = httpx.Request("GET", url)
        return httpx.Response(status, content=body, headers=headers, request=request)


def _run(monkeypatch, outcome, tool="search_documents", args=None):
    monkeypatch.setattr(srv, "_get_client", lambda: _Client(outcome))
    args = args if args is not None else {"term": "commercial"}
    with pytest.raises(ToolError) as caught:
        asyncio.run(srv.mcp.call_tool(tool, args))
    error = caught.value
    gov = error
    while gov is not None and not isinstance(gov, srv.GovernmentApiError):
        gov = gov.__cause__
    assert isinstance(gov, ToolError), repr(error)
    assert str(gov) in str(error)  # visible, not the SDK's hidden wrapper
    assert RAW not in str(error)
    return str(gov)


def test_timeout(monkeypatch):
    assert _run(monkeypatch, httpx.ReadTimeout(RAW)) == _down("timed out")


def test_connect_failure(monkeypatch):
    assert _run(monkeypatch, httpx.ConnectError(RAW)) == _down("could not connect")


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_error(monkeypatch, status):
    msg = _run(monkeypatch, (status, f'{{"errors":"{RAW}"}}'.encode(), {}))
    assert msg == _down(f"error {status}")


@pytest.mark.parametrize("body", [
    b"<!doctype html><html><title>" + RAW.encode() + b"</title></html>",
    b"",
    b"null",
    b'"' + RAW.encode() + b'"',
    b"\xff\xfe" + RAW.encode(),
])
def test_garbage_200(monkeypatch, body):
    assert _run(monkeypatch, (200, body, {})) == _down("sent an unreadable response")


def test_garbage_200_document(monkeypatch):
    msg = _run(monkeypatch, (200, b"<html>" + RAW.encode() + b"</html>", {}),
               "get_document", {"document_number": "2026-03065"})
    assert msg == _down("sent an unreadable response")


def test_rate_limited_with_retry_after(monkeypatch):
    msg = _run(monkeypatch, (429, RAW.encode(), {"Retry-After": "120"}))
    assert msg == _limited("Try again in about 2 minutes.")


def test_rate_limited_without_retry_after(monkeypatch):
    msg = _run(monkeypatch, (429, RAW.encode(), {}))
    assert msg == _limited("Wait a few minutes before trying again.")
    assert "delay" not in msg.lower()


def test_client_404_keeps_request_guidance(monkeypatch):
    """A 404 describes the request, not an outage: it stays visible through ToolError."""
    monkeypatch.setattr(srv, "_get_client", lambda: _Client((404, b"not here", {})))
    with pytest.raises(ToolError) as caught:
        asyncio.run(srv.mcp.call_tool("get_document", {"document_number": "2026-03065"}))
    error = caught.value
    assert type(error) is ToolError
    assert "HTTP 404" in str(error)
    cause = error.__cause__
    assert isinstance(cause, srv.UpstreamValidationError) and str(cause).startswith("HTTP 404")


def test_client_400_keeps_request_guidance(monkeypatch):
    """A 400 describes a bad request and keeps actionable guidance visible."""
    monkeypatch.setattr(srv, "_get_client", lambda: _Client((400, b"bad syntax", {})))
    with pytest.raises(ToolError) as caught:
        asyncio.run(srv.mcp.call_tool("search_documents", {"term": "commercial"}))
    error = caught.value
    assert type(error) is ToolError
    assert "HTTP 400: Bad request" in str(error)
    assert isinstance(error.__cause__, srv.UpstreamValidationError)
