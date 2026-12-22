"""Errors read as plain words: no HTTP codes, raw bodies, pydantic dumps or exception text.

The government source's status still reaches the Worker, in the
X-1102tools-Upstream-Status header (logs, and the 403 fallback in shared/edge.ts).
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from usaspending_gov_mcp import _tool_errors, server
from usaspending_gov_mcp.http import create_app

HEADERS = {"host": "localhost:8080", "accept": "application/json, text/event-stream"}
AWD = "CONT_AWD_X_9700_-NONE-_-NONE-"


@pytest.fixture(autouse=True)
def no_hosted_cache(monkeypatch):
    monkeypatch.setenv("MCP_RESPONSE_CACHE", "0")
    monkeypatch.setattr(server, "_data_version", lambda: asyncio.sleep(0, result=None))


def _status(monkeypatch, status, body=b'{"detail":"Access Denied"}', path=f"/api/v2/awards/{AWD}/"):
    async def send(method, p, *, params=None, body_=None, **kwargs):
        request = httpx.Request(method, f"https://api.usaspending.gov{path}")
        response = httpx.Response(status, content=body, request=request,
                                  headers={"content-type": "application/json"})
        raise httpx.HTTPStatusError(str(status), request=request, response=response)
    monkeypatch.setattr(server, "_send", send)


def _call_hosted(name, arguments):
    with TestClient(create_app()) as client:
        resp = client.post("/mcp", headers=HEADERS, json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    return resp, resp.json()["result"]


@pytest.mark.parametrize("status", [401, 403, 405, 408, 410, 413, 451])
def test_refusals_read_as_the_governments_side_with_the_status_in_a_header(monkeypatch, status):
    _status(monkeypatch, status)
    resp, result = _call_hosted("get_award_detail", {"generated_award_id": AWD})
    assert result["isError"] is True
    assert result["content"][0]["text"] == f"Error executing tool get_award_detail: {server.REFUSED_MESSAGE}"
    assert "Access Denied" not in result["content"][0]["text"]
    assert resp.headers["x-1102tools-upstream-status"] == str(status)


def test_refusal_from_an_html_page(monkeypatch):
    _status(monkeypatch, 403, body=b"<html><head><title>Access Denied</title></head></html>")
    with pytest.raises(ToolError) as caught:
        asyncio.run(server.mcp.call_tool("get_award_detail", {"generated_award_id": AWD}))
    assert str(caught.value).endswith(server.REFUSED_MESSAGE)
    assert isinstance(caught.value.__cause__, server.GovernmentApiError)


def test_missing_award_is_plain_not_found_with_a_next_step(monkeypatch):
    _status(monkeypatch, 404, body=b'{"detail":"Not found."}')
    resp, result = _call_hosted("get_award_detail", {"generated_award_id": AWD})
    text = result["content"][0]["text"]
    assert text == ("Error executing tool get_award_detail: USAspending has no award with that ID. "
                    "Find it with search_awards or lookup_piid, then pass the generated_internal_id they return.")
    assert resp.headers["x-1102tools-upstream-status"] == "404"


def test_unrecognized_400_keeps_usaspendings_short_explanation_without_codes(monkeypatch):
    _status(monkeypatch, 400, body=b'{"detail":"Field \'filters\' is missing"}')
    with pytest.raises(ToolError) as caught:
        asyncio.run(server.mcp.call_tool("get_award_detail", {"generated_award_id": AWD}))
    assert str(caught.value) == (
        "Error executing tool get_award_detail: USAspending couldn't use this request: "
        "Field 'filters' is missing. Check the filters and values, then try again.")


def test_server_errors_drop_the_code(monkeypatch):
    _status(monkeypatch, 503)
    resp, result = _call_hosted("get_award_detail", {"generated_award_id": AWD})
    assert result["content"][0]["text"].endswith(
        "The government's USAspending API isn't responding right now (it answered with an error). "
        "This is on the government's side; try again in a few minutes.")
    assert "503" not in result["content"][0]["text"]
    assert resp.headers["x-1102tools-upstream-status"] == "503"


def test_no_status_header_on_a_normal_answer():
    resp, result = _call_hosted("lookup_piid", {"piid": "x"})
    assert "x-1102tools-upstream-status" not in resp.headers


def test_extra_argument_lists_what_the_tool_accepts():
    resp, result = _call_hosted("lookup_piid", {"piid": "W52P1J20C0005", "bogus": 1})
    text = result["content"][0]["text"]
    assert text.startswith("Error executing tool lookup_piid: lookup_piid doesn't take a setting called 'bogus'. It accepts: ")
    assert "piid" in text and "validation error" not in text and "pydantic" not in text


def test_missing_and_wrong_type_arguments():
    with pytest.raises(ToolError) as caught:
        asyncio.run(server.mcp.call_tool("get_award_detail", {}))
    assert str(caught.value) == "Error executing tool get_award_detail: 'generated_award_id' is required."
    # lookup_piid takes piid or piids, so neither is required by the schema; it says which to pass.
    with pytest.raises(ToolError) as caught:
        asyncio.run(server.mcp.call_tool("lookup_piid", {}))
    assert "needs piid (one contract number) or piids" in str(caught.value)
    with pytest.raises(ToolError) as caught:
        asyncio.run(server.mcp.call_tool("search_awards", {"keywords": ["x"], "limit": "fifteen"}))
    assert "'limit' must be a whole number (got 'fifteen')." in str(caught.value)


def test_validation_message_shapes():
    errors = [
        {"type": "missing", "loc": ("part",), "msg": "Field required", "input": {}},
        {"type": "string_type", "loc": ("section", "str"), "msg": "Input should be a valid string", "input": 1.5},
        {"type": "int_from_float", "loc": ("section", "int"), "msg": "x", "input": 1.5},
        {"type": "string_type", "loc": ("slugs", 1), "msg": "Input should be a valid string", "input": 5},
        {"type": "bool_parsing", "loc": ("raw",), "msg": "x", "input": "maybe"},
        {"type": "literal_error", "loc": ("order",), "msg": "Input should be 'asc' or 'desc'", "input": "up"},
        {"type": "extra_forbidden", "loc": ("zeta",), "msg": "x", "input": 1},
        {"type": "extra_forbidden", "loc": ("10",), "msg": "x", "input": 1},
    ]
    assert _tool_errors.validation_message("tool_x", errors, ["section", "part", "order"]) == (
        "'part' is required. 'section' must be text or a whole number (got 1.5). "
        "'slugs' entry 2 must be text (got 5). 'raw' must be true or false (got 'maybe'). "
        "'order' must be 'asc' or 'desc' (got 'up'). "
        "tool_x doesn't take settings called '10', 'zeta'. It accepts: order, part, section."
    )
    long = "x" * 60
    assert _tool_errors.short_repr(long) == "'" + "x" * 24 + "..." + "x" * 23 + "'"
