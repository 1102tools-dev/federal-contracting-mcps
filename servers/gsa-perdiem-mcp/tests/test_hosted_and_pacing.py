from __future__ import annotations

# SPDX-License-Identifier: MIT
"""Data-status and credential-readiness contract for GSA Per Diem."""


import asyncio

import pytest

from gsa_perdiem_mcp.server import mcp


def _payload(result):
    return result.structured_content if hasattr(result, "structured_content") else result[1]


def _status(monkeypatch, key=None, hosted=None):
    if key is None:
        monkeypatch.delenv("PERDIEM_API_KEY", raising=False)
    else:
        monkeypatch.setenv("PERDIEM_API_KEY", key)
    if hosted is None:
        monkeypatch.delenv("PERDIEM_HOSTED", raising=False)
    else:
        monkeypatch.setenv("PERDIEM_HOSTED", hosted)
    return _payload(asyncio.run(mcp.call_tool("get_data_status", {})))


@pytest.mark.parametrize("value", [None, "", "   \t"])
def test_local_without_key_reports_key_missing_and_setup(monkeypatch, value):
    payload = _status(monkeypatch, key=value)
    assert payload["live_lookup_access"] == "key_missing"
    assert payload["credential_env"] == "PERDIEM_API_KEY"
    assert payload["setup_url"] == "https://api.data.gov/signup/"
    assert "work without a key" in payload["access_note"]
    assert "DEMO_KEY" not in repr(payload)


def test_local_with_key_reports_configured_unverified_without_value(monkeypatch):
    secret = "perdiem-secret-value"
    payload = _status(monkeypatch, key=secret)
    assert payload["live_lookup_access"] == "configured_unverified"
    assert payload["validation"] == "presence_only"
    assert "access_note" not in payload
    assert secret not in repr(payload)


def test_hosted_status_has_no_key_language(monkeypatch):
    secret = "publisher-secret-value"
    payload = _status(monkeypatch, key=secret, hosted="1")
    assert payload["live_lookup_access"] == "hosted_publisher_key"
    text = repr(payload)
    assert "DEMO_KEY" not in text
    assert "PERDIEM_API_KEY" not in text
    assert secret not in text


def test_hosted_without_key_fails_closed(monkeypatch):
    import gsa_perdiem_mcp.server as srv
    from gsa_perdiem_mcp import http as srv_http
    from mcp.server.mcpserver.exceptions import ToolError

    payload = _status(monkeypatch, key=None, hosted="1")
    assert payload["live_lookup_access"] == "hosted_key_missing"
    assert "access_note" not in payload
    with pytest.raises(ToolError, match="server-side problem"):
        srv._get_api_key()
    with pytest.raises(SystemExit, match="PERDIEM_API_KEY is required"):
        srv_http.require_hosted_credential()


def test_status_reports_bundled_years_and_sources(monkeypatch):
    payload = _status(monkeypatch, hosted="1")
    years = payload["bundled_fiscal_years"]
    assert years == sorted(years)
    assert 2027 in years and 2021 in years
    src = payload["bundled_sources"]["2027"]
    assert src["zip_file"].startswith("https://www.gsa.gov/")
    assert len(src["zip_file_sha256"]) == 64
    # GSA names breakdown files for their first year; the label says what they cover.
    assert src["mie_file_covers"] == "FY2025-present"
    assert payload["bundled_sources"]["2023"]["mie_file_covers"] == "FY2022-FY2024"
    assert set(payload["live_api_tools"]) == {
        "lookup_city_perdiem", "estimate_travel_cost", "compare_locations"}


# ===========================================================================
# Consolidated from test_directory_contract.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Directory-listing rules: annotations, no model instructions, no key language."""


import asyncio
import re

from gsa_perdiem_mcp.server import mcp


def _tools():
    return asyncio.run(mcp.list_tools())


def test_every_tool_declares_all_hints():
    tools = _tools()
    assert len(tools) == 7
    for t in tools:
        a = t.annotations
        assert a.title, t.name
        assert a.read_only_hint is True, t.name
        assert a.destructive_hint is False, t.name
        assert a.open_world_hint is not None, t.name
    closed = {t.name for t in tools if t.annotations.open_world_hint is False}
    assert closed == {"get_data_status"}


def test_server_sends_no_instructions():
    assert not mcp.instructions


def test_descriptions_have_no_key_language_or_model_directives():
    for t in _tools():
        text = t.description or ""
        assert "DEMO_KEY" not in text, t.name
        assert not re.search(r"\b(you must|always call|before (the first|any)|call get_)", text, re.I), t.name


# ===========================================================================
# Consolidated from test_hosted_throughput.py
# ===========================================================================

"""Registered-key spacing, the hourly upstream cap, and the opt-in response cache."""
import asyncio

import httpx
import pytest

from gsa_perdiem_mcp import server
from mcp.server.mcpserver.exceptions import ToolError


def test_registered_key_bursts():
    assert server._pacer("registered-key").default_interval == server.REGISTERED_KEY_INTERVAL == 0.6


def test_hourly_cap_stops_before_the_provider_limit(monkeypatch):
    monkeypatch.delenv("PERDIEM_HOSTED", raising=False)
    monkeypatch.setattr(server, "HOURLY_UPSTREAM_CAP", 3)
    monkeypatch.setattr(server, "_upstream_starts", server.collections.deque())
    for _ in range(3):
        server._reserve_hourly_upstream()
    with pytest.raises(ToolError) as exc:
        server._reserve_hourly_upstream()
    assert str(exc.value) == (
        "This GSA Per Diem install has used its hourly budget of 3 government "
        "calls. Try again in about 60 minutes."
    )


def test_hourly_cap_hosted_wording(monkeypatch):
    monkeypatch.setenv("PERDIEM_HOSTED", "1")
    monkeypatch.setattr(server, "HOURLY_UPSTREAM_CAP", 2)
    monkeypatch.setattr(server, "_upstream_starts", server.collections.deque())
    for _ in range(2):
        server._reserve_hourly_upstream()
    with pytest.raises(ToolError) as exc:
        server._reserve_hourly_upstream()
    assert str(exc.value) == (
        "The hosted GSA Per Diem server has used its shared hourly budget of 2 calls. "
        "Try again in about 60 minutes. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted"
    )


def test_cache_is_off_unless_the_deployment_opts_in(monkeypatch):
    monkeypatch.setattr(server, "RESPONSE_CACHE_SECONDS", 0)
    server._cache_put("k", {"v": 1})
    assert server._cache_get("k") is None


def test_cache_serves_copies_and_expires(monkeypatch):
    monkeypatch.setattr(server, "RESPONSE_CACHE_SECONDS", 60)
    monkeypatch.setattr(server, "_response_cache", {})
    server._cache_put("k", {"v": [1]})
    first = server._cache_get("k")
    first["v"].append(2)
    assert server._cache_get("k") == {"v": [1]}
    clock = server.time.monotonic() + 61
    monkeypatch.setattr(server.time, "monotonic", lambda: clock)
    assert server._cache_get("k") is None


def test_cached_response_skips_the_upstream_call(monkeypatch, tmp_path):
    monkeypatch.setenv("PERDIEM_API_KEY", "registered-key")
    monkeypatch.setenv("FEDERAL_API_PACING_DIR", str(tmp_path))
    monkeypatch.setattr(server, "RESPONSE_CACHE_SECONDS", 60)
    monkeypatch.setattr(server, "_response_cache", {})
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"data": []})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_get_client", lambda: client)
    monkeypatch.setattr(server, "_upstream_starts", server.collections.deque())
    first = asyncio.run(server._get("rates/zip/22201/year/2027"))
    second = asyncio.run(server._get("rates/zip/22201/year/2027"))
    assert first == second and len(calls) == 1
    assert "registered-key" not in repr(server._response_cache)


# ===========================================================================
# Consolidated from test_pacing.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Offline regression tests for opt-in credentialed-request pacing."""


import asyncio
import time

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import gsa_perdiem_mcp.server as srv


class _Response:
    status_code = 200
    text = ""
    headers = {"content-type": "application/json"}

    def json(self) -> dict:
        return {"rates": []}


class _Client:
    def __init__(self) -> None:
        self.starts: list[float] = []
        self.ends: list[float] = []

    async def get(self, _url: str, headers=None) -> _Response:
        self.starts.append(time.monotonic())
        await asyncio.sleep(0.005)
        self.ends.append(time.monotonic())
        return _Response()


@pytest.fixture(autouse=True)
def _reset_pacing(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.delenv("PERDIEM_API_KEY", raising=False)
    monkeypatch.setenv("FEDERAL_API_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("FEDERAL_API_PACING_DIR", str(tmp_path))


@pytest.mark.asyncio
async def test_real_key_requests_wait_after_prior_completion(monkeypatch: pytest.MonkeyPatch):
    client = _Client()
    monkeypatch.setenv("PERDIEM_API_KEY", "test-api-data-gov-key")
    monkeypatch.setenv("FEDERAL_API_MIN_INTERVAL_SECONDS", "0.03")
    monkeypatch.setattr(srv, "_get_client", lambda: client)

    await asyncio.gather(srv._get("rates/a"), srv._get("rates/b"))

    assert len(client.starts) == len(client.ends) == 2
    assert client.starts[1] - client.ends[0] >= 0.025


@pytest.mark.asyncio
async def test_missing_key_fails_before_any_request(monkeypatch: pytest.MonkeyPatch):
    client = _Client()
    monkeypatch.setattr(srv, "_get_client", lambda: client)

    with pytest.raises(ToolError, match="PERDIEM_API_KEY"):
        await srv._get("rates/a")

    assert client.starts == []


@pytest.mark.asyncio
async def test_invalid_interval_stops_before_network(monkeypatch: pytest.MonkeyPatch):
    client = _Client()
    monkeypatch.setenv("PERDIEM_API_KEY", "test-api-data-gov-key")
    monkeypatch.setenv("FEDERAL_API_MIN_INTERVAL_SECONDS", "nan")
    monkeypatch.setattr(srv, "_get_client", lambda: client)

    with pytest.raises(ToolError, match="finite, non-negative"):
        await srv._get("rates/a")
    assert client.starts == []
