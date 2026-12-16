"""Federal Register MCP: silent-error and hardening audit regressions."""
from __future__ import annotations

# ===========================================================================
# Section: test_audit_20261214.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Regression tests for the 2026-12-14 silent-error audit fixes (1.0.22)."""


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


# ===========================================================================
# Section: test_audit_fixes_20261214.py
# ===========================================================================

"""Regression tests for Federal Register audit fixes (FR-1, FR-3, FR-5, FR-7)."""

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from federal_register_mcp import http as fr_http
from federal_register_mcp import server
from federal_register_mcp._response_cache import ResponseCache
from federal_register_mcp._throughput import FederalRegisterPacer
from federal_register_mcp.constants import BASE_URL

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_fr1_tzdata_declared_in_pyproject_and_dockerfiles():
    pyproject = (REPO_ROOT / "servers/federal-register-mcp/pyproject.toml").read_text()
    assert '"tzdata' in pyproject

    pkg_dockerfile = (REPO_ROOT / "servers/federal-register-mcp/Dockerfile").read_text()
    assert "tzdata" in pkg_dockerfile

    deploy_dockerfile = (REPO_ROOT / "deploy/federal-register/Dockerfile").read_text()
    assert "tzdata" in deploy_dockerfile


def test_fr1_eastern_fallback_handles_est_and_edt(monkeypatch):
    # Winter (EST = UTC-5): 2026-12-15 03:30 UTC -> 2026-12-14 22:30 EST
    winter = server._eastern_fallback(datetime(2026, 12, 15, 3, 30, tzinfo=timezone.utc))
    assert winter.date().isoformat() == "2026-12-14"
    # Summer (EDT = UTC-4): 2026-07-15 03:30 UTC -> 2026-07-14 23:30 EDT
    summer = server._eastern_fallback(datetime(2026, 7, 15, 3, 30, tzinfo=timezone.utc))
    assert summer.date().isoformat() == "2026-07-14"
    # Just after EDT midnight: 2026-07-15 04:05 UTC -> 2026-07-15 00:05 EDT
    summer_after = server._eastern_fallback(datetime(2026, 7, 15, 4, 5, tzinfo=timezone.utc))
    assert summer_after.date().isoformat() == "2026-07-15"

    # _eastern_today() succeeds even when _EASTERN_TZ is None (no tzdata available).
    monkeypatch.setattr(server, "_EASTERN_TZ", None)
    today = server._eastern_today()
    assert len(today) == 10 and today[4] == "-" and today[7] == "-"


def test_fr3_only_search_and_facet_urls_use_data_version():
    assert server._uses_data_version(f"{BASE_URL}/documents/2026-03065.json") is False
    assert server._uses_data_version(f"{BASE_URL}/documents/2026-03065,2026-03066.json") is False
    assert server._uses_data_version(f"{BASE_URL}/agencies.json") is False
    assert server._uses_data_version(f"{BASE_URL}/public-inspection-documents/current.json") is False
    assert server._uses_data_version(f"{BASE_URL}/documents.json?conditions[term]=far") is True
    assert server._uses_data_version(f"{BASE_URL}/documents/facets/agency?conditions[term]=far") is True


def test_fr3_immutable_reads_skip_version_lock_and_survive_daily_rollover(monkeypatch, tmp_path):
    now = [1_000_000.0]
    pacer = FederalRegisterPacer(
        environment={"FEDERAL_API_MIN_INTERVAL_SECONDS": "0"},
        pacing_dir=tmp_path,
        clock=lambda: now[0],
    )
    monkeypatch.setattr(server, "_pacer", pacer)
    monkeypatch.setattr(
        server,
        "_cache",
        ResponseCache(enabled=True, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024, clock=lambda: now[0]),
    )
    monkeypatch.setattr(server.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(server, "_version", ("2026-10-09", now[0] - 3600))
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if request.url.path.endswith("/agencies.json"):
            return httpx.Response(200, json=[{"id": 1, "name": "DoD", "slug": "defense-department"}])
        if request.url.path.endswith("/documents.json") and request.url.params.get("per_page") == "1":
            return httpx.Response(200, json={"count": 1, "results": [{"publication_date": "2026-10-10"}]})
        return httpx.Response(
            200,
            json={"document_number": "2026-03065", "title": "FAR Rule", "type": "Rule"},
        )

    async def run():
        lock = asyncio.Lock()
        await lock.acquire()  # Simulate an in-flight version refresh holding _version_lock.
        monkeypatch.setattr(server, "_version_lock", lock)
        server._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            # Immutable reads must NOT stall behind _version_lock or fetch _NEWEST.
            doc1 = await asyncio.wait_for(server.get_document("2026-03065"), timeout=1.0)
            agencies1 = await asyncio.wait_for(server.list_agencies(query="DoD"), timeout=1.0)
            # Even if version rolls over, immutable reads stay cached (no refetch).
            server._version = ("2026-10-10", now[0])
            doc2 = await asyncio.wait_for(server.get_document("2026-03065"), timeout=1.0)
            agencies2 = await asyncio.wait_for(server.list_agencies(query="DoD"), timeout=1.0)
            assert doc1 == doc2
            assert agencies1 == agencies2
            assert len(requests) == 2  # only doc + agencies, never _NEWEST
            # Also verify _data_version does not stall when _version_lock is held and previous version exists.
            server._version = ("2026-10-09", now[0] - 3600)
            ver = await asyncio.wait_for(server._data_version(), timeout=1.0)
            assert ver == "2026-10-09"
        finally:
            lock.release()
            await server._client.aclose()
            server._client = None

    asyncio.run(run())


def test_fr5_suppress_noisy_loggers_without_global_disable():
    http_src = (REPO_ROOT / "servers/federal-register-mcp/src/federal_register_mcp/http.py").read_text()
    assert "logging.disable" not in http_src
    assert 'log_level="warning"' in http_src

    fr_http._suppress_noisy_loggers()
    assert logging.root.manager.disable < logging.CRITICAL
    for name in ("mcp", "httpx", "httpcore", "uvicorn.access"):
        logger = logging.getLogger(name)
        assert logger.level == logging.CRITICAL
        assert logger.propagate is False


def test_fr7_pacer_runtime_error_wrapped_in_tool_error(monkeypatch, tmp_path):
    # Corrupt pacing state file so FederalRegisterPacer raises bare RuntimeError.
    pacer = FederalRegisterPacer(
        environment={"FEDERAL_API_MIN_INTERVAL_SECONDS": "0.6"},
        pacing_dir=tmp_path,
    )
    state_file = tmp_path / f"{pacer._identity()}.json"
    state_file.write_text("{corrupt json", encoding="utf-8")
    monkeypatch.setattr(server, "_pacer", pacer)
    monkeypatch.setattr(server, "_cache", ResponseCache(enabled=False, max_bytes=1024, max_entry_bytes=1024))

    async def run():
        with pytest.raises(ToolError, match="pacing state is unreadable"):
            await server._get(f"{BASE_URL}/documents/2026-03065.json")

    asyncio.run(run())
