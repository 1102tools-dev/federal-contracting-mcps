"""Hosted edition: usaspending.1102tools.com lists 24 tools; the local package keeps all 55."""
from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest
from starlette.testclient import TestClient

from usaspending_gov_mcp import server
from usaspending_gov_mcp.http import create_app
from usaspending_gov_mcp.server import HOSTED_TOOLS, LOCAL_INSTALL_URL, mcp

HEADERS = {"host": "localhost:8080", "accept": "application/json, text/event-stream"}

EXPECTED_HOSTED = {
    "search_awards", "get_award_detail", "get_transactions", "lookup_piid", "awards_last_updated",
    "search_subawards", "search_recipients", "spending_by_category", "spending_over_time",
    "get_idv_children", "autocomplete_recipient", "spending_by_transaction", "get_award_count",
    "get_idv_amounts", "get_recipient_profile", "get_idv_activity", "autocomplete_psc",
    "autocomplete_awarding_agency", "autocomplete_naics", "get_award_funding",
    "get_recipient_children", "get_award_subaward_count", "list_toptier_agencies",
    "autocomplete_cfda",
}


def _local_names() -> set[str]:
    return {tool.name for tool in asyncio.run(mcp.list_tools())}


CUT = _local_names() - EXPECTED_HOSTED


def _rpc(client, method, params=None):
    return client.post("/mcp", headers=HEADERS,
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def test_hosted_lists_exactly_the_24():
    assert HOSTED_TOOLS == EXPECTED_HOSTED and len(EXPECTED_HOSTED) == 24
    with TestClient(create_app()) as client:
        tools = _rpc(client, "tools/list").json()["result"]["tools"]
        assert {t["name"] for t in tools} == EXPECTED_HOSTED
        assert client.get("/health").json()["tools"] == 24


def test_local_lists_all_55_and_is_unchanged_by_the_hosted_app():
    assert len(_local_names()) == 55 and len(CUT) == 31
    with TestClient(create_app()) as client:
        _rpc(client, "tools/list")
    assert len(_local_names()) == 55
    # Local descriptions keep their pointers to the full tool set.
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert "get_psc_filter_tree()" in tools["autocomplete_psc"].description


def test_hosted_descriptions_never_name_a_hidden_tool():
    with TestClient(create_app()) as client:
        listed = json.dumps(_rpc(client, "tools/list").json()["result"]["tools"])
    hits = [name for name in CUT if re.search(rf"\b{name}\b", listed)]
    assert not hits, hits


def test_every_hosted_description_edit_still_applies():
    descriptions = [t.description or "" for t in asyncio.run(mcp.list_tools()) if t.name in HOSTED_TOOLS]
    for pattern, _ in server._HOSTED_DESCRIPTION_EDITS:
        assert any(pattern.search(d) for d in descriptions), pattern.pattern


@pytest.mark.parametrize("name", sorted(CUT))
def test_removed_tool_on_hosted_returns_the_notice(name):
    title = server._REMOVED_ON_HOSTED[name]
    with TestClient(create_app()) as client:
        resp = _rpc(client, "tools/call", {"name": name, "arguments": {"anything": 1}})
    assert resp.status_code == 200
    result = resp.json()["result"]
    assert result["isError"] is False
    text = result["content"][0]["text"]
    assert text == (
        f"{title} is no longer part of the hosted USAspending server. It's still in the free local "
        "version, which runs in the Claude or ChatGPT desktop app: "
        "https://github.com/1102tools-dev/federal-contracting-mcps/tree/main/servers/usaspending-gov-mcp#installation. "
        "No setup skills needed: give your AI the link and ask it to install the server or walk you through it."
    )
    assert LOCAL_INSTALL_URL in text
    assert resp.headers.get("x-1102tools-answer") == "removed"
    assert resp.headers.get("x-1102tools-no-edge-cache") == "1"


def test_unknown_tool_on_hosted_reads_as_plain_words():
    with TestClient(create_app()) as client:
        result = _rpc(client, "tools/call", {"name": "not_a_tool", "arguments": {}}).json()["result"]
    assert result["isError"] is True
    assert result["content"][0]["text"] == (
        "There's no tool named 'not_a_tool' on this server. Check the tool list for the right name.")


def test_removed_tool_still_runs_locally(monkeypatch):
    seen = []

    async def fake_get(path, params=None, **kwargs):
        seen.append(path)
        return {"results": []}

    monkeypatch.setattr(server, "_get", fake_get)
    result = asyncio.run(mcp.call_tool("get_award_types_reference", {}))
    assert result.is_error is False
    assert "no longer part" not in json.dumps(result.model_dump(mode="json"))
    assert seen == ["/api/v2/references/award_types/"]


def test_kept_tool_still_works_on_hosted(monkeypatch):
    live = httpx.AsyncClient(base_url=server.BASE_URL, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"results": [{"toptier_code": "097", "agency_name": "Department of Defense"}]})))
    monkeypatch.setenv("MCP_RESPONSE_CACHE", "0")
    monkeypatch.setattr(server, "_client", live)
    try:
        with TestClient(create_app()) as client:
            resp = _rpc(client, "tools/call", {"name": "list_toptier_agencies", "arguments": {}})
        result = resp.json()["result"]
        assert result["isError"] is False
        assert "Department of Defense" in json.dumps(result)
        assert resp.headers.get("x-1102tools-answer") != "removed"
    finally:
        monkeypatch.setattr(server, "_client", None)
