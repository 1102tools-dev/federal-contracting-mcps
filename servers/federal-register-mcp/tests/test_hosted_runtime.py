"""Federal Register MCP: hosted HTTP transport, response caching, and shared pacing/throughput."""

# ===========================================================================
# Section: test_http.py
# ===========================================================================

"""Real ASGI transport tests, without external API traffic."""
import pytest
from starlette.testclient import TestClient
from federal_register_mcp.http import create_app

HEADERS = {"host": "localhost:8080", "accept": "application/json, text/event-stream"}

def test_full_tool_catalog_and_reject_extra_inputs():
    with TestClient(create_app()) as client:
        def rpc(method, params=None):
            return client.post('/mcp', headers=HEADERS, json={"jsonrpc":"2.0", "id":1, "method":method, "params":params or {}})
        init = rpc('initialize', {"protocolVersion":"2025-11-25", "capabilities":{}, "clientInfo":{"name":"test","version":"1"}})
        assert init.status_code == 200
        tools = rpc('tools/list').json()['result']['tools']
        assert len(tools) == 8
        for tool in tools:
            assert tool['annotations']['readOnlyHint'] is True
            assert tool['annotations']['destructiveHint'] is False
            assert tool['annotations']['openWorldHint'] is True
            result = rpc('tools/call', {"name":tool['name'],"arguments":{"_unexpected_parameter":True}}).json()
            assert result.get('error') or result.get('result', {}).get('isError'), tool['name']

def test_host_origin_and_size_guards():
    with TestClient(create_app()) as client:
        body = {"jsonrpc":"2.0", "id":1, "method":"tools/list"}
        assert client.post('/mcp', headers={**HEADERS, 'host':'evil.invalid'}, json=body).status_code == 421
        assert client.post('/mcp', headers={**HEADERS, 'origin':'https://evil.invalid'}, json=body).status_code == 403
        assert client.post('/mcp', headers=HEADERS, content='x'*65537).status_code == 413
        assert client.get('/health').json()['admission'] == {'processing':16,'waiting':200,'total':216,'deadline_seconds':55}
        assert client.get('/health').json()['tools'] == 8


def test_release_header_added_when_release_sha_is_set(monkeypatch):
    monkeypatch.setenv("RELEASE_SHA", "abc123def")
    with TestClient(create_app()) as client:
        resp = client.post('/mcp', headers=HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert resp.status_code == 200
        assert resp.headers.get("x-1102tools-release") == "abc123def"


def test_release_header_omitted_when_release_sha_unset(monkeypatch):
    monkeypatch.delenv("RELEASE_SHA", raising=False)
    with TestClient(create_app()) as client:
        resp = client.post('/mcp', headers=HEADERS, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert resp.status_code == 200
        assert "x-1102tools-release" not in resp.headers


# ===========================================================================
# Section: test_response_cache_hosted.py
# ===========================================================================

"""Hosted response cache: hits skip pacing and budget, errors are never stored."""
import asyncio
import json

import httpx
import pytest
from starlette.testclient import TestClient

from federal_register_mcp import server
from federal_register_mcp._response_cache import DAY, HOUR, MINUTE, ResponseCache
from federal_register_mcp._throughput import FederalRegisterPacer
from federal_register_mcp.constants import BASE_URL
from federal_register_mcp.http import create_app

DOC = {"document_number": "2026-03065", "title": "Federal Acquisition Regulation", "type": "Rule",
       "comments_close_on": "2026-12-01", "agencies": [{"slug": "defense-department", "name": "DoD"}]}


PUBLISHED = ["2026-10-09"]  # the newest issue date, changed by the daily-issue test


def answer(request):
    path = request.url.path
    if path.endswith("/documents.json") and request.url.params.get("order") == "newest" \
            and request.url.params.get("per_page") == "1":
        return {"count": 10000, "results": [{"publication_date": PUBLISHED[0]}]}
    if path.endswith("/agencies.json"):
        return [{"id": 1, "name": "Defense Department", "slug": "defense-department"}]
    if path.endswith("/public-inspection-documents/current.json"):
        return {"count": 1, "results": [DOC]}
    if "/facets/" in path:
        return {"RULE": {"count": 3, "name": "Rule"}}
    if path.endswith("/documents.json"):
        return {"count": 1, "results": [DOC]}
    return DOC


class FakeClock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def upstream(monkeypatch, tmp_path):
    """Real pacer and budget file, fake clock, recorded Federal Register answers."""
    clock = FakeClock()
    pacer = FederalRegisterPacer(
        environment={"FEDERAL_API_MIN_INTERVAL_SECONDS": "0.6"},
        pacing_dir=tmp_path, clock=clock, sleep=clock.sleep,
    )
    monkeypatch.setattr(server, "_pacer", pacer)
    monkeypatch.setattr(server, "_cache", ResponseCache(
        enabled=True, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024, clock=clock))
    monkeypatch.setattr(server.time, "monotonic", clock)
    monkeypatch.setattr(server, "_version", (None, float("-inf")))
    monkeypatch.setattr(server, "_version_lock", None)
    PUBLISHED[0] = "2026-10-09"
    state = {"requests": [], "responses": [], "clock": clock}

    def handler(request):
        state["requests"].append(str(request.url))
        if state["responses"]:
            return state["responses"].pop(0)
        return httpx.Response(200, json=answer(request))

    async def run(coro_factory):
        server._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            return await coro_factory()
        finally:
            await server._client.aclose()
            server._client = None

    def budget_starts():
        files = list(tmp_path.glob("*.json"))
        return len(json.loads(files[0].read_text())["starts"]) if files else 0

    state["run"] = run
    state["budget_starts"] = budget_starts
    return state


def test_cache_is_off_unless_hosted_turns_it_on():
    assert server._cache.enabled is False


def test_cache_times_by_endpoint():
    assert server._cache_seconds(f"{BASE_URL}/documents/2026-03065.json") == DAY
    assert server._cache_seconds(f"{BASE_URL}/documents/2026-03065,2026-03066.json") == DAY
    assert server._cache_seconds(f"{BASE_URL}/agencies.json") == DAY
    assert server._cache_seconds(f"{BASE_URL}/documents.json?conditions[term]=x") == HOUR
    assert server._cache_seconds(f"{BASE_URL}/documents/facets/agency?conditions[term]=x") == HOUR
    assert server._cache_seconds(f"{BASE_URL}/public-inspection-documents/current.json") == 10 * MINUTE
    # Filed under the newest issue date, searches last until the next issue (at most a day).
    assert server._cache_seconds(f"{BASE_URL}/documents.json?conditions[term]=x", versioned=True) == DAY
    assert server._cache_seconds(f"{BASE_URL}/documents/facets/agency?conditions[term]=x", versioned=True) == DAY
    assert server._cache_seconds(f"{BASE_URL}/public-inspection-documents/current.json", versioned=True) == 10 * MINUTE


def test_a_hit_uses_no_pacing_and_no_budget(upstream):
    async def calls():
        first = await server.get_document("2026-03065")
        second = await server.get_document("2026-03065")
        third = await server.search_documents(term="acquisition")
        return first, second, third

    first, second, _ = asyncio.run(upstream["run"](calls))
    assert first == second
    # The newest issue date (read once, outside the cache), the document and the search.
    assert len(upstream["requests"]) == 3
    assert upstream["budget_starts"]() == 3
    assert server._cache.stats()["hits"] == 1 and server._cache.stats()["misses"] == 2


def test_cached_answers_match_uncached_answers(upstream, monkeypatch):
    cases = [
        ("search_documents", {"term": "acquisition"}),
        ("get_document", {"document_number": "2026-03065"}),
        ("get_documents_batch", {"document_numbers": ["2026-03065", "2026-03066"]}),
        ("get_facet_counts", {"facet": "type", "term": "acquisition"}),
        ("get_public_inspection", {"keyword_filter": "acquisition"}),
        ("list_agencies", {"query": "defense"}),
        ("open_comment_periods", {"agencies": ["defense-department"]}),
        ("far_case_history", {"docket_id": "FAR Case 2023-008"}),
    ]

    async def every_tool():
        return [await getattr(server, name)(**args) for name, args in cases]

    cached_miss = asyncio.run(upstream["run"](every_tool))
    distinct = len(set(upstream["requests"]))
    assert len(upstream["requests"]) == distinct
    cached_hit = asyncio.run(upstream["run"](every_tool))
    assert len(upstream["requests"]) == distinct
    monkeypatch.setattr(server, "_cache", ResponseCache(
        enabled=False, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024))
    uncached = asyncio.run(upstream["run"](every_tool))
    assert cached_miss == cached_hit == uncached
    # Uncached runs skip the issue-date read, so they repeat every request but that one.
    assert len(upstream["requests"]) == 2 * distinct - 1


def test_errors_and_rate_limits_are_not_cached(upstream):
    upstream["responses"] += [
        httpx.Response(500, text="boom"),
        httpx.Response(429, headers={"Retry-After": "1"}, text="slow down"),
        httpx.Response(200, text="null"),
    ]
    url = f"{BASE_URL}/documents/2026-03065.json"
    server._version = ("2026-10-09", upstream["clock"].now)  # already read, so the queue feeds the document

    async def calls():
        for _ in range(3):
            with pytest.raises(RuntimeError):
                await server._get(url)
        return await server._get(url)

    assert asyncio.run(upstream["run"](calls)) == DOC
    assert len(upstream["requests"]) == 4
    assert server._cache.stats()["entries"] == 1


def test_health_reports_cache_counts():
    with TestClient(create_app()) as client:
        cache = client.get("/health").json()["cache"]
    assert set(cache) == {"hits", "misses", "entries", "bytes", "monitor"}
    assert all(isinstance(cache[name], int) for name in ("hits", "misses", "entries", "bytes"))
    assert set(cache["monitor"]) == {"hits", "misses"}


def test_the_next_daily_issue_retires_cached_searches(upstream):
    async def search():
        return await server.search_documents(term="acquisition")

    asyncio.run(upstream["run"](search))
    asyncio.run(upstream["run"](search))
    assert len(upstream["requests"]) == 2  # issue date + search, then a hit
    PUBLISHED[0] = "2026-10-10"
    upstream["clock"].now += 16 * MINUTE  # past the 15-minute recheck of the issue date
    asyncio.run(upstream["run"](search))
    assert len(upstream["requests"]) == 4  # new issue date read, and the search asked again
    assert server._cache.stats()["hits"] == 1 and server._cache.stats()["misses"] == 2


def test_searches_under_one_issue_last_a_full_day(upstream):
    async def search():
        return await server.search_documents(term="acquisition")

    asyncio.run(upstream["run"](search))
    upstream["clock"].now += 23 * HOUR
    asyncio.run(upstream["run"](search))
    assert server._cache.stats()["hits"] == 1  # was 1 hour before the issue date was used
    upstream["clock"].now += 2 * HOUR
    asyncio.run(upstream["run"](search))
    assert server._cache.stats()["misses"] == 2


def test_an_unreadable_issue_date_falls_back_to_the_shorter_times(upstream):
    upstream["responses"].append(httpx.Response(500, text="boom"))  # the issue-date read fails

    async def search():
        return await server.search_documents(term="acquisition")

    first = asyncio.run(upstream["run"](search))
    assert first == asyncio.run(upstream["run"](search))
    assert len(upstream["requests"]) == 2  # failed date read + search; the retry waits a minute
    upstream["clock"].now += 2 * HOUR  # past the 1-hour search time, so asked again
    asyncio.run(upstream["run"](search))
    assert server._cache.stats()["misses"] == 2


# ===========================================================================
# Section: test_throughput.py
# ===========================================================================

"""Deterministic budgets plus real cross-process lock and cancellation checks."""
import asyncio
import json
import multiprocessing
import time
from types import SimpleNamespace

import pytest

from federal_register_mcp._throughput import FederalRegisterPacer

class Clock:
    def __init__(self): self.now = 1000.0
    def __call__(self): return self.now
    async def sleep(self, seconds): self.now += seconds

def pacer(tmp_path, **kw):
    return FederalRegisterPacer(pacing_dir=tmp_path, environment={}, **kw)

@pytest.mark.asyncio
async def test_501_attempts_rolling_window_across_instances(tmp_path):
    clock=Clock()
    a=pacer(tmp_path, clock=clock, sleep=clock.sleep)
    b=pacer(tmp_path, clock=clock, sleep=clock.sleep)
    starts=[]
    for i in range(501):
        # Faster reservation interval isolates the rolling-window gate itself.
        await (a if i%2 else b)._reserve(0.01)
        starts.append(clock())
    assert starts[500] >= starts[0]+300
    assert all(sum(t-300 < s <= t for s in starts) <= 500 for t in starts)

@pytest.mark.asyncio
async def test_start_spacing_not_completion_spacing_and_errors_count(tmp_path):
    clock=Clock(); p=pacer(tmp_path,clock=clock,sleep=clock.sleep)
    with pytest.raises(ValueError):
        async with p.request_slot():
            first=clock(); clock.now+=0.4
            raise ValueError('network failed')
    async with p.request_slot():
        assert clock() == pytest.approx(first+0.6)
    state=json.loads(next(tmp_path.glob('*.json')).read_text())
    assert len(state['starts'])==2

@pytest.mark.asyncio
async def test_retry_after_shared_and_cancelled_attempt_consumed(tmp_path):
    clock=Clock(); a=pacer(tmp_path,clock=clock,sleep=clock.sleep)
    with pytest.raises(asyncio.CancelledError):
        async with a.request_slot() as slot:
            slot.observe_response(SimpleNamespace(status_code=429,headers={'Retry-After':'12'}))
            raise asyncio.CancelledError()
    async with pacer(tmp_path,clock=clock,sleep=clock.sleep).request_slot():
        assert clock()==1012
    assert len(json.loads(next(tmp_path.glob('*.json')).read_text())['starts'])==2

@pytest.mark.asyncio
async def test_cancellation_waiting_does_not_leak_slot(tmp_path):
    p=pacer(tmp_path)
    contexts=[p._concurrency_slot() for _ in range(2)]
    for ctx in contexts: await ctx.__aenter__()
    waiting=asyncio.create_task(p._concurrency_slot().__aenter__())
    await asyncio.sleep(0.04); assert not waiting.done()
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError): await waiting
    for ctx in contexts: await ctx.__aexit__(None,None,None)
    async with asyncio.timeout(1):
        async with p._concurrency_slot(): pass

@pytest.mark.asyncio
async def test_real_overlap_bounded_to_two_across_instances(tmp_path):
    active=peak=0
    async def call():
        nonlocal active,peak
        async with pacer(tmp_path).request_slot():
            active+=1; peak=max(peak,active)
            await asyncio.sleep(2.0)
            active-=1
    await asyncio.gather(*(call() for _ in range(6)))
    assert 2 <= peak <= 2
    # Check the reserved start times, not wall-clock wakeups that CI jitter can skew.
    state=json.loads(next(tmp_path.glob('*.json')).read_text())
    assert len(state['starts'])==6
    assert all(b-a >= .6-1e-6 for a,b in zip(state['starts'],state['starts'][1:]))

@pytest.mark.asyncio
async def test_positive_override_cannot_accelerate_default(tmp_path):
    clock=Clock()
    p=FederalRegisterPacer(pacing_dir=tmp_path,environment={'FEDERAL_API_MIN_INTERVAL_SECONDS':'.1'},clock=clock,sleep=clock.sleep)
    async with p.request_slot(): first=clock()
    async with p.request_slot(): assert clock()-first==pytest.approx(.6)

@pytest.mark.asyncio
async def test_legacy_state_and_corruption_fail_closed(tmp_path):
    clock=Clock(); p=pacer(tmp_path,clock=clock,sleep=clock.sleep)
    path=tmp_path/f'{p._identity()}.json'
    path.write_text(json.dumps({'last_completed':1000,'cooldown_until':1005}))
    async with p.request_slot(): assert clock()==1005
    path.write_text('broken')
    with pytest.raises(RuntimeError,match='unreadable'):
        async with p.request_slot(): pass


def child_slot(directory, queue, release):
    async def run():
        from pathlib import Path
        async with pacer(Path(directory))._concurrency_slot():
            queue.put('acquired')
            while not release.is_set(): await asyncio.sleep(.01)
    asyncio.run(run())

@pytest.mark.asyncio
async def test_cross_process_slots_and_crash_recovery(tmp_path):
    ctx=multiprocessing.get_context('spawn'); q=ctx.Queue(); release=ctx.Event()
    processes=[ctx.Process(target=child_slot,args=(str(tmp_path),q,release)) for _ in range(2)]
    try:
        for p in processes: p.start()
        for _ in processes: assert await asyncio.to_thread(q.get,True,15)=='acquired'
        waiter=asyncio.create_task(pacer(tmp_path)._concurrency_slot().__aenter__())
        await asyncio.sleep(.1); assert not waiter.done()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError): await waiter
        processes[0].terminate(); await asyncio.to_thread(processes[0].join,5)
        async with asyncio.timeout(2):
            async with pacer(tmp_path)._concurrency_slot(): pass
    finally:
        release.set()
        for p in processes:
            await asyncio.to_thread(p.join,5)
            if p.is_alive(): p.kill(); p.join()
        q.close()


def child_budget(directory, queue):
    async def run():
        from pathlib import Path
        p=pacer(Path(directory))
        for _ in range(2):
            async with p.request_slot(): queue.put(time.time())
    asyncio.run(run())

@pytest.mark.asyncio
async def test_cross_process_start_spacing(tmp_path):
    ctx=multiprocessing.get_context('spawn'); q=ctx.Queue()
    children=[ctx.Process(target=child_budget,args=(str(tmp_path),q)) for _ in range(3)]
    try:
        for child in children: child.start()
        for _ in range(6): await asyncio.to_thread(q.get,True,15)
        state=json.loads(next(tmp_path.glob('*.json')).read_text())
        assert len(state['starts'])==6
        assert all(b-a >= .6-1e-6 for a,b in zip(state['starts'],state['starts'][1:]))
    finally:
        for child in children:
            await asyncio.to_thread(child.join,5)
            if child.is_alive(): child.kill(); child.join()
        q.close()
