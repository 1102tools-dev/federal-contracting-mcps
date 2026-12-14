"""Regression tests for Federal Register audit fixes (FR-1, FR-3, FR-5, FR-7)."""
from __future__ import annotations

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
