"""Errors read as plain words: no pydantic dumps, HTTP codes, request echoes or exception text.

The hosted Worker words the same cases the same way (deploy/ecfr/src/args.ts,
deploy/ecfr/src/live.ts); its parity check compares them byte for byte.
"""
from __future__ import annotations

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import ecfr_mcp.server as srv


def _error(name, arguments):
    with pytest.raises(ToolError) as caught:
        asyncio.run(srv.mcp.call_tool(name, arguments))
    return str(caught.value)


def test_extra_missing_and_wrong_type_arguments():
    assert _error("lookup_far_clause", {"section_id": "15.305", "bogus": 1}) == (
        "Error executing tool lookup_far_clause: lookup_far_clause doesn't take a setting called 'bogus'. "
        "It accepts: chapter, date, page, section_id.")
    assert _error("compare_versions", {"section_id": "15.305"}) == (
        "Error executing tool compare_versions: 'date_before' is required. 'date_after' is required.")
    assert _error("get_cfr_content", {"title_number": "abc", "section": "15.305"}) == (
        "Error executing tool get_cfr_content: 'title_number' must be a whole number (got 'abc').")


def test_unknown_tool():
    assert _error("nope", {}) == "There's no tool named 'nope' on this server. Check the tool list for the right name."


def test_unexpected_failure_never_shows_its_text(monkeypatch):
    async def boom(*args, **kwargs):
        raise KeyError("internal-detail")
    monkeypatch.setattr(srv, "_resolve_date", boom)
    text = _error("get_cfr_content", {"title_number": 48, "section": "15.305"})
    assert text == ("Error executing tool get_cfr_content: Something went wrong reading eCFR's answer. "
                    "Try again; if it keeps happening, check ecfr.gov directly.")


def test_missing_section_names_what_and_when():
    msg = srv._format_error(404, '{"error":"No matching content found."}',
                            "/api/versioner/v1/full/2026-12-17/title-48.xml", {"chapter": "1", "section": "52.999-99"})
    assert msg.startswith("eCFR has no section 52.999-99 in Title 48 as of 2026-12-17. Check the number")
    assert "Request sent" not in msg and "API response" not in msg and "HTTP" not in msg


@pytest.mark.parametrize("status", [401, 403, 405, 451])
def test_refusals(status):
    assert srv._format_error(status, "<html><title>Access Denied</title></html>") == srv.REFUSED_MESSAGE
