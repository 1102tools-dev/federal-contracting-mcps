# SPDX-License-Identifier: MIT
"""Regression tests for the 2026-12-14 silent-error audit fixes (1.0.22)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import federal_register_mcp.server as srv
from federal_register_mcp._response_cache import MINUTE, ResponseCache
from federal_register_mcp.constants import BASE_URL


def _payload(result):
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


async def _call(name: str, **kwargs):
    return await srv.mcp.call_tool(name, kwargs)


# ---------------------------------------------------------------------------
# #1: Short acronym matching in get_public_inspection
# ---------------------------------------------------------------------------

def test_pi_short_acronym_epa_does_not_match_department(monkeypatch):
    agencies = [
        {"id": 145, "parent_id": None, "slug": "environmental-protection-agency",
         "name": "Environmental Protection Agency", "short_name": "EPA"},
        {"id": 103, "parent_id": None, "slug": "defense-department",
         "name": "Defense Department", "short_name": "DOD"},
        {"id": 492, "parent_id": None, "slug": "transportation-department",
         "name": "Transportation Department", "short_name": "DOT"},
    ]
    pi = {
        "count": 3,
        "results": [
            {"document_number": "2026-00001", "title": "Clean Air Rule",
             "agencies": [{"id": 145, "parent_id": None, "slug": "environmental-protection-agency",
                           "name": "Environmental Protection Agency", "raw_name": "ENVIRONMENTAL PROTECTION AGENCY"}]},
            {"document_number": "2026-00002", "title": "Defense Acquisition",
             "agencies": [{"id": 103, "parent_id": None, "slug": "defense-department",
                           "name": "Defense Department", "raw_name": "DEPARTMENT OF DEFENSE"}]},
            {"document_number": "2026-00003", "title": "Highway Safety",
             "agencies": [{"id": 492, "parent_id": None, "slug": "transportation-department",
                           "name": "Transportation Department", "raw_name": "DEPARTMENT OF TRANSPORTATION"}]},
        ],
    }

    async def fake_get(url):
        return agencies if url.endswith("/agencies.json") else pi

    monkeypatch.setattr(srv, "_get", fake_get)
    data = _payload(asyncio.run(_call("get_public_inspection", agency_filter="EPA")))
    assert [d["document_number"] for d in data["documents"]] == ["2026-00001"]
    assert data["filters_applied"]["includes_sub_agencies"] is True
    assert "note" not in data


# ---------------------------------------------------------------------------
# #2: ToolError subclasses for 4xx / shape errors + HTTP 400 guidance
# ---------------------------------------------------------------------------

def test_format_error_includes_400_guidance():
    msg = srv._format_error(400, '{"errors": "bad param"}')
    assert msg.startswith("HTTP 400: Bad request.")
    assert "YYYY-MM-DD" in msg


def test_list_agencies_wrong_shape_raises_government_api_error(monkeypatch):
    async def fake_get(url):
        return {"unexpected": "dict"}

    monkeypatch.setattr(srv, "_get", fake_get)
    with pytest.raises(ToolError) as caught:
        asyncio.run(_call("list_agencies"))
    assert type(caught.value) is ToolError
    assert isinstance(caught.value.__cause__, srv.GovernmentApiError)
    assert "unreadable response" in str(caught.value)


# ---------------------------------------------------------------------------
# #4: Eastern date for open_comment_periods
# ---------------------------------------------------------------------------

def test_open_comment_periods_uses_eastern_date(monkeypatch):
    # 2026-12-15 02:00 UTC is still 2026-12-14 21:00 EST (America/New_York).
    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            base = datetime(2026, 12, 15, 2, 0, 0, tzinfo=timezone.utc)
            return base.astimezone(tz) if tz is not None else base

    monkeypatch.setattr(srv, "datetime", _FixedDatetime)
    seen_urls: list[str] = []

    async def fake_get(url):
        seen_urls.append(url)
        return {"count": 0, "results": []}

    monkeypatch.setattr(srv, "_get", fake_get)
    data = _payload(asyncio.run(_call("open_comment_periods", agencies=["defense-department"])))
    assert data["as_of"] == "2026-12-14"
    assert any("2026-12-14" in u for u in seen_urls)


# ---------------------------------------------------------------------------
# #5: Warning note when includes_sub_agencies falls back to False
# ---------------------------------------------------------------------------

def test_pi_includes_warning_note_when_sub_agency_lookup_fails(monkeypatch):
    pi = {
        "count": 1,
        "results": [
            {"document_number": "2026-11111", "title": "Notice",
             "agencies": [{"slug": "defense-department", "name": "Defense Department", "raw_name": "DOD"}]},
        ],
    }

    async def fake_get(url):
        if url.endswith("/agencies.json"):
            raise srv._unavailable("error 503")
        return pi

    monkeypatch.setattr(srv, "_get", fake_get)
    data = _payload(asyncio.run(_call("get_public_inspection", agency_filter="defense")))
    assert data["filters_applied"]["includes_sub_agencies"] is False
    assert "note" in data and "sub-agency" in data["note"].lower()


# ---------------------------------------------------------------------------
# #7: Container type enforcement & _data_version() transient error preservation
# ---------------------------------------------------------------------------

def test_ensure_json_container_enforces_expected_type_by_url():
    agencies_url = f"{BASE_URL}/agencies.json"
    docs_url = f"{BASE_URL}/documents.json?per_page=1"
    pi_url = f"{BASE_URL}/public-inspection-documents/current.json"

    assert srv._ensure_json_container([], url=agencies_url) == []
    with pytest.raises(srv.GovernmentApiError):
        srv._ensure_json_container({"wrong": True}, url=agencies_url)

    assert srv._ensure_json_container({"results": []}, url=docs_url) == {"results": []}
    with pytest.raises(srv.GovernmentApiError):
        srv._ensure_json_container([], url=docs_url)

    with pytest.raises(srv.GovernmentApiError):
        srv._ensure_json_container([], url=pi_url)


def test_data_version_preserves_prior_version_on_transient_error(monkeypatch):
    now = [100_000.0]
    monkeypatch.setattr(srv.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(srv, "_cache", ResponseCache(enabled=True, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024))
    monkeypatch.setattr(srv, "_version", ("2026-12-14", now[0] - 20 * MINUTE))
    monkeypatch.setattr(srv, "_version_lock", None)

    async def boom(url):
        raise httpx.ReadTimeout("transient")

    monkeypatch.setattr(srv, "_fetch", boom)
    v = asyncio.run(srv._data_version())
    assert v == "2026-12-14"
    # Scheduled to retry after ~1 minute (read_at set to now - 14m)
    assert srv._version[0] == "2026-12-14"
    assert srv._version[1] == pytest.approx(now[0] - 14 * MINUTE)


# ---------------------------------------------------------------------------
# #8: Null JSON fields & get_documents_batch bare-dict guard
# ---------------------------------------------------------------------------

def test_null_json_fields_normalized_without_crash(monkeypatch):
    async def fake_get(url):
        return {"count": None, "results": None}

    monkeypatch.setattr(srv, "_get", fake_get)

    search_data = _payload(asyncio.run(_call("search_documents", term="acquisition", per_page=1)))
    assert search_data["results"] == []

    pi_data = _payload(asyncio.run(_call("get_public_inspection")))
    assert pi_data["total_pi_documents"] == 0
    assert pi_data["documents"] == []

    ocp_data = _payload(asyncio.run(_call("open_comment_periods", agencies=["defense-department"])))
    assert ocp_data["total_open"] == 0
    assert ocp_data["documents"] == []

    far_data = _payload(asyncio.run(_call("far_case_history", docket_id="FAR Case 2026-001")))
    assert far_data["docket_matches"] == 0
    assert far_data["term_matches"] == 0
    assert far_data["documents"] == []


def test_get_documents_batch_does_not_wrap_non_document_dict(monkeypatch):
    async def fake_get(url):
        return {"count": 0, "errors": {"not_found": ["9999-99999"]}}

    monkeypatch.setattr(srv, "_get", fake_get)
    data = _payload(asyncio.run(_call("get_documents_batch", document_numbers=["9999-99999"])))
    assert data["count"] == 0
    assert data["results"] == []
    assert data["errors"] == {"not_found": ["9999-99999"]}


def test_get_documents_batch_wraps_bare_document_dict(monkeypatch):
    async def fake_get(url):
        return {"document_number": "2026-04913", "title": "Single Rule"}

    monkeypatch.setattr(srv, "_get", fake_get)
    data = _payload(asyncio.run(_call("get_documents_batch", document_numbers=["2026-04913"])))
    assert data["count"] == 1
    assert [d["document_number"] for d in data["results"]] == ["2026-04913"]


# ---------------------------------------------------------------------------
# #9: Input normalization & bounds
# ---------------------------------------------------------------------------

def test_doc_number_normalized_uppercase(monkeypatch):
    seen: list[str] = []

    async def fake_get(url):
        seen.append(url)
        return {"document_number": "C1-2026-01234"}

    monkeypatch.setattr(srv, "_get", fake_get)
    asyncio.run(_call("get_document", document_number="  c1-2026-01234  "))
    assert seen[0].endswith("/documents/C1-2026-01234.json")
    assert srv._validate_doc_number("e9-12940") == "E9-12940"


def test_agencies_list_items_are_stripped(monkeypatch):
    seen: list[str] = []

    async def fake_get(url):
        seen.append(url)
        return {"count": 0, "results": []}

    monkeypatch.setattr(srv, "_get", fake_get)
    asyncio.run(_call("search_documents", agencies=["  defense-department  "]))
    assert "conditions%5Bagencies%5D%5B%5D=defense-department" in seen[0]


def test_validate_cfr_bounds_and_order():
    assert srv._validate_cfr(48, "1-50") == ("48", "1-50")
    assert srv._validate_cfr(48, "52-52") == ("48", "52-52")
    with pytest.raises(ValueError, match="positive"):
        srv._validate_cfr(48, "0")
    with pytest.raises(ValueError, match="positive"):
        srv._validate_cfr(48, "0-50")
    with pytest.raises(ValueError, match="greater than end"):
        srv._validate_cfr(48, "50-1")


def test_far_council_page_bounds_enforced_before_scanning(monkeypatch):
    seen: list[str] = []

    async def fake_get(url):
        seen.append(url)
        return {"count": 0, "results": []}

    monkeypatch.setattr(srv, "_get", fake_get)
    with pytest.raises(ToolError, match="FAR Council scan cap"):
        asyncio.run(_call("search_documents", far_council=True, per_page=100, page=6))
    assert seen == []
