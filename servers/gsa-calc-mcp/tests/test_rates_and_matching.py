from __future__ import annotations

"""Content regressions from the full 2026-10-10 workflow audit."""
import asyncio
import pytest
from gsa_calc_mcp import server as srv


def call(name, **kwargs):
    return asyncio.run(srv.mcp.call_tool(name, kwargs)).structured_content


@pytest.mark.parametrize('field', ['labor_category', 'vendor_name', 'idv_piid'])
def test_suggestion_count_marks_gsa_lower_bound(monkeypatch, field):
    # Live engineer suggestion body: 10,000/gte, no wage_stats, 51k+ rows.
    async def upstream(qs):
        return {'hits': {'total': {'value': 10000, 'relation': 'gte'}},
                'aggregations': {field: {'buckets': [{'key': 'Engineer', 'doc_count': 100}],
                                         'sum_other_doc_count': 50000,
                                         'doc_count_error_upper_bound': 32}}}
    monkeypatch.setattr(srv, '_get', upstream)
    result = call('suggest_contains', field=field, term='engineer')
    assert result['total_matching_records'] == 10000
    assert result['total_matching_records_is_lower_bound'] is True
    assert 'at least' in result['_count_note']
    # Summing approximate distributed terms buckets does not yield exact count.
    assert result['total_matching_records'] != 50100


def test_suggestion_exact_count_stays_exact(monkeypatch):
    async def upstream(qs):
        return {'hits': {'total': {'value': 651, 'relation': 'eq'}},
                'aggregations': {'idv_piid': {'buckets': [{'key': 'GS00F008DA', 'doc_count': 651}],
                                             'sum_other_doc_count': 0}}}
    monkeypatch.setattr(srv, '_get', upstream)
    result = call('suggest_contains', field='idv_piid', term='GS00F008DA')
    assert result['total_matching_records'] == 651
    assert result['total_matching_records_is_lower_bound'] is False


@pytest.mark.parametrize('std', [0, None])
@pytest.mark.parametrize('proposed', [100, 150])
def test_unavailable_z_score_does_not_claim_zero(monkeypatch, std, proposed):
    async def upstream(qs):
        return {'hits': {'total': {'value': 20}}, 'aggregations': {
            'wage_stats': {'count': 20, 'avg': 100, 'std_deviation': std},
            'labor_category': {'buckets': [{'key': 'Engineer', 'doc_count': 20}], 'sum_other_doc_count': 0, 'doc_count_error_upper_bound': 0},
            'histogram_percentiles': {'values': {'25.0': 100, '50.0': 100, '75.0': 100}}}}
    monkeypatch.setattr(srv, '_get', upstream)
    result = call('price_reasonableness_check', labor_category='Engineer', proposed_rate=proposed)
    assert result['analysis']['z_score'] is None
    assert 'standard deviation' in result['analysis']['z_score_reason']
    assert result['analysis']['delta_from_avg'] == proposed - 100


def test_missing_average_does_not_invent_zero_average(monkeypatch):
    async def upstream(qs):
        return {'hits': {'total': {'value': 20}}, 'aggregations': {
            'wage_stats': {'count': 20, 'std_deviation': 20},
            'labor_category': {'buckets': [{'key': 'Engineer', 'doc_count': 20}], 'sum_other_doc_count': 0, 'doc_count_error_upper_bound': 0}}}
    monkeypatch.setattr(srv, '_get', upstream)
    result = call('price_reasonableness_check', labor_category='Engineer', proposed_rate=150)
    assert result['analysis']['z_score'] is None
    assert result['analysis']['delta_from_avg'] is None
    assert result['analysis']['delta_from_avg_pct'] is None


def mixed_population():
    # Live Systems Engineering search includes every title at a matching vendor.
    return {'hits': {'total': {'value': 535}}, 'aggregations': {
        'wage_stats': {'count': 535, 'avg': 120, 'std_deviation': 30},
        'histogram_percentiles': {'values': {'25.0': 90, '50.0': 120, '75.0': 150}},
        'labor_category': {'buckets': [
            {'key': 'Admin/IT Support II', 'doc_count': 2},
            {'key': 'Computer Systems Engineering Technician - Level I', 'doc_count': 2},
        ], 'sum_other_doc_count': 0, 'doc_count_error_upper_bound': 0}}}


def test_igce_discloses_cross_field_population(monkeypatch):
    async def upstream(qs): return mixed_population()
    monkeypatch.setattr(srv, '_get', upstream)
    result = call('igce_benchmark', labor_category='Systems Engineering')
    assert result['population_scope']['off_title_matches_detected'] is True
    assert result['population_scope']['off_title_examples'] == [{'title': 'Admin/IT Support II', 'count': 2}]
    assert 'vendor names and contract numbers' in result['_note']
    assert result['total_rates'] == 535  # Preserve source stats, disclose scope.


def test_price_check_refuses_noncomparable_cross_field_verdict(monkeypatch):
    async def upstream(qs): return mixed_population()
    monkeypatch.setattr(srv, '_get', upstream)
    result = call('price_reasonableness_check', labor_category='Systems Engineering', proposed_rate=200)
    assert result['status'] == 'MIXED_SEARCH_FIELDS'
    assert all(v is None for v in result['analysis'].values())
    assert 'exact_search' in result['message']


def test_exact_title_price_population_still_produces_analysis(monkeypatch):
    body = mixed_population()
    body['aggregations']['labor_category']['buckets'] = [
        {'key': 'Senior Systems Engineer I', 'doc_count': 535}]
    async def upstream(qs): return body
    monkeypatch.setattr(srv, '_get', upstream)
    result = call('price_reasonableness_check', labor_category='Senior Systems Engineer I', proposed_rate=180)
    assert result['population_scope']['off_title_matches_detected'] is False
    assert result['population_scope']['exact_title_population_verified'] is True
    assert result['analysis']['z_score'] == 2.0


def test_title_scope_handles_keyword_wildcard(monkeypatch):
    body = mixed_population()
    body['aggregations']['labor_category']['buckets'] = [{'key': 'Systems Software Engineer', 'doc_count': 535}]
    async def upstream(qs): return body
    monkeypatch.setattr(srv, '_get', upstream)
    result = call('igce_benchmark', labor_category='Systems*Engineer')
    assert result['population_scope']['off_title_matches_detected'] is False


@pytest.mark.parametrize('title_agg', [None, {}, {'buckets': [], 'sum_other_doc_count': 40},
    {'buckets': [], 'sum_other_doc_count': 0},
    {'buckets': [{'key': 15, 'doc_count': 535}], 'sum_other_doc_count': 0},
    {'buckets': [{'key': 'Systems Engineer', 'doc_count': 535}], 'sum_other_doc_count': 0, 'doc_count_error_upper_bound': 1}])
def test_incomplete_title_population_cannot_prove_comparability(monkeypatch, title_agg):
    body = mixed_population()
    body['aggregations']['labor_category'] = title_agg
    async def upstream(qs): return body
    monkeypatch.setattr(srv, '_get', upstream)
    result = call('price_reasonableness_check', labor_category='Systems Engineer', proposed_rate=180)
    assert result['status'] == 'UNVERIFIED_POPULATION'
    assert result['population_scope']['title_only_population_verified'] is False
    assert all(v is None for v in result['analysis'].values())


# ===========================================================================
# Consolidated from test_content_fixes_2026_10.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""1.0.12: fixes from the 2026-10-10 hosted content test (findings G-1 to G-12).

Each offline test feeds a canned CALC+ body shaped like the real responses
saved during the content test and failed on 1.0.11. Live tests
(GSA_CALC_LIVE_TESTS=1) compare the tool against the CALC+ API directly.
"""


import asyncio
import os

import httpx
import pytest

import gsa_calc_mcp.server as srv
from gsa_calc_mcp.server import mcp


LIVE = os.environ.get("GSA_CALC_LIVE_TESTS") == "1"
live = pytest.mark.skipif(not LIVE, reason="Set GSA_CALC_LIVE_TESTS=1 to run live API calls")

_BAH = "BOOZ ALLEN HAMILTON INC"
_API = "https://api.gsa.gov/acquisition/calc/v3/api/ceilingrates/"


@pytest.fixture(autouse=True)
def _reset_client():
    srv._client = None
    yield
    srv._client = None


async def _call(name: str, **kwargs):
    return await mcp.call_tool(name, kwargs)


def _payload(result):
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


class _MockGet:
    def __init__(self, body):
        self.body = body
        self.calls: list[str] = []

    async def __call__(self, qs: str):
        self.calls.append(qs)
        return self.body


def _api(qs: str) -> dict:
    """Direct CALC+ API call for live comparisons (not through the tool)."""
    r = httpx.get(_API + "?" + qs, timeout=60, headers={"User-Agent": "gsa-calc-mcp-tests"})
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# G-5: vendor_rate_card rows carry worksite
# ---------------------------------------------------------------------------

def _booz_pair_response() -> dict:
    """Same title, contract, SIN and education at two prices: the two rows
    differ only by worksite (saved Booz Allen page, GS00F008DA)."""
    common = {
        "labor_category": "ACQUISITION SPECIALIST, LEVEL I",
        "education_level": "Bachelors",
        "min_years_experience": 0,
        "sin": "541611",
        "idv_piid": "GS00F008DA",
        "business_size": "O",
        "vendor_name": _BAH,
        "contract_end": "2027-10-14",
    }
    return {
        "hits": {
            "total": {"value": 2, "relation": "eq"},
            "hits": [
                {"_source": {**common, "current_price": 148.7508, "worksite": "Customer_Facility"}},
                {"_source": {**common, "current_price": 180.6478, "worksite": "Contractor_Facility"}},
            ],
        },
        "aggregations": {
            "vendor_name": {"buckets": [{"key": _BAH, "doc_count": 2}]},
            "wage_stats": {"count": 2},
        },
    }


def test_g5_vendor_rate_card_rows_include_worksite(monkeypatch):
    monkeypatch.setattr(srv, "_get", _MockGet(_booz_pair_response()))
    r = _payload(asyncio.run(_call("vendor_rate_card", vendor_name="booz")))
    sites = [row.get("worksite") for row in r["rates"]]
    assert sites == ["Customer_Facility", "Contractor_Facility"], r["rates"]
    assert r["rates"][0]["contract_end"] == "2027-10-14"


@live
def test_live_g5_vendor_rate_card_worksite_matches_api():
    r = _payload(asyncio.run(_call("vendor_rate_card", vendor_name="Booz Allen", page_size=20)))
    api = _api("search=vendor_name:BOOZ+ALLEN+HAMILTON+INC&page=1&page_size=20&ordering=labor_category&sort=asc")
    api_sites = [h["_source"].get("worksite") for h in api["hits"]["hits"]]
    tool_sites = [row.get("worksite") for row in r["rates"]]
    assert tool_sites == api_sites
    assert all(tool_sites)


# ---------------------------------------------------------------------------
# G-2: price_reasonableness_check gives no verdict on a tiny sample
# ---------------------------------------------------------------------------

def _stats_response(n: int, price: float = 71.65) -> dict:
    """igce_benchmark body for n identical rates (the n=1 'Help Desk
    Specialist Tier 1' case: std 0, every percentile the same)."""
    pct = {k: price for k in ("10.0", "25.0", "50.0", "75.0", "90.0")}
    return {
        "hits": {"total": {"value": n, "relation": "eq"}, "hits": []},
        "aggregations": {
            "wage_stats": {"count": n, "min": price, "max": price, "avg": price,
                           "std_deviation": 0.0,
                           "std_deviation_bounds": {"lower": price, "upper": price}},
            "histogram_percentiles": {"values": pct},
        },
    }


@pytest.mark.parametrize("n", [1, 5, 19])
def test_g2_price_check_low_sample_has_no_verdict(monkeypatch, n):
    body = _stats_response(n)
    body["aggregations"]["labor_category"] = {"buckets": [{"key": "Help Desk Specialist Tier 1", "doc_count": n}], "sum_other_doc_count": 0, "doc_count_error_upper_bound": 0}
    monkeypatch.setattr(srv, "_get", _MockGet(body))
    r = _payload(asyncio.run(_call(
        "price_reasonableness_check", labor_category="Help Desk Specialist Tier 1", proposed_rate=95,
    )))
    assert r.get("status") == "LOW_SAMPLE", r
    assert r["total_rates"] == n
    assert r["analysis"]["iqr_position"] is None
    assert r["analysis"]["vs_median"] is None
    assert r["analysis"]["z_score"] is None
    assert str(n) in r["message"] and "too small" in r["message"]
    assert r["percentiles"]["p50_median"] == 71.65  # stats still shown


def test_g2_price_check_twenty_rates_gets_verdict(monkeypatch):
    body = _stats_response(20)
    body["aggregations"]["labor_category"] = {"buckets": [{"key": "Help Desk Specialist", "doc_count": 20}], "sum_other_doc_count": 0, "doc_count_error_upper_bound": 0}
    monkeypatch.setattr(srv, "_get", _MockGet(body))
    r = _payload(asyncio.run(_call(
        "price_reasonableness_check", labor_category="Help Desk Specialist", proposed_rate=95,
    )))
    assert r.get("status") != "LOW_SAMPLE"
    assert r["analysis"]["iqr_position"] == "above P75 (high)"


@live
def test_live_g2_help_desk_tier_1_low_sample():
    api = _api("keyword=Help+Desk+Specialist+Tier+1&page=1&page_size=1&ordering=current_price&sort=asc")
    api_n = api["aggregations"]["wage_stats"]["count"]
    assert api_n < 20
    r = _payload(asyncio.run(_call(
        "price_reasonableness_check", labor_category="Help Desk Specialist Tier 1", proposed_rate=95,
    )))
    assert r["total_rates"] == api_n
    assert r["status"] == "LOW_SAMPLE"
    assert r["analysis"]["iqr_position"] is None


@live
def test_live_g2_help_desk_full_population_keeps_verdict():
    api = _api("keyword=Help+Desk+Specialist&page=1&page_size=1&ordering=current_price&sort=asc")
    r = _payload(asyncio.run(_call(
        "price_reasonableness_check", labor_category="Help Desk Specialist", proposed_rate=95,
    )))
    assert r["total_rates"] == api["aggregations"]["wage_stats"]["count"] > 1000
    # Since 40eb441 (Oct 10) the pooled Help Desk Specialist I-V titles get no
    # high/low verdict; the full population count is still reported.
    assert r["status"] == "MIXED_LABOR_TITLES"
    assert r["analysis"]["iqr_position"] is None


# ---------------------------------------------------------------------------
# G-6: vendor_rate_card counts rows as rows and reports distinct titles
# ---------------------------------------------------------------------------

def _card_with_titles(total: int, titles: list[tuple[str, int]], other: int) -> dict:
    body = _booz_pair_response()
    body["hits"]["total"] = {"value": total, "relation": "eq"}
    body["aggregations"]["wage_stats"]["count"] = total
    body["aggregations"]["vendor_name"]["buckets"][0]["doc_count"] = total
    body["aggregations"]["labor_category"] = {
        "buckets": [{"key": k, "doc_count": c} for k, c in titles],
        "sum_other_doc_count": other,
    }
    return body


def test_g6_vendor_rate_card_row_count_and_distinct_titles(monkeypatch):
    titles = [("ACQUISITION SPECIALIST, LEVEL I", 2), ("Program Manager", 2)]
    monkeypatch.setattr(srv, "_get", _MockGet(_card_with_titles(4, titles, 0)))
    r = _payload(asyncio.run(_call("vendor_rate_card", vendor_name="booz")))
    assert "total_categories" not in r
    assert r["total_rates"] == 4
    assert r["distinct_labor_categories"] == 2


def test_g6_distinct_titles_unknown_when_bucket_list_truncated(monkeypatch):
    titles = [(f"Title {i}", 2) for i in range(500)]
    monkeypatch.setattr(srv, "_get", _MockGet(_card_with_titles(1879, titles, 324)))
    r = _payload(asyncio.run(_call("vendor_rate_card", vendor_name="booz")))
    assert r["total_rates"] == 1879
    assert r["distinct_labor_categories"] is None
    assert r["distinct_labor_categories_min"] == 500


@live
def test_live_g6_vendor_rate_card_counts_match_api():
    r = _payload(asyncio.run(_call("vendor_rate_card", vendor_name="Accenture", page_size=3)))
    api = _api("search=vendor_name:" + r["vendor"].replace(" ", "+") + "&page=1&page_size=1&ordering=labor_category&sort=asc")
    assert r["total_rates"] == api["hits"]["total"]["value"]
    lc = api["aggregations"]["labor_category"]
    if lc.get("sum_other_doc_count", 0) == 0:
        assert r["distinct_labor_categories"] == len(lc["buckets"])
    else:
        assert r["distinct_labor_categories_min"] == len(lc["buckets"])


# ---------------------------------------------------------------------------
# G-9: the 2-sigma lower bound never goes below $0
# ---------------------------------------------------------------------------

def test_g9_negative_lower_bound_clamped(monkeypatch):
    body = _stats_response(27820, price=143.57)
    body["aggregations"]["wage_stats"]["std_deviation"] = 72.09
    body["aggregations"]["wage_stats"]["std_deviation_bounds"] = {"lower": -0.61, "upper": 287.75}
    monkeypatch.setattr(srv, "_get", _MockGet(body))
    r = _payload(asyncio.run(_call("sin_analysis", sin_code="541611")))
    b = r["outlier_bounds_2sigma"]
    assert b["lower"] == 0
    assert b["lower_clamped_to_zero"] is True
    assert b["upper"] == 287.75


def test_g9_positive_lower_bound_unchanged(monkeypatch):
    body = _stats_response(298, price=167.08)
    body["aggregations"]["wage_stats"]["std_deviation_bounds"] = {"lower": 74.96, "upper": 259.2}
    monkeypatch.setattr(srv, "_get", _MockGet(body))
    r = _payload(asyncio.run(_call("igce_benchmark", labor_category="Senior Software Engineer")))
    assert r["outlier_bounds_2sigma"] == {"lower": 74.96, "upper": 259.2}


@live
def test_live_g9_sin_541611_lower_bound_not_negative():
    api = _api("filter=sin:541611&page=1&page_size=1&ordering=current_price&sort=asc")
    api_lower = api["aggregations"]["wage_stats"]["std_deviation_bounds"]["lower"]
    r = _payload(asyncio.run(_call("sin_analysis", sin_code="541611", page_size=1)))
    b = r["outlier_bounds_2sigma"]
    assert b["lower"] >= 0
    if api_lower < 0:
        assert b["lower"] == 0 and b["lower_clamped_to_zero"] is True
    else:
        assert b["lower"] == pytest.approx(api_lower)


# ---------------------------------------------------------------------------
# G-12: suggest_contains says when GSA's 100-value list is cut off
# ---------------------------------------------------------------------------

def _suggest_body(n_values: int, other: int) -> dict:
    return {
        "hits": {"total": {"value": 539, "relation": "eq"}, "hits": []},
        "aggregations": {"labor_category": {
            "buckets": [{"key": f"Scrum Master {i}", "doc_count": 4} for i in range(n_values)],
            "sum_other_doc_count": other,
        }},
    }


def test_g12_suggest_contains_flags_truncated_list(monkeypatch):
    monkeypatch.setattr(srv, "_get", _MockGet(_suggest_body(100, 102)))
    r = _payload(asyncio.run(_call("suggest_contains", field="labor_category", term="Scrum Master")))
    assert r["truncated"] is True
    assert r["other_records"] == 102


def test_g12_suggest_contains_complete_list(monkeypatch):
    monkeypatch.setattr(srv, "_get", _MockGet(_suggest_body(3, 0)))
    r = _payload(asyncio.run(_call("suggest_contains", field="labor_category", term="Scrum Master")))
    assert r["truncated"] is False
    assert r["other_records"] == 0


@live
def test_live_g12_scrum_master_truncation_matches_api():
    api = _api("suggest-contains=labor_category:Scrum+Master&page=1&page_size=100&ordering=current_price&sort=asc")
    other = api["aggregations"]["labor_category"]["sum_other_doc_count"]
    r = _payload(asyncio.run(_call("suggest_contains", field="labor_category", term="Scrum Master")))
    assert r["other_records"] == other
    assert r["truncated"] is (other > 0)
    assert len(r["suggestions"]) == len(api["aggregations"]["labor_category"]["buckets"])


# ---------------------------------------------------------------------------
# G-7: an acronym miss points to the registered legal name
# ---------------------------------------------------------------------------

def test_g7_vendor_not_found_suggests_legal_name(monkeypatch):
    empty = {"hits": {"total": {"value": 0}, "hits": []}, "aggregations": {"vendor_name": {"buckets": []}}}
    monkeypatch.setattr(srv, "_get", _MockGet(empty))
    r = _payload(asyncio.run(_call("vendor_rate_card", vendor_name="SAIC")))
    assert "No vendor found matching 'SAIC'" in r["error"]
    assert "legal name" in r["error"]


@live
def test_live_g7_saic_points_to_legal_name():
    # Since October 2026 GSA also lists SAICAM CORPORATION, INC., which
    # contains 'SAIC' but is not SAIC; the tool must not return its card.
    r = _payload(asyncio.run(_call("vendor_rate_card", vendor_name="SAIC")))
    assert "legal name" in r["error"]
    assert "rates" not in r


@live
def test_live_full_name_not_matched_inside_another():
    # Found by the October 2026 name sweep: 'PACT, INC.' returned the card
    # of 'REEL IMPACT, INC.'. A full legal name must match as a whole word.
    r = _payload(asyncio.run(_call("vendor_rate_card", vendor_name="PACT, INC.")))
    assert "No vendor named" in r["error"]
    assert "rates" not in r


# ---------------------------------------------------------------------------
# G-4: sin and security_clearance reach the workflow tools
# ---------------------------------------------------------------------------

def test_g4_price_check_passes_sin_and_clearance(monkeypatch):
    mock = _MockGet(_stats_response(59, price=204.30))
    monkeypatch.setattr(srv, "_get", mock)
    r = _payload(asyncio.run(_call(
        "price_reasonableness_check", labor_category="Senior Program Manager", proposed_rate=150,
        business_size="S", sin="541611", security_clearance="yes",
    )))
    qs = mock.calls[0]
    assert "filter=sin:541611" in qs, qs
    assert "filter=security_clearance:yes" in qs, qs
    assert "sin:541611" in r["filters_applied"]


def test_g4_igce_benchmark_passes_clearance(monkeypatch):
    mock = _MockGet(_stats_response(325, price=134.19))
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call("igce_benchmark", labor_category="Systems Administrator", security_clearance="yes"))
    assert "filter=security_clearance:yes" in mock.calls[0], mock.calls[0]


@live
def test_live_g4_price_check_sin_population_matches_api():
    api = _api("keyword=Senior+Program+Manager&filter=business_size:S&filter=sin:541611&page=1&page_size=1&ordering=current_price&sort=asc")
    r = _payload(asyncio.run(_call(
        "price_reasonableness_check", labor_category="Senior Program Manager", proposed_rate=150,
        business_size="S", sin="541611",
    )))
    assert r["total_rates"] == api["aggregations"]["wage_stats"]["count"]


@live
def test_live_g4_igce_clearance_population_matches_api():
    api = _api("keyword=Systems+Administrator&filter=security_clearance:yes&page=1&page_size=1&ordering=current_price&sort=asc")
    r = _payload(asyncio.run(_call("igce_benchmark", labor_category="Systems Administrator", security_clearance="yes")))
    assert r["total_rates"] == api["aggregations"]["wage_stats"]["count"]
    assert r["avg_rate"] == round(api["aggregations"]["wage_stats"]["avg"], 2)


# ---------------------------------------------------------------------------
# G-3: igce_benchmark shows which titles were pooled
# ---------------------------------------------------------------------------

def _pooled_body(titles: list[tuple[str, int]], other: int) -> dict:
    body = _stats_response(sum(c for _, c in titles) + other, price=167.08)
    body["aggregations"]["labor_category"] = {
        "buckets": [{"key": k, "doc_count": c} for k, c in titles],
        "sum_other_doc_count": other,
    }
    return body


def test_g3_igce_benchmark_lists_pooled_titles(monkeypatch):
    titles = [("Senior Software Engineer", 175)] + [(f"Senior Software Engineer {r}", 5) for r in "I II III IV V VI VII VIII VIII IX X XI".split()]
    monkeypatch.setattr(srv, "_get", _MockGet(_pooled_body(titles, 0)))
    r = _payload(asyncio.run(_call("igce_benchmark", labor_category="Senior Software Engineer")))
    top = r["matched_titles"]["top"]
    assert top[0] == {"title": "Senior Software Engineer", "count": 175}
    assert len(top) == 10
    assert r["matched_titles"]["distinct"] == len(titles)
    assert "literal phrase" in r["_note"]


def test_g3_pooled_titles_distinct_unknown_when_truncated(monkeypatch):
    titles = [(f"Program Manager {i}", 3) for i in range(500)]
    monkeypatch.setattr(srv, "_get", _MockGet(_pooled_body(titles, 40)))
    r = _payload(asyncio.run(_call("igce_benchmark", labor_category="Program Manager")))
    assert r["matched_titles"]["distinct"] is None
    assert r["matched_titles"]["distinct_min"] == 500


@live
def test_live_g3_pooled_titles_match_api():
    api = _api("keyword=Senior+Software+Engineer&page=1&page_size=1&ordering=current_price&sort=asc")
    lc = api["aggregations"]["labor_category"]
    r = _payload(asyncio.run(_call("igce_benchmark", labor_category="Senior Software Engineer")))
    want = [{"title": b["key"], "count": b["doc_count"]} for b in lc["buckets"][:10]]
    assert r["matched_titles"]["top"] == want
    if lc.get("sum_other_doc_count", 0) == 0:
        assert r["matched_titles"]["distinct"] == len(lc["buckets"])


# ---------------------------------------------------------------------------
# G-8: sin_analysis lists the labor categories on the SIN
# ---------------------------------------------------------------------------

def test_g8_sin_analysis_lists_top_categories(monkeypatch):
    titles = [("Project Manager", 1070), ("Program Manager", 871), ("Technical Writer", 441)]
    body = _pooled_body(titles, 89084)
    monkeypatch.setattr(srv, "_get", _MockGet(body))
    r = _payload(asyncio.run(_call("sin_analysis", sin_code="54151S")))
    lc = r["labor_categories"]
    assert lc["top"][0] == {"title": "Project Manager", "count": 1070}
    assert lc["distinct"] is None and lc["distinct_min"] == 3
    assert lc["records_in_titles_not_listed"] == 89084


@live
def test_live_g8_sin_54151S_categories_match_api():
    api = _api("filter=sin:54151S&page=1&page_size=1&ordering=current_price&sort=asc")
    agg = api["aggregations"]["labor_category"]
    r = _payload(asyncio.run(_call("sin_analysis", sin_code="54151S", page_size=1)))
    # On a SIN this large GSA's per-title counts wobble by a record or two
    # between identical calls (sharded terms aggregation), so compare titles
    # exactly and counts within 1%.
    want = {b["key"]: b["doc_count"] for b in agg["buckets"][:25]}
    got = {t["title"]: t["count"] for t in r["labor_categories"]["top"]}
    assert len(got) == 25
    shared = set(got) & set(want)
    assert len(shared) >= 23, (got, want)
    for k in shared:
        assert abs(got[k] - want[k]) <= max(2, want[k] * 0.01), (k, got[k], want[k])
    other = r["labor_categories"]["records_in_titles_not_listed"]
    assert abs(other - agg["sum_other_doc_count"]) <= agg["sum_other_doc_count"] * 0.01


# ---------------------------------------------------------------------------
# G-10: worksite counts in the statistics
# ---------------------------------------------------------------------------

def test_g10_stats_include_worksite_counts(monkeypatch):
    body = _stats_response(6613, price=146.59)
    body["aggregations"]["worksite"] = {"buckets": [
        {"key": "Customer_Facility", "doc_count": 3635},
        {"key": "Contractor_Facility", "doc_count": 2665},
        {"key": "Virtual", "doc_count": 313},
    ]}
    monkeypatch.setattr(srv, "_get", _MockGet(body))
    r = _payload(asyncio.run(_call("igce_benchmark", labor_category="Systems Engineer")))
    assert r["worksite_breakdown"] == {"Customer_Facility": 3635, "Contractor_Facility": 2665, "Virtual": 313}


@live
def test_live_g10_systems_engineer_worksite_counts_match_api():
    api = _api("keyword=Systems+Engineer&page=1&page_size=1&ordering=current_price&sort=asc")
    want = {b["key"]: b["doc_count"] for b in api["aggregations"]["worksite"]["buckets"]}
    r = _payload(asyncio.run(_call("igce_benchmark", labor_category="Systems Engineer")))
    assert r["worksite_breakdown"] == want
    assert sum(want.values()) == r["total_rates"]


# ===========================================================================
# Consolidated from test_grade_specific_comparison.py
# ===========================================================================

"""Source-derived ordinary grade-specific pricing must not pool senior grades."""
import asyncio,json
from pathlib import Path
from copy import deepcopy
import pytest
import gsa_calc_mcp.server as s
F=json.loads((Path(__file__).parent/'fixtures/nurse_grade_source_2026_10.json').read_text())
@pytest.mark.parametrize('case',['mixed_grade','no_exact_grade'])
def test_discovered_nurse_grade_has_no_verdict_on_other_grades(monkeypatch,case):
    async def source(q):return deepcopy(F[case]['raw'])
    monkeypatch.setattr(s,'_get',source)
    args=F[case]['arguments'];r=asyncio.run(s.mcp.call_tool('price_reasonableness_check',args)).structured_content
    assert r['status']=='MIXED_LABOR_TITLES'
    assert all(x is None for x in r['analysis'].values())
    assert r['total_rates']==(24 if case=='mixed_grade' else 15)
    assert r['population_scope']['exact_title_rate_count']==(3 if case=='mixed_grade' else 0)
    assert r['population_scope']['exact_title_population_verified'] is False
    assert 'exact_search' in r['message']
    assert ('3 exact' if case=='mixed_grade' else 'No exact') in r['message']

def test_exact_source_nurse_grade_keeps_small_sample_limit(monkeypatch):
    async def source(q):return deepcopy(F['exact_grade']['raw'])
    monkeypatch.setattr(s,'_get',source)
    r=asyncio.run(s.mcp.call_tool('price_reasonableness_check',dict(labor_category='Registered Nurse I',education_level='BA',experience_min=1,proposed_rate=60))).structured_content
    assert r['status']=='LOW_SAMPLE' and r['total_rates']==3
    assert r['analysis']['iqr_position'] is None


# ===========================================================================
# Consolidated from test_literal_colon_exact_title.py
# ===========================================================================

"""Ordinary source-discovered ocean title must retain its literal colon."""
import asyncio,json
from pathlib import Path
from copy import deepcopy
import pytest
import gsa_calc_mcp.server as s
F_literal_colon_exact_title=json.loads((Path(__file__).parent/'fixtures/literal_colon_title_source_2026_10.json').read_text())
@pytest.mark.parametrize('before,keyword,count',[
    ('delimiter_exact_before','literal_keyword',1),
    ('graduate_exact_before','graduate_literal_keyword',0),
])
def test_source_discovered_ocean_title_is_literal_exact_population(monkeypatch,before,keyword,count):
    async def source(q):return deepcopy(F_literal_colon_exact_title[keyword if q.startswith('keyword=') else before]['raw'])
    monkeypatch.setattr(s,'_get',source)
    r=asyncio.run(s.mcp.call_tool('exact_search',F_literal_colon_exact_title[before]['arguments'])).structured_content
    assert r['_stats']['total_rates']==count
    assert {h['_source']['labor_category'] for h in r['hits']['hits']}==({F_literal_colon_exact_title[before]['arguments']['value']} if count else set())
    if count:
        assert round(r['_stats']['min_rate'],2)==round(r['_stats']['max_rate'],2)==176.1
    else:
        assert r['_stats']['min_rate'] is None and not r['hits']['hits']


def test_non_delimited_ocean_grade_keeps_original_exact_search(monkeypatch):
    calls=[]
    async def source(q):
        calls.append(q);return deepcopy(F_literal_colon_exact_title['ordinary_exact_control']['raw'])
    monkeypatch.setattr(s,'_get',source)
    r=asyncio.run(s.mcp.call_tool('exact_search',F_literal_colon_exact_title['ordinary_exact_control']['arguments'])).structured_content
    assert calls[0].startswith('search=labor_category:Ocean+Engineer+I&')
    assert r['_stats']['total_rates']==1 and round(r['_stats']['min_rate'],2)==72.54
    assert r['hits']['hits'][0]['_source']['labor_category']=='Ocean Engineer I'

@pytest.mark.parametrize("case",["delimiter_exact_before","approximate_population_control"])
def test_wider_source_population_is_not_presented_as_literal_exact(monkeypatch,case):
    async def source(q):return deepcopy(F_literal_colon_exact_title[case]['raw'])
    monkeypatch.setattr(s,'_get',source)
    with pytest.raises(s.UserInputError,match='cannot verify the complete exact') as e:
        asyncio.run(s.exact_search(**F_literal_colon_exact_title['delimiter_exact_before']['arguments']))
    assert 'keyword_search' in str(e.value)
    assert 'Do not treat that wider keyword population' in str(e.value)


# ===========================================================================
# Consolidated from test_suggestion_count_uncertainty.py
# ===========================================================================

"""Suggestion counts keep the uncertainty reported by GSA's aggregation."""
import asyncio

import pytest
import gsa_calc_mcp.server as srv


@pytest.mark.parametrize('bound,approximate', [(5, True), (0, False), (-1, True), (None, True)])
def test_suggestion_counts_expose_source_uncertainty(monkeypatch, bound, approximate):
    aggregation = {'buckets': [{'key': 'Help Desk Specialist V', 'doc_count': 15}],
                   'sum_other_doc_count': 7}
    if bound is not None:
        aggregation['doc_count_error_upper_bound'] = bound

    async def source(*args, **kwargs):
        return {'aggregations': {'labor_category': aggregation},
                'hits': {'total': {'value': 160, 'relation': 'eq'}}}

    monkeypatch.setattr(srv, '_get', source)
    result = asyncio.run(srv.suggest_contains('labor_category', 'help desk'))
    assert result['suggestions'][0]['count'] == 15
    assert result['suggestions'][0]['count_is_approximate'] is approximate
    assert result['counts_are_approximate'] is approximate
    assert result['doc_count_error_upper_bound'] == bound
    assert result['truncated'] is True and result['other_records'] == 7
    if bound == 5:
        assert 'approximate' in result['_count_note'] and '5' in result['_count_note']
    if bound == 0:
        assert 'approximate' not in result.get('_count_note', '')


def test_bucket_uncertainty_does_not_hide_lower_bound_total(monkeypatch):
    async def source(*args, **kwargs):
        return {'aggregations': {'vendor_name': {'buckets': [],
                'doc_count_error_upper_bound': 5, 'sum_other_doc_count': 0}},
                'hits': {'total': {'value': 10000, 'relation': 'gte'}}}

    monkeypatch.setattr(srv, '_get', source)
    result = asyncio.run(srv.suggest_contains('vendor_name', 'systems'))
    assert result['total_matching_records_is_lower_bound']
    assert 'at least 10000' in result['_count_note']
    assert 'approximate' in result['_count_note']


# ===========================================================================
# Consolidated from test_vendor_card_description.py
# ===========================================================================

"""Vendor subset answers must disclose incomplete pagination."""
import asyncio

from gsa_calc_mcp.server import mcp


def test_exported_vendor_card_description_requires_complete_or_partial_answer():
    tool = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "vendor_rate_card")
    description = tool.description
    assert "fetch every page" in description
    assert "page=next_page" in description
    assert "has_more is false" in description
    assert "role-specific subset" in description
    assert "say clearly that the results are partial" in description
    assert "returned_range" in description and "total_rates" in description
    assert "Do not claim a role is absent" in description
    assert "page" in tool.model_dump(by_alias=True)["inputSchema"]["properties"]


# ===========================================================================
# Consolidated from test_vendor_whole_word.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""1.0.23: vendor_rate_card and GSA's substring vendor discovery.

suggest-contains matches inside words, so 'SAIC' found 'SAICAM CORPORATION,
INC.' (an electrical contractor) and returned its card as SAIC's.
"""

import asyncio

import pytest

import gsa_calc_mcp.server as srv
from gsa_calc_mcp.server import mcp




def _payload_vendor_whole_word(result):
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


def _rates(vendor: str) -> dict:
    row = {"labor_category": "Analyst", "current_price": 100.0, "vendor_name": vendor}
    return {"hits": {"total": {"value": 1, "relation": "eq"}, "hits": [{"_source": row}]},
            "aggregations": {"labor_category": {"buckets": [{"key": "Analyst", "doc_count": 1}],
                                                "sum_other_doc_count": 0}}}


class _Gsa:
    """Answers suggest-contains with the given vendors, then a one-row card."""

    def __init__(self, vendors: list[tuple[str, int]]):
        self.vendors = vendors
        self.searched: list[str] = []

    async def __call__(self, qs: str):
        if "suggest-contains=" in qs:
            buckets = [{"key": k, "doc_count": c} for k, c in self.vendors]
            return {"hits": {"total": {"value": 0}, "hits": []},
                    "aggregations": {"vendor_name": {"buckets": buckets, "sum_other_doc_count": 0}}}
        self.searched.append(qs)
        return _rates("x")


def _card(monkeypatch, vendors, name):
    gsa = _Gsa(vendors)
    monkeypatch.setattr(srv, "_get", gsa)
    return gsa, _payload_vendor_whole_word(asyncio.run(mcp.call_tool("vendor_rate_card", {"vendor_name": name})))


def test_acronym_inside_a_longer_name_is_not_that_vendor(monkeypatch):
    gsa, r = _card(monkeypatch, [("SAICAM CORPORATION, INC.", 2)], "SAIC")
    assert "No vendor named 'SAIC'" in r["error"]
    assert "SAICAM CORPORATION, INC." in r["error"]
    assert "Science Applications" in r["error"]
    assert r["_candidates"] == [{"value": "SAICAM CORPORATION, INC.", "count": 2}]
    assert "rates" not in r and gsa.searched == []


def test_whole_word_match_wins_over_a_bigger_substring_match(monkeypatch):
    vendors = [("SAICAM CORPORATION, INC.", 50), ("SAIC GEMINI, INC.", 3)]
    gsa, r = _card(monkeypatch, vendors, "SAIC")
    assert r["vendor"] == "SAIC GEMINI, INC."
    assert "among names with it as a whole word" in r["_note"]
    assert "_match_note" not in r


def test_lowercase_partial_name_still_returns_a_card_with_a_note(monkeypatch):
    gsa, r = _card(monkeypatch, [("LOCKHEED MARTIN CORPORATION", 40)], "lockh")
    assert r["vendor"] == "LOCKHEED MARTIN CORPORATION"
    assert "matched only inside the longer name" in r["_match_note"]


def test_partial_name_that_is_a_whole_word_is_unchanged(monkeypatch):
    gsa, r = _card(monkeypatch, [("BOOZ ALLEN HAMILTON INC", 1900)], "booz")
    assert r["vendor"] == "BOOZ ALLEN HAMILTON INC"
    assert "_match_note" not in r and "_note" not in r
    assert "error" not in r


def test_full_name_with_suffix_inside_a_longer_name_is_not_that_vendor(monkeypatch):
    vendors = [("REEL IMPACT, INC.", 27), ("INFOPACT, INC.", 5)]
    gsa, r = _card(monkeypatch, vendors, "PACT, INC.")
    assert "No vendor named 'PACT, INC.'" in r["error"]
    assert "REEL IMPACT, INC." in r["error"]
    assert "rates" not in r and gsa.searched == []
