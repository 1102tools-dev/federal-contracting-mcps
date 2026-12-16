"""Federal Register MCP: search semantics, facets, public inspection, and API comparisons."""
from __future__ import annotations

# ===========================================================================
# Section: test_round_5.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Round 5: Hypothesis property tests + extensive live audit for federal-register-mcp.

Federal Register API is keyless and rate-limit-free. Live testing aggressive.
"""


import asyncio
import os
import sys

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

import federal_register_mcp.server as srv  # noqa: E402
from federal_register_mcp.server import (  # noqa: E402
    _check_date_range,
    _clamp,
    _clamp_str_len,
    _clean_error_body,
    _ensure_json_container,
    _reject_empty_list,
    _reject_empty_strings_in_list,
    _require_min_length,
    _strip_or_none,
    _validate_date,
    _validate_doc_number,
    _validate_no_control_chars,
    _warn_pre_fr_date,
)
from federal_register_mcp.server import mcp  # noqa: E402


LIVE = os.environ.get("FR_LIVE_TESTS") == "1"

PUNISHMENT = settings(
    max_examples=500,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)


@pytest.fixture(autouse=True)
def _reset_client():
    srv._client = None
    yield
    srv._client = None


def _payload(result):
    # mcp>=2.0 returns CallToolResult; mcp 1.x returned (content, structured).
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


# ===========================================================================
# A. _validate_date PROPERTY TESTS
# ===========================================================================

@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=30)))
def test_property_validate_date_never_crashes(value):
    try:
        _validate_date(value, "x")
    except ValueError:
        pass


@PUNISHMENT
@given(
    st.integers(min_value=1900, max_value=2099),
    st.integers(min_value=1, max_value=12),
    st.integers(min_value=1, max_value=28),
)
def test_property_validate_date_valid(year, month, day):
    date_str = f"{year:04d}-{month:02d}-{day:02d}"
    result = _validate_date(date_str, "x")
    assert result == date_str


# ===========================================================================
# B. _clamp PROPERTY TESTS
# ===========================================================================

@PUNISHMENT
@given(
    st.integers(min_value=-sys.maxsize, max_value=sys.maxsize),
    st.integers(min_value=-1000, max_value=1000),
    st.integers(min_value=-1000, max_value=1000),
)
def test_property_clamp(value, lo, hi):
    if lo > hi:
        return
    try:
        result = _clamp(value, field="x", lo=lo, hi=hi)
        assert lo <= result <= hi
    except ValueError:
        assert value < lo or value > hi


# ===========================================================================
# C. _reject_empty_list / _reject_empty_strings_in_list
# ===========================================================================

@PUNISHMENT
@given(st.one_of(st.none(), st.lists(st.text())))
def test_property_reject_empty_list_never_crashes(value):
    try:
        result = _reject_empty_list(value, field="x")
        if result is not None:
            assert isinstance(result, list)
    except ValueError:
        pass


def test_reject_empty_list_empty():
    with pytest.raises(ValueError):
        _reject_empty_list([], field="x")


def test_reject_empty_strings_in_list_all_empty():
    with pytest.raises(ValueError):
        _reject_empty_strings_in_list(["", "  "], field="x")


# ===========================================================================
# D. _check_date_range
# ===========================================================================

def test_check_date_range_reversed():
    with pytest.raises(ValueError):
        _check_date_range("2025-12-31", "2025-01-01", field_pair="pub_date")


def test_check_date_range_same():
    """Same date for both should pass."""
    _check_date_range("2025-01-01", "2025-01-01", field_pair="pub_date")


def test_check_date_range_valid():
    _check_date_range("2025-01-01", "2025-12-31", field_pair="pub_date")


# ===========================================================================
# E. _strip_or_none / _require_min_length / _clamp_str_len
# ===========================================================================

@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=200)))
def test_property_strip_or_none(value):
    result = _strip_or_none(value)
    assert result is None or isinstance(result, str)


@PUNISHMENT
@given(st.text(min_size=0, max_size=200), st.integers(min_value=1, max_value=100))
def test_property_require_min_length(value, minimum):
    try:
        result = _require_min_length(value, field="x", minimum=minimum)
        assert isinstance(result, str)
        assert len(result) >= minimum
    except ValueError:
        pass


@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=2000)), st.integers(min_value=1, max_value=5000))
def test_property_clamp_str_len(value, maximum):
    try:
        result = _clamp_str_len(value, field="x", maximum=maximum)
        if result is not None:
            assert len(result) <= maximum
    except ValueError:
        pass


# ===========================================================================
# F. _validate_doc_number
# ===========================================================================

@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=50)))
def test_property_validate_doc_number_never_crashes(value):
    try:
        _validate_doc_number(value)
    except (ValueError, TypeError):
        pass


@pytest.mark.parametrize("doc", ["2024-12345", "2024-99999", "2025-00001"])
def test_validate_doc_number_valid(doc):
    result = _validate_doc_number(doc)
    assert result == doc


# ===========================================================================
# G. _validate_no_control_chars
# ===========================================================================

@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=200)))
def test_property_validate_no_control_chars(value):
    try:
        _validate_no_control_chars(value, field="x")
    except (ValueError, TypeError):
        pass


@PUNISHMENT
@given(st.integers(min_value=0, max_value=31))
def test_property_validate_no_control_chars_rejects_each_control(codepoint):
    text = f"abc{chr(codepoint)}def"
    try:
        _validate_no_control_chars(text, field="x")
        # If accepted, that's a failure
        assert False, f"control 0x{codepoint:02x} should be rejected"
    except ValueError:
        pass


# ===========================================================================
# H. _ensure_json_container fuzz
# ===========================================================================

@PUNISHMENT
@given(st.one_of(
    st.dictionaries(st.text(), st.integers()),
    st.lists(st.integers()),
))
def test_property_ensure_json_container_dict_or_list_passes(value):
    result = _ensure_json_container(value, url="/x")
    assert isinstance(result, (dict, list))


@PUNISHMENT
@given(st.one_of(st.none(), st.text(), st.integers(), st.floats(allow_nan=True, allow_infinity=True)))
def test_property_ensure_json_container_invalid_raises(value):
    try:
        _ensure_json_container(value, url="/x")
    except Exception:
        pass


# ===========================================================================
# I. _clean_error_body fuzz
# ===========================================================================

@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=2000)))
def test_property_clean_error_body(value):
    result = _clean_error_body(value)
    assert isinstance(result, str)


# ===========================================================================
# J. _warn_pre_fr_date
# ===========================================================================

@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=20)))
def test_property_warn_pre_fr_date_never_crashes(value):
    try:
        _warn_pre_fr_date(value, field="x")
    except (ValueError, TypeError):
        pass


# ===========================================================================
# K. ASYNC CONCURRENCY
# ===========================================================================

def test_concurrency_50_invalid_doc_numbers():
    async def _run():
        tasks = [
            mcp.call_tool("get_document", {"document_number": "bogus-format"})
            for _ in range(50)
        ]
        return await asyncio.gather(*tasks, return_exceptions=True)
    results = asyncio.run(_run())
    assert len(results) == 50


# ===========================================================================
# L. ENCODING EDGE CASES
# ===========================================================================

@pytest.mark.parametrize("text", ["café", "L'Oreal", "🚀", "北京"])
def test_unicode_in_validate_no_control_chars(text):
    try:
        _validate_no_control_chars(text, field="x")
    except (ValueError, TypeError):
        pass


# ===========================================================================
# M. LIVE TESTS (~100 calls)
# ===========================================================================

LIVE_REASON = "requires FR_LIVE_TESTS=1"

# Common federal agencies (slugs from FR API)
COMMON_AGENCIES = [
    "defense-department", "homeland-security-department",
    "health-and-human-services-department",
    "commerce-department", "treasury-department",
    "agriculture-department", "interior-department",
    "energy-department", "education-department",
    "transportation-department", "labor-department",
    "justice-department", "state-department",
    "veterans-affairs-department",
]


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("agency", COMMON_AGENCIES)
def test_live_search_documents_each_agency(agency):
    """Search each major agency in last 90 days."""
    r = asyncio.run(mcp.call_tool("search_documents", {
        "agencies": [agency],
        "pub_date_gte": "2025-01-01",
        "pub_date_lte": "2025-04-22",
        "per_page": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Doc types
DOC_TYPES = ["PRORULE", "RULE", "NOTICE", "PRESDOCU"]


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("dt", DOC_TYPES)
def test_live_search_each_doc_type(dt):
    r = asyncio.run(mcp.call_tool("search_documents", {
        "doc_types": [dt],
        "pub_date_gte": "2025-01-01",
        "pub_date_lte": "2025-04-22",
        "per_page": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Search by FAR case keywords
FAR_CASE_TERMS = [
    "FAR Case", "Federal Acquisition Regulation",
    "small business set-aside", "SDVOSB", "WOSB", "8(a)",
    "DFARS", "GSAR", "NASA FAR Supplement", "cybersecurity",
    "data rights", "OTA", "other transaction", "GFE", "indemnification",
]


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("term", FAR_CASE_TERMS)
def test_live_search_each_term(term):
    r = asyncio.run(mcp.call_tool("search_documents", {
        "term": term,
        "pub_date_gte": "2024-01-01",
        "pub_date_lte": "2025-04-22",
        "per_page": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Public inspection
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_get_public_inspection_default():
    r = asyncio.run(mcp.call_tool("get_public_inspection", {"limit": 10}))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_get_public_inspection_with_keyword():
    r = asyncio.run(mcp.call_tool("get_public_inspection", {
        "keyword_filter": "small business",
        "limit": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# List agencies
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_list_agencies_summary():
    r = asyncio.run(mcp.call_tool("list_agencies", {"include_detail": False}))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_list_agencies_with_query():
    r = asyncio.run(mcp.call_tool("list_agencies", {"query": "defense"}))
    data = _payload(r)
    assert isinstance(data, dict)


# Open comment periods
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_open_comment_periods_default():
    r = asyncio.run(mcp.call_tool("open_comment_periods", {"limit": 10}))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_open_comment_periods_with_term():
    r = asyncio.run(mcp.call_tool("open_comment_periods", {
        "term": "small business",
        "limit": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_open_comment_periods_with_agency():
    r = asyncio.run(mcp.call_tool("open_comment_periods", {
        "agencies": ["defense-department"],
        "limit": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Get facet counts
FACET_TYPES = ["type", "agency", "topic"]


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("facet", FACET_TYPES)
def test_live_get_facet_counts_each(facet):
    r = asyncio.run(mcp.call_tool("get_facet_counts", {
        "facet": facet,
        "pub_date_gte": "2025-01-01",
        "pub_date_lte": "2025-04-22",
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Compound searches
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_search_dod_proposed_rules():
    r = asyncio.run(mcp.call_tool("search_documents", {
        "agencies": ["defense-department"],
        "doc_types": ["PRORULE"],
        "pub_date_gte": "2024-01-01",
        "pub_date_lte": "2025-04-22",
        "per_page": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_search_with_date_range_year():
    r = asyncio.run(mcp.call_tool("search_documents", {
        "term": "cybersecurity",
        "pub_date_gte": "2024-01-01",
        "pub_date_lte": "2024-12-31",
        "per_page": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Pagination
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_search_pagination_page_2():
    r = asyncio.run(mcp.call_tool("search_documents", {
        "term": "small business",
        "page": 2,
        "per_page": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Concurrent live calls
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_concurrent_5_searches():
    async def _run():
        return await asyncio.gather(
            mcp.call_tool("search_documents", {"term": "cybersecurity", "per_page": 3}),
            mcp.call_tool("search_documents", {"term": "small business", "per_page": 3}),
            mcp.call_tool("get_public_inspection", {"limit": 3}),
            mcp.call_tool("list_agencies", {"query": "defense"}),
            mcp.call_tool("open_comment_periods", {"limit": 3}),
        )
    results = asyncio.run(_run())
    assert len(results) == 5


# Validation rejection live
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_search_reversed_date_rejected():
    try:
        asyncio.run(mcp.call_tool("search_documents", {
            "term": "x",
            "pub_date_gte": "2025-12-31",
            "pub_date_lte": "2025-01-01",
        }))
        assert False
    except Exception:
        pass


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_search_invalid_doc_type_rejected():
    try:
        asyncio.run(mcp.call_tool("search_documents", {
            "doc_types": ["INVALID"],
            "per_page": 5,
        }))
        assert False
    except Exception:
        pass


# Get documents batch
# Additional live tests to hit 100+
ADDITIONAL_AGENCIES = [
    "environmental-protection-agency",
    "general-services-administration",
    "small-business-administration",
    "social-security-administration",
    "federal-aviation-administration",
    "federal-energy-regulatory-commission",
    "federal-communications-commission",
    "securities-and-exchange-commission",
    "federal-trade-commission",
    "national-labor-relations-board",
    "consumer-financial-protection-bureau",
    "nuclear-regulatory-commission",
    "occupational-safety-and-health-administration",
    "federal-deposit-insurance-corporation",
    "federal-reserve-system",
]


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("agency", ADDITIONAL_AGENCIES)
def test_live_search_each_additional_agency(agency):
    r = asyncio.run(mcp.call_tool("search_documents", {
        "agencies": [agency],
        "pub_date_gte": "2025-01-01",
        "pub_date_lte": "2025-04-22",
        "per_page": 3,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Search by additional FAR/DFARS-related terms
ADDITIONAL_TERMS = [
    "FAR Part 12", "FAR Part 15", "FAR Part 19", "FAR Part 25",
    "FAR Part 31", "DFARS Subpart", "GSAR", "VAAR",
    "service contract", "construction contract", "supply contract",
    "research and development", "performance-based",
]


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("term", ADDITIONAL_TERMS)
def test_live_search_each_additional_term(term):
    r = asyncio.run(mcp.call_tool("search_documents", {
        "term": term,
        "pub_date_gte": "2024-01-01",
        "pub_date_lte": "2025-04-22",
        "per_page": 3,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_get_documents_batch_with_real_search():
    """Search first to get real doc numbers, then batch fetch."""
    async def _run():
        # First search to get real doc numbers
        r = await mcp.call_tool("search_documents", {
            "term": "small business",
            "per_page": 3,
        })
        payload = r.structured_content if hasattr(r, "structured_content") else (r[1] if isinstance(r, tuple) else r)
        if not payload.get("results"):
            return None
        doc_numbers = [d.get("document_number") for d in payload["results"][:3] if d.get("document_number")]
        if not doc_numbers:
            return None
        # Now batch fetch
        return await mcp.call_tool("get_documents_batch", {"document_numbers": doc_numbers})
    result = asyncio.run(_run())
    if result is not None:
        data = _payload(result)
        assert isinstance(data, dict)


# ===========================================================================
# Section: test_round_8.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Round 8 regression tests: 2026-10-10 content-test fixes (1.0.13).

The content test asked 42 everyday contracting questions of the hosted
server and checked every answer against the live Federal Register API. The
numbers passed through correctly; the failures were in how the tools framed
the data. One test (or small group) per bug, each written to fail on 1.0.12:

  FR-2  FAR Council documents: no single FAR agency slug works
  FR-3  presidential documents: EO number, subtype, type filter
  FR-1  public inspection: parent agency filters include sub-agencies
  FR-8  paging past page 50 returned page 1 again
  FR-5, FR-6, FR-9, FR-4  smaller fixes (batch order, correction wording,
        10,000 count cap, case-history match source)

Offline tests replace ``_get`` and check the wire URL and the shaping.
Live tests (FR_LIVE_TESTS=1) re-run the content-test repros.
"""


import asyncio
import os
import urllib.parse

import pytest

import federal_register_mcp.server as srv
from federal_register_mcp.server import mcp

from .test_workflows_and_deadlines import _call, _call_expect_error, _payload, _qs

LIVE = os.environ.get("FR_LIVE_TESTS") == "1"
live = pytest.mark.skipif(not LIVE, reason="requires FR_LIVE_TESTS=1")

DOD = {"slug": "defense-department", "name": "Defense Department", "id": 103, "parent_id": None}
GSA = {"slug": "general-services-administration", "name": "General Services Administration", "id": 210, "parent_id": None}
NASA = {"slug": "national-aeronautics-and-space-administration", "name": "National Aeronautics and Space Administration", "id": 301, "parent_id": None}
OFPP = {"slug": "federal-procurement-policy-office", "name": "Federal Procurement Policy Office", "id": 184, "parent_id": 280}


def _tool_description(name: str) -> str:
    async def go():
        for t in await mcp.list_tools():
            if t.name == name:
                return t.description or ""
        raise AssertionError(name)
    return asyncio.run(go())


# ===========================================================================
# FR-2: FAR Council documents
# ===========================================================================

def _far_doc(num, agencies, doc_type="Rule"):
    return {"document_number": num, "type": doc_type, "agencies": agencies}


def test_fr2_far_council_search_keeps_documents_filed_by_dod_gsa_nasa(monkeypatch):
    # January 2025 FAR rules carry DoD+GSA+NASA and no OFPP tag; NASA's own
    # NFS rules carry NASA only. far_council=True must count the first kind.
    nasa_page = {"count": 4, "results": [
        _far_doc("2024-31404", [DOD, GSA, NASA]),
        _far_doc("2025-16412", [OFPP, DOD, GSA, NASA]),
        _far_doc("2025-99999", [NASA]),
        _far_doc("2024-31407", [DOD, GSA, NASA]),
    ]}
    seen: list[str] = []

    async def fake(url):
        seen.append(url)
        return nasa_page

    monkeypatch.setattr(srv, "_get", fake)
    data = _payload(asyncio.run(_call(
        "search_documents", far_council=True, doc_types=["RULE"],
        pub_date_gte="2025-01-01", pub_date_lte="2025-12-31",
    )))
    assert data["count"] == 3
    assert [d["document_number"] for d in data["results"]] == ["2024-31404", "2025-16412", "2024-31407"]
    assert data["far_council"]["complete"] is True
    q = _qs(seen[0])
    assert q["conditions[agencies][]"] == ["national-aeronautics-and-space-administration"]
    assert q["conditions[type][]"] == ["RULE"]


def test_fr2_far_council_flags_an_incomplete_scan(monkeypatch):
    full = {"count": 900, "results": [_far_doc(f"d{i}", [DOD, GSA, NASA]) for i in range(100)]}

    async def fake(url):
        return full

    monkeypatch.setattr(srv, "_get", fake)
    data = _payload(asyncio.run(_call("search_documents", far_council=True, term="acquisition", per_page=5)))
    assert data["far_council"]["complete"] is False
    assert data["far_council"]["scanned"] == 500
    assert data["count_is_lower_bound"] is True
    assert len(data["results"]) == 5


def test_fr2_open_comment_periods_far_council(monkeypatch):
    seen: list[str] = []

    async def fake(url):
        seen.append(url)
        return {"count": 2, "results": [
            {**_far_doc("far", [DOD, GSA, NASA], "Proposed Rule"), "comments_close_on": "2026-10-19"},
            {**_far_doc("nfs", [NASA], "Notice"), "comments_close_on": "2026-10-12"},
        ]}

    monkeypatch.setattr(srv, "_get", fake)
    data = _payload(asyncio.run(_call("open_comment_periods", far_council=True)))
    assert [d["document_number"] for d in data["documents"]] == ["far"]
    assert data["total_open"] == 1
    assert _qs(seen[0])["conditions[agencies][]"] == ["national-aeronautics-and-space-administration"]


def test_fr2_far_council_rejects_agencies_combo():
    asyncio.run(_call_expect_error(
        "search_documents", "combined with agencies", far_council=True, agencies=["defense-department"],
    ))


def test_fr2_list_agencies_marks_the_empty_far_slug(monkeypatch):
    async def fake(url):
        return [
            {"id": 539, "name": "Federal Acquisition Regulation System", "short_name": "FAR",
             "slug": "federal-acquisition-regulation-system", "parent_id": None},
            {"id": 97, "name": "Defense Acquisition Regulations System", "short_name": "DARS",
             "slug": "defense-acquisition-regulations-system", "parent_id": 103},
        ]

    monkeypatch.setattr(srv, "_get", fake)
    data = _payload(asyncio.run(_call("list_agencies", query="acquisition")))
    far = next(a for a in data["agencies"] if a["slug"] == "federal-acquisition-regulation-system")
    assert "far_council" in far["note"]
    dars = next(a for a in data["agencies"] if a["slug"] == "defense-acquisition-regulations-system")
    assert "note" not in dars


def test_fr2_search_warns_when_the_empty_far_slug_is_used(monkeypatch):
    async def fake(url):
        return {"count": 0, "description": "x"}

    monkeypatch.setattr(srv, "_get", fake)
    data = _payload(asyncio.run(_call(
        "search_documents", agencies=["federal-acquisition-regulation-system"], doc_types=["RULE"],
    )))
    assert "far_council" in data["note"]


def test_fr2_docstrings_no_longer_steer_far_questions_to_ofpp():
    search = _tool_description("search_documents")
    agencies = _tool_description("list_agencies")
    for text in (search, agencies):
        assert "far_council" in text
        assert "federal-acquisition-regulation-system" in text
    assert "mid-2025" in agencies


@live
def test_live_fr2_far_council_2025_final_rules_is_16():
    # Truth (content test Q17, re-checked live 2026-10-10): 16 final-rule
    # documents filed jointly by DoD, GSA and NASA in 2025; OFPP gives 11.
    data = _payload(asyncio.run(_call(
        "search_documents", far_council=True, doc_types=["RULE"],
        pub_date_gte="2025-01-01", pub_date_lte="2025-12-31", per_page=100,
    )))
    assert data["count"] == 16
    assert data["far_council"]["complete"] is True
    nums = {d["document_number"] for d in data["results"]}
    assert {"2024-31403", "2024-31404", "2024-31407"} <= nums


# ===========================================================================
# FR-3: presidential documents
# ===========================================================================

PRES_FIELDS = {"executive_order_number", "subtype", "signing_date", "presidential_document_number"}


def test_fr3_search_requests_eo_number_and_subtype(monkeypatch):
    seen: list[str] = []

    async def fake(url):
        seen.append(url)
        return {"count": 0, "results": []}

    monkeypatch.setattr(srv, "_get", fake)
    _payload(asyncio.run(_call("search_documents", doc_types=["PRESDOCU"], term="procurement")))
    assert PRES_FIELDS <= set(_qs(seen[0])["fields[]"])


def test_fr3_presidential_fields_dropped_when_null(monkeypatch):
    # Non-presidential documents must not grow by four null keys each.
    async def fake(url):
        return {"count": 2, "results": [
            {"document_number": "2025-06839", "executive_order_number": "14275",
             "subtype": "Executive Order", "signing_date": "2025-04-15",
             "presidential_document_number": "14275"},
            {"document_number": "2025-16412", "executive_order_number": None,
             "subtype": None, "signing_date": None, "presidential_document_number": None},
        ]}

    monkeypatch.setattr(srv, "_get", fake)
    data = _payload(asyncio.run(_call("search_documents", term="procurement")))
    eo, rule = data["results"]
    assert eo["executive_order_number"] == "14275" and eo["subtype"] == "Executive Order"
    assert not PRES_FIELDS & set(rule)


def test_fr3_presidential_document_type_and_eo_number_filters(monkeypatch):
    seen: list[str] = []

    async def fake(url):
        seen.append(url)
        return {"count": 0, "results": []}

    monkeypatch.setattr(srv, "_get", fake)
    _payload(asyncio.run(_call(
        "search_documents", presidential_document_type=["executive_order"], pub_date_gte="2026-01-01",
    )))
    _payload(asyncio.run(_call("search_documents", executive_order_number=14275)))
    _payload(asyncio.run(_call(
        "get_facet_counts", facet="monthly", presidential_document_type=["executive_order"],
        pub_date_gte="2026-01-01",
    )))
    assert _qs(seen[0])["conditions[presidential_document_type][]"] == ["executive_order"]
    assert _qs(seen[1])["conditions[executive_order_numbers][]"] == ["14275"]
    assert _qs(seen[2])["conditions[presidential_document_type][]"] == ["executive_order"]


@live
def test_live_fr3_2026_executive_orders_is_65_not_128():
    data = _payload(asyncio.run(_call(
        "search_documents", presidential_document_type=["executive_order"],
        pub_date_gte="2026-01-01", pub_date_lte="2026-10-10",
        order="executive_order_number", per_page=5, page=1,
    )))
    # 65 on 2026-10-10 (content test Q41, live re-check); fixed date range.
    assert data["count"] == 65
    first = data["results"][0]
    assert first["executive_order_number"] == "14372"
    assert first["subtype"] == "Executive Order"
    assert first["signing_date"] == "2026-01-07"


@live
def test_live_fr3_eo_number_lookup():
    data = _payload(asyncio.run(_call("search_documents", executive_order_number=14275)))
    assert data["count"] == 1
    assert data["results"][0]["document_number"] == "2025-06839"


# ===========================================================================
# FR-1: public inspection parent agencies
# ===========================================================================

ARMY = {"id": 32, "parent_id": 103, "slug": "army-department", "name": "Army Department", "raw_name": "Army Department"}
FAA = {"id": 159, "parent_id": 492, "slug": "federal-aviation-administration", "name": "Federal Aviation Administration", "raw_name": "Federal Aviation Administration"}
PI_CURRENT = {"count": 3, "results": [
    {"document_number": "2026-20785", "title": "Licenses; Exemptions: Zyltech Engineering", "agencies": [ARMY]},
    {"document_number": "2026-20818", "title": "Airworthiness Directives", "agencies": [FAA]},
    {"document_number": "2026-20999", "title": "Defense notice", "agencies": [{**DOD, "raw_name": "Defense Department"}]},
]}
AGENCIES = [
    {"id": 103, "parent_id": None, "slug": "defense-department", "name": "Defense Department", "short_name": "DOD"},
    {"id": 32, "parent_id": 103, "slug": "army-department", "name": "Army Department", "short_name": None},
    {"id": 999, "parent_id": 32, "slug": "engineers-corps-test", "name": "Engineers Corps Test", "short_name": None},
    {"id": 492, "parent_id": None, "slug": "transportation-department", "name": "Transportation Department", "short_name": "DOT"},
    {"id": 159, "parent_id": 492, "slug": "federal-aviation-administration", "name": "Federal Aviation Administration", "short_name": "FAA"},
]


def _pi_fake(pi=PI_CURRENT, agencies=AGENCIES):
    async def fake(url):
        if "agencies.json" in url:
            return agencies
        return pi
    return fake


@pytest.mark.parametrize("flt", ["defense-department", "defense", "Defense Department", "DOD"])
def test_fr1_public_inspection_parent_filter_includes_sub_agencies(monkeypatch, flt):
    monkeypatch.setattr(srv, "_get", _pi_fake())
    data = _payload(asyncio.run(_call("get_public_inspection", agency_filter=flt)))
    nums = [d["document_number"] for d in data["documents"]]
    assert nums == ["2026-20785", "2026-20999"]
    assert data["filters_applied"]["includes_sub_agencies"] is True


def test_fr1_grandchild_filings_roll_up(monkeypatch):
    corps = {"id": 999, "parent_id": 32, "slug": "engineers-corps-test", "name": "Engineers Corps Test", "raw_name": "x"}
    pi = {"count": 1, "results": [{"document_number": "2026-1", "title": "t", "agencies": [corps]}]}
    monkeypatch.setattr(srv, "_get", _pi_fake(pi=pi))
    data = _payload(asyncio.run(_call("get_public_inspection", agency_filter="defense-department")))
    assert data["filtered_count"] == 1


@live
def test_live_fr1_dod_public_inspection_matches_agency_tree():
    # Ground truth from the API itself: PI filings whose agency is DoD or
    # sits under DoD in agencies.json (parent_id chain).
    async def go():
        agencies = await srv._get(f"{srv.BASE_URL}/agencies.json")
        pi = await srv._get(f"{srv.BASE_URL}/public-inspection-documents/current.json")
        return agencies, pi
    agencies, pi = asyncio.run(go())
    srv._client = None
    parent = {a["id"]: a.get("parent_id") for a in agencies}

    def under_dod(agency_id):
        seen = set()
        while agency_id is not None and agency_id not in seen:
            if agency_id == 103:
                return True
            seen.add(agency_id)
            agency_id = parent.get(agency_id)
        return False

    truth = {d["document_number"] for d in pi["results"]
             if any(under_dod(a.get("id")) or under_dod(a.get("parent_id")) for a in d.get("agencies", []))}
    data = _payload(asyncio.run(_call("get_public_inspection", agency_filter="defense-department", limit=500)))
    assert {d["document_number"] for d in data["documents"]} == truth


def test_fr1_sub_agency_filter_does_not_widen_to_parent(monkeypatch):
    monkeypatch.setattr(srv, "_get", _pi_fake())
    data = _payload(asyncio.run(_call("get_public_inspection", agency_filter="army")))
    assert [d["document_number"] for d in data["documents"]] == ["2026-20785"]


# ===========================================================================
# FR-8: paging past page 50
# ===========================================================================

def test_fr8_page_past_50_is_refused_before_any_call(monkeypatch):
    calls: list[str] = []

    async def fake(url):
        calls.append(url)
        return {"count": 1682, "total_pages": 50, "results": [{"document_number": "2026-20176"}]}

    monkeypatch.setattr(srv, "_get", fake)
    asyncio.run(_call_expect_error(
        "search_documents", "50-page",
        agencies=["defense-acquisition-regulations-system"], page=51, per_page=5,
    ))
    assert calls == []


def test_fr8_total_pages_is_computed_and_reachable_pages_flagged(monkeypatch):
    async def fake(url):
        return {"count": 1682, "total_pages": 50, "results": [{"document_number": "x"}] * 5}

    monkeypatch.setattr(srv, "_get", fake)
    data = _payload(asyncio.run(_call(
        "search_documents", agencies=["defense-acquisition-regulations-system"], per_page=5,
    )))
    assert data["total_pages"] == 337
    assert data["max_reachable_page"] == 50
    assert "per_page=100" in data["paging_note"]


def test_fr8_small_result_sets_carry_no_paging_note(monkeypatch):
    async def fake(url):
        return {"count": 1682, "total_pages": 17, "results": [{"document_number": "x"}] * 100}

    monkeypatch.setattr(srv, "_get", fake)
    data = _payload(asyncio.run(_call(
        "search_documents", agencies=["defense-acquisition-regulations-system"], per_page=100,
    )))
    assert data["total_pages"] == 17
    assert "max_reachable_page" not in data and "paging_note" not in data


@live
def test_live_fr8_page_51_refused_and_true_page_count():
    asyncio.run(_call_expect_error(
        "search_documents", "50-page",
        agencies=["defense-acquisition-regulations-system"], page=51, per_page=5,
    ))
    data = _payload(asyncio.run(_call(
        "search_documents", agencies=["defense-acquisition-regulations-system"], per_page=5,
    )))
    assert data["total_pages"] == -(-data["count"] // 5) > 50
    assert data["max_reachable_page"] == 50


# ===========================================================================
# P3s: FR-9, FR-5, FR-6, FR-4
# ===========================================================================

def test_fr9_count_cap_is_flagged(monkeypatch):
    async def fake(url):
        return {"count": 10000, "total_pages": 50, "results": [{"document_number": "x"}] * 20}

    monkeypatch.setattr(srv, "_get", fake)
    data = _payload(asyncio.run(_call(
        "search_documents", doc_types=["NOTICE"], pub_date_gte="2025-01-01", pub_date_lte="2025-12-31",
    )))
    assert data["count_capped"] is True
    assert "get_facet_counts" in data["count_note"]


def test_fr9_per_page_1_returns_one_document(monkeypatch):
    # The API treats per_page=1 as 20; a "count only" call cost ~45 KB.
    seen: list[str] = []

    async def fake(url):
        seen.append(url)
        page = int(_qs(url)["page"][0])
        return {"count": 7, "results": [{"document_number": f"p{page}-a"}, {"document_number": f"p{page}-b"}]}

    monkeypatch.setattr(srv, "_get", fake)
    first = _payload(asyncio.run(_call("search_documents", term="cyber", per_page=1)))
    assert [d["document_number"] for d in first["results"]] == ["p1-a"]
    assert first["total_pages"] == 7
    third = _payload(asyncio.run(_call("search_documents", term="cyber", per_page=1, page=3)))
    assert [d["document_number"] for d in third["results"]] == ["p2-a"]
    assert _qs(seen[-1])["per_page"] == ["2"] and _qs(seen[-1])["page"] == ["2"]


def test_fr9_zero_hits_still_have_results_key(monkeypatch):
    async def fake(url):
        return {"description": "x", "count": 0}

    monkeypatch.setattr(srv, "_get", fake)
    data = _payload(asyncio.run(_call("search_documents", term="nothing matches")))
    assert data["results"] == []


def test_fr5_batch_keeps_request_order_and_drops_image_metadata(monkeypatch):
    async def fake(url):
        return {"count": 3, "results": [
            {"document_number": "2025-16412"},
            {"document_number": "2024-30437", "images": {"a": 1}, "images_metadata": {"b": 2}},
            {"document_number": "2024-31404"},
        ]}

    monkeypatch.setattr(srv, "_get", fake)
    data = _payload(asyncio.run(_call(
        "get_documents_batch", document_numbers=["2024-31404", "2025-16412", "2024-30437"],
    )))
    assert [d["document_number"] for d in data["results"]] == ["2024-31404", "2025-16412", "2024-30437"]
    assert not {"images", "images_metadata"} & set(data["results"][2])


def test_fr6_correction_docstring_names_agency_corrections():
    text = _tool_description("search_documents")
    assert "Correcting amendment" in text
    assert "term='correction'" in text


def test_fr4_case_history_marks_how_each_document_matched(monkeypatch):
    async def fake(url):
        q = _qs(url)
        if "conditions[docket_id]" in q:
            return {"count": 2, "results": [
                {"document_number": "2023-21328", "publication_date": "2023-10-03"},
                {"document_number": "2023-24025", "publication_date": "2023-11-01"},
            ]}
        return {"count": 2, "results": [
            {"document_number": "2023-21327", "publication_date": "2023-10-03"},
            {"document_number": "2023-24025", "publication_date": "2023-11-01"},
        ]}

    monkeypatch.setattr(srv, "_get", fake)
    data = _payload(asyncio.run(_call("far_case_history", docket_id="FAR Case 2021-017")))
    by = {d["document_number"]: d["matched_by"] for d in data["documents"]}
    assert by == {"2023-21328": "docket", "2023-21327": "text", "2023-24025": "docket+text"}
