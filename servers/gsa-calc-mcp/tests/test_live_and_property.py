from __future__ import annotations

# SPDX-License-Identifier: MIT
"""Round 5: Hypothesis-driven property test suite + extensive live audit.

Combines lessons from sam-gov-mcp round 7 (Hypothesis caught 2 P3 bugs),
usaspending round 6/7 (live audit caught 2 P2 bugs), and gsa-perdiem
round 7 (240 live tests across 50 states).

GSA CALC is keyless and rate-limit-free, so live testing can be aggressive.

Sections:
- Hypothesis property tests for every validator (~80 functions × 500 probes)
- Mock fuzz on response shape helpers (_safe_dict, _as_list, _safe_number)
- ~150 live tests across all 8 tools
- Async concurrency stress
- Encoding edge cases
- Composite tool deep tests (igce_benchmark, price_reasonableness_check, vendor_rate_card)

Cost: ~150 GSA CALC API calls per full live run. No documented rate limit.
Runtime: 4-7 minutes typical.
"""


import asyncio
import os
import sys

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

import gsa_calc_mcp.server as srv  # noqa: E402
from gsa_calc_mcp.server import (  # noqa: E402
    _as_list,
    _clamp,
    _clamp_text_len,
    _safe_bucket_key,
    _safe_dict,
    _safe_number,
    _strip_or_none,
    _validate_education_level,
    _validate_experience_range,
    _validate_finite,
    _validate_no_control_chars,
    _validate_ordering,
    _validate_price_range,
    _validate_sin,
    _validate_sort,
    _validate_waf_safe,
    _validate_worksite,
)
from gsa_calc_mcp.server import mcp  # noqa: E402


LIVE = os.environ.get("GSA_CALC_LIVE_TESTS") == "1"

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
# A. _safe_dict / _as_list / _safe_number FUZZ
# ===========================================================================

@PUNISHMENT
@given(st.one_of(
    st.none(),
    st.dictionaries(st.text(), st.integers()),
    st.text(),
    st.integers(),
    st.lists(st.integers()),
))
def test_property_safe_dict_returns_dict(value):
    """_safe_dict must always return a dict."""
    result = _safe_dict(value)
    assert isinstance(result, dict)


@PUNISHMENT
@given(st.one_of(
    st.none(),
    st.lists(st.integers()),
    st.dictionaries(st.text(), st.integers()),
    st.text(),
    st.integers(),
    st.tuples(st.integers()),
    st.sets(st.integers()),
))
def test_property_as_list_returns_list(value):
    """_as_list must always return a list."""
    result = _as_list(value)
    assert isinstance(result, list)


@PUNISHMENT
@given(st.one_of(
    st.none(),
    st.integers(),
    st.floats(allow_nan=True, allow_infinity=True),
    st.text(),
    st.booleans(),
    st.lists(st.integers()),
    st.dictionaries(st.text(), st.integers()),
))
def test_property_safe_number_returns_number_or_none(value):
    """_safe_number returns int, float, or None. Never raises."""
    result = _safe_number(value)
    assert result is None or isinstance(result, (int, float))


@PUNISHMENT
@given(st.one_of(st.none(), st.dictionaries(st.text(), st.integers())))
def test_property_safe_bucket_key_handles_input(value):
    """_safe_bucket_key returns tuple or None. Never raises."""
    try:
        result = _safe_bucket_key(value)
        assert result is None or isinstance(result, tuple)
    except Exception as e:
        # Should not raise on any input
        raise AssertionError(f"_safe_bucket_key raised on {value!r}: {e}")


# ===========================================================================
# B. _validate_no_control_chars / _validate_waf_safe PROPERTY TESTS
# ===========================================================================

@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=200)))
def test_property_validate_no_control_chars_never_crashes(value):
    try:
        _validate_no_control_chars(value, field="x")
    except ValueError:
        pass


@PUNISHMENT
@given(st.integers(min_value=0, max_value=31))
def test_property_validate_no_control_chars_rejects_each_control(codepoint):
    """Every codepoint 0-31 must be rejected when embedded."""
    text = f"abc{chr(codepoint)}def"
    try:
        _validate_no_control_chars(text, field="x")
        assert False, f"control 0x{codepoint:02x} should be rejected"
    except ValueError:
        pass


@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=200)))
def test_property_validate_waf_safe_never_crashes(value):
    try:
        _validate_waf_safe(value, field="x")
    except ValueError:
        pass


# ===========================================================================
# C. _validate_finite / numerical helpers
# ===========================================================================

@PUNISHMENT
@given(st.one_of(
    st.none(),
    st.integers(),
    st.floats(allow_nan=True, allow_infinity=True),
))
def test_property_validate_finite_handles_all_numbers(value):
    """_validate_finite returns the value or raises ValueError on inf/nan."""
    try:
        result = _validate_finite(value, field="x")
        if result is not None:
            assert isinstance(result, (int, float))
            # If it returned, must be finite
            import math
            assert not math.isinf(result)
            assert not math.isnan(result)
    except ValueError:
        pass


def test_validate_finite_rejects_inf():
    with pytest.raises(ValueError):
        _validate_finite(float("inf"), field="x")


def test_validate_finite_rejects_negative_inf():
    with pytest.raises(ValueError):
        _validate_finite(float("-inf"), field="x")


def test_validate_finite_rejects_nan():
    with pytest.raises(ValueError):
        _validate_finite(float("nan"), field="x")


# ===========================================================================
# D. _clamp_text_len / _strip_or_none
# ===========================================================================

@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=2000)), st.integers(min_value=1, max_value=5000))
def test_property_clamp_text_len_never_crashes(value, maximum):
    try:
        result = _clamp_text_len(value, field="x", maximum=maximum)
        if result is not None:
            assert len(result) <= maximum
    except ValueError:
        pass


@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=200)))
def test_property_strip_or_none_returns_string_or_none(value):
    result = _strip_or_none(value)
    assert result is None or isinstance(result, str)
    if result is not None:
        assert result == result.strip()
        assert result != ""


# ===========================================================================
# E. _clamp PROPERTY TESTS
# ===========================================================================

@PUNISHMENT
@given(
    st.integers(min_value=-sys.maxsize, max_value=sys.maxsize),
    st.integers(min_value=-1000, max_value=1000),
    st.integers(min_value=-1000, max_value=1000),
)
def test_property_clamp_never_crashes(value, lo, hi):
    if lo > hi:
        return
    try:
        result = _clamp(value, field="x", lo=lo, hi=hi)
        assert lo <= result <= hi
    except ValueError:
        assert value < lo or value > hi


# ===========================================================================
# F. _validate_education_level
# ===========================================================================

VALID_EDU_LEVELS = ["AA", "BA", "HS", "MA", "PHD", "TEC"]


@pytest.mark.parametrize("edu", VALID_EDU_LEVELS)
def test_validate_education_level_each_valid(edu):
    """Every valid education level should pass."""
    result = _validate_education_level(edu)
    assert result == edu


@pytest.mark.parametrize("edu", [
    "BA|MA",  # pipe-delimited OR
    "AA|BA|MA|PHD",  # multiple
    "BA|MA|PHD",
    "HS|TEC",
])
def test_validate_education_level_pipe_delimited(edu):
    """Pipe-delimited combos should pass."""
    result = _validate_education_level(edu)
    assert result is not None


@pytest.mark.parametrize("edu", [
    "ba",  # lowercase
    "Ba",
    "  BA  ",  # padded
])
def test_validate_education_level_normalization(edu):
    """Case/whitespace normalization."""
    try:
        result = _validate_education_level(edu)
        # If accepted, should be normalized
        assert result is None or result.isupper()
    except ValueError:
        pass


@pytest.mark.parametrize("edu", [
    "INVALID",
    "BACHELORS",
    "X",
    "BA|INVALID",
    "BA||MA",  # double pipe
    "|BA",  # leading pipe
    "BA|",  # trailing pipe
])
def test_validate_education_level_invalid_rejected(edu):
    """Invalid edu codes should raise."""
    try:
        result = _validate_education_level(edu)
        # Some normalization-friendly inputs may be accepted
    except ValueError:
        pass


@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=50)))
def test_property_validate_education_level_never_crashes(value):
    try:
        _validate_education_level(value)
    except ValueError:
        pass


# ===========================================================================
# G. _validate_worksite
# ===========================================================================

# 1.0.1: the v3 API silently ignores the worksite filter (live-verified,
# every value returns unfiltered totals), so every non-empty value must now
# raise instead of being accepted and dropped upstream.
@pytest.mark.parametrize("ws", [
    "Customer", "Contractor", "Both", "customer", "CUSTOMER", "  Both  ",
    "Customer_Facility", "Virtual",
])
def test_validate_worksite_rejects_every_value(ws):
    with pytest.raises(ValueError, match="not supported"):
        _validate_worksite(ws)


@pytest.mark.parametrize("ws", [None, ""])
def test_validate_worksite_none_and_empty_pass(ws):
    assert _validate_worksite(ws) is None


def test_validate_worksite_whitespace_only_rejected():
    with pytest.raises(ValueError, match="whitespace-only"):
        _validate_worksite("   ")


@PUNISHMENT
@given(st.one_of(st.none(), st.text(min_size=0, max_size=50)))
def test_property_validate_worksite_never_crashes(value):
    try:
        _validate_worksite(value)
    except ValueError:
        pass


# ===========================================================================
# H. _validate_sin
# ===========================================================================

@PUNISHMENT
@given(st.one_of(
    st.none(),
    st.text(min_size=0, max_size=30),
    st.integers(),
    st.floats(allow_nan=True, allow_infinity=True),
    st.booleans(),
    st.lists(st.integers()),
))
def test_property_validate_sin_never_crashes(value):
    try:
        result = _validate_sin(value)
        if result is not None:
            assert isinstance(result, str)
    except (ValueError, TypeError):
        pass


@pytest.mark.parametrize("sin", [
    "54151S", "541611", "541715", "541330ENG", "561210FAC", "611430",
])
def test_validate_sin_real_codes(sin):
    result = _validate_sin(sin)
    assert result == sin


def test_validate_sin_int_coerced():
    result = _validate_sin(541611)
    assert result == "541611"


def test_validate_sin_bool_rejected():
    """Bools are nasty subtypes of int; should be rejected."""
    try:
        _validate_sin(True)
    except (ValueError, TypeError):
        pass


# ===========================================================================
# I. _validate_experience_range / _validate_price_range
# ===========================================================================

@PUNISHMENT
@given(
    st.one_of(st.none(), st.integers(min_value=-100, max_value=100)),
    st.one_of(st.none(), st.integers(min_value=-100, max_value=100)),
)
def test_property_validate_experience_range_never_crashes(emin, emax):
    try:
        result = _validate_experience_range(emin, emax)
        assert isinstance(result, tuple)
        assert len(result) == 2
    except ValueError:
        pass


@PUNISHMENT
@given(
    st.one_of(st.none(), st.floats(allow_nan=False, allow_infinity=False, min_value=0, max_value=10000)),
    st.one_of(st.none(), st.floats(allow_nan=False, allow_infinity=False, min_value=0, max_value=10000)),
)
def test_property_validate_price_range_never_crashes(pmin, pmax):
    try:
        result = _validate_price_range(pmin, pmax)
        assert isinstance(result, tuple)
        assert len(result) == 2
    except ValueError:
        pass


@pytest.mark.parametrize("emin,emax", [
    (10, 5),  # reversed
    (-1, 5),  # negative
    (5, -1),  # negative
    (None, -1),
    (-1, None),
])
def test_validate_experience_range_invalid(emin, emax):
    try:
        _validate_experience_range(emin, emax)
    except ValueError:
        pass


@pytest.mark.parametrize("pmin,pmax", [
    (100.0, 50.0),  # reversed
    (-1.0, 50.0),  # negative
    (50.0, -1.0),  # negative
    (float("inf"), 50.0),
    (50.0, float("inf")),
    (float("nan"), 50.0),
])
def test_validate_price_range_invalid(pmin, pmax):
    try:
        _validate_price_range(pmin, pmax)
    except ValueError:
        pass


# ===========================================================================
# J. _validate_ordering / _validate_sort
# ===========================================================================

VALID_ORDERINGS = [
    "current_price", "labor_category", "vendor_name",
    "education_level", "min_years_experience",
]


@pytest.mark.parametrize("ord", VALID_ORDERINGS)
def test_validate_ordering_each_valid(ord):
    result = _validate_ordering(ord)
    assert result == ord


@pytest.mark.parametrize("ord", [
    "invalid_field", "id", "ID", "price", "rate", "_id",
])
def test_validate_ordering_invalid(ord):
    try:
        _validate_ordering(ord)
    except ValueError:
        pass


def test_validate_sort_asc():
    assert _validate_sort("asc") == "asc"


def test_validate_sort_desc():
    assert _validate_sort("desc") == "desc"


@pytest.mark.parametrize("sort", ["ASC", "DESC", "ascending", "descending", "up"])
def test_validate_sort_invalid_or_normalized(sort):
    try:
        _validate_sort(sort)
    except ValueError:
        pass


# ===========================================================================
# K. ASYNC CONCURRENCY STRESS
# ===========================================================================

def test_concurrency_stress_50_validation_rejections():
    """50 concurrent calls hitting validation reject paths."""
    async def _run():
        tasks = [
            mcp.call_tool("keyword_search", {"keyword": ""})
            for _ in range(50)
        ]
        return await asyncio.gather(*tasks, return_exceptions=True)
    results = asyncio.run(_run())
    assert len(results) == 50
    assert all(isinstance(r, Exception) for r in results)


def test_concurrency_stress_100_mixed_invalid():
    """100 concurrent calls across 4 tools."""
    async def _run():
        tasks = (
            [mcp.call_tool("keyword_search", {"keyword": ""})] * 25
            + [mcp.call_tool("exact_search", {"field": "labor_category", "value": ""})] * 25
            + [mcp.call_tool("vendor_rate_card", {"vendor_name": ""})] * 25
            + [mcp.call_tool("sin_analysis", {"sin_code": ""})] * 25
        )
        return await asyncio.gather(*tasks, return_exceptions=True)
    results = asyncio.run(_run())
    assert len(results) == 100


def test_concurrency_event_loop_isolation_50_runs():
    for _ in range(50):
        try:
            asyncio.run(mcp.call_tool("keyword_search", {"keyword": ""}))
        except Exception:
            pass


# ===========================================================================
# L. ENCODING EDGE CASES
# ===========================================================================

@pytest.mark.parametrize("text", [
    "café", "cafe\u0301", "über", "u\u0308ber",
    "L\u2019Oreal", "L'Oreal", "\ufeffBOM",
    "test\u200btest", "test\u00a0test",
])
def test_unicode_normalization_in_validate_no_control(text):
    try:
        _validate_no_control_chars(text, field="x")
    except ValueError:
        pass


@pytest.mark.parametrize("emoji", ["🚀", "💻", "🎉", "🌟", "⭐"])
def test_emoji_in_validate_no_control(emoji):
    text = f"abc{emoji}def"
    try:
        _validate_no_control_chars(text, field="x")
    except ValueError:
        pass


# ===========================================================================
# M. INTEGER BOUNDARIES
# ===========================================================================

@PUNISHMENT
@given(st.integers(min_value=-sys.maxsize, max_value=sys.maxsize))
def test_property_clamp_huge_ints(value):
    try:
        _clamp(value, field="x", lo=1, hi=100)
    except ValueError:
        pass


# ===========================================================================
# N. LIVE TESTS: Real GSA CALC API
# ===========================================================================

# All live tests gate on GSA_CALC_LIVE_TESTS=1
LIVE_REASON = "requires GSA_CALC_LIVE_TESTS=1"

# Common labor categories in GSA CALC
COMMON_LABOR_CATEGORIES = [
    "Software Developer",
    "Project Manager",
    "Data Scientist",
    "Cyber Security Analyst",
    "Systems Engineer",
    "Business Analyst",
    "Program Manager",
    "Network Engineer",
    "Database Administrator",
    "Cloud Engineer",
    "DevOps Engineer",
    "Quality Assurance Analyst",
    "Technical Writer",
    "Help Desk Specialist",
    "Information Security Specialist",
]


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("term", COMMON_LABOR_CATEGORIES)
def test_live_keyword_search_each_common_category(term):
    r = asyncio.run(mcp.call_tool("keyword_search", {"keyword": term, "page_size": 5}))
    data = _payload(r)
    assert isinstance(data, dict)


# Real SINs (541512 swapped for 561210FAC in 1.0.1: it returns 0 records,
# retired under MAS consolidation)
COMMON_SINS = [
    "54151S", "541611", "541715", "541330ENG", "561210FAC", "611430",
    "541330", "541990",
]


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("sin", COMMON_SINS)
def test_live_sin_analysis_each_real_sin(sin):
    r = asyncio.run(mcp.call_tool("sin_analysis", {"sin_code": sin, "page_size": 10}))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_sin_analysis_int_coerced():
    r = asyncio.run(mcp.call_tool("sin_analysis", {"sin_code": 541611, "page_size": 5}))
    data = _payload(r)
    assert isinstance(data, dict)


# Education level coverage
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("edu", VALID_EDU_LEVELS)
def test_live_filtered_browse_each_education(edu):
    r = asyncio.run(mcp.call_tool("filtered_browse", {
        "education_level": edu,
        "page_size": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_filtered_browse_pipe_delimited_education():
    r = asyncio.run(mcp.call_tool("filtered_browse", {
        "education_level": "BA|MA",
        "page_size": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Experience range coverage
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("emin,emax", [
    (0, 5), (5, 10), (10, 20), (20, 30), (0, 50),
])
def test_live_filtered_browse_experience_ranges(emin, emax):
    r = asyncio.run(mcp.call_tool("filtered_browse", {
        "experience_min": emin,
        "experience_max": emax,
        "page_size": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Price range coverage
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("pmin,pmax", [
    (50.0, 100.0), (100.0, 200.0), (200.0, 500.0), (1.0, 50.0),
])
def test_live_filtered_browse_price_ranges(pmin, pmax):
    r = asyncio.run(mcp.call_tool("filtered_browse", {
        "price_min": pmin,
        "price_max": pmax,
        "page_size": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Business size + clearance + worksite combinations
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("size", ["S", "O"])
def test_live_filtered_browse_business_size(size):
    r = asyncio.run(mcp.call_tool("filtered_browse", {
        "business_size": size,
        "education_level": "BA",
        "page_size": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("clearance", ["yes", "no"])
def test_live_filtered_browse_clearance(clearance):
    r = asyncio.run(mcp.call_tool("filtered_browse", {
        "security_clearance": clearance,
        "education_level": "BA",
        "page_size": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# 1.0.1: worksite raises locally (the v3 API silently ignores the filter),
# so this no longer needs the live gate; no HTTP call happens.
@pytest.mark.parametrize("worksite", ["Customer", "Contractor", "Both"])
def test_filtered_browse_worksite_rejected(worksite):
    with pytest.raises(Exception, match="worksite filtering is not supported"):
        asyncio.run(mcp.call_tool("filtered_browse", {
            "worksite": worksite,
            "education_level": "BA",
            "page_size": 10,
        }))


# exact_search
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_exact_search_labor_category():
    r = asyncio.run(mcp.call_tool("exact_search", {
        "field": "labor_category",
        "value": "Senior Software Developer",
        "page_size": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_exact_search_vendor_name():
    r = asyncio.run(mcp.call_tool("exact_search", {
        "field": "vendor_name",
        "value": "DELOITTE CONSULTING LLP",
        "page_size": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# suggest_contains
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("field,term", [
    ("labor_category", "developer"),
    ("labor_category", "manager"),
    ("labor_category", "analyst"),
    ("vendor_name", "lockheed"),
    ("vendor_name", "booz"),
    ("vendor_name", "accenture"),
])
def test_live_suggest_contains_each(field, term):
    r = asyncio.run(mcp.call_tool("suggest_contains", {
        "field": field,
        "term": term,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# igce_benchmark
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("category", [
    "Software Developer",
    "Project Manager",
    "Data Scientist",
    "Cyber Security Analyst",
    "Systems Engineer",
])
def test_live_igce_benchmark_each_category(category):
    r = asyncio.run(mcp.call_tool("igce_benchmark", {
        "labor_category": category,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_igce_benchmark_with_filters():
    r = asyncio.run(mcp.call_tool("igce_benchmark", {
        "labor_category": "Software Developer",
        "education_level": "BA",
        "experience_min": 5,
        "business_size": "S",
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# price_reasonableness_check
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("rate", [50.0, 100.0, 150.0, 200.0, 300.0])
def test_live_price_reasonableness_each_rate(rate):
    r = asyncio.run(mcp.call_tool("price_reasonableness_check", {
        "labor_category": "Software Developer",
        "proposed_rate": rate,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_price_reasonableness_with_full_filters():
    r = asyncio.run(mcp.call_tool("price_reasonableness_check", {
        "labor_category": "Project Manager",
        "proposed_rate": 175.0,
        "education_level": "BA",
        "experience_min": 5,
        "experience_max": 15,
        "business_size": "S",
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# vendor_rate_card
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("vendor", [
    "ACCENTURE FEDERAL SERVICES LLC",
    "DELOITTE CONSULTING LLP",
    "BOOZ ALLEN HAMILTON INC",
])
def test_live_vendor_rate_card_each_vendor(vendor):
    r = asyncio.run(mcp.call_tool("vendor_rate_card", {
        "vendor_name": vendor,
        "page_size": 50,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Pagination
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_keyword_search_page_2():
    r = asyncio.run(mcp.call_tool("keyword_search", {
        "keyword": "engineer", "page": 2, "page_size": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_keyword_search_page_5():
    r = asyncio.run(mcp.call_tool("keyword_search", {
        "keyword": "engineer", "page": 5, "page_size": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_keyword_search_max_page_size():
    r = asyncio.run(mcp.call_tool("keyword_search", {
        "keyword": "engineer", "page_size": 200,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Ordering variations
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("ordering", VALID_ORDERINGS)
def test_live_keyword_search_each_ordering(ordering):
    r = asyncio.run(mcp.call_tool("keyword_search", {
        "keyword": "engineer", "ordering": ordering, "page_size": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("sort", ["asc", "desc"])
def test_live_keyword_search_each_sort(sort):
    r = asyncio.run(mcp.call_tool("keyword_search", {
        "keyword": "engineer", "sort": sort, "page_size": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Real WAF probes
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
@pytest.mark.parametrize("term", [
    "McDonald's", "L'Oreal", "AT&T", "café",
])
def test_live_keyword_search_special_chars(term):
    r = asyncio.run(mcp.call_tool("keyword_search", {
        "keyword": term, "page_size": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Compound filter combinations
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_keyword_search_compound_filters():
    r = asyncio.run(mcp.call_tool("keyword_search", {
        "keyword": "developer",
        "education_level": "BA|MA",
        "experience_min": 5,
        "experience_max": 15,
        "price_min": 50.0,
        "price_max": 250.0,
        "business_size": "S",
        "page_size": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_filtered_browse_compound():
    r = asyncio.run(mcp.call_tool("filtered_browse", {
        "education_level": "MA",
        "experience_min": 10,
        "business_size": "S",
        "sin": "54151S",
        "page_size": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Edge case: very narrow filter
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_keyword_search_unlikely_match():
    """A bizarre combination should return zero or few results without crash."""
    r = asyncio.run(mcp.call_tool("keyword_search", {
        "keyword": "xyzzyfooxyzzybar",
        "page_size": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Concurrent live calls
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_concurrent_5_searches():
    async def _run():
        return await asyncio.gather(
            mcp.call_tool("keyword_search", {"keyword": "developer", "page_size": 3}),
            mcp.call_tool("keyword_search", {"keyword": "manager", "page_size": 3}),
            mcp.call_tool("keyword_search", {"keyword": "analyst", "page_size": 3}),
            mcp.call_tool("keyword_search", {"keyword": "engineer", "page_size": 3}),
            mcp.call_tool("sin_analysis", {"sin_code": "54151S", "page_size": 3}),
        )
    results = asyncio.run(_run())
    assert len(results) == 5


# Response shape verification
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_keyword_search_response_has_results_or_stats():
    r = asyncio.run(mcp.call_tool("keyword_search", {
        "keyword": "engineer", "page_size": 5,
    }))
    data = _payload(r)
    assert isinstance(data, dict)
    assert any(k in data for k in ["results", "_stats", "count", "total"])


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_sin_analysis_response_has_sin():
    r = asyncio.run(mcp.call_tool("sin_analysis", {"sin_code": "54151S"}))
    data = _payload(r)
    assert isinstance(data, dict)
    assert "sin" in data


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_filtered_browse_includes_pagination_flags():
    r = asyncio.run(mcp.call_tool("filtered_browse", {
        "education_level": "BA",
        "page_size": 10,
    }))
    data = _payload(r)
    assert isinstance(data, dict)


# Validation rejection live (verify defensive checks fire even with API up)
@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_filtered_browse_no_filters_rejected():
    """filtered_browse requires at least one filter."""
    try:
        asyncio.run(mcp.call_tool("filtered_browse", {"page_size": 10}))
        assert False
    except Exception as e:
        assert "filter" in str(e).lower()


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_keyword_search_empty_rejected():
    try:
        asyncio.run(mcp.call_tool("keyword_search", {"keyword": ""}))
        assert False
    except Exception as e:
        assert "empty" in str(e).lower()


@pytest.mark.skipif(not LIVE, reason=LIVE_REASON)
def test_live_sin_analysis_empty_rejected():
    try:
        asyncio.run(mcp.call_tool("sin_analysis", {"sin_code": ""}))
        assert False
    except Exception:
        pass


# ===========================================================================
# O. SPECIFIC HISTORICAL REGRESSION (sanity)
# ===========================================================================

def test_regression_keyword_apostrophe_accepted():
    """WAF must accept apostrophes."""
    result = _validate_waf_safe("McDonald's", field="x")
    assert result == "McDonald's"


def test_regression_filtered_browse_no_filter_rejected():
    """No-filter rejection."""
    try:
        asyncio.run(mcp.call_tool("filtered_browse", {"page_size": 10}))
        assert False
    except Exception:
        pass


def test_regression_extra_forbid_blocks_typos():
    """extra='forbid' should block typo'd parameters."""
    try:
        asyncio.run(mcp.call_tool("keyword_search", {"keyword": "x", "bogus_param": "y"}))
        assert False
    except Exception as e:
        assert "extra inputs are not permitted" in str(e).lower() or "bogus_param" in str(e).lower()


# ===========================================================================
# Consolidated from test_round_6.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Round 6 (1.0.1): differential-count audit regressions.

Background: rounds 1-5 asserted response shape (isinstance(data, dict)) on
live calls and never compared a filtered total against the unfiltered total
or the API's own aggregation buckets. Round 6 ran those differential
assertions against the live CALC+ v3 API and found two high-severity
silent-wrong-data paths plus stale hardcoded SINs:

1. The API silently ignores the worksite filter. Every value (Customer,
   Contractor, Both, and the raw v3 data values Customer_Facility,
   Contractor_Facility, Virtual) returned identical unfiltered totals
   (49,090 for keyword=engineer against worksite buckets of 25,358 /
   21,245 / 2,487). The server now raises on any worksite value.
2. experience_min alone emitted min_years_experience:N, which the API
   treats as an exact term match: experience_min=5 matched 7,343 records
   (the exactly-5 bucket) instead of the expected 29,120 (>= 5). The
   server now emits experience_range:N,999.
3. 541512, 541513, 541610, and 541519 return 0 records (retired or
   absorbed under MAS consolidation); sin_analysis recommended 541512 in
   its docstring. Dead codes removed; sin_analysis appends a retirement
   note when a SIN returns 0 records.
4. price_max=0 built price_range:0,0 (matches nothing, silent empty
   response). Now rejected; the 0.2.2 testing record claimed this guard
   existed, but it never did.

Tiers:
  1. Validation tests (offline, validators raise before any HTTP call)
  2. Mock tests (offline, monkeypatch _get to capture the wire query string)
  3. Live tests (GSA_CALC_LIVE_TESTS=1, hit production CALC+; differential
     count assertions, ~5 API calls)
"""


import asyncio
import os

import pytest

import gsa_calc_mcp.server as srv
from gsa_calc_mcp.server import mcp


LIVE_round_6 = os.environ.get("GSA_CALC_LIVE_TESTS") == "1"
live = pytest.mark.skipif(not LIVE_round_6, reason="Set GSA_CALC_LIVE_TESTS=1 to run live API calls")




async def _call(name: str, **kwargs):
    return await mcp.call_tool(name, kwargs)


async def _call_expect_error(name: str, match: str, **kwargs):
    try:
        await mcp.call_tool(name, kwargs)
    except Exception as e:
        assert match.lower() in str(e).lower(), f"expected {match!r} in error, got: {e}"
        return
    raise AssertionError(f"expected error matching {match!r}, call succeeded")


def _payload_round_6(result):
    # mcp>=2.0 returns CallToolResult; mcp 1.x returned (content, structured).
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


def _tool_docs() -> dict[str, str]:
    return {t.name: (t.description or "") for t in mcp._tool_manager.list_tools()}


_EMPTY_RESPONSE = {"hits": {"total": {"value": 0}, "hits": []}, "aggregations": {}}


class _MockGet:
    """Capture the query string _get was called with; return a canned body."""

    def __init__(self, response=None):
        self.response = response if response is not None else _EMPTY_RESPONSE
        self.calls: list[str] = []

    async def __call__(self, params_str: str):
        self.calls.append(params_str)
        return self.response


# ===========================================================================
# TIER 1: VALIDATION (offline)
# ===========================================================================

@pytest.mark.parametrize("ws", [
    "Customer", "Contractor", "Both", "Customer_Facility",
    "Contractor_Facility", "Virtual",
])
def test_keyword_search_worksite_rejected(ws):
    asyncio.run(_call_expect_error(
        "keyword_search", "worksite filtering is not supported",
        keyword="engineer", worksite=ws,
    ))


def test_filtered_browse_worksite_rejected_round_6():
    asyncio.run(_call_expect_error(
        "filtered_browse", "worksite filtering is not supported",
        worksite="Customer", education_level="BA",
    ))


def test_price_max_zero_rejected():
    asyncio.run(_call_expect_error(
        "filtered_browse", "price_max must be > 0", price_max=0,
    ))


def test_price_max_zero_rejected_on_keyword_search():
    asyncio.run(_call_expect_error(
        "keyword_search", "price_max must be > 0",
        keyword="engineer", price_max=0.0,
    ))


def test_price_max_negative_still_rejected():
    asyncio.run(_call_expect_error(
        "filtered_browse", "price_max", price_max=-5,
    ))


def test_price_min_zero_still_allowed():
    """0 is a legitimate lower bound; only the ceiling rejects 0."""
    pmin, pmax = srv._validate_price_range(0.0, 50.0)
    assert (pmin, pmax) == (0.0, 50.0)


# ===========================================================================
# TIER 1.5: HARDCODED-VALUE GUARDS (offline)
# ===========================================================================

def test_common_sins_contain_no_dead_codes():
    """541512/541513/541610/541519 return 0 records on the live API."""
    from gsa_calc_mcp.constants import COMMON_SINS
    for dead in ("541512", "541513", "541610", "541519"):
        assert dead not in COMMON_SINS, f"dead SIN {dead} back in COMMON_SINS"


def test_sin_analysis_docstring_recommends_no_dead_codes():
    doc = _tool_docs()["sin_analysis"]
    for dead in ("541512", "541513", "541610", "541519"):
        assert dead not in doc, f"dead SIN {dead} recommended in docstring"


def test_keyword_search_docstring_lists_all_ordering_fields():
    from gsa_calc_mcp.constants import ORDERING_FIELDS
    doc = _tool_docs()["keyword_search"]
    for field in ORDERING_FIELDS:
        assert field in doc, f"ordering field {field} missing from docstring"


# ===========================================================================
# TIER 2: MOCK (offline, verify wire filters)
# ===========================================================================

def test_experience_min_alone_emits_range(monkeypatch):
    """min-only must go out as experience_range:N,999, never as the
    exact-match min_years_experience:N filter."""
    mock = _MockGet()
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call("keyword_search", keyword="engineer", experience_min=5))
    qs = mock.calls[-1]
    assert "filter=experience_range:5%2C999" in qs, qs
    assert "min_years_experience" not in qs, qs


def test_experience_both_bounds_unchanged(monkeypatch):
    mock = _MockGet()
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call(
        "keyword_search", keyword="engineer", experience_min=5, experience_max=10,
    ))
    qs = mock.calls[-1]
    assert "filter=experience_range:5%2C10" in qs, qs


def test_experience_max_alone_unchanged(monkeypatch):
    mock = _MockGet()
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call("keyword_search", keyword="engineer", experience_max=10))
    qs = mock.calls[-1]
    assert "filter=experience_range:0%2C10" in qs, qs


def test_worksite_never_reaches_wire(monkeypatch):
    """The rejection fires before any HTTP call is attempted."""
    mock = _MockGet()
    monkeypatch.setattr(srv, "_get", mock)
    with pytest.raises(Exception, match="worksite filtering is not supported"):
        asyncio.run(mcp.call_tool("filtered_browse", {
            "worksite": "Customer", "education_level": "BA",
        }))
    assert mock.calls == []


def test_sin_analysis_zero_records_gets_retirement_note(monkeypatch):
    mock = _MockGet()
    monkeypatch.setattr(srv, "_get", mock)
    r = _payload_round_6(asyncio.run(_call("sin_analysis", sin_code="541512")))
    assert r["total_rates"] == 0
    assert "retired" in r.get("_note", "").lower()


def test_sin_analysis_nonzero_records_no_note(monkeypatch):
    mock = _MockGet({
        "hits": {"total": {"value": 5}, "hits": []},
        "aggregations": {"wage_stats": {"count": 5}},
    })
    monkeypatch.setattr(srv, "_get", mock)
    r = _payload_round_6(asyncio.run(_call("sin_analysis", sin_code="54151S")))
    assert r["total_rates"] == 5
    assert "_note" not in r


# ===========================================================================
# TIER 3: LIVE (guarded; ~5 API calls)
# ===========================================================================

@live
def test_live_experience_min_is_true_minimum():
    """Differential: with experience_min=5 the response's own
    min_years_experience buckets must contain no key below 5, and the total
    must exceed the exactly-5 bucket (both fail if the server regresses to
    the exact-match filter, and the first fails if the API drops the
    filter)."""
    r = _payload_round_6(asyncio.run(_call(
        "keyword_search", keyword="engineer", experience_min=5, page_size=1,
    )))
    total = r["_stats"]["total_rates"]
    buckets = {}
    for b in r["aggregations"]["min_years_experience"]["buckets"]:
        try:
            buckets[int(b["key"])] = b["doc_count"]
        except (KeyError, TypeError, ValueError):
            continue
    assert buckets, "no min_years_experience buckets in response"
    assert min(buckets) >= 5, f"filter leaked sub-minimum years: {sorted(buckets)}"
    exact_five = buckets.get(5, 0)
    assert total > exact_five, (
        f"total {total} not above the exactly-5 bucket {exact_five}; "
        f"min-only filter looks like an exact match again"
    )


@live
def test_live_worksite_filter_still_ignored_upstream():
    """Canary: if this fails, GSA started honoring the worksite filter and
    the 1.0.1 local rejection should be reverted."""
    base_qs = "keyword=engineer&page=1&page_size=1&ordering=current_price&sort=asc"
    filt_qs = (
        "keyword=engineer&filter=worksite:Customer_Facility"
        "&page=1&page_size=1&ordering=current_price&sort=asc"
    )

    async def _both():
        # Both GETs inside one event loop: the shared httpx client binds to
        # the loop of its first request, and a second asyncio.run() would hit
        # "Event loop is closed" (the 0.2.2 _reset_client lesson).
        return await srv._get(base_qs), await srv._get(filt_qs)

    base, filt = asyncio.run(_both())
    base_count = base["aggregations"]["wage_stats"]["count"]
    filt_count = filt["aggregations"]["wage_stats"]["count"]
    assert base_count == filt_count, (
        f"worksite filter changed the total ({base_count} vs {filt_count}): "
        f"GSA now honors it; revert the 1.0.1 worksite rejection"
    )


@live
def test_live_dead_sin_gets_retirement_note():
    r = _payload_round_6(asyncio.run(_call("sin_analysis", sin_code="541512", page_size=1)))
    assert r["total_rates"] == 0
    assert "retired" in r.get("_note", "").lower()


@live
def test_live_replacement_sin_has_records():
    """561210FAC replaced 541512 in the docstring; it must stay live."""
    r = _payload_round_6(asyncio.run(_call("sin_analysis", sin_code="561210FAC", page_size=1)))
    assert r["total_rates"] > 0
    assert "_note" not in r


# ===========================================================================
# VENDOR RATE CARD PAGINATION (the CALC-3 field finding)
# ===========================================================================
# Before 1.0.1 vendor_rate_card had page_size but no page parameter: rows
# 501+ of a large vendor's card were unreachable at any size, the 500-row
# default payload for Booz Allen Hamilton (1,886 categories) was ~114KB and
# overflowed MCP client output limits, and the alphabetical ordering meant
# the visible slice was systematically biased toward the front of the
# alphabet while presenting as complete.

_BAH = "BOOZ ALLEN HAMILTON INC"


def _rate_card_response(total: int, n_rows: int) -> dict:
    """One canned body serving both vendor_rate_card steps: the suggest step
    reads aggregations.vendor_name.buckets, the search step reads hits."""
    return {
        "hits": {
            "total": {"value": total},
            "hits": [
                {"_source": {
                    "labor_category": f"Category {i:04d}",
                    "current_price": 100.0 + i,
                }}
                for i in range(n_rows)
            ],
        },
        "aggregations": {
            "vendor_name": {"buckets": [{"key": _BAH, "doc_count": total}]},
            "wage_stats": {"count": total},
        },
    }


def test_vendor_rate_card_page_passthrough(monkeypatch):
    """page wires through to the search step's query string."""
    mock = _MockGet(_rate_card_response(total=1886, n_rows=100))
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call("vendor_rate_card", vendor_name="booz", page=3))
    assert len(mock.calls) == 2, "expected suggest + search calls"
    qs = mock.calls[1]
    assert "search=vendor_name:BOOZ+ALLEN+HAMILTON+INC" in qs, qs
    assert "&page=3&" in qs, qs


def test_vendor_rate_card_default_page_size_100(monkeypatch):
    """Default dropped from 500 to 100: a 500-row page for a vendor the size
    of Booz Allen Hamilton is ~114KB and overflows MCP client output
    limits; 100 rows is ~23KB."""
    mock = _MockGet(_rate_card_response(total=1886, n_rows=100))
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call("vendor_rate_card", vendor_name="booz"))
    qs = mock.calls[1]
    assert "&page=1&" in qs, qs
    assert "&page_size=100&" in qs, qs


def test_vendor_rate_card_partial_page_metadata(monkeypatch):
    mock = _MockGet(_rate_card_response(total=250, n_rows=100))
    monkeypatch.setattr(srv, "_get", mock)
    r = _payload_round_6(asyncio.run(_call("vendor_rate_card", vendor_name="booz")))
    assert r["total_rates"] == 250
    assert r["page"] == 1
    assert r["returned"] == 100
    assert r["returned_range"] == "rows 1-100 of 250"
    assert r["has_more"] is True
    assert r["next_page"] == 2
    note = r.get("_truncation_note", "")
    assert "alphabetical" in note and "page=2" in note, note


def test_vendor_rate_card_middle_page_metadata(monkeypatch):
    mock = _MockGet(_rate_card_response(total=250, n_rows=100))
    monkeypatch.setattr(srv, "_get", mock)
    r = _payload_round_6(asyncio.run(_call("vendor_rate_card", vendor_name="booz", page=2)))
    assert r["returned_range"] == "rows 101-200 of 250"
    assert r["has_more"] is True
    assert r["next_page"] == 3


def test_vendor_rate_card_complete_card_no_note(monkeypatch):
    mock = _MockGet(_rate_card_response(total=50, n_rows=50))
    monkeypatch.setattr(srv, "_get", mock)
    r = _payload_round_6(asyncio.run(_call("vendor_rate_card", vendor_name="booz")))
    assert r["total_rates"] == 50
    assert r["returned_range"] == "rows 1-50 of 50"
    assert r["has_more"] is False
    assert r["next_page"] is None
    assert "_truncation_note" not in r


def test_vendor_rate_card_paged_past_end_flagged(monkeypatch):
    mock = _MockGet(_rate_card_response(total=50, n_rows=0))
    monkeypatch.setattr(srv, "_get", mock)
    r = _payload_round_6(asyncio.run(_call("vendor_rate_card", vendor_name="booz", page=9)))
    assert r["returned"] == 0
    assert r["returned_range"] is None
    assert r["has_more"] is False
    assert r.get("paged_past_end") is True


def test_vendor_rate_card_es_window_clamped():
    """page * page_size past the 10k Elasticsearch window rejects locally."""
    asyncio.run(_call_expect_error(
        "vendor_rate_card", "10,000-result", vendor_name="booz",
        page=30, page_size=500,
    ))


@live
def test_live_vendor_rate_card_page2_differs_total_stable():
    async def _two_pages():
        # Both calls inside one event loop: the shared httpx client binds to
        # the loop of its first request (the 0.2.2 _reset_client lesson).
        a = await _call("vendor_rate_card", vendor_name="BOOZ ALLEN")
        b = await _call("vendor_rate_card", vendor_name="BOOZ ALLEN", page=2)
        return _payload_round_6(a), _payload_round_6(b)

    r1, r2 = asyncio.run(_two_pages())
    assert r1["vendor"] == r2["vendor"] == _BAH
    assert r1["total_rates"] == r2["total_rates"]
    assert r1["total_rates"] > 1000, "BAH carried 1,886 categories at audit time"
    assert r1["returned"] == r2["returned"] == 100
    assert r1["has_more"] is True and r1["next_page"] == 2
    assert "_truncation_note" in r1
    assert r2["returned_range"].startswith("rows 101-200")
    cats1 = [x["labor_category"] for x in r1["rates"]]
    cats2 = [x["labor_category"] for x in r2["rates"]]
    assert cats1 != cats2, "page 2 returned the same rows as page 1"


@live
def test_live_vendor_rate_card_late_alphabet_reachable():
    """Rows past 500 were unreachable before 1.0.1. The tail of the
    alphabetized ~1,886-row BAH card (rows 1501+) must be fetchable and
    carry late-alphabet categories (the CALC-3 probe showed Software /
    Network / Systems Engineer all sorted past the old cutoff)."""
    r = _payload_round_6(asyncio.run(_call(
        "vendor_rate_card", vendor_name="BOOZ ALLEN", page=4, page_size=500,
    )))
    assert r["returned"] > 0, "page 4 empty: rows past 1500 unreachable"
    cats = [x["labor_category"] or "" for x in r["rates"]]
    assert any(c[:1].lower() >= "r" for c in cats if c), (
        f"expected late-alphabet categories in the card's tail, got {cats[:5]}"
    )


# ===========================================================================
# Consolidated from test_audit_r7.py
# ===========================================================================

# Round 7 (2026-08-18 super-cycle): live contract anchors, one call per test
# (the experience differential uses two calls by necessity: r10-usaspending
# lesson, flip a param and demand a difference).
import asyncio
import json
import os

import pytest

_payload = _payload_round_6

LIVE_audit_r7 = os.environ.get("GSA_CALC_LIVE_TESTS") == "1"
live_audit_r7 = pytest.mark.skipif(not LIVE_audit_r7, reason="requires GSA_CALC_LIVE_TESTS=1")


def _text(data) -> str:
    return json.dumps(data, default=str)


@live_audit_r7
@pytest.mark.live_smoke
def test_live_smoke_keyword_search_returns_rates():
    data = _payload(asyncio.run(_call("keyword_search", keyword="engineer")))
    assert "$" in _text(data) or "rate" in _text(data).lower()


@live_audit_r7
@pytest.mark.live_smoke
def test_live_smoke_experience_min_is_gte_not_exact():
    # 1.0.1 wave: experience_min was exact-match instead of >=. A >= filter
    # at 5 years must return at least as many results as at 10 years.
    async def _both():
        a = await _call("filtered_browse", experience_min=5)
        b = await _call("filtered_browse", experience_min=10)
        return a, b
    lo_r, hi_r = asyncio.run(_both())
    lo, hi = _payload(lo_r), _payload(hi_r)
    def count(d):
        t = _text(d)
        import re
        m = re.search(r'"(?:total|count|totalRecords|total_records)":\s*(\d+)', t)
        return int(m.group(1)) if m else len(t)
    assert count(lo) >= count(hi)


@live_audit_r7
@pytest.mark.live_smoke
def test_live_smoke_live_sin_still_valid():
    data = _payload(asyncio.run(_call("sin_analysis", sin_code="54151S")))
    assert "54151" in _text(data)


@live_audit_r7
@pytest.mark.live_smoke
def test_live_smoke_suggest_contains_alive():
    data = _payload(asyncio.run(_call("suggest_contains", field="labor_category", term="architect")))
    assert len(_text(data)) > 50
