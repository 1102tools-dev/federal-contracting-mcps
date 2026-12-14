"""Regression tests for Regulations.gov audit fixes (REG-1, REG-3, REG-4, REG-5, REG-7)."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from regulationsgov_mcp import server
from regulationsgov_mcp._pacing import government_limited_message, government_unavailable_message
from regulationsgov_mcp._response_cache import ResponseCache
from regulationsgov_mcp.http import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_reg1_systemic_lookup_error_recognizes_government_messages_and_subclasses():
    assert server._is_systemic_lookup_error(
        ToolError(government_limited_message("Regulations.gov"))
    ) is True
    assert server._is_systemic_lookup_error(
        ToolError(government_unavailable_message("Regulations.gov", "error 503"))
    ) is True
    assert server._is_systemic_lookup_error(server.RateLimitError("limited")) is True
    assert server._is_systemic_lookup_error(server.GovernmentApiError("down")) is True
    assert server._is_systemic_lookup_error(server.UserInputError("bad id")) is False


def test_reg1_add_organizations_short_circuits_on_actual_429_message(monkeypatch):
    calls = 0

    async def fake_get(path: str, params=None):
        nonlocal calls
        calls += 1
        raise server.RateLimitError(government_limited_message("Regulations.gov"))

    monkeypatch.setattr(server, "_get", fake_get)
    response = {
        "data": [{"id": f"FAR-2026-0001-000{i}", "attributes": {}} for i in range(1, 6)]
    }
    asyncio.run(server._add_organizations(response))
    assert calls == 1
    assert response["organization_lookup"]["lookups_failed"] == 5
    assert all(r["attributes"].get("organizationLookupFailed") is True for r in response["data"])


def test_reg3_html_to_text_no_redos_on_unclosed_li_and_preserves_breaks():
    payload = "<li" + (" " * 10000)
    t0 = time.monotonic()
    out = server._html_to_text(payload)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2, f"_html_to_text took {elapsed:.3f}s (ReDoS regression)"
    assert isinstance(out, str)

    html_sample = '<p>First</p><br/><li class="x">Item 1</li><div>Second</div>'
    plain = server._html_to_text(html_sample)
    assert "First" in plain and "Item 1" in plain and "Second" in plain
    assert "\n" in plain
    assert "<" not in plain


def test_reg4_add_organizations_enforces_wall_clock_budget(monkeypatch):
    clock = [100.0]
    calls = 0

    async def fake_get(path: str, params=None):
        nonlocal calls
        calls += 1
        clock[0] += 12.0  # 3 calls = 36s > 30s budget
        return {"data": {"attributes": {"organization": f"Org {calls}"}}}

    monkeypatch.setattr(server.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(server, "_ORG_LOOKUP_BUDGET_SECONDS", 30.0)
    monkeypatch.setattr(server, "_get", fake_get)

    response = {
        "data": [{"id": f"FAR-2026-0001-000{i}", "attributes": {}} for i in range(1, 7)]
    }
    asyncio.run(server._add_organizations(response))
    assert calls == 3
    assert response["organization_lookup"]["rows_with_organization"] == 3
    assert response["organization_lookup"]["lookups_failed"] == 3


def test_reg5_origin_entrypoint_uses_suppress_noisy_loggers_and_hourly_cap_guard(monkeypatch):
    origin_src = (REPO_ROOT / "deploy/origin/regulations_key.py").read_text()
    assert "logging.disable" not in origin_src
    assert "_suppress_noisy_loggers()" in origin_src
    assert 'log_level="warning"' in origin_src

    # Guard against HOURLY_UPSTREAM_CAP <= 0 (must not raise IndexError).
    monkeypatch.setattr(server, "HOURLY_UPSTREAM_CAP", 0)
    monkeypatch.setattr(server, "_upstream_starts", server.collections.deque())
    server._reserve_hourly_upstream()  # first call allowed (cap clamped to 1)
    assert len(server._upstream_starts) == 1
    with pytest.raises(server.RateLimitError):
        server._reserve_hourly_upstream()  # second call rejected cleanly, no IndexError


def test_reg7_http_propagates_provider_retry_after_header_on_429(monkeypatch):
    monkeypatch.setenv("REGULATIONS_GOV_API_KEY", "test-key-1234567890")
    monkeypatch.setenv("FEDERAL_API_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setattr(server, "_cache", ResponseCache(enabled=False, max_bytes=1024, max_entry_bytes=1024))

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "120"}, text="OVER_RATE_LIMIT")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_client", client)
    try:
        with TestClient(create_app()) as tc:
            resp = tc.post(
                "/mcp",
                headers={"host": "localhost:8080", "accept": "application/json, text/event-stream"},
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_docket_detail", "arguments": {"docket_id": "FAR-2023-0008"}},
                },
            )
            assert resp.status_code == 200
            assert resp.headers.get("x-1102tools-provider-retry-after") == "120"
            body = resp.json()
            assert body["result"]["isError"] is True
    finally:
        asyncio.run(client.aclose())
        server._client = None
