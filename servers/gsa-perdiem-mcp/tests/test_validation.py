from __future__ import annotations

# SPDX-License-Identifier: MIT
"""Validation tests for gsa-perdiem-mcp.

All tests route through mcp.call_tool. Live tests (MCP_LIVE_TESTS=1) are
gated, need PERDIEM_API_KEY for city lookups, and use few requests.
"""

import asyncio
import json
import os
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver import exceptions as mcp_errors

_UNEXPECTED_TOOL_ERROR = getattr(mcp_errors, "UnexpectedToolError", ())

import gsa_perdiem_mcp.server as srv
from gsa_perdiem_mcp.server import mcp


@pytest.fixture(autouse=True)
def _gsa_city_fallback(monkeypatch):
    # These tests feed fake GSA city responses, so they exercise the GSA
    # fallback; test_city_local.py covers the bundled city path.
    monkeypatch.setattr(srv, "_resolve_city_locally", lambda *args: None)


LIVE = os.environ.get("MCP_LIVE_TESTS") == "1"


@pytest.fixture(autouse=True)
def _reset_client():
    srv._client = None
    srv._pacing_lock = None
    srv._last_credentialed_request_completed = None
    yield
    srv._client = None
    srv._pacing_lock = None
    srv._last_credentialed_request_completed = None


async def _call(name: str, **kwargs):
    return await mcp.call_tool(name, kwargs)


async def _call_expect_error(name: str, match: str, **kwargs):
    try:
        await mcp.call_tool(name, kwargs)
    except ToolError as e:
        assert not isinstance(e, _UNEXPECTED_TOOL_ERROR), f"unexpected crash: {e}"
        assert match.lower() in str(e).lower(), f"expected {match!r}, got: {e}"
        return
    raise AssertionError(f"expected error matching {match!r}, call succeeded")


def _payload(result):
    # mcp>=2.0 returns CallToolResult; mcp 1.x returned (content, structured).
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


# ---------------------------------------------------------------------------
# Helper unit tests
# ---------------------------------------------------------------------------

def test_current_fiscal_year_returns_int():
    fy = srv._current_fiscal_year()
    assert isinstance(fy, int)
    assert 2024 <= fy <= 2040


def test_validate_state_rejects_lowercase_non_state():
    with pytest.raises(ValueError, match="USPS"):
        srv._validate_state("zz")


def test_validate_state_accepts_lowercase():
    assert srv._validate_state("ma") == "MA"


def test_validate_state_strips_whitespace():
    assert srv._validate_state(" MA ") == "MA"


def test_validate_state_rejects_digit():
    with pytest.raises(ValueError, match="USPS"):
        srv._validate_state("M1")


def test_validate_state_rejects_none():
    with pytest.raises(ValueError, match="required"):
        srv._validate_state(None)


def test_validate_state_rejects_non_string():
    with pytest.raises(ValueError, match="2-letter"):
        srv._validate_state(42)


def test_validate_state_accepts_dc():
    assert srv._validate_state("DC") == "DC"


def test_validate_state_accepts_territory():
    assert srv._validate_state("PR") == "PR"


def test_validate_zip_accepts_5_digit():
    assert srv._validate_zip("02101") == "02101"


def test_validate_zip_accepts_zip_plus_4():
    assert srv._validate_zip("02101-1234") == "02101"


def test_validate_zip_rejects_4_digit():
    with pytest.raises(ValueError, match="5-digit"):
        srv._validate_zip("1234")


def test_validate_zip_rejects_alpha():
    with pytest.raises(ValueError, match="5-digit"):
        srv._validate_zip("ABCDE")


def test_validate_zip_rejects_empty():
    with pytest.raises(ValueError, match="5-digit"):
        srv._validate_zip("")


def test_validate_zip_rejects_none():
    with pytest.raises(ValueError, match="required"):
        srv._validate_zip(None)


def test_validate_city_rejects_null_byte():
    with pytest.raises(ValueError, match="control"):
        srv._validate_city("Boston\x00")


def test_validate_city_rejects_newline():
    with pytest.raises(ValueError, match="control"):
        srv._validate_city("Boston\n")


def test_validate_city_sanitizes_slash():
    # Round 7: GSA publishes composite NSA names like "Boston / Cambridge";
    # users paste them verbatim. Slashes become spaces instead of erroring.
    assert srv._validate_city("Boston/Cambridge") == "Boston Cambridge"
    assert srv._validate_city("Boston / Cambridge") == "Boston Cambridge"


def test_validate_city_rejects_backslash():
    with pytest.raises(ValueError, match="slash"):
        srv._validate_city("Boston\\x")


def test_validate_city_rejects_path_traversal():
    with pytest.raises(ValueError, match="'\\.\\.'"):
        srv._validate_city("..")


def test_validate_city_rejects_path_traversal_embedded():
    with pytest.raises(ValueError, match="'\\.\\.'"):
        srv._validate_city("Boston..")


def test_validate_city_rejects_empty():
    with pytest.raises(ValueError, match="empty"):
        srv._validate_city("")


def test_validate_city_rejects_whitespace():
    with pytest.raises(ValueError, match="empty"):
        srv._validate_city("   ")


def test_validate_city_rejects_over_100_chars():
    with pytest.raises(ValueError, match="100 chars"):
        srv._validate_city("x" * 200)


def test_validate_city_strips_whitespace():
    assert srv._validate_city("  Boston  ") == "Boston"


def test_validate_city_accepts_period():
    assert srv._validate_city("St. Louis") == "St. Louis"


def test_validate_travel_month_accepts_jan():
    assert srv._validate_travel_month("Jan") == "Jan"


def test_validate_travel_month_normalizes_lowercase():
    assert srv._validate_travel_month("jan") == "Jan"


def test_validate_travel_month_normalizes_full_name():
    assert srv._validate_travel_month("January") == "Jan"


def test_validate_travel_month_rejects_garbage():
    with pytest.raises(ValueError, match="exact month"):
        srv._validate_travel_month("xyz")


def test_validate_travel_month_rejects_one_char():
    with pytest.raises(ValueError, match="exact month"):
        srv._validate_travel_month("J")


def test_validate_travel_month_passes_none():
    assert srv._validate_travel_month(None) is None


def test_validate_travel_month_passes_empty_as_none():
    assert srv._validate_travel_month("") is None


def test_validate_fiscal_year_default_is_current():
    fy = srv._validate_fiscal_year(None)
    assert fy == srv._current_fiscal_year()


def test_validate_fiscal_year_rejects_negative():
    with pytest.raises(ValueError, match="out of range"):
        srv._validate_fiscal_year(-1)


def test_validate_fiscal_year_rejects_zero():
    with pytest.raises(ValueError, match="out of range"):
        srv._validate_fiscal_year(0)


def test_validate_fiscal_year_rejects_1900():
    with pytest.raises(ValueError, match="out of range"):
        srv._validate_fiscal_year(1900)


def test_validate_fiscal_year_rejects_far_future():
    with pytest.raises(ValueError, match="out of range"):
        srv._validate_fiscal_year(9999)


def test_validate_fiscal_year_accepts_string_int():
    fy = srv._validate_fiscal_year("2026")
    assert fy == 2026


def test_validate_fiscal_year_rejects_string_non_numeric():
    with pytest.raises(ValueError, match="year like"):
        srv._validate_fiscal_year("abc")


def test_validate_fiscal_year_rejects_bool():
    with pytest.raises(ValueError, match="not bool"):
        srv._validate_fiscal_year(True)


def test_normalize_city_for_url_encodes_slash():
    r = srv._normalize_city_for_url("Boston/Cambridge")
    # slash should be %2F after our override, but slash should not appear
    # in practice city names are validated to reject it. Direct call here
    # ensures _normalize doesn't leak the slash.
    assert "/" not in r


def test_normalize_city_for_url_encodes_path_traversal_dots():
    # Even if validate_city wasn't run, normalize should at least
    # percent-encode the dots-and-slashes so the URL router can't
    # traverse.
    r = srv._normalize_city_for_url("../../admin")
    assert "/" not in r


def test_normalize_city_replaces_apostrophe():
    r = srv._normalize_city_for_url("Martha's Vineyard")
    assert "'" not in r
    assert "%27" not in r
    assert "Martha" in r


# ---------------------------------------------------------------------------
# Tool-level validation (pydantic + handler)
# ---------------------------------------------------------------------------

def test_lookup_city_rejects_empty_city():
    asyncio.run(_call_expect_error("lookup_city_perdiem", "empty", city="", state="MA"))


def test_lookup_city_rejects_bad_state():
    asyncio.run(_call_expect_error("lookup_city_perdiem", "USPS", city="Boston", state="ZZ"))


def test_lookup_city_rejects_path_traversal():
    # Slashes sanitize to spaces, so '../../admin' trips the '..' check.
    asyncio.run(_call_expect_error(
        "lookup_city_perdiem", "'..'", city="../../admin", state="MA"
    ))


def test_lookup_city_rejects_dot_dot():
    # Pure '..' with no slash should trip the '..' check.
    asyncio.run(_call_expect_error(
        "lookup_city_perdiem", "'..'", city="Boston..", state="MA"
    ))


def test_validate_city_still_rejects_backslash_variant():
    with pytest.raises(ValueError, match="slash"):
        srv._validate_city("Boston\\Cambridge")


def test_lookup_city_rejects_null_byte():
    asyncio.run(_call_expect_error(
        "lookup_city_perdiem", "control", city="Boston\x00", state="MA"
    ))


def test_lookup_city_rejects_bad_fy():
    asyncio.run(_call_expect_error(
        "lookup_city_perdiem", "out of range",
        city="Boston", state="MA", fiscal_year=9999,
    ))


def test_lookup_zip_rejects_4_digit():
    asyncio.run(_call_expect_error("lookup_zip_perdiem", "5-digit", zip_code="1234"))


def test_lookup_zip_rejects_alpha():
    asyncio.run(_call_expect_error("lookup_zip_perdiem", "5-digit", zip_code="ABCDE"))


def test_lookup_state_rates_rejects_bad_state():
    asyncio.run(_call_expect_error("lookup_state_rates", "USPS", state="ZZ"))


def test_estimate_travel_cost_rejects_zero_nights():
    asyncio.run(_call_expect_error(
        "estimate_travel_cost", "must be >= 1",
        city="Boston", state="MA", num_nights=0,
    ))


def test_estimate_travel_cost_rejects_huge_nights():
    asyncio.run(_call_expect_error(
        "estimate_travel_cost", "exceeds maximum",
        city="Boston", state="MA", num_nights=10000,
    ))


def test_estimate_travel_cost_rejects_bad_month():
    asyncio.run(_call_expect_error(
        "estimate_travel_cost", "exact month",
        city="Boston", state="MA", num_nights=3, travel_month="xyz"
    ))


def test_compare_locations_rejects_empty():
    asyncio.run(_call_expect_error("compare_locations", "non-empty", locations=[]))


def test_compare_locations_rejects_too_many():
    asyncio.run(_call_expect_error(
        "compare_locations", "up to",
        locations=[{"city": "Boston", "state": "MA"}] * 30,
    ))


def test_compare_locations_rejects_non_dict_entry():
    asyncio.run(_call_expect_error(
        "compare_locations", "dict",
        locations=["Boston, MA"],
    ))


def test_get_mie_breakdown_rejects_bad_fy():
    asyncio.run(_call_expect_error("get_mie_breakdown", "out of range", fiscal_year=1900))


# ---------------------------------------------------------------------------
# Response-shape defense (offline mocking)
# ---------------------------------------------------------------------------

def _mock_get(response):
    """Replace srv._get with a fake that returns response; return the original."""
    orig = srv._get
    async def fake(path):
        return response
    srv._get = fake
    return orig


def _restore_get(orig):
    srv._get = orig


def test_parse_rate_entry_handles_none_entry():
    r = srv._parse_rate_entry(None)
    assert r["city"] is None
    assert r["county"] == "N/A"
    assert r["meals"] == 0


def test_parse_rate_entry_handles_none_months():
    r = srv._parse_rate_entry({"city": "X", "months": None, "meals": 50})
    assert r["lodging_by_month"] == {}
    assert r["has_monthly_data"] is False


def test_parse_rate_entry_handles_single_month_dict():
    """XML-to-JSON collapse: months.month is a dict, not a list."""
    r = srv._parse_rate_entry({
        "city": "X", "county": "Y", "meals": 50,
        "months": {"month": {"short": "Jan", "value": 100}},
    })
    assert r["lodging_by_month"] == {"Jan": 100}


def test_parse_rate_entry_handles_null_month_value():
    # Round 7: a null month value is MISSING data, not a $0 rate. It must
    # not poison lodging_min or flip the seasonal flag.
    r = srv._parse_rate_entry({
        "city": "X", "county": "Y", "meals": 50,
        "months": {"month": [{"short": "Jan", "value": None}, {"short": "Feb", "value": 100}]},
    })
    assert "Jan" not in r["lodging_by_month"]
    assert r["lodging_by_month"]["Feb"] == 100
    assert r["lodging_min"] == 100
    assert r["months_without_data"] == ["Jan"]


def test_parse_rate_entry_handles_string_meals():
    r = srv._parse_rate_entry({"city": "X", "meals": "50"})
    assert r["meals"] == 50


def test_parse_rate_entry_handles_none_meals():
    r = srv._parse_rate_entry({"city": "X", "meals": None})
    assert r["meals"] == 0


def test_parse_rate_entry_handles_missing_city():
    r = srv._parse_rate_entry({"county": "Y", "meals": 50})
    assert r["city"] is None


def test_parse_rate_entry_standard_rate_flag():
    r = srv._parse_rate_entry({"city": "Standard Rate", "meals": 50})
    assert r["is_standard_rate"] is True


def test_parse_rate_entry_non_string_city():
    r = srv._parse_rate_entry({"city": 42, "meals": 10})
    assert r["city"] == "42"


def test_select_best_rate_handles_none_response():
    assert srv._select_best_rate(None) is None


def test_select_best_rate_handles_list_response():
    assert srv._select_best_rate([]) is None


def test_select_best_rate_handles_empty_rates():
    assert srv._select_best_rate({"rates": []}) is None


def test_select_best_rate_handles_none_rate_list():
    assert srv._select_best_rate({"rates": [{"rate": None}]}) is None


def test_select_best_rate_handles_none_entry_in_list():
    r = srv._select_best_rate({"rates": [{"rate": [None, {"city": "X", "meals": 10}]}]})
    assert r["city"] == "X"


def test_select_best_rate_exact_match_wins():
    r = srv._select_best_rate(
        {"rates": [{"rate": [
            {"city": "Other", "meals": 10},
            {"city": "Boston", "meals": 20},
            {"city": "Standard Rate", "meals": 5},
        ]}]},
        query_city="Boston",
    )
    assert r["city"] == "Boston"


def test_select_best_rate_composite_match():
    r = srv._select_best_rate(
        {"rates": [{"rate": [
            {"city": "Boston / Cambridge", "meals": 92},
            {"city": "Standard Rate", "meals": 50},
        ]}]},
        query_city="Boston",
    )
    assert r["city"] == "Boston / Cambridge"


def test_select_best_rate_prefers_nsa_over_standard():
    r = srv._select_best_rate(
        {"rates": [{"rate": [
            {"city": "Standard Rate", "meals": 68},
            {"city": "Some City", "meals": 80},
        ]}]},
    )
    assert r["city"] == "Some City"


def test_lookup_city_handles_empty_api_response():
    """Tool returns friendly error, not a crash, when API returns empty rates."""
    orig = _mock_get({"rates": [], "errors": None})
    try:
        r = asyncio.run(srv.lookup_city_perdiem(city="Xyzzyx", state="MA"))
        assert "error" in r
        assert "No rates found" in r["error"]
    finally:
        _restore_get(orig)


def test_lookup_city_handles_none_api_response():
    orig = _mock_get(None)
    try:
        r = asyncio.run(srv.lookup_city_perdiem(city="Boston", state="MA"))
        assert "error" in r
    finally:
        _restore_get(orig)


def test_lookup_city_handles_shape_variance():
    """Missing months key, None meals, unusual month values - should not crash."""
    orig = _mock_get({
        "rates": [{"rate": [{
            "city": "Boston",
            "county": "Suffolk",
            "meals": None,
            "months": None,
        }]}],
    })
    try:
        r = asyncio.run(srv.lookup_city_perdiem(city="Boston", state="MA"))
        assert r["mie_daily"] == 0
        assert "no monthly lodging data" in r["lodging_range"]
    finally:
        _restore_get(orig)


def test_lookup_state_rates_handles_none_response():
    orig = _mock_get(None)
    try:
        r = asyncio.run(srv.lookup_state_rates(state="CA", fiscal_year=2020))
        assert r["nsa_count"] == 0
        assert r["rates"] == []
    finally:
        _restore_get(orig)


def test_lookup_state_rates_filters_out_standard_rate():
    orig = _mock_get({"rates": [{"rate": [
        {"city": "Anchorage", "meals": 80, "months": {"month": [{"short":"Jan","value":100}]}},
        {"city": "Standard Rate", "meals": 68, "months": {"month": [{"short":"Jan","value":110}]}},
    ]}]})
    try:
        # CO, not AK: OCONUS states short-circuit before the API call now.
        r = asyncio.run(srv.lookup_state_rates(state="CO", fiscal_year=2020))
        assert r["nsa_count"] == 1
        assert r["rates"][0]["city"] == "Anchorage"
    finally:
        _restore_get(orig)


def test_mie_breakdown_handles_list_response():
    orig = _mock_get([
        {"total": 68, "breakfast": 16, "FirstLastDay": 51},
        {"total": 74, "breakfast": 18},  # missing FirstLastDay
    ])
    try:
        r = asyncio.run(srv.get_mie_breakdown(fiscal_year=2020))
        assert len(r["tiers"]) == 2
        # 2nd tier should compute first_last as total * 0.75
        assert r["tiers"][1]["first_last_day_75pct"] == round(74 * 0.75, 2)
    finally:
        _restore_get(orig)


def test_mie_breakdown_handles_none_response():
    orig = _mock_get(None)
    try:
        r = asyncio.run(srv.get_mie_breakdown(fiscal_year=2020))
        assert r["tiers"] == []
    finally:
        _restore_get(orig)


def test_mie_breakdown_handles_none_tier():
    orig = _mock_get([{"total": 68}, None, {"total": 80}])
    try:
        r = asyncio.run(srv.get_mie_breakdown(fiscal_year=2020))
        assert len(r["tiers"]) == 2
        assert [t["total"] for t in r["tiers"]] == [68.0, 80.0]
    finally:
        _restore_get(orig)


def test_mie_breakdown_handles_string_total():
    orig = _mock_get([{"total": "68", "breakfast": "16"}])
    try:
        r = asyncio.run(srv.get_mie_breakdown(fiscal_year=2020))
        assert r["tiers"][0]["total"] == 68
        assert r["tiers"][0]["breakfast"] == 16
    finally:
        _restore_get(orig)


def test_estimate_travel_cost_single_night():
    """1-night trip = 2 travel days = 2 * first_last_mie."""
    orig = _mock_get({
        "rates": [{"rate": [{
            "city": "Boston",
            "meals": 100,
            "months": {"month": [{"short":"Jan","value":200}]},
        }]}],
    })
    try:
        r = asyncio.run(srv.estimate_travel_cost(city="Boston", state="MA", num_nights=1))
        assert r["num_nights"] == 1
        assert r["travel_days"] == 2
        # First+last = 2 days at 75% of 100 = 150 total MIE
        assert r["mie_total"] == 150
    finally:
        _restore_get(orig)


def test_estimate_travel_cost_uses_travel_month_rate():
    orig = _mock_get({
        "rates": [{"rate": [{
            "city": "Boston",
            "meals": 100,
            "months": {"month": [{"short":"Jan","value":200},{"short":"Jul","value":400}]},
        }]}],
    })
    try:
        r = asyncio.run(srv.estimate_travel_cost(
            city="Boston", state="MA", num_nights=3, travel_month="Jul"
        ))
        assert r["nightly_lodging"] == 400
        assert r["rate_month"] == "Jul"
    finally:
        _restore_get(orig)


# ---------------------------------------------------------------------------
# HTTP layer defense
# ---------------------------------------------------------------------------

class _FakeResp:
    def __init__(self, status_code=200, text='', content_type='application/json'):
        self.status_code = status_code
        self.text = text
        self.headers = {"content-type": content_type}
    def json(self):
        return json.loads(self.text)
    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx
            raise httpx.HTTPStatusError("err", request=None, response=self)


@pytest.fixture
def offline_key(monkeypatch):
    """A synthetic key so mocked HTTP tests reach the response handling."""
    monkeypatch.setenv("PERDIEM_API_KEY", "offline-test-only")
    monkeypatch.delenv("PERDIEM_HOSTED", raising=False)


def _install_fake_client(resp_or_exc):
    class FC:
        is_closed = False
        async def get(self, url, headers=None):
            if isinstance(resp_or_exc, Exception):
                raise resp_or_exc
            return resp_or_exc
    srv._client = FC()


_UNREADABLE = (
    "The government's GSA Per Diem API isn't responding right now (sent an "
    "unreadable response). This is on the government's side; try again in a "
    "few minutes."
)


def test_get_handles_html_200(offline_key):
    _install_fake_client(_FakeResp(200, "<html>maint</html>", "text/html"))
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv._get("x"))
    assert str(exc.value) == _UNREADABLE
    assert "maint" not in str(exc.value)


def test_get_handles_empty_200(offline_key):
    _install_fake_client(_FakeResp(200, "", "application/json"))
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv._get("x"))
    assert str(exc.value) == _UNREADABLE


def test_get_handles_truncated_json(offline_key):
    _install_fake_client(_FakeResp(200, "{\"rates\":[{", "application/json"))
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv._get("x"))
    assert str(exc.value) == _UNREADABLE
    assert "rates" not in str(exc.value)


def test_get_handles_timeout(offline_key):
    import httpx
    _install_fake_client(httpx.TimeoutException("read timed out on socket 42"))
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv._get("x"))
    assert str(exc.value) == (
        "The government's GSA Per Diem API isn't responding right now (timed out). "
        "This is on the government's side; try again in a few minutes."
    )
    assert "socket 42" not in str(exc.value)


def test_get_handles_connect_error(offline_key):
    import httpx
    _install_fake_client(httpx.ConnectError("[Errno 61] Connection refused"))
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv._get("x"))
    assert str(exc.value) == (
        "The government's GSA Per Diem API isn't responding right now (could not "
        "connect). This is on the government's side; try again in a few minutes."
    )
    assert "Errno" not in str(exc.value)


def test_get_formats_403(offline_key):
    _install_fake_client(_FakeResp(403, "{}", "application/json"))
    with pytest.raises(ToolError, match="rejected the configured PERDIEM_API_KEY"):
        asyncio.run(srv._get("x"))


def test_get_formats_429_local(offline_key):
    _install_fake_client(_FakeResp(429, '{"error":{"code":"OVER_RATE_LIMIT"}}', "application/json"))
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv._get("x"))
    assert str(exc.value) == (
        "The government's GSA Per Diem API is limiting requests right now. A "
        "PERDIEM_API_KEY allows 1,000 calls an hour by default. This is on the "
        "government's side. Wait a few minutes before trying again."
    )
    assert "OVER_RATE_LIMIT" not in str(exc.value)


def test_get_formats_429_with_retry_after(offline_key):
    resp = _FakeResp(429, "{}", "application/json")
    resp.headers["Retry-After"] = "300"
    _install_fake_client(resp)
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv._get("x"))
    assert str(exc.value).endswith("This is on the government's side. Try again in about 5 minutes.")


def test_get_formats_429_hosted(offline_key, monkeypatch):
    monkeypatch.setenv("PERDIEM_HOSTED", "1")
    _install_fake_client(_FakeResp(429, '{"error":{}}', "application/json"))
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv._get("x"))
    assert str(exc.value) == (
        "The government's GSA Per Diem API is limiting requests right now. This is "
        "on the government's side. Wait a few minutes before trying again."
    )


def test_get_formats_500(offline_key):
    _install_fake_client(_FakeResp(500, "internal error detail", "text/plain"))
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv._get("x"))
    msg = str(exc.value)
    assert msg == (
        "The government's GSA Per Diem API isn't responding right now (error 500). "
        "This is on the government's side; try again in a few minutes."
    )
    assert "internal error detail" not in msg
    assert "non-ASCII" not in msg


def test_get_formats_other_status(offline_key):
    _install_fake_client(_FakeResp(502, "<html>bad gateway page</html>", "text/html"))
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv._get("x"))
    assert "(error 502)" in str(exc.value)
    assert "bad gateway page" not in str(exc.value)


def test_format_error_404_has_no_body():
    msg = srv._format_error(404, "secret upstream body")
    assert msg == (
        "HTTP 404: Endpoint not found. If you passed a city with '..' or a "
        "slash, it may have been rejected by the API router."
    )


def test_format_error_handles_bytes():
    msg = srv._format_error(500, b"<html>oops</html>")
    assert "(error 500)" in msg and "oops" not in msg


def test_format_error_handles_none():
    assert "(error 500)" in srv._format_error(500, None)


def test_clean_error_body_strips_html():
    r = srv._clean_error_body("<html><head><title>Err 500</title></head></html>")
    assert "Err 500" in r
    assert "<html>" not in r


def test_get_api_key_uses_env(monkeypatch):
    monkeypatch.setenv("PERDIEM_API_KEY", "test-key-123")
    assert srv._get_api_key() == "test-key-123"


def test_get_api_key_requires_a_key(monkeypatch):
    monkeypatch.delenv("PERDIEM_API_KEY", raising=False)
    monkeypatch.delenv("PERDIEM_HOSTED", raising=False)
    with pytest.raises(ToolError, match="https://api.data.gov/signup/"):
        srv._get_api_key()


def test_get_api_key_treats_whitespace_as_missing(monkeypatch):
    monkeypatch.setenv("PERDIEM_API_KEY", "   ")
    monkeypatch.delenv("PERDIEM_HOSTED", raising=False)
    with pytest.raises(ToolError, match="set PERDIEM_API_KEY"):
        srv._get_api_key()


# ---------------------------------------------------------------------------
# LIVE tests (require real API calls; gated to stay under rate limits)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_lookup_boston():
    r = asyncio.run(_call("lookup_city_perdiem", city="Boston", state="MA"))
    data = _payload(r)
    assert "Boston" in (data.get("matched_city") or "")
    assert data.get("mie_daily", 0) > 0


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_state_rates_ma():
    r = asyncio.run(_call("lookup_state_rates", state="MA"))
    data = _payload(r)
    assert data.get("nsa_count", 0) > 5


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_mie_breakdown():
    r = asyncio.run(_call("get_mie_breakdown"))
    data = _payload(r)
    tiers = data.get("tiers", [])
    assert len(tiers) >= 5
    assert all(t.get("total", 0) > 0 for t in tiers)


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_typographic_apostrophe_matches_exact():
    """Regression from round 6 P1: U+2019 apostrophe used to silently match Andover."""
    r = asyncio.run(_call("lookup_city_perdiem", city="Martha\u2019s Vineyard", state="MA"))
    data = _payload(r)
    assert "Martha" in (data.get("matched_city") or "")
    assert "Vineyard" in (data.get("matched_city") or "")
    assert data.get("match_type") == "exact"


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_unmatched_city_flagged():
    """Regression from round 6 P1: querying a city not in any NSA used to
    silently return the first NSA with no warning."""
    # r8 note: "Santa Rosa Beach, FL" began resolving via the API's own
    # resolver when FY2027 rates landed (match_type api_resolved, Okaloosa /
    # Walton county), which is CORRECT server behavior; the old pin was
    # yesterday's data reality. Muleshoe TX (tiny panhandle town, never an
    # NSA) keeps this test on its actual purpose: unmatched cities are
    # flagged, not silently wrong.
    r = asyncio.run(_call("lookup_city_perdiem", city="Muleshoe", state="TX"))
    data = _payload(r)
    assert data.get("match_type") in ("standard_fallback", "unmatched_nsa")
    assert data.get("match_note")  # must have explanatory note


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_st_louis_no_period_matches():
    """'St Louis' without period should normalize-match 'St. Louis'."""
    r = asyncio.run(_call("lookup_city_perdiem", city="St Louis", state="MO"))
    data = _payload(r)
    assert "Louis" in (data.get("matched_city") or "")
    assert data.get("match_type") == "exact"


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_winston_salem_returns_standard():
    """Winston-Salem is not a listed NSA; should return Standard Rate with
    a fallback flag rather than silently matching a random NSA."""
    r = asyncio.run(_call("lookup_city_perdiem", city="Winston-Salem", state="NC"))
    data = _payload(r)
    assert data.get("matched_city") == "Standard Rate"
    assert data.get("match_type") == "standard_fallback"


@pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")
def test_live_estimate_travel_cost():
    r = asyncio.run(_call(
        "estimate_travel_cost",
        city="Boston", state="MA", num_nights=3, travel_month="Jul",
    ))
    data = _payload(r)
    assert data.get("grand_total", 0) > 100
    assert data.get("rate_month") == "Jul"


# ---------------------------------------------------------------------------
# Additional coverage
# ---------------------------------------------------------------------------

def test_safe_dict_returns_empty_for_none():
    assert srv._safe_dict(None) == {}


def test_safe_dict_returns_empty_for_list():
    assert srv._safe_dict([1, 2]) == {}


def test_safe_dict_passes_dict():
    assert srv._safe_dict({"a": 1}) == {"a": 1}


def test_as_list_passes_list():
    assert srv._as_list([1, 2]) == [1, 2]


def test_as_list_wraps_dict():
    assert srv._as_list({"a": 1}) == [{"a": 1}]


def test_as_list_empty_for_none():
    assert srv._as_list(None) == []


def test_as_list_wraps_scalar():
    assert srv._as_list(42) == [42]


def test_safe_int_handles_null_string():
    assert srv._safe_int("null") == 0
    assert srv._safe_int("None") == 0
    assert srv._safe_int("") == 0


def test_safe_int_handles_string_int():
    assert srv._safe_int("42") == 42


def test_safe_int_returns_default_for_garbage():
    assert srv._safe_int("abc", default=999) == 999


def test_safe_number_filters_nan():
    assert srv._safe_number(float("nan")) == 0.0


def test_safe_number_filters_inf():
    assert srv._safe_number(float("inf")) == 0.0
    assert srv._safe_number(float("-inf")) == 0.0


def test_safe_number_passes_float():
    assert srv._safe_number(3.14) == 3.14


def test_safe_number_passes_int():
    assert srv._safe_number(5) == 5.0


def test_parse_rate_entry_skips_month_with_no_short():
    r = srv._parse_rate_entry({
        "city": "X",
        "months": {"month": [{"value": 100}, {"short": "Jan", "value": 200}]},
    })
    assert "Jan" in r["lodging_by_month"]
    assert len(r["lodging_by_month"]) == 1


def test_parse_rate_entry_skips_empty_short():
    r = srv._parse_rate_entry({
        "city": "X",
        "months": {"month": [{"short": "", "value": 100}]},
    })
    assert r["lodging_by_month"] == {}


def test_parse_rate_entry_with_null_months_dict():
    r = srv._parse_rate_entry({"city": "X", "months": {"month": None}})
    assert r["lodging_by_month"] == {}


def test_parse_rate_entry_non_dict_county():
    r = srv._parse_rate_entry({"city": "X", "county": 42, "meals": 10})
    assert r["county"] == "N/A"


def test_select_best_rate_query_city_no_match_prefers_standard():
    """When query doesn't match any NSA, prefer Standard Rate over random NSA.
    This was a P1 silent-wrong bug found during live audit (round 6)."""
    r = srv._select_best_rate(
        {"rates": [{"rate": [
            {"city": "Other", "meals": 10},
            {"city": "Standard Rate", "meals": 5},
        ]}]},
        query_city="Boston",
    )
    assert r["city"] == "Standard Rate"
    assert r["match_type"] == "standard_fallback"


def test_select_best_rate_query_no_match_no_standard_is_api_resolved():
    """Round 7: a response with NSA rows and NO Standard Rate row means the
    API resolved the query city to those rate areas (live-verified with
    Washington/DC and Penasco/NM). Tag it api_resolved, not a warning."""
    r = srv._select_best_rate(
        {"rates": [{"rate": [
            {"city": "Other", "meals": 10},
        ]}]},
        query_city="Boston",
    )
    assert r["city"] == "Other"
    assert r["match_type"] == "api_resolved"


def test_select_best_rate_typographic_apostrophe_matches():
    """P1 fix from round 6: 'Martha\u2019s Vineyard' must match the API's
    'Martha's Vineyard' (ASCII apostrophe) after normalization."""
    r = srv._select_best_rate(
        {"rates": [{"rate": [
            {"city": "Andover", "meals": 80, "months": {"month": [{"short":"Jan","value":137}]}},
            {"city": "Martha's Vineyard", "meals": 92, "months": {"month": [{"short":"Jan","value":196}]}},
        ]}]},
        query_city="Martha\u2019s Vineyard",  # typographic (U+2019)
    )
    assert r["city"] == "Martha's Vineyard"
    assert r["match_type"] == "exact"


def test_select_best_rate_punctuation_insensitive_match():
    """'St Louis' (no period) should match 'St. Louis' via normalization."""
    r = srv._select_best_rate(
        {"rates": [{"rate": [
            {"city": "Kansas City", "meals": 80, "months": {"month": [{"short":"Jan","value":135}]}},
            {"city": "St. Louis", "meals": 86, "months": {"month": [{"short":"Jan","value":150}]}},
        ]}]},
        query_city="St Louis",
    )
    assert r["city"] == "St. Louis"
    assert r["match_type"] == "exact"


def test_select_best_rate_match_types_labeled():
    """All match_type values should be populated in returned rate dict."""
    # exact
    r = srv._select_best_rate(
        {"rates": [{"rate": [{"city": "X", "meals": 10}]}]},
        query_city="X",
    )
    assert r["match_type"] == "exact"
    # composite
    r = srv._select_best_rate(
        {"rates": [{"rate": [{"city": "X / Y", "meals": 10}]}]},
        query_city="X",
    )
    assert r["match_type"] == "composite"
    # no query: first_nsa
    r = srv._select_best_rate(
        {"rates": [{"rate": [{"city": "X", "meals": 10}]}]},
    )
    assert r["match_type"] == "first_nsa"


def test_select_best_rate_only_standard_rate_returns_standard():
    r = srv._select_best_rate(
        {"rates": [{"rate": [{"city": "Standard Rate", "meals": 50}]}]},
    )
    # No NSAs, falls back to parsed[0] which IS the standard rate
    assert r["is_standard_rate"] is True


def test_select_best_rate_case_insensitive_match():
    r = srv._select_best_rate(
        {"rates": [{"rate": [{"city": "BOSTON", "meals": 20}]}]},
        query_city="boston",
    )
    assert r["city"] == "BOSTON"


def test_normalize_city_collapses_multiple_spaces():
    r = srv._normalize_city_for_url("Boston   Cambridge")
    assert r.count("%20") == 1


def test_normalize_city_handles_curly_apostrophe():
    # Typographic apostrophe U+2019
    r = srv._normalize_city_for_url("Martha\u2019s Vineyard")
    assert "%E2%80%99" not in r


def test_normalize_city_encodes_period():
    # Periods encoded with safe=''
    r = srv._normalize_city_for_url("St. Louis")
    assert r == "St.%20Louis" or r == "St%2E%20Louis"


def test_format_lodging_range_no_data():
    r = srv._format_lodging_range({
        "lodging_min": 0, "lodging_max": 0,
        "has_monthly_data": False, "has_seasonal_variation": False,
    })
    assert "no monthly" in r


def test_format_lodging_range_flat_rate():
    r = srv._format_lodging_range({
        "lodging_min": 150, "lodging_max": 150,
        "has_monthly_data": True, "has_seasonal_variation": False,
    })
    assert r == "$150/night"


def test_format_lodging_range_seasonal():
    r = srv._format_lodging_range({
        "lodging_min": 150, "lodging_max": 250,
        "has_monthly_data": True, "has_seasonal_variation": True,
    })
    assert r == "$150-$250/night"


def test_compare_locations_fails_fast_on_bad_entry_shape():
    """Non-dict entry in locations list should raise validation error from pydantic
    before any HTTP call happens."""
    async def _run():
        try:
            await mcp.call_tool("compare_locations", {"locations": ["Boston, MA"]})
        except Exception as e:
            assert "dict" in str(e).lower()
            return
        raise AssertionError("expected dict validation error")
    asyncio.run(_run())


def test_compare_locations_records_invalid_items_not_raises():
    """One invalid city entry should produce a result row with error, not halt."""
    orig = _mock_get({"rates": [{"rate": [{"city": "Boston / Cambridge", "meals": 92,
                                           "months": {"month": [{"short":"Jan","value":200}]}}]}]})
    try:
        r = asyncio.run(srv.compare_locations(locations=[
            {"city": "Boston", "state": "MA"},
            {"city": "", "state": "MA"},  # will be recorded as error
            {"city": "Boston..", "state": "MA"},  # will be recorded as error
        ]))
        locs = r["locations"]
        # Bad ones become error entries
        errors = [l for l in locs if "error" in l]
        oks = [l for l in locs if "error" not in l]
        assert len(errors) == 2
        assert len(oks) == 1
    finally:
        _restore_get(orig)


def test_estimate_travel_cost_uses_max_when_month_unknown_to_data():
    """Asking for Jul in a dataset that only has Jan should fall back to max."""
    orig = _mock_get({
        "rates": [{"rate": [{
            "city": "X", "meals": 80,
            "months": {"month": [{"short": "Jan", "value": 150}]},
        }]}],
    })
    try:
        r = asyncio.run(srv.estimate_travel_cost(
            city="X", state="MA", num_nights=5, travel_month="Jul",
        ))
        # Falls back to lodging_max since Jul not in data
        assert r["nightly_lodging"] == 150
    finally:
        _restore_get(orig)


def test_estimate_travel_cost_two_nights_math():
    orig = _mock_get({
        "rates": [{"rate": [{
            "city": "X", "meals": 100,
            "months": {"month": [{"short":"Jan","value":200}]},
        }]}],
    })
    try:
        r = asyncio.run(srv.estimate_travel_cost(city="X", state="MA", num_nights=2))
        # 2 nights = 3 travel days = 1 full + 2 first/last
        # Full MIE 100 + 2 * (100*0.75) = 100 + 150 = 250
        assert r["mie_total"] == 250
    finally:
        _restore_get(orig)


def test_estimate_travel_cost_365_nights_ok():
    orig = _mock_get({
        "rates": [{"rate": [{
            "city": "X", "meals": 50,
            "months": {"month": [{"short":"Jan","value":100}]},
        }]}],
    })
    try:
        r = asyncio.run(srv.estimate_travel_cost(
            city="X", state="MA", num_nights=365,
        ))
        assert r["num_nights"] == 365
    finally:
        _restore_get(orig)


def test_mie_breakdown_handles_empty_list():
    orig = _mock_get([])
    try:
        r = asyncio.run(srv.get_mie_breakdown(fiscal_year=2020))
        assert r["tiers"] == []
    finally:
        _restore_get(orig)


def test_mie_breakdown_handles_missing_first_last():
    orig = _mock_get([{"total": 100, "breakfast": 20, "lunch": 25, "dinner": 50, "incidental": 5}])
    try:
        r = asyncio.run(srv.get_mie_breakdown(fiscal_year=2020))
        assert r["tiers"][0]["first_last_day_75pct"] == 75.0
    finally:
        _restore_get(orig)


def test_mie_breakdown_handles_string_totals():
    orig = _mock_get([{"total": "68", "FirstLastDay": "51"}])
    try:
        r = asyncio.run(srv.get_mie_breakdown(fiscal_year=2020))
        assert r["tiers"][0]["total"] == 68.0
        assert r["tiers"][0]["first_last_day_75pct"] == 51.0
    finally:
        _restore_get(orig)


def test_concurrent_client_reuse():
    """Multiple concurrent calls on a mocked client shouldn't collide."""
    orig = _mock_get({"rates": [{"rate": [{"city":"X","meals":50,"months":{"month":[{"short":"Jan","value":100}]}}]}]})
    try:
        async def _run():
            return await asyncio.gather(
                srv.lookup_city_perdiem(city="X", state="MA"),
                srv.lookup_city_perdiem(city="X", state="MA"),
                srv.lookup_city_perdiem(city="X", state="MA"),
            )
        results = asyncio.run(_run())
        assert all(r.get("matched_city") == "X" for r in results)
    finally:
        _restore_get(orig)


def test_lookup_zip_treats_zip_plus_4_equivalently():
    orig = _mock_get({"rates": [{"rate": [
        {"city": "Boston", "meals": 92, "months": {"month": [{"short":"Jan","value":200}]}},
    ]}]})
    try:
        r1 = asyncio.run(srv.lookup_zip_perdiem(zip_code="02101"))
        r2 = asyncio.run(srv.lookup_zip_perdiem(zip_code="02101-1234"))
        assert r1["zip_code"] == r2["zip_code"] == "02101"
    finally:
        _restore_get(orig)




def test_compare_locations_single_item():
    orig = _mock_get({"rates": [{"rate": [{"city":"Boston","meals":92,"months":{"month":[{"short":"Jan","value":200}]}}]}]})
    try:
        r = asyncio.run(srv.compare_locations(locations=[{"city":"Boston","state":"MA"}]))
        assert len(r["locations"]) == 1
        assert r["locations"][0]["lodging_max"] == 200
    finally:
        _restore_get(orig)


def test_compare_locations_sorts_by_max_daily():
    """Highest max_daily_total should come first."""
    call_count = {"n": 0}
    responses = [
        {"rates": [{"rate": [{"city":"A","meals":50,"months":{"month":[{"short":"Jan","value":100}]}}]}]},
        {"rates": [{"rate": [{"city":"B","meals":80,"months":{"month":[{"short":"Jan","value":200}]}}]}]},
    ]
    async def fake(path):
        r = responses[call_count["n"]]
        call_count["n"] += 1
        return r
    orig = srv._get
    srv._get = fake
    try:
        r = asyncio.run(srv.compare_locations(locations=[
            {"city":"A","state":"CA"},
            {"city":"B","state":"CA"},
        ]))
        # B has 200+80=280 > A's 100+50=150
        assert r["locations"][0]["max_daily_total"] == 280
        assert r["locations"][1]["max_daily_total"] == 150
    finally:
        srv._get = orig


def test_parse_rate_entry_non_string_city_stringified():
    r = srv._parse_rate_entry({"city": None, "meals": 50})
    assert r["city"] is None


def test_validate_state_accepts_vi_territory():
    assert srv._validate_state("VI") == "VI"


def test_validate_state_rejects_3_letter_country_code():
    with pytest.raises(ValueError, match="USPS"):
        srv._validate_state("USA")


def test_validate_city_accepts_hyphen():
    # Hyphens allowed; normalize_city will convert to spaces
    assert srv._validate_city("Winston-Salem") == "Winston-Salem"


def test_validate_city_accepts_apostrophe():
    assert srv._validate_city("Martha's Vineyard") == "Martha's Vineyard"


def test_normalize_city_hyphen_becomes_space():
    r = srv._normalize_city_for_url("Winston-Salem")
    assert "-" not in r
    assert "%20" in r


def test_lookup_city_handles_rate_none():
    """Verify handoff-style bug: rate list None (not [])."""
    orig = _mock_get({"rates": [{"rate": None}]})
    try:
        r = asyncio.run(srv.lookup_city_perdiem(city="X", state="MA"))
        assert "error" in r
    finally:
        _restore_get(orig)


def test_lookup_city_handles_rates_as_empty_list():
    orig = _mock_get({"rates": [], "errors": None})
    try:
        r = asyncio.run(srv.lookup_city_perdiem(city="X", state="MA"))
        assert "error" in r
    finally:
        _restore_get(orig)


def test_lookup_city_handles_rates_missing_key():
    orig = _mock_get({"errors": None})  # no 'rates' key at all
    try:
        r = asyncio.run(srv.lookup_city_perdiem(city="X", state="MA"))
        assert "error" in r
    finally:
        _restore_get(orig)


def test_lookup_state_rates_handles_only_standard():
    """State with only standard rate returns empty NSA list."""
    orig = _mock_get({"rates": [{"rate": [{"city":"Standard Rate","meals":68,"months":{"month":[{"short":"Jan","value":110}]}}]}]})
    try:
        r = asyncio.run(srv.lookup_state_rates(state="WV", fiscal_year=2020))
        assert r["nsa_count"] == 0
    finally:
        _restore_get(orig)


def test_get_handles_non_dict_non_list_json():
    """If API returns a JSON number or string, _get passes it through; callers should handle."""
    # This isn't caught by _get itself; downstream defensive parsing handles it.
    # Assert by mocking a bare-int response and confirming lookup_city returns error.
    orig = _mock_get(42)
    try:
        r = asyncio.run(srv.lookup_city_perdiem(city="X", state="MA"))
        assert "error" in r
    finally:
        _restore_get(orig)


def test_get_api_key_is_url_encoded(monkeypatch):
    """A hypothetical key containing '&' should not break the URL."""
    monkeypatch.setenv("PERDIEM_API_KEY", "abc&def")
    key = srv._get_api_key()
    # The key is stored as raw; URL encoding happens inside _get.
    assert key == "abc&def"
    # Verify the encoded version a _get call would use
    import urllib.parse as up
    encoded = up.quote(key, safe="-")
    assert encoded == "abc%26def"


def test_get_api_key_strips_surrounding_spaces_live(monkeypatch):
    monkeypatch.setenv("PERDIEM_API_KEY", "  abc123  ")
    assert srv._get_api_key() == "abc123"


def test_mie_breakdown_handles_dict_with_unknown_key():
    """API returns dict without mieData or rates; should return empty list."""
    orig = _mock_get({"someOtherKey": "value"})
    try:
        r = asyncio.run(srv.get_mie_breakdown(fiscal_year=2020))
        assert r["tiers"] == []
    finally:
        _restore_get(orig)


def test_estimate_travel_cost_200_night_trip():
    orig = _mock_get({
        "rates": [{"rate": [{
            "city": "X", "meals": 100,
            "months": {"month": [{"short":"Jan","value":200}]},
        }]}],
    })
    try:
        r = asyncio.run(srv.estimate_travel_cost(
            city="X", state="MA", num_nights=200,
        ))
        assert r["num_nights"] == 200
        assert r["lodging_total"] == 40000
    finally:
        _restore_get(orig)


def test_estimate_travel_cost_clamps_num_nights_366():
    with pytest.raises(ToolError, match="exceeds maximum") as exc:
        asyncio.run(_call("estimate_travel_cost",
                          city="Boston", state="MA", num_nights=366))
    assert not isinstance(exc.value, _UNEXPECTED_TOOL_ERROR)


def test_compare_locations_preserves_fiscal_year_in_output():
    orig = _mock_get({"rates": [{"rate": [{
        "city":"X","meals":50,"months":{"month":[{"short":"Jan","value":100}]},
    }]}]})
    try:
        r = asyncio.run(srv.compare_locations(
            locations=[{"city":"X","state":"MA"}], fiscal_year=2025,
        ))
        assert r["fiscal_year"] == 2025
    finally:
        _restore_get(orig)


def test_fiscal_year_default_matches_current():
    """Default FY should match the computed current fiscal year."""
    orig = _mock_get({"rates": [{"rate": [{
        "city":"X","meals":50,"months":{"month":[{"short":"Jan","value":100}]},
    }]}]})
    try:
        r = asyncio.run(srv.lookup_city_perdiem(city="X", state="MA"))
        assert r["query"]["fiscal_year"] == srv._current_fiscal_year()
    finally:
        _restore_get(orig)


def test_lookup_city_trims_and_uppercases_state():
    orig = _mock_get({"rates": [{"rate": [
        {"city":"X","meals":50,"months":{"month":[{"short":"Jan","value":100}]}},
    ]}]})
    try:
        r = asyncio.run(srv.lookup_city_perdiem(city="X", state="  ma  "))
        assert r["query"]["state"] == "MA"
    finally:
        _restore_get(orig)


# ---------------------------------------------------------------------------
# 0.2.1: extra='forbid' applied to every tool
# ---------------------------------------------------------------------------

def test_unknown_param_rejected():
    """Typo'd param names must raise, not silently drop."""
    async def _run():
        try:
            await mcp.call_tool(
                "lookup_city_perdiem",
                {"city": "Boston", "state": "MA", "bogus_typo": "x"},
            )
        except Exception as e:
            assert "extra inputs are not permitted" in str(e).lower()
            return
        raise AssertionError("expected extra-param rejection")
    asyncio.run(_run())


# ===========================================================================
# Consolidated from test_audit_r7.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Round 7 regression tests.

The headline round-7 finding: the GSA city endpoint does city-to-county-to-NSA
resolution server-side, so correct API-resolved answers (Washington ->
'District of Columbia', Penasco -> 'Taos') were being stamped with a false
'unmatched_nsa' WARNING. These tests pin the new api_resolved semantics plus
the OCONUS guards, month-value hygiene, zero-rate refusal, and honest
compare_locations labels.

Offline tests mock srv._get. Live tests gate on MCP_LIVE_TESTS=1 to match the
rest of this suite.
"""


import asyncio
import os

import pytest

import gsa_perdiem_mcp.server as srv
from gsa_perdiem_mcp import __version__
from gsa_perdiem_mcp.server import mcp




LIVE_audit_r7 = os.environ.get("MCP_LIVE_TESTS") == "1"
live = pytest.mark.skipif(not LIVE_audit_r7, reason="requires MCP_LIVE_TESTS=1 + PERDIEM_API_KEY")




async def _call_audit_r7(name: str, **kwargs):
    return await mcp.call_tool(name, kwargs)


def _payload_audit_r7(result):
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


def _entry(city: str, county: str = "N/A", meals: int = 68, months: dict | None = None):
    if months is None:
        months = {m: 110 for m in ("Jan", "Feb", "Mar")}
    return {
        "city": city,
        "county": county,
        "meals": meals,
        "standardRate": "false",
        "months": {"month": [{"short": k, "value": v} for k, v in months.items()]},
    }


def _resp(entries: list) -> dict:
    return {"rates": [{"rate": entries}]}


def _patch_get(monkeypatch, response, calls: list | None = None):
    async def fake_get(path):
        if calls is not None:
            calls.append(path)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(srv, "_get", fake_get)


# ---------------------------------------------------------------------------
# api_resolved semantics (finding 1)
# ---------------------------------------------------------------------------

def test_api_resolved_city_gets_neutral_note(monkeypatch):
    # Washington/DC: API returns the DC NSA, no Standard Rate row, no name match.
    _patch_get(monkeypatch, _resp([
        _entry("District of Columbia", county="Washington", meals=92,
               months={"Jan": 216, "Aug": 276}),
    ]))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "lookup_city_perdiem", city="Washington", state="DC")))
    assert data["match_type"] == "api_resolved"
    assert data["matched_city"] == "District of Columbia"
    note = data["match_note"] or ""
    assert "WARNING" not in note
    assert "resolved" in note.lower()


def test_multiple_api_candidates_broken_by_census_county(monkeypatch):
    # Arlington, VA is a Census place in Arlington County, which GSA's DC
    # definition includes; the other candidates are dropped, not guessed.
    _patch_get(monkeypatch, _resp([
        _entry("Loudoun", county="Loudoun"),
        _entry("District of Columbia",
               county="Washington; Arlington; Alexandria", meals=92),
        _entry("Wallops Island", county="Accomack"),
    ]))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "lookup_city_perdiem", city="Arlington", state="VA")))
    assert data["status"] == "resolved"
    assert data["match_type"] == "census_tiebreak"
    assert data["matched_city"] == "District of Columbia"
    assert set(data["other_candidates"]) == {"Loudoun", "Wallops Island"}
    assert "Loudoun" in (data["match_note"] or "")


def test_standard_plus_nsa_without_tiebreak_is_ambiguous(monkeypatch):
    # Previously this silently returned the Standard Rate.
    _patch_get(monkeypatch, _resp([
        _entry("Standard Rate", county="N/A", meals=68, months={"Jan": 110}),
        _entry("Some Other NSA", county="Elsewhere"),
    ]))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "lookup_city_perdiem", city="Nowhereville", state="MA")))
    assert data["status"] == "ambiguous"
    assert "matched_city" not in data
    assert {c["destination"] for c in data["candidates"]} == {"Standard Rate", "Some Other NSA"}


def test_single_standard_row_is_standard_fallback(monkeypatch):
    # GSA recognized a standard-rate city (e.g. Abingdon, VA).
    _patch_get(monkeypatch, _resp([
        _entry("Standard Rate", county="N/A", meals=68, months={"Jan": 110}),
    ]))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "lookup_city_perdiem", city="Abingdon", state="VA")))
    assert data["match_type"] == "standard_fallback"
    assert data["is_standard_rate"] is True


def test_exact_match_unchanged(monkeypatch):
    _patch_get(monkeypatch, _resp([_entry("Boston / Cambridge", county="Suffolk")]))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "lookup_city_perdiem", city="Boston / Cambridge", state="MA")))
    assert data["match_type"] == "exact"
    assert data["match_note"] is None


# ---------------------------------------------------------------------------
# compare_locations honest labels (finding 2)
# ---------------------------------------------------------------------------

def test_compare_locations_labels_by_query(monkeypatch):
    _patch_get(monkeypatch, _resp([
        _entry("District of Columbia", county="Washington; Arlington", meals=92),
    ]))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "compare_locations",
        locations=[{"city": "Arlington", "state": "VA"}])))
    row = data["locations"][0]
    assert row["location"] == "Arlington, VA"
    assert row["matched_city"] == "District of Columbia"
    assert row["match_type"] == "api_resolved"
    assert row["is_standard_rate"] is False


# ---------------------------------------------------------------------------
# OCONUS guards (finding 3)
# ---------------------------------------------------------------------------

def test_state_rates_oconus_explains_instead_of_empty(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, _resp([]), calls=calls)
    data = _payload_audit_r7(asyncio.run(_call_audit_r7("lookup_state_rates", state="HI")))
    assert data["oconus"] is True
    assert "DoD" in data["error"]
    assert calls == [], "OCONUS states should not burn an API call"


def test_city_lookup_oconus(monkeypatch):
    _patch_get(monkeypatch, _resp([]))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "lookup_city_perdiem", city="Anchorage", state="AK")))
    assert data["oconus"] is True
    assert "CONUS" in data["error"]


def test_estimate_oconus(monkeypatch):
    _patch_get(monkeypatch, _resp([]))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "estimate_travel_cost", city="Honolulu", state="HI", num_nights=3)))
    assert data["oconus"] is True


def test_zip_empty_result_mentions_oconus(monkeypatch):
    _patch_get(monkeypatch, {"rates": []})
    data = _payload_audit_r7(asyncio.run(_call_audit_r7("lookup_zip_perdiem", zip_code="96813")))
    assert "Alaska" in data["error"]


# ---------------------------------------------------------------------------
# Month value hygiene (finding 5)
# ---------------------------------------------------------------------------

def test_null_month_values_do_not_poison_min():
    parsed = srv._parse_rate_entry({
        "city": "Testville",
        "meals": 68,
        "months": {"month": [
            {"short": "Jan", "value": None},
            {"short": "Feb", "value": 250},
        ]},
    })
    assert parsed["lodging_min"] == 250
    assert parsed["lodging_max"] == 250
    assert parsed["has_seasonal_variation"] is False
    assert parsed["months_without_data"] == ["Jan"]


def test_float_string_month_value_parses():
    parsed = srv._parse_rate_entry({
        "city": "Testville",
        "meals": 68,
        "months": {"month": [{"short": "Jan", "value": "107.0"}]},
    })
    assert parsed["lodging_by_month"]["Jan"] == 107


# ---------------------------------------------------------------------------
# estimate_travel_cost guards (finding 6)
# ---------------------------------------------------------------------------

def test_estimate_refuses_zero_lodging(monkeypatch):
    _patch_get(monkeypatch, _resp([
        _entry("Brokenville", months={"Jan": 0}),
    ]))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "estimate_travel_cost", city="Brokenville", state="MA", num_nights=2)))
    assert "error" in data
    assert "refusing" in data["error"]


def test_estimate_reports_month_fallback_honestly(monkeypatch):
    _patch_get(monkeypatch, _resp([
        _entry("Testville", months={"Feb": 200, "Mar": 150}),
    ]))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "estimate_travel_cost", city="Testville", state="MA",
        num_nights=2, travel_month="Jan")))
    assert data["rate_month"] == "MAX"
    assert data["nightly_lodging"] == 200
    assert "month_fallback_note" in data


def test_estimate_math_unchanged(monkeypatch):
    # 4 nights DC in a $216 month at $92 M&IE:
    # lodging 864; MIE = 92*3 + 69*2 = 414; total 1278.
    _patch_get(monkeypatch, _resp([
        _entry("District of Columbia", meals=92, months={"Mar": 216}),
    ]))
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "estimate_travel_cost", city="Washington", state="DC",
        num_nights=4, travel_month="Mar")))
    assert data["lodging_total"] == 864
    assert data["mie_total"] == 414.0
    assert data["grand_total"] == 1278.0
    assert data["rate_month"] == "Mar"


# ---------------------------------------------------------------------------
# travel_month exact matching (finding 4)
# ---------------------------------------------------------------------------

def test_travel_month_rejects_prefix_words():
    for bad in ("Mayhem", "Janitor", "Decadent", "Marbles"):
        with pytest.raises(ValueError, match="exact month"):
            srv._validate_travel_month(bad)


def test_travel_month_accepts_exact_forms():
    assert srv._validate_travel_month("May") == "May"
    assert srv._validate_travel_month("SEPTEMBER") == "Sep"
    assert srv._validate_travel_month("january") == "Jan"


# ---------------------------------------------------------------------------
# Fiscal year floor (finding 7)
# ---------------------------------------------------------------------------

def test_fiscal_year_floor_2020():
    assert srv._validate_fiscal_year(2020) == 2020
    for dead in (2015, 2019):
        with pytest.raises(ValueError, match="out of range"):
            srv._validate_fiscal_year(dead)


# ---------------------------------------------------------------------------
# serverInfo version (finding 14)
# ---------------------------------------------------------------------------

def test_server_reports_package_version():
    assert mcp.version == __version__
    assert __version__ != ""


# ---------------------------------------------------------------------------
# Live confirmations
# ---------------------------------------------------------------------------

@live
def test_live_washington_dc_no_false_warning():
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "lookup_city_perdiem", city="Washington", state="DC")))
    assert data["match_type"] in ("exact", "composite", "api_resolved")
    assert "WARNING" not in (data.get("match_note") or "")
    assert data["mie_daily"] >= 80
    assert data["is_standard_rate"] is False


@live
def test_live_arlington_resolves_to_dc_nsa():
    data = _payload_audit_r7(asyncio.run(_call_audit_r7(
        "lookup_city_perdiem", city="Arlington", state="VA")))
    assert data["match_type"] in ("exact", "composite", "api_resolved")
    assert "WARNING" not in (data.get("match_note") or "")


@live
def test_live_hawaii_oconus_guard():
    data = _payload_audit_r7(asyncio.run(_call_audit_r7("lookup_state_rates", state="HI")))
    assert data.get("oconus") is True


# ===========================================================================
# Consolidated from test_sdk23_input_guidance.py
# ===========================================================================

"""Visible ordinary travel recovery and the anticipated/unexpected error boundary."""
import asyncio
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver import exceptions as mcp_errors

_UNEXPECTED_TOOL_ERROR_sdk23_input_guidance = getattr(mcp_errors, "UnexpectedToolError", ())
import gsa_perdiem_mcp.server as srv


@pytest.mark.parametrize('tool,bad,hint,recovery', [
    ('lookup_city_perdiem', {'city':'Boston','state':'Massachusetts','county':'Suffolk','fiscal_year':2027}, 'USPS', {'city':'Boston','state':'MA','county':'Suffolk','fiscal_year':2027}),
    ('estimate_travel_cost', {'city':'Boston','state':'MA','county':'Suffolk','fiscal_year':2027,'num_nights':3,'travel_month':'May 2027'}, 'exact month', {'city':'Boston','state':'MA','county':'Suffolk','fiscal_year':2027,'num_nights':3,'travel_month':'May'}),
])
def test_visible_guidance_and_bundled_trip_recovery(monkeypatch, tool, bad, hint, recovery):
    requests=[]
    async def no_provider(*args, **kwargs):
        requests.append((args,kwargs))
        raise AssertionError('Local input/recovery must not request provider data')
    monkeypatch.setattr(srv, '_get', no_provider)
    monkeypatch.delenv('PERDIEM_API_KEY', raising=False)
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv.mcp.call_tool(tool, bad))
    assert not isinstance(exc.value, _UNEXPECTED_TOOL_ERROR_sdk23_input_guidance)
    assert hint.lower() in str(exc.value).lower()
    result=asyncio.run(srv.mcp.call_tool(tool, recovery)).structured_content
    if tool=='estimate_travel_cost':
        assert result['lodging_total']==915
        assert result['mie_total']==322
        assert result['grand_total']==1237
    else:
        assert result['query']['fiscal_year']==2027
        assert result['mie_daily']==92
    assert requests==[]


@pytest.mark.parametrize('fault', [ValueError, RuntimeError])
def test_unexpected_handler_fault_stays_masked(monkeypatch, fault):
    async def broken(*args, **kwargs):
        raise fault('private implementation detail')
    monkeypatch.setattr(srv, '_lookup_city', broken)
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv.mcp.call_tool('lookup_city_perdiem', {'city':'Boston','state':'MA','county':'Suffolk','fiscal_year':2027}))
    if _UNEXPECTED_TOOL_ERROR_sdk23_input_guidance:
        assert isinstance(exc.value, _UNEXPECTED_TOOL_ERROR_sdk23_input_guidance)
        assert 'private implementation detail' not in str(exc.value)
    else:
        # SDK 2.0 precedes crash masking; retain its causal failure semantics.
        assert 'private implementation detail' in str(exc.value)
    assert isinstance(exc.value.__cause__, fault)


def test_expected_input_error_keeps_valueerror_helper_compatibility():
    with pytest.raises(ValueError, match='USPS') as exc:
        srv._validate_state('Massachusetts')
    assert isinstance(exc.value, ToolError)
    assert not isinstance(exc.value, _UNEXPECTED_TOOL_ERROR_sdk23_input_guidance)


# ===========================================================================
# Consolidated from test_silent_error_audit.py
# ===========================================================================

# SPDX-License-Identifier: MIT
# Copyright (c) James Jenrette / 1102tools
"""Regression tests for the 2026-12-14 silent-error audit findings (#5-#14)."""


import asyncio
import re
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from gsa_perdiem_mcp import server as srv


def _run(coro):
    return asyncio.run(coro)


def test_reserve_hourly_upstream_guards_zero_cap(monkeypatch):
    """#5: HOURLY_UPSTREAM_CAP <= 0 raises ToolError instead of IndexError."""
    monkeypatch.setattr(srv, "HOURLY_UPSTREAM_CAP", 0)
    monkeypatch.setattr(srv, "_upstream_starts", srv.collections.deque())
    with pytest.raises(ToolError, match="hourly budget of 0"):
        srv._reserve_hourly_upstream()


@pytest.mark.parametrize("city,state,county", [
    ("Chester", "MA", "Chester"),
    ("McLean", "VA", "McLean"),
])
def test_area_for_county_rejects_town_or_city_names(city, state, county):
    """#6: Non-county Census places/towns must not be accepted as counties."""
    r = _run(srv.lookup_city_perdiem(city, state, 2027, county=county))
    assert r["status"] == "invalid_county"


def test_lookup_zip_rejects_city_name_as_county():
    """#6: Passing a city name (Boston) as county for a ZIP returns invalid_county."""
    r = _run(srv.lookup_zip_perdiem("01054", 2027, county="Boston"))
    assert r["status"] == "invalid_county"


def test_area_for_county_rejects_contradictory_city_and_county():
    """#7: Contradictory city vs county outside place_map carve-outs is rejected."""
    r = _run(srv.lookup_city_perdiem("Dallas", "TX", 2027, county="Harris"))
    assert r["status"] == "invalid_county"


def test_unlisted_installation_still_resolves_by_county():
    """#7: Unlisted bases/installations without Census records still resolve by county."""
    r = _run(srv.lookup_city_perdiem("White Sands Missile Range", "NM", 2027, county="Dona Ana"))
    assert r["status"] == "resolved"
    assert r["is_standard_rate"] is True


def test_multistate_zip_does_not_collide_on_standard_rate():
    """#8: Cross-state 'S' collision must not match another state's Standard Rate."""
    # 13850 spans NY (269) and PA ('S'); Allegany is a NY Standard-Rate county.
    r = _run(srv.lookup_zip_perdiem("13850", 2027, county="Allegany"))
    assert "error" in r
    assert "No rate area for this ZIP matches the supplied county" in r["error"]
    # 20135 spans WV ('S') and VA (Loudoun); Clarke is a VA Standard-Rate county.
    r2 = _run(srv.lookup_zip_perdiem("20135", 2027, county="Clarke"))
    assert "error" in r2
    assert "No rate area for this ZIP matches the supplied county" in r2["error"]


@pytest.mark.parametrize("zip_code,county,expected_city", [
    ("02138", "Middlesex", "Boston / Cambridge"),
    ("90401", "Los Angeles", "Santa Monica"),
    ("17033", "Dauphin", "Hershey"),
])
def test_zip_county_includes_subcounty_carveout_destinations(zip_code, county, expected_city):
    """#9: Carve-out ZIPs accept their true Census county."""
    r = _run(srv.lookup_zip_perdiem(zip_code, 2027, county=county))
    assert r["status"] == "resolved"
    assert r["matched_city"] == expected_city


def test_unbundled_county_normalization_and_empty_guard(monkeypatch):
    """#10: Unbundled county filtering strips County/Parish, folds accents, guards empty cq."""
    async def fake_get(path: str):
        if path.startswith("zip/"):
            return {"rates": [{"rate": [{
                "city": "District of Columbia",
                "county": "Fairfax County",
                "meals": 76,
                "months": {"month": [{"short": "Jan", "value": 250}]},
            }]}]}
        return {"rates": [{"rate": [{
            "city": "Las Cruces",
            "county": "Doña Ana",
            "meals": 60,
            "months": {"month": [{"short": "Jan", "value": 120}]},
        }]}]}

    monkeypatch.setattr(srv, "_get", fake_get)
    # Punctuation-only county normalizes to "" and must not match everything.
    dot = _run(srv.lookup_zip_perdiem("22030", 2020, county="."))
    assert "error" in dot
    assert "No rate area for this ZIP matches" in dot["error"]

    # County suffix & accent folding work on unbundled years.
    ffx = _run(srv.lookup_zip_perdiem("22030", 2020, county="Fairfax County"))
    assert ffx["status"] == "resolved"
    assert ffx["matched_city"] == "District of Columbia"

    lc = _run(srv.lookup_city_perdiem("Las Cruces", "NM", 2020, county="Dona Ana County"))
    assert lc["status"] == "resolved"
    assert lc["matched_city"] == "Las Cruces"


def test_is_full_state_list_unbundled_and_single_nsa_states():
    """#11: Unbundled 2-NSA ambiguous cities and 1-NSA states are not treated as full-state dumps."""
    two_nsa_plus_std = {"rates": [{"rate": [
        {"city": "Alpha", "county": "A", "meals": 70, "months": {"month": [{"short": "Jan", "value": 150}]}},
        {"city": "Beta", "county": "B", "meals": 75, "months": {"month": [{"short": "Jan", "value": 160}]}},
        {"city": "Standard Rate", "county": "N/A", "standardRate": "true", "meals": 68, "months": {"month": [{"short": "Jan", "value": 110}]}},
    ]}]}
    # Unbundled year (2020): ambiguous with candidates, not unresolved.
    res_unbundled = srv._resolve_city(two_nsa_plus_std, "BorderTown", "VA", 2020)
    assert res_unbundled["status"] == "ambiguous"
    assert len(res_unbundled["candidates"]) == 3

    # 1-NSA state (AR has only Hot Springs in FY2027): [1 NSA, Standard Rate] is not a full-state dump.
    ar_resp = {"rates": [{"rate": [
        {"city": "Hot Springs", "county": "Garland", "meals": 74, "months": {"month": [{"short": "Jan", "value": 140}]}},
        {"city": "Standard Rate", "county": "N/A", "standardRate": "true", "meals": 68, "months": {"month": [{"short": "Jan", "value": 113}]}},
    ]}]}
    res_ar = srv._resolve_city(ar_resp, "Hot Springs Village", "AR", 2027)
    assert res_ar["status"] == "ambiguous"
    assert len(res_ar["candidates"]) == 2


def test_compare_locations_rejects_unknown_keys_and_preserves_full_error(monkeypatch):
    """#12: Unknown keys in locations[i] raise UserInputError; per-row errors aren't truncated at 200 chars."""
    with pytest.raises(srv.UserInputError, match=r"locations\[0\] has unknown key\(s\): conty"):
        _run(srv.compare_locations([{"city": "Austin", "state": "TX", "conty": "Travis"}], 2027))

    long_msg = "X" * 320
    async def fail_get(path: str):
        raise ToolError(long_msg)

    monkeypatch.setattr(srv, "_get", fail_get)
    r = _run(srv.compare_locations([{"city": "Boise", "state": "VA"}], 2027))
    assert r["locations"][0]["error"] == long_msg


def test_safe_int_catches_overflow():
    """#12: _safe_int catches OverflowError on inf / 1e400 instead of crashing."""
    assert srv._safe_int("inf") == 0
    assert srv._safe_int("-inf", default=7) == 7
    assert srv._safe_int("1e400", default=9) == 9
    assert srv._safe_int(float("inf"), default=5) == 5


def test_get_mie_breakdown_unbundled_fallback_filters_and_notes(monkeypatch):
    """#13: Unbundled M&IE skips non-positive totals, computes 75% when FirstLastDay is blank/0, and notes empty."""
    async def fake_tiers(path: str):
        return [
            None,
            {"total": 0},
            {"total": 68, "FirstLastDay": ""},
            {"total": 80, "FirstLastDay": "null"},
            {"total": 86, "FirstLastDay": 0},
        ]

    monkeypatch.setattr(srv, "_get", fake_tiers)
    r = _run(srv.get_mie_breakdown(2020))
    assert [t["total"] for t in r["tiers"]] == [68.0, 80.0, 86.0]
    assert [t["first_last_day_75pct"] for t in r["tiers"]] == [51.0, 60.0, 64.5]
    assert "note" not in r

    async def fake_empty(path: str):
        return []

    monkeypatch.setattr(srv, "_get", fake_empty)
    empty = _run(srv.get_mie_breakdown(2020))
    assert empty["tiers"] == []
    assert "no M&IE breakdown data" in empty["note"]


def test_check_sources_matches_two_digit_and_four_digit_fy():
    """#14: check_sources.py detects 2-digit FY28 as well as 4-digit FY2028 labels."""
    src = Path(__file__).resolve().parents[1] / "scripts" / "check_sources.py"
    text = src.read_text()
    m = re.search(r're\.findall\(r"([^"]+)"', text)
    assert m is not None
    pattern = m.group(1)
    sample = "<a>FY 28 Per Diem Rates</a> <a>FY29 Per Diem ZIP</a> <a>FY2030 Rates</a>"
    found = sorted({
        2000 + int(y) if len(y) == 2 else int(y)
        for y in re.findall(pattern, sample, re.IGNORECASE)
    })
    assert found == [2028, 2029, 2030]


# ===========================================================================
# Consolidated from test_content_e2e_20261010.py
# ===========================================================================

"""Content audit: reject misleading location input and split-trip totals."""
import asyncio

import pytest

from gsa_perdiem_mcp import server as srv


@pytest.mark.parametrize("zip_code", ["12345-garbage", "12345-1234-extra", "12345-", "12345-123", "１２３４５"])
def test_malformed_zip_is_rejected_before_lookup(zip_code):
    with pytest.raises(ValueError, match="5-digit US ZIP"):
        asyncio.run(srv.lookup_zip_perdiem(zip_code, 2027))


@pytest.mark.parametrize("city,state,county", [
    ("Cambridge", "MA", "Essex"),
    ("Santa Monica", "CA", "San Diego"),
    ("Sedona", "AZ", "Maricopa"),
])
def test_carveout_does_not_ignore_conflicting_county(city, state, county):
    r = asyncio.run(srv.lookup_city_perdiem(city, state, 2027, county))
    assert r["status"] == "invalid_county"
    assert "mie_daily" not in r
    assert "city or locality" in r["note"]
    estimate = asyncio.run(srv.estimate_travel_cost(city, state, 2, "Oct", 2027, county))
    assert "grand_total" not in estimate


def test_split_month_guidance_separates_lodging_from_trip_mie():
    def estimate(nights, month):
        return asyncio.run(srv.estimate_travel_cost(
            "Washington", "DC", nights, month, 2027, "District of Columbia"))
    first, second, whole = estimate(2, "Oct"), estimate(2, "Nov"), estimate(4, "Oct")
    # Each independent segment adds a calendar day; adding grand totals
    # overstates M&IE by half a daily allowance at each join.
    assert first["mie_total"] + second["mie_total"] - whole["mie_total"] == 46
    assert whole["mie_total"] == 414
    note = first["rate_month_note"]
    assert "lodging_total" in note and "once for the entire trip" in note
    assert "Do not add" in note and "grand_total" in note
    assert "each month's nights separately and add them" not in note


def test_comparison_keeps_each_rows_source():
    r = asyncio.run(srv.compare_locations([
        {"city": "Cambridge", "state": "MA", "county": "Middlesex"},
        {"city": "Cambridge", "state": "MA", "county": "Essex"},
    ], 2027))
    assert {row["status"] for row in r["locations"]} == {"resolved", "invalid_county"}
    for row in r["locations"]:
        assert row["source"]["kind"] == "bundled_gsa_files"
        assert row["source"]["fiscal_year"] == 2027
        assert "gsa.gov" in row["source"]["rate_file"]


def test_published_description_does_not_add_independent_trip_mie():
    tools = asyncio.run(srv.mcp.list_tools())
    description = next(t.description for t in tools if t.name == "estimate_travel_cost")
    assert "add only each month's lodging_total" in description
    assert "Calculate M&IE once across the actual trip days" in description
    assert "Do not add" in description and "grand_total" in description
    assert "month's nights separately and add them" not in description


def test_no_key_boston_county_lookup_estimate_and_comparison(monkeypatch):
    monkeypatch.delenv("PERDIEM_API_KEY", raising=False)
    async def no_network(*args, **kwargs):
        raise AssertionError("A bundled city-plus-county request must not call the API")
    monkeypatch.setattr(srv, "_get", no_network)
    city = dict(city="Boston", state="MA", county="Suffolk", fiscal_year=2027)
    lookup = asyncio.run(srv.lookup_city_perdiem(**city))
    assert lookup["lodging_by_month"]["Nov"] == 213 and lookup["mie_daily"] == 92
    estimate = asyncio.run(srv.estimate_travel_cost(**city, num_nights=4, travel_month="Nov"))
    assert estimate["grand_total"] == 1266 and estimate["source"]["kind"] == "bundled_gsa_files"
    comparison = asyncio.run(srv.compare_locations([
        {"city": "Boston", "state": "MA", "county": "Suffolk"},
        {"city": "Washington", "state": "DC", "county": "District of Columbia"},
    ], 2027))
    assert [row["max_daily_total"] for row in comparison["locations"]] == [457, 387]
    tools = asyncio.run(srv.mcp.list_tools())
    description = next(t.description for t in tools if t.name == "get_data_status")
    assert "supplied county for a bundled year also need no key or network call" in description
    assert "supplied county" in srv.get_data_status()["access_note"]
