"""eCFR MCP: hosted HTTP transport, response cache, XML cache, and shared pacing/throughput."""

# ===========================================================================
# Section: test_http.py
# ===========================================================================

"""Real ASGI transport tests, without external API traffic."""
import pytest
from starlette.testclient import TestClient
from ecfr_mcp.http import create_app

HEADERS = {"host": "localhost:8080", "accept": "application/json, text/event-stream"}

def test_full_tool_catalog_and_reject_extra_inputs():
    with TestClient(create_app()) as client:
        def rpc(method, params=None):
            return client.post('/mcp', headers=HEADERS, json={"jsonrpc":"2.0", "id":1, "method":method, "params":params or {}})
        init = rpc('initialize', {"protocolVersion":"2025-11-25", "capabilities":{}, "clientInfo":{"name":"test","version":"1"}})
        assert init.status_code == 200
        tools = rpc('tools/list').json()['result']['tools']
        assert len(tools) == 13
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
        assert client.get('/health').json()['tools'] == 13


# ===========================================================================
# Section: test_response_cache_hosted.py
# ===========================================================================

"""Hosted response cache: hits skip pacing and budget, errors are never stored."""
import asyncio
import json
from datetime import date, timedelta

import httpx
import pytest
from starlette.testclient import TestClient

from ecfr_mcp import server
from ecfr_mcp._response_cache import DAY, HOUR, MINUTE, ResponseCache
from ecfr_mcp._throughput import EcfrPacer, EcfrXmlPacer
from ecfr_mcp._xml_cache import XmlCache
from ecfr_mcp.http import create_app

LATEST = "2026-10-06"
XML = ('<DIV8 N="15.305" TYPE="SECTION"><HEAD>15.305 Proposal evaluation.</HEAD>'
       '<P>(a) Proposal evaluation is an assessment of the proposal.</P></DIV8>')


CURRENT = [LATEST]  # eCFR's up-to-date date, changed by the daily-update test


def answer(request):
    path = request.url.path
    if path.endswith("/titles.json"):
        return httpx.Response(200, json={"titles": [{"number": 48, "name": "FAR", "up_to_date_as_of": CURRENT[0],
                                                     "latest_amended_on": LATEST, "reserved": False}]})
    if path.endswith(".xml"):
        return httpx.Response(200, text=XML)
    if "/structure/" in path:
        return httpx.Response(200, json={"type": "part", "identifier": "15", "children": [
            {"type": "section", "identifier": "15.305", "label": "15.305 Proposal evaluation.", "children": []}]})
    return httpx.Response(200, json={"results": [], "meta": {"total_count": 0}})


class FakeClock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def upstream(monkeypatch, tmp_path):
    """Real pacers and budget file, fake clock, recorded eCFR answers."""
    clock = FakeClock()
    env = {"FEDERAL_API_MIN_INTERVAL_SECONDS": "0.6"}
    monkeypatch.setattr(server, "_pacer", EcfrPacer(
        environment=env, pacing_dir=tmp_path / "json", clock=clock, sleep=clock.sleep))
    monkeypatch.setattr(server, "_xml_pacer", EcfrXmlPacer(
        environment=env, pacing_dir=tmp_path / "xml", clock=clock, sleep=clock.sleep))
    monkeypatch.setattr(server, "_cache", ResponseCache(
        enabled=True, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024, clock=clock))
    monkeypatch.setattr(server, "_xml_cache", XmlCache(max_entries=64, clock=clock))
    monkeypatch.setattr(server.time, "monotonic", clock)
    monkeypatch.setattr(server, "_version", (None, float("-inf")))
    monkeypatch.setattr(server, "_version_lock", None)
    CURRENT[0] = LATEST
    state = {"requests": [], "responses": [], "clock": clock}

    def handler(request):
        state["requests"].append(str(request.url))
        if state["responses"]:
            return state["responses"].pop(0)
        return answer(request)

    async def run(coro_factory):
        server._client = httpx.AsyncClient(base_url=server.BASE_URL, transport=httpx.MockTransport(handler))
        try:
            return await coro_factory()
        finally:
            await server._client.aclose()
            server._client = None

    def budget_starts():
        files = list((tmp_path / "json").glob("*.json"))
        return len(json.loads(files[0].read_text())["starts"]) if files else 0

    state["run"] = run
    state["budget_starts"] = budget_starts
    return state


def test_cache_is_off_unless_hosted_turns_it_on():
    assert server._cache.enabled is False
    assert XmlCache().ttl == 300  # local default unchanged


def test_cache_times_by_endpoint():
    old = "2020-01-01"
    recent = (date.today() - timedelta(days=2)).isoformat()
    assert server._cache_seconds(f"/api/versioner/v1/full/{old}/title-48.xml") == DAY
    assert server._cache_seconds(f"/api/versioner/v1/structure/{old}/title-48.json") == DAY
    assert server._cache_seconds(f"/api/versioner/v1/ancestry/{old}/title-48.json") == DAY
    assert server._cache_seconds(f"/api/versioner/v1/full/{recent}/title-48.xml") == 6 * HOUR
    assert server._cache_seconds("/api/versioner/v1/titles.json") == 15 * MINUTE
    assert server._cache_seconds("/api/admin/v1/agencies.json") == DAY
    assert server._cache_seconds("/api/search/v1/results") == HOUR
    assert server._cache_seconds("/api/versioner/v1/versions/title-48") == HOUR
    assert server._cache_seconds("/api/admin/v1/corrections.json") == HOUR
    # Filed under eCFR's update state, answers last until its next daily update (at most a day).
    assert server._cache_seconds(f"/api/versioner/v1/full/{recent}/title-48.xml", versioned=True) == DAY
    assert server._cache_seconds("/api/search/v1/results", versioned=True) == DAY
    assert server._cache_seconds("/api/versioner/v1/versions/title-48", versioned=True) == DAY
    assert server._cache_seconds("/api/versioner/v1/titles.json", versioned=True) == 15 * MINUTE


def test_a_hit_uses_no_pacing_and_no_budget(upstream):
    async def calls():
        first = await server.get_cfr_content(section="15.305")
        second = await server.get_cfr_content(section="15.305")
        return first, second

    first, second = asyncio.run(upstream["run"](calls))
    assert first == second
    # titles.json once for the update state (read outside the cache, and reused
    # for the latest date) and one XML call; the repeat made none.
    assert len(upstream["requests"]) == 2
    assert upstream["budget_starts"]() == 2  # the XML call also takes a JSON-lane start
    assert server._cache_stats()["hits"] == 1 and server._cache_stats()["misses"] == 1


def test_the_latest_date_check_is_not_counted(upstream):
    async def calls():
        for section in ("15.305", "52.212-4", "9.104-1"):
            await server.lookup_far_clause(section)

    asyncio.run(upstream["run"](calls))
    # Three different questions: three misses and no hits. Resolving the
    # latest date is not a lookup of its own.
    assert server._cache_stats()["hits"] == 0 and server._cache_stats()["misses"] == 3
    assert len([r for r in upstream["requests"] if r.endswith("/titles.json")]) == 1


def test_the_latest_date_falls_back_when_the_update_state_cannot_be_read(upstream):
    upstream["responses"].append(httpx.Response(500, text="boom"))  # the update-state read fails

    async def calls():
        return await server.lookup_far_clause("15.305")

    asyncio.run(upstream["run"](calls))
    assert len([r for r in upstream["requests"] if r.endswith("/titles.json")]) == 2


def test_cached_answers_match_uncached_answers(upstream, monkeypatch):
    cases = [
        ("get_latest_date", {}),
        ("get_cfr_content", {"section": "15.305"}),
        ("get_cfr_content", {"section": "15.305", "date": "2020-01-01"}),
        ("get_cfr_structure", {"part": "15"}),
        ("list_sections_in_part", {"part_number": "15"}),
        ("search_cfr", {"query": "proposal evaluation"}),
        ("lookup_far_clause", {"section_id": "15.305"}),
    ]

    async def every_tool():
        out = []
        for name, args in cases:
            try:
                out.append(await getattr(server, name)(**args))
            except Exception as e:  # errors must match too
                out.append(f"{type(e).__name__}: {e}")
        return out

    cached_miss = asyncio.run(upstream["run"](every_tool))
    distinct = len(set(upstream["requests"]))
    assert len(upstream["requests"]) == distinct + 1  # titles.json twice: latest date and update state
    cached_hit = asyncio.run(upstream["run"](every_tool))
    assert len(upstream["requests"]) == distinct + 1
    monkeypatch.setattr(server, "_cache", ResponseCache(
        enabled=False, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024))
    monkeypatch.setattr(server, "_xml_cache", XmlCache(max_entries=0))
    uncached = asyncio.run(upstream["run"](every_tool))
    assert cached_miss == cached_hit == uncached


def test_errors_and_rate_limits_are_not_cached(upstream):
    upstream["responses"] += [
        httpx.Response(500, text="boom"),
        httpx.Response(429, headers={"Retry-After": "1"}, text="slow down"),
        httpx.Response(200, text="<html>maintenance</html>"),
    ]

    async def calls():
        for _ in range(3):
            with pytest.raises(RuntimeError):
                await server._get_json("/api/versioner/v1/titles.json")
        return await server._get_json("/api/versioner/v1/titles.json")

    assert asyncio.run(upstream["run"](calls))["titles"][0]["up_to_date_as_of"] == LATEST
    assert len(upstream["requests"]) == 4
    assert server._cache.stats()["entries"] == 1


def test_health_reports_cache_counts():
    with TestClient(create_app()) as client:
        cache = client.get("/health").json()["cache"]
    assert set(cache) == {"hits", "misses", "entries", "bytes", "monitor"}
    assert all(isinstance(cache[name], int) for name in ("hits", "misses", "entries", "bytes"))
    assert set(cache["monitor"]) == {"hits", "misses"}


def test_the_next_daily_update_retires_cached_answers(upstream):
    async def search():
        return await server.search_cfr(query="proposal evaluation")

    asyncio.run(upstream["run"](search))
    asyncio.run(upstream["run"](search))
    before = len(upstream["requests"])
    CURRENT[0] = "2026-10-07"
    upstream["clock"].now += 16 * MINUTE  # past the 15-minute recheck of the update state
    asyncio.run(upstream["run"](search))
    searches = [r for r in upstream["requests"] if "/search/" in r]
    assert len(searches) == 2  # asked once, a hit, then asked again under the new update state
    assert len(upstream["requests"]) > before


def test_answers_under_one_update_last_a_full_day(upstream):
    async def search():
        return await server.search_cfr(query="proposal evaluation")

    asyncio.run(upstream["run"](search))
    misses = server._cache_stats()["misses"]
    upstream["clock"].now += 23 * HOUR
    asyncio.run(upstream["run"](search))
    assert server._cache_stats()["misses"] == misses  # was 1 hour before the update state was used
    upstream["clock"].now += 2 * HOUR
    asyncio.run(upstream["run"](search))
    assert server._cache_stats()["misses"] > misses


def test_an_unreadable_update_state_falls_back_to_the_shorter_times(upstream):
    upstream["responses"].append(httpx.Response(500, text="boom"))  # the update-state read fails

    async def search():
        return await server.search_cfr(query="proposal evaluation")

    first = asyncio.run(upstream["run"](search))
    requests = len(upstream["requests"])
    assert first == asyncio.run(upstream["run"](search))
    assert len(upstream["requests"]) == requests  # a hit; the state retry waits a minute
    upstream["clock"].now += 2 * HOUR  # past the 1-hour search time, so asked again
    asyncio.run(upstream["run"](search))
    assert len([r for r in upstream["requests"] if "/search/" in r]) == 2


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

from ecfr_mcp._throughput import EcfrPacer

class Clock:
    def __init__(self): self.now = 1000.0
    def __call__(self): return self.now
    async def sleep(self, seconds): self.now += seconds

def pacer(tmp_path, **kw):
    return EcfrPacer(pacing_dir=tmp_path, environment={}, **kw)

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
    state=json.loads(next(tmp_path.glob("*.json")).read_text())
    assert len(state["starts"]) == 6
    assert all(b-a >= .6-1e-6 for a,b in zip(state["starts"],state["starts"][1:]))

@pytest.mark.asyncio
async def test_positive_override_cannot_accelerate_default(tmp_path):
    clock=Clock()
    p=EcfrPacer(pacing_dir=tmp_path,environment={'FEDERAL_API_MIN_INTERVAL_SECONDS':'.1'},clock=clock,sleep=clock.sleep)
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
        # Queue receipt/body entry can lag persistence or process scheduling.
        for _ in range(6): await asyncio.to_thread(q.get,True,15)
        state=json.loads(next(tmp_path.glob('*.json')).read_text())
        assert len(state['starts'])==6
        assert all(b-a >= .6-1e-6 for a,b in zip(state['starts'],state['starts'][1:]))
    finally:
        for child in children:
            await asyncio.to_thread(child.join,5)
            if child.is_alive(): child.kill(); child.join()
        q.close()


@pytest.mark.asyncio
async def test_delayed_persistence_preserves_reservations_and_rolling_budget(tmp_path, monkeypatch):
    clock=Clock(); p=pacer(tmp_path,clock=clock,sleep=clock.sleep)
    write=p._write_state
    histories=[]
    def delayed_write(path, state):
        histories.append(list(state['starts']))
        write(path, state)
        if len(histories)==1:
            clock.now += .2  # Synchronous persistence/scheduling before body entry.
    monkeypatch.setattr(p, '_write_state', delayed_write)
    bodies=[]
    for _ in range(501):
        async with p.request_slot():
            bodies.append(clock())
    reservations=[history[-1] for history in histories]
    assert bodies[1]-bodies[0] == pytest.approx(.4)
    assert reservations[1]-reservations[0] == pytest.approx(.6)
    assert len(reservations)==501  # Every attempt consumes its permit.
    assert all(b-a >= .6-1e-6 for a,b in zip(reservations,reservations[1:]))
    assert all(len(history)<=500 for history in histories)
    assert all(sum(t-300 < s <= t for s in reservations)<=500 for t in reservations)
    assert reservations[500] >= reservations[0]+300


# ===========================================================================
# Section: test_xml_cache.py
# ===========================================================================

import asyncio
import pytest
from ecfr_mcp._xml_cache import XmlCache
from ecfr_mcp._throughput import EcfrXmlPacer

@pytest.mark.asyncio
async def test_coalesces_duplicate_misses_and_expires():
    now=[0];cache=XmlCache(ttl=10,clock=lambda:now[0]);calls=0
    async def load():
        nonlocal calls
        calls+=1;await asyncio.sleep(.01);return '<ROOT>section</ROOT>'
    assert await asyncio.gather(*(cache.get_or_fetch('date/section',load) for _ in range(8)))==['<ROOT>section</ROOT>']*8
    assert calls==1
    now[0]=10
    await cache.get_or_fetch('date/section',load)
    assert calls==2

@pytest.mark.asyncio
async def test_errors_and_invalid_xml_are_not_cached():
    cache=XmlCache();calls=0
    async def fail():raise RuntimeError('upstream error')
    with pytest.raises(RuntimeError):await cache.get_or_fetch('a',fail)
    async def invalid():
        nonlocal calls
        calls+=1;return '<broken'
    await cache.get_or_fetch('a',invalid);await cache.get_or_fetch('a',invalid)
    assert calls==2 and not cache.entries

@pytest.mark.asyncio
async def test_entry_and_byte_bounds_and_lru():
    cache=XmlCache(max_entries=2,max_bytes=24,max_entry_bytes=20)
    async def small():return '<A>1</A>'
    for key in ('a','b'):await cache.get_or_fetch(key,small)
    await cache.get_or_fetch('a',small)
    await cache.get_or_fetch('c',small)
    assert list(cache.entries)==['a','c'] and cache.bytes==16
    async def large():return '<A>'+('x'*30)+'</A>'
    await cache.get_or_fetch('large',large)
    assert 'large' not in cache.entries and cache.bytes<=24

@pytest.mark.asyncio
async def test_cancelled_miss_does_not_poison_cache_or_lock():
    cache=XmlCache();started=asyncio.Event()
    async def slow():started.set();await asyncio.sleep(100)
    task=asyncio.create_task(cache.get_or_fetch('a',slow));await started.wait();task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    async def good():return '<A/>'
    assert await asyncio.wait_for(cache.get_or_fetch('a',good),1)=='<A/>'

@pytest.mark.parametrize('value,expected',[('.6',3),('6',6),('0',0)])
def test_xml_floor_independent_from_fast_json(value,expected):
    assert EcfrXmlPacer(environment={'FEDERAL_API_MIN_INTERVAL_SECONDS':value}).configured_interval()==expected

@pytest.mark.asyncio
async def test_server_cache_keys_include_date_and_filters(monkeypatch):
    from ecfr_mcp import server
    calls=[]
    async def fetch(path,params):calls.append((path,params));return '<ROOT>valid</ROOT>'
    monkeypatch.setattr(server,'_get_xml_uncached',fetch)
    await server._get_xml('/date1/title.xml',{'section':'1','part':'1'})
    await server._get_xml('/date1/title.xml',{'part':'1','section':'1'})
    await server._get_xml('/date2/title.xml',{'section':'1','part':'1'})
    await server._get_xml('/date1/title.xml',{'section':'2','part':'1'})
    assert len(calls)==3

@pytest.mark.asyncio
async def test_waiting_xml_lane_does_not_block_json(monkeypatch):
    from contextlib import asynccontextmanager
    from ecfr_mcp import server
    import httpx
    started=asyncio.Event();release=asyncio.Event()
    class BlockedXml:
        @asynccontextmanager
        async def request_slot(self):
            started.set();await release.wait()
            from ecfr_mcp._pacing import RequestSlot
            import time
            yield RequestSlot(now=time.time)
    monkeypatch.setattr(server,'_xml_pacer',BlockedXml())
    async with httpx.AsyncClient(base_url=server.BASE_URL,transport=httpx.MockTransport(lambda request:httpx.Response(200,json={'ok':True}) if request.url.path.endswith('.json') else httpx.Response(200,text='<ROOT/>'))) as client:
        monkeypatch.setattr(server,'_client',client)
        pending=asyncio.create_task(server._get_xml('/date/title.xml'))
        await started.wait()
        assert await asyncio.wait_for(server._get_json('/titles.json'),1)=={'ok':True}
        assert not pending.done()
        release.set();assert await pending=='<ROOT/>'
