"""Regulations.gov MCP hosted directory, compact output, pacing, and budget contracts."""
from __future__ import annotations

# ===========================================================================
# Consolidated from test_hosted_directory.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Hosted-mode behavior, result size, cache bounds, and directory-listing rules."""


import asyncio
import json
import re

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import regulationsgov_mcp.server as srv
from regulationsgov_mcp import http as srv_http


def _mode(monkeypatch, key=None, hosted=None):
    if key is None:
        monkeypatch.delenv("REGULATIONS_GOV_API_KEY", raising=False)
    else:
        monkeypatch.setenv("REGULATIONS_GOV_API_KEY", key)
    if hosted is None:
        monkeypatch.delenv("REGULATIONS_HOSTED", raising=False)
    else:
        monkeypatch.setenv("REGULATIONS_HOSTED", hosted)


def _fake_get(monkeypatch, payload, calls=None):
    async def fake(path, params=None):
        if calls is not None:
            calls.append((path, dict(params or {})))
        return json.loads(json.dumps(payload))

    monkeypatch.setattr(srv, "_get", fake)


def _listing(n=3, agencies=300):
    return {
        "data": [
            {"id": f"FAR-2026-0001-{i:04d}", "type": "documents",
             "links": {"self": f"https://api.regulations.gov/v4/documents/FAR-2026-0001-{i:04d}"},
             "attributes": {"agencyId": "FAR", "title": f"Doc {i}", "highlightedContent": "",
                            "docketId": None, "subtype": None, "postedDate": "2026-09-01T04:00:00Z",
                            "withdrawn": False}}
            for i in range(n)
        ],
        "meta": {
            "totalElements": n, "pageNumber": 1, "pageSize": 25,
            "aggregations": {
                "agencyId": [{"value": f"A{i:03d}", "docCount": 1000 - i} for i in range(agencies)],
                "documentType": [{"label": "Rule", "docCount": 2}, {"label": "Notice", "docCount": 1}],
                "postedDate": [],
            },
        },
        "links": {"self": "https://api.regulations.gov/v4/documents"},
    }


# ---------------------------------------------------------------------------
# Hosted mode
# ---------------------------------------------------------------------------

def test_hosted_status_has_no_key_setup_language(monkeypatch):
    _mode(monkeypatch, key="publisher-secret", hosted="1")
    status = srv.get_access_status()
    assert status["status"] == "hosted_publisher_key"
    text = json.dumps(status)
    for word in ("DEMO_KEY", "REGULATIONS_GOV_API_KEY", "setup_url", "restart_required", "publisher-secret"):
        assert word not in text


def test_hosted_without_key_fails_closed(monkeypatch):
    _mode(monkeypatch, key=None, hosted="1")
    assert srv.get_access_status()["status"] == "hosted_key_missing"
    with pytest.raises(ToolError, match="server-side problem"):
        srv._get_api_key()


def test_hosted_entrypoint_refuses_to_start_without_key(monkeypatch):
    _mode(monkeypatch, key=None, hosted="1")
    with pytest.raises(SystemExit, match="REGULATIONS_GOV_API_KEY is required"):
        srv_http.require_hosted_credential()
    _mode(monkeypatch, key="k", hosted="1")
    srv_http.require_hosted_credential()


def test_results_never_carry_an_access_note(monkeypatch):
    _fake_get(monkeypatch, _listing())
    for key, hosted in (("local-key", None), ("publisher-secret", "1")):
        _mode(monkeypatch, key=key, hosted=hosted)
        assert "access_note" not in asyncio.run(srv.search_documents(agency_id="FAR"))


@pytest.mark.parametrize("status,body", [
    (403, '{"error":{"code":"API_KEY_INVALID","message":"An invalid api_key was supplied."}}'),
    (429, '{"error":{"code":"OVER_RATE_LIMIT"}}'),
])
def test_hosted_error_messages_do_not_ask_users_for_keys(monkeypatch, status, body):
    _mode(monkeypatch, key="publisher-secret", hosted="1")
    msg = srv._format_error(status, body, "publisher-secret")
    assert "REGULATIONS_GOV_API_KEY" not in msg and "Register" not in msg and "DEMO_KEY" not in msg
    _mode(monkeypatch, key="local-key", hosted=None)
    local = srv._format_error(status, body, "local-key")
    assert "DEMO_KEY" not in local
    if status == 429:
        assert "Your Regulations.gov API key allows 1,000 calls per hour by default." in local
        assert "Your Regulations.gov API key" not in msg
    else:
        assert "REGULATIONS_GOV_API_KEY" in local


def test_waf_403_is_not_reported_as_key_problem(monkeypatch):
    _mode(monkeypatch, key="k", hosted="1")
    msg = srv._format_error(403, "<html><title>Request Rejected</title></html>", "k")
    assert "WAF" in msg and "credential" not in msg


# ---------------------------------------------------------------------------
# Result size
# ---------------------------------------------------------------------------

def test_listing_is_compacted_without_losing_rows(monkeypatch):
    _mode(monkeypatch, key="k", hosted="1")
    _fake_get(monkeypatch, _listing(n=3))
    r = asyncio.run(srv.search_documents(search_term="audit"))
    assert len(r["data"]) == 3
    assert "aggregations" not in r["meta"] and "links" not in r
    assert r["meta"]["totalElements"] == 3
    assert len(r["meta"]["facets"]["agencyId"]) == 10
    assert r["meta"]["facets"]["agencyId_more"] == 290
    assert r["meta"]["facets"]["documentType"] == {"Rule": 2, "Notice": 1}
    row = r["data"][0]
    assert "links" not in row
    assert set(row["attributes"]) == {"agencyId", "title", "postedDate", "withdrawn"}
    assert len(json.dumps(r)) < len(json.dumps(_listing(n=3))) / 3


def test_unknown_agency_lists_real_codes(monkeypatch):
    _mode(monkeypatch, key="k", hosted="1")
    payload = _listing(n=0)
    payload["meta"]["totalElements"] = 0
    _fake_get(monkeypatch, payload)
    r = asyncio.run(srv.search_documents(agency_id="XYZQ"))
    assert r["no_data"] is True
    assert r["agency_codes_with_most_records"][:2] == ["A000", "A001"]
    assert "document_type uses exact casing" in r["no_data_reason"]
    assert "case-insensitive at the API; unknown" not in r["no_data_reason"]


def test_public_and_workflow_page_sizes_are_capped(monkeypatch):
    _mode(monkeypatch, key="k", hosted="1")
    with pytest.raises(ValueError, match="exceeds maximum of 100"):
        asyncio.run(srv.search_documents(page_size=101))
    calls = []
    _fake_get(monkeypatch, _listing(n=0), calls)
    asyncio.run(srv.open_comment_periods(agency_ids=["FAR"]))
    assert calls[-1][1]["page[size]"] == 25
    with pytest.raises(ValueError, match="exceeds maximum of 100"):
        asyncio.run(srv.open_comment_periods(page_size=250))
    with pytest.raises(ValueError, match="exceeds maximum of 100"):
        asyncio.run(srv.far_case_history("FAR-2023-0008", page_size=250))


def test_partitioning_advice_matches_real_parameters():
    tools = {t.name: t for t in asyncio.run(srv.mcp.list_tools())}
    for name in ("search_documents", "search_comments"):
        desc = tools[name].description
        assert "lastModifiedDate windows" not in desc
        assert "posted_date_ge/le" in desc
    params = {n: set(t.input_schema["properties"]) for n, t in tools.items()}
    assert "posted_date_ge" in params["search_comments"]
    assert "last_modified_date_ge" in params["search_dockets"]


# ---------------------------------------------------------------------------
# Cache bounds
# ---------------------------------------------------------------------------

def test_cache_is_bounded_by_bytes():
    # Bounds and eviction are tested in tests/test_response_cache.py; the
    # hosted container has 384 MB, so this cache stays well inside 64 MiB.
    assert srv._cache.max_bytes <= 64 * 1024 * 1024
    assert srv._cache.max_entry_bytes <= 2 * 1024 * 1024


# ---------------------------------------------------------------------------
# Directory rules
# ---------------------------------------------------------------------------

def test_every_tool_declares_all_hints():
    tools = asyncio.run(srv.mcp.list_tools())
    assert len(tools) == 9
    for t in tools:
        a = t.annotations
        assert a.title and a.read_only_hint is True and a.destructive_hint is False, t.name
        assert a.open_world_hint is not None, t.name
    assert {t.name for t in tools if t.annotations.open_world_hint is False} == {"get_access_status"}


def test_no_instructions_or_model_directives():
    assert not srv.mcp.instructions
    for t in asyncio.run(srv.mcp.list_tools()):
        d = t.description or ""
        assert "DEMO_KEY" not in d, t.name
        assert not re.search(r"\b(you must|always call|before (the first|any))\b", d, re.I), t.name
        assert "previously returned" not in d and "verified working live" not in d, t.name


# ===========================================================================
# Consolidated from test_hosted_throughput.py
# ===========================================================================

"""Registered-key spacing, the hourly upstream cap, and the opt-in response cache."""
import asyncio

import httpx
import pytest

from regulationsgov_mcp import server
from mcp.server.mcpserver.exceptions import ToolError
from regulationsgov_mcp._response_cache import HOUR, MINUTE, ResponseCache


def test_registered_key_bursts():
    assert server._pacer("registered-key").default_interval == server.REGISTERED_KEY_INTERVAL == 0.6


def test_hourly_cap_stops_before_the_provider_limit(monkeypatch):
    monkeypatch.setattr(server, "HOURLY_UPSTREAM_CAP", 3)
    monkeypatch.setattr(server, "_upstream_starts", server.collections.deque())
    for _ in range(3):
        server._reserve_hourly_upstream()
    with pytest.raises(ToolError) as exc:
        server._reserve_hourly_upstream()
    assert str(exc.value) == (
        "This Regulations.gov install has used its hourly budget of 3 government calls. "
        "Try again in about 60 minutes."
    )


def test_hosted_hourly_cap_message(monkeypatch):
    monkeypatch.setenv("REGULATIONS_HOSTED", "1")
    monkeypatch.setattr(server, "HOURLY_UPSTREAM_CAP", 950)
    monkeypatch.setattr(server, "_upstream_starts", server.collections.deque())
    for _ in range(950):
        server._reserve_hourly_upstream()
    with pytest.raises(ToolError) as exc:
        server._reserve_hourly_upstream()
    assert str(exc.value) == (
        "The hosted Regulations.gov server has used its shared hourly budget of 950 calls. "
        "Try again in about 60 minutes. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted"
    )


def test_cache_is_off_unless_the_deployment_opts_in():
    assert server._cache.enabled is False


@pytest.fixture
def hosted(monkeypatch, tmp_path):
    """Registered key, cache on, recorded Regulations.gov answers."""
    monkeypatch.setenv("REGULATIONS_GOV_API_KEY", "registered-key")
    monkeypatch.setenv("FEDERAL_API_PACING_DIR", str(tmp_path))
    monkeypatch.setattr(server, "_cache", ResponseCache(
        enabled=True, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024))
    monkeypatch.setattr(server, "_upstream_starts", server.collections.deque())
    calls, responses = [], []

    def handler(request):
        calls.append(str(request.url))
        if responses:
            return responses.pop(0)
        # The provider echoing the key must never reach the cache.
        return httpx.Response(200, json={"data": [{"id": "FAR-2023-0008", "note": "registered-key"}]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_get_client", lambda: client)
    return calls, responses


def test_cache_serves_fresh_copies(hosted):
    async def calls():
        first = await server._get("dockets")
        first["data"].append("changed by a tool")
        return await server._get("dockets")

    asyncio.run(calls())
    second = asyncio.run(server._get("dockets"))
    assert "changed by a tool" not in repr(second)


def test_cached_response_skips_the_upstream_call_and_budget(hosted):
    calls, _ = hosted
    first = asyncio.run(server._get("dockets"))
    second = asyncio.run(server._get("dockets"))
    assert first == second and len(calls) == 1
    # A hit uses none of the hourly budget.
    assert len(server._upstream_starts) == 1
    stored = b"".join(content for _, content in server._cache._entries.values())
    assert b"registered-key" not in stored


def test_errors_null_bodies_and_refusals_are_not_cached(hosted):
    calls, responses = hosted
    responses += [
        httpx.Response(500, text="boom"),
        httpx.Response(429, headers={"Retry-After": "1"}, text="slow down"),
        httpx.Response(200, text="null"),
    ]
    for _ in range(3):
        with pytest.raises(ToolError):
            asyncio.run(server._get("dockets/FAR-2023-0008"))
    asyncio.run(server._get("dockets/FAR-2023-0008"))
    asyncio.run(server._get("dockets/FAR-2023-0008"))
    assert len(calls) == 4
    assert server._cache.stats()["entries"] == 1


def test_cache_times():
    assert server._cache_seconds("documents") == 15 * MINUTE
    assert server._cache_seconds("comments") == 15 * MINUTE
    assert server._cache_seconds("dockets") == 15 * MINUTE
    assert server._cache_seconds("documents/FAR-2023-0008-0001") == 6 * HOUR
    assert server._cache_seconds("comments/FAR-2023-0008-0002") == 6 * HOUR
    assert server._cache_seconds("dockets/FAR-2023-0008") == 6 * HOUR


def test_health_reports_cache_counts():
    from starlette.testclient import TestClient
    from regulationsgov_mcp.http import create_app

    with TestClient(create_app()) as client:
        cache = client.get("/health").json()["cache"]
    assert set(cache) == {"hits", "misses", "entries", "bytes", "monitor"}
    assert all(isinstance(cache[name], int) for name in ("hits", "misses", "entries", "bytes"))
    assert set(cache["monitor"]) == {"hits", "misses"}
