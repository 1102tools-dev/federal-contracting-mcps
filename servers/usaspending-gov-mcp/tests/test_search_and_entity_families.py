"""USAspending MCP search-family, entity-family, IDV ID form, program number, and PSC description tests."""
from __future__ import annotations

# ===========================================================================
# Consolidated from test_search_family_fixes.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Regression suite for the 2026-08-16 search-family live audit fixes.

Covers, per finding:
  1.  spending_by_transaction recipient_uei sent as recipient_search_text
      (the API's recipient_id filter expects a hash and silently matched
      nothing for a UEI)
  2.  AWARD_TYPE_GROUPS includes the newer F001-F010 FABS codes
  3.  spending_by_category / spending_by_geography no-filter guards
  4.  new_awards_over_time always sends the required time_period
  5.  grants use DEFAULT_GRANT_FIELDS (CFDA Number, Award Type);
      direct_payments/other use DEFAULT_ASSISTANCE_FIELDS
  6.  def_codes exposed on all five search/aggregation tools
  7.  set_aside / extent_competed / contract_pricing codes uppercased
      (case-sensitive upstream, lowercase silently returned zero)
  8.  autocomplete_naics exclude_retired no longer starves results at 50

Three tiers, same layout as test_v0_3_features.py:
  1. Validation tests (offline, pre-network argument parsing)
  2. Mock tests (offline, monkeypatch _post to capture the wire payload)
  3. Live tests (gated on USASPENDING_LIVE_TESTS=1)
"""


import asyncio
import os

import pytest

import usaspending_gov_mcp.server as srv  # noqa: E402
from usaspending_gov_mcp.constants import (  # noqa: E402
    AWARD_TYPE_GROUPS,
    DEFAULT_ASSISTANCE_FIELDS,
    DEFAULT_CONTRACT_FIELDS,
    DEFAULT_GRANT_FIELDS,
)
from usaspending_gov_mcp.server import mcp  # noqa: E402


LIVE = os.environ.get("USASPENDING_LIVE_TESTS") == "1"
live = pytest.mark.skipif(not LIVE, reason="requires USASPENDING_LIVE_TESTS=1")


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


class _MockPost:
    def __init__(self, response):
        self.response = response
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, path, json):
        self.calls.append((path, dict(json)))
        return self.response


# Real values captured via live probes (2026-08-16)
LOCKHEED_UEI = "G4KDGE4JFFK7"
LOCKHEED_HASH = "6cf5fb1b-4988-d087-5dc1-70939d8fc6c4-C"
Q1_2024 = {"time_period_start": "2024-01-01", "time_period_end": "2024-03-31"}


# ===========================================================================
# TIER 1: VALIDATION TESTS (no network)
# ===========================================================================

def test_spending_by_category_no_filters_raises():
    asyncio.run(_call_expect_error(
        "spending_by_category", "requires at least one filter", category="recipient"))


def test_spending_by_category_award_type_alone_raises():
    # award_type_codes is a scope, not a filter; alone it must still raise.
    asyncio.run(_call_expect_error(
        "spending_by_category", "requires at least one filter",
        category="naics", award_type="contracts"))


def test_spending_by_geography_no_filters_raises():
    asyncio.run(_call_expect_error(
        "spending_by_geography", "requires at least one filter"))


def test_spending_by_geography_award_type_alone_raises():
    asyncio.run(_call_expect_error(
        "spending_by_geography", "requires at least one filter",
        award_type="contracts"))


def test_new_awards_over_time_reversed_dates_raise():
    asyncio.run(_call_expect_error(
        "new_awards_over_time", "is after",
        recipient_id=LOCKHEED_HASH,
        time_period_start="2025-01-01", time_period_end="2024-01-01"))


def test_search_awards_def_codes_empty_array_raises():
    asyncio.run(_call_expect_error(
        "search_awards", "empty array", def_codes=[]))


def test_spending_by_geography_def_codes_empty_array_raises():
    asyncio.run(_call_expect_error(
        "spending_by_geography", "empty array", def_codes=[]))


def test_award_type_groups_contain_f_codes():
    assert {"F001", "F002"}.issubset(AWARD_TYPE_GROUPS["grants"])
    assert {"F003", "F004"}.issubset(AWARD_TYPE_GROUPS["loans"])
    assert {"F006", "F007"}.issubset(AWARD_TYPE_GROUPS["direct_payments"])
    assert {"F005", "F008", "F009", "F010"}.issubset(AWARD_TYPE_GROUPS["other"])


def test_assistance_field_sets_use_award_type_not_contract_award_type():
    for fields in (DEFAULT_GRANT_FIELDS, DEFAULT_ASSISTANCE_FIELDS):
        assert "Award Type" in fields
        assert "Contract Award Type" not in fields
    assert "CFDA Number" in DEFAULT_GRANT_FIELDS
    assert "CFDA Number" not in DEFAULT_ASSISTANCE_FIELDS


# ===========================================================================
# TIER 2: MOCK TESTS (monkeypatch _post, capture the wire payload)
# ===========================================================================

_EMPTY_SEARCH = {"page_metadata": {"page": 1, "hasNext": False}, "results": []}


def test_recipient_uei_sent_as_recipient_search_text(monkeypatch):
    mock = _MockPost(_EMPTY_SEARCH)
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call("spending_by_transaction", recipient_uei=LOCKHEED_UEI, **Q1_2024))
    _, body = mock.calls[-1]
    filters = body["filters"]
    assert filters["recipient_search_text"] == [LOCKHEED_UEI]
    # The old bug: a UEI in recipient_id silently matches nothing.
    assert "recipient_id" not in filters


def test_recipient_uei_uppercased_on_wire(monkeypatch):
    mock = _MockPost(_EMPTY_SEARCH)
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call("spending_by_transaction",
                      recipient_uei=LOCKHEED_UEI.lower(), **Q1_2024))
    _, body = mock.calls[-1]
    assert body["filters"]["recipient_search_text"] == [LOCKHEED_UEI]


def test_code_filters_uppercased_on_wire(monkeypatch):
    # Lowercase values previously returned HTTP 200 with zero results.
    mock = _MockPost(_EMPTY_SEARCH)
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call(
        "search_awards",
        contract_pricing_type_codes=["j"],
        set_aside_type_codes=["8an"],
        extent_competed_type_codes=["a", "cdo"],
        **Q1_2024,
    ))
    _, body = mock.calls[-1]
    filters = body["filters"]
    assert filters["contract_pricing_type_codes"] == ["J"]
    assert filters["set_aside_type_codes"] == ["8AN"]
    assert filters["extent_competed_type_codes"] == ["A", "CDO"]


@pytest.mark.parametrize("tool,kwargs", [
    ("search_awards", {}),
    ("get_award_count", {}),
    ("spending_over_time", {}),
    ("spending_by_category", {"category": "recipient"}),
    ("spending_by_geography", {}),
])
def test_def_codes_pass_through(tool, kwargs, monkeypatch):
    # def_codes is a real filter, so it alone must satisfy the filter guards.
    mock = _MockPost(_EMPTY_SEARCH)
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call(tool, def_codes=["L", 9], **kwargs))
    _, body = mock.calls[-1]
    assert body["filters"]["def_codes"] == ["L", "9"]


@pytest.mark.parametrize("award_type,expected_subset", [
    ("grants", {"02", "05", "F001", "F002"}),
    ("loans", {"07", "08", "F003", "F004"}),
    ("direct_payments", {"06", "10", "F006", "F007"}),
    ("other", {"09", "11", "-1", "F005", "F008", "F009", "F010"}),
])
def test_award_type_codes_include_f_codes_on_wire(award_type, expected_subset, monkeypatch):
    mock = _MockPost(_EMPTY_SEARCH)
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call("search_awards", award_type=award_type, keywords=["research"]))
    _, body = mock.calls[-1]
    assert expected_subset.issubset(set(body["filters"]["award_type_codes"]))


def test_grants_fields_use_grant_field_set(monkeypatch):
    mock = _MockPost(_EMPTY_SEARCH)
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call("search_awards", award_type="grants", keywords=["research"]))
    _, body = mock.calls[-1]
    assert "CFDA Number" in body["fields"]
    assert "Award Type" in body["fields"]
    assert "Contract Award Type" not in body["fields"]


@pytest.mark.parametrize("award_type", ["direct_payments", "other"])
def test_assistance_fields_for_direct_payments_and_other(award_type, monkeypatch):
    mock = _MockPost(_EMPTY_SEARCH)
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call("search_awards", award_type=award_type, keywords=["research"]))
    _, body = mock.calls[-1]
    assert "Award Type" in body["fields"]
    assert "Contract Award Type" not in body["fields"]
    assert "CFDA Number" not in body["fields"]


def test_contract_fields_unchanged(monkeypatch):
    mock = _MockPost(_EMPTY_SEARCH)
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call("search_awards", award_type="contracts", keywords=["research"]))
    _, body = mock.calls[-1]
    assert body["fields"] == list(DEFAULT_CONTRACT_FIELDS)


def test_new_awards_over_time_always_sends_time_period(monkeypatch):
    mock = _MockPost({"group": "fiscal_year", "results": []})
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call("new_awards_over_time", recipient_id=LOCKHEED_HASH))
    _, body = mock.calls[-1]
    assert body["filters"]["time_period"] == [
        {"start_date": "2007-10-01", "end_date": "2099-09-30"}
    ]


def test_new_awards_over_time_explicit_dates_pass_through(monkeypatch):
    mock = _MockPost({"group": "month", "results": []})
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call("new_awards_over_time", recipient_id=LOCKHEED_HASH,
                      time_period_start="2020-10-01", time_period_end="2021-09-30"))
    _, body = mock.calls[-1]
    assert body["filters"]["time_period"] == [
        {"start_date": "2020-10-01", "end_date": "2021-09-30"}
    ]


def test_autocomplete_naics_upstream_limit_not_starved(monkeypatch):
    # Old code capped the upstream fetch at 50, silently truncating active
    # codes below the requested limit whenever more than 50 codes matched.
    mock = _MockPost({"results": []})
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call("autocomplete_naics", search_text="54", limit=100,
                      exclude_retired=True))
    _, body = mock.calls[-1]
    assert body["limit"] == 500


def test_autocomplete_naics_upstream_limit_exact_without_filter(monkeypatch):
    mock = _MockPost({"results": []})
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call("autocomplete_naics", search_text="54", limit=100,
                      exclude_retired=False))
    _, body = mock.calls[-1]
    assert body["limit"] == 100


# ===========================================================================
# TIER 3: LIVE TESTS (USASPENDING_LIVE_TESTS=1)
# ===========================================================================

@live
def test_live_recipient_uei_returns_rows():
    result = _payload(asyncio.run(_call(
        "spending_by_transaction", award_type="contracts",
        recipient_uei=LOCKHEED_UEI, limit=3, **Q1_2024)))
    rows = result.get("results") or []
    assert rows, "recipient_uei filter returned zero rows (regression of the recipient_id bug)"
    assert "LOCKHEED" in rows[0]["Recipient Name"].upper()


@live
def test_live_lowercase_pricing_code_returns_rows():
    result = _payload(asyncio.run(_call(
        "search_awards", contract_pricing_type_codes=["j"], limit=1, **Q1_2024)))
    assert result.get("results"), "lowercase pricing code returned zero rows"


@live
def test_live_grants_rows_carry_cfda_and_award_type():
    result = _payload(asyncio.run(_call(
        "search_awards", award_type="grants", keywords=["research"],
        limit=1, **Q1_2024)))
    rows = result.get("results") or []
    assert rows
    assert "CFDA Number" in rows[0]
    assert "Award Type" in rows[0]
    assert "Contract Award Type" not in rows[0]


@live
@pytest.mark.parametrize("award_type,keyword", [
    ("grants", "research"),
    ("loans", "disaster"),
    ("direct_payments", "housing"),
    ("other", "insurance"),
])
def test_live_mixed_f_code_families_accepted(award_type, keyword):
    # The API 422s when award_type_codes mixes families; the F-codes must be
    # accepted alongside the legacy codes of their own family.
    result = _payload(asyncio.run(_call(
        "search_awards", award_type=award_type, keywords=[keyword],
        limit=1, **Q1_2024)))
    assert "results" in result


@live
def test_live_new_awards_over_time_minimal_call():
    result = _payload(asyncio.run(_call(
        "new_awards_over_time", recipient_id=LOCKHEED_HASH, group="fiscal_year")))
    assert result.get("results"), "minimal call (no dates) should return rows"


# ===========================================================================
# Consolidated from test_entity_family_fixes.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Regression suite for the 2026-08-16 entity/agency/award-family audit fixes.

Covers, per finding:
  1.  get_recipient_children keyed by uei_or_duns (the /recipient/children/
      endpoint takes a UEI or DUNS; it 400s on hashes, so the old
      hash-validated tool could never succeed). Response array is wrapped
      as {"results": [...], "total": N}.
  2.  get_idv_activity dead sort/order params removed (the API ignores them;
      results are always obligated-amount descending), real hide_edge_cases
      param added.
  3.  get_agency_sub_agencies 'total_outlays' removed from the sort Literal
      (the API rejects it: valid values are name, total_obligations,
      transaction_count, new_award_count).
  4.  Path safety: get_award_detail validates its id (generated prefix or
      numeric internal id), and every path-interpolated id validator rejects
      '/', '..', '%', and backslash ('../references/toptier_agencies' used
      to return the agency list through get_award_detail).
  5.  Recipient hashes accepted case-insensitively, canonicalized to
      lowercase hex + uppercase -C/-R/-P suffix on the wire.
  6.  _validate_fy caps at the CURRENT fiscal year (current + 1 was a
      guaranteed API 422).
  7.  One toptier normalizer across all eight agency tools: short all-digit
      codes are zero-padded everywhere ('97' -> '097').
  8.  404 error translation hints are conditioned on the request path
      (federal-account 404s no longer tell callers to check
      generated_internal_id).
  9.  get_recipient_profile year accepts int or str.
  10. get_federal_account_object_classes documents its cumulative
      (multi-year) totals; no code change, docstring only.

Three tiers, same layout as test_v0_3_features.py:
  1. Validation tests (offline, pre-network argument parsing)
  2. Mock tests (offline, monkeypatch the HTTP plumbing)
  3. Live tests (gated on USASPENDING_LIVE_TESTS=1)
"""


import asyncio
import os

import httpx as _httpx
import pytest
from tests._sdk_error_assertions import unexpected_source_error_text

import usaspending_gov_mcp.server as srv  # noqa: E402
from usaspending_gov_mcp.server import mcp  # noqa: E402


LIVE_s2 = os.environ.get("USASPENDING_LIVE_TESTS") == "1"
live_s2 = pytest.mark.skipif(not LIVE_s2, reason="requires USASPENDING_LIVE_TESTS=1")


@pytest.fixture(autouse=True)
def _reset_client_s2():
    srv._client = None
    yield
    srv._client = None


async def _call_s2(name: str, **kwargs):
    return await mcp.call_tool(name, kwargs)


async def _call_expect_error_s2(name: str, match: str, **kwargs):
    try:
        await mcp.call_tool(name, kwargs)
    except Exception as e:
        assert match.lower() in str(e).lower(), f"expected {match!r} in error, got: {e}"
        return
    raise AssertionError(f"expected error matching {match!r}, call succeeded")


def _payload_s2(result):
    # mcp>=2.0 returns CallToolResult; mcp 1.x returned (content, structured).
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


class _MockGet:
    def __init__(self, response):
        self.response = response
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        return self.response


class _MockPost_s2:
    def __init__(self, response):
        self.response = response
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, path, json):
        self.calls.append((path, dict(json)))
        return self.response


def _patch_children_client(monkeypatch, json_data, status=200):
    """get_recipient_children uses _get_client() directly (array response),
    same pattern as list_states."""
    calls = []

    class _Resp:
        status_code = status

        def raise_for_status(self):
            if status >= 400:
                req = _httpx.Request("GET", "https://api.usaspending.gov" + calls[-1][0])
                resp = _httpx.Response(status, request=req)
                raise _httpx.HTTPStatusError(f"HTTP {status}", request=req, response=resp)

        @property
        def content(self): return __import__('json').dumps(self.json()).encode()
        def json(self):
            return json_data

    class _MC:
        async def get(self, path, params=None):
            calls.append((path, dict(params or {})))
            return _Resp()

    monkeypatch.setattr(srv, "_get_client", lambda: _MC())
    return calls


LOCKHEED_UEI_s2 = "CWM4UN76ZQW8"
LOCKHEED_DUNS = "848028494"
HASH_PARENT = "d7df489c-5a15-3e1b-e7fa-0e93eb94a166-P"
HASH_CHILD = "d7df489c-5a15-3e1b-e7fa-0e93eb94a166-C"
HASH_REGULAR = "7fe0d08f-685f-a9cc-f9f6-f9e6c6c20e22-R"
IDV_ID = "CONT_IDV_W91YTZ23A0001_9700"
CONTRACT_ID = "CONT_AWD_W912QR25C0022_9700_-NONE-_-NONE-"


# ===========================================================================
# TIER 1: VALIDATION TESTS (no network)
# ===========================================================================

# --- finding 1: get_recipient_children takes UEI/DUNS, never a hash ---

@pytest.mark.parametrize("hash_value", [HASH_PARENT, HASH_CHILD, HASH_REGULAR])
def test_children_rejects_hashes(hash_value):
    asyncio.run(_call_expect_error_s2(
        "get_recipient_children", "takes a UEI or DUNS", uei_or_duns=hash_value,
    ))


def test_children_rejects_uppercase_hash_as_hash():
    """An uppercase hash must hit the hash-specific guidance, not the
    generic not-a-UEI error."""
    asyncio.run(_call_expect_error_s2(
        "get_recipient_children", "takes a UEI or DUNS",
        uei_or_duns=HASH_PARENT.upper(),
    ))


def test_children_hash_error_routes_to_search_recipients():
    asyncio.run(_call_expect_error_s2(
        "get_recipient_children", "search_recipients", uei_or_duns=HASH_PARENT,
    ))


@pytest.mark.parametrize("bad", [
    "ABC",              # too short
    "CWM4UN76ZQW",      # 11 chars
    "CWM4UN76ZQW88",    # 13 chars
    "84802849",         # 8 digits (not a DUNS)
    "8480284940",       # 10 digits
    "CWM4-N76ZQW8",     # hyphen inside
])
def test_children_rejects_malformed_idents(bad):
    asyncio.run(_call_expect_error_s2(
        "get_recipient_children", "not a 12-character UEI or 9-digit DUNS",
        uei_or_duns=bad,
    ))


def test_children_rejects_empty():
    asyncio.run(_call_expect_error_s2("get_recipient_children", "cannot be empty", uei_or_duns=""))


def test_children_rejects_control_chars():
    asyncio.run(_call_expect_error_s2(
        "get_recipient_children", "control character", uei_or_duns="CWM4UN76\nQW8",
    ))


# --- finding 4: path metacharacters rejected on path-interpolated ids ---

def test_award_detail_path_escape_rejected():
    """THE repro: '../references/toptier_agencies' used to return the agency
    list dressed up as award detail."""
    asyncio.run(_call_expect_error_s2(
        "get_award_detail", "path characters",
        generated_award_id="../references/toptier_agencies",
    ))


@pytest.mark.parametrize("bad_id", [
    "CONT_AWD_../x",
    "CONT_AWD_a/b_9700",
    "CONT_AWD_%2e%2e%2fx",
    "CONT_AWD_a\\b",
    "..",
])
def test_award_detail_path_chars_rejected(bad_id):
    asyncio.run(_call_expect_error_s2(
        "get_award_detail", "path", generated_award_id=bad_id,
    ))


def test_award_detail_bogus_prefix_still_rejected():
    asyncio.run(_call_expect_error_s2(
        "get_award_detail", "not a valid generated award id", generated_award_id="FOO",
    ))


@pytest.mark.parametrize("tool", [
    "get_award_subaward_count",
    "get_award_federal_account_count",
    "get_award_transaction_count",
    "get_award_funding_rollup",
])
def test_count_tools_reject_path_chars(tool):
    asyncio.run(_call_expect_error_s2(
        tool, "path characters", award_id="CONT_AWD_a/b",
    ))


def test_idv_amounts_rejects_path_chars():
    asyncio.run(_call_expect_error_s2(
        "get_idv_amounts", "path characters", award_id="CONT_IDV_a/../b",
    ))


@pytest.mark.parametrize("bad_path", ["..", "Service/../x", "Product%2f5", "a\\b"])
def test_psc_filter_tree_rejects_traversal(bad_path):
    asyncio.run(_call_expect_error_s2(
        "get_psc_filter_tree", "path characters", path=bad_path,
    ))


# --- finding 2: idv_activity sort/order removed ---

def test_idv_activity_rejects_sort_param():
    asyncio.run(_call_expect_error_s2(
        "get_idv_activity", "doesn't take", award_id=IDV_ID, sort="obligated_amount",
    ))


def test_idv_activity_rejects_order_param():
    asyncio.run(_call_expect_error_s2(
        "get_idv_activity", "doesn't take", award_id=IDV_ID, order="asc",
    ))


# --- finding 3: sub_agencies total_outlays removed from the Literal ---

def test_sub_agencies_total_outlays_rejected():
    """pydantic rejects the removed enum member and its error names the
    valid values."""
    asyncio.run(_call_expect_error_s2(
        "get_agency_sub_agencies", "total_obligations",
        toptier_code="097", sort="total_outlays",
    ))


# --- finding 6: fiscal year capped at current FY ---

def test_fy_next_year_rejected():
    next_fy = srv._current_fiscal_year() + 1
    asyncio.run(_call_expect_error_s2(
        "get_agency_sub_agencies", "out of range",
        toptier_code="097", fiscal_year=next_fy,
    ))


def test_fy_current_year_accepted(monkeypatch):
    mock = _MockGet({"results": []})
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call_s2(
        "get_agency_sub_agencies",
        toptier_code="097", fiscal_year=srv._current_fiscal_year(),
    ))
    assert mock.calls[-1][1]["fiscal_year"] == str(srv._current_fiscal_year())


# --- finding 7: unified toptier normalizer ---

def test_budgetary_resources_pads_short_code(monkeypatch):
    """Pre-1.0.1 this tool rejected '97' while get_agency_overview padded it."""
    mock = _MockGet({"agency_data_by_year": []})
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call_s2("get_agency_budgetary_resources", toptier_code="97"))
    assert mock.calls[-1][0] == "/api/v2/agency/097/budgetary_resources/"


def test_overview_rejects_five_digit_code():
    """The old padding helper accepted '12345'; the unified one rejects it."""
    asyncio.run(_call_expect_error_s2(
        "get_agency_overview", "3-4 digit", toptier_code="12345",
    ))


# --- finding 5: case-insensitive recipient hashes ---

def test_hash_validator_canonicalizes_case():
    out = srv._validate_recipient_hash("D7DF489C-5A15-3E1B-E7FA-0E93EB94A166-p")
    assert out == "d7df489c-5a15-3e1b-e7fa-0e93eb94a166-P"


def test_profile_accepts_uppercase_hash(monkeypatch):
    mock = _MockGet({"name": "X"})
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call_s2("get_recipient_profile", recipient_hash=HASH_PARENT.upper()))
    assert mock.calls[-1][0] == f"/api/v2/recipient/{HASH_PARENT}/"


# --- finding 9: year accepts int ---

def test_profile_year_int_coerced(monkeypatch):
    mock = _MockGet({"name": "X"})
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call_s2("get_recipient_profile", recipient_hash=HASH_REGULAR, year=2024))
    assert mock.calls[-1][1]["year"] == "2024"


def test_profile_year_str_still_works(monkeypatch):
    mock = _MockGet({"name": "X"})
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call_s2("get_recipient_profile", recipient_hash=HASH_REGULAR, year="all"))
    assert mock.calls[-1][1]["year"] == "all"


# ===========================================================================
# TIER 2: MOCK TESTS
# ===========================================================================

# --- children plumbing ---

def test_children_uei_uppercased_on_wire(monkeypatch):
    calls = _patch_children_client(monkeypatch, [])
    asyncio.run(_call_s2("get_recipient_children", uei_or_duns="cwm4un76zqw8"))
    assert calls[-1][0] == f"/api/v2/recipient/children/{LOCKHEED_UEI_s2}/"


def test_children_duns_passthrough(monkeypatch):
    calls = _patch_children_client(monkeypatch, [])
    asyncio.run(_call_s2("get_recipient_children", uei_or_duns=LOCKHEED_DUNS))
    assert calls[-1][0] == f"/api/v2/recipient/children/{LOCKHEED_DUNS}/"


def test_children_array_wrapped(monkeypatch):
    rows = [{"recipient_id": HASH_CHILD, "name": "LOCKHEED MARTIN CORPORATION"}]
    _patch_children_client(monkeypatch, rows)
    r = asyncio.run(_call_s2("get_recipient_children", uei_or_duns=LOCKHEED_UEI_s2))
    d = _payload_s2(r)
    assert d == {"results": rows, "total": 1}


def test_children_empty_array_wrapped(monkeypatch):
    _patch_children_client(monkeypatch, [])
    r = asyncio.run(_call_s2("get_recipient_children", uei_or_duns=LOCKHEED_UEI_s2))
    assert _payload_s2(r) == {"results": [], "total": 0}


def test_children_dict_passthrough(monkeypatch):
    _patch_children_client(monkeypatch, {"results": [{"x": 1}]})
    r = asyncio.run(_call_s2("get_recipient_children", uei_or_duns=LOCKHEED_UEI_s2))
    assert _payload_s2(r)["results"][0]["x"] == 1


def test_children_year_int_coerced(monkeypatch):
    calls = _patch_children_client(monkeypatch, [])
    asyncio.run(_call_s2("get_recipient_children", uei_or_duns=LOCKHEED_UEI_s2, year=2024))
    assert calls[-1][1]["year"] == "2024"


def test_children_year_omitted_when_none(monkeypatch):
    calls = _patch_children_client(monkeypatch, [])
    asyncio.run(_call_s2("get_recipient_children", uei_or_duns=LOCKHEED_UEI_s2))
    assert "year" not in calls[-1][1]


def test_children_http_error_translated(monkeypatch):
    _patch_children_client(monkeypatch, [], status=404)
    try:
        asyncio.run(_call_s2("get_recipient_children", uei_or_duns=LOCKHEED_UEI_s2))
    except Exception as e:
        msg = unexpected_source_error_text(e, 'get_recipient_children')
        assert "has no record" in msg and "404" not in msg
        # Path-conditioned hint: recipient endpoints must not get award advice
        assert "generated_internal_id" not in msg
        return
    raise AssertionError("expected 404 error")


# --- finding 8: 404 hint conditioned on request path ---

def _status_error(path):
    req = _httpx.Request("GET", f"https://api.usaspending.gov{path}")
    resp = _httpx.Response(404, request=req, content=b'{"detail":"Not Found"}',
                           headers={"content-type": "application/json"})
    return _httpx.HTTPStatusError("HTTP 404", request=req, response=resp)


def test_404_hint_award_paths():
    msg = srv._format_http_error(_status_error("/api/v2/awards/CONT_AWD_X_9700/"))
    assert "generated_internal_id" in msg


def test_404_hint_idv_paths():
    msg = srv._format_http_error(_status_error("/api/v2/idvs/amounts/CONT_IDV_X/"))
    assert "generated_internal_id" in msg


@pytest.mark.parametrize("path", [
    "/api/v2/federal_accounts/069-X-8083/",
    "/api/v2/recipient/children/CWM4UN76ZQW8/",
    "/api/v2/agency/999/",
    "/api/v2/recipient/state/99/",
])
def test_404_hint_generic_for_non_award_paths(path):
    msg = srv._format_http_error(_status_error(path))
    assert "generated_internal_id" not in msg
    assert "has no record for that identifier" in msg
    assert "HTTP 404" not in msg and "API response" not in msg


# --- finding 2: idv_activity wire payload ---

def test_idv_activity_payload_no_sort_order(monkeypatch):
    mock = _MockPost_s2({"results": [], "page_metadata": {}})
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call_s2("get_idv_activity", award_id=IDV_ID))
    _, body = mock.calls[-1]
    assert "sort" not in body and "order" not in body
    assert body["hide_edge_cases"] is False


def test_idv_activity_hide_edge_cases_sent(monkeypatch):
    mock = _MockPost_s2({"results": [], "page_metadata": {}})
    monkeypatch.setattr(srv, "_post", mock)
    asyncio.run(_call_s2("get_idv_activity", award_id=IDV_ID, hide_edge_cases=True))
    assert mock.calls[-1][1]["hide_edge_cases"] is True


# --- finding 4: award_detail id forms ---

def test_award_detail_numeric_internal_id(monkeypatch):
    mock = _MockGet({"id": 291054800})
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call_s2("get_award_detail", generated_award_id="291054800"))
    assert mock.calls[-1][0] == "/api/v2/awards/291054800/"


def test_award_detail_generated_id_passthrough(monkeypatch):
    mock = _MockGet({"id": 1})
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call_s2("get_award_detail", generated_award_id=CONTRACT_ID))
    assert mock.calls[-1][0] == f"/api/v2/awards/{CONTRACT_ID}/"


def test_psc_filter_tree_legit_drilldown_still_works(monkeypatch):
    mock = _MockGet({"results": []})
    monkeypatch.setattr(srv, "_get", mock)
    asyncio.run(_call_s2("get_psc_filter_tree", path="Service/R"))
    assert mock.calls[-1][0] == "/api/v2/references/filter_tree/psc/Service/R/"


# ===========================================================================
# TIER 3: LIVE TESTS (USASPENDING_LIVE_TESTS=1)
# ===========================================================================

@live_s2
def test_live_children_by_duns():
    """DUNS keying works alongside UEI (both verified live 2026-08-16)."""
    r = asyncio.run(_call_s2("get_recipient_children", uei_or_duns=LOCKHEED_DUNS))
    d = _payload_s2(r)
    assert d["total"] >= 1
    assert all(str(row.get("recipient_id", "")).endswith("-C") for row in d["results"])


@live_s2
def test_live_profile_uppercase_hash():
    """The API accepts uppercase hashes; the validator no longer blocks them."""
    r = asyncio.run(_call_s2("get_recipient_profile", recipient_hash=HASH_PARENT.upper()))
    d = _payload_s2(r)
    assert "LOCKHEED" in (d.get("name") or "")


@live_s2
def test_live_idv_activity_obligated_desc():
    """Differential check: results really are obligated-amount descending
    (the fixed ordering the docstring now documents)."""
    r = asyncio.run(_call_s2(
        "get_idv_activity", award_id="CONT_IDV_GS00Q14OADU131_4732", limit=10,
    ))
    d = _payload_s2(r)
    amounts = [row.get("obligated_amount") or 0 for row in d.get("results") or []]
    assert amounts, "expected at least one child order"
    assert amounts == sorted(amounts, reverse=True)


@live_s2
def test_live_award_detail_numeric_id_roundtrip():
    """The awards endpoint accepts the numeric internal id; fetching by the
    generated id and then by the returned numeric id lands on the same award.
    Both calls share one event loop so the module-level httpx client is not
    reused across closed loops."""
    async def _flow():
        r1 = await _call_s2("get_award_detail",
                         generated_award_id="CONT_IDV_GS00Q14OADU131_4732")
        d1 = _payload_s2(r1)
        r2 = await _call_s2("get_award_detail", generated_award_id=str(d1["id"]))
        return d1, _payload_s2(r2)
    d1, d2 = asyncio.run(_flow())
    assert d2["generated_unique_award_id"] == d1["generated_unique_award_id"]


# ===========================================================================
# Consolidated from test_idv_id_forms_1103.py
# ===========================================================================

"""IDV tools accept the ids AI clients actually send (Nov 3, 2026).

The Claude directory showed get_idv_amounts failing on 31.7% of calls: clients
passed the numeric internal_id that lookup_piid lists first, or the bare PIID.
USAspending's IDV endpoints accept the numeric id, and a bare PIID is resolved
to its IDV. No network is used.
"""
import asyncio
import json

import pytest

import usaspending_gov_mcp.server as srv

IDV = "CONT_IDV_GS00Q14OADU131_4732"
SEARCH = "/api/v2/search/spending_by_award/"


class _Upstream:
    def __init__(self, idv_rows):
        self.idv_rows = idv_rows
        self.calls = []

    async def get(self, path, params=None):
        self.calls.append((path, None))
        return {"award_id": 351200629}

    async def post(self, path, body):
        self.calls.append((path, body))
        if path == SEARCH:
            return {"results": self.idv_rows, "page_metadata": {"hasNext": False}}
        return {"results": [], "page_metadata": {}}

    def sent(self):
        return [(p, b) for p, b in self.calls if p != SEARCH]


def _setup(monkeypatch, idv_rows=()):
    up = _Upstream([{"generated_internal_id": g} for g in idv_rows])
    monkeypatch.setattr(srv, "_get", up.get)
    monkeypatch.setattr(srv, "_post", up.post)
    return up


def _structured(result):
    if hasattr(result, "structured_content") and result.structured_content:
        return result.structured_content
    if isinstance(result, tuple):
        return result[1]
    return json.loads(result.content[0].text)


def _call_s3(tool, **kwargs):
    return asyncio.run(srv.mcp.call_tool(tool, kwargs))


def _error(tool, **kwargs):
    with pytest.raises(Exception) as caught:
        _call_s3(tool, **kwargs)
    return str(caught.value)


def test_numeric_id_goes_upstream_unchanged(monkeypatch):
    up = _setup(monkeypatch)
    out = _structured(_call_s3("get_idv_amounts", award_id="351200629"))
    assert up.sent() == [("/api/v2/idvs/amounts/351200629/", None)]
    assert not any(p == SEARCH for p, _ in up.calls)
    assert "award_id_note" not in out


@pytest.mark.parametrize("tool,path", [
    ("get_idv_funding", "/api/v2/idvs/funding/"),
    ("get_idv_funding_rollup", "/api/v2/idvs/funding_rollup/"),
    ("get_idv_activity", "/api/v2/idvs/activity/"),
])
def test_numeric_id_on_post_endpoints(monkeypatch, tool, path):
    up = _setup(monkeypatch)
    _call_s3(tool, award_id=" 351200629 ")
    assert up.sent()[-1][0] == path
    assert up.sent()[-1][1]["award_id"] == "351200629"


def test_bare_piid_resolves_to_its_idv(monkeypatch):
    up = _setup(monkeypatch, [IDV])
    out = _structured(_call_s3("get_idv_amounts", award_id="gs00q14oadu131"))
    search = [b for p, b in up.calls if p == SEARCH][0]
    assert search["filters"]["award_ids"] == ["GS00Q14OADU131", "gs00q14oadu131"]
    assert up.sent() == [(f"/api/v2/idvs/amounts/{IDV}/", None)]
    assert IDV in out["award_id_note"]


def test_bare_piid_on_children(monkeypatch):
    up = _setup(monkeypatch, [IDV])
    out = _structured(_call_s3("get_idv_children", generated_idv_id="GS00Q14OADU131"))
    assert up.sent()[-1][1]["award_id"] == IDV
    assert IDV in out["award_id_note"]


def test_children_leaves_other_ids_alone(monkeypatch):
    up = _setup(monkeypatch)
    _call_s3("get_idv_children", generated_idv_id=IDV)
    _call_s3("get_idv_children", generated_idv_id="351200629")
    assert [b["award_id"] for _, b in up.sent()] == [IDV, "351200629"]
    assert not any(p == SEARCH for p, _ in up.calls)


def test_piid_matching_several_idvs_names_them(monkeypatch):
    _setup(monkeypatch, ["CONT_IDV_A1234_9700", "CONT_IDV_A1234_4732"])
    msg = _error("get_idv_amounts", award_id="A1234")
    assert "matches 2 IDVs" in msg
    assert "CONT_IDV_A1234_9700" in msg and "CONT_IDV_A1234_4732" in msg


def test_piid_with_no_idv_points_to_lookup_piid(monkeypatch):
    up = _setup(monkeypatch, [])
    msg = _error("get_idv_amounts", award_id="W912QR25C0022")
    assert "not an IDV PIID" in msg and "lookup_piid()" in msg
    assert up.sent() == []


def test_contract_id_and_words_keep_their_errors(monkeypatch):
    up = _setup(monkeypatch)
    assert "is not an IDV award id" in _error(
        "get_idv_amounts", award_id="CONT_AWD_W912QR25C0022_9700_-NONE-_-NONE-")
    assert "not a valid generated award id" in _error("get_idv_amounts", award_id="bogus")
    assert "path characters" in _error("get_idv_amounts", award_id="CONT_IDV_a/../b")
    assert up.calls == []


# ===========================================================================
# Consolidated from test_program_numbers_filter.py
# ===========================================================================

"""Assistance listing (CFDA) filter on the award search tools."""
import asyncio

import pytest

import usaspending_gov_mcp.server as srv
from usaspending_gov_mcp.server import UserInputError, _build_filters, mcp

FILTER_TOOLS = {
    "search_awards", "get_award_count", "spending_over_time", "spending_by_category",
    "spending_by_subaward_grouped", "spending_by_transaction", "spending_by_geography",
}


def test_program_numbers_exposed_on_filter_tools():
    tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
    assert len(tools) == 55
    for name in FILTER_TOOLS:
        schema = tools[name].model_dump(by_alias=True)["inputSchema"]
        assert "program_numbers" in schema["properties"], name
        assert "program_numbers" not in schema.get("required", []), name
        assert "autocomplete_cfda()" in tools[name].description, name


def test_dotted_and_undotted_numbers_normalize():
    filters = _build_filters(award_type_codes=["02"], program_numbers=["93.778", 10557, " 84027 "])
    assert filters["program_numbers"] == ["93.778", "10.557", "84.027"]


@pytest.mark.parametrize("bad", ["93", "93.77", "9377", "93-778", "93.778.1", "abc"])
def test_malformed_numbers_rejected(bad):
    with pytest.raises(UserInputError, match="NN.NNN"):
        _build_filters(award_type_codes=["02"], program_numbers=[bad])


@pytest.mark.parametrize("group", ["contracts", "idvs"])
def test_procurement_award_types_rejected(group):
    with pytest.raises(UserInputError, match="financial assistance"):
        _build_filters(award_type_codes=srv.AWARD_TYPE_GROUPS[group], program_numbers=["93.778"])


def test_no_award_type_scope_is_allowed():
    assert _build_filters(program_numbers=["93.778"]) == {"program_numbers": ["93.778"]}


def test_search_awards_sends_program_numbers(monkeypatch):
    calls = []

    async def fake_post(path, body):
        calls.append((path, body))
        return {"results": [], "page_metadata": {"page": 1, "hasNext": False}}

    monkeypatch.setattr(srv, "_post", fake_post)
    asyncio.run(mcp.call_tool("search_awards", {"award_type": "grants", "program_numbers": ["93778"]}))
    assert calls and calls[0][1]["filters"]["program_numbers"] == ["93.778"]


# ===========================================================================
# Consolidated from test_psc_family_tool_description.py
# ===========================================================================

"""Keep PSC family requests on the tool that exposes the source hierarchy."""
import asyncio

from usaspending_gov_mcp.server import mcp


def test_exported_psc_autocomplete_routes_partial_families_to_hierarchy():
    tools = asyncio.run(mcp.list_tools())
    autocomplete = next(tool for tool in tools if tool.name == "autocomplete_psc")
    tree = next(tool for tool in tools if tool.name == "get_psc_filter_tree")
    description = autocomplete.description
    assert "exact four-character codes" in description
    assert "Two-character families" in description
    assert "no autocomplete matches" in description
    assert "get_psc_filter_tree()" in description
    assert "path='Service/D/D3/'" in description
    assert "Works best with code prefixes" not in description
    assert "path" in tree.model_dump(by_alias=True)["inputSchema"]["properties"]
