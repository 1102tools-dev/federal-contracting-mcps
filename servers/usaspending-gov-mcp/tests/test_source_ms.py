"""Hosted answers report how long USAspending itself took (X-1102tools-Source-Ms) and the wait for a
pacer turn before it (X-1102tools-Wait-Ms), so the speed card can show the government's share of a call."""
from __future__ import annotations

import asyncio

import httpx
import pytest
from starlette.testclient import TestClient

from usaspending_gov_mcp import server
from usaspending_gov_mcp.http import create_app

HEADERS = {"host": "localhost:8080", "accept": "application/json, text/event-stream"}
AWD = "CONT_AWD_X_9700_-NONE-_-NONE-"


@pytest.fixture(autouse=True)
def no_hosted_cache(monkeypatch):
    monkeypatch.setenv("MCP_RESPONSE_CACHE", "0")
    monkeypatch.setattr(server, "_data_version", lambda: asyncio.sleep(0, result=None))


class SlowClient:
    """Answers every request after 60 ms, as a slow government API would."""

    async def _answer(self, method, url):
        await asyncio.sleep(0.06)
        return httpx.Response(200, json={}, request=httpx.Request(method, f"https://api.usaspending.gov{url}"))

    async def get(self, url, params=None):
        return await self._answer("GET", url)

    async def post(self, url, json=None):
        return await self._answer("POST", url)


def _call(name, arguments):
    with TestClient(create_app()) as client:
        return client.post("/mcp", headers=HEADERS, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})


def test_live_call_reports_the_governments_time(monkeypatch):
    monkeypatch.setattr(server, "_get_client", lambda: SlowClient())
    resp = _call("get_award_detail", {"generated_award_id": AWD})
    assert int(resp.headers["x-1102tools-source-ms"]) >= 55
    assert int(resp.headers["x-1102tools-wait-ms"]) >= 0


def test_failed_government_call_still_reports_its_time(monkeypatch):
    class Refusing(SlowClient):
        async def _answer(self, method, url):
            await asyncio.sleep(0.06)
            raise httpx.ConnectTimeout("slow")
    monkeypatch.setattr(server, "_get_client", lambda: Refusing())
    resp = _call("get_award_detail", {"generated_award_id": AWD})
    assert int(resp.headers["x-1102tools-source-ms"]) >= 55


def test_no_government_call_no_header():
    resp = _call("lookup_piid", {"piid": "x"})
    assert "x-1102tools-source-ms" not in resp.headers
