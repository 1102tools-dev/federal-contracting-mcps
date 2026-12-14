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

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from sam_gov_mcp import constants, server
from sam_gov_mcp.server import mcp


async def _call(name: str, **kwargs: Any) -> dict[str, Any]:
    res = await mcp.call_tool(name, kwargs)
    if hasattr(res, "structured_content") and res.structured_content is not None:
        return res.structured_content
    if isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], dict):
        return res[1]
    return res


async def _call_expect_error(name: str, match: str, **kwargs: Any) -> None:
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

    res = asyncio.run(_call("vendor_responsibility_check", uei="ABCD1234EFGH"))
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

    res = asyncio.run(_call("vendor_responsibility_check", uei="ABCD1234EFGH"))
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

    res = asyncio.run(_call("vendor_responsibility_check", uei="ABCD1234EFGH"))
    assert "EXCLUSION_RESULTS_TRUNCATED" in res["flags"]
    assert res["exclusion"]["totalRecords"] == 120
    assert res["exclusion"]["returnedRecords"] == 1
    assert "_note" in res["exclusion"]


def test_vendor_check_never_false_clears_on_missing_or_empty_exclusion_shape(monkeypatch):
    # Case A: unrecognized empty dict (no totalRecords / no excludedEntity)
    calls: list[dict[str, Any]] = []
    entity_resp = {"totalRecords": 0, "entityData": []}
    _patch_get_seq(monkeypatch, [entity_resp, {}], calls)
    res_a = asyncio.run(_call("vendor_responsibility_check", uei="ABCD1234EFGH"))
    assert "EXCLUSION_SHAPE_UNEXPECTED" in res_a["flags"]
    assert res_a["exclusion"].get("status") != "NO_EXCLUSIONS_ON_RECORD"

    # Case B: totalRecords > 0 but excludedEntity missing/empty
    calls.clear()
    _patch_get_seq(monkeypatch, [entity_resp, {"totalRecords": 3, "excludedEntity": []}], calls)
    res_b = asyncio.run(_call("vendor_responsibility_check", uei="ABCD1234EFGH"))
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
        _call(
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
        _call(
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
        _call(
            "search_opportunities",
            posted_from="01/01/2026",
            posted_to="02/01/2026",
            zip_code=6511,
        )
    )
    asyncio.run(
        _call(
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
        _call_expect_error(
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
    asyncio.run(_call("lookup_entity_by_cage", cage_code="1A2B3", include_sections=["assertions"]))
    asyncio.run(_call("search_entities", state_code="VA", include_sections=["assertions"]))
    assert calls[0]["params"]["includeSections"] == "entityRegistration,assertions"
    assert calls[1]["params"]["includeSections"] == "entityRegistration,assertions"

    # Empty list and invalid section name rejected
    asyncio.run(_call_expect_error("lookup_entity_by_cage", "cannot be empty", cage_code="1A2B3", include_sections=[]))
    asyncio.run(_call_expect_error("search_entities", "cannot be empty", state_code="VA", include_sections=[]))
    asyncio.run(_call_expect_error("lookup_entity_by_cage", "invalid section", cage_code="1A2B3", include_sections=["core_data"]))
    asyncio.run(_call_expect_error("search_entities", "invalid section", state_code="VA", include_sections=["bogus"]))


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
    r1 = asyncio.run(_call("get_entity_reps_and_certs", uei="ABCD1234EFGH"))
    r2 = asyncio.run(_call("get_entity_integrity_info", uei="ABCD1234EFGH"))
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
    res = asyncio.run(_call("get_entity_reps_and_certs", uei="ABCD1234EFGH", summary_only=True))
    rc = res["entityData"][0]["repsAndCerts"]
    assert rc["certifications"]["farResponses"][0]["answerCount"] == 1
    assert len(rc["certifications"]["financialAssistanceResponses"]) == 1
    assert rc["pdfLinks"] == {"farPDF": "https://sam.gov/far.pdf"}


# ---------------------------------------------------------------------------
# 7. Validation gaps: bracket ranges, reversed dates, bare operators, 400k cap
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["[abc,def]", "[,]", "[50000,1000]", "[$1,000,$50,000]", "[1,2,3]"])
def test_dollars_obligated_rejects_malformed_and_reversed_ranges(bad):
    asyncio.run(_call_expect_error("search_contract_awards", "dollars_obligated", dollars_obligated=bad))


def test_reversed_bracket_date_ranges_and_subaward_dates_rejected():
    asyncio.run(
        _call_expect_error(
            "search_contract_awards",
            "after end date",
            date_signed="[12/31/2026,01/01/2026]",
        )
    )
    asyncio.run(
        _call_expect_error(
            "search_exclusions",
            "after end date",
            activation_date_range="[12/31/2026,01/01/2026]",
        )
    )
    asyncio.run(
        _call_expect_error(
            "search_acquisition_subawards",
            "after to_date",
            from_date="2026-06-01",
            to_date="2026-01-01",
        )
    )
    asyncio.run(
        _call_expect_error(
            "search_assistance_subawards",
            "after to_date",
            from_date="2026-06-01",
            to_date="2026-01-01",
        )
    )


@pytest.mark.parametrize("bad_naics", ["~", "!", "~~~", "!~!"])
def test_contract_awards_rejects_bare_operator_naics(bad_naics):
    asyncio.run(_call_expect_error("search_contract_awards", "at least one", naics_code=bad_naics))


def test_contract_awards_guards_400k_ceiling():
    asyncio.run(
        _call_expect_error(
            "search_contract_awards",
            "400,000",
            limit=100,
            offset=4000,
        )
    )
    asyncio.run(
        _call_expect_error(
            "search_deleted_awards",
            "400,000",
            limit=100,
            offset=4000,
        )
    )


def test_whitespace_filters_omitted_and_deleted_awards_validates_control_chars(monkeypatch):
    calls: list[dict[str, Any]] = []
    _patch_get_seq(monkeypatch, [{"totalRecords": 0, "entityData": []}], calls)
    asyncio.run(_call("search_entities", legal_business_name="   ", free_text="   "))
    assert "legalBusinessName" not in calls[0]["params"]
    assert "q" not in calls[0]["params"]

    asyncio.run(_call_expect_error("search_deleted_awards", "control character", piid="ABC\n123"))
    asyncio.run(_call_expect_error("search_deleted_awards", "null byte", awardee_name="ACME\x00CORP"))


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
