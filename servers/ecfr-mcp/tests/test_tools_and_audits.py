"""eCFR MCP: tool behavior, Title 48 chapter coverage, XML tables/appendices, and silent-error audit regressions."""
from __future__ import annotations

# ===========================================================================
# Section: test_1_0_2_audit.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Round 6 external-audit regressions (shipped in 1.0.2).

The audit probed three blind spots the first five rounds never covered:
constants were validated against themselves rather than the live API, the
XML parser was tested for crash-robustness but never for content recall on
real section archetypes, and documented claims (params, env vars) were never
executed. Findings covered here:

- TITLE_48_CHAPTERS was missing nine live chapters (30=HSAR among them);
  the validator rejected real agency FAR supplements with a false error.
- Table content (FAR 1.106's 562-cell OMB table) was silently discarded.
- HD1-HD3, FP, and EDNOTE text was silently dropped.
- The documented appendix filter was not exposed on any tool.
- search_cfr hid the API's order and agency_slugs params and its docstring
  denied they existed.
- list_agencies summary_only stripped child agencies whose cfr_references
  are the only carriers of chapters 2/30/34/52/54/61.
- Trailing paragraph cites (section='15.305(a)') were forwarded verbatim
  and 404'd.
- compare_versions accepted dates before the history floor (2017-01-03 then; 2017-01-01 since 1.1.0).
- USER_AGENT was pinned at a stale version string.

Tiers:
  1. Validation tests (offline, validators raise before any HTTP call)
  2. Mock tests (offline, swap _get_json/_get_xml to capture wire params)
  3. Live tests (MCP_LIVE_TESTS=1 or ECFR_LIVE_TESTS=1, hit production eCFR)
"""


import asyncio
import os

import pytest

import ecfr_mcp.server as srv
from ecfr_mcp.server import mcp
from ecfr_mcp.constants import SEARCH_ORDERS, TITLE_48_CHAPTERS

LIVE = os.environ.get("MCP_LIVE_TESTS") == "1" or os.environ.get("ECFR_LIVE_TESTS") == "1"
live = pytest.mark.skipif(not LIVE, reason="requires MCP_LIVE_TESTS=1")


@pytest.fixture(autouse=True)
def _reset_client():
    srv._client = None
    yield
    srv._client = None


async def _call(name: str, **kwargs):
    return await mcp.call_tool(name, kwargs)


async def _call_expect_error(name: str, match: str, **kwargs):
    try:
        await mcp.call_tool(name, kwargs)
    except Exception as e:
        assert match.lower() in str(e).lower(), f"expected {match!r}, got: {e}"
        return
    raise AssertionError(f"expected error matching {match!r}, call succeeded")


def _payload(result):
    if hasattr(result, "structured_content"):
        return result.structured_content
    return result[1] if isinstance(result, tuple) else result


class _CaptureJson:
    """Swap _get_json for a canned response, recording every call."""

    def __init__(self, response):
        self.response = response
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, path, params=None, timeout=15):
        self.calls.append((path, dict(params or {})))
        return self.response


class _CaptureXml:
    def __init__(self, response="<DIV8><HEAD>h</HEAD><P>p</P></DIV8>"):
        self.response = response
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        return self.response


@pytest.fixture
def latest_date(monkeypatch):
    """get_cfr_content checks every date against the title's latest; answer that offline."""
    async def resolve(title_number):
        return "2026-10-29"
    monkeypatch.setattr(srv, "_resolve_date", resolve)


# ===========================================================================
# TIER 1: VALIDATION (offline)
# ===========================================================================

# The nine chapters round 6 found live in eCFR but missing from the map.
_ROUND6_CHAPTERS = ("17", "19", "21", "30", "34", "52", "54", "57", "61")


@pytest.mark.parametrize("ch", _ROUND6_CHAPTERS)
def test_restored_title48_chapters_accepted(ch):
    assert srv._validate_chapter(ch, title_number=48) == ch
    assert ch in TITLE_48_CHAPTERS


@pytest.mark.parametrize("ch", ["0", "11", "27", "62", "100"])
def test_nonexistent_title48_chapters_still_rejected(ch):
    with pytest.raises(ValueError, match="not a valid Title 48 chapter"):
        srv._validate_chapter(ch, title_number=48)


def test_chapter_16_label_is_fehbar_not_opmar():
    assert "FEHBAR" in TITLE_48_CHAPTERS["16"]
    assert "OPMAR" not in TITLE_48_CHAPTERS["16"]


@pytest.mark.parametrize("raw,expected", [
    ("15.305(a)", "15.305"),
    ("15.305(a)(2)(ii)", "15.305"),
    ("FAR 15.305(a)", "15.305"),
    ("52.212-4(c)", "52.212-4"),
    ("15.305", "15.305"),
])
def test_trailing_paragraph_cites_stripped(raw, expected):
    got = srv._coerce_cfr_str(raw, field="section", strip_prefixes=True, strip_cites=True)
    assert got == expected


def test_paren_cite_only_strips_trailing():
    # A paren mid-string is not a cite; leave it alone.
    got = srv._coerce_cfr_str("15.3(a)x", field="section", strip_cites=True)
    assert got == "15.3(a)x"


def test_cite_with_no_base_section_becomes_none():
    assert srv._coerce_cfr_str("(a)(2)", field="section", strip_cites=True) is None


def test_compare_versions_reports_unavailable_old_snapshot(monkeypatch):
    async def latest(*args):return "2026-10-07"
    async def absent(*args,**kwargs):raise srv.SourceNotFoundError("eCFR has no such section.")
    monkeypatch.setattr(srv,"_resolve_date",latest)
    monkeypatch.setattr(srv,"_get_xml",absent)
    asyncio.run(_call_expect_error(
        "compare_versions", "unavailable old snapshot",
        section_id="52.212-4", date_before="2016-06-01", date_after="2026-01-01",
    ))


def test_search_order_rejects_unknown_value():
    asyncio.run(_call_expect_error(
        "search_cfr", "order must be one of", query="audit", order="best_match",
    ))


def test_search_order_known_values_pass_validation():
    # Every advertised order must survive validation (mocked wire).
    for order in sorted(SEARCH_ORDERS):
        mock = _CaptureJson({"results": [], "meta": {}})
        orig, srv._get_json = srv._get_json, mock
        try:
            asyncio.run(_call("search_cfr", query="audit", order=order))
            assert mock.calls[0][1]["order"] == order
        finally:
            srv._get_json = orig


def test_agency_slugs_rejects_invalid_slug():
    asyncio.run(_call_expect_error(
        "search_cfr", "not a valid agency slug",
        query="audit", agency_slugs="Not A Slug!",
    ))


def test_404_guidance_mentions_cites_and_history_floor():
    path = "/api/versioner/v1/full/{}/title-48.xml"
    msg = srv._format_error(404, "not found", path.format("2026-10-07"), {"section": "15.305(a)"})
    assert msg.startswith("eCFR has no section 15.305(a) in Title 48 as of 2026-10-07.")
    assert "15.305(a)(2)" in msg and "get_version_history" in msg
    old = srv._format_error(404, "not found", path.format("2016-05-01"), {"section": "15.305"})
    assert "2017-01-01" in old and "get_version_history" in old
    assert "get_latest_date" in srv._format_error(404, "not found")


def test_user_agent_matches_installed_version():
    from importlib.metadata import version
    assert srv.USER_AGENT == f"ecfr-mcp/{version('ecfr-mcp')}"


def test_appendix_param_typed_on_all_three_tools():
    async def _run():
        expecting = {"get_cfr_content", "get_cfr_structure", "get_ancestry"}
        seen = set()
        for tool in await mcp.list_tools():
            schema = getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", {})
            spec = (schema.get("properties") or {}).get("appendix")
            if spec is None:
                continue
            seen.add(tool.name)
            types = (
                {spec["type"]} if "type" in spec
                else {o.get("type") for o in spec.get("anyOf", [])}
            )
            types.discard("null")
            assert types and types <= {"string", "integer"}, f"{tool.name}.appendix -> {types}"
        assert expecting <= seen, f"appendix missing from: {expecting - seen}"
    asyncio.run(_run())


# --- parser content recall (pure offline, no mock needed) ------------------

def test_parser_extracts_html_style_table():
    xml = (
        "<DIV8><HEAD>1.106 OMB approval.</HEAD>"
        "<table><thead><tr><th>FAR segment</th><th>OMB Control Number</th></tr></thead>"
        "<tbody><tr><td>15.305(a)(2)(ii)</td><td>9000-0142.</td></tr></tbody></table>"
        "</DIV8>"
    )
    r = srv._parse_xml_to_text(xml)
    assert r["tables"] == [{"table": 1, "rows": [["FAR segment", "OMB Control Number"],
                                                 ["15.305(a)(2)(ii)", "9000-0142."]]}]
    assert "table_note" in r
    # Cell text must not leak into paragraphs; a marker holds the table's place.
    assert r["paragraphs"] == ["[See table 1]"]


def test_parser_extracts_gpo_style_table():
    xml = "<GPOTABLE><ROW><ENT>a</ENT><ENT>b</ENT></ROW></GPOTABLE>"
    r = srv._parse_xml_to_text(xml)
    assert r["tables"] == [{"table": 1, "rows": [["a", "b"]]}]


def test_parser_warns_on_unparseable_table():
    xml = "<P>intro</P><table>loose text with no row markup</table>"
    r = srv._parse_xml_to_text(xml)
    assert "tables" not in r
    assert "1 table(s)" in r["warning"]
    assert r["paragraphs"] == ["intro"]


def test_parser_empty_table_is_not_a_warning():
    r = srv._parse_xml_to_text("<table>   </table><P>x</P>")
    assert "warning" not in r


def test_parser_captures_hd_headings_in_order():
    xml = "<P>body text</P><HD3>(End of clause)</HD3>"
    r = srv._parse_xml_to_text(xml)
    assert r["paragraphs"] == ["body text", "(End of clause)"]


def test_parser_captures_fp_blocks():
    r = srv._parse_xml_to_text("<FP>flush paragraph</FP>")
    assert r["paragraphs"] == ["flush paragraph"]


def test_parser_extracts_editorial_notes():
    xml = (
        "<P>real text</P>"
        "<EDNOTE><HED>Editorial Note:</HED>"
        "<PSPACE>For Federal Register citations, see the List of CFR Sections Affected.</PSPACE>"
        "</EDNOTE>"
    )
    r = srv._parse_xml_to_text(xml)
    assert r["paragraphs"] == ["real text"]
    assert len(r["editorial_notes"]) == 1
    assert "Editorial Note:" in r["editorial_notes"][0]
    assert "Sections Affected" in r["editorial_notes"][0]


def test_parser_plain_p_only_output_unchanged():
    # The pre-1.0.2 contract for simple sections must not shift.
    r = srv._parse_xml_to_text("<HEAD>15.305 Proposal evaluation.</HEAD><P>a</P><P>b</P>")
    assert r["heading"] == "15.305 Proposal evaluation."
    assert r["paragraphs"] == ["a", "b"]
    assert "tables" not in r and "editorial_notes" not in r and "warning" not in r


# ===========================================================================
# TIER 2: MOCK (offline, capture wire params)
# ===========================================================================

def test_search_sends_order_and_repeated_agency_slugs():
    mock = _CaptureJson({"results": [], "meta": {}})
    orig, srv._get_json = srv._get_json, mock
    try:
        asyncio.run(_call(
            "search_cfr", query="cyber", order="Newest_First",
            agency_slugs=["defense-acquisition-regulations-system", "federal-acquisition-regulation"],
        ))
        params = next(p for path, p in mock.calls if path == "/api/search/v1/results")
        assert params["order"] == "newest_first"
        assert params["agency_slugs[]"] == [
            "defense-acquisition-regulations-system", "federal-acquisition-regulation",
        ]
    finally:
        srv._get_json = orig


def test_search_single_slug_string_becomes_list():
    mock = _CaptureJson({"results": [], "meta": {}})
    orig, srv._get_json = srv._get_json, mock
    try:
        asyncio.run(_call("search_cfr", query="cyber", agency_slugs="general-services-administration"))
        params = next(p for path, p in mock.calls if path == "/api/search/v1/results")
        assert params["agency_slugs[]"] == ["general-services-administration"]
    finally:
        srv._get_json = orig


def test_find_recent_changes_orders_newest_first():
    # 1.1.0: built on the version history (removals included), newest first.
    mock = _CaptureJson({"content_versions": [
        {"identifier": "1.1", "part": "1", "issue_date": "2026-05-02", "date": "2026-05-02", "substantive": True},
        {"identifier": "1.2", "part": "1", "issue_date": "2026-06-01", "date": "2026-06-01", "substantive": True},
    ], "meta": {"total_pages": "1"}})
    orig, srv._get_json = srv._get_json, mock
    try:
        r = asyncio.run(srv.find_recent_changes(since_date="2026-05-01", title=48))
        path, params = mock.calls[0]
        assert path == "/api/versioner/v1/versions/title-48"
        assert params["issue_date[gte]"] == "2026-05-01"
        assert [c["identifier"] for c in r["changes"]] == ["1.2", "1.1"]
    finally:
        srv._get_json = orig


def test_content_sends_appendix_on_wire(latest_date):
    mock = _CaptureXml()
    orig, srv._get_xml = srv._get_xml, mock
    try:
        r = _payload(asyncio.run(_call(
            "get_cfr_content", title_number=48, date="2026-08-13",
            chapter="2", appendix="Appendix A to Chapter 2",
        )))
        path, params = mock.calls[0]
        assert params["appendix"] == "Appendix A to Chapter 2"
        assert params["chapter"] == "2"
        assert r["appendix"] == "Appendix A to Chapter 2"
    finally:
        srv._get_xml = orig


def test_appendix_alone_satisfies_content_filter_check(latest_date):
    mock = _CaptureXml()
    orig, srv._get_xml = srv._get_xml, mock
    try:
        asyncio.run(_call(
            "get_cfr_content", title_number=48, date="2026-08-13",
            appendix="Appendix A to Chapter 2",
        ))
        assert mock.calls[0][1] == {"appendix": "Appendix A to Chapter 2"}
    finally:
        srv._get_xml = orig


def test_structure_and_ancestry_send_appendix_on_wire():
    # 1.1.0: eCFR's structure endpoint rejects an appendix filter (HTTP 400),
    # so get_cfr_structure finds the appendix in the chapter's tree; ancestry
    # still sends it, because that endpoint accepts it.
    tree = {"type": "chapter", "identifier": "2", "children": [
        {"type": "appendix", "identifier": "Appendix A to Chapter 2", "label_description": "Armed Services Board"},
    ], "ancestors": []}
    mock = _CaptureJson(tree)
    orig, srv._get_json = srv._get_json, mock
    try:
        r = _payload(asyncio.run(_call(
            "get_cfr_structure", title_number=48, date="2026-08-13",
            chapter="2", appendix="Appendix A to Chapter 2",
        )))
        assert r["identifier"] == "Appendix A to Chapter 2" and r["date"] == "2026-08-13"
        assert "appendix" not in mock.calls[0][1]
        asyncio.run(_call(
            "get_ancestry", title_number=48, date="2026-08-13",
            appendix="Appendix A to Chapter 2",
        ))
        assert mock.calls[-1][1]["appendix"] == "Appendix A to Chapter 2"
    finally:
        srv._get_json = orig


def test_section_cite_stripped_on_wire(latest_date):
    mock = _CaptureXml()
    orig, srv._get_xml = srv._get_xml, mock
    try:
        asyncio.run(_call(
            "get_cfr_content", title_number=48, date="2026-08-13",
            section="15.305(a)(2)",
        ))
        assert mock.calls[0][1]["section"] == "15.305"
    finally:
        srv._get_xml = orig


def test_summary_agencies_merge_child_refs():
    payload = {"agencies": [
        {
            "name": "Department of Defense", "short_name": "DOD",
            "slug": "department-of-defense",
            "cfr_references": [{"title": 32, "chapter": "I"}],
            "children": [
                {
                    "name": "Defense Acquisition Regulations System",
                    "slug": "defense-acquisition-regulations-system",
                    "cfr_references": [{"title": 48, "chapter": "2"}],
                    "children": [],
                },
            ],
        },
    ]}
    mock = _CaptureJson(payload)
    orig, srv._get_json = srv._get_json, mock
    try:
        r = _payload(asyncio.run(_call("list_agencies", summary_only=True)))
        dod = r["agencies"][0]
        assert {"title": 48, "chapter": "2"} in dod["cfr_references"]
        assert {"title": 32, "chapter": "I"} in dod["cfr_references"]
        assert dod["child_count"] == 1
    finally:
        srv._get_json = orig


def test_summary_agencies_dedupe_repeated_refs():
    payload = {"agencies": [
        {
            "name": "A", "slug": "a",
            "cfr_references": [{"title": 48, "chapter": "1"}],
            "children": [
                {"cfr_references": [{"title": 48, "chapter": "1"}], "children": []},
            ],
        },
    ]}
    mock = _CaptureJson(payload)
    orig, srv._get_json = srv._get_json, mock
    try:
        r = _payload(asyncio.run(_call("list_agencies", summary_only=True)))
        assert r["agencies"][0]["cfr_references"] == [{"title": 48, "chapter": "1"}]
    finally:
        srv._get_json = orig


# ===========================================================================
# TIER 3: LIVE (production eCFR, no API key required)
# ===========================================================================

_live_date_cache: dict[str, str] = {}


def _live_date() -> str:
    """Resolve title 48's latest date once per test session.

    Resets the shared client afterward: asyncio.run closes its event loop,
    and an httpx client bound to a closed loop poisons the next call in the
    same test.
    """
    if "d" not in _live_date_cache:
        _live_date_cache["d"] = asyncio.run(srv._resolve_date(48))
        srv._client = None
    return _live_date_cache["d"]


@live
def test_live_title48_chapter_map_matches_agencies_endpoint():
    """The drift guard: every title-48 chapter the eCFR agencies endpoint
    references must be a key of TITLE_48_CHAPTERS. This is the test that
    would have caught the nine missing chapters five rounds earlier."""
    async def _run():
        data = await srv._get_json("/api/admin/v1/agencies.json")
        chapters: set[str] = set()

        def _walk(a):
            for r in srv._as_list(a.get("cfr_references")):
                r = srv._safe_dict(r)
                if r.get("title") == 48 and r.get("chapter") is not None:
                    chapters.add(str(r.get("chapter")))
            for c in srv._as_list(a.get("children")):
                _walk(srv._safe_dict(c))

        for a in srv._as_list(srv._safe_dict(data).get("agencies")):
            _walk(srv._safe_dict(a))

        assert chapters, "agencies.json returned no title-48 references"
        missing = chapters - set(TITLE_48_CHAPTERS)
        assert not missing, (
            f"TITLE_48_CHAPTERS is missing live chapters {sorted(missing)}; "
            f"update the constant in constants.py"
        )
    asyncio.run(_run())


@live
def test_live_hsar_chapter_30_structure_reachable():
    r = _payload(asyncio.run(_call(
        "get_cfr_structure", title_number=48, chapter="30", date=_live_date(),
    )))
    assert "Homeland Security" in str(r)


@live
def test_live_far_1_106_table_content_recovered():
    r = _payload(asyncio.run(_call(
        "get_cfr_content", title_number=48, section="1.106", date=_live_date(),
    )))
    assert r.get("tables"), "FAR 1.106 should parse into tables"
    flat = [cell for table in r["tables"] for row in table["rows"] for cell in row]
    assert any("9000-0142" in c for c in flat), "OMB control numbers missing from table cells"


@live
def test_live_dfars_appendix_a_fetchable():
    r = _payload(asyncio.run(_call(
        "get_cfr_content", title_number=48, chapter="2",
        appendix="Appendix A to Chapter 2", date=_live_date(),
    )))
    assert "Armed Services Board" in (r.get("heading", "") + " ".join(r.get("paragraphs", [])))


@live
def test_live_search_newest_first_ordering():
    r = _payload(asyncio.run(_call(
        "search_cfr", query="commercial item", title=48,
        order="newest_first", per_page=5,
    )))
    dates = [x.get("starts_on") for x in r.get("results", []) if x.get("starts_on")]
    assert dates == sorted(dates, reverse=True), f"not newest-first: {dates}"


@live
def test_live_paragraph_cite_resolves_to_base_section():
    r = _payload(asyncio.run(_call(
        "lookup_far_clause", section_id="15.305(a)", date=_live_date(),
    )))
    assert "15.305" in r.get("heading", "")


@live
def test_live_summary_agencies_contain_dfars_chapter():
    r = _payload(asyncio.run(_call("list_agencies", summary_only=True)))
    has_ch2 = any(
        str(ref.get("chapter")) == "2" and ref.get("title") == 48
        for a in r.get("agencies", [])
        for ref in a.get("cfr_references", [])
    )
    assert has_ch2, "summary lost the DFARS chapter-2 mapping again"


# ===========================================================================
# Section: test_1_1_0.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""1.1.0 fix wave: the 2026-10-10 bug hunt (offline; eCFR calls are mocked).

The parser itself is covered against real eCFR XML in
test_real_xml_fixtures.py. These tests cover the tools around it.
"""


import asyncio
from pathlib import Path

import pytest

import ecfr_mcp.server as srv

FIXTURES = Path(__file__).parent / "fixtures" / "ecfr_xml"
DATE = "2026-10-07"


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class _Xml:
    """Stands in for _get_xml: answers from saved responses and records calls."""

    def __init__(self, answers):
        self.answers = answers
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, path, params=None):
        self.calls.append((path, dict(params or {})))
        answer = self.answers(path, params or {})
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def mock_xml(monkeypatch):
    def install(answers):
        fake = _Xml(answers)
        monkeypatch.setattr(srv, "_get_xml", fake)
        async def resolve(title_number):
            return DATE
        monkeypatch.setattr(srv, "_resolve_date", resolve)
        return fake
    return install


def _run(coro):
    return asyncio.run(coro)


# --- get_cfr_content / lookup_far_clause: one object per section, pages -----

def test_subpart_answer_lists_each_section(mock_xml):
    mock_xml(lambda path, params: _fixture("t48_subpart_15.3.xml"))
    r = _run(srv.get_cfr_content(subpart="15.3"))
    assert [s["section"] for s in r["sections"]][:2] == ["15.300", "15.301"]
    assert r["date"] == DATE and r["subpart"] == "15.3"
    assert "page" not in r


def test_clause_comes_back_once(mock_xml):
    mock_xml(lambda path, params: _fixture("t48_52.236-27.xml"))
    r = _run(srv.lookup_far_clause("52.236-27"))
    assert "extracts" not in r
    assert r["paragraphs"].count("(End of provision)") == 2


def test_definitions_section_comes_in_two_pages(mock_xml):
    mock_xml(lambda path, params: _fixture("t48_2.101.xml"))
    first = _run(srv.get_cfr_content(section="2.101"))
    assert (first["page"], first["total_pages"]) == (1, 2)
    assert "find_far_definition" in first["page_note"]
    assert first["paragraphs"][0].startswith("A word or a term, defined in this section")
    second = _run(srv.lookup_far_clause("2.101", page=2))
    assert second["page"] == 2 and second["continued_from_previous_page"] is True
    assert second["citations"]
    with pytest.raises(ValueError, match="has 2 pages"):
        _run(srv.get_cfr_content(section="2.101", page=3))


def test_page_must_be_positive():
    with pytest.raises(ValueError, match="page must be >= 1"):
        _run(srv.get_cfr_content(section="15.305", page=0))


# --- compare_versions: the changes, not just two texts ----------------------

_BEFORE = """<DIV8 N="1.1" TYPE="SECTION"><HEAD>1.1 Test.</HEAD>
<P>(a) Keep this.</P><P>(b) The limit is $15 million.</P><P>(c) Gone later.</P></DIV8>"""
_AFTER = """<DIV8 N="1.1" TYPE="SECTION"><HEAD>1.1 Test.</HEAD>
<P>(a) Keep this.</P><P>(b) The limit is $100 million.</P><P>(d) New.</P>
<XREF>Link to an amendment published at 91 FR 1, Jan. 2, 2026.</XREF></DIV8>"""


def test_compare_versions_lists_what_changed(mock_xml):
    mock_xml(lambda path, params: _BEFORE if "2026-09-01" in path else _AFTER)
    r = _run(srv.compare_versions("1.1", "2026-09-01", "2026-10-07"))
    assert r["identical"] is False
    changed = r["changes"][0]
    assert changed["change"] == "changed"
    assert changed["before"] == ["(b) The limit is $15 million.", "(c) Gone later."]
    assert changed["after"] == ["(b) The limit is $100 million.", "(d) New."]
    assert r["changes"][-1]["change"] == "pending amendment link"
    assert r["before"]["paragraphs"][0] == "(a) Keep this."


def test_compare_versions_says_when_nothing_changed(mock_xml):
    mock_xml(lambda path, params: _BEFORE)
    r = _run(srv.compare_versions("1.1", "2026-09-01", "2026-10-07"))
    assert r["identical"] is True and r["changes"] == []
    assert "same" in r["note"]


def test_compare_versions_uses_the_newest_text_for_a_later_date(mock_xml, monkeypatch):
    async def newest(title, date):
        return "2026-10-07"
    monkeypatch.setattr(srv, "_resolve_date", newest)
    note = "so this compares with the text as of 2026-10-07, not 2026-10-10."
    mock_xml(lambda path, params: _BEFORE if "2026-09-01" in path else _AFTER)
    for changes_only in (False, True):
        r = _run(srv.compare_versions("1.1", "2026-09-01", "2026-10-10", changes_only=changes_only))
        assert r["identical"] is False and r["after"]["date"] == "2026-10-07"
        assert r["note"].endswith(note)
    mock_xml(lambda path, params: _BEFORE)
    assert _run(srv.compare_versions("1.1", "2026-09-01", "2026-10-10"))["note"].endswith(note)
    with pytest.raises(ValueError, match="nothing to compare yet"):
        _run(srv.compare_versions("1.1", "2026-10-08", "2026-10-10"))


def test_compare_versions_drops_full_texts_when_too_long(mock_xml):
    big = _fixture("t48_2.101.xml")
    smaller = big.replace("<P><I>Supplies</I> means", "<P><I>Supplies</I> now means", 1)
    mock_xml(lambda path, params: big if "2026-09-01" in path else smaller)
    r = _run(srv.compare_versions("2.101", "2026-09-01", "2026-10-07"))
    assert r["texts_omitted"] is True
    assert "paragraphs" not in r["before"] and "paragraphs" not in r["after"]
    assert r["change_count"] == 1
    assert r["changes"][0]["after"][0].startswith("*Supplies* now means")


# --- find_far_definition: whole definitions, found by the names people type -

def _definition_terms(r):
    return [m["term"] for m in r["matches"] if m["kind"] == "definition"]


@pytest.mark.parametrize("term,expected", [
    ("service-disabled veteran-owned small business concern",
     "Service-disabled veteran-owned small business (SDVOSB) concern"),
    ("SDVOSB concern", "Service-disabled veteran-owned small business (SDVOSB) concern"),
    ("commercially available off-the-shelf item", "Commercially available off-the-shelf (COTS) item"),
    ("COTS", "Commercially available off-the-shelf (COTS) item"),
    ("commercial services", "Commercial service"),
    ("contract means", "Contract"),
    ("Micro-purchase threshold means", "Micro-purchase threshold"),
    ("micropurchase threshold", "Micro-purchase threshold"),
    ("non-developmental item", "Nondevelopmental item"),
    ("sole-source acquisition", "Sole source acquisition"),
    ("offerors", "Offeror"),
    ("SAT", "Simplified acquisition threshold"),
    ("G&A expense", "General and administrative (G&A) expense"),
    ("head of the agency", "Head of the agency"),
    ("database", "Computer database"),
])
def test_definition_found_by_natural_name(mock_xml, term, expected):
    mock_xml(lambda path, params: _fixture("t48_2.101.xml"))
    r = _run(srv.find_far_definition(term))
    assert _definition_terms(r)[0] == expected
    assert r["matches"][0]["kind"] == "definition"


@pytest.mark.parametrize("term", ["supplies", "United States", "contract"])
def test_definition_comes_before_mentions(mock_xml, term):
    mock_xml(lambda path, params: _fixture("t48_2.101.xml"))
    r = _run(srv.find_far_definition(term))
    first = r["matches"][0]
    assert first["kind"] == "definition"
    assert first["term"].lower() == term.lower()
    assert all(m["kind"] == "mention" and m.get("term") for m in r["matches"][1:])


def test_whole_definition_block_is_returned(mock_xml):
    mock_xml(lambda path, params: _fixture("t48_2.101.xml"))
    r = _run(srv.find_far_definition("inherently governmental function"))
    block = r["matches"][0]["context"]
    text = " ".join(block)
    # The hunt saw (1)(iii) and (iv) go missing from the middle.
    assert "Significantly affect the life, liberty, or property of private persons" in text
    assert "Commission, appoint, direct, or control officers or employees of the United States" in text
    assert block[0].startswith("*Inherently governmental function* means")
    r = _run(srv.find_far_definition("commercial product"))
    assert len(r["matches"][0]["context"]) == 11
    assert r["truncated"] is False


def test_whole_words_only(mock_xml):
    calls = mock_xml(lambda path, params: _fixture("t48_2.101.xml"))

    async def nothing(path, params=None, timeout=None):
        return {"results": []}

    srv._get_json, saved = nothing, srv._get_json
    try:
        r = _run(srv.find_far_definition("allowable cost"))
    finally:
        srv._get_json = saved
    assert r["definition_count"] == 0
    assert all("Unallowable" not in " ".join(m["context"]) for m in r["matches"])
    assert "Unallowable cost" in r["did_you_mean"]
    assert "No matching definition was found" in r["note"]
    assert len(calls.calls) == 1


_DEFS_19 = """<DIV8 N="19.001" TYPE="SECTION"><HEAD>19.001 Definitions.</HEAD>
<P>As used in this part—</P>
<P><I>Concern</I> means any business entity.</P>
<P><I>Similarly situated entity</I> means a first-tier subcontractor, including an independent contractor, that—</P>
<P>(1) Has the same small business program status as that which qualified the prime contractor; and</P>
<P>(2) Is small for the NAICS code that the prime contractor assigned to the subcontract.</P>
<P><I>Subcontract</I> means something else.</P></DIV8>"""
_CLAUSE = """<DIV8 N="19.307" TYPE="SECTION"><HEAD>19.307 Protesting.</HEAD>
<P>(a) A subcontractor that is not a similarly situated entity, as defined in 13 CFR 125.1, means trouble.</P></DIV8>"""


def test_term_defined_outside_2_101_is_found(mock_xml, monkeypatch):
    def answers(path, params):
        return {"2.101": _fixture("t48_2.101.xml"), "19.001": _DEFS_19, "19.307": _CLAUSE}[params["section"]]
    mock_xml(answers)
    searched = []

    async def search(path, params=None, timeout=None):
        searched.append(params)
        return {"results": [
            {"hierarchy": {"section": "19.307"}, "headings": {"section": "Protesting."}, "starts_on": "2024-08-29"},
            {"hierarchy": {"section": "19.001"}, "headings": {"section": "Definitions."}, "starts_on": "2021-09-10"},
            {"hierarchy": {"section": "19.001"}, "headings": {"section": "Definitions."}, "starts_on": "2017-01-01"},
        ]}
    monkeypatch.setattr(srv, "_get_json", search)
    r = _run(srv.find_far_definition("similarly situated entities"))
    assert searched[0]["query"] == '"similarly situated entities" means'
    assert searched[0]["hierarchy[chapter]"] == "1" and searched[0]["date"] == DATE
    first, second = r["defined_elsewhere"]
    assert first["section"] == "19.001"
    assert first["definition"] == [
        "*Similarly situated entity* means a first-tier subcontractor, including an independent contractor, that—",
        "(1) Has the same small business program status as that which qualified the prime contractor; and",
        "(2) Is small for the NAICS code that the prime contractor assigned to the subcontract.",
    ]
    assert second["section"] == "19.307" and "definition" not in second
    assert "defined elsewhere" in r["note"]


# --- search_cfr current_only and find_recent_changes: the version history decides

def _row(section, part, starts):
    return {"hierarchy": {"title": "48", "part": part, "section": section}, "starts_on": starts, "ends_on": None}


def _versions(*rows):
    return {"content_versions": [
        {"identifier": i, "part": p, "date": d, "amendment_date": d, "issue_date": d,
         "substantive": True, "removed": r, "name": f"{i}   Name.", "type": "section", "subpart": None}
        for i, p, d, r in rows
    ], "meta": {"total_pages": "1"}}


def test_search_drops_old_copies_and_reports_replaced_and_removed(monkeypatch):
    histories = {
        "52": _versions(("52.212-5", "52", "2025-08-27", False), ("52.212-5", "52", "2026-03-13", False)),
        "9903": _versions(("9903.201-5", "9903", "2014-10-17", False), ("9903.201-5", "9903", "2026-10-01", False)),
        "9904": _versions(("9904.409", "9904", "2014-10-17", False), ("9904.409", "9904", "2026-08-07", True)),
    }
    calls = []

    async def fake(path, params=None, timeout=None):
        calls.append((path, params))
        if path == "/api/search/v1/results":
            return {"results": [
                _row("52.212-5", "52", "2025-08-27"), _row("52.212-5", "52", "2026-03-13"),
                _row("9903.201-5", "9903", "2014-10-17"), _row("9904.409", "9904", "2014-10-17"),
            ], "meta": {"total_count": 4}}
        return histories[params["part"]]

    monkeypatch.setattr(srv, "_get_json", fake)
    r = _run(srv.search_cfr("anything", title=48))
    assert [(x["hierarchy"]["section"], x["starts_on"]) for x in r["results"]] == [("52.212-5", "2026-03-13")]
    check = r["current_check"]
    assert check["older_copies_dropped"] == 1
    assert check["superseded"] == [{"section": "9903.201-5", "matched_text_from": "2014-10-17",
                                    "current_version_from": "2026-10-01"}]
    assert check["removed"][0]["section"] == "9904.409" and check["removed"][0]["removed_on"] == "2026-08-07"
    # Every version is read; current_only=False skips the check entirely.
    calls.clear()
    r = _run(srv.search_cfr("anything", title=48, current_only=False))
    assert len(r["results"]) == 4 and "current_check" not in r and len(calls) == 1


def test_search_counts_say_what_they_count(monkeypatch):
    """2026-12-21: older_copies_dropped counts dropped hits (not sections); meta.total_count is labeled as eCFR's count."""
    history = _versions(("52.212-5", "52", "2024-01-01", False), ("52.212-5", "52", "2025-08-27", False),
                        ("52.212-5", "52", "2026-03-13", False))

    async def fake(path, params=None, timeout=None):
        if path == "/api/search/v1/results":
            return {"results": [
                _row("52.212-5", "52", "2026-03-13"), _row("52.212-5", "52", "2025-08-27"),
                _row("52.212-5", "52", "2024-01-01"),
            ], "meta": {"total_count": 3, "total_pages": 1}}
        return history

    monkeypatch.setattr(srv, "_get_json", fake)
    r = _run(srv.search_cfr("anything", title=48))
    check = r["current_check"]
    assert check["hits_on_page"] == 3 and check["kept"] == 1
    assert check["older_copies_dropped"] == 2
    assert r["meta"]["total_count"] == 3
    assert "before" in r["meta"]["total_count_note"] and "eCFR" in r["meta"]["total_count_note"]
    # Without the check, total_count is the count of what comes back: no note.
    r = _run(srv.search_cfr("anything", title=48, current_only=False))
    assert "total_count_note" not in r["meta"]


def test_recent_changes_include_removals_and_page(monkeypatch):
    pages = {
        None: {"content_versions": [
            {"identifier": "9904.407", "part": "9904", "date": "2026-10-01", "issue_date": "2026-10-01",
             "substantive": True, "removed": True, "name": "9904.407   Standard."},
            {"identifier": "9903.201-5", "part": "9903", "date": "2026-10-01", "issue_date": "2026-10-01",
             "substantive": True, "removed": False, "name": "9903.201-5   Waiver."},
        ], "meta": {"total_pages": "2"}},
        "2": {"content_versions": [
            {"identifier": "3052.225-71", "part": "3052", "date": "2026-09-18", "issue_date": "2026-09-18",
             "substantive": True, "removed": False, "name": "3052.225-71   xxx"},
            {"identifier": "52.212-5", "part": "52", "date": "2025-08-27", "issue_date": "2026-09-20",
             "substantive": False, "removed": False, "name": "52.212-5   Terms."},
        ], "meta": {"total_pages": "2"}},
    }

    async def fake(path, params=None, timeout=None):
        assert path == "/api/versioner/v1/versions/title-48"
        assert params["issue_date[gte]"] == "2026-09-10"
        return pages[params.get("page")]

    monkeypatch.setattr(srv, "_get_json", fake)
    r = _run(srv.find_recent_changes("2026-09-10"))
    assert r["total_count"] == 4
    assert r["summary"] == {"amended": 2, "removed": 1, "re-issued, no text change": 1}
    assert r["changes"][0]["identifier"] == "9904.407" or r["changes"][0]["issue_date"] == "2026-10-01"
    assert any(c["identifier"] == "9904.407" and c["change"] == "removed" for c in r["changes"])
    assert r["changes"][-1]["name"] == "3052.225-71 xxx"
    far = _run(srv.find_recent_changes("2026-09-10", chapter=1))
    assert [c["identifier"] for c in far["changes"]] == ["52.212-5"]
    cas = _run(srv.find_recent_changes("2026-09-10", chapter="99", per_page=1, page=2))
    assert cas["total_pages"] == 2 and len(cas["changes"]) == 1 and "page=3" not in cas.get("note", "")
    with pytest.raises(ValueError, match="does not exist"):
        _run(srv.find_recent_changes("2026-09-10", chapter="99", per_page=1, page=3))


# --- no silent caps or empty answers ---------------------------------------

def _version(ident, date, **extra):
    return {"identifier": ident, "date": date, "amendment_date": date, "issue_date": date,
            "name": f"{ident}   Name.", "substantive": True, "removed": False, "title": "48", **extra}


def test_version_history_reads_every_page_and_pages_its_answer(monkeypatch):
    pages = {None: [_version(f"52.{n}", "2017-01-01") for n in range(1000)],
             "2": [_version(f"52.{n}", "2020-01-01") for n in range(1000, 2000)],
             "3": [_version("52.240-1", "2026-03-13")]}

    async def fake(path, params=None, timeout=None):
        return {"content_versions": pages[params.get("page")],
                "meta": {"total_pages": "3", "latest_amendment_date": "2026-03-13"}}

    monkeypatch.setattr(srv, "_get_json", fake)
    r = _run(srv.get_version_history(part="52"))
    assert r["total_count"] == 2001 and r["total_pages"] == 11 and len(r["content_versions"]) == 200
    assert "page=2" in r["note"] and "title" not in r["content_versions"][0]
    assert r["content_versions"][0]["name"] == "52.0 Name."
    last = _run(srv.get_version_history(part="52", page=11))
    # Pages follow section grouping, not the upstream arrival order.
    assert last["content_versions"][-1]["identifier"] == "52.999"
    assert len(last["content_versions"]) == 1
    recent = _run(srv.get_version_history(part="52", since_date="2026-01-01"))
    assert [v["identifier"] for v in recent["content_versions"]] == ["52.240-1"]
    assert recent["total_before_date_filter"] == 2001


def test_version_history_of_a_section_not_in_the_title_is_an_error(monkeypatch):
    async def fake(path, params=None, timeout=None):
        return {"content_versions": [], "meta": {"result_count": "0"}}
    monkeypatch.setattr(srv, "_get_json", fake)
    with pytest.raises(ValueError, match="no version history"):
        _run(srv.get_version_history(section="200.318"))


def test_corrections_newest_first_and_filtered(monkeypatch):
    def corr(day, section, part):
        return {"error_corrected": day, "position": 1, "year": int(day[:4]),
                "cfr_references": [{"hierarchy": {"part": part, "section": section}}]}

    async def fake(path, params=None, timeout=None):
        return {"ecfr_corrections": [corr("2005-09-27", "52.204-1", "52"), corr("2025-03-07", "252.242-7005", "252"),
                                     corr("2019-01-01", "52.204-21", "52")]}
    monkeypatch.setattr(srv, "_get_json", fake)
    r = _run(srv.get_corrections(limit=2))
    assert [c["error_corrected"] for c in r["corrections"]] == ["2025-03-07", "2019-01-01"]
    assert r["truncated"] is True
    assert _run(srv.get_corrections(section="52.204-21"))["count_filtered"] == 1
    assert _run(srv.get_corrections(part="52"))["count_filtered"] == 2


def test_unknown_agency_slug_is_an_error_with_a_suggestion(monkeypatch):
    async def fake(path, params=None, timeout=None):
        assert path == "/api/admin/v1/agencies.json", "search must not run"
        return {"agencies": [{"slug": "veterans-affairs-department", "name": "Veterans Affairs",
                              "short_name": "VA", "children": []}]}
    monkeypatch.setattr(srv, "_get_json", fake)
    with pytest.raises(ValueError, match="Did you mean: veterans-affairs-department"):
        _run(srv.search_cfr("prompt payment", title=48, agency_slugs="va"))


_PART_200 = {"type": "title", "identifier": "2", "children": [
    {"type": "chapter", "identifier": "II", "children": [
        {"type": "part", "identifier": "200", "children": [
            {"type": "subpart", "identifier": "A", "label_description": "Acronyms and Definitions", "children": [
                {"type": "section", "identifier": "200.0", "label_description": "Acronyms.", "label": "§ 200.0 Acronyms."},
                {"type": "section", "identifier": "200.2", "label_description": "[Reserved]", "reserved": True},
            ]},
            {"type": "appendix", "identifier": "Appendix II to Part 200",
             "label_description": "Contract Provisions for Non-Federal Entity Contracts"},
        ]},
    ]},
]}


def test_section_list_has_appendices_subparts_and_the_real_chapter(monkeypatch):
    async def fake(path, params=None, timeout=None):
        assert "chapter" not in params
        return _PART_200
    monkeypatch.setattr(srv, "_get_json", fake)
    r = _run(srv.list_sections_in_part(200, title_number=2, date=DATE))
    assert r["chapter"] == "II" and r["section_count"] == 2 and r["appendix_count"] == 1
    assert r["sections"][0] == {"identifier": "200.0", "heading": "Acronyms."}
    assert r["sections"][1]["reserved"] is True
    assert r["sections"][2]["type"] == "appendix"
    assert r["subparts"] == [{"identifier": "A", "heading": "Acronyms and Definitions", "section_count": 2,
                              "first_section": "200.0", "last_section": "200.2"}]
    assert _run(srv.list_sections_in_part(200, title_number=2, date=DATE, detail=True))["sections"][0]["label"]


def test_structure_too_large_is_cut_with_a_note(monkeypatch):
    big = {"type": "chapter", "identifier": "1", "children": [
        {"type": "part", "identifier": str(n), "label_description": "P", "children": [
            {"type": "section", "identifier": f"{n}.{k}", "label_description": "x" * 200} for k in range(40)
        ]} for n in range(1, 30)
    ]}

    async def fake(path, params=None, timeout=None):
        return big
    monkeypatch.setattr(srv, "_get_json", fake)
    r = _run(srv.get_cfr_structure(chapter="1", date=DATE))
    assert "too long to send at once" in r["note"]
    assert r["children"][0]["children_omitted"] == 40
    assert r["date"] == DATE
    small = _run(srv.get_cfr_structure(chapter="1", date=DATE, depth=1))
    assert small["children"][0]["children_omitted"] == 40 and "note" not in small
    with pytest.raises(ValueError, match="needs chapter"):
        _run(srv.get_cfr_structure(subchapter="H", date=DATE))


# --- P3s: citations, chapters, filters, dates ------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("§ 15.305", "15.305"), ("§§ 15.305", "15.305"), ("FAR § 52.232-40", "52.232-40"),
    ("52.212–4", "52.212-4"), ("2 CFR 200.320", "200.320"), ("FAR Part 22", "22"),
    ("Subpart 15.3", "15.3"), ("22.1003-5(a)(xviii)", "22.1003-5"), ("48 C.F.R. 22.1102", "22.1102"),
    ("FAR15.305", "15.305"), ("HSAR 3052.225-71", "3052.225-71"), ("Section 15.305", "15.305"),
])
def test_common_citation_styles_normalize(raw, expected):
    assert srv._coerce_cfr_str(raw, field="section", strip_prefixes=True, strip_cites=True) == expected


@pytest.mark.parametrize("section,chapter", [
    ("52.212-4", "1"), ("252.204-7012", "2"), ("552.238-81", "5"), ("852.219-75", "8"),
    ("1852.204-76", "18"), ("3052.225-71", "30"), ("9903.201-5", "99"),
])
def test_supplement_clause_finds_its_chapter(mock_xml, section, chapter):
    fake = mock_xml(lambda path, params: f'<DIV8 N="{section}" TYPE="SECTION"><HEAD>{section} X.</HEAD></DIV8>')
    _run(srv.lookup_far_clause(section))
    assert fake.calls[0][1]["chapter"] == chapter


def test_wrong_chapter_and_wrong_title_are_errors():
    with pytest.raises(ValueError, match="chapter 2"):
        _run(srv.lookup_far_clause("252.204-7012", chapter="1"))
    with pytest.raises(ValueError, match="title_number=2"):
        _run(srv.get_cfr_content(section="2 CFR 200.320"))


def test_compare_versions_reports_a_removed_section(mock_xml):
    def answers(path, params):
        if "2026-10-07" in path:
            return srv.SourceNotFoundError("eCFR has no such section.")
        return '<DIV8 N="9904.407" TYPE="SECTION"><HEAD>9904.407 Standard.</HEAD><P>text</P></DIV8>'
    mock_xml(answers)
    r = _run(srv.compare_versions("9904.407", "2026-09-30", "2026-10-07", chapter="99"))
    assert r["changes"][0]["change"] == "section removed"
    assert r["after"] == {"date": "2026-10-07", "present": False}
    assert r["before"]["paragraphs"] == ["text"]


def test_compare_versions_accepts_the_2017_baseline(mock_xml):
    mock_xml(lambda path, params: _BEFORE)
    assert _run(srv.compare_versions("1.1", "2017-01-01", "2026-10-07"))["identical"] is True


def test_search_hierarchy_filter_without_title_assumes_48(monkeypatch):
    seen = []

    async def fake(path, params=None, timeout=None):
        seen.append(params)
        return {"results": [{"full_text_excerpt": "the <strong>simplified</strong> acquisition<span>…</span>"}]}
    monkeypatch.setattr(srv, "_get_json", fake)
    r = _run(srv.search_cfr("simplified acquisition threshold", part="FAR Part 13", current_only=False))
    assert seen[0]["hierarchy[title]"] == "48" and seen[0]["hierarchy[part]"] == "13"
    assert "48" in r["title_assumed"]
    assert r["results"][0]["full_text_excerpt"] == "the simplified acquisition…"
    with pytest.raises(ValueError, match="10,000"):
        _run(srv.search_cfr("contract", page=3, per_page=5000))


def test_search_headings_are_plain_text_like_the_excerpt(monkeypatch):
    """eCFR highlights matches with <strong> in headings too; send them plain (2026-12-21)."""
    hit = {
        "full_text_excerpt": "The <strong>contracting officer</strong> shall verify.",
        "hierarchy": {"title": "48", "part": "37", "section": "37.103"},
        "hierarchy_headings": {"title": "Title 48", "part": "Part 37", "section": "37.103"},
        "headings": {"title": "Federal Acquisition Regulations System", "subtitle": None,
                     "part": "Service <strong>Contracting</strong>",
                     "section": "<strong>Contracting</strong>  <strong>officer</strong> responsibility &amp; duties."},
    }

    async def fake(path, params=None, timeout=None):
        return {"results": [dict(hit)]}
    monkeypatch.setattr(srv, "_get_json", fake)
    r = _run(srv.search_cfr("contracting officer", current_only=False))
    assert r["results"][0]["headings"] == {
        "title": "Federal Acquisition Regulations System", "part": "Service Contracting",
        "section": "Contracting officer responsibility & duties."}
    assert r["results"][0]["hierarchy_headings"] == hit["hierarchy_headings"]


def test_definition_elsewhere_heading_is_plain_text(monkeypatch):
    async def fake(path, params=None, timeout=None):
        return {"results": [{"starts_on": "2026-01-01",
                             "hierarchy": {"title": "48", "chapter": "1", "part": "19", "section": "19.001"},
                             "headings": {"section": "<strong>Widget</strong> definitions."}}]}

    async def no_xml(path, params=None):
        raise srv.SourceNotFoundError("gone")
    monkeypatch.setattr(srv, "_get_json", fake)
    monkeypatch.setattr(srv, "_get_xml", no_xml)
    found = _run(srv._defined_elsewhere("widget", "2026-10-29"))
    assert found[0]["heading"] == "Widget definitions."


def test_search_arabic_chapter_in_a_roman_title_is_an_error(monkeypatch):
    async def fake(path, params=None, timeout=None):
        return {"results": [{"hierarchy": {}}] if params["hierarchy[chapter]"] == "II" else []}
    monkeypatch.setattr(srv, "_get_json", fake)
    with pytest.raises(ValueError, match="chapter='II'"):
        _run(srv.search_cfr("procurement", title=2, chapter="2", current_only=False))


def test_agency_summary_keeps_subtitle_references(monkeypatch):
    async def fake(path, params=None, timeout=None):
        return {"agencies": [{"name": "Federal Travel Regulation System", "slug": "ftr", "children": [],
                              "cfr_references": [{"title": 41, "subtitle": "F"}]},
                             {"name": "Panel", "slug": "p", "children": [], "cfr_references": [
                                 {"title": 22, "chapter": "XIV", "subchapter": "B"},
                                 {"title": 22, "chapter": "XIV", "subchapter": "D"}]}]}
    monkeypatch.setattr(srv, "_get_json", fake)
    r = _run(srv.list_agencies())
    assert r["agencies"][0]["cfr_references"] == [{"title": 41, "subtitle": "F", "chapter": None}]
    assert len(r["agencies"][1]["cfr_references"]) == 2


# --- Group 6: everyday-questions pass ----------------------------------------

def test_page_size_is_measured_as_sent():
    import pydantic_core
    r = srv._parse_xml_to_text(_fixture("t13_121.201.xml"), DATE)
    from ecfr_mcp import _xml_text
    assert _xml_text.size_of(r) == len(pydantic_core.to_json(r, fallback=str, indent=2).decode())
    pages = _xml_text.all_pages(r)
    assert len(pages) >= 3
    for page in pages:
        assert len(pydantic_core.to_json(page, fallback=str, indent=2).decode()) <= _xml_text.PAGE_CHARS


def test_structure_depth_counts_from_the_part(monkeypatch):
    tree = {"type": "title", "identifier": "48", "children": [
        {"type": "chapter", "identifier": "1", "children": [
            {"type": "part", "identifier": "19", "children": [
                {"type": "subpart", "identifier": "19.1", "children": [
                    {"type": "section", "identifier": "19.101"}]}]}]}]}

    async def fake(path, params=None, timeout=None):
        return tree
    monkeypatch.setattr(srv, "_get_json", fake)
    r = _run(srv.get_cfr_structure(part="19", depth=1, date=DATE))
    part = r["children"][0]["children"][0]
    assert part["identifier"] == "19"
    assert part["children"][0]["identifier"] == "19.1" and part["children"][0]["children_omitted"] == 1


def test_long_section_list_comes_in_pages(monkeypatch):
    tree = {"type": "part", "identifier": "52", "children": [
        {"type": "section", "identifier": f"52.2{n:02d}-{k}", "label_description": "A clause heading " * 8}
        for n in range(60) for k in range(10)]}

    async def fake(path, params=None, timeout=None):
        return tree
    monkeypatch.setattr(srv, "_get_json", fake)
    from ecfr_mcp import _xml_text
    first = _run(srv.list_sections_in_part(52, date=DATE))
    assert first["total_pages"] >= 2 and _xml_text.size_of(first) <= _xml_text.PAGE_CHARS
    rest = [_run(srv.list_sections_in_part(52, date=DATE, page=n)) for n in range(2, first["total_pages"] + 1)]
    assert sum(len(p["sections"]) for p in [first] + rest) == 600


def test_dfars_term_found_when_the_far_has_none(mock_xml, monkeypatch):
    def answers(path, params):
        if params["section"] == "2.101":
            return _fixture("t48_2.101.xml")
        return ('<DIV8 N="204.7301" TYPE="SECTION"><HEAD>204.7301 Definitions.</HEAD>'
                '<P><I>Covered defense information</I> means unclassified controlled technical information.</P></DIV8>')
    mock_xml(answers)
    chapters = []

    async def search(path, params=None, timeout=None):
        chapters.append(params["hierarchy[chapter]"])
        if params["hierarchy[chapter]"] == "2":
            return {"results": [{"hierarchy": {"section": "204.7301"}, "headings": {"section": "Definitions."},
                                 "starts_on": "2017-01-01"}]}
        return {"results": []}
    monkeypatch.setattr(srv, "_get_json", search)
    r = _run(srv.find_far_definition("covered defense information"))
    assert chapters == ["1", "2"]
    assert r["defined_elsewhere"][0]["section"] == "204.7301" and r["defined_elsewhere"][0]["chapter"] == "2"
    assert "DFARS" in r["note"]


def test_compare_versions_changes_only(mock_xml):
    mock_xml(lambda path, params: _BEFORE if "2026-09-01" in path else _AFTER)
    r = _run(srv.compare_versions("1.1", "2026-09-01", "2026-10-07", changes_only=True))
    assert r["texts_omitted"] is True and "paragraphs" not in r["after"] and r["change_count"] == 2


def test_loose_appendix_name_gets_a_hint(mock_xml):
    mock_xml(lambda path, params: srv.SourceNotFoundError("eCFR has no such section."))
    with pytest.raises(RuntimeError, match="Appendix II to Part 200"):
        _run(srv.get_cfr_content(title_number=2, part="200", appendix="II"))


# ===========================================================================
# Section: test_audit_2026_12_14.py
# ===========================================================================

"""Regression tests for the 2026-12-14 silent-error audit fixes."""

import logging
from types import SimpleNamespace
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from ecfr_mcp import server
from ecfr_mcp._errors import GovernmentApiError, SourceNotFoundError, UserInputError
from ecfr_mcp._pacing import FederalApiPacer
from ecfr_mcp._xml_cache import XmlCache


def _resp(status: int, text: str = "", json_data=None):
    return SimpleNamespace(
        status_code=status,
        text=text,
        content=text.encode("utf-8"),
        headers={},
        json=lambda: json_data,
    )


def test_raise_for_status_uses_tool_error_subclasses():
    for status, expected in (
        (400, UserInputError),
        (406, GovernmentApiError),
        (422, UserInputError),
        (403, GovernmentApiError),
        (404, SourceNotFoundError),
        (503, GovernmentApiError),
    ):
        with pytest.raises(expected) as exc_info:
            server._raise_for_status(_resp(status, "err"), "/api/test", None)
        assert isinstance(exc_info.value, ToolError)
        assert f"HTTP {status}" not in str(exc_info.value)
        if status in (403, 406):
            assert str(exc_info.value) == server.REFUSED_MESSAGE


@pytest.mark.asyncio
async def test_empty_xml_200_rejected_as_government_api_error(monkeypatch):
    class FakeClient:
        async def get(self, path, params=None, timeout=None):
            return _resp(200, "   \n\t  ")

    monkeypatch.setattr(server, "_get_client", lambda: FakeClient())
    monkeypatch.setattr(server._pacer, "configured_interval", lambda: 0)
    monkeypatch.setattr(server._xml_pacer, "configured_interval", lambda: 0)
    with pytest.raises(GovernmentApiError, match="unreadable response"):
        await server._get_xml_uncached("/api/versioner/v1/full/2026-10-29/title-48.xml", {"section": "15.305"})


@pytest.mark.asyncio
async def test_xml_cache_caches_html_named_entities():
    cache = XmlCache(ttl=60)
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return "<DIV8 N='15.305'><HEAD>Test</HEAD><P>Space&nbsp;and&nbsp;&eacute;.</P></DIV8>"

    first = await cache.get_or_fetch("k", fetch)
    second = await cache.get_or_fetch("k", fetch)
    assert first == second
    assert calls == 1
    assert cache.hits == 1


@pytest.mark.asyncio
async def test_defined_elsewhere_propagates_government_api_error_and_notes_404(monkeypatch):
    async def fake_search(path, params=None, timeout=None):
        return {
            "results": [
                {
                    "starts_on": "2026-01-01",
                    "hierarchy": {"title": "48", "chapter": "1", "part": "19", "section": "19.001"},
                    "headings": {"section": "Definitions."},
                }
            ]
        }

    monkeypatch.setattr(server, "_get_json", fake_search)

    async def fake_xml_429(path, params=None):
        raise GovernmentApiError("The government's eCFR API is limiting requests right now.")

    monkeypatch.setattr(server, "_get_xml", fake_xml_429)
    with pytest.raises(GovernmentApiError):
        await server._defined_elsewhere("widget", "2026-10-29")

    async def fake_xml_404(path, params=None):
        raise SourceNotFoundError("HTTP 404: Resource not found.")

    monkeypatch.setattr(server, "_get_xml", fake_xml_404)
    out = await server._defined_elsewhere("widget", "2026-10-29")
    assert out[0]["note"] == "not in force on 2026-10-29"


@pytest.mark.asyncio
async def test_compare_versions_omitted_table_summary_and_metadata_diffs(monkeypatch):
    async def fake_resolve(title):
        return "2026-10-29"

    async def fake_xml(path, params=None):
        if "/2025-01-01/" in path:
            return "<DIV8 N='15.305'><HEAD>15.305</HEAD><P>Same.</P><TABLE><TR><TD>Old</TD></TR></TABLE><CITA>[62 FR 1]</CITA></DIV8>"
        return "<DIV8 N='15.305'><HEAD>15.305</HEAD><P>Same.</P><TABLE><TR><TD>New</TD></TR></TABLE><CITA>[90 FR 2]</CITA></DIV8>"

    monkeypatch.setattr(server, "_resolve_date", fake_resolve)
    monkeypatch.setattr(server, "_get_xml", fake_xml)

    res = await server.compare_versions(
        section_id="15.305", date_before="2025-01-01", date_after="2026-10-29", changes_only=True
    )
    assert res["identical"] is False
    assert res["texts_omitted"] is True
    table_change = next(c for c in res["changes"] if c["change"] == "tables")
    assert table_change["before_count"] == 1
    assert table_change["after_count"] == 1
    assert "compare 'before' and 'after'" not in table_change["detail"]
    assert "full texts omitted" in table_change["detail"]
    cita_change = next(c for c in res["changes"] if c["change"] == "citations")
    assert cita_change == {"change": "citations", "before": ["[62 FR 1]"], "after": ["[90 FR 2]"]}


@pytest.mark.asyncio
async def test_only_current_title_isolation_truncation_and_missing_starts_on(monkeypatch):
    async def fake_all_versions(title_n, params):
        part = params.get("part")
        if title_n == 48 and part == "1":
            return (
                [
                    {"identifier": "1.1", "date": "2026-01-01", "issue_date": "2026-01-01", "removed": False},
                    {"identifier": "1.2", "date": "2026-01-01", "issue_date": "2026-01-01", "removed": False},
                ],
                {},
                True,
            )
        if title_n == 2 and part == "1":
            return ([{"identifier": "1.1", "date": "2025-01-01", "issue_date": "2025-01-01", "removed": False}], {}, True)
        if title_n == 48 and part == "99":
            return ([{"identifier": "99.1", "date": "2026-01-01", "issue_date": "2026-01-01", "removed": False}], {}, False)
        return ([], {}, True)

    monkeypatch.setattr(server, "_all_versions", fake_all_versions)
    data = {
        "results": [
            {"starts_on": "2026-01-01", "hierarchy": {"title": "48", "part": "1", "section": "1.1"}},
            {"starts_on": "2020-01-01", "hierarchy": {"title": "2", "part": "1", "section": "1.1"}},
            {"starts_on": "", "hierarchy": {"title": "48", "part": "1", "section": "1.2"}},
            {"starts_on": "2026-01-01", "hierarchy": {"title": "48", "part": "99", "section": "99.1"}},
        ]
    }
    res = await server._only_current(data)
    check = res["current_check"]
    assert len(check["superseded"]) == 1
    assert check["superseded"][0]["section"] == "1.1"
    assert check["older_copies_dropped"] == 0
    assert check["not_checked"] == 2
    assert sum(1 for r in res["results"] if r.get("current_check") == "not checked") == 2


@pytest.mark.asyncio
async def test_validation_fixes_and_roman_probe_resilience(monkeypatch):
    with pytest.raises(UserInputError, match="is in title 2, but lookup_far_clause reads Title 48"):
        await server.lookup_far_clause(section_id="2 CFR 200.320")
    with pytest.raises(UserInputError, match="is in title 2, but title_number is 48"):
        await server.get_corrections(section="2 CFR 200.320")
    with pytest.raises(UserInputError, match="252 is in Title 48 chapter 2"):
        await server.get_cfr_structure(title_number=48, chapter="1", part="252")
    with pytest.raises(UserInputError, match="15 is in Title 48 chapter 1"):
        await server.find_recent_changes(since_date="2026-01-01", chapter="2", part="15")
    with pytest.raises(UserInputError, match="252 is in Title 48 chapter 2"):
        await server.get_cfr_content(title_number=48, chapter="1", part="252", subpart="A")
    with pytest.raises(UserInputError, match=r"since_date \(2026-06-01\) is after until_date \(2025-01-01\)"):
        await server.get_version_history(section="15.305", since_date="2026-06-01", until_date="2025-01-01")
    with pytest.raises(UserInputError, match=r"last_modified_after \(2026-06-01\) is after last_modified_before \(2025-01-01\)"):
        await server.search_cfr(query="test", last_modified_after="2026-06-01", last_modified_before="2025-01-01")

    # Roman probe failure should not clobber a valid 0-result search
    async def fake_search(path, params=None, timeout=None):
        if params and params.get("hierarchy[chapter]") == "II":
            raise GovernmentApiError("The government's eCFR API isn't responding right now.")
        return {"results": [], "meta": {"total_count": 0}}

    monkeypatch.setattr(server, "_get_json", fake_search)
    res = await server.search_cfr(query="nothing", title=2, chapter="2", current_only=False)
    assert res["results"] == []


def test_pacing_read_state_warns_on_corrupt_json(tmp_path, caplog):
    bad = tmp_path / "state.json"
    bad.write_text("{corrupt", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        state = FederalApiPacer._read_state(bad)
    assert state == {}
    assert any("Corrupt pacing state" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_ecfr5_punctuation_only_definition_rejected():
    """ECFR-5: punctuation-only query term is rejected and produces no bogus mentions."""
    from ecfr_mcp import _definitions

    assert _definitions.find(["*Acquisition* means buying.", "Other paragraph."], "---")["mentions"] == []
    with pytest.raises(server.UserInputError, match="no words left"):
        await server.find_far_definition(term="---")


@pytest.mark.asyncio
async def test_ecfr6_search_cfr_validates_adopted_title_and_independent_chapter():
    """ECFR-6: search_cfr validates adopted cited title and checks part/subpart/section independently."""
    with pytest.raises(server.UserInputError, match="must be between 1 and 50"):
        await server.search_cfr(query="test", section="999 CFR 200.320")
    with pytest.raises(server.UserInputError, match="252.204-7012 is in Title 48 chapter 2"):
        await server.search_cfr(query="test", title=48, chapter="1", part="15", section="252.204-7012")


@pytest.mark.asyncio
async def test_ecfr7_admission_uses_wait_for_not_py311_timeout():
    """ECFR-7: _admission.py is Python 3.10 compatible (uses asyncio.wait_for, not asyncio.timeout)."""
    import asyncio
    import inspect
    from ecfr_mcp import _admission

    source = inspect.getsource(_admission)
    assert "asyncio.timeout" not in source
    assert "asyncio.wait_for" in source

    async def slow_app(scope, receive, send):
        await asyncio.sleep(5)

    app = _admission.AdmissionQueue(slow_app)
    app.request_timeout = 0.05
    sent = []
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": b"{}", "more_body": False}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)

    await app({"type": "http", "path": "/mcp", "method": "POST"}, receive, send)
    assert any(m.get("type") == "http.response.start" and m.get("status") == 504 for m in sent)
