"""SAM.gov MCP audit regressions (Rounds 9, 10, and 11 silent-error & parity fixes)."""
from __future__ import annotations

# ===========================================================================
# Consolidated from test_audit_r9.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Round 9 regression tests (the suite-wide round-7 audit wave).

Headline finding: get_entity_reps_and_certs read the wrong JSON key casings
('farResponses' instead of the API's documented 'fARResponses', and
architectEngineerResponses from certifications instead of qualifications), so
the default summary mode returned empty clause lists for every entity. These
tests replay the documented Entity API response shape through the real tool
pipeline and pin the case-insensitive key resolution, plus the set-aside and
business-type code expansions, Z1-Z5, the bracketed-date rejection, zip/CGAC
zero-padding, and the PIID modification sort.

All offline (srv._get mocked). The five findings that need live SAM quota
(exclusion size cap, PSC searchBy casing, 364-day boundary, FY floor,
registration_status D/I) are exercised in the live suites once quota allows.
"""


import asyncio

import pytest

import sam_gov_mcp.server as srv
from sam_gov_mcp import __version__
from sam_gov_mcp.server import mcp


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


def _patch_get(monkeypatch, response, calls: list | None = None):
    async def fake_get(path, params, *, base_url=None):
        if calls is not None:
            calls.append({"path": path, "params": dict(params)})
        return response(path, dict(params)) if callable(response) else dict(response)

    monkeypatch.setattr(srv, "_get", fake_get)


# ---------------------------------------------------------------------------
# Finding 1: reps and certs key casing (documented API shape replay)
# ---------------------------------------------------------------------------

_DOCUMENTED_REPS_SHAPE = {
    "totalRecords": 1,
    "entityData": [
        {
            "entityRegistration": {"ueiSAM": "XRVFU3YRA2U5", "legalBusinessName": "Test Co"},
            "repsAndCerts": {
                "certifications": {
                    "fARResponses": [
                        {"provisionId": "FAR 52.212-3", "listOfAnswers": [{"a": 1}, {"a": 2}]},
                        {"provisionId": "FAR 52.219-1", "listOfAnswers": [{"a": 1}]},
                    ],
                    "dFARResponses": [
                        {"provisionId": "DFARS 252.204-7016", "listOfAnswers": [{"a": 1}]},
                    ],
                },
                "qualifications": {
                    "architectEngineerResponses": [
                        {"provisionId": "SF330 PART II", "listOfAnswers": [{"a": 1}]},
                    ],
                },
            },
        }
    ],
}


def test_reps_summary_reads_documented_mixed_case_keys(monkeypatch):
    _patch_get(monkeypatch, _DOCUMENTED_REPS_SHAPE)
    data = _payload(asyncio.run(_call(
        "get_entity_reps_and_certs", uei="XRVFU3YRA2U5")))
    rc = data["entityData"][0]["repsAndCerts"]["certifications"]
    assert [r["provisionId"] for r in rc["farResponses"]] == [
        "FAR 52.212-3", "FAR 52.219-1",
    ], "documented fARResponses casing must resolve"
    assert rc["farResponses"][0]["answerCount"] == 2
    assert [r["provisionId"] for r in rc["dfarsResponses"]] == ["DFARS 252.204-7016"]
    assert [r["provisionId"] for r in rc["architectEngineerResponses"]] == [
        "SF330 PART II",
    ], "architectEngineerResponses must be found under qualifications"


def test_reps_summary_tolerates_lowercase_keys_too(monkeypatch):
    shape = {
        "totalRecords": 1,
        "entityData": [{
            "repsAndCerts": {
                "certifications": {
                    "farResponses": [{"provisionId": "FAR 52.204-26", "listOfAnswers": []}],
                    "dfarsResponses": [],
                },
            },
        }],
    }
    _patch_get(monkeypatch, shape)
    data = _payload(asyncio.run(_call(
        "get_entity_reps_and_certs", uei="XRVFU3YRA2U5")))
    rc = data["entityData"][0]["repsAndCerts"]["certifications"]
    assert [r["provisionId"] for r in rc["farResponses"]] == ["FAR 52.204-26"]


def test_reps_clause_filter_matches_in_summary_mode(monkeypatch):
    _patch_get(monkeypatch, _DOCUMENTED_REPS_SHAPE)
    data = _payload(asyncio.run(_call(
        "get_entity_reps_and_certs", uei="XRVFU3YRA2U5",
        clause_filter=["52.219-1"])))
    rc = data["entityData"][0]["repsAndCerts"]["certifications"]
    assert [r["provisionId"] for r in rc["farResponses"]] == ["FAR 52.219-1"]
    assert rc["dfarsResponses"] == []


# ---------------------------------------------------------------------------
# Finding 2: set-aside codes
# ---------------------------------------------------------------------------

def test_buy_indian_and_las_set_asides_accepted(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, {"totalRecords": 0, "opportunitiesData": []}, calls)
    for code, wire in (("LAS", "LAS"), ("IEE", "IEE"), ("ISBEE", "ISBEE"),
                       ("BICiv", "BICiv"), ("biciv", "BICiv")):
        calls.clear()
        asyncio.run(_call(
            "search_opportunities",
            posted_from="01/01/2026", posted_to="06/01/2026",
            set_aside=code,
        ))
        assert calls[0]["params"]["typeOfSetAside"] == wire, (
            f"{code} should reach the wire as {wire}"
        )


def test_bogus_set_aside_still_rejected():
    asyncio.run(_call_expect_error(
        "search_opportunities", "not a valid code",
        posted_from="01/01/2026", posted_to="06/01/2026", set_aside="XYZ",
    ))


# ---------------------------------------------------------------------------
# Finding 3: business type pass-through
# ---------------------------------------------------------------------------

def test_fdd_business_types_pass_through(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, {"totalRecords": 0, "entityData": []}, calls)
    for code in ("NB", "A3", "1E", "A7", "M8", "nb"):
        calls.clear()
        asyncio.run(_call("search_entities", business_type_code=code))
        assert calls[0]["params"]["businessTypeCode"] == code.upper()


def test_sba_codes_still_redirect():
    asyncio.run(_call_expect_error(
        "search_entities", "sba_business_type_code",
        business_type_code="XX",
    ))


def test_malformed_business_type_rejected():
    for bad in ("Z", "ZZZ", "%%"):
        asyncio.run(_call_expect_error(
            "search_entities", "2-character", business_type_code=bad,
        ))


# ---------------------------------------------------------------------------
# Finding 4: purpose_of_registration Z1-Z5
# ---------------------------------------------------------------------------

def test_purpose_z3_z4_accepted(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, {"totalRecords": 0, "entityData": []}, calls)
    for code in ("Z3", "Z4"):
        calls.clear()
        asyncio.run(_call("search_entities", purpose_of_registration=code))
        assert calls[0]["params"]["purposeOfRegistrationCode"] == code


# ---------------------------------------------------------------------------
# Finding 7: bracketed ranges on single-date opportunity params
# ---------------------------------------------------------------------------

def test_bracketed_posted_from_rejected_cleanly():
    asyncio.run(_call_expect_error(
        "search_opportunities", "single MM/DD/YYYY",
        posted_from="[01/01/2025,06/01/2025]", posted_to="06/30/2025",
    ))


def test_bracketed_rdl_rejected_cleanly():
    asyncio.run(_call_expect_error(
        "search_opportunities", "single MM/DD/YYYY",
        posted_from="01/01/2026", posted_to="06/01/2026",
        response_deadline_from="[01/01/2026,02/01/2026]",
    ))


def test_bracketed_range_still_allowed_where_supported(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, {"totalRecords": 0, "awardSummary": []}, calls)
    asyncio.run(_call(
        "search_contract_awards",
        date_signed="[01/01/2025,06/01/2025]", limit=1,
    ))
    assert calls[0]["params"]["dateSigned"] == "[01/01/2025,06/01/2025]"


# ---------------------------------------------------------------------------
# Finding 12: leading-zero preservation
# ---------------------------------------------------------------------------

def test_int_zip_zero_padded(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, {"totalRecords": 0, "opportunitiesData": []}, calls)
    asyncio.run(_call(
        "search_opportunities",
        posted_from="01/01/2026", posted_to="06/01/2026", zip_code=6511,
    ))
    assert calls[0]["params"]["zip"] == "06511"


def test_int_cgac_zero_padded(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, {"totalrecords": 0, "orglist": []}, calls)
    asyncio.run(_call("search_federal_organizations", cgac=75))
    assert calls[0]["params"]["cgac"] == "075"


# ---------------------------------------------------------------------------
# Finding 10: PIID modification sort + truncation note
# ---------------------------------------------------------------------------

def test_piid_lookup_sorts_mods_and_flags_truncation(monkeypatch):
    response = {
        "totalRecords": 250,
        "awardSummary": [
            {"contractId": {"piid": "X", "modificationNumber": "P00002"}},
            {"contractId": {"piid": "X", "modificationNumber": "10"}},
            {"contractId": {"piid": "X", "modificationNumber": "2"}},
            {"contractId": {"piid": "X", "modificationNumber": "P00001"}},
        ],
    }
    _patch_get(monkeypatch, response)
    data = _payload(asyncio.run(_call("lookup_award_by_piid", piid="W912BV22P0112")))
    mods = [i["contractId"]["modificationNumber"] for i in data["awardSummary"]]
    assert mods == ["2", "10", "P00001", "P00002"], "numeric mods first, in numeric order"
    assert "_note" in data
    assert "250" in data["_note"]


def test_piid_lookup_no_note_when_complete(monkeypatch):
    response = {
        "totalRecords": 1,
        "awardSummary": [{"contractId": {"piid": "X", "modificationNumber": "0"}}],
    }
    _patch_get(monkeypatch, response)
    data = _payload(asyncio.run(_call("lookup_award_by_piid", piid="W912BV22P0112")))
    assert "_note" not in data


# ---------------------------------------------------------------------------
# Finding 11: version sync
# ---------------------------------------------------------------------------

def test_server_reports_package_version():
    # r10: pin to INSTALLED METADATA, not to __version__ (the old comparison
    # was circular and let the 1.0.4 wheel ship reporting 1.0.2).
    from importlib.metadata import version as _pkg_version
    real = _pkg_version("sam-gov-mcp")
    assert mcp.version == real
    assert __version__ == real


# ===========================================================================
# Consolidated from test_audit_r10.py
# ===========================================================================

# Round 10 regression tests: the 2026-08 paced live campaign (see
# tests/live_audit/ and testing.md "Round 10"). Offline tests replay
# live-verified shapes through the real pipeline; live_smoke tests re-stamp
# the campaign's anchors with a handful of paced calls.
import asyncio
import os

import httpx
import pytest

import sam_gov_mcp.server as server

# (_call, _patch_get, _payload are defined in section 1 above)

LIVE = os.environ.get("SAM_LIVE_TESTS") == "1"
live = pytest.mark.skipif(not LIVE, reason="requires SAM_LIVE_TESTS=1 + SAM_API_KEY")


async def _expect_error(tool: str, fragment: str, **kwargs) -> None:
    try:
        await _call(tool, **kwargs)
    except Exception as e:
        assert fragment.lower() in str(e).lower(), (
            f"expected error containing {fragment!r}, got: {e}"
        )
        return
    raise AssertionError(f"{tool} accepted {kwargs!r}; expected error {fragment!r}")


# ---------------------------------------------------------------- offline

class _FakeClient:
    def __init__(self, resp: httpx.Response):
        self._resp = resp

    async def get(self, url):
        return self._resp


def test_bare_string_json_200_raises_not_silent_empty(monkeypatch):
    """Contract Awards can 200 with a bare JSON string error. Pre-r10 this
    normalized into totalRecords=0 (an error masquerading as no results)."""
    monkeypatch.setenv("SAM_API_KEY", "SAM-00000000-0000-0000-0000-000000000000")
    resp = httpx.Response(
        200,
        headers={"content-type": "application/json"},
        content=b'"Max value allowed for parameter \\"limit\\" is 100 "',
        request=httpx.Request("GET", "https://api.sam.gov/x"),
    )
    monkeypatch.setattr(server, "_get_client", lambda: _FakeClient(resp))
    asyncio.run(_expect_error(
        "search_contract_awards", "sent an unreadable response", fiscal_year=2024, limit=1
    ))


def test_registration_status_dead_values_rejected():
    # D and I return 0 records for every live query; the enum is now A/E only.
    for bad in ("D", "I", "A,E"):
        with pytest.raises(Exception):
            asyncio.run(_call("search_entities", registration_status=bad))


def test_fiscal_year_1970_now_accepted(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, {"totalRecords": 2, "awardSummary": []}, calls)
    data = _payload(asyncio.run(_call(
        "search_contract_awards", fiscal_year=1970, limit=1)))
    assert data["totalRecords"] == 2
    assert calls and calls[-1]["params"].get("fiscalYear") == "1970"


def test_assistance_agency_code_three_digit_rejected():
    asyncio.run(_expect_error(
        "search_assistance_subawards", "four-digit", agency_code="075",
        from_date="2024-06-01", to_date="2024-06-30",
    ))


def test_assistance_agency_code_four_digit_passes(monkeypatch):
    calls: list = []
    _patch_get(monkeypatch, {"totalRecords": 0, "data": []}, calls)
    asyncio.run(_call(
        "search_assistance_subawards", agency_code=9700,
        from_date="2024-06-01", to_date="2024-06-30",
    ))
    assert calls and calls[-1]["params"].get("agencyCode") == "9700"


def test_vendor_responsibility_never_registered_but_excluded(monkeypatch):
    """Live-found edge: an actively excluded firm with NO entity registration
    in any population (samRegistered Yes or No). The check must flag both
    NO_PUBLIC_RECORD and the active exclusion. Shape mirrors a real captured
    v4 record: active = exclusionActions.listOfActions[].recordStatus."""
    entity_empty = {"totalRecords": 0, "entityData": []}
    exclusion_hit = {"totalRecords": 1, "excludedEntity": [{
        "exclusionIdentification": {"ueiSAM": "TESTUEI00001"},
        "exclusionDetails": {
            "classificationType": "Firm",
            "exclusionType": "Prohibition/Restriction",
            "exclusionProgram": "Reciprocal",
            "excludingAgencyName": "TREAS",
        },
        "exclusionActions": {"listOfActions": [{
            "recordStatus": "Active",
            "activateDate": "12-13-2006",
            "terminationDate": "12-12-2105",
            "terminationType": "Definite",
        }]},
    }]}

    async def fake_get(path, params, **kw):
        if "exclusions" in path:
            return exclusion_hit
        return entity_empty

    monkeypatch.setattr(server, "_get", fake_get)
    data = _payload(asyncio.run(_call(
        "vendor_responsibility_check", uei="TESTUEI00001")))
    assert "NO_PUBLIC_RECORD" in data["flags"]
    assert "ACTIVE_EXCLUSION_FOUND" in data["flags"]
    assert data["exclusion"]["activeCount"] == 1
    assert "public view" in data["_note"]


def test_empty_entity_results_explain_public_display_opt_outs(monkeypatch):
    async def fake_get(path, params, **kw):
        return {"totalRecords": 0, "entityData": []}

    monkeypatch.setattr(server, "_get", fake_get)
    for tool, kwargs in (
        ("search_entities", {"legal_business_name": "Hidden Vendor"}),
        ("lookup_entity_by_uei", {"uei": "TESTUEI00001"}),
        ("lookup_entity_by_cage", {"cage_code": "1ABC2"}),
    ):
        data = _payload(asyncio.run(_call(tool, **kwargs)))
        assert "does not mean the entity is unregistered" in data["_note"], tool


def test_opportunities_offset_passthrough_documented_page_index(monkeypatch):
    # offset is a zero-based PAGE index upstream (live-verified); the tool
    # passes it through verbatim and the docstring carries the warning.
    calls: list = []
    _patch_get(monkeypatch, {"totalRecords": 0, "opportunitiesData": []}, calls)
    asyncio.run(_call(
        "search_opportunities", posted_from="05/01/2026", posted_to="06/30/2026",
        limit=2, offset=1))
    assert calls and calls[-1]["params"].get("offset") == "1"
    assert "PAGE INDEX" in server.search_opportunities.__doc__


# ---------------------------------------------------------------- live smoke

@live
@pytest.mark.live_smoke
def test_live_smoke_offset_is_page_index():
    w = {"posted_from": "05/01/2026", "posted_to": "06/30/2026"}
    sup = _payload(asyncio.run(_call("search_opportunities", limit=4, offset=0, **w)))
    pair = _payload(asyncio.run(_call("search_opportunities", limit=2, offset=1, **w)))
    sup_ids = [o.get("noticeId") for o in sup.get("opportunitiesData", [])]
    pair_ids = [o.get("noticeId") for o in pair.get("opportunitiesData", [])]
    if len(sup_ids) >= 4 and len(pair_ids) == 2:
        assert pair_ids == sup_ids[2:4], (
            "offset no longer behaves as a page index; re-verify pagination docs"
        )


@live
@pytest.mark.live_smoke
def test_live_smoke_fy1970_reachable():
    data = _payload(asyncio.run(_call(
        "search_contract_awards", fiscal_year=1970, limit=1)))
    assert data.get("totalRecords", 0) >= 1


@live
@pytest.mark.live_smoke
def test_live_smoke_sba_cert_populations():
    a6 = _payload(asyncio.run(_call(
        "search_entities", sba_business_type_code="A6", size=1)))
    xx = _payload(asyncio.run(_call(
        "search_entities", sba_business_type_code="XX", size=1)))
    # ~4,900 and ~4,600 at r10 time; tolerant floor guards against relabeling
    assert a6.get("totalRecords", 0) > 1000
    assert xx.get("totalRecords", 0) > 1000


# ===========================================================================
# Consolidated from test_audit_r11.py
# ===========================================================================

# SPDX-License-Identifier: MIT
# Copyright (c) James Jenrette / 1102tools
"""Regression tests for the Round 11 silent-error audit (2026-12-14).

Every test in this file pins one concrete silent-error bug or local/hosted
parity gap fixed in Round 11:

1. vendor_responsibility_check:
   - Inspects ALL entityData records (not just [0]), flags MULTIPLE_ENTITY_RECORDS,
     and checks exclusionStatusFlag/status across all records.
   - Detects lapsed SBA certifications via certificationExitDate
     (SBA_CERTIFICATION_LAPSED + sbaCertificationStatus).
   - Passes size=100 to Exclusions, flags EXCLUSION_RESULTS_TRUNCATED when
     totalRecords > returned records, flags EXCLUSION_SHAPE_UNEXPECTED when
     totalRecords/excludedEntity is missing or total > 0 with empty list,
     and guards non-dict items in businessTypeList/sbaBusinessTypeList.
2. _get HTTP 200 edge cases:
   - Lowercases Content-Type (application/JSON parses as JSON).
   - Parses JSON object bodies sent with text/plain.
   - Raises ToolError(_UNREADABLE) on empty 200 body or non-JSON 200 body
     (never returns {"raw_response": ...}).
3. search_opportunities:
   - Adds truncation _note when agency_keyword post-filters a partial page.
   - Handles single-dict opportunitiesData via _as_list.
   - Strips whitespace-only agency_keyword.
   - Only zero-pads int zip_code (does not rewrite string prefixes like "200").
   - Rejects reversed response_deadline_from > response_deadline_to.
4. Empty UEI/CAGE:
   - lookup_entity_by_uei, lookup_entity_by_cage, check_exclusion_by_uei all
     raise UserInputError on empty/whitespace input.
5. include_sections normalization:
   - lookup_entity_by_cage and search_entities validate against ENTITY_SECTIONS,
     reject [], and auto-prepend entityRegistration.
6. get_entity_reps_and_certs & get_entity_integrity_info:
   - Add _PUBLIC_ONLY_NOTE on 0-record responses.
   - Preserve financialAssistanceResponses and pdfLinks.
   - Use _as_list on listOfAnswers so single-dict collapse counts as 1.
7. Input validation gaps:
   - _validate_bracket_range enforces numeric [min,max] with min <= max.
   - Bracketed MM/DD/YYYY ranges and subaward from_date/to_date reject start > end.
   - _validate_naics(..., allow_operators=True) rejects bare "~" / "!".
   - search_contract_awards and search_deleted_awards guard offset * limit < 400_000.
   - Whitespace-only filter strings are stripped/omitted; search_deleted_awards
     validates control chars & lengths on piid/awardee_name.
8. _normalize_fh_response & list_tools() schema:
   - _normalize_fh_response normalizes empty/unrecognized dicts with _note.
   - list_tools() emits additionalProperties=False on all 20 tools.
9. Constants parity:
   - SET_ASIDE_CODES includes ESB and NONE; SBA A4 notes "(No longer Active)".
"""


import asyncio
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from sam_gov_mcp import constants, server
from sam_gov_mcp.server import mcp


async def _call_s3(name: str, **kwargs: Any) -> dict[str, Any]:
    res = await mcp.call_tool(name, kwargs)
    if hasattr(res, "structured_content") and res.structured_content is not None:
        return res.structured_content
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], dict):
        return res[1]
    return res


async def _call_expect_error_s3(name: str, match: str, **kwargs: Any) -> None:
    with pytest.raises((ToolError, ValueError), match=match):
        await mcp.call_tool(name, kwargs)


def _patch_get_seq(monkeypatch: pytest.MonkeyPatch, responses: list[dict[str, Any]], calls: list[dict[str, Any]]) -> None:
    it = iter(responses)

    async def fake_get(path: str, params: dict[str, Any], *, base_url: str = server.BASE_URL) -> dict[str, Any]:
        calls.append({"path": path, "params": dict(params)})
        return next(it)

    monkeypatch.setattr(server, "_get", fake_get)


def _patch_http(monkeypatch: pytest.MonkeyPatch, response: httpx.Response) -> None:
    monkeypatch.setenv("SAM_API_KEY", "SAM-00000000-0000-0000-0000-000000000000")
    monkeypatch.setenv("FEDERAL_API_MIN_INTERVAL_SECONDS", "0")
    if response._request is None:
        response._request = httpx.Request("GET", "https://api.sam.gov/entity-information/v3/entities")

    class FakeClient:
        async def get(self, url: str) -> httpx.Response:
            return response

    monkeypatch.setattr(server, "_get_client", lambda: FakeClient())


# ---------------------------------------------------------------------------
# 1. vendor_responsibility_check: multi-record UEI, lapsed SBA, exclusions
# ---------------------------------------------------------------------------

def test_vendor_check_inspects_all_entity_records_and_flags_multiple(monkeypatch):
    calls: list[dict[str, Any]] = []
    entity_resp = {
        "totalRecords": 2,
        "entityData": [
            {
                "entityRegistration": {
                    "legalBusinessName": "ACME CORP",
                    "registrationStatus": "Active",
                    "cageCode": "1A2B3",
                    "exclusionStatusFlag": "N",
                },
                "coreData": {"businessTypes": {"businessTypeList": [], "sbaBusinessTypeList": []}},
            },
            {
                "entityRegistration": {
                    "legalBusinessName": "ACME CORP DIV 2",
                    "registrationStatus": "Inactive",
                    "cageCode": "9Z8Y7",
                    "exclusionStatusFlag": "Y",
                },
                "coreData": {"businessTypes": {"businessTypeList": [], "sbaBusinessTypeList": []}},
            },
        ],
    }
    excl_resp = {"totalRecords": 0, "excludedEntity": []}
    _patch_get_seq(monkeypatch, [entity_resp, excl_resp], calls)

    res = asyncio.run(_call_s3("vendor_responsibility_check", uei="ABCD1234EFGH"))
    assert "MULTIPLE_ENTITY_RECORDS" in res["flags"]
    assert "EXCLUSION_FLAG_ON_ENTITY" in res["flags"]
    assert "REGISTRATION_NOT_ACTIVE" not in res["flags"]
    assert res["totalEntityRecords"] == 2
    assert len(res["additionalRegistrations"]) == 1
    assert res["additionalRegistrations"][0]["cageCode"] == "9Z8Y7"
    # Step 2 must request size=100
    assert calls[1]["params"]["size"] == "100"


def test_vendor_check_flags_lapsed_sba_certification_and_handles_non_dict_types(monkeypatch):
    calls: list[dict[str, Any]] = []
    entity_resp = {
        "totalRecords": 1,
        "entityData": [
            {
                "entityRegistration": {
                    "legalBusinessName": "LEGACY 8A LLC",
                    "registrationStatus": "Active",
                    "exclusionStatusFlag": "N",
                },
                "coreData": {
                    "businessTypes": {
                        "businessTypeList": ["unexpected-string", {"businessTypeDesc": "For Profit"}],
                        "sbaBusinessTypeList": [
                            "unexpected-string",
                            {
                                "sbaBusinessTypeCode": "A6",
                                "sbaBusinessTypeDesc": "SBA Certified 8(a) Program Participant",
                                "certificationExitDate": "2020-01-15",
                            },
                        ],
                    }
                },
            }
        ],
    }
    excl_resp = {"totalRecords": 0, "excludedEntity": []}
    _patch_get_seq(monkeypatch, [entity_resp, excl_resp], calls)

    res = asyncio.run(_call_s3("vendor_responsibility_check", uei="ABCD1234EFGH"))
    assert "SBA_CERTIFICATION_LAPSED" in res["flags"]
    assert res["registration"]["businessTypes"] == ["For Profit"]
    statuses = res["registration"]["sbaCertificationStatus"]
    assert len(statuses) == 1
    assert statuses[0]["sbaBusinessTypeCode"] == "A6"
    assert statuses[0]["lapsed"] is True


def test_vendor_check_flags_exclusion_truncation(monkeypatch):
    calls: list[dict[str, Any]] = []
    entity_resp = {
        "totalRecords": 1,
        "entityData": [
            {
                "entityRegistration": {
                    "legalBusinessName": "BIG VENDOR",
                    "registrationStatus": "Active",
                    "exclusionStatusFlag": "N",
                },
                "coreData": {},
            }
        ],
    }
    excl_resp = {
        "totalRecords": 120,
        "excludedEntity": [
            {"exclusionActions": {"listOfActions": [{"recordStatus": "Inactive"}]}}
        ],
    }
    _patch_get_seq(monkeypatch, [entity_resp, excl_resp], calls)

    res = asyncio.run(_call_s3("vendor_responsibility_check", uei="ABCD1234EFGH"))
    assert "EXCLUSION_RESULTS_TRUNCATED" in res["flags"]
    assert res["exclusion"]["totalRecords"] == 120
    assert res["exclusion"]["returnedRecords"] == 1
    assert "_note" in res["exclusion"]


def test_vendor_check_never_false_clears_on_missing_or_empty_exclusion_shape(monkeypatch):
    # Case A: unrecognized empty dict (no totalRecords / no excludedEntity)
    calls: list[dict[str, Any]] = []
    entity_resp = {"totalRecords": 0, "entityData": []}
    _patch_get_seq(monkeypatch, [entity_resp, {}], calls)
    res_a = asyncio.run(_call_s3("vendor_responsibility_check", uei="ABCD1234EFGH"))
    assert "EXCLUSION_SHAPE_UNEXPECTED" in res_a["flags"]
    assert res_a["exclusion"].get("status") != "NO_EXCLUSIONS_ON_RECORD"

    # Case B: totalRecords > 0 but excludedEntity missing/empty
    calls.clear()
    _patch_get_seq(monkeypatch, [entity_resp, {"totalRecords": 3, "excludedEntity": []}], calls)
    res_b = asyncio.run(_call_s3("vendor_responsibility_check", uei="ABCD1234EFGH"))
    assert "EXCLUSION_SHAPE_UNEXPECTED" in res_b["flags"]
    assert res_b["exclusion"]["totalRecords"] == 3
    assert res_b["exclusion"]["status"] == "EXCLUSION_RECORDS_MISSING"


# ---------------------------------------------------------------------------
# 2. _get HTTP 200 non-lowercase / text/plain JSON / empty body
# ---------------------------------------------------------------------------

def test_get_parses_uppercase_application_json(monkeypatch):
    resp = httpx.Response(
        200,
        headers={"Content-Type": "application/JSON; charset=utf-8"},
        text='{"totalRecords": 1, "entityData": []}',
    )
    _patch_http(monkeypatch, resp)
    data = asyncio.run(server._get("/entity-information/v3/entities", {}))
    assert data == {"totalRecords": 1, "entityData": []}


def test_get_parses_text_plain_json_object(monkeypatch):
    resp = httpx.Response(
        200,
        headers={"Content-Type": "text/plain"},
        text='{"totalRecords": 2}',
    )
    _patch_http(monkeypatch, resp)
    data = asyncio.run(server._get("/entity-information/v3/entities", {}))
    assert data == {"totalRecords": 2}


def test_get_raises_unreadable_on_empty_200_body(monkeypatch):
    resp = httpx.Response(200, headers={"Content-Type": "text/plain"}, text="   ")
    _patch_http(monkeypatch, resp)
    with pytest.raises(ToolError, match="unreadable response"):
        asyncio.run(server._get("/entity-information/v3/entities", {}))


def test_get_raises_unreadable_on_malformed_brace_text_plain_200(monkeypatch):
    resp = httpx.Response(200, headers={"Content-Type": "text/plain"}, text="{not valid json")
    _patch_http(monkeypatch, resp)
    with pytest.raises(ToolError, match="unreadable response"):
        asyncio.run(server._get("/entity-information/v3/entities", {}))


# ---------------------------------------------------------------------------
# 3. search_opportunities: agency_keyword truncation, single dict, zip, rdl
# ---------------------------------------------------------------------------

def test_opportunities_agency_keyword_adds_truncation_note_and_handles_single_dict(monkeypatch):
    calls: list[dict[str, Any]] = []
    # Single-dict collapse + totalRecords > 1
    _patch_get_seq(
        monkeypatch,
        [
            {
                "totalRecords": 500,
                "opportunitiesData": {"title": "Test", "fullParentPathName": "DEPT OF THE ARMY"},
            }
        ],
        calls,
    )
    res = asyncio.run(
        _call_s3(
            "search_opportunities",
            posted_from="01/01/2026",
            posted_to="02/01/2026",
            agency_keyword="  NAVY  ",
        )
    )
    assert res["opportunitiesData"] == []
    assert res["totalRecords_postFilter"] == 0
    assert "_note" in res and "500" in res["_note"]


def test_opportunities_whitespace_agency_keyword_ignored(monkeypatch):
    calls: list[dict[str, Any]] = []
    _patch_get_seq(
        monkeypatch,
        [{"totalRecords": 1, "opportunitiesData": [{"title": "Keep Me", "fullParentPathName": "GSA"}]}],
        calls,
    )
    res = asyncio.run(
        _call_s3(
            "search_opportunities",
            posted_from="01/01/2026",
            posted_to="02/01/2026",
            agency_keyword="   ",
        )
    )
    assert len(res["opportunitiesData"]) == 1
    assert "_postFilter" not in res


def test_opportunities_zip_only_pads_int_not_short_string(monkeypatch):
    calls: list[dict[str, Any]] = []
    _patch_get_seq(
        monkeypatch,
        [
            {"totalRecords": 0, "opportunitiesData": []},
            {"totalRecords": 0, "opportunitiesData": []},
        ],
        calls,
    )
    asyncio.run(
        _call_s3(
            "search_opportunities",
            posted_from="01/01/2026",
            posted_to="02/01/2026",
            zip_code=6511,
        )
    )
    asyncio.run(
        _call_s3(
            "search_opportunities",
            posted_from="01/01/2026",
            posted_to="02/01/2026",
            zip_code="200",
        )
    )
    assert calls[0]["params"]["zip"] == "06511"
    assert calls[1]["params"]["zip"] == "200"


def test_opportunities_rejects_reversed_response_deadline():
    asyncio.run(
        _call_expect_error_s3(
            "search_opportunities",
            "response_deadline_from",
            posted_from="01/01/2026",
            posted_to="02/01/2026",
            response_deadline_from="03/15/2026",
            response_deadline_to="03/01/2026",
        )
    )


# ---------------------------------------------------------------------------
# 4 & 5. include_sections validation & auto-entityRegistration
# ---------------------------------------------------------------------------

def test_entity_tools_validate_include_sections_and_prepend_registration(monkeypatch):
    calls: list[dict[str, Any]] = []
    _patch_get_seq(
        monkeypatch,
        [
            {"totalRecords": 0, "entityData": []},
            {"totalRecords": 0, "entityData": []},
        ],
        calls,
    )
    asyncio.run(_call_s3("lookup_entity_by_cage", cage_code="1A2B3", include_sections=["assertions"]))
    asyncio.run(_call_s3("search_entities", state_code="VA", include_sections=["assertions"]))
    assert calls[0]["params"]["includeSections"] == "entityRegistration,assertions"
    assert calls[1]["params"]["includeSections"] == "entityRegistration,assertions"

    # Empty list and invalid section name rejected
    asyncio.run(_call_expect_error_s3("lookup_entity_by_cage", "cannot be empty", cage_code="1A2B3", include_sections=[]))
    asyncio.run(_call_expect_error_s3("search_entities", "cannot be empty", state_code="VA", include_sections=[]))
    asyncio.run(_call_expect_error_s3("lookup_entity_by_cage", "invalid section", cage_code="1A2B3", include_sections=["core_data"]))
    asyncio.run(_call_expect_error_s3("search_entities", "invalid section", state_code="VA", include_sections=["bogus"]))


# ---------------------------------------------------------------------------
# 6. get_entity_reps_and_certs & get_entity_integrity_info
# ---------------------------------------------------------------------------

def test_reps_and_certs_and_integrity_add_public_only_note_on_empty(monkeypatch):
    calls: list[dict[str, Any]] = []
    _patch_get_seq(
        monkeypatch,
        [
            {"totalRecords": 0, "entityData": []},
            {"totalRecords": 0, "entityData": []},
        ],
        calls,
    )
    r1 = asyncio.run(_call_s3("get_entity_reps_and_certs", uei="ABCD1234EFGH"))
    r2 = asyncio.run(_call_s3("get_entity_integrity_info", uei="ABCD1234EFGH"))
    assert "_note" in r1 and "public" in r1["_note"].lower()
    assert "_note" in r2 and "public" in r2["_note"].lower()


def test_reps_and_certs_preserves_financial_assistance_pdf_links_and_single_dict_answer(monkeypatch):
    calls: list[dict[str, Any]] = []
    _patch_get_seq(
        monkeypatch,
        [
            {
                "totalRecords": 1,
                "entityData": [
                    {
                        "entityRegistration": {"ueiSAM": "ABCD1234EFGH"},
                        "repsAndCerts": {
                            "certifications": {
                                "fARResponses": [
                                    {
                                        "provisionId": "FAR 52.212-3",
                                        "title": "Offeror Reps",
                                        "listOfAnswers": {"answerId": "1", "answerText": "Yes"},
                                    }
                                ],
                                "financialAssistanceResponses": [
                                    {"provisionId": "FA-1", "title": "Grant Cert", "listOfAnswers": [{"a": 1}]}
                                ],
                            },
                            "pdfLinks": {"farPDF": "https://sam.gov/far.pdf"},
                        },
                    }
                ],
            }
        ],
        calls,
    )
    res = asyncio.run(_call_s3("get_entity_reps_and_certs", uei="ABCD1234EFGH", summary_only=True))
    rc = res["entityData"][0]["repsAndCerts"]
    assert rc["certifications"]["farResponses"][0]["answerCount"] == 1
    assert len(rc["certifications"]["financialAssistanceResponses"]) == 1
    assert rc["pdfLinks"] == {"farPDF": "https://sam.gov/far.pdf"}


# ---------------------------------------------------------------------------
# 7. Validation gaps: bracket ranges, reversed dates, bare operators, 400k cap
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["[abc,def]", "[,]", "[50000,1000]", "[$1,000,$50,000]", "[1,2,3]"])
def test_dollars_obligated_rejects_malformed_and_reversed_ranges(bad):
    asyncio.run(_call_expect_error_s3("search_contract_awards", "dollars_obligated", dollars_obligated=bad))


def test_reversed_bracket_date_ranges_and_subaward_dates_rejected():
    asyncio.run(
        _call_expect_error_s3(
            "search_contract_awards",
            "after end date",
            date_signed="[12/31/2026,01/01/2026]",
        )
    )
    asyncio.run(
        _call_expect_error_s3(
            "search_exclusions",
            "after end date",
            activation_date_range="[12/31/2026,01/01/2026]",
        )
    )
    asyncio.run(
        _call_expect_error_s3(
            "search_acquisition_subawards",
            "after to_date",
            from_date="2026-06-01",
            to_date="2026-01-01",
        )
    )
    asyncio.run(
        _call_expect_error_s3(
            "search_assistance_subawards",
            "after to_date",
            from_date="2026-06-01",
            to_date="2026-01-01",
        )
    )


@pytest.mark.parametrize("bad_naics", ["~", "!", "~~~", "!~!"])
def test_contract_awards_rejects_bare_operator_naics(bad_naics):
    asyncio.run(_call_expect_error_s3("search_contract_awards", "at least one", naics_code=bad_naics))


def test_contract_awards_guards_400k_ceiling():
    asyncio.run(
        _call_expect_error_s3(
            "search_contract_awards",
            "400,000",
            limit=100,
            offset=4000,
        )
    )
    asyncio.run(
        _call_expect_error_s3(
            "search_deleted_awards",
            "400,000",
            limit=100,
            offset=4000,
        )
    )


def test_whitespace_filters_omitted_and_deleted_awards_validates_control_chars(monkeypatch):
    calls: list[dict[str, Any]] = []
    _patch_get_seq(monkeypatch, [{"totalRecords": 0, "entityData": []}], calls)
    asyncio.run(_call_s3("search_entities", legal_business_name="   ", free_text="   "))
    assert "legalBusinessName" not in calls[0]["params"]
    assert "q" not in calls[0]["params"]

    asyncio.run(_call_expect_error_s3("search_deleted_awards", "control character", piid="ABC\n123"))
    asyncio.run(_call_expect_error_s3("search_deleted_awards", "null byte", awardee_name="ACME\x00CORP"))


# ---------------------------------------------------------------------------
# 8. _normalize_fh_response & list_tools() additionalProperties=False
# ---------------------------------------------------------------------------

def test_normalize_fh_response_handles_empty_dict():
    out = server._normalize_fh_response({})
    assert out["totalrecords"] == 0
    assert out["orglist"] == []
    assert "_note" in out


def test_list_tools_emits_additional_properties_false():
    tools = asyncio.run(mcp.list_tools())
    assert len(tools) == 20
    for t in tools:
        assert t.input_schema.get("additionalProperties") is False, (
            f"{t.name} missing additionalProperties: false in input_schema"
        )


# ---------------------------------------------------------------------------
# 9. Constants parity (ESB, NONE, A4 retired label)
# ---------------------------------------------------------------------------

def test_constants_parity_set_aside_and_sba_a4():
    assert "ESB" in constants.SET_ASIDE_CODES
    assert "NONE" in constants.SET_ASIDE_CODES
    assert "No longer Active" in constants.SBA_BUSINESS_TYPE_CODES["A4"]
