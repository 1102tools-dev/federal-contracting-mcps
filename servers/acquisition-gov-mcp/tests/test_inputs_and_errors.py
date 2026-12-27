"""Acquisition.gov MCP: boundary validation, forgiving inputs, clear error messages, and section/heading navigation."""

# ===========================================================================
# Section: test_boundaries.py
# ===========================================================================

"""P0 security/resource boundaries and P1 transport parity, all offline."""
import asyncio
import io
from pathlib import Path

import httpx
import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject

import acquisition_gov_mcp.server as s
from test_server import NoWaitPacer, text_pdf

@pytest.mark.p0
@pytest.mark.parametrize('url',[
 'http://www.acquisition.gov/x','https://127.0.0.1/','https://[::1]/',
 'https://169.254.169.254/latest/meta-data','https://www.acquisition.gov.evil.test/',
 'https://user:pass@www.acquisition.gov/','https://www.acquisition.gov:443/',
 'https://www.acquisition.gov:0/','file:///etc/passwd','data:text/html,test',
 'https://www.acquisition.gov%2e.evil.test/','https://www.acquisition.gov\\@evil.test/',
 'https://www.acquisition.gov:bad/','https://evil.test/#https://www.acquisition.gov/',
])
async def test_forbidden_initial_url_never_opens_transport(monkeypatch,url):
    calls=[]
    def client():calls.append(1);raise AssertionError('must not access transport')
    monkeypatch.setattr(s,'_get_client',client)
    with pytest.raises(ValueError):await s._fetch_bytes(url,allowed_types=('text/html',),max_bytes=100)
    assert not calls

@pytest.mark.p1
@pytest.mark.parametrize('use_curl',[False,True])
@pytest.mark.parametrize('status,headers,expect',[
 (200,{'Content-Type':'text/html'},None),
 (404,{'Content-Type':'text/html'},'HTTP 404 for this page'),
 (503,{'Content-Type':'text/html'},r'\(error 503\)'),
 (429,{'Retry-After':'19'},'limiting requests right now'),
 (302,{},'without Location'),
 (200,{'Content-Type':'text/html-extra'},'Content-Type'),
 (200,{'Content-Type':'text/html','Content-Encoding':'br'},'compressed'),
])
async def test_both_transports_enforce_same_response_policy(monkeypatch,use_curl,status,headers,expect):
    calls=[]
    def response():return httpx.Response(status,headers=headers)
    async def curl(url,**kw):calls.append(url);return response(),b''
    def handler(req):calls.append(str(req.url));return response()
    client=httpx.AsyncClient(transport=httpx.MockTransport(handler),follow_redirects=False)
    monkeypatch.setattr(s,'_pacer',NoWaitPacer());monkeypatch.setattr(s,'_client',client)
    monkeypatch.setattr(s,'_prefer_system_curl',use_curl);monkeypatch.setattr(s,'_curl_once',curl)
    monkeypatch.setattr(s.shutil,'which',lambda n:'/usr/bin/curl')
    try:
        if expect:
            with pytest.raises(RuntimeError,match=expect):await s._fetch_bytes(s.RFO_INDEX_URL,allowed_types=('text/html',),max_bytes=100)
        else:assert (await s._fetch_bytes(s.RFO_INDEX_URL,allowed_types=('text/html',),max_bytes=100))[1]=='text/html'
        assert len(calls)==1
    finally:await client.aclose()

@pytest.mark.p0
@pytest.mark.parametrize('use_curl',[False,True])
async def test_redirect_allowlist_and_chain_limit_for_both_transports(monkeypatch,use_curl):
    calls=[];locations=['/safe','https://169.254.169.254/']
    def response():return httpx.Response(302,headers={'Location':locations[min(len(calls)-1,len(locations)-1)]})
    async def curl(url,**kw):calls.append(url);return response(),b''
    def handler(req):calls.append(str(req.url));return response()
    client=httpx.AsyncClient(transport=httpx.MockTransport(handler),follow_redirects=False)
    monkeypatch.setattr(s,'_pacer',NoWaitPacer());monkeypatch.setattr(s,'_client',client)
    monkeypatch.setattr(s,'_prefer_system_curl',use_curl);monkeypatch.setattr(s,'_curl_once',curl)
    monkeypatch.setattr(s.shutil,'which',lambda n:'/usr/bin/curl')
    try:
        with pytest.raises(s.GovernmentApiError,match='allowlist'):await s._fetch_bytes(s.RFO_INDEX_URL,allowed_types=('text/html',),max_bytes=100)
        assert len(calls)==2 and all('169.254' not in url for url in calls)
        calls.clear();locations[:]=['/loop']
        with pytest.raises(RuntimeError,match='redirect limit'):await s._fetch_bytes(s.RFO_INDEX_URL,allowed_types=('text/html',),max_bytes=100)
        assert len(calls)==s.MAX_REDIRECTS+1
    finally:await client.aclose()

@pytest.mark.p0
@pytest.mark.parametrize('body',[b'<div>'*129+b'x'+b'</div>'*129,b'<br>'*75001,b'<div a="'+b'x'*16385+b'">'],ids=['depth','tag_count','tag_size'])
def test_html_complexity_limits(body):
    with pytest.raises(RuntimeError,match='limit'):s._main_content(body)

@pytest.mark.p0
async def test_chunked_body_aborts_before_unbounded_buffering():
    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'12345';yield b'67890';raise AssertionError('reader continued beyond limit')
    response=httpx.Response(200,stream=Stream())
    with pytest.raises(RuntimeError,match='exceeds'):await s._bounded_httpx_body(response,max_bytes=7)
    await response.aclose()

@pytest.mark.p0
async def test_pdf_large_decoded_stream_is_rejected_in_isolated_parser():
    writer=PdfWriter();page=writer.add_blank_page(width=100,height=100)
    stream=DecodedStreamObject();stream.set_data(b'0 0 m\n'*400_000)
    page[NameObject('/Contents')]=writer._add_object(stream.flate_encode())
    output=io.BytesIO();writer.write(output)
    result=await s._read_pdf_safely(output.getvalue(),page_start=1,page_end=1)
    assert result[1] in {'unextractable','error'} and result[2]

class FakeProcess:
    def __init__(self,output=b'',wait=False):
        self.output=output;self.block=wait;self.returncode=None;self.killed=False
        class Stream:
            async def read(self,n):await asyncio.Event().wait()
        self.stdout=Stream();self.stderr=Stream()
    async def communicate(self,*args):
        if self.block:await asyncio.Event().wait()
        self.returncode=0;return self.output,b''
    def kill(self):self.killed=True;self.returncode=-9
    async def wait(self):return self.returncode

@pytest.mark.p0
@pytest.mark.parametrize('oversized_stream',['body','metadata'])
async def test_curl_stream_limits_kill_process_before_reading_more(monkeypatch,oversized_stream):
    proc=FakeProcess()
    class OversizedStream:
        async def read(self,n):
            if getattr(self,'read_once',False):
                raise AssertionError('continued reading after size limit')
            self.read_once=True
            return b'x'*(101 if oversized_stream=='body' else 8193)
    if oversized_stream=='body':proc.stdout=OversizedStream()
    else:proc.stderr=OversizedStream()
    async def spawn(*a,**kw):return proc
    monkeypatch.setattr(asyncio,'create_subprocess_exec',spawn)
    monkeypatch.setattr(s.shutil,'which',lambda n:'/usr/bin/curl')
    with pytest.raises(RuntimeError,match='exceeds'):
        await s._curl_once(s.RFO_INDEX_URL,max_bytes=100)
    assert proc.killed

@pytest.mark.p0
@pytest.mark.parametrize('target',['pdf','curl'])
async def test_parser_and_curl_subprocesses_are_killed_on_cancellation(monkeypatch,target):
    proc=FakeProcess(wait=True);started=asyncio.Event()
    async def spawn(*a,**kw):started.set();return proc
    monkeypatch.setattr(asyncio,'create_subprocess_exec',spawn)
    monkeypatch.setattr(s.shutil,'which',lambda n:'/usr/bin/curl')
    monkeypatch.setattr(s,'_pdf_slots',asyncio.Semaphore(1))
    coro=s._read_pdf_safely(b'pdf',page_start=1,page_end=1) if target=='pdf' else s._curl_once(s.RFO_INDEX_URL,max_bytes=100)
    task=asyncio.create_task(coro);await started.wait();task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    assert proc.killed

@pytest.mark.p0
async def test_pdf_deadline_returns_explicit_failure_and_kills_worker(monkeypatch):
    proc=FakeProcess(wait=True)
    async def spawn(*a,**kw):return proc
    monkeypatch.setattr(asyncio,'create_subprocess_exec',spawn);monkeypatch.setattr(s,'MAX_PDF_PARSE_SECONDS',.01)
    monkeypatch.setattr(s,'_pdf_slots',asyncio.Semaphore(1))
    result=await s._read_pdf_safely(b'pdf',page_start=1,page_end=1)
    assert result[1]=='error' and 'time budget' in result[2][0] and proc.killed

@pytest.mark.p0
async def test_pdf_only_one_worker_runs_at_a_time(monkeypatch):
    procs=[];release=asyncio.Event()
    class Proc(FakeProcess):
        async def communicate(self,*a):await release.wait();return await super().communicate(*a)
    async def spawn(*a,**kw):p=Proc(b'["","unextractable",[],{},0,0]');procs.append(p);return p
    monkeypatch.setattr(asyncio,'create_subprocess_exec',spawn);monkeypatch.setattr(s,'_pdf_slots',asyncio.Semaphore(1))
    tasks=[asyncio.create_task(s._read_pdf_safely(b'pdf',page_start=1,page_end=1)) for _ in range(4)]
    await asyncio.sleep(.01);assert len(procs)==1
    release.set();await asyncio.gather(*tasks);assert len(procs)==4

@pytest.mark.p2
@pytest.mark.parametrize('output',[b'not-json',b'x'*(2*1024*1024+1)],ids=['invalid_json','oversized_output'])
async def test_invalid_worker_results_fail_explicitly(monkeypatch,output):
    async def spawn(*a,**kw):return FakeProcess(output)
    monkeypatch.setattr(asyncio,'create_subprocess_exec',spawn);monkeypatch.setattr(s,'_pdf_slots',asyncio.Semaphore(1))
    assert (await s._read_pdf_safely(b'pdf',page_start=1,page_end=1))[1]=='error'


# ===========================================================================
# Section: test_forgiving_inputs.py
# ===========================================================================

"""get_rfo_part corrects slightly-off inputs instead of failing: max_characters
outside its range, section citations with prefixes or paragraph cites, a
section from another part, and a part with no page. Real misses stay errors."""
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import acquisition_gov_mcp.server as s
from acquisition_gov_mcp._errors import GovernmentApiError
from test_server import call, sources  # noqa: F401  (pytest fixture)

POLICY = "10.001 Policy\nThis is fixture model text, not codified FAR text."


async def error_text(name, args):
    """The tool error the user sees, however the SDK reports it."""
    try:
        result = await s.mcp.call_tool(name, args)
    except ToolError as exc:
        return str(exc)
    assert result.is_error, "tool incorrectly reported success"
    return result.content[0].text


@pytest.mark.p2
@pytest.mark.parametrize("value,used", [(300, 1000), (999, 1000), (40001, 40000), (100000, 40000), (-5, 1000)])
async def test_max_characters_outside_range_is_clamped_with_warning(sources, value, used):
    result = await call("get_rfo_part", {"part": 10, "max_characters": value})
    assert 0 < len(result["content"]) <= used
    assert f"max_characters {value} is outside 1000 through 40000; {used} was used." in result["warnings"]


@pytest.mark.p2
@pytest.mark.parametrize("value", [1000, 20000, 40000])
async def test_max_characters_in_range_has_no_warning(sources, value):
    result = await call("get_rfo_part", {"part": 10, "max_characters": value})
    assert not any("max_characters" in w for w in result["warnings"])


@pytest.mark.p1
@pytest.mark.parametrize("query", [
    "10.001(a)(2)", "10.001 (a)", "FAR 10.001(b)(1)(i)", "far part 10.001", "48 CFR 10.001",
    "48 C.F.R. § 10.001(c)", "§10.001(a)", "§§ 10.001", "Section 10.001.", "FAR §10.001",
])
async def test_section_citation_resolves_its_base_section(sources, query):
    result = await call("get_rfo_part", {"part": 10, "section": query})
    assert result["content"] == POLICY
    assert result["section"] == query
    assert not any("was read instead" in w for w in result["warnings"])


@pytest.mark.p2
@pytest.mark.parametrize("query,number", [
    ("15.305(a)(2)", "15.305"), ("52.212-4(c)", "52.212-4"), ("FAR 19.1505(b)", "19.1505"),
    ("  48  cfr   52.204-27 ", "52.204-27"), ("15.305 Proposal evaluation", None), ("Subpart 15.3", None),
    ("15.30", None), ("FAR Part 15", None),
])
def test_section_number_parses_citations_only(query, number):
    assert s._section_number(query) == number


@pytest.mark.p1
async def test_section_from_another_part_reads_that_part(sources):
    result = await call("get_rfo_part", {"part": 15, "section": "FAR 10.001(a)"})
    assert sources[-1].endswith("/far-overhaul-part-10")
    assert result["far_parts"] == [10] and result["content"] == POLICY
    assert "Section 10.001 is in FAR part 10, so part 10 was read instead of part 15." in result["warnings"]


@pytest.mark.p1
async def test_real_section_miss_stays_an_error(sources):
    assert (await error_text("get_rfo_part", {"part": 10, "section": "10.999(a)"})).endswith(
        "section '10.999(a)' was not found in the official source (searched for section 10.999).")
    # A part number outside 1-53 is not followed; the requested part is searched.
    assert (await error_text("get_rfo_part", {"part": 10, "section": "99.101"})).endswith(
        "section '99.101' was not found in the official source.")
    assert all(url.endswith("/far-overhaul-part-10") for url in sources)


def missing_part_fetch(fixtures, calls, index_ok=True):
    async def fetch(url, **kw):
        calls.append(url)
        if url == s.RFO_INDEX_URL and index_ok:
            return (fixtures / "rfo-index.html").read_bytes(), "text/html", url
        raise GovernmentApiError("Acquisition.gov returned HTTP 404 for this page.")
    return fetch


@pytest.mark.p1
async def test_part_without_page_names_the_parts_that_exist(monkeypatch, fixtures):
    calls = []
    monkeypatch.setattr(s, "_fetch_bytes", missing_part_fetch(fixtures, calls))
    assert (await error_text("get_rfo_part", {"part": 21})).endswith(
        "FAR part 21 has no RFO model page on Acquisition.gov. "
        "Parts with model pages in the official RFO index: 10, 12.")
    assert calls == [f"{s.RFO_INDEX_URL}/far-overhaul-part-21", s.RFO_INDEX_URL]


@pytest.mark.p2
async def test_part_without_page_keeps_original_error_when_index_is_unavailable(monkeypatch, fixtures):
    calls = []
    monkeypatch.setattr(s, "_fetch_bytes", missing_part_fetch(fixtures, calls, index_ok=False))
    # The raw "Acquisition.gov returned HTTP 404 for this page." is shown in plain words.
    assert (await error_text("get_rfo_part", {"part": 21})).endswith(
        "Acquisition.gov doesn't have this page right now; it may have moved. Check acquisition.gov directly.")


@pytest.mark.p2
def test_part_ranges():
    assert s._part_ranges([1, 2, 3, 5, 7, 8]) == "1-3, 5, 7-8"
    assert s._part_ranges(list(range(1, 20)) + list(range(22, 54))) == "1-19, 22-53"
    assert s._part_ranges([10, 12]) == "10, 12"


# ===========================================================================
# Section: test_clear_error_messages.py
# ===========================================================================

"""Exact wording for Acquisition.gov failures: visible to the user, and never a
raw response body, exception text, curl exit code, or curl stderr."""
import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import acquisition_gov_mcp.server as s
from acquisition_gov_mcp._errors import GovernmentApiError
from test_server import NoWaitPacer

TIMED_OUT = (
    "The government's Acquisition.gov API isn't responding right now (timed out). "
    "This is on the government's side; try again in a few minutes."
)
NO_CONNECT = (
    "The government's Acquisition.gov API isn't responding right now (could not "
    "connect). This is on the government's side; try again in a few minutes."
)


async def _fetch_error(monkeypatch, handler) -> GovernmentApiError:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    monkeypatch.setattr(s, "_pacer", NoWaitPacer())
    monkeypatch.setattr(s, "_client", client)
    monkeypatch.setattr(s, "_prefer_system_curl", False)
    monkeypatch.setattr(s.shutil, "which", lambda name: None)
    try:
        with pytest.raises(GovernmentApiError) as excinfo:
            await s._fetch_bytes(s.RFO_INDEX_URL, allowed_types=("text/html",), max_bytes=1000)
    finally:
        await client.aclose()
    assert isinstance(excinfo.value, ToolError)
    return excinfo.value


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_5xx_is_government_unavailable_without_body(monkeypatch, status):
    error = await _fetch_error(
        monkeypatch, lambda r: httpx.Response(status, content=b"<h1>Varnish stack xyz123</h1>")
    )
    assert str(error) == (
        f"The government's Acquisition.gov API isn't responding right now (error {status}). "
        "This is on the government's side; try again in a few minutes."
    )


@pytest.mark.parametrize("status", [403, 404, 410])
async def test_4xx_is_short_and_has_no_body(monkeypatch, status):
    error = await _fetch_error(
        monkeypatch, lambda r: httpx.Response(status, content=b"secret page body xyz123")
    )
    assert str(error) == f"Acquisition.gov returned HTTP {status} for this page."


async def test_429_is_visible_government_limit(monkeypatch):
    error = await _fetch_error(
        monkeypatch, lambda r: httpx.Response(429, headers={"Retry-After": "600"}, content=b"slow down xyz123")
    )
    assert str(error) == (
        "The government's Acquisition.gov API is limiting requests right now. This is "
        "on the government's side. Try again in about 10 minutes."
    )


async def test_httpx_timeout(monkeypatch):
    def handler(request):
        raise httpx.ReadTimeout("read timed out on socket 42", request=request)

    assert str(await _fetch_error(monkeypatch, handler)) == TIMED_OUT


async def test_httpx_connect_error(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("[Errno 8] nodename nor servname provided", request=request)

    error = await _fetch_error(monkeypatch, handler)
    assert str(error) == NO_CONNECT
    assert "Errno" not in str(error)


class _FakeStream:
    async def read(self, n):
        return b""


class _FakeProcess:
    def __init__(self, returncode, stderr=b""):
        self.returncode = None
        self._final = returncode
        self.stdout = _FakeStream()
        self._stderr = stderr

        class _Err:
            def __init__(inner):
                inner.sent = False

            async def read(inner, n):
                if inner.sent:
                    return b""
                inner.sent = True
                return stderr

        self.stderr = _Err()

    async def wait(self):
        self.returncode = self._final
        return self._final

    def kill(self):
        self.returncode = self._final


@pytest.mark.parametrize(
    "returncode,expected",
    [(28, TIMED_OUT), (6, NO_CONNECT), (7, NO_CONNECT), (35, NO_CONNECT)],
)
async def test_curl_failure_hides_exit_code_and_stderr(monkeypatch, returncode, expected):
    async def spawn(*args, **kwargs):
        return _FakeProcess(returncode, b"curl: (99) SSL_ERROR_SYSCALL secret-detail")

    monkeypatch.setattr(s.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(GovernmentApiError) as excinfo:
        await s._curl_once(s.RFO_INDEX_URL, max_bytes=1000)
    message = str(excinfo.value)
    assert message == expected
    assert "curl" not in message and "secret-detail" not in message and "exit" not in message


async def test_curl_filesize_limit_keeps_size_message(monkeypatch):
    async def spawn(*args, **kwargs):
        return _FakeProcess(63, b"curl: (63) Maximum file size exceeded")

    monkeypatch.setattr(s.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(RuntimeError) as excinfo:
        await s._curl_once(s.RFO_INDEX_URL, max_bytes=1000)
    assert str(excinfo.value) == "Acquisition.gov content exceeds the 1000-byte limit."


async def test_curl_wall_clock_timeout(monkeypatch):
    class Hanging(_FakeProcess):
        async def wait(self):
            while self.returncode is None:  # until kill()
                await asyncio.sleep(0.01)
            return self.returncode

    async def spawn(*args, **kwargs):
        return Hanging(0)

    async def fast_wait_for(awaitable, timeout):
        awaitable.cancel()
        raise asyncio.TimeoutError

    monkeypatch.setattr(s.shutil, "which", lambda name: "/usr/bin/curl")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(s.asyncio, "wait_for", fast_wait_for)
    with pytest.raises(GovernmentApiError) as excinfo:
        await s._curl_once(s.RFO_INDEX_URL, max_bytes=1000)
    assert str(excinfo.value) == TIMED_OUT


async def test_long_cooldown_message_is_visible():
    with pytest.raises(GovernmentApiError) as excinfo:
        await s._bounded_pacing_sleep(1800)
    assert isinstance(excinfo.value, ToolError)
    assert str(excinfo.value) == (
        "The government's Acquisition.gov API is limiting requests right now. This is "
        "on the government's side. Try again in about 30 minutes."
    )


async def test_tool_call_shows_government_message(monkeypatch):
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(503, content=b"down xyz123")),
        follow_redirects=False,
    )
    monkeypatch.setattr(s, "_pacer", NoWaitPacer())
    monkeypatch.setattr(s, "_client", client)
    monkeypatch.setattr(s, "_prefer_system_curl", False)
    monkeypatch.setattr(s.shutil, "which", lambda name: None)
    try:
        with pytest.raises(ToolError) as excinfo:
            await s.mcp.call_tool("get_rfo_part", {"part": 10})
    finally:
        await client.aclose()
    assert "isn't responding right now (it answered with an error)" in str(excinfo.value)
    assert "503" not in str(excinfo.value)
    assert "xyz123" not in str(excinfo.value)


# ===========================================================================
# Section: test_content_navigation.py
# ===========================================================================

"""Regressions for the confirmed Acquisition.gov content-round failures."""
import pytest

import acquisition_gov_mcp.server as s


@pytest.mark.p1
@pytest.mark.parametrize("query", ["FAR 10.001", "far 10.001", "Section 10.001", "§ 10.001", "10.001"])
def test_numbered_section_accepts_canonical_prefixes(query):
    node = s._main_content(b"<main><h2>10.001 Policy</h2><p>Market research requirement.</p><h2>10.002 Procedures</h2><p>Excluded.</p></main>")
    result = s._extract_section(node, query)
    assert "Market research requirement." in result
    assert "Excluded." not in result


@pytest.mark.p1
@pytest.mark.parametrize("query", ["FAR 10.001", "Section 10.001", "§ 10.001"])
def test_numbered_section_cannot_match_longer_number_or_wrong_part(query):
    node = s._main_content(b"<main><h2>10.0010 Other</h2><p>Wrong suffix.</p><h2>11.001 Other</h2><p>Wrong part.</p></main>")
    with pytest.raises(ValueError, match="was not found"):
        s._extract_section(node, query)


@pytest.mark.p2
def test_descriptive_section_heading_is_not_reinterpreted():
    node = s._main_content(b"<main><h2>FAR 10.001 overview</h2><p>Overview.</p><h2>10.001 Policy</h2><p>Policy.</p></main>")
    result = s._extract_section(node, "FAR 10.001 overview")
    assert "Overview." in result and "Policy." not in result


def agency_parts():
    names = ["Department of State (DOS)", "DOS", "United States Department of the Treasury (Treasury)", "United States Department of Agriculture (USDA)", "Department of Defense (DOD)", "DOD", "Department of Homeland Security (DHS)"]
    return [{"agency_deviations": [{"agency": name} for name in names]}]


@pytest.mark.p1
def test_state_filter_excludes_united_states_agencies():
    assert s._matching_agency_names(agency_parts(), "State") == {"Department of State (DOS)", "DOS"}


@pytest.mark.p1
@pytest.mark.parametrize("query,expected", [
    ("DoD", {"Department of Defense (DOD)", "DOD"}),
    ("Defense", {"Department of Defense (DOD)", "DOD"}),
    ("Department of Defense", {"Department of Defense (DOD)", "DOD"}),
    ("Department of War", {"Department of Defense (DOD)", "DOD"}),
    ("DoW", {"Department of Defense (DOD)", "DOD"}),
    ("Department of War (DoW)", {"Department of Defense (DOD)", "DOD"}),
    ("War", set()),
    ("Homeland Security", {"Department of Homeland Security (DHS)"}),
    ("USDA", {"United States Department of Agriculture (USDA)"}),
    ("Sta", set()),
])
def test_agency_whole_phrase_and_explicit_alias_matching(query, expected):
    assert s._matching_agency_names(agency_parts(), query) == expected
