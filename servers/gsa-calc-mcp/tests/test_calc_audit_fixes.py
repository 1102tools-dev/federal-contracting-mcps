"""Regression tests for CALC-1 (ReDoS in _population_scope) and CALC-4 (non-int bucket doc_count)."""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest

from gsa_calc_mcp import server


def test_calc1_population_scope_wildcard_no_redos():
    """Pathological wildcard keyword must complete in milliseconds (linear time)."""
    evil_keyword = "a*" * 30 + "b"
    data = {
        "aggregations": {
            "labor_category": {
                "sum_other_doc_count": 0,
                "doc_count_error_upper_bound": 0,
                "buckets": [
                    {"key": "a" * 60, "doc_count": 5},
                    {"key": "A" * 35 + "B", "doc_count": 3},
                ],
            },
            "wage_stats": {"count": 8},
        }
    }
    started = time.perf_counter()
    scope = server._population_scope(data, evil_keyword)
    elapsed = time.perf_counter() - started
    assert elapsed < 0.2, f"_population_scope took {elapsed:.3f}s (possible ReDoS)"
    assert scope["off_title_matches_detected"] is True
    assert scope["off_title_examples"] == [{"title": "a" * 60, "count": 5}]


def test_calc1_wildcard_match_semantics():
    assert server._wildcard_match("senior*engineer", "Senior Systems Engineer II") is True
    assert server._wildcard_match("senior**engineer*", "SENIOR ENGINEER") is True
    assert server._wildcard_match("engineer*senior", "Senior Systems Engineer") is False
    assert server._wildcard_match("***", "anything") is True
    assert server._wildcard_match("analyst", "Data Analyst") is True


def test_calc4_literal_colon_exact_match_guards_non_int_bucket_count():
    """Non-int doc_count in literal-colon aggregation must fail verification cleanly, not TypeError."""
    bad_payload = {
        "hits": {"total": {"value": 2}, "hits": []},
        "aggregations": {
            "wage_stats": {"count": 2},
            "labor_category": {
                "sum_other_doc_count": 0,
                "doc_count_error_upper_bound": 0,
                "buckets": [
                    {"key": "Engineer: Senior", "doc_count": None},
                    {"key": "Engineer: Senior", "doc_count": "2"},
                ],
            },
        },
    }
    with patch.object(server, "_get", new=AsyncMock(return_value=bad_payload)):
        with pytest.raises(server.UserInputError, match="cannot verify the complete exact labor_category population"):
            asyncio.run(server.exact_search("labor_category", "Engineer: Senior"))
