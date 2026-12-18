from __future__ import annotations

"""Real ASGI transport tests, without external API traffic."""
import pytest
from starlette.testclient import TestClient

from bls_oews_mcp import http, snapshot
from bls_oews_mcp.http import create_app

HEADERS = {"host": "localhost:8080", "accept": "application/json, text/event-stream"}


def test_full_tool_catalog_and_reject_extra_inputs():
    with TestClient(create_app()) as client:
        def rpc(method, params=None):
            return client.post('/mcp', headers=HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
        init = rpc('initialize', {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}})
        assert init.status_code == 200
        assert not init.json()['result'].get('instructions')
        tools = rpc('tools/list').json()['result']['tools']
        assert len(tools) == 8
        for tool in tools:
            assert tool['annotations']['readOnlyHint'] is True
            assert tool['annotations']['destructiveHint'] is False
            assert tool['annotations']['openWorldHint'] is False
            result = rpc('tools/call', {"name": tool['name'], "arguments": {"_unexpected_parameter": True}}).json()
            assert result.get('error') or result.get('result', {}).get('isError'), tool['name']
        call = rpc('tools/call', {"name": "get_wage_data", "arguments": {"occ_code": "151252"}}).json()
        data = call['result']['structuredContent']
        bundled = snapshot.lookup(["OEUN000000000000015125204"])["OEUN000000000000015125204"][0]
        assert data['wages']['Annual Mean Wage']['numeric'] == int(bundled)
        assert data['source']['kind'] == 'bundled_bls_oews_files'


def test_host_origin_and_size_guards():
    with TestClient(create_app()) as client:
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        assert client.post('/mcp', headers={**HEADERS, 'host': 'evil.invalid'}, json=body).status_code == 421
        assert client.post('/mcp', headers={**HEADERS, 'origin': 'https://evil.invalid'}, json=body).status_code == 403
        assert client.post('/mcp', headers=HEADERS, content='x' * 65537).status_code == 413
        assert client.get('/health').json()['admission'] == {'processing': 16, 'waiting': 200, 'total': 216, 'deadline_seconds': 55}
        assert client.get('/health').json()['tools'] == 8


def test_hosted_start_requires_intact_data(monkeypatch):
    monkeypatch.setenv("BLS_HOSTED", "1")
    http.require_bundled_data()  # the bundled release is intact

    def broken():
        raise snapshot.SnapshotError("manifest mismatch")

    monkeypatch.setattr(snapshot, "verify", broken)
    with pytest.raises(SystemExit, match="Bundled OEWS data unavailable"):
        http.require_bundled_data()
    monkeypatch.setenv("BLS_HOSTED", "0")
    http.require_bundled_data()  # local runs never refuse to start


# ===========================================================================
# Consolidated from test_directory_contract.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Directory-listing rules: annotations, no model instructions, no key language."""


import asyncio
import re

from bls_oews_mcp.server import mcp


def _tools():
    return asyncio.run(mcp.list_tools())


def test_every_tool_declares_all_hints():
    tools = _tools()
    assert len(tools) == 8
    for t in tools:
        a = t.annotations
        assert a.title, t.name
        assert a.read_only_hint is True, t.name
        assert a.destructive_hint is False, t.name
        # Every tool answers from the bundled release; none reaches out.
        assert a.open_world_hint is False, t.name


def test_server_sends_no_instructions():
    assert not mcp.instructions


def test_descriptions_have_no_key_language_or_model_directives():
    for t in _tools():
        text = t.description or ""
        assert "BLS_API_KEY" not in text, t.name
        assert "registrationkey" not in text.lower(), t.name
        assert not re.search(r"\b(you must|always call|before (the first|any)|call get_)", text, re.I), t.name


# ===========================================================================
# Consolidated from test_cli_guidance.py
# ===========================================================================

"""A real CLI client needs an actionable answer to an unsupported wage question."""
import asyncio
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def test_installed_cli_preserves_national_ratio_guidance_and_state_followup():
    async def check():
        command = str(Path(sys.executable).with_name("bls-oews-mcp"))
        async with stdio_client(StdioServerParameters(command=command)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                for name, arguments in (
                    ("get_wage_data", {"occ_code": "151252", "datatypes": ["16", "17"]}),
                    ("compare_occupations", {"occ_codes": ["151252", "151212"], "datatype": "17"}),
                ):
                    result = await session.call_tool(name, arguments)
                    text = result.content[0].text
                    assert "state/metro" in text, text
                    assert "BLS does not publish national ratios" in text
                # Follow the returned guidance and complete the user's task.
                result = await session.call_tool("get_wage_data", {
                    "occ_code": "151252", "scope": "state", "area_code": "51", "datatypes": ["16", "17"],
                })
                assert result.structured_content["wages"]["Location Quotient"]["numeric"] == 1.98
    asyncio.run(check())
