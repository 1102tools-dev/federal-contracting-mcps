"""eCFR MCP: input validation, forgiving dates/alternates, SDK error recovery, and government error wording."""
from __future__ import annotations

# ===========================================================================
# Section: test_validation.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Validation tests for ecfr-mcp.

All tests route through mcp.call_tool to cover pydantic schema + handler
logic. The older stress_test*.py files call tools as raw coroutines and
bypass pydantic; they're kept for backward compat but not run by CI.

Tests split into:
- offline: input validation, response-shape fuzzing via mocked _get_json/_get_xml
- live: real eCFR API calls (skipped unless MCP_LIVE_TESTS=1)
"""

import asyncio
import json
import os
import pytest

import ecfr_mcp.server as srv
from ecfr_mcp.server import mcp

# Both spellings accepted since 1.0.2: testing.md documented ECFR_LIVE_TESTS
# for two releases while the gate only read MCP_LIVE_TESTS, silently running
# zero live tests for anyone who followed the doc.
LIVE = os.environ.get("MCP_LIVE_TESTS") == "1" or os.environ.get("ECFR_LIVE_TESTS") == "1"


@pytest.fixture(autouse=True)
def _reset_client():
    """Reset the shared httpx client before every test.

    pytest creates a fresh event loop per test via asyncio.run. Reusing a
    stale AsyncClient across loops raises 'Event loop is closed'.
    """
    srv._client = None
    yield
    srv._client = None


async def _call(name: str, **kwargs):
    return await mcp.call_tool(name, kwargs)


async def _call_expect_error(name: str, match: str, **kwargs):
    try:
        await mcp.call_tool(name, kwargs)
    except Exception as e:
        assert match.lower() in str(e).lower(), f"expected {match!r}, got: {e}"
        return
    raise AssertionError(f"expected error matching {match!r}, call succeeded")


def _payload(result):
    # mcp>=2.0 returns CallToolResult; mcp 1.x returned (content, structured).
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


# ---------------------------------------------------------------------------
# Input validation (offline, uses pydantic + handler validators)
# ---------------------------------------------------------------------------

def test_search_rejects_empty_query():
    asyncio.run(_call_expect_error("search_cfr", "empty", query=""))


def test_search_rejects_whitespace_query():
    asyncio.run(_call_expect_error("search_cfr", "empty", query="   "))


def test_search_rejects_null_byte_query():
    asyncio.run(_call_expect_error("search_cfr", "null byte", query="x\x00y"))


def test_search_rejects_query_over_500_chars():
    asyncio.run(_call_expect_error(
        "search_cfr", "exceeds maximum length", query="a" * 600
    ))


def test_search_rejects_per_page_zero():
    asyncio.run(_call_expect_error("search_cfr", "must be >= 1", query="x", per_page=0))


def test_search_rejects_per_page_negative():
    asyncio.run(_call_expect_error("search_cfr", "must be >= 1", query="x", per_page=-5))


def test_search_rejects_per_page_over_max():
    asyncio.run(_call_expect_error("search_cfr", "exceeds maximum", query="x", per_page=99999))


def test_search_rejects_page_zero():
    asyncio.run(_call_expect_error("search_cfr", "must be >= 1", query="x", page=0))


def test_search_rejects_page_negative():
    asyncio.run(_call_expect_error("search_cfr", "must be >= 1", query="x", page=-1))


def test_search_rejects_bad_title():
    asyncio.run(_call_expect_error("search_cfr", "between 1 and 50", query="x", title=999))


def test_search_rejects_bad_date():
    asyncio.run(_call_expect_error(
        "search_cfr", "YYYY-MM-DD", query="x", last_modified_after="not-a-date"
    ))


def test_search_rejects_date_current_keyword():
    asyncio.run(_call_expect_error(
        "search_cfr", "not accepted", query="x", last_modified_after="current"
    ))


def test_get_cfr_content_requires_filter():
    asyncio.run(_call_expect_error(
        "get_cfr_content", "at least one of", title_number=48
    ))


def test_get_cfr_content_rejects_empty_date():
    asyncio.run(_call_expect_error(
        "get_cfr_content", "cannot be empty", title_number=48, date="", section="15.305"
    ))


def test_get_cfr_content_rejects_bad_date_format():
    asyncio.run(_call_expect_error(
        "get_cfr_content", "YYYY-MM-DD",
        title_number=48, date="2026/04/16", section="15.305",
    ))


def test_get_cfr_content_rejects_iso_date():
    asyncio.run(_call_expect_error(
        "get_cfr_content", "YYYY-MM-DD",
        title_number=48, date="2026-04-16T00:00:00Z", section="15.305",
    ))


def test_get_cfr_content_rejects_date_current():
    asyncio.run(_call_expect_error(
        "get_cfr_content", "not accepted",
        title_number=48, date="current", section="15.305",
    ))


def test_get_cfr_content_rejects_invalid_calendar_date():
    asyncio.run(_call_expect_error(
        "get_cfr_content", "isn't a real calendar date",
        title_number=48, date="2026-02-30", section="15.305",
    ))


def test_get_cfr_content_rejects_title_out_of_range():
    asyncio.run(_call_expect_error(
        "get_cfr_content", "between 1 and 50",
        title_number=999, section="15.305",
    ))


def test_get_cfr_content_rejects_negative_title():
    asyncio.run(_call_expect_error(
        "get_cfr_content", "between 1 and 50",
        title_number=-1, section="15.305",
    ))


def test_get_cfr_content_rejects_bad_chapter_for_title_48():
    asyncio.run(_call_expect_error(
        "get_cfr_content", "not a valid title 48 chapter",
        title_number=48, chapter="27",
    ))


def test_get_cfr_content_normalizes_far_prefix():
    # Local test: coerce path runs before any network call if chapter is default.
    # Can't actually fire without mocking. Just verify prefix stripper alone.
    from ecfr_mcp.server import _coerce_cfr_str
    assert _coerce_cfr_str("FAR 15.305", field="s", strip_prefixes=True) == "15.305"
    assert _coerce_cfr_str("48 CFR 15.305", field="s", strip_prefixes=True) == "15.305"
    assert _coerce_cfr_str("DFARS 252.204-7012", field="s", strip_prefixes=True) == "252.204-7012"
    assert _coerce_cfr_str(" 15.305 ", field="s", strip_prefixes=True) == "15.305"


def test_coerce_cfr_str_rejects_null_byte():
    from ecfr_mcp.server import _coerce_cfr_str
    with pytest.raises(ValueError, match="null byte"):
        _coerce_cfr_str("15.305\x00", field="s")


def test_coerce_cfr_str_rejects_newline():
    from ecfr_mcp.server import _coerce_cfr_str
    with pytest.raises(ValueError, match="newline"):
        _coerce_cfr_str("15.305\n", field="s")


def test_coerce_cfr_str_accepts_int():
    from ecfr_mcp.server import _coerce_cfr_str
    assert _coerce_cfr_str(15, field="part") == "15"


def test_coerce_cfr_str_rejects_bool():
    from ecfr_mcp.server import _coerce_cfr_str
    with pytest.raises(ValueError, match="not bool"):
        _coerce_cfr_str(True, field="part")


def test_coerce_cfr_str_rejects_list():
    from ecfr_mcp.server import _coerce_cfr_str
    with pytest.raises(ValueError, match="string or integer"):
        _coerce_cfr_str(["1"], field="part")


def test_coerce_cfr_str_length_limit():
    from ecfr_mcp.server import _coerce_cfr_str
    with pytest.raises(ValueError, match="exceeds maximum"):
        _coerce_cfr_str("x" * 1000, field="section")


def test_lookup_far_clause_rejects_empty():
    asyncio.run(_call_expect_error("lookup_far_clause", "required", section_id=""))


def test_lookup_far_clause_rejects_whitespace():
    asyncio.run(_call_expect_error("lookup_far_clause", "required", section_id="   "))


def test_compare_versions_rejects_identical_dates():
    asyncio.run(_call_expect_error(
        "compare_versions", "identical",
        section_id="15.305", date_before="2024-01-01", date_after="2024-01-01",
    ))


def test_compare_versions_rejects_swapped_dates():
    asyncio.run(_call_expect_error(
        "compare_versions", "must be earlier",
        section_id="15.305", date_before="2025-01-01", date_after="2024-01-01",
    ))


def test_compare_versions_rejects_bad_date_before():
    asyncio.run(_call_expect_error(
        "compare_versions", "YYYY-MM-DD",
        section_id="15.305", date_before="bogus", date_after="2025-01-01",
    ))


def test_compare_versions_rejects_empty_section():
    asyncio.run(_call_expect_error(
        "compare_versions", "required",
        section_id="", date_before="2024-01-01", date_after="2025-01-01",
    ))


def test_find_far_definition_rejects_empty():
    asyncio.run(_call_expect_error("find_far_definition", "empty", term=""))


def test_find_far_definition_rejects_short_term():
    asyncio.run(_call_expect_error("find_far_definition", "at least 3", term="a"))


def test_find_far_definition_rejects_2_char_term():
    asyncio.run(_call_expect_error("find_far_definition", "at least 3", term="ab"))


def test_find_far_definition_rejects_bad_max_matches():
    asyncio.run(_call_expect_error(
        "find_far_definition", "must be >= 1", term="offer", max_matches=0
    ))


def test_find_recent_changes_rejects_bad_date():
    asyncio.run(_call_expect_error(
        "find_recent_changes", "YYYY-MM-DD", since_date="20260101"
    ))


def test_find_recent_changes_rejects_empty_date():
    asyncio.run(_call_expect_error(
        "find_recent_changes", "cannot be empty", since_date=""
    ))


def test_list_sections_in_part_rejects_empty_part():
    asyncio.run(_call_expect_error("list_sections_in_part", "required", part_number=""))


def test_get_corrections_rejects_bad_title():
    asyncio.run(_call_expect_error(
        "get_corrections", "between 1 and 50", title_number=999
    ))


def test_get_corrections_rejects_bad_limit():
    asyncio.run(_call_expect_error(
        "get_corrections", "must be >= 1", title_number=48, limit=0
    ))


def test_get_corrections_rejects_limit_over_max():
    asyncio.run(_call_expect_error(
        "get_corrections", "exceeds maximum", title_number=48, limit=5000
    ))


def test_version_history_requires_filter():
    asyncio.run(_call_expect_error(
        "get_version_history", "at least one of", title_number=48
    ))


def test_get_latest_date_rejects_bad_title():
    asyncio.run(_call_expect_error("get_latest_date", "between 1 and 50", title_number=0))


def test_get_latest_date_rejects_negative_title():
    asyncio.run(_call_expect_error("get_latest_date", "between 1 and 50", title_number=-5))


# ---------------------------------------------------------------------------
# Response-shape defense (offline, mock _get_json / _get_xml)
# ---------------------------------------------------------------------------

def _with_mock_json(response):
    """Context-manager-ish: swap _get_json, yield, restore."""
    orig = srv._get_json
    async def fake(path, params=None, timeout=15):
        return response
    srv._get_json = fake
    return orig


def _restore_json(orig):
    srv._get_json = orig


def test_resolve_date_handles_none_response():
    orig = _with_mock_json(None)
    try:
        with pytest.raises(ValueError, match="not found"):
            asyncio.run(srv._resolve_date(48))
    finally:
        _restore_json(orig)


def test_resolve_date_handles_empty_titles():
    orig = _with_mock_json({"titles": []})
    try:
        with pytest.raises(ValueError, match="not found"):
            asyncio.run(srv._resolve_date(48))
    finally:
        _restore_json(orig)


def test_resolve_date_handles_titles_as_string():
    orig = _with_mock_json({"titles": "oops"})
    try:
        with pytest.raises(ValueError, match="not found"):
            asyncio.run(srv._resolve_date(48))
    finally:
        _restore_json(orig)


def test_resolve_date_handles_null_titles_entries():
    orig = _with_mock_json({"titles": [None, {"number": 48, "up_to_date_as_of": "2026-01-01"}]})
    try:
        r = asyncio.run(srv._resolve_date(48))
        assert r == "2026-01-01"
    finally:
        _restore_json(orig)


def test_resolve_date_handles_string_titles_entries():
    orig = _with_mock_json({"titles": ["junk", {"number": 48, "up_to_date_as_of": "2026-01-01"}]})
    try:
        r = asyncio.run(srv._resolve_date(48))
        assert r == "2026-01-01"
    finally:
        _restore_json(orig)


def test_resolve_date_handles_missing_number_field():
    orig = _with_mock_json({"titles": [{"name": "x"}, {"number": 48, "up_to_date_as_of": "2026-01-01"}]})
    try:
        r = asyncio.run(srv._resolve_date(48))
        assert r == "2026-01-01"
    finally:
        _restore_json(orig)


def test_resolve_date_handles_string_number():
    orig = _with_mock_json({"titles": [{"number": "48", "up_to_date_as_of": "2026-01-01"}]})
    try:
        r = asyncio.run(srv._resolve_date(48))
        assert r == "2026-01-01"
    finally:
        _restore_json(orig)


def test_resolve_date_reserved_title_raises():
    orig = _with_mock_json({"titles": [{"number": 35, "up_to_date_as_of": None, "reserved": True}]})
    try:
        with pytest.raises(ValueError, match="reserved"):
            asyncio.run(srv._resolve_date(35))
    finally:
        _restore_json(orig)


def test_resolve_date_empty_up_to_date_raises():
    orig = _with_mock_json({"titles": [{"number": 48, "up_to_date_as_of": ""}]})
    try:
        with pytest.raises(ValueError, match="reserved|up_to_date_as_of"):
            asyncio.run(srv._resolve_date(48))
    finally:
        _restore_json(orig)


def test_list_sections_handles_none_structure():
    orig = _with_mock_json(None)
    try:
        r = asyncio.run(srv.list_sections_in_part(part_number="15", date="2026-01-01"))
        assert r["section_count"] == 0
        assert r["sections"] == []
    finally:
        _restore_json(orig)


def test_list_sections_handles_dict_children():
    orig = _with_mock_json({"type": "part", "children": {"oddly": "adict"}})
    try:
        # Should not crash; walk treats dict as single child
        r = asyncio.run(srv.list_sections_in_part(part_number="15", date="2026-01-01"))
        assert isinstance(r["sections"], list)
    finally:
        _restore_json(orig)


def test_list_sections_handles_null_child_entry():
    orig = _with_mock_json({
        "type": "part",
        "children": [None, {"type": "section", "identifier": "15.1"}],
    })
    try:
        r = asyncio.run(srv.list_sections_in_part(part_number="15", date="2026-01-01"))
        assert r["section_count"] == 1
    finally:
        _restore_json(orig)


def test_list_agencies_handles_none():
    orig = _with_mock_json(None)
    try:
        r = asyncio.run(srv.list_agencies())
        assert r["count"] == 0
    finally:
        _restore_json(orig)


def test_list_agencies_handles_missing_key():
    orig = _with_mock_json({"data": []})
    try:
        r = asyncio.run(srv.list_agencies())
        assert r["count"] == 0
    finally:
        _restore_json(orig)


def test_get_corrections_handles_none():
    orig = _with_mock_json(None)
    try:
        r = asyncio.run(srv.get_corrections(title_number=48))
        assert r["count_total"] == 0
    finally:
        _restore_json(orig)


def test_get_corrections_paginates():
    orig = _with_mock_json({"ecfr_corrections": [{"id": i, "year": 2024} for i in range(200)]})
    try:
        r = asyncio.run(srv.get_corrections(title_number=48, limit=50))
        assert r["count_returned"] == 50
        assert r["count_total"] == 200
        assert r["truncated"] is True
    finally:
        _restore_json(orig)


def test_get_corrections_filters_since_year():
    orig = _with_mock_json({"ecfr_corrections": [
        {"id": 1, "year": 2018},
        {"id": 2, "year": 2024},
        {"id": 3, "year": 2025},
    ]})
    try:
        r = asyncio.run(srv.get_corrections(title_number=48, since_year=2024))
        assert r["count_filtered"] == 2
    finally:
        _restore_json(orig)


# ---------------------------------------------------------------------------
# XML parser defense (offline, pure function)
# ---------------------------------------------------------------------------

def test_parse_xml_handles_none():
    r = srv._parse_xml_to_text(None)
    assert r == {"heading": "", "paragraphs": [], "citations": []}


def test_parse_xml_handles_bytes():
    r = srv._parse_xml_to_text(b"<HEAD>Title</HEAD><P>para</P>")
    assert r["heading"] == "Title"
    assert r["paragraphs"] == ["para"]


def test_parse_xml_handles_int():
    r = srv._parse_xml_to_text(42)
    assert r["heading"] == ""


def test_parse_xml_unescapes_heading_entities():
    r = srv._parse_xml_to_text("<HEAD>R&amp;D &lt;contract&gt;</HEAD>")
    assert r["heading"] == "R&D <contract>"


def test_parse_xml_unescapes_citation_entities():
    r = srv._parse_xml_to_text("<CITA>47 FR 12345 &amp; 47 FR 67890</CITA>")
    assert r["citations"] == ["47 FR 12345 & 47 FR 67890"]


def test_parse_xml_case_insensitive_tags():
    r = srv._parse_xml_to_text("<head>Title</head><p>para</p>")
    assert r["heading"] == "Title"
    assert r["paragraphs"] == ["para"]


def test_parse_xml_head_with_attributes():
    r = srv._parse_xml_to_text('<HEAD class="x">Title</HEAD>')
    assert r["heading"] == "Title"


def test_parse_xml_cita_with_attributes():
    r = srv._parse_xml_to_text('<CITA type="N">47 FR 123</CITA>')
    assert r["citations"] == ["47 FR 123"]


def test_parse_xml_strips_comments():
    r = srv._parse_xml_to_text("<P>before<!-- hidden -->after</P>")
    assert r["paragraphs"] == ["beforeafter"]


def test_parse_xml_preserves_cdata():
    r = srv._parse_xml_to_text("<P><![CDATA[literal <tags>]]></P>")
    assert "literal" in r["paragraphs"][0]


def test_parse_xml_handles_long_paragraph():
    long_text = "a" * 50000
    r = srv._parse_xml_to_text(f"<P>{long_text}</P>")
    assert len(r["paragraphs"]) == 1


def test_parse_xml_handles_unicode():
    r = srv._parse_xml_to_text("<HEAD>Título</HEAD><P>español</P>")
    assert r["heading"] == "Título"
    assert r["paragraphs"] == ["español"]


def test_parse_xml_strips_xml_decl():
    r = srv._parse_xml_to_text('<?xml version="1.0"?><HEAD>T</HEAD>')
    assert r["heading"] == "T"


def test_walk_structure_handles_none():
    assert srv._walk_structure(None) == []


def test_walk_structure_handles_string():
    assert srv._walk_structure("not a dict") == []


def test_walk_structure_handles_null_children():
    r = srv._walk_structure({"type": "section", "children": None, "identifier": "x"})
    assert len(r) == 1


def test_walk_structure_handles_dict_children():
    r = srv._walk_structure({
        "type": "part",
        "children": {"type": "section", "identifier": "y"},
    })
    assert len(r) == 1


def test_walk_structure_skips_null_children_entries():
    r = srv._walk_structure({
        "type": "part",
        "children": [None, {"type": "section", "identifier": "z"}, None],
    })
    assert len(r) == 1


# ---------------------------------------------------------------------------
# HTTP layer defense
# ---------------------------------------------------------------------------

UNREADABLE = (
    "The government's eCFR API isn't responding right now (sent an unreadable "
    "response). This is on the government's side; try again in a few minutes."
)


def test_get_json_handles_non_json_body():
    """200 with HTML body is the government's side: plain visible message, no page text."""
    import httpx

    class FakeResp:
        status_code = 200
        text = "<html>maintenance</html>"
        headers = {"content-type": "text/html"}
        def raise_for_status(self):
            pass
        def json(self):
            raise json.JSONDecodeError("msg", self.text, 0)

    class FakeClient:
        is_closed = False
        async def get(self, *a, **kw):
            return FakeResp()

    orig = srv._client
    srv._client = FakeClient()
    try:
        with pytest.raises(srv.GovernmentApiError) as exc:
            asyncio.run(srv._get_json("/x"))
        assert str(exc.value) == UNREADABLE
        assert "maintenance" not in str(exc.value)
    finally:
        srv._client = orig


def test_get_json_handles_empty_body():
    class FakeResp:
        status_code = 200
        text = ""
        headers = {"content-type": "application/json"}
        def raise_for_status(self):
            pass
        def json(self):
            raise json.JSONDecodeError("msg", "", 0)
    class FakeClient:
        is_closed = False
        async def get(self, *a, **kw):
            return FakeResp()
    orig = srv._client
    srv._client = FakeClient()
    try:
        with pytest.raises(srv.GovernmentApiError) as exc:
            asyncio.run(srv._get_json("/x"))
        assert str(exc.value) == UNREADABLE
    finally:
        srv._client = orig


def test_get_json_handles_timeout():
    import httpx
    class FakeClient:
        is_closed = False
        async def get(self, *a, **kw):
            raise httpx.TimeoutException("timed out")
    orig = srv._client
    srv._client = FakeClient()
    try:
        with pytest.raises(srv.GovernmentApiError) as exc:
            asyncio.run(srv._get_json("/x"))
        assert str(exc.value) == (
            "The government's eCFR API isn't responding right now (timed out). "
            "This is on the government's side; try again in a few minutes."
        )
    finally:
        srv._client = orig


def test_format_error_handles_bytes():
    msg = srv._format_error(500, b"<html>error</html>")
    assert msg == (
        "The government's eCFR API isn't responding right now (it answered with an error). "
        "This is on the government's side; try again in a few minutes."
    )
    assert "<html>" not in msg


def test_format_error_handles_none():
    msg = srv._format_error(400, None)
    assert msg == "eCFR couldn't use this request. Check the values, then try again."


def test_clean_error_body_strips_html():
    r = srv._clean_error_body("<html><head><title>Error 500</title></head><body>oops</body></html>")
    assert "Error 500" in r
    assert "<html>" not in r


# ---------------------------------------------------------------------------
# LIVE tests (require real eCFR API access)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_search_actually_filters():
    """The P0: verify that filters actually reach the API and change results."""
    r = asyncio.run(_call("search_cfr", query="deviation", title=48, per_page=3))
    data = _payload(r)
    assert isinstance(data, dict)
    meta = data.get("meta", {})
    # Filtered title=48 search should return a few hundred, not the 10K cap.
    assert 0 < meta.get("total_count", 0) < 5000
    assert len(data.get("results", [])) <= 3


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_search_per_page_is_applied():
    """Verify per_page actually reduces result count (P0 regression)."""
    async def _run():
        r3 = await _call("search_cfr", query="contract", per_page=3)
        r10 = await _call("search_cfr", query="contract", per_page=10)
        return r3, r10
    r3, r10 = asyncio.run(_run())
    assert len(_payload(r3).get("results", [])) == 3
    assert len(_payload(r10).get("results", [])) == 10


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_get_latest_date():
    r = asyncio.run(_call("get_latest_date", title_number=48))
    data = _payload(r)
    assert data["title"] == 48
    assert data["up_to_date_as_of"].startswith("20")


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_get_ancestry_int_part():
    r = asyncio.run(_call("get_ancestry", title_number=48, part=15))
    data = _payload(r)
    ancestors = data.get("ancestors", [])
    assert any(a.get("identifier") == "15" for a in ancestors)


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_lookup_far_clause_strips_prefix():
    r = asyncio.run(_call("lookup_far_clause", section_id="FAR 15.305"))
    data = _payload(r)
    assert "Proposal evaluation" in data.get("heading", "")


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_list_agencies_summary_is_compact():
    r = asyncio.run(_call("list_agencies"))
    data = _payload(r)
    assert "summary_only" in data
    size = len(json.dumps(data))
    # Full payload is ~100 KB; summary should be under 50 KB.
    assert size < 50_000, f"summary too large: {size}"


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_list_agencies_full_is_larger():
    r = asyncio.run(_call("list_agencies", summary_only=False))
    data = _payload(r)
    assert data.get("summary_only") is None
    size = len(json.dumps(data))
    assert size > 50_000


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_get_corrections_paginates():
    r = asyncio.run(_call("get_corrections", title_number=48, limit=10))
    data = _payload(r)
    assert data["count_returned"] == 10
    assert data["count_total"] > 50


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_reserved_title_35_clear_error():
    with pytest.raises(Exception) as exc:
        asyncio.run(_call("get_latest_date", title_number=35))
    assert "reserved" in str(exc.value).lower()


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_find_far_definition():
    r = asyncio.run(_call("find_far_definition", term="offeror", max_matches=5))
    data = _payload(r)
    assert data["match_count"] > 0
    assert data["match_count"] <= 5


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_find_recent_changes_filter_actually_applied():
    r = asyncio.run(_call("find_recent_changes", since_date="2025-01-01", title=48, per_page=5))
    data = _payload(r)
    # With real filter, should return a small number, not the 10K cap.
    assert 0 < data.get("total_count", 0) < 10000
    assert len(data["changes"]) == 5


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_list_sections_in_part_int_accepted():
    r = asyncio.run(_call("list_sections_in_part", part_number=15, chapter="1"))
    data = _payload(r)
    assert data["section_count"] > 0


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_get_cfr_content_dfars_chapter_2():
    r = asyncio.run(_call("get_cfr_content", title_number=48, chapter="2", section="252.204-7012"))
    data = _payload(r)
    assert len(data.get("paragraphs", [])) > 3


# ---------------------------------------------------------------------------
# 0.2.1: extra='forbid' applied to every tool
# ---------------------------------------------------------------------------

def test_unknown_param_rejected():
    """Typo'd param names must raise, not silently drop.
    The default is extra='ignore' which lets silent-wrong-data through."""
    async def _run():
        try:
            await mcp.call_tool(
                "search_cfr", {"query": "audit", "bogus_typo": "x"}
            )
        except Exception as e:
            assert "search_cfr doesn't take a setting called 'bogus_typo'. It accepts: " in str(e)
            return
        raise AssertionError("expected extra-param rejection")
    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 1.0.1: CFR identifier params must be typed (issue #6, PR #8)
# ---------------------------------------------------------------------------

# Params that name a CFR location. Declared as `Any` these emitted a schema
# with no type constraint, so a client sent 4.130 as a JSON number, Python got
# the float 4.13, and the validator refused it. Only identifiers with a
# trailing letter survived. Worse, 4.130 and 4.13 are different sections and
# the float round-trip collapsed them, so the rejection was the only thing
# standing between the user and quietly wrong regulatory text.
_ID_PARAMS = {
    "part", "subpart", "section", "chapter", "subchapter",
    "part_number", "section_id", "appendix",
}


def test_cfr_identifier_params_are_typed():
    """Every identifier param must constrain to string/integer in the schema.

    An untyped param is the whole bug: without `type`, a conformant client is
    free to send a JSON number for a value that is not numeric.
    """
    async def _run():
        untyped = []
        for tool in await mcp.list_tools():
            # SDK v2 renamed inputSchema to input_schema; accept either.
            schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", {})
            for name, spec in (schema.get("properties") or {}).items():
                if name not in _ID_PARAMS:
                    continue
                types = (
                    {spec["type"]} if "type" in spec
                    else {o.get("type") for o in spec.get("anyOf", [])}
                )
                types.discard("null")
                if not types or not types <= {"string", "integer"}:
                    untyped.append(f"{tool.name}.{name} -> {types or 'no type'}")
        assert not untyped, "untyped CFR identifier params: " + "; ".join(untyped)
    asyncio.run(_run())


def test_decimal_section_survives_as_string(monkeypatch):
    """4.130 and 4.13 are different sections and must not collapse."""
    observed_sections = []

    async def fake_get_xml(path, params=None):
        observed_sections.append(params["section"])
        return "<HEAD>Test section</HEAD><P>Test text.</P>"

    async def resolve(title_number):
        return "2026-10-29"

    monkeypatch.setattr(srv, "_get_xml", fake_get_xml)
    monkeypatch.setattr(srv, "_resolve_date", resolve)

    async def _run():
        for sec in ("4.130", "4.13"):
            r = await mcp.call_tool(
                "get_cfr_content",
                {
                    "title_number": 38,
                    "part": 4,
                    "section": sec,
                    "date": "2026-01-01",
                },
            )
            assert "must be a string or integer" not in json.dumps(_payload(r))
    asyncio.run(_run())
    assert observed_sections == ["4.130", "4.13"]


# ===========================================================================
# Section: test_forgiving_inputs.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""1.1.15: get_cfr_content and lookup_far_clause correct two common slips (offline).

- A date past the title's latest available date (today's, say) used to be
  eCFR's 404. The latest text is returned instead, with a note.
- A clause alternate after the number ('52.219-14 Alt I') used to be a 404.
  The basic clause is returned, with a note that the alternate is inside it
  (or that the clause's text has no such alternate).
"""


import asyncio
import json
from pathlib import Path

import pytest

import ecfr_mcp.server as srv

FIXTURES = Path(__file__).parent / "fixtures" / "ecfr_xml"
LATEST = "2026-10-30"


def _inside(alternate: str) -> str:
    return (
        f"eCFR has no separate section for 52.219-9 {alternate}, so this is the basic clause 52.219-9, "
        f"with {alternate} printed inside it: a paragraph headed {alternate} and its date, then the changes it makes."
    )


@pytest.fixture
def ecfr(monkeypatch):
    """eCFR stand-in: the latest date is LATEST, and XML comes from a saved clause."""
    calls: list[tuple[str, dict]] = []
    resolved: list[int] = []

    async def get_xml(path, params=None):
        calls.append((path, dict(params or {})))
        return (FIXTURES / "t48_52.219-9.xml").read_text(encoding="utf-8")

    async def resolve(title_number):
        resolved.append(title_number)
        return LATEST

    monkeypatch.setattr(srv, "_get_xml", get_xml)
    monkeypatch.setattr(srv, "_resolve_date", resolve)
    return {"calls": calls, "resolved": resolved}


def _run(coro):
    return asyncio.run(coro)


# --- a date past the latest ---------------------------------------------------

def test_todays_date_reads_the_latest_text_with_a_note(ecfr):
    r = _run(srv.get_cfr_content(section="52.219-9", date="2026-11-03"))
    assert ecfr["calls"][0][0] == f"/api/versioner/v1/full/{LATEST}/title-48.xml"
    assert r["date"] == LATEST
    assert r["note"] == (
        f"eCFR's latest text for title 48 is dated {LATEST} (eCFR runs a few days behind), "
        f"so this is the text as of {LATEST}, not 2026-11-03."
    )
    assert r["paragraphs"]


@pytest.mark.parametrize("date", [LATEST, "2026-10-01", None])
def test_the_latest_or_an_earlier_date_is_unchanged(ecfr, date):
    r = _run(srv.get_cfr_content(section="52.219-9", date=date))
    assert r["date"] == (date or LATEST)
    assert "note" not in r


def test_lookup_far_clause_moves_a_later_date_and_resolves_once(ecfr):
    r = _run(srv.lookup_far_clause("52.219-9", date="2026-11-03"))
    assert r["date"] == LATEST and "not 2026-11-03" in r["note"]
    assert ecfr["calls"][0][1] == {"chapter": "1", "section": "52.219-9"}
    assert ecfr["resolved"] == [48]


def test_raw_xml_says_which_date_it_is(ecfr):
    r = _run(srv.get_cfr_content(section="52.219-9", date="2027-01-01", raw_xml=True))
    assert r["date"] == LATEST and "not 2027-01-01" in r["note"]


@pytest.mark.parametrize("date,message", [
    ("2026-11-31", "isn't a real calendar date"),
    ("11/03/2026", "YYYY-MM-DD"),
    ("2026-11-03T00:00:00", "YYYY-MM-DD"),
    ("today", "YYYY-MM-DD"),
    ("current", "not accepted"),
])
def test_invalid_dates_are_still_errors(ecfr, date, message):
    for call in (srv.get_cfr_content(section="52.219-9", date=date), srv.lookup_far_clause("52.219-9", date=date)):
        with pytest.raises(ValueError, match=message):
            _run(call)
    assert ecfr["calls"] == [] and ecfr["resolved"] == []


def test_a_later_date_through_the_mcp_pipeline(ecfr):
    result = _run(srv.mcp.call_tool("lookup_far_clause", {"section_id": "52.219-9 Alt I", "date": "2026-11-03"}))
    data = json.loads(result.content[0].text)
    assert data == result.structured_content
    assert data["date"] == LATEST and data["section"] == "52.219-9"
    assert "not 2026-11-03." in data["note"] and "Alternate I printed inside it" in data["note"]


# --- clause alternates ----------------------------------------------------------

@pytest.mark.parametrize("raw,alternate", [
    ("52.219-9 Alt I", "Alternate I"),
    ("52.219-9 Alt. II", "Alternate II"),
    ("52.219-9 Alternate III", "Alternate III"),
    ("52.219-9 ALT IV", "Alternate IV"),
    ("52.219-9 (Alt I)", "Alternate I"),
    ("52.219-9 (Alternate II)", "Alternate II"),
    ("FAR 52.219-9, Alternate II", "Alternate II"),
    ("52.219-9 alt iii", "Alternate III"),
    ("52.219-9 Alt 2", "Alternate II"),
    ("§ 52.219-9(c) Alt I", "Alternate I"),
])
def test_alternates_return_the_basic_clause(ecfr, raw, alternate):
    for call in (srv.lookup_far_clause(raw), srv.get_cfr_content(section=raw)):
        r = _run(call)
        assert ecfr["calls"][-1][1]["section"] == "52.219-9"
        assert r["section"] == "52.219-9"
        assert r["note"] == _inside(alternate)
        assert any(p.startswith(f"*{alternate}* (") for p in r["paragraphs"])


def test_an_alternate_the_clause_lacks_is_named(ecfr):
    # 52.219-9 has Alternates I-IV; 52.219-14 has none in eCFR's text as of 2026-10-30.
    for call in (srv.lookup_far_clause("48 CFR 52.219–9 Alt V"), srv.get_cfr_content(section="52.219-9 Alt 5")):
        r = _run(call)
        assert r["section"] == "52.219-9"
        assert r["note"] == (
            "eCFR has no separate section for 52.219-9 Alternate V, so this is the basic clause 52.219-9. "
            f"Its text on {LATEST} has no paragraph headed Alternate V."
        )


def test_a_paged_clause_finds_its_alternate_on_any_page(monkeypatch):
    body = "".join(f"<P>({n}) {'Long clause text. ' * 50}</P>" for n in range(100))
    xml = (f'<DIV8 N="52.299-1" TYPE="SECTION"><HEAD>52.299-1 Test clause.</HEAD>{body}'
           '<P><E T="04">Alternate I</E> (JAN 2026). Substitute the following paragraph (a).</P></DIV8>')

    async def get_xml(path, params=None):
        return xml

    async def resolve(title_number):
        return LATEST

    monkeypatch.setattr(srv, "_get_xml", get_xml)
    monkeypatch.setattr(srv, "_resolve_date", resolve)
    first = _run(srv.lookup_far_clause("52.299-1 Alt I"))
    assert first["total_pages"] > 1 and "with Alternate I printed inside it" in first["note"]
    assert not any(p.startswith("*Alternate I* (") for p in first["paragraphs"])  # it is on the last page
    last = _run(srv.lookup_far_clause("52.299-1 Alt I", page=first["total_pages"]))
    assert last["paragraphs"][-1].startswith("*Alternate I* (JAN 2026)") and last["note"] == first["note"]


def test_raw_xml_cannot_check_for_the_alternate(ecfr):
    r = _run(srv.get_cfr_content(section="52.219-9 Alt I", raw_xml=True))
    assert r["note"] == (
        "eCFR has no separate section for 52.219-9 Alternate I, so this is the basic clause 52.219-9. "
        "If it has an Alternate I, it is printed inside its text: a paragraph headed Alternate I and its date, "
        "then the changes it makes."
    )


def test_a_later_date_and_an_alternate_get_both_notes(ecfr):
    for call in (srv.lookup_far_clause("52.219-9 Alt I", date="2026-11-03"),
                 srv.get_cfr_content(section="52.219-9 Alt I", date="2026-11-03")):
        r = _run(call)
        assert r["note"].startswith(f"eCFR's latest text for title 48 is dated {LATEST}")
        assert r["note"].endswith("then the changes it makes.")


@pytest.mark.parametrize("raw,expected", [
    ("52.219-9 Alt VI", "52.219-9 Alt VI"),     # FAR alternates stop at V
    ("52.219-9Alt I", "52.219-9Alt I"),         # no separator: not an alternate
    ("Alt I", "Alt I"),
    ("(Alt I)", None),
    ("15.305(a)(2)", "15.305"),
    ("FAR 52.212-5(b) Alt II", "52.212-5"),
    ("DFARS 252.204-7012", "252.204-7012"),
    ("§ 9.104-1", "9.104-1"),
    ("48 CFR 15.305", "15.305"),
])
def test_alternate_stripping_keeps_the_other_cleanups(raw, expected):
    assert srv._coerce_cfr_str(raw, field="section", strip_prefixes=True, strip_cites=True, strip_alternates=True) == expected


def test_parts_and_subparts_are_not_touched(ecfr):
    assert srv._coerce_cfr_str("52 Alt I", field="part", strip_prefixes=True) == "52 Alt I"
    assert srv._alternate_named(52) is None and srv._alternate_named("52.219-9") is None


# ===========================================================================
# Section: test_sdk_error_recovery.py
# ===========================================================================

"""Ordinary user recovery through the actual stdio transport, without network."""
import asyncio
import json
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

# Only upstream data is replaced. The real installed server, tool registry,
# schema validation, SDK error serialization and stdio client are exercised.
DRIVER = '''
import ecfr_mcp.server as srv
async def latest(title):
    return "2026-10-07"
async def xml(path, params=None):
    return '<DIV8 N="15.305" TYPE="SECTION"><HEAD>15.305 Proposal evaluation.</HEAD><P>Evaluate proposals.</P></DIV8>'
async def structure(*args, **kwargs):
    return {"type":"title","identifier":"2","children":[
        {"type":"part","identifier":"200","children":[
            {"type":"section","identifier":"200.320","label":"200.320 Methods of procurement."}
        ]}
    ]}
srv._resolve_date = latest
srv._get_xml = xml
srv._get_json = structure
srv.main()
'''


def _data(result):
    return result.structured_content or json.loads(result.content[0].text)


def test_stdio_preserves_guidance_and_corrected_question_completes():
    async def workflow():
        async with stdio_client(StdioServerParameters(command=sys.executable, args=["-c", DRIVER])) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("compare_versions", {
                    "section_id": "15.305", "date_before": "2026-10-01", "date_after": "2026-10-10",
                })
                assert not result.is_error
                assert _data(result)["identical"] is True and _data(result)["after"]["date"] == "2026-10-07"
                assert "as of 2026-10-07, not 2026-10-10" in _data(result)["note"]
                corrected = await session.call_tool("compare_versions", {
                    "section_id": "15.305", "date_before": "2026-10-01", "date_after": "2026-10-07",
                })
                assert not corrected.is_error and _data(corrected)["identical"] is True
                result = await session.call_tool("list_sections_in_part", {"part_number": "2 CFR 200"})
                assert result.is_error and "title_number=2" in result.content[0].text
                corrected = await session.call_tool("list_sections_in_part", {
                    "part_number": "2 CFR 200", "title_number": 2,
                })
                assert not corrected.is_error
                data = _data(corrected)
                assert data["title"] == 2 and data["sections"][0]["identifier"] == "200.320"
    asyncio.run(workflow())


# ===========================================================================
# Section: test_government_errors_1027.py
# ===========================================================================

"""Government-side failures reach the client as plain, visible messages.

Cases run through the real paced request paths (_fetch_json and
_get_xml_uncached) with a mock transport: no network, exact wording pinned.
"""
import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from ecfr_mcp import server as srv
from ecfr_mcp.constants import DEFAULT_TIMEOUT_CONTENT

RAW = "RAW-UPSTREAM-DETAIL-123"
XML_PATH = "/api/versioner/v1/full/2026-10-01/title-48.xml"


def _down(reason):
    return (
        f"The government's eCFR API isn't responding right now ({reason}). "
        "This is on the government's side; try again in a few minutes."
    )


def _limited(wait):
    return (
        "The government's eCFR API is limiting requests right now. "
        f"This is on the government's side. {wait}"
    )


def _use(monkeypatch, outcome):
    def handler(request):
        if isinstance(outcome, Exception):
            raise outcome
        status, body, headers = outcome
        return httpx.Response(status, content=body, headers=headers)
    client = httpx.AsyncClient(base_url="https://www.ecfr.gov", transport=httpx.MockTransport(handler))
    monkeypatch.setattr(srv, "_get_client", lambda: client)


def _fail(monkeypatch, outcome, kind):
    _use(monkeypatch, outcome)
    with pytest.raises(srv.GovernmentApiError) as caught:
        if kind == "xml":
            asyncio.run(srv._get_xml_uncached(XML_PATH, {"section": "15.305"}))
        else:
            asyncio.run(srv._get_json("/api/admin/v1/agencies.json", None, 1))
    error = caught.value
    assert isinstance(error, ToolError) and isinstance(error, RuntimeError)
    assert RAW not in str(error)
    return str(error)


def test_content_timeout_stays_under_hosted_deadline():
    assert DEFAULT_TIMEOUT_CONTENT == 40.0


@pytest.mark.parametrize("kind", ["xml", "json"])
def test_timeout(monkeypatch, kind):
    assert _fail(monkeypatch, httpx.ReadTimeout(RAW), kind) == _down("timed out")


@pytest.mark.parametrize("kind", ["xml", "json"])
def test_connect_failure(monkeypatch, kind):
    assert _fail(monkeypatch, httpx.ConnectError(RAW), kind) == _down("could not connect")


@pytest.mark.parametrize("kind", ["xml", "json"])
@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_error(monkeypatch, kind, status):
    msg = _fail(monkeypatch, (status, RAW.encode(), {}), kind)
    assert msg == _down("it answered with an error")


@pytest.mark.parametrize("body", [
    b"<!doctype html><html><title>" + RAW.encode() + b"</title></html>",
    b"",
    b'"' + RAW.encode() + b'"',
    b"42",
])
def test_garbage_200_json(monkeypatch, body):
    assert _fail(monkeypatch, (200, body, {}), "json") == _down("sent an unreadable response")


@pytest.mark.parametrize("body", [
    b"<!DOCTYPE html><html><head><title>" + RAW.encode() + b"</title></head></html>",
    b"\n  <html lang='en'><body>" + RAW.encode() + b"</body></html>",
])
def test_html_page_instead_of_xml(monkeypatch, body):
    """An HTML outage page is not regulation text: no 'paragraphs' of it."""
    msg = _fail(monkeypatch, (200, body, {"content-type": "text/html"}), "xml")
    assert msg == _down("sent an unreadable response")


def test_real_xml_still_passes(monkeypatch):
    _use(monkeypatch, (200, b'<?xml version="1.0"?><DIV8 N="15.305" TYPE="SECTION"><HEAD>x</HEAD></DIV8>', {}))
    assert "DIV8" in asyncio.run(srv._get_xml_uncached(XML_PATH, {}))


@pytest.mark.parametrize("kind", ["xml", "json"])
def test_rate_limited_with_retry_after(monkeypatch, kind):
    msg = _fail(monkeypatch, (429, RAW.encode(), {"Retry-After": "120"}), kind)
    assert msg == _limited("Try again in about 2 minutes.")


@pytest.mark.parametrize("kind", ["xml", "json"])
def test_rate_limited_without_retry_after(monkeypatch, kind):
    msg = _fail(monkeypatch, (429, RAW.encode(), {}), kind)
    assert msg == _limited("Wait a few minutes before trying again.")


@pytest.mark.parametrize("kind", ["xml", "json"])
def test_404_is_plain_not_found(monkeypatch, kind):
    """404 is a request problem, not an outage: callers rely on SourceNotFoundError."""
    _use(monkeypatch, (404, b'{"error":"No matching content found."}', {}))
    with pytest.raises(srv.SourceNotFoundError) as caught:
        if kind == "xml":
            asyncio.run(srv._get_xml_uncached(XML_PATH, {}))
        else:
            asyncio.run(srv._fetch_json("/x", None, 1))
    assert str(caught.value).startswith("eCFR has nothing matching this request")
    assert "HTTP 404" not in str(caught.value) and "No matching content" not in str(caught.value)


def test_visible_through_the_tool(monkeypatch):
    _use(monkeypatch, (503, RAW.encode(), {}))
    with pytest.raises(ToolError) as caught:
        asyncio.run(srv.mcp.call_tool("list_agencies", {}))
    assert _down("it answered with an error") in str(caught.value)
    assert RAW not in str(caught.value)


def test_content_tool_html_page(monkeypatch):
    _use(monkeypatch, (200, b"<!doctype html><html>" + RAW.encode() + b"</html>", {}))
    with pytest.raises(ToolError) as caught:
        asyncio.run(srv.mcp.call_tool(
            "get_cfr_content", {"title_number": 48, "date": "2026-10-01", "section": "15.305"}))
    assert _down("sent an unreadable response") in str(caught.value)
    assert RAW not in str(caught.value)
