"""Acquisition.gov MCP: core 5-tool MCP pipeline, per-tool coverage, tool routing, and P3 stdio/HTTP smoke checks."""
from __future__ import annotations

# ===========================================================================
# Section: test_server.py
# ===========================================================================

import io
import time
from contextlib import asynccontextmanager

import httpx
import pytest
from pypdf import PdfWriter
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

import acquisition_gov_mcp.server as server
from acquisition_gov_mcp._errors import GovernmentApiError
from acquisition_gov_mcp._pacing import FederalApiPacer


def text_pdf(*pages: str) -> bytes:
    stream = io.BytesIO()
    pdf = canvas.Canvas(stream, pagesize=letter)
    for page in pages:
        y = 740
        for line in page.splitlines():
            pdf.drawString(72, y, line)
            y -= 16
        pdf.showPage()
    pdf.save()
    return stream.getvalue()


def blank_pdf() -> bytes:
    stream = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.write(stream)
    return stream.getvalue()


@pytest.fixture
def index_bytes(fixtures):
    return (fixtures / "rfo-index.html").read_bytes()


@pytest.fixture
def part_bytes(fixtures):
    return (fixtures / "rfo-part-10.html").read_bytes()


def test_tool_inventory_and_strict_schemas():
    tools = server.mcp._tool_manager.list_tools()
    assert {tool.name for tool in tools} == {
        "list_rfo_parts",
        "get_rfo_part",
        "list_rfo_agency_deviations",
        "get_rfo_agency_deviation",
        "get_rfo_guidance",
    }
    assert all(tool.fn_metadata.arg_model.model_config.get("extra") == "forbid" for tool in tools)


@pytest.mark.parametrize("part", [0, 54, "abc", "10.5"])
def test_invalid_parts(part):
    with pytest.raises(ValueError, match="part"):
        server._validate_part(part)


def test_url_allowlist_rejects_ssrf_and_hostile_forms():
    for url in (
        "http://www.acquisition.gov/path",
        "https://127.0.0.1/path",
        "https://169.254.169.254/latest/meta-data",
        "https://www.acquisition.gov.evil.test/path",
        "https://user@www.acquisition.gov/path",
        "https://www.acquisition.gov:443/path",
    ):
        with pytest.raises(ValueError):
            server._validated_url(url)


def test_parse_index_preserves_duplicate_and_multi_part_entries(index_bytes):
    parts = server._parse_index(index_bytes, server.RFO_INDEX_URL)
    assert [item["part"] for item in parts] == [10, 12]
    assert parts[0]["issuance_date"] == "2025-05-02"
    assert parts[0]["updated_date"] == "2025-08-15"
    gsa = [d for item in parts for d in item["agency_deviations"] if d["agency"].startswith("General")]
    assert len(gsa) == 3
    assert len({d["source_id"] for d in gsa}) == 1


@pytest.mark.asyncio
async def test_list_parts_filters_agency_and_date(monkeypatch, index_bytes):
    async def fake_fetch(url, **kwargs):
        return index_bytes, "text/html", server.RFO_INDEX_URL

    monkeypatch.setattr(server, "_fetch_bytes", fake_fetch)
    result = await server.list_rfo_parts(part=10, agency="services", updated_since="2025-01-01")
    assert result["count"] == 1
    assert result["results"][0]["agency_deviation_count"] == 2


@pytest.mark.asyncio
async def test_list_deviations_requires_filter_and_surfaces_ambiguity(monkeypatch, index_bytes):
    with pytest.raises(ValueError, match="filter"):
        await server.list_rfo_agency_deviations()

    async def fake_fetch(url, **kwargs):
        return index_bytes, "text/html", server.RFO_INDEX_URL

    monkeypatch.setattr(server, "_fetch_bytes", fake_fetch)
    result = await server.list_rfo_agency_deviations(part=10)
    assert result["count"] == 3
    assert any("duplicate" in warning for warning in result["warnings"])


@pytest.mark.asyncio
async def test_model_part_section_and_cursor(monkeypatch, part_bytes):
    async def fake_fetch(url, **kwargs):
        return part_bytes, "text/html", url

    monkeypatch.setattr(server, "_fetch_bytes", fake_fetch)
    result = await server.get_rfo_part(10, section="Model deviation", max_characters=1000)
    assert "Agencies should conduct market research" in result["content"]
    assert "Practitioner resources" not in result["content"]
    assert result["source_kind"] == "model_deviation"
    assert "not operative" in result["warnings"][0]
    with pytest.raises(ValueError, match="cursor"):
        await server.get_rfo_part(10, cursor="bad")


@pytest.mark.asyncio
async def test_guidance_heading_is_allowlisted(monkeypatch, fixtures):
    body = (fixtures / "rfo-guidance.html").read_bytes()

    async def fake_fetch(url, **kwargs):
        return body, "text/html", url

    monkeypatch.setattr(server, "_fetch_bytes", fake_fetch)
    result = await server.get_rfo_guidance("faq", heading="Agency adoption")
    assert "Model deviation text applies" in result["content"]
    assert "Other guidance" not in result["content"]
    assert result["source_kind"] == "nonregulatory_guidance"


def test_pdf_text_dates_applicability_and_page_limits():
    body = text_pdf(
        "Issued: August 1, 2025\nEffective Date: October 1, 2025\nApplicability: This deviation applies to solicitations issued on or after October 1, 2025.",
        "Expiration Date: October 1, 2027\nSecond page text.",
    )
    text, status, warnings, fields, total, end = server._read_pdf(body, page_start=1, page_end=2)
    assert status == "complete" and warnings == []
    assert "[Page 2]" in text and total == 2 and end == 2
    assert fields["effective_date"] == "2025-10-01"
    assert fields["expiration_date"] == "2027-10-01"
    assert "Page 1:" in fields["applicability_text"]
    with pytest.raises(ValueError, match="page_start"):
        server._read_pdf(body, page_start=3, page_end=None)


def test_image_only_and_malformed_pdf_are_metadata_only():
    _, status, warnings, _, total, _ = server._read_pdf(blank_pdf(), page_start=1, page_end=1)
    assert status == "unextractable" and total == 1
    assert any("scanned" in warning for warning in warnings)
    _, status, warnings, _, total, _ = server._read_pdf(b"not-a-pdf", page_start=1, page_end=1)
    assert status == "error" and total == 0 and warnings


@pytest.mark.asyncio
async def test_get_deviation_resolves_only_current_index(monkeypatch, index_bytes):
    pdf = text_pdf("Date: August 1, 2025\nApplicability: Applies to GSA solicitations.")
    parsed = server._parse_index(index_bytes, server.RFO_INDEX_URL)
    source_id = parsed[0]["agency_deviations"][0]["source_id"]

    async def fake_fetch(url, **kwargs):
        if url == server.RFO_INDEX_URL:
            return index_bytes, "text/html", server.RFO_INDEX_URL
        return pdf, "application/pdf", url

    monkeypatch.setattr(server, "_fetch_bytes", fake_fetch)
    result = await server.get_rfo_agency_deviation(source_id)
    assert result["text_extraction_status"] == "complete"
    assert "[Page 1]" in result["page_numbered_text"]
    assert result["far_parts"] == [10, 12]
    assert len(result["duplicate_index_entries"]) == 2
    assert result["text_truncated"] is False
    assert result["returned_characters"] == result["total_extracted_characters"]
    with pytest.raises(ValueError, match="not present"):
        await server.get_rfo_agency_deviation("agency-deviation-00000000000000000000")


@pytest.mark.asyncio
async def test_get_deviation_enforces_output_length_limit(monkeypatch, index_bytes):
    pdf = text_pdf("Date: August 1, 2025\n" + "Applicability: Applies to GSA solicitations.\n" * 20)
    parsed = server._parse_index(index_bytes, server.RFO_INDEX_URL)
    source_id = parsed[0]["agency_deviations"][0]["source_id"]

    async def fake_fetch(url, **kwargs):
        if url == server.RFO_INDEX_URL:
            return index_bytes, "text/html", server.RFO_INDEX_URL
        return pdf, "application/pdf", url

    monkeypatch.setattr(server, "_fetch_bytes", fake_fetch)
    monkeypatch.setattr(server, "MAX_OUTPUT_CHARACTERS", 100)
    result = await server.get_rfo_agency_deviation(source_id)
    assert result["text_truncated"] is True
    assert result["returned_characters"] == 100
    assert result["total_extracted_characters"] > result["returned_characters"]
    assert any("smaller page range" in warning for warning in result["warnings"])


class NoWaitPacer:
    """No waiting and no shared state, but the real RequestSlot wording."""

    @asynccontextmanager
    async def request_slot(self):
        from acquisition_gov_mcp._pacing import RequestSlot

        yield RequestSlot(now=time.time)


@pytest.mark.asyncio
async def test_hostile_redirect_is_rejected(monkeypatch):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(302, headers={"Location": "https://169.254.169.254/latest"})
    )
    client = httpx.AsyncClient(transport=transport, follow_redirects=False)
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_pacer", NoWaitPacer())
    with pytest.raises(server.GovernmentApiError, match="allowlist"):
        await server._fetch_bytes(server.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1000)
    await client.aclose()


@pytest.mark.asyncio
async def test_429_preserves_retry_after_without_retry(monkeypatch):
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "17"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_pacer", NoWaitPacer())
    with pytest.raises(GovernmentApiError) as excinfo:
        await server._fetch_bytes(server.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1000)
    assert str(excinfo.value) == (
        "The government's Acquisition.gov API is limiting requests right now. This is "
        "on the government's side. Try again in about 1 minute."
    )
    assert calls == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_content_type_and_size_limits(monkeypatch):
    responses = iter(
        [
            httpx.Response(200, headers={"Content-Type": "application/json"}, content=b"{}"),
            httpx.Response(200, headers={"Content-Type": "text/html", "Content-Length": "2000"}, content=b"x"),
        ]
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: next(responses)))
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_pacer", NoWaitPacer())
    with pytest.raises(RuntimeError, match="Content-Type"):
        await server._fetch_bytes(server.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1000)
    with pytest.raises(RuntimeError, match="exceeds"):
        await server._fetch_bytes(server.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1000)
    await client.aclose()


@pytest.mark.asyncio
async def test_python_transport_timeout_uses_bounded_curl_fallback(monkeypatch):
    def timeout_handler(request):
        raise httpx.ReadTimeout("fixture timeout", request=request)

    calls = []

    async def fake_curl(url, *, max_bytes):
        calls.append((url, max_bytes))
        return (
            httpx.Response(200, headers={"Content-Type": "text/html"}),
            b"<html><main>fallback</main></html>",
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler))
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_pacer", NoWaitPacer())
    monkeypatch.setattr(server, "_curl_once", fake_curl)
    monkeypatch.setattr(server.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(server, "_prefer_system_curl", False)
    body, content_type, _ = await server._fetch_bytes(
        server.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1000
    )
    assert body.endswith(b"</html>") and content_type == "text/html"
    assert calls == [(server.RFO_INDEX_URL, 1000)]
    assert server._prefer_system_curl is True
    await client.aclose()


def test_pacer_configuration_rejects_invalid_override(tmp_path):
    pacer = FederalApiPacer(
        bucket="www.acquisition.gov",
        default_interval=3,
        environment={"FEDERAL_API_MIN_INTERVAL_SECONDS": "nan"},
        pacing_dir=tmp_path,
    )
    with pytest.raises(RuntimeError, match="finite"):
        pacer.configured_interval()


# ===========================================================================
# Section: test_tool_paths.py
# ===========================================================================

"""P1/P2 SDK-path tests: metadata, pagination, filtering and input validation."""
import asyncio
import json

import pytest
import acquisition_gov_mcp.server as s
# (helpers defined above in this module)

@pytest.fixture
def sources(monkeypatch,fixtures):
    calls=[]
    async def fetch(url,**kw):
        calls.append(url)
        if url==s.RFO_INDEX_URL:body=(fixtures/'rfo-index.html').read_bytes();kind='text/html'
        elif 'far-overhaul-part-' in url:body=(fixtures/'rfo-part-10.html').read_bytes();kind='text/html'
        elif url.endswith('.pdf'):body=text_pdf('Issued: May 2, 2025\nEffective Date: June 1, 2025\nApplicability: applies to fixture solicitations.','Page two text.');kind='application/pdf'
        else:body=(fixtures/'rfo-guidance.html').read_bytes();kind='text/html'
        return body,kind,url
    monkeypatch.setattr(s,'_fetch_bytes',fetch)
    monkeypatch.setattr(s,'_pdf_slots',asyncio.Semaphore(1))
    return calls

async def call(name,args):
    result=await s.mcp.call_tool(name,args)
    assert not result.is_error
    return result.structured_content or json.loads(result.content[0].text)

@pytest.mark.p1
@pytest.mark.parametrize('name,args,field,expected',[
 ('list_rfo_parts',{'part':10},'count',1),
 ('get_rfo_part',{'part':10,'section':'Model deviation'},'source_kind','model_deviation'),
 ('list_rfo_agency_deviations',{'agency':'General Services'},'total_matches',3),
 ('get_rfo_guidance',{'resource':'faq','heading':'Agency adoption'},'source_kind','nonregulatory_guidance'),
 ('get_rfo_guidance',{'resource':'policy_and_guidance'},'agency','Acquisition.gov'),
 ('get_rfo_guidance',{'resource':'deviation_guidance'},'agency','FAR Council'),
])
async def test_success_via_actual_mcp_dispatch(sources,name,args,field,expected):
    result=await call(name,args)
    assert result[field]==expected
    assert len(result['content_sha256'])==64 and result['retrieved_at']
    assert result['source_url'].startswith('https://www.acquisition.gov/')

@pytest.mark.p1
async def test_pdf_lookup_merge_and_page_scope_via_mcp(sources):
    listing=await call('list_rfo_agency_deviations',{'agency':'General Services'})
    source=listing['results'][0]['source_id']
    result=await call('get_rfo_agency_deviation',{'source_id':source,'page_start':2,'page_end':2})
    assert result['far_parts']==[10,12]
    assert result['page_start']==result['page_end']==2
    assert '[Page 2]' in result['page_numbered_text'] and '[Page 1]' not in result['page_numbered_text']
    assert result['effective_date'] is None
    assert any('elsewhere' in w for w in result['warnings'])

@pytest.mark.p2
@pytest.mark.parametrize('name,args',[
 ('list_rfo_parts',{'part':0}),('list_rfo_parts',{'part':54}),
 ('list_rfo_parts',{'updated_since':'2025-02-30'}),('list_rfo_parts',{'updated_since':'yesterday'}),
 ('get_rfo_part',{'part':10,'section':' '}),('get_rfo_part',{'part':10,'cursor':'-1'}),
 ('get_rfo_part',{'part':10,'cursor':'9'*1000}),
 ('list_rfo_agency_deviations',{}),('list_rfo_agency_deviations',{'agency':' '}),
 ('list_rfo_agency_deviations',{'part':10,'limit':0}),('list_rfo_agency_deviations',{'part':10,'limit':251}),
 ('get_rfo_agency_deviation',{'source_id':'https://169.254.169.254/'}),
 ('get_rfo_agency_deviation',{'source_id':'agency-deviation-nope'}),
 ('get_rfo_agency_deviation',{'source_id':'agency-deviation-'+'0'*20,'page_start':0}),
 ('get_rfo_agency_deviation',{'source_id':'agency-deviation-'+'0'*20,'page_start':2,'page_end':1}),
 ('get_rfo_agency_deviation',{'source_id':'agency-deviation-'+'0'*20,'page_start':1,'page_end':26}),
 ('get_rfo_guidance',{'resource':'unknown'}),('get_rfo_guidance',{'resource':'faq','heading':' '}),
 ('get_rfo_guidance',{'resource':'faq','cursor':'bad'}),
])
async def test_invalid_inputs_rejected_before_network(sources,name,args):
    try:
        result=await s.mcp.call_tool(name,args)
        assert result.is_error
    except Exception as exc:
        assert type(exc).__name__ in {'ToolError', 'ValidationError'}
    assert sources==[]

@pytest.mark.p1
async def test_unknown_source_id_does_not_fetch_arbitrary_document(sources):
    with pytest.raises(Exception):await s.mcp.call_tool('get_rfo_agency_deviation',{'source_id':'agency-deviation-'+'0'*20})
    assert sources==[s.RFO_INDEX_URL]

@pytest.mark.p1
async def test_date_filter_retains_unknown_dates_with_explicit_warning(sources):
    result=await call('list_rfo_parts',{'updated_since':'2025-09-01'})
    assert [p['part'] for p in result['results']]==[12]
    assert any('without an update date' in w for w in result['warnings'])

@pytest.mark.p1
def test_cursor_round_trip_has_no_gaps_or_duplicates():
    text=('a\nβγδε ' * 500)
    chunks=[];cursor=None
    while True:
        result=s._chunk(text,cursor,1000);chunks.append(result['content']);cursor=result['next_cursor']
        if cursor is None:break
    assert ''.join(chunks)==text

@pytest.mark.p2
def test_ambiguous_heading_requires_specificity():
    node=s._main_content(b'<main><h2>Scope A</h2><p>a</p><h2>Scope B</h2><p>b</p></main>')
    with pytest.raises(ValueError,match='multiple headings'):s._extract_section(node,'Scope')

@pytest.mark.p2
def test_nested_list_and_table_content_not_duplicated():
    node=s._main_content(b'<main><h2>Scope</h2><ul><li>one<p>two</p></li></ul><table><tr><td><p>three</p></td></tr></table></main>')
    result=s._extract_section(node,'Scope')
    assert result.count('two')==result.count('three')==1


# ===========================================================================
# Section: test_per_tool.py
# ===========================================================================

"""Direct MCP-dispatch contracts: 13 additional scenarios for each public tool."""
import asyncio
import hashlib
import io
import json

import httpx
import pytest
from pypdf import PdfWriter

import acquisition_gov_mcp.server as s
# (helpers defined above in this module)
# (helpers defined above in this module)

TOOLS=['list_rfo_parts','get_rfo_part','list_rfo_agency_deviations','get_rfo_agency_deviation','get_rfo_guidance']

@pytest.fixture
def rig(monkeypatch,fixtures):
    data={'index':(fixtures/'rfo-index.html').read_bytes(),
          'part':(fixtures/'rfo-part-10.html').read_bytes(),
          'guidance':(fixtures/'rfo-guidance.html').read_bytes(),
          'pdf':text_pdf('Issued: May 2, 2025\nEffective: June 1, 2025\nExpires: July 1, 2027\nApplicability: Applies to test solicitations.','Second page.'),'calls':[]}
    async def fetch(url,**kw):
        data['calls'].append(url)
        key='index' if url==s.RFO_INDEX_URL else 'pdf' if url.endswith('.pdf') else 'part' if 'far-overhaul-part-' in url else 'guidance'
        return data[key], 'application/pdf' if key=='pdf' else 'text/html',url
    monkeypatch.setattr(s,'_fetch_bytes',fetch)
    monkeypatch.setattr(s,'_pdf_slots',asyncio.Semaphore(1))
    return data

def source_id(index):
    return s._parse_index(index,s.RFO_INDEX_URL)[0]['agency_deviations'][0]['source_id']

async def rejects(name,args):
    from mcp.server.mcpserver.exceptions import ToolError
    try:
        result=await s.mcp.call_tool(name,args)
    except ToolError:
        return
    assert result.is_error, 'tool incorrectly reported success'

@pytest.mark.p1
@pytest.mark.parametrize('tool',TOOLS)
@pytest.mark.parametrize('failure',['not_found','rate_limited','wrong_mime','hostile_redirect','network_timeout'])
async def test_each_tool_propagates_real_transport_failure(monkeypatch,fixtures,tool,failure):
    index=(fixtures/'rfo-index.html').read_bytes();requests=[]
    args={'list_rfo_parts':{'part':10},'get_rfo_part':{'part':10},'list_rfo_agency_deviations':{'part':10},'get_rfo_agency_deviation':{'source_id':source_id(index)},'get_rfo_guidance':{'resource':'faq'}}[tool]
    def handler(request):
        requests.append(str(request.url))
        if tool=='get_rfo_agency_deviation' and str(request.url)==s.RFO_INDEX_URL:
            return httpx.Response(200,headers={'Content-Type':'text/html'},content=index)
        if failure=='network_timeout':raise httpx.ReadTimeout('fixture timeout',request=request)
        if failure=='not_found':return httpx.Response(404,headers={'Content-Type':'text/html'},content=b'Not found')
        if failure=='rate_limited':return httpx.Response(429,headers={'Retry-After':'17'})
        if failure=='wrong_mime':return httpx.Response(200,headers={'Content-Type':'application/json'},content=b'{}')
        return httpx.Response(302,headers={'Location':'https://169.254.169.254/'})
    client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(s,'_client',client);monkeypatch.setattr(s,'_pacer',NoWaitPacer())
    monkeypatch.setattr(s,'_prefer_system_curl',False);monkeypatch.setattr(s.shutil,'which',lambda _:None)
    try:
        await rejects(tool,args)
        # A missing part page also reads the index, to name the parts that exist.
        assert len(requests)==(2 if tool=='get_rfo_agency_deviation' or (tool,failure)==('get_rfo_part','not_found') else 1)
        assert all('169.254' not in url for url in requests)
    finally:await client.aclose()

@pytest.mark.p2
@pytest.mark.parametrize('scenario',['unfiltered','no_agency_match','unlisted_part','agency_normalization','date_boundary','source_hash','unknown_date','no_applicability_inference'])
async def test_list_rfo_parts_contract(rig,scenario):
    args={'no_agency_match':{'agency':'Nonexistent Department'},'unlisted_part':{'part':53},'agency_normalization':{'agency':' GENERAL   SERVICES '},'date_boundary':{'updated_since':'2025-08-15'},'unknown_date':{'part':12}}.get(scenario,{})
    result=await call('list_rfo_parts',args)
    if scenario=='unfiltered':assert [p['part'] for p in result['results']]==[10,12] and [p['agency_deviation_count'] for p in result['results']]==[3,1]
    elif scenario in {'no_agency_match','unlisted_part'}:assert result['count']==0 and result['results']==[]
    elif scenario=='agency_normalization':assert [p['agency_deviation_count'] for p in result['results']]==[2,1]
    elif scenario=='date_boundary':assert [p['part'] for p in result['results']]==[10,12]
    elif scenario=='source_hash':assert result['content_sha256']==hashlib.sha256(rig['index']).hexdigest()
    elif scenario=='unknown_date':assert result['results'][0]['updated_date'] is None and result['results'][0]['issuance_date']=='2025-06-01'
    else:assert all('effective_date' not in p and 'applicability_text' not in p and p['source_kind']=='model_deviation' for p in result['results']) and result['warnings']

@pytest.mark.p2
@pytest.mark.parametrize('scenario',['full_text','subsection','missing_section','cursor_past_end','pagination','max_chunk','dates','missing_title'])
async def test_get_rfo_part_contract(rig,scenario):
    args={'part':10}
    if scenario=='subsection':args['section']='10.001'
    if scenario=='missing_section':args['section']='No such section'
    if scenario=='cursor_past_end':args['cursor']='999999'
    if scenario in {'pagination','max_chunk'}:
        rig['part']=b'<main><h1>FAR Overhaul Part 10</h1><p>'+('alpha beta ' * 5000).encode()+b'</p></main>'
        args['max_characters']=1000 if scenario=='pagination' else 40000
    if scenario=='missing_title':rig['part']=b'<main><p>Temporary service page</p></main>'
    if scenario in {'missing_section','cursor_past_end','missing_title'}:
        await rejects('get_rfo_part',args);return
    result=await call('get_rfo_part',args)
    if scenario=='full_text':assert 'Practitioner resources' in result['content'] and 'Site navigation' not in result['content'] and 'Footer' not in result['content']
    elif scenario=='subsection':assert '10.001' in result['content'] and 'Practitioner resources' not in result['content'] and 'Agencies should' not in result['content']
    elif scenario=='pagination':
        chunks=[result['content']]
        while result['next_cursor']:
            args['cursor']=result['next_cursor'];result=await call('get_rfo_part',args);chunks.append(result['content'])
        expected='FAR Overhaul Part 10\n'+('alpha beta '*5000).strip()
        assert ''.join(chunks)==expected
    elif scenario=='max_chunk':assert len(result['content'])==40000 and result['next_cursor']=='40000'
    else:assert result['issuance_date']=='2025-05-02' and result['updated_date']=='2025-08-15' and result['effective_date'] is None and result['applicability_text'] is None

@pytest.mark.p2
@pytest.mark.parametrize('scenario',['limit_one','limit_max','combined_filters','no_match','normalized_agency','duplicate_order','metadata_only','cross_part_id'])
async def test_list_rfo_agency_deviations_contract(rig,scenario):
    args={'part':10}
    if scenario=='limit_one':args['limit']=1
    if scenario=='limit_max':args={'agency':'Administration','limit':250}
    if scenario=='combined_filters':args['agency']='Aeronautics'
    if scenario=='no_match':args['agency']='Nonexistent Department'
    if scenario=='normalized_agency':args={'agency':' GENERAL   SERVICES '}
    if scenario=='cross_part_id':args={'agency':'General Services'}
    result=await call('list_rfo_agency_deviations',args)
    if scenario=='limit_one':assert result['count']==1 and result['total_matches']==3 and any('truncated' in w for w in result['warnings'])
    elif scenario=='limit_max':assert result['count']==result['total_matches']==4 and not any('truncated' in w for w in result['warnings'])
    elif scenario=='combined_filters':assert result['count']==1 and 'Aeronautics' in result['results'][0]['agency'] and result['results'][0]['far_parts']==[10]
    elif scenario=='no_match':assert result['count']==result['total_matches']==0
    elif scenario=='normalized_agency':assert result['count']==3
    elif scenario=='duplicate_order':assert [d['index_occurrence'] for d in result['results']]==[1,2,3] and result['results'][0]['source_id']==result['results'][1]['source_id']
    elif scenario=='metadata_only':assert all(d['content_sha256'] is None and d['effective_date'] is None and d['text_extraction_status']=='not_retrieved' for d in result['results']) and len(rig['calls'])==1
    else:assert len({d['source_id'] for d in result['results']})==1 and {p for d in result['results'] for p in d['far_parts']}=={10,12}

@pytest.mark.p2
@pytest.mark.parametrize('scenario',['default_pages','maximum_pages','encrypted','blank','malformed','partially_extractable','document_fields','past_last_page'])
async def test_get_rfo_agency_deviation_contract(rig,scenario):
    args={'source_id':source_id(rig['index'])}
    if scenario in {'default_pages','maximum_pages'}:rig['pdf']=text_pdf(*[f'Page text {i}' for i in range(1,31)])
    if scenario=='maximum_pages':args['page_end']=25
    if scenario=='encrypted':
        writer=PdfWriter();writer.add_blank_page(width=100,height=100);writer.encrypt('secret');out=io.BytesIO();writer.write(out);rig['pdf']=out.getvalue()
    if scenario=='blank':rig['pdf']=blank_pdf()
    if scenario=='malformed':rig['pdf']=b'not-a-pdf'
    if scenario=='partially_extractable':rig['pdf']=text_pdf('Readable first page','')
    if scenario=='past_last_page':args['page_start']=10
    result=await call('get_rfo_agency_deviation',args)
    if scenario in {'default_pages','maximum_pages'}:
        end=10 if scenario=='default_pages' else 25
        assert result['total_pages']==30 and result['page_end']==end and f'[Page {end}]' in result['page_numbered_text'] and f'[Page {end+1}]' not in result['page_numbered_text'] and any('elsewhere' in w for w in result['warnings'])
    elif scenario in {'encrypted','blank','malformed','partially_extractable','past_last_page'}:
        expected={'encrypted':'encrypted','blank':'unextractable','malformed':'error','partially_extractable':'partial','past_last_page':'error'}[scenario]
        assert result['text_extraction_status']==expected and result['warnings'] and result['content_sha256']==hashlib.sha256(rig['pdf']).hexdigest()
    else:assert result['issuance_date']=='2025-05-02' and result['effective_date']=='2025-06-01' and result['expiration_date']=='2027-07-01' and result['applicability_text'].startswith('Page 1:')

@pytest.mark.p2
@pytest.mark.parametrize('scenario',['all_html','missing_html_heading','html_pagination','pdf_heading','missing_pdf_heading','encrypted_pdf','pdf_page_cap','pdf_document_fields'])
async def test_get_rfo_guidance_contract(rig,scenario):
    args={'resource':'faq' if scenario in {'all_html','missing_html_heading','html_pagination'} else 'deviation_guidance'}
    if scenario=='missing_html_heading':args['heading']='No such heading'
    if scenario=='html_pagination':rig['guidance']=b'<main><h1>FAQ</h1><p>'+b'test '*10000+b'</p></main>'
    if scenario=='pdf_heading':rig['pdf']=text_pdf('Introductory text\nRequested heading\nRelevant text');args['heading']='Requested heading'
    if scenario=='missing_pdf_heading':args['heading']='No such heading'
    if scenario=='encrypted_pdf':
        writer=PdfWriter();writer.add_blank_page(width=100,height=100);writer.encrypt('secret');out=io.BytesIO();writer.write(out);rig['pdf']=out.getvalue()
    if scenario=='pdf_page_cap':rig['pdf']=text_pdf(*[f'Page text {i}' for i in range(1,31)])
    if scenario in {'missing_html_heading','missing_pdf_heading'}:
        await rejects('get_rfo_guidance',args);return
    result=await call('get_rfo_guidance',args)
    assert result['source_kind']=='nonregulatory_guidance' and any('not codified' in w for w in result['warnings'])
    if scenario=='all_html':assert 'Agency adoption' in result['content'] and 'Other guidance' in result['content']
    elif scenario=='html_pagination':
        chunks=[result['content']]
        while result['next_cursor']:
            args['cursor']=result['next_cursor'];result=await call('get_rfo_guidance',args);chunks.append(result['content'])
        assert ''.join(chunks)=='FAQ\n'+('test '*10000).strip()
    elif scenario=='pdf_heading':assert result['content'].startswith('Requested heading') and 'Introductory' not in result['content']
    elif scenario=='encrypted_pdf':assert result['text_extraction_status']=='encrypted' and result['content']==''
    elif scenario=='pdf_page_cap':assert result['total_pages']==30 and '[Page 25]' in result['content'] and '[Page 30]' in result['content'] and not any('elsewhere' in w for w in result['warnings'])
    else:assert result['agency']=='FAR Council' and result['issuance_date']=='2025-05-02' and result['effective_date']=='2025-06-01' and result['far_parts']==[]

@pytest.mark.p1
async def test_get_rfo_part_accepts_actual_large_part52_and_paginates(monkeypatch,fixtures):
    import gzip
    raw=gzip.decompress((fixtures/'rfo-part-52-2026-09-13.html.gz').read_bytes())
    async def fetch(url,**kw):return raw,'text/html',url
    monkeypatch.setattr(s,'_fetch_bytes',fetch)
    first=await call('get_rfo_part',{'part':52,'max_characters':1000})
    assert first['far_parts']==[52] and first['text_extraction_status']=='complete'
    assert first['content_sha256']==hashlib.sha256(raw).hexdigest() and first['next_cursor']=='1000'
    second=await call('get_rfo_part',{'part':52,'max_characters':1000,'cursor':first['next_cursor']})
    assert second['cursor']=='1000' and second['content']!=first['content'] and second['content_sha256']==first['content_sha256']

@pytest.mark.p1
async def test_get_deviation_extracts_actual_nsf_part1_pdf(rig,fixtures):
    rig['pdf']=(fixtures/'nsf-part1-2026-09-13.pdf').read_bytes()
    result=await call('get_rfo_agency_deviation',{'source_id':source_id(rig['index']),'page_start':1,'page_end':2})
    assert result['total_pages']==3 and result['text_extraction_status']=='complete'
    assert '[Page 2]' in result['page_numbered_text'] and result['returned_characters']>3000
    assert result['content_sha256']==hashlib.sha256(rig['pdf']).hexdigest()


# ===========================================================================
# Section: test_smoke.py
# ===========================================================================

"""P3 real process/HTTP smoke checks, with no external-source requests."""
import os
import sys
from importlib.resources import files

import pytest
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from starlette.testclient import TestClient

from acquisition_gov_mcp import __version__
from acquisition_gov_mcp.http import create_app


@pytest.mark.p3
async def test_real_stdio_startup_catalog_validation_and_shutdown():
    params=StdioServerParameters(command=sys.executable,args=['-m','acquisition_gov_mcp.server'])
    with open(os.devnull,'w') as errors:
        async with stdio_client(params,errlog=errors) as streams:
            async with ClientSession(*streams,read_timeout_seconds=10) as client:
                init=await client.initialize()
                assert init.server_info.name=='acquisition-gov'
                assert init.server_info.version==__version__
                result=await client.list_tools()
                assert len(result.tools)==5
                invalid=await client.call_tool('get_rfo_part',{'part':0})
                assert invalid.is_error


@pytest.mark.p3
def test_worker_module_is_packaged():
    package=files('acquisition_gov_mcp')
    assert package.joinpath('_pdf_worker.py').is_file()
    assert package.joinpath('_pdf.py').is_file()


@pytest.mark.p3
def test_http_protocol_methods_and_errors_are_structured():
    headers={'Host':'localhost:8080','Accept':'application/json, text/event-stream'}
    with TestClient(create_app()) as client:
        result=client.post('/mcp',headers=headers,json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'get_rfo_part','arguments':{'part':0}}})
        assert result.status_code==200
        assert result.json()['result']['isError'] is True
        assert client.post('/mcp',headers=headers,content='{broken json').status_code in (400,422)
        assert client.get('/health').json()['tools']==5
