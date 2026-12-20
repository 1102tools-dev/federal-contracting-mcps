"""Errors read as plain words: no pydantic dumps, HTTP codes, raw bodies or exception names.

The hosted Worker words the same cases the same way (deploy/acquisition-gov/src/args.ts
and tools.ts); its parity check compares them byte for byte.
"""
from __future__ import annotations

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from acquisition_gov_mcp import _errors
from acquisition_gov_mcp import server as s


def _error(name, arguments):
    with pytest.raises(ToolError) as caught:
        asyncio.run(s.mcp.call_tool(name, arguments))
    return str(caught.value)


def test_argument_problems():
    assert _error("get_rfo_part", {"part": "fifteen"}) == (
        "Error executing tool get_rfo_part: 'part' must be a whole number (got 'fifteen').")
    text = _error("get_rfo_part", {"part": 15, "bogus": True})
    assert text.startswith("Error executing tool get_rfo_part: get_rfo_part doesn't take a setting called 'bogus'. It accepts: ")
    assert "validation error" not in text


def test_unknown_tool():
    assert _error("nope", {}) == "There's no tool named 'nope' on this server. Check the tool list for the right name."


def test_source_failures_are_reworded_and_input_errors_kept():
    assert _errors.translate_error(s.GovernmentApiError("Acquisition.gov returned HTTP 403 for this page.")) == _errors.SOURCE_REFUSED
    assert _errors.translate_error(RuntimeError("HTML parsing exceeded its 40-second time budget.")) == _errors.SOURCE_UNREADABLE
    assert _errors.translate_error(s.UserInputError("limit must be between 1 and 250.")) is None


@pytest.mark.parametrize("raw,plain", [
    ("Page 3 extraction failed: KeyError.", "Page 3 couldn't be read; consult the official PDF for its text."),
    ("PDF parsing failed: PdfReadError: EOF marker not found", "The PDF couldn't be read. Consult the official PDF on acquisition.gov."),
    ("Only pages 1 through 10 of 20 were examined; dates and applicability may appear elsewhere.",
     "Only pages 1 through 10 of 20 were examined; dates and applicability may appear elsewhere."),
])
def test_pdf_warnings(raw, plain):
    assert _errors.plain_warning(raw) == plain


def test_generic_page_warning_gives_way_to_a_specific_one():
    raw = ["Page 1 extraction failed: UnreadableFontEncoding.",
           "Page 1 has unreadable font encoding; consult the official PDF for its text.",
           "Page 2 extraction failed: KeyError."]
    assert _errors.plain_warnings(raw) == [
        "Page 1 has unreadable font encoding; consult the official PDF for its text.",
        "Page 2 couldn't be read; consult the official PDF for its text.",
    ]
