# SPDX-License-Identifier: MIT
"""Regression tests for the 2026-12-14 silent-error audit fixes (1.0.25)."""
from __future__ import annotations

import asyncio
import json

import pytest

import gsa_calc_mcp.server as srv
from gsa_calc_mcp._response_cache import ResponseCache
from gsa_calc_mcp._throughput import GsaCalcPacer
from gsa_calc_mcp.server import GovernmentApiError, UserInputError, mcp


def _payload(result):
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


async def _call_expect_error(tool: str, **kwargs) -> str:
    try:
        res = await mcp.call_tool(tool, kwargs)
    except Exception as exc:
        return str(exc)
    if getattr(res, "isError", False):
        return " ".join(getattr(c, "text", str(c)) for c in getattr(res, "content", []))
    pytest.fail(f"{tool}({kwargs}) unexpectedly succeeded: {res}")


# ---------------------------------------------------------------------------
# #4: Colon handling in suggest_contains and vendor_rate_card
# ---------------------------------------------------------------------------

def test_suggest_contains_rejects_colon():
    msg = asyncio.run(_call_expect_error("suggest_contains", field="labor_category", term="Engineer:ZZZZZZ"))
    assert "colon" in msg.lower()
    assert "keyword_search" in msg


def test_vendor_rate_card_colon_in_vendor_name_uses_literal_fallback(monkeypatch):
    calls: list[str] = []

    async def fake_get(qs: str):
        calls.append(qs)
        return {
            "hits": {
                "total": {"value": 1, "relation": "eq"},
                "hits": [{"_source": {"labor_category": "Analyst", "current_price": 120.0}}],
            },
            "aggregations": {
                "wage_stats": {"count": 1},
                "vendor_name": {
                    "buckets": [{"key": "ACME:FEDERAL INC", "doc_count": 1}],
                    "sum_other_doc_count": 0,
                    "doc_count_error_upper_bound": 0,
                },
                "labor_category": {
                    "buckets": [{"key": "Analyst", "doc_count": 1}],
                    "sum_other_doc_count": 0,
                },
            },
        }

    monkeypatch.setattr(srv, "_get", fake_get)
    r = _payload(asyncio.run(mcp.call_tool("vendor_rate_card", {"vendor_name": "ACME:FEDERAL"})))
    assert r["vendor"] == "ACME:FEDERAL INC"
    assert r["total_rates"] == 1
    assert all("suggest-contains=" not in qs for qs in calls)
    assert all("search=vendor_name:" not in qs for qs in calls)
    assert any("keyword=" in qs for qs in calls)


def test_vendor_rate_card_colon_in_discovered_name_fails_closed_when_unverified(monkeypatch):
    async def fake_get(qs: str):
        if "suggest-contains=" in qs:
            return {
                "hits": {"total": {"value": 2, "relation": "eq"}, "hits": []},
                "aggregations": {
                    "vendor_name": {
                        "buckets": [{"key": "ACME:FEDERAL INC", "doc_count": 2}],
                        "sum_other_doc_count": 0,
                        "doc_count_error_upper_bound": 0,
                    }
                },
            }
        # Literal keyword search returned an extra vendor too -> unverified!
        return {
            "hits": {"total": {"value": 3, "relation": "eq"}, "hits": []},
            "aggregations": {
                "wage_stats": {"count": 3},
                "vendor_name": {
                    "buckets": [
                        {"key": "ACME:FEDERAL INC", "doc_count": 2},
                        {"key": "OTHER CORP", "doc_count": 1},
                    ],
                    "sum_other_doc_count": 0,
                    "doc_count_error_upper_bound": 0,
                },
            },
        }

    monkeypatch.setattr(srv, "_get", fake_get)
    msg = asyncio.run(_call_expect_error("vendor_rate_card", vendor_name="ACME"))
    assert "cannot verify the complete exact vendor_name population" in msg


# ---------------------------------------------------------------------------
# #5: vendor_rate_card & suggest_contains edge cases
# ---------------------------------------------------------------------------

def test_hits_total_none_does_not_crash_vendor_rate_card_or_suggest_contains(monkeypatch):
    async def fake_get(qs: str):
        if "suggest-contains=" in qs:
            return {
                "hits": {"total": {"value": None}, "hits": []},
                "aggregations": {
                    "vendor_name": {
                        "buckets": [{"key": "BOOZ ALLEN HAMILTON INC", "doc_count": 5}],
                        "sum_other_doc_count": 0,
                        "doc_count_error_upper_bound": 0,
                    }
                },
            }
        return {
            "hits": {"total": {"value": None}, "hits": [{"_source": {"labor_category": "Dev", "current_price": 100.0}}]},
            "aggregations": {"labor_category": {"buckets": [], "sum_other_doc_count": 0}},
        }

    monkeypatch.setattr(srv, "_get", fake_get)
    s = _payload(asyncio.run(mcp.call_tool("suggest_contains", {"field": "vendor_name", "term": "booz"})))
    assert s["total_matching_records"] == 0
    v = _payload(asyncio.run(mcp.call_tool("vendor_rate_card", {"vendor_name": "booz"})))
    assert v["total_rates"] == 0
    assert v["distinct_labor_categories"] == 0


def test_vendor_rate_card_surfaces_discovery_truncation_and_uses_wage_stats_count(monkeypatch):
    async def fake_get(qs: str):
        if "suggest-contains=" in qs:
            return {
                "hits": {"total": {"value": 10000, "relation": "gte"}, "hits": []},
                "aggregations": {
                    "vendor_name": {
                        "buckets": [
                            {"key": "SYSTEMS RESEARCH INC", "doc_count": 12000},
                            {"key": "SYSTEMS TECH LLC", "doc_count": 100},
                        ],
                        "sum_other_doc_count": 3319,
                        "doc_count_error_upper_bound": 0,
                    }
                },
            }
        return {
            "hits": {
                "total": {"value": 10000, "relation": "gte"},
                "hits": [{"_source": {"labor_category": "Engineer", "current_price": 150.0}}],
            },
            "aggregations": {
                "wage_stats": {"count": 12000},
                "labor_category": {"buckets": [{"key": "Engineer", "doc_count": 12000}], "sum_other_doc_count": 0},
            },
        }

    monkeypatch.setattr(srv, "_get", fake_get)
    r = _payload(asyncio.run(mcp.call_tool("vendor_rate_card", {"vendor_name": "systems", "page_size": 1})))
    assert r["total_rates"] == 12000
    assert r["vendor_discovery_truncated"] is True
    assert r["vendor_discovery_other_records"] == 3319
    assert "3319" in r["_note"]
    assert "truncated" in r["_note"].lower()


def test_lowercase_saic_does_not_match_mosaic(monkeypatch):
    searched = []

    async def fake_get(qs: str):
        if "suggest-contains=" in qs:
            return {
                "hits": {"total": {"value": 26, "relation": "eq"}, "hits": []},
                "aggregations": {
                    "vendor_name": {
                        "buckets": [{"key": "MOSAIC TECHNOLOGIES GROUP LLC", "doc_count": 26}],
                        "sum_other_doc_count": 0,
                        "doc_count_error_upper_bound": 0,
                    }
                },
            }
        searched.append(qs)
        return {"hits": {"total": {"value": 0}, "hits": []}, "aggregations": {}}

    monkeypatch.setattr(srv, "_get", fake_get)
    r = _payload(asyncio.run(mcp.call_tool("vendor_rate_card", {"vendor_name": "saic"})))
    assert "No vendor named 'saic'" in r["error"]
    assert "MOSAIC TECHNOLOGIES GROUP LLC" in r["error"]
    assert "rates" not in r
    assert searched == []


# ---------------------------------------------------------------------------
# #7: Boolean rejection on numeric parameters and ES response ints
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tool,args", [
    ("keyword_search", {"keyword": "engineer", "page": True}),
    ("keyword_search", {"keyword": "engineer", "page_size": True}),
    ("keyword_search", {"keyword": "engineer", "experience_min": True}),
    ("keyword_search", {"keyword": "engineer", "experience_max": False}),
    ("keyword_search", {"keyword": "engineer", "price_min": True}),
    ("keyword_search", {"keyword": "engineer", "price_max": False}),
    ("price_reasonableness_check", {"labor_category": "engineer", "proposed_rate": True}),
    ("sin_analysis", {"sin_code": "54151S", "page_size": True}),
    ("vendor_rate_card", {"vendor_name": "booz", "page": False}),
])
def test_numeric_params_reject_booleans_through_mcp_pipeline(tool, args):
    msg = asyncio.run(_call_expect_error(tool, **args))
    assert "boolean" in msg.lower()


def test_extract_stats_ignores_boolean_counts():
    stats = srv._extract_stats({
        "hits": {"total": {"value": True}},
        "aggregations": {"wage_stats": {"count": True}},
    })
    assert stats["total_rates"] == 0


# ---------------------------------------------------------------------------
# #8: ES timed_out and failed shards fail closed and are not cached
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("payload", [
    {"timed_out": True, "hits": {"total": {"value": 5}, "hits": []}},
    {"timed_out": False, "_shards": {"total": 5, "successful": 4, "failed": 1}, "hits": {"total": {"value": 5}, "hits": []}},
])
def test_parse_body_fails_closed_on_timed_out_or_failed_shards(payload):
    raw = json.dumps(payload).encode("utf-8")
    with pytest.raises(GovernmentApiError):
        srv._parse_body(raw)


def test_partial_es_response_is_not_cached():
    cache = ResponseCache(max_bytes=1024 * 1024, max_entry_bytes=1024 * 1024, enabled=True)
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return json.dumps({"timed_out": True, "hits": {"total": {"value": 1}, "hits": []}}).encode("utf-8")

    for _ in range(2):
        with pytest.raises(GovernmentApiError):
            asyncio.run(cache.get_or_fetch("k", 3600, fetch, srv._parse_body))
    assert calls == 2
    assert cache.stats()["entries"] == 0


# ---------------------------------------------------------------------------
# #9: _title_summary, _population_scope, and open-ended range bounds
# ---------------------------------------------------------------------------

def test_title_summary_requires_valid_buckets_and_zero_other():
    assert srv._title_summary({}, 10)["distinct"] is None
    assert srv._title_summary({"aggregations": {"labor_category": {"buckets": []}}}, 10)["distinct"] is None
    assert srv._title_summary({"aggregations": {"labor_category": {"buckets": [], "sum_other_doc_count": 0}}}, 10)["distinct"] == 0


def test_population_scope_requires_explicit_zero_error_bound_and_bucket_sum():
    # Missing doc_count_error_upper_bound -> not complete
    data_missing_err = {
        "aggregations": {
            "wage_stats": {"count": 10},
            "labor_category": {"buckets": [{"key": "Engineer", "doc_count": 10}], "sum_other_doc_count": 0},
        }
    }
    assert srv._population_scope(data_missing_err, "Engineer")["title_list_complete"] is False

    # Bucket sum != wage_stats.count -> not complete
    data_mismatch = {
        "aggregations": {
            "wage_stats": {"count": 12},
            "labor_category": {
                "buckets": [{"key": "Engineer", "doc_count": 10}],
                "sum_other_doc_count": 0,
                "doc_count_error_upper_bound": 0,
            },
        }
    }
    assert srv._population_scope(data_mismatch, "Engineer")["title_list_complete"] is False

    # Exact match -> complete
    data_ok = {
        "aggregations": {
            "wage_stats": {"count": 10},
            "labor_category": {
                "buckets": [{"key": "Engineer", "doc_count": 10}],
                "sum_other_doc_count": 0,
                "doc_count_error_upper_bound": 0,
            },
        }
    }
    assert srv._population_scope(data_ok, "Engineer")["exact_title_population_verified"] is True


def test_open_ended_min_bounds_above_sentinel_rejected():
    msg_exp = asyncio.run(_call_expect_error("keyword_search", keyword="engineer", experience_min=1000))
    assert "999" in msg_exp
    msg_price = asyncio.run(_call_expect_error("keyword_search", keyword="engineer", price_min=1_000_000))
    assert "999,999" in msg_price


# ---------------------------------------------------------------------------
# #10: Cooldown sleep happens before acquiring a concurrency slot
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_cooldown_sleep_does_not_hold_concurrency_slot(tmp_path):
    now = [1000.0]
    slept = []
    cooldown_sleeping = asyncio.Event()
    resume_sleep = asyncio.Event()

    async def sleep_fn(seconds: float):
        slept.append(seconds)
        cooldown_sleeping.set()
        await resume_sleep.wait()
        now[0] += seconds

    p = GsaCalcPacer(pacing_dir=tmp_path, environment={}, clock=lambda: now[0], sleep=sleep_fn)
    (tmp_path / f"{p._identity()}.json").write_text(json.dumps({"cooldown_until": 1010.0, "starts": []}))

    # Occupy both concurrency slots, then start a request_slot() that must sleep for cooldown.
    # Because cooldown sleep runs BEFORE _concurrency_slot(), it reaches sleep_fn even while both slots are held.
    async with p._concurrency_slot():
        async with p._concurrency_slot():
            task = asyncio.create_task(p.request_slot().__aenter__())
            await asyncio.wait_for(cooldown_sleeping.wait(), timeout=1.0)
            assert slept == [10.0]
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


# ---------------------------------------------------------------------------
# #11: Whitespace-only optional filters, control chars before strip, WAF text
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kwargs", [
    {"keyword": "engineer", "education_level": "   "},
    {"keyword": "engineer", "sin": "   "},
    {"keyword": "engineer", "worksite": "   "},
    {"keyword": "engineer", "exclude": "   "},
    {"keyword": "engineer", "ordering": "   "},
    {"keyword": "engineer", "education_level": "BA\n"},
    {"keyword": "engineer", "sin": "\t54151S"},
    {"keyword": "engineer", "ordering": "current_price\r"},
])
def test_whitespace_only_and_control_char_optional_filters_rejected(kwargs):
    msg = asyncio.run(_call_expect_error("keyword_search", **kwargs))
    assert "whitespace" in msg.lower() or "control character" in msg.lower()


def test_waf_error_messages_match_active_patterns():
    msg_403 = srv._format_error(403, "Forbidden")
    assert "single quotes" not in msg_403.lower()
    assert "angle brackets" in msg_403.lower()
    with pytest.raises(UserInputError) as exc:
        srv._validate_waf_safe("<script>", field="keyword")
    assert "sql" not in str(exc.value).lower()
    assert "semicolons" not in str(exc.value).lower()
