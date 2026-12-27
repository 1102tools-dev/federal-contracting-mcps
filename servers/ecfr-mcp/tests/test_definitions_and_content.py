"""eCFR MCP: FAR/DFARS/COTS/COR/subtype definitions, Section 508 timelines, and content research regressions."""

# ===========================================================================
# Section: test_content_round2.py
# ===========================================================================

"""Realistic Round 2 definition research against saved authoritative eCFR text."""
import asyncio
from pathlib import Path

import pytest

import ecfr_mcp.server as srv


@pytest.mark.parametrize('term', [
    'contracting officer representative',
    "contracting officer's representative",
    'COR',
])
def test_cor_definition_and_followups_complete_from_far_2_101(monkeypatch, term):
    xml = (Path(__file__).parent / 'fixtures/ecfr_xml/t48_2.101.xml').read_text()

    async def resolve(title):
        return '2026-10-07'

    async def get_xml(path, params):
        assert params == {'section': '2.101'}
        return xml

    async def no_fallback(*args, **kwargs):
        pytest.fail('A FAR 2.101 definition must not be reported absent and searched elsewhere')

    monkeypatch.setattr(srv, '_resolve_date', resolve)
    monkeypatch.setattr(srv, '_get_xml', get_xml)
    monkeypatch.setattr(srv, '_get_json', no_fallback)
    result = asyncio.run(srv.find_far_definition(term))
    assert result['definition_count'] == 1
    definition = result['matches'][0]
    assert definition['kind'] == 'definition'
    assert definition['term'] == "Contracting officer's representative (COR)"
    assert 'designated and authorized in writing' in ' '.join(definition['context'])
    assert 'specific technical or administrative functions' in ' '.join(definition['context'])
    assert 'does not define' not in result['note']


def test_grant_comparison_hint_completes_the_historical_read(monkeypatch):
    import ast
    import re

    xml = '<DIV8 N="200.320" TYPE="SECTION"><HEAD>§ 200.320 Procurement methods.</HEAD><P>Grant recipients must document procurement procedures.</P></DIV8>'

    async def resolve(title):
        return '2026-10-07'

    async def get_xml(path, params):
        if 'title-2.xml' not in path:
            raise srv.SourceNotFoundError('eCFR has no such section.')
        return xml

    monkeypatch.setattr(srv, '_resolve_date', resolve)
    monkeypatch.setattr(srv, '_get_xml', get_xml)
    compared = asyncio.run(srv.compare_versions('200.320', '2024-09-30', '2024-10-01', title_number=2, changes_only=True))
    hint = re.search(r'get_cfr_content\(([^)]+)\)', compared['note']).group(1)
    call = ast.parse('get_cfr_content(' + hint.replace('...', "'2024-10-01'") + ')', mode='eval').body
    args = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords}
    read = asyncio.run(srv.get_cfr_content(**args))
    assert read['title'] == 2
    assert 'Grant recipients' in read['paragraphs'][0]


@pytest.mark.parametrize('filters,expected_ids', [
    ({'chapter': '1', 'part': '52'}, [4065]),
    ({'chapter': '2', 'section': '252.225-7035'}, [4313]),
    ({'chapter': '1', 'part': '52', 'section': '52.212-3'}, [4065]),
])
def test_correction_research_stays_within_requested_scope(monkeypatch, filters, expected_ids):
    import json
    data = json.loads((Path(__file__).parent / 'fixtures/ecfr_xml/corrections_scope_20261010.json').read_text())

    async def get_json(path, params):
        assert path == '/api/admin/v1/corrections.json'
        assert params == {'title': '48'}
        return data

    monkeypatch.setattr(srv, '_get_json', get_json)
    result = asyncio.run(srv.get_corrections(title_number=48, since_year=2024, **filters))
    assert [row['id'] for row in result['corrections']] == expected_ids
    assert result['count_filtered'] == len(expected_ids)


# ===========================================================================
# Section: test_content_round3.py
# ===========================================================================

"""Source-backed Section508 timeline and chronological pagination."""
import json
from pathlib import Path
import pytest
from ecfr_mcp import server as srv

@pytest.mark.asyncio
async def test_section508_history_chronology_and_followup_pages(monkeypatch):
    source=json.loads((Path(__file__).parent/'fixtures/history_508_round3.json').read_text())
    async def versions(*args,**kwargs):
        return source['content_versions'],source['meta'],True
    monkeypatch.setattr(srv,'_all_versions',versions)
    result=await srv.get_version_history(title_number=36,section='1194.1',per_page=20)
    expected=['2016-12-13','2017-01-18','2017-03-03','2017-03-21']
    assert [v['date'] for v in result['content_versions']]==expected
    pages=[await srv.get_version_history(title_number=36,section='1194.1',per_page=2,page=p) for p in [1,2]]
    assert [v['date'] for page in pages for v in page['content_versions']]==expected
    assert all(page['total_count']==4 and page['total_pages']==2 for page in pages)
    assert 'page=2' in pages[0]['note']


@pytest.mark.asyncio
async def test_compare_source_backed_2016_history_snapshot(monkeypatch):
    fixtures=Path(__file__).parent/'fixtures'
    requested=[]
    async def latest(*args):return '2026-10-07'
    async def text(path,params):
        day=path.split('/')[5]
        requested.append(day)
        return (fixtures/f'section508-{day}.xml').read_text()
    monkeypatch.setattr(srv,'_resolve_date',latest)
    monkeypatch.setattr(srv,'_get_xml',text)
    result=await srv.compare_versions(title_number=36,section_id='1194.1',date_before='2016-12-13',date_after='2017-01-18',changes_only=True)
    assert requested==['2016-12-13','2017-01-18']
    assert result['identical'] is False
    assert any('82 FR 5832' in str(c) for c in result['changes'])


# ===========================================================================
# Section: test_content_round4.py
# ===========================================================================

"""Legacy property-reference recovery, using exact current/history/old XML proof."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sys

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.mcpserver.exceptions import ToolError
import pytest

from ecfr_mcp import server as srv

FIXTURES = Path(__file__).parent / "fixtures"


class NoWait:
    @asynccontextmanager
    async def request_slot(self):
        yield self

    def observe_response(self, response):
        pass

    def raise_if_rate_limited(self, response, **kwargs):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["xml", "json"])
async def test_not_found_guidance_is_expected_and_runtimeerror_compatible(monkeypatch, kind):
    client = httpx.AsyncClient(base_url="https://www.ecfr.gov", transport=httpx.MockTransport(
        lambda request: httpx.Response(404, json={"error": "No matching content found."})
    ))
    monkeypatch.setattr(srv, "_get_client", lambda: client)
    monkeypatch.setattr(srv, "_pacer", NoWait())
    monkeypatch.setattr(srv, "_xml_pacer", NoWait())
    try:
        with pytest.raises(RuntimeError) as exc:
            if kind == "xml":
                await srv._get_xml_uncached("/api/versioner/v1/full/2026-10-07/title-41.xml", {"section": "102-75.45"})
            else:
                await srv._fetch_json("/api/versioner/v1/structure/2026-10-07/title-41.json", {"part": "102-75"}, 1)
        assert "in Title 41 as of 2026-10-07" in str(exc.value) and "get_version_history" in str(exc.value)
        assert "HTTP 404" not in str(exc.value) and "Request sent" not in str(exc.value)
        assert isinstance(exc.value, ToolError)
    finally:
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["xml", "json"])
async def test_server_failure_is_a_visible_government_message(monkeypatch, kind):
    client = httpx.AsyncClient(base_url="https://www.ecfr.gov", transport=httpx.MockTransport(
        lambda request: httpx.Response(503, text="upstream service unavailable")
    ))
    monkeypatch.setattr(srv, "_get_client", lambda: client)
    monkeypatch.setattr(srv, "_pacer", NoWait())
    monkeypatch.setattr(srv, "_xml_pacer", NoWait())
    try:
        with pytest.raises(RuntimeError) as exc:
            if kind == "xml":
                await srv._get_xml_uncached("/content", {})
            else:
                await srv._fetch_json("/structure", {}, 1)
        # RuntimeError-compatible for existing fallbacks, ToolError so it shows.
        assert isinstance(exc.value, ToolError)
        assert str(exc.value) == (
            "The government's eCFR API isn't responding right now (it answered with an error). "
            "This is on the government's side; try again in a few minutes."
        )
        assert "upstream" not in str(exc.value)
    finally:
        await client.aclose()


DRIVER = '''
from contextlib import asynccontextmanager
import json,os
from pathlib import Path
import httpx
import ecfr_mcp.server as srv
class NoWait:
 @asynccontextmanager
 async def request_slot(self):yield self
 def observe_response(self,response):pass
 def raise_if_rate_limited(self,response,**kwargs):pass
fixtures=Path(os.environ['ECFR_ROUND4_FIXTURES'])
def handle(request):
 path=request.url.path
 if path.endswith('/titles.json'):
  return httpx.Response(200,json={'titles':[{'number':41,'name':'Public Contracts and Property Management','up_to_date_as_of':'2026-10-07','latest_amended_on':'2025-12-16','latest_issue_date':'2025-12-16','reserved':False}]})
 if '/versions/' in path:
  return httpx.Response(200,json=json.loads((fixtures/'history_property_round4.json').read_text()))
 if '/structure/' in path:return httpx.Response(404,json={})
 if '/full/2025-12-15/' in path:
  return httpx.Response(200,text=(fixtures/'property-definition-2025-12-15.xml').read_text())
 return httpx.Response(404,json={'error':'No matching content found.'})
client=httpx.AsyncClient(base_url='https://www.ecfr.gov',transport=httpx.MockTransport(handle))
srv._get_client=lambda:client
srv._pacer=NoWait();srv._xml_pacer=NoWait()
srv.main()
'''


def test_stdio_legacy_reference_guidance_history_and_dated_recovery():
    """Only provider HTTP responses are captured; real tool/SDK/stdio paths run."""
    async def workflow():
        env = {**os.environ, "ECFR_ROUND4_FIXTURES": str(FIXTURES)}
        async with stdio_client(StdioServerParameters(command=sys.executable, args=["-c", DRIVER], env=env)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                missing = await session.call_tool("get_cfr_content", {"title_number": 41, "section": "102-75.45"})
                assert missing.is_error
                # 2026-12-21: a removed section says when it was removed and how to read its last text.
                assert "Section 102-75.45 was removed from Title 41 on 2025-12-16" in missing.content[0].text
                assert "pass date='2025-12-15'" in missing.content[0].text
                assert "HTTP 404" not in missing.content[0].text
                missing_part = await session.call_tool("get_cfr_structure", {"title_number": 41, "part": "102-75"})
                assert missing_part.is_error and "eCFR has no part 102-75 in Title 41" in missing_part.content[0].text
                assert "get_version_history" in missing_part.content[0].text
                history = await session.call_tool("get_version_history", {"title_number": 41, "section": "102-75.45"})
                assert not history.is_error
                data = history.structured_content or json.loads(history.content[0].text)
                assert any(v["removed"] and v["date"] == "2025-12-16" for v in data["content_versions"])
                recovered = await session.call_tool("get_cfr_content", {"title_number": 41, "section": "102-75.45", "date": "2025-12-15"})
                assert not recovered.is_error
                data = recovered.structured_content or json.loads(recovered.content[0].text)
                assert "Not utilized" in data["heading"] and "not occupied for current program purposes" in data["paragraphs"][0]
                removed = await session.call_tool("compare_versions", {"title_number": 41, "section_id": "102-75.45", "date_before": "2025-12-15", "date_after": "2025-12-16", "changes_only": True})
                assert not removed.is_error
                data = removed.structured_content or json.loads(removed.content[0].text)
                assert data["changes"] == [{"change": "section removed", "detail": "102-75.45 is not in the eCFR text on 2025-12-16; it is on 2025-12-15."}]
                assert data["texts_omitted"] is True
    asyncio.run(workflow())


# ===========================================================================
# Section: test_content_round5.py
# ===========================================================================

"""Ordinary subtype definition research against a saved official FAR excerpt."""
import asyncio
from pathlib import Path
import pytest
import ecfr_mcp.server as srv
from ecfr_mcp import _definitions

@pytest.mark.parametrize("term,ending", [
    ("individual surety", "entire penal amount of the bond."),
    ("corporate surety", "act as surety for others."),
    ("cosurety", "A limit of liability for each surety may be stated."),
])
def test_surety_subtype_definition_is_complete_without_false_absence(monkeypatch, term, ending):
    xml = (Path(__file__).parent / "fixtures/ecfr_xml/far-surety-20261007.xml").read_text()
    async def resolve(title):
        return "2026-10-07"
    async def get_xml(path, params):
        assert params == {"section": "2.101"}
        return xml
    async def no_fallback(*args, **kwargs):
        pytest.fail("A numbered FAR 2.101 definition must not be reported absent")
    monkeypatch.setattr(srv, "_resolve_date", resolve)
    monkeypatch.setattr(srv, "_get_xml", get_xml)
    monkeypatch.setattr(srv, "_get_json", no_fallback)
    result = asyncio.run(srv.find_far_definition(term))
    assert result["definition_count"] == 1
    match = result["matches"][0]
    assert match["kind"] == "definition"
    assert match["term"].lower() == term
    assert len(match["context"]) == 1
    assert match["context"][0].endswith(ending)
    assert "does not define" not in result["note"]


def test_whole_surety_definition_keeps_all_three_subtypes_and_mentions():
    xml = (Path(__file__).parent / "fixtures/ecfr_xml/far-surety-20261007.xml").read_text()
    paragraphs = srv._parse_xml_to_text(xml, "2026-10-07")["paragraphs"]
    result = _definitions.find(paragraphs, "surety")
    assert len(result["definitions"]) == 1
    assert result["definitions"][0]["context"] == paragraphs[:4]
    assert _definitions.find(paragraphs, "business entity")["definitions"] == []
    assert _definitions.find(paragraphs, "business entity")["mentions"]


def test_numbered_contract_conditions_are_not_named_definitions():
    paragraphs = ["*Arrangement* means a relationship satisfying these conditions:",
                  "(1) A long-term relationship is contemplated;",
                  "(2) The contractor is responsible for performance."]
    assert _definitions.find(paragraphs, "long-term relationship")["definitions"] == []
    assert _definitions.find(paragraphs, "contractor")["definitions"] == []


# ===========================================================================
# Section: test_cots_near_match.py
# ===========================================================================

"""Near-name COTS lookups retain the complete official FAR definition."""
import asyncio
from pathlib import Path

import pytest
from ecfr_mcp import _definitions
import ecfr_mcp.server as srv


@pytest.mark.parametrize('term', [
    'commercial off-the-shelf',
    'commercial off the shelf item',
    'commercially available off-the-shelf',
    'Define commercially available off the shelf',
    'inherently governmental',
])
def test_near_name_returns_complete_definition_without_false_negative(monkeypatch, term):
    xml = (Path(__file__).parent / 'fixtures/ecfr_xml/t48_2.101.xml').read_text()

    async def text(*args, **kwargs):
        return xml

    async def unexpected_search(*args, **kwargs):
        pytest.fail('A known 2.101 definition must not fall through to elsewhere search')

    monkeypatch.setattr(srv, '_get_xml', text)
    monkeypatch.setattr(srv, '_get_json', unexpected_search)
    canonical = ('inherently governmental function' if term == 'inherently governmental'
                 else 'commercially available off-the-shelf item')
    expected = asyncio.run(srv.find_far_definition(canonical, date='2026-10-07'))
    actual = asyncio.run(srv.find_far_definition(term, date='2026-10-07'))
    assert actual['definition_count'] == 1
    assert actual['matches'][0]['kind'] == 'definition'
    assert actual['matches'][0]['context'] == expected['matches'][0]['context']
    assert 'does not define' not in actual['note']
    assert 'defined_elsewhere' not in actual


def test_ambiguous_prefix_and_opposite_term_are_not_auto_matched():
    paragraphs = ['*Small business concern* means one.',
                  '*Small business subcontractor* means another.',
                  '*Unallowable cost* means a cost that is not allowable.']
    assert not _definitions.find(paragraphs, 'small business')['definitions']
    assert not _definitions.find(paragraphs, 'allowable cost')['definitions']


# ===========================================================================
# Section: test_e2e_20261010.py
# ===========================================================================

"""User-workflow regressions from the October 10 end-to-end audit."""
import asyncio
import pytest
import ecfr_mcp.server as srv


@pytest.fixture
def comparison_source(monkeypatch):
    calls = []
    async def latest(title):
        return "2026-10-07"
    async def xml(path, params=None):
        calls.append(path)
        if "2026-10-01" not in path:
            raise srv.SourceNotFoundError("eCFR has no such section.")
        return '<DIV8 N="15.305" TYPE="SECTION"><HEAD>15.305 Proposal evaluation.</HEAD><P>Evaluate proposals.</P></DIV8>'
    monkeypatch.setattr(srv, "_resolve_date", latest)
    monkeypatch.setattr(srv, "_get_xml", xml)
    return calls


@pytest.mark.parametrize("after", ["2026-10-10", "2099-01-01"])
def test_unavailable_snapshot_cannot_mean_section_removed(comparison_source, after):
    # Route through MCP's actual validation/handler pipeline. A date eCFR has no
    # text for yet is never asked for: only the newest text can show a removal.
    r = asyncio.run(srv.mcp.call_tool("compare_versions", {
        "section_id": "15.305", "date_before": "2026-10-01",
        "date_after": after, "changes_only": True,
    })).structured_content
    assert len(comparison_source) == 2 and not any(after in path for path in comparison_source)
    assert r["after"]["date"] == "2026-10-07"
    assert "is not in the eCFR text on 2026-10-07" in r["changes"][0]["detail"]
    assert r["note"].endswith(f"as of 2026-10-07, not {after}.")


@pytest.mark.parametrize("missing", ["before", "after"])
def test_changes_only_omits_text_for_added_and_removed_sections(monkeypatch, missing):
    async def latest(title):
        return "2026-10-07"
    async def xml(path, params=None):
        is_before = "2026-10-01" in path
        if is_before == (missing == "before"):
            raise srv.SourceNotFoundError("eCFR has no such section.")
        return '<DIV8 N="15.305" TYPE="SECTION"><HEAD>15.305 Proposal evaluation.</HEAD><P>Evaluate proposals.</P></DIV8>'
    monkeypatch.setattr(srv, "_resolve_date", latest)
    monkeypatch.setattr(srv, "_get_xml", xml)
    r = asyncio.run(srv.mcp.call_tool("compare_versions", {
        "section_id": "15.305", "date_before": "2026-10-01",
        "date_after": "2026-10-07", "changes_only": True,
    })).structured_content
    assert r["texts_omitted"] is True
    assert "paragraphs" not in r["before"] and "paragraphs" not in r["after"]
    assert r["changes"][0]["change"] == ("section added" if missing == "before" else "section removed")


@pytest.mark.parametrize("tool,args", [
    ("get_cfr_structure", {"part": "2 CFR 200"}),
    ("get_cfr_structure", {"subpart": "2 CFR 200.3"}),
    ("list_sections_in_part", {"part_number": "2 CFR 200"}),
    ("list_sections_in_part", {"part_number": "200", "subpart": "2 CFR 200.3"}),
    ("get_ancestry", {"subpart": "2 CFR 200.3"}),
    ("find_recent_changes", {"since_date": "2026-09-01", "part": "2 CFR 200"}),
])
def test_explicit_citation_title_is_never_silently_discarded(monkeypatch, tool, args):
    async def unexpected(*args, **kwargs):
        raise AssertionError("citation conflict must fail before any upstream lookup")
    monkeypatch.setattr(srv, "_get_json", unexpected)
    monkeypatch.setattr(srv, "_resolve_date", unexpected)
    with pytest.raises(Exception, match=("title=2" if tool == "find_recent_changes" else "title_number=2")):
        asyncio.run(srv.mcp.call_tool(tool, args))


def test_search_citation_error_names_the_actual_title_parameter():
    with pytest.raises(Exception, match="Pass title=2"):
        asyncio.run(srv.mcp.call_tool("search_cfr", {
            "query": "procurement", "title": 48, "part": "2 CFR 200",
        }))


def test_recent_changes_recovers_with_the_suggested_title(monkeypatch):
    seen = []
    async def versions(title, params):
        seen.append((title, params))
        return [], {}, True
    monkeypatch.setattr(srv, "_all_versions", versions)
    r = asyncio.run(srv.mcp.call_tool("find_recent_changes", {
        "since_date": "2026-09-01", "part": "2 CFR 200", "title": 2,
    })).structured_content
    assert r["title"] == 2 and r["part"] == "200"
    assert seen == [(2, {"issue_date[gte]": "2026-09-01", "part": "200"})]
