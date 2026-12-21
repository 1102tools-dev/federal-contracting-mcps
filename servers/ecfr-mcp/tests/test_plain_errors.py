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


# --- Reserved, removed and too-large answers say so (2026-12-21, P2/P3 fixes James asked for)

_LATEST = "2026-12-17"


def _missing_everywhere(monkeypatch, json_answers):
    """eCFR 404s every text request; JSON requests (history, structure) answer from json_answers."""
    async def latest(title_number):
        return _LATEST

    async def get_xml(path, params=None):
        raise srv.SourceNotFoundError(srv._format_error(404, "", path, params))

    calls = []

    async def get_json(path, params=None, timeout=None):
        calls.append((path, dict(params or {})))
        for (want_path, want_key), answer in json_answers.items():
            if path.endswith(want_path) and (params or {}).get(want_key[0]) == want_key[1]:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return {}
    monkeypatch.setattr(srv, "_resolve_date", latest)
    monkeypatch.setattr(srv, "_get_xml", get_xml)
    monkeypatch.setattr(srv, "_get_json", get_json)
    return calls


@pytest.mark.parametrize("chapter", ["51", "53", 51])
def test_reserved_title48_chapter_says_reserved(chapter):
    with pytest.raises(ValueError) as caught:
        srv._validate_chapter(chapter, title_number=48)
    text = str(caught.value)
    assert "is reserved" in text and "not a valid" not in text
    assert ("Department of the Army" if str(chapter) == "51" else "Department of the Air Force") in text


def test_part_in_reserved_chapter_says_reserved(monkeypatch):
    calls = _missing_everywhere(monkeypatch, {})
    text = _error("get_cfr_content", {"part": "5101"})
    assert "chapter 51" in text and "reserved" in text and "Check the number" not in text
    assert calls == []  # known without asking eCFR


_CHAPTER_1 = {"type": "chapter", "identifier": "1", "children": [
    {"type": "subchapter", "identifier": "D", "children": [
        {"type": "part", "identifier": "19", "reserved": False, "children": []},
        {"type": "part", "identifier": "20-21", "label": "Parts 20-21 [Reserved]", "reserved": True},
        {"type": "part", "identifier": "22", "reserved": False, "children": []},
    ]}]}


def test_part_in_reserved_range_says_reserved(monkeypatch):
    _missing_everywhere(monkeypatch, {("/structure/2026-12-17/title-48.json", ("chapter", "1")): _CHAPTER_1})
    assert _error("get_cfr_content", {"part": "20"}) == (
        "Error executing tool get_cfr_content: Part 20 is reserved in Title 48: eCFR lists it under "
        "'Parts 20-21 [Reserved]', with no text, as of 2026-12-17.")


_PART_752 = {"type": "part", "identifier": "752", "children": [
    {"type": "subpart", "identifier": "752.70", "children": [
        {"type": "section", "identifier": "752.7015", "reserved": False},
        {"type": "section", "identifier": "752.7016-752.7024", "label": "752.7016-752.7024 [Reserved]", "reserved": True},
        {"type": "section", "identifier": "752.226-1 - 752.226-3", "label": "752.226-1--752.226-3 [Reserved]", "reserved": True},
    ]}]}


@pytest.mark.parametrize("section,label", [
    ("752.7020", "752.7016-752.7024 [Reserved]"),
    ("752.7016", "752.7016-752.7024 [Reserved]"),
    ("752.226-2", "752.226-1--752.226-3 [Reserved]"),
])
def test_section_in_reserved_range_says_reserved(monkeypatch, section, label):
    _missing_everywhere(monkeypatch, {
        ("/versions/title-48", ("section", section)): {"content_versions": [], "meta": {"total_pages": 1}},
        ("/structure/2026-12-17/title-48.json", ("part", "752")): _PART_752,
    })
    assert _error("lookup_far_clause", {"section_id": section}) == (
        f"Error executing tool lookup_far_clause: Section {section} is reserved in Title 48: eCFR lists it under "
        f"'{label}', with no text, as of 2026-12-17.")


def test_section_outside_reserved_range_keeps_check_the_number(monkeypatch):
    _missing_everywhere(monkeypatch, {
        ("/versions/title-48", ("section", "752.7030")): {"content_versions": [], "meta": {"total_pages": 1}},
        ("/structure/2026-12-17/title-48.json", ("part", "752")): _PART_752,
    })
    assert "Check the number" in _error("lookup_far_clause", {"section_id": "752.7030"})


def test_removed_section_says_removed_and_when(monkeypatch):
    history = {"content_versions": [
        {"identifier": "9904.407", "date": "2014-10-17", "issue_date": "2017-01-01", "removed": False},
        {"identifier": "9904.407", "date": "2026-09-01", "issue_date": "2026-09-01", "removed": False},
        {"identifier": "9904.407", "date": "2026-10-01", "issue_date": "2026-10-01", "removed": True},
    ], "meta": {"total_pages": 1}}
    _missing_everywhere(monkeypatch, {("/versions/title-48", ("section", "9904.407")): history})
    assert _error("lookup_far_clause", {"section_id": "9904.407"}) == (
        "Error executing tool lookup_far_clause: Section 9904.407 was removed from Title 48 on 2026-10-01 "
        "(eCFR's version history). Its last text, dated 2026-09-01, can still be read: pass date='2026-09-30'.")


def test_removed_section_now_in_reserved_range_says_both(monkeypatch):
    history = {"content_versions": [
        {"identifier": "752.7020", "date": "2016-12-16", "issue_date": "2017-01-01", "removed": False},
        {"identifier": "752.7020", "date": "2024-05-22", "issue_date": "2024-05-22", "removed": True},
    ], "meta": {"total_pages": 1}}
    _missing_everywhere(monkeypatch, {
        ("/versions/title-48", ("section", "752.7020")): history,
        ("/structure/2026-12-17/title-48.json", ("part", "752")): _PART_752,
    })
    assert _error("lookup_far_clause", {"section_id": "752.7020"}) == (
        "Error executing tool lookup_far_clause: Section 752.7020 was removed from Title 48 on 2024-05-22 "
        "(eCFR's version history). Its last text, dated 2016-12-16, can still be read: pass date='2024-05-21'. "
        "Its number is now reserved: eCFR lists '752.7016-752.7024 [Reserved]'.")


def test_failed_explanation_falls_back_to_plain_not_found(monkeypatch):
    _missing_everywhere(monkeypatch, {
        ("/versions/title-48", ("section", "9904.407")): srv.GovernmentApiError("down"),
    })
    assert "Check the number" in _error("lookup_far_clause", {"section_id": "9904.407"})


def test_lookup_far_clause_other_title_points_to_get_cfr_content():
    text = _error("lookup_far_clause", {"section_id": "2 CFR 200.331"})
    assert "title_number=2" in text and "get_cfr_content" in text
    assert "Pass title_number" not in text


# --- 2026-12-21 cleanup: structure tools say a reserved part is reserved too


def _structure_404_for_part(monkeypatch, part, chapter_answers):
    """eCFR 404s a part's own structure; a chapter's structure answers from chapter_answers."""
    async def latest(title_number):
        return _LATEST

    async def get_json(path, params=None, timeout=None):
        params = params or {}
        if "part" in params:
            assert params["part"] == part
            raise srv.SourceNotFoundError(srv._format_error(404, "{}", path, params))
        if params.get("chapter") in chapter_answers:
            return chapter_answers[params["chapter"]]
        return {}
    monkeypatch.setattr(srv, "_resolve_date", latest)
    monkeypatch.setattr(srv, "_get_json", get_json)


@pytest.mark.parametrize("tool,arguments", [
    ("get_cfr_structure", {"part": "20"}),
    ("list_sections_in_part", {"part_number": "20"}),
])
def test_structure_tools_say_a_reserved_part_is_reserved(monkeypatch, tool, arguments):
    _structure_404_for_part(monkeypatch, "20", {"1": _CHAPTER_1})
    assert _error(tool, arguments) == (
        f"Error executing tool {tool}: Part 20 is reserved in Title 48: eCFR lists it under "
        "'Parts 20-21 [Reserved]', with no text, as of 2026-12-17.")


def test_structure_tools_part_in_reserved_chapter_and_plain_missing_part(monkeypatch):
    _structure_404_for_part(monkeypatch, "5101", {})
    assert "chapter 51" in _error("list_sections_in_part", {"part_number": "5101"})
    _structure_404_for_part(monkeypatch, "99", {"1": _CHAPTER_1})
    text = _error("get_cfr_structure", {"part": "99"})
    assert "Check the number" in text and "reserved" not in text
