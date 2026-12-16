"""Deterministic budgets plus real cross-process lock and cancellation checks."""
import asyncio
import json
import multiprocessing
import time
from types import SimpleNamespace

import pytest

from gsa_calc_mcp._throughput import GsaCalcPacer

class Clock:
    def __init__(self): self.now = 1000.0
    def __call__(self): return self.now
    async def sleep(self, seconds): self.now += seconds

def pacer(tmp_path, **kw):
    return GsaCalcPacer(pacing_dir=tmp_path, environment={}, **kw)

@pytest.mark.asyncio
async def test_hourly_budget_fails_promptly_and_recovers_across_instances(tmp_path):
    clock=Clock()
    a=pacer(tmp_path,clock=clock,sleep=clock.sleep)
    b=pacer(tmp_path,clock=clock,sleep=clock.sleep)
    for i in range(500):
        await (a if i%2 else b)._reserve(.01)
    before=clock()
    with pytest.raises(RuntimeError) as exc:
        await a._reserve(.01)
    assert str(exc.value)==(
        'This GSA CALC+ install has used its hourly budget of 500 government calls. '
        'Try again in about 60 minutes.')
    assert clock()==before
    clock.now=4600
    await b._reserve(.01)
    state=json.loads(next(tmp_path.glob('*.json')).read_text())
    assert len(state['starts'])==500

@pytest.mark.asyncio
async def test_long_provider_cooldown_fails_promptly_without_new_attempt(tmp_path):
    clock=Clock();p=pacer(tmp_path,clock=clock,sleep=clock.sleep)
    async with p.request_slot() as slot:
        slot.observe_response(SimpleNamespace(status_code=429,headers={'Retry-After':'2221'}))
    before=clock()
    with pytest.raises(RuntimeError) as exc:
        async with p.request_slot():pass
    assert str(exc.value)==(
        "The government's GSA CALC+ API is limiting requests right now. "
        "This is on the government's side. Try again in about 38 minutes.")
    assert clock()==before
    assert len(json.loads(next(tmp_path.glob('*.json')).read_text())['starts'])==1

@pytest.mark.asyncio
async def test_start_spacing_not_completion_spacing_and_errors_count(tmp_path, monkeypatch):
    clock=Clock(); p=pacer(tmp_path,clock=clock,sleep=clock.sleep)
    write=p._write_state; histories=[]
    def delayed_write(path, state):
        histories.append(list(state['starts']))
        write(path, state)
        if len(histories)==1:
            clock.now+=.2  # Persistence/scheduling can delay body entry after reservation.
    monkeypatch.setattr(p, '_write_state', delayed_write)
    with pytest.raises(ValueError):
        async with p.request_slot():
            first_body=clock(); clock.now+=.4
            raise ValueError('network failed')
    async with p.request_slot():
        assert clock()-first_body == pytest.approx(.4)
    assert len(histories[-1])==2  # Failed attempts still consume their reservation.
    for _ in range(498):
        async with p.request_slot(): pass
    before=clock()
    with pytest.raises(RuntimeError, match='hourly budget of 500 government calls'):
        async with p.request_slot(): pass
    assert clock()==before  # Exhaustion fails promptly without consuming another attempt.
    assert len(histories)==500
    clock.now=4600
    async with p.request_slot(): pass
    reservations=[history[-1] for history in histories]
    assert len(reservations)==501
    assert reservations[1]-reservations[0] == pytest.approx(.6)
    assert all(b-a >= .6-1e-6 for a,b in zip(reservations,reservations[1:]))
    assert all(len(history)<=500 for history in histories)
    assert all(sum(t-3600 < start <= t for start in reservations)<=500 for t in reservations)
    assert reservations[500] == 4600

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
    # Body entry can lag the persisted permit; measure the shared reservation contract.
    state=json.loads(next(tmp_path.glob('*.json')).read_text())
    assert len(state['starts'])==6
    assert all(b-a >= .6-1e-6 for a,b in zip(state['starts'],state['starts'][1:]))

@pytest.mark.asyncio
async def test_positive_override_cannot_accelerate_default(tmp_path):
    clock=Clock()
    p=GsaCalcPacer(pacing_dir=tmp_path,environment={'FEDERAL_API_MIN_INTERVAL_SECONDS':'.1'},clock=clock,sleep=clock.sleep)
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
async def test_exhausted_budget_is_visible_in_mcp_response(tmp_path,monkeypatch):
    import httpx
    from gsa_calc_mcp import server
    from gsa_calc_mcp.http import create_app
    p=pacer(tmp_path);now=time.time()
    path=tmp_path/f'{p._identity()}.json'
    path.write_text(json.dumps({'starts':[now-.6*i for i in range(500)],'last_started':now}))
    monkeypatch.setattr(server,'_pacer',p)
    app=create_app()
    async with app.app.router.lifespan_context(app.app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://localhost:8080',headers={'Accept':'application/json, text/event-stream'}) as client:
            response=await asyncio.wait_for(client.post('/mcp',json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'keyword_search','arguments':{'keyword':'engineer','page_size':1}}}),2)
            result=response.json()['result']
            assert result['isError']
            text=result['content'][0]['text']
            assert 'This GSA CALC+ install has used its hourly budget of 500 government calls. Try again in about ' in text
            assert text.rstrip().endswith('minutes.')
            assert 'upstream attempts' not in text and 'Retry after' not in text

@pytest.mark.asyncio
async def test_provider_429_guidance_survives_mcp_and_prevents_retry(tmp_path,monkeypatch):
    import httpx
    from gsa_calc_mcp import server
    from gsa_calc_mcp.http import create_app
    calls=0
    def upstream(request):
        nonlocal calls
        calls+=1
        return httpx.Response(429,json={'detail':'throttled'},headers={'Retry-After':'2221'})
    monkeypatch.setattr(server,'_pacer',pacer(tmp_path))
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as upstream_client:
        monkeypatch.setattr(server,'_client',upstream_client)
        app=create_app()
        async with app.app.router.lifespan_context(app.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://localhost:8080',headers={'Accept':'application/json, text/event-stream'}) as client:
                expected=("The government's GSA CALC+ API is limiting requests right now. "
                          "This is on the government's side. Try again in about 38 minutes.")
                for _ in range(2):
                    response=await asyncio.wait_for(client.post('/mcp',json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'keyword_search','arguments':{'keyword':'engineer','page_size':1}}}),2)
                    assert int(response.headers['x-1102tools-provider-retry-after']) >= 2200
                    result=response.json()['result']
                    assert result['isError'] and expected in result['content'][0]['text']
                    assert 'throttled' not in result['content'][0]['text']
    assert calls==1


# ===========================================================================
# Consolidated from test_response_cache_hosted.py
# ===========================================================================

"""Hosted response cache: hits skip pacing and budget, errors are never stored."""
import asyncio
import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from gsa_calc_mcp import server
from gsa_calc_mcp._response_cache import ResponseCache
from gsa_calc_mcp._throughput import GsaCalcPacer
from gsa_calc_mcp.http import create_app

BODY = {
    "hits": {"total": {"value": 1, "relation": "eq"}, "hits": [{"_source": {
        "labor_category": "Engineer II", "vendor_name": "Acme", "current_price": 101.5,
    }}]},
    "aggregations": {"wage_stats": {"count": 1, "min": 101.5, "max": 101.5, "avg": 101.5}},
}


class FakeClock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def upstream(monkeypatch, tmp_path):
    """Real pacer and budget file, fake clock, recorded GSA answers."""
    clock = FakeClock()
    pacer = GsaCalcPacer(
        environment={"FEDERAL_API_MIN_INTERVAL_SECONDS": "0.6"},
        pacing_dir=tmp_path, clock=clock, sleep=clock.sleep,
    )
    monkeypatch.setattr(server, "_pacer", pacer)
    monkeypatch.setattr(server, "_cache", ResponseCache(
        enabled=True, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024))
    state = {"requests": [], "responses": []}

    def handler(request):
        state["requests"].append(str(request.url))
        if state["responses"]:
            return state["responses"].pop(0)
        return httpx.Response(200, json=BODY)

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


def test_a_hit_uses_no_pacing_and_no_budget(upstream):
    async def calls():
        first = await server.keyword_search(keyword="engineer")
        second = await server.keyword_search(keyword="engineer")
        third = await server.keyword_search(keyword="analyst")
        return first, second, third

    first, second, third = asyncio.run(upstream["run"](calls))
    assert first == second
    assert len(upstream["requests"]) == 2
    assert upstream["budget_starts"]() == 2
    assert server._cache.stats()["hits"] == 1 and server._cache.stats()["misses"] == 2


def test_cached_answers_match_uncached_answers(upstream, monkeypatch):
    cases = [
        ("keyword_search", {"keyword": "engineer"}),
        ("exact_search", {"field": "labor_category", "value": "Engineer II"}),
        ("suggest_contains", {"field": "labor_category", "term": "engineer"}),
        ("filtered_browse", {"education_level": "BA"}),
        ("igce_benchmark", {"labor_category": "engineer"}),
        ("price_reasonableness_check", {"labor_category": "engineer", "proposed_rate": 120}),
        ("vendor_rate_card", {"vendor_name": "Acme"}),
        ("sin_analysis", {"sin_code": "541330ENG"}),
    ]

    async def every_tool():
        return [await getattr(server, name)(**args) for name, args in cases]

    cached_miss = asyncio.run(upstream["run"](every_tool))
    # Some tools ask GSA the same question, so even the first pass shares calls.
    distinct = len(set(upstream["requests"]))
    assert len(upstream["requests"]) == distinct
    cached_hit = asyncio.run(upstream["run"](every_tool))
    assert len(upstream["requests"]) == distinct
    monkeypatch.setattr(server, "_cache", ResponseCache(
        enabled=False, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024))
    uncached = asyncio.run(upstream["run"](every_tool))
    assert cached_miss == cached_hit == uncached
    assert len(upstream["requests"]) == distinct + len(cases)


def test_errors_and_rate_limits_are_not_cached(upstream):
    upstream["responses"] += [
        httpx.Response(500, text="boom"),
        httpx.Response(429, headers={"Retry-After": "1"}, text="slow down"),
        httpx.Response(200, text="<html>maintenance</html>"),
    ]

    async def calls():
        with pytest.raises(RuntimeError):
            await server._get("keyword=engineer")
        with pytest.raises(ToolError):
            await server._get("keyword=engineer")
        with pytest.raises(RuntimeError, match="sent an unreadable response"):
            await server._get("keyword=engineer")
        return await server._get("keyword=engineer")

    assert asyncio.run(upstream["run"](calls)) == BODY
    assert len(upstream["requests"]) == 4
    assert server._cache.stats()["entries"] == 1


def test_health_reports_cache_counts():
    with TestClient(create_app()) as client:
        cache = client.get("/health").json()["cache"]
    assert set(cache) == {"hits", "misses", "entries", "bytes", "monitor"}
    assert all(isinstance(cache[name], int) for name in ("hits", "misses", "entries", "bytes"))
    assert set(cache["monitor"]) == {"hits", "misses"}


# ===========================================================================
# Consolidated from test_hosted_budget_contract.py
# ===========================================================================

"""Hosted durable admission counts tool calls; each tool must stay within its reserved budget."""
import pytest
from gsa_calc_mcp import server

CASES={
 'keyword_search':{'keyword':'engineer'},
 'exact_search':{'field':'labor_category','value':'Engineer II'},
 'suggest_contains':{'field':'labor_category','term':'engineer'},
 'filtered_browse':{'education_level':'BA'},
 'igce_benchmark':{'labor_category':'engineer'},
 'price_reasonableness_check':{'labor_category':'engineer','proposed_rate':120},
 'vendor_rate_card':{'vendor_name':'Booz Allen'},
 'sin_analysis':{'sin_code':'541330ENG'},
}

# Matches toolBudgetCost() in deploy/gsa-calc/src/hourly-budget.ts.
EXPECTED_CALLS={
 'vendor_rate_card': 2,
}

@pytest.mark.asyncio
async def test_every_published_tool_has_a_budget_case():
    assert {t.name for t in await server.mcp.list_tools()}==set(CASES)

@pytest.mark.asyncio
@pytest.mark.parametrize('name,args',CASES.items())
async def test_tool_upstream_request_budget(monkeypatch,name,args):
    calls=[]
    async def get(query):
        calls.append(query)
        if 'suggest-contains=vendor_name:' in query:
            return {
                'hits':{'total':{'value':10,'relation':'eq'},'hits':[]},
                'aggregations':{
                    'vendor_name':{
                        'buckets':[{'key':'BOOZ ALLEN HAMILTON INC','doc_count':10}],
                        'sum_other_doc_count':0,
                        'doc_count_error_upper_bound':0,
                    },
                },
            }
        return {'hits':{'total':{'value':0,'relation':'eq'},'hits':[]},'aggregations':{}}
    monkeypatch.setattr(server,'_get',get)
    await getattr(server,name)(**args)
    assert len(calls)==EXPECTED_CALLS.get(name, 1)
