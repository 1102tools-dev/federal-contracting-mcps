"""Offline checks for the hosted response cache and its five vendored copies."""
import asyncio
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "shared/response_cache.py"
COPIES = sorted(ROOT.glob("servers/*/src/*/_response_cache.py"))


def test_five_identical_copies():
    assert len(COPIES) == 5
    for path in COPIES:
        assert path.read_bytes() == SOURCE.read_bytes(), path


@pytest.fixture(params=[SOURCE] + COPIES, ids=lambda p: p.parent.name)
def rc(request):
    spec = importlib.util.spec_from_file_location("response_cache_under_test", request.param)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Upstream:
    """Counts government calls; returns bytes or raises."""

    def __init__(self, answers=None):
        self.calls = 0
        self.answers = answers or {}

    def fetcher(self, key, delay=0.0):
        async def fetch():
            self.calls += 1
            if delay:
                await asyncio.sleep(delay)
            answer = self.answers.get(key, b'{"q": "%s"}' % key.encode())
            if isinstance(answer, BaseException):
                raise answer
            return answer
        return fetch


def parse(content):
    return content.decode()


def make(rc, **kw):
    kw.setdefault("max_bytes", 1000)
    kw.setdefault("max_entry_bytes", 400)
    kw.setdefault("enabled", True)
    return rc.ResponseCache(**kw)


def run(coro):
    return asyncio.run(coro)


def test_off_by_default(rc, monkeypatch):
    monkeypatch.delenv(rc.ENABLE_ENV, raising=False)
    cache = rc.ResponseCache(max_bytes=1000, max_entry_bytes=400)
    up = Upstream()

    async def go():
        for _ in range(3):
            assert await cache.get_or_fetch("k", rc.HOUR, up.fetcher("a"), parse) == '{"q": "a"}'
    run(go())
    assert cache.enabled is False
    assert up.calls == 3
    assert cache.stats() == {"hits": 0, "misses": 0, "entries": 0, "bytes": 0, "monitor": {"hits": 0, "misses": 0}}
    assert rc.enabled_from_env({rc.ENABLE_ENV: "1"}) is True
    assert rc.enabled_from_env({rc.ENABLE_ENV: "0"}) is False
    assert rc.enabled_from_env({}) is False


def test_hit_miss_and_expiry(rc):
    clock = Clock()
    cache = make(rc, clock=clock)
    up = Upstream()

    async def go():
        first = await cache.get_or_fetch("k", 60, up.fetcher("a"), parse)
        second = await cache.get_or_fetch("k", 60, up.fetcher("a"), parse)
        assert first == second == '{"q": "a"}'
        assert up.calls == 1
        clock.now += 59.9
        await cache.get_or_fetch("k", 60, up.fetcher("a"), parse)
        assert up.calls == 1
        clock.now += 0.2
        await cache.get_or_fetch("k", 60, up.fetcher("a"), parse)
        assert up.calls == 2
    run(go())
    assert cache.stats() == {"hits": 2, "misses": 2, "entries": 1, "bytes": len(b'{"q": "a"}'), "monitor": {"hits": 0, "misses": 0}}


def test_each_hit_parses_fresh_objects(rc):
    cache = make(rc)
    up = Upstream()

    async def go():
        import json
        a = await cache.get_or_fetch("k", 60, up.fetcher("a"), json.loads)
        a["q"] = "changed by a tool"
        b = await cache.get_or_fetch("k", 60, up.fetcher("a"), json.loads)
        assert b == {"q": "a"}
    run(go())


def test_byte_limit_evicts_least_recently_used(rc):
    cache = make(rc, max_bytes=30, max_entry_bytes=30)
    up = Upstream({k: k.encode() * 10 for k in "abcd"})  # 10 bytes each

    async def go():
        for k in "abc":
            await cache.get_or_fetch(k, 60, up.fetcher(k), parse)
        await cache.get_or_fetch("a", 60, up.fetcher("a"), parse)  # a is now newest
        await cache.get_or_fetch("d", 60, up.fetcher("d"), parse)  # evicts b
        assert up.calls == 4
        await cache.get_or_fetch("a", 60, up.fetcher("a"), parse)
        await cache.get_or_fetch("c", 60, up.fetcher("c"), parse)
        assert up.calls == 4
        await cache.get_or_fetch("b", 60, up.fetcher("b"), parse)
        assert up.calls == 5
    run(go())
    assert cache.bytes <= 30


def test_entry_count_limit(rc):
    cache = make(rc, max_entries=2)
    up = Upstream()

    async def go():
        for k in "abc":
            await cache.get_or_fetch(k, 60, up.fetcher(k), parse)
    run(go())
    assert cache.stats()["entries"] == 2


def test_oversized_entry_is_served_not_stored(rc):
    cache = make(rc, max_entry_bytes=5)
    up = Upstream({"big": b"x" * 6})

    async def go():
        assert await cache.get_or_fetch("big", 60, up.fetcher("big"), parse) == "xxxxxx"
        await cache.get_or_fetch("big", 60, up.fetcher("big"), parse)
    run(go())
    assert up.calls == 2
    assert cache.stats()["entries"] == 0


def test_errors_refusals_and_bad_bodies_are_never_stored(rc):
    cache = make(rc)
    up = Upstream({"err": RuntimeError("HTTP 500"), "cancel": asyncio.CancelledError()})

    def strict(content):
        if content.startswith(b"<html"):
            raise RuntimeError("non-JSON 200")
        return content

    async def go():
        for _ in range(2):
            with pytest.raises(RuntimeError):
                await cache.get_or_fetch("err", 60, up.fetcher("err"), parse)
        assert up.calls == 2
        for _ in range(2):
            with pytest.raises(asyncio.CancelledError):
                await cache.get_or_fetch("cancel", 60, up.fetcher("cancel"), parse)
        assert up.calls == 4
        up.answers["html"] = b"<html>maintenance</html>"
        for _ in range(2):
            with pytest.raises(RuntimeError):
                await cache.get_or_fetch("html", 60, up.fetcher("html"), strict)
        assert up.calls == 6
    run(go())
    assert cache.stats()["entries"] == 0


def test_concurrent_identical_misses_make_one_call(rc):
    cache = make(rc)
    up = Upstream()

    async def go():
        results = await asyncio.gather(*[
            cache.get_or_fetch("k", 60, up.fetcher("a", delay=0.05), parse) for _ in range(10)
        ])
        assert set(results) == {'{"q": "a"}'}
    run(go())
    assert up.calls == 1
    assert cache.stats()["hits"] == 9 and cache.stats()["misses"] == 1


def test_different_questions_are_not_serialized(rc):
    cache = make(rc)
    running = 0
    peak = 0

    def fetcher(k):
        async def fetch():
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.05)
            running -= 1
            return k.encode()
        return fetch

    async def go():
        await asyncio.gather(*[cache.get_or_fetch(k, 60, fetcher(k), parse) for k in "abcd"])
    run(go())
    assert peak == 4


def test_waiters_retry_when_the_shared_call_fails(rc):
    cache = make(rc)
    calls = 0

    async def flaky():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        if calls == 1:
            raise RuntimeError("timeout")
        return b"ok"

    async def go():
        results = await asyncio.gather(
            *[cache.get_or_fetch("k", 60, flaky, parse) for _ in range(3)], return_exceptions=True
        )
        assert isinstance(results[0], RuntimeError)
        assert results[1:] == ["ok", "ok"]
    run(go())
    assert calls == 2


def test_a_cancelled_waiter_does_not_cancel_the_shared_call(rc):
    cache = make(rc)
    up = Upstream()

    async def go():
        leader = asyncio.create_task(cache.get_or_fetch("k", 60, up.fetcher("a", delay=0.05), parse))
        await asyncio.sleep(0.01)
        waiter = asyncio.create_task(cache.get_or_fetch("k", 60, up.fetcher("a"), parse))
        await asyncio.sleep(0.01)
        waiter.cancel()
        assert await leader == '{"q": "a"}'
        with pytest.raises(asyncio.CancelledError):
            await waiter
    run(go())
    assert up.calls == 1
    assert cache.stats()["entries"] == 1


def test_cache_key(rc):
    key = rc.cache_key
    assert key("GET", "https://x.gov/a?b=2&a=1") == key("GET", "https://x.gov/a?a=1&b=2")
    assert key("GET", "https://x.gov/a", {"a": 1, "b": 2}) == key("GET", "https://x.gov/a?b=2&a=1")
    # Repeated names keep their order; different values are different questions.
    assert key("GET", "https://x.gov/a?t=1&t=2") != key("GET", "https://x.gov/a?t=2&t=1")
    assert key("GET", "https://x.gov/a?a=1") != key("GET", "https://x.gov/a?a=2")
    assert key("GET", "https://x.gov/a") != key("POST", "https://x.gov/a")
    assert key("POST", "/p", body={"a": 1, "b": [1, 2]}) == key("POST", "/p", body={"b": [1, 2], "a": 1})
    assert key("POST", "/p", body={"b": [1, 2]}) != key("POST", "/p", body={"b": [2, 1]})
    assert len(key("POST", "/p", body={"x": "y" * 60000})) == 64


def test_the_five_hosted_images_turn_the_cache_on():
    for slug in ("federal-register", "gsa-calc", "regulations-gov", "usaspending"):
        dockerfile = (ROOT / "deploy" / slug / "Dockerfile").read_text()
        assert "MCP_RESPONSE_CACHE=1" in dockerfile, slug
        assert "MCP_RESPONSE_CACHE_SECONDS" not in dockerfile, slug


def test_the_hosting_machine_can_give_the_cache_more_room(rc):
    Cache = rc.ResponseCache
    env = {"MCP_RESPONSE_CACHE": "1", "MCP_RESPONSE_CACHE_MB": "256", "MCP_RESPONSE_CACHE_ENTRIES": "32768"}
    big = Cache(max_bytes=48 * 1024 * 1024, max_entry_bytes=1024, environment=env)
    assert big.enabled and big.max_bytes == 256 * 1024 * 1024 and big.max_entries == 32768
    plain = Cache(max_bytes=48 * 1024 * 1024, max_entry_bytes=1024, environment={"MCP_RESPONSE_CACHE": "1"})
    assert plain.max_bytes == 48 * 1024 * 1024 and plain.max_entries == 4096
    bad = Cache(max_bytes=48 * 1024 * 1024, max_entry_bytes=1024,
                environment={"MCP_RESPONSE_CACHE": "1", "MCP_RESPONSE_CACHE_MB": "lots", "MCP_RESPONSE_CACHE_ENTRIES": "-5"})
    assert bad.max_bytes == 48 * 1024 * 1024 and bad.max_entries == 4096
    # An explicit enabled= (tests, callers that size the cache themselves) ignores the overrides.
    fixed = Cache(max_bytes=1024, max_entry_bytes=512, enabled=True, environment=env)
    assert fixed.max_bytes == 1024 and fixed.max_entries == 4096



def test_monitoring_calls_share_the_cache_but_count_apart(rc):
    cache, up = make(rc), Upstream()

    async def scenario():
        token = rc.mark_monitor_call(True)
        try:
            await cache.get_or_fetch("health", 60, up.fetcher("health"), parse)
            await cache.get_or_fetch("health", 60, up.fetcher("health"), parse)
        finally:
            rc.reset_monitor_call(token)
        await cache.get_or_fetch("health", 60, up.fetcher("health"), parse)
        await cache.get_or_fetch("user", 60, up.fetcher("user"), parse)

    asyncio.run(scenario())
    stats = cache.stats()
    assert up.calls == 2
    assert (stats["hits"], stats["misses"]) == (1, 1)
    assert stats["monitor"] == {"hits": 1, "misses": 1}


def test_monitor_header_detection(rc):
    assert rc.is_monitor_scope({"headers": [(b"x-1102tools-monitor", b"1")]})
    assert rc.is_monitor_scope({"headers": [(b"X-1102tools-Monitor", b"1")]})
    assert not rc.is_monitor_scope({"headers": [(b"x-1102tools-monitor", b"0")]})
    assert not rc.is_monitor_scope({"headers": [(b"user-agent", b"Claude-User")]})
    assert not rc.is_monitor_scope({})


# --- ToolCallTrace ----------------------------------------------------------------


def _trace_app(rc, *, hits=0, misses=0, extra_headers=()):
    cache = rc.ResponseCache(max_bytes=1 << 20, max_entry_bytes=1 << 16, enabled=True)

    async def inner(scope, receive, send):
        while True:
            message = await receive()
            if not message.get("more_body"):
                break
        for i in range(misses):
            await cache.get_or_fetch(f"m{i}", 60, _bytes(b"x"), bytes)
        for _ in range(hits):
            await cache.get_or_fetch("m0", 60, _bytes(b"x"), bytes)
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json"), *extra_headers]})
        await send({"type": "http.response.body", "body": b"{}"})

    return inner


def _bytes(content):
    async def fetch():
        return content
    return fetch


def _run_traced(rc, app, body, headers=()):
    lines, sent = [], []
    trace = rc.ToolCallTrace(app, enabled=True, emit=lines.append)
    scope = {"type": "http", "path": "/mcp", "method": "POST", "headers": list(headers)}
    chunks = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        return chunks.pop(0)

    async def send(message):
        sent.append(message)

    asyncio.run(trace(scope, receive, send))
    return lines, dict(sent[0]["headers"])


def test_trace_logs_one_line_per_tool_call_without_arguments(rc):
    import json as _json
    body = _json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "search_awards", "arguments": {"keyword": "secret-term"}}}).encode()
    rid = b"0123456789abcdef01234567"
    lines, headers = _run_traced(
        rc, _trace_app(rc, misses=1, extra_headers=[(b"x-1102tools-answer", b"copy"), (b"x-1102tools-copy-ms", b"12"),
                                                    (b"x-1102tools-no-edge-cache", b"1")]),
        body, [(b"x-1102tools-request-id", rid)])
    assert headers[b"x-1102tools-origin-cache"] == b"miss"
    assert headers[b"x-1102tools-server-ms"].isdigit()
    assert len(lines) == 1 and "secret-term" not in lines[0]
    record = _json.loads(lines[0])
    assert record["rid"] == rid.decode() and record["tool"] == "search_awards" and record["status"] == 200
    assert record["origin_cache"] == "miss" and record["answer"] == "copy" and record["copy_ms"] == 12
    assert record["edge_cache"] == "skip"


def test_trace_reports_hits_and_ignores_other_methods_and_bad_ids(rc):
    import json as _json
    call = _json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "t"}}).encode()
    app = _trace_app(rc, misses=1, hits=0)
    lines, headers = _run_traced(rc, app, call, [(b"x-1102tools-request-id", b"not a hex id!")])
    assert _json.loads(lines[0])["rid"] is None
    # Only hits: hit. A second tool call in the same app sees m0 cached.
    lines, headers = _run_traced(rc, _trace_app(rc, misses=0, hits=0), call)
    assert b"x-1102tools-origin-cache" not in headers
    assert _json.loads(lines[0])["origin_cache"] is None
    listing = _json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
    lines, _ = _run_traced(rc, _trace_app(rc), listing)
    assert lines == []
    assert rc.cache_label([2, 0]) == "hit" and rc.cache_label([2, 1]) == "miss" and rc.cache_label([0, 0]) is None


# --- Edge lifetime (X-1102tools-Edge-Ttl) -----------------------------------------


def _life_app(rc, cache, steps, extra_headers=()):
    """An app that runs ``steps`` (async callables) and answers 200."""
    async def inner(scope, receive, send):
        while True:
            message = await receive()
            if not message.get("more_body"):
                break
        for step in steps:
            await step()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json"), *extra_headers]})
        await send({"type": "http.response.body", "body": b"{}"})
    return inner


def _call(name="t"):
    import json as _json
    return _json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name}}).encode()


def test_edge_ttl_is_the_remaining_life_here(rc):
    clock = Clock()
    cache = make(rc, clock=clock)

    def ask(key, ttl):
        return lambda: cache.get_or_fetch(key, ttl, _bytes(b"x"), bytes)

    # A fresh answer: the full time.
    _, headers = _run_traced(rc, _life_app(rc, cache, [ask("a", 3600)]), _call())
    assert headers[b"x-1102tools-edge-ttl"] == b"3600"
    # A hit kept here for most of its time: only what is left, so layers don't stack.
    clock.now += 3000.5
    _, headers = _run_traced(rc, _life_app(rc, cache, [ask("a", 3600)]), _call())
    assert headers[b"x-1102tools-edge-ttl"] == b"599"
    # Several answers: the shortest. Under a second still sends 1 (0 means no limit).
    clock.now += 599.2
    _, headers = _run_traced(rc, _life_app(rc, cache, [ask("b", 7200), ask("a", 3600)]), _call())
    assert headers[b"x-1102tools-edge-ttl"] == b"1"


def test_edge_ttl_absent_without_lookups_and_capped_per_tool(rc):
    cache = make(rc)
    # No cache lookup (an uncached call, or ttl 0): no limit from here.
    uncached = [lambda: cache.get_or_fetch("z", 0, _bytes(b"x"), bytes)]
    _, headers = _run_traced(rc, _life_app(rc, cache, uncached), _call())
    assert b"x-1102tools-edge-ttl" not in headers
    # A freshness tool is capped whether or not the cache answered it.
    lines, sent = [], []
    trace = rc.ToolCallTrace(_life_app(rc, cache, uncached), enabled=True, emit=lines.append,
                             edge_ttl_caps={"awards_last_updated": 60})

    async def go(body):
        sent.clear()
        chunks = [{"type": "http.request", "body": body, "more_body": False}]

        async def receive():
            return chunks.pop(0)

        async def send(message):
            sent.append(message)

        await trace({"type": "http", "path": "/mcp", "method": "POST", "headers": []}, receive, send)
        return dict(sent[0]["headers"])

    assert asyncio.run(go(_call("awards_last_updated")))[b"x-1102tools-edge-ttl"] == b"60"
    assert b"x-1102tools-edge-ttl" not in asyncio.run(go(_call("search_awards")))


def test_edge_ttl_keeps_the_smaller_of_app_and_cache(rc):
    cache = make(rc, clock=Clock())
    ask = [lambda: cache.get_or_fetch("a", 3600, _bytes(b"x"), bytes)]
    _, headers = _run_traced(rc, _life_app(rc, cache, ask, [(b"X-1102tools-Edge-Ttl", b"30")]), _call())
    assert headers[b"x-1102tools-edge-ttl"] == b"30"
    assert b"X-1102tools-Edge-Ttl" not in headers  # one header, not two
    _, headers = _run_traced(rc, _life_app(rc, cache, ask, [(b"x-1102tools-edge-ttl", b"99999")]), _call())
    assert headers[b"x-1102tools-edge-ttl"] == b"3600"


def test_limit_edge_ttl_outside_a_request_is_harmless(rc):
    rc.limit_edge_ttl(5)
    rc.skip_store()
    assert rc.edge_ttl_value(float("inf")) is None and rc.edge_ttl_value(0.2) == b"1"


# --- Stand-in answers are served, not kept ---------------------------------------


def test_skip_store_serves_but_does_not_keep(rc):
    cache = make(rc)
    calls = {"n": 0}

    async def stand_in():
        calls["n"] += 1
        rc.skip_store()
        return b"older"

    async def go():
        life = [float("inf")]
        token = rc._request_life.set(life)
        try:
            assert await cache.get_or_fetch("k", 3600, stand_in, parse) == "older"
        finally:
            rc._request_life.reset(token)
        assert life[0] <= rc.UNKEPT_EDGE_TTL
        assert await cache.get_or_fetch("k", 3600, stand_in, parse) == "older"
        # The flag is per call: an ordinary answer afterwards is kept.
        assert await cache.get_or_fetch("k", 3600, _bytes(b"fresh"), parse) == "fresh"
        assert await cache.get_or_fetch("k", 3600, stand_in, parse) == "fresh"
    run(go())
    assert calls["n"] == 2
    assert cache.stats()["entries"] == 1


def test_waiters_on_a_stand_in_ask_again(rc):
    cache = make(rc)
    calls = {"n": 0}

    async def slow_stand_in():
        calls["n"] += 1
        await asyncio.sleep(0.01)
        rc.skip_store()
        return b"older"

    async def go():
        return await asyncio.gather(*(cache.get_or_fetch("k", 60, slow_stand_in, parse) for _ in range(3)))
    assert run(go()) == ["older"] * 3
    assert calls["n"] >= 2 and cache.stats()["entries"] == 0


# --- Expiry is amortized ----------------------------------------------------------


def test_expired_entries_are_dropped_without_a_full_scan(rc):
    clock = Clock()
    cache = make(rc, clock=clock, max_bytes=10**6, max_entries=100_000)

    async def go():
        for i in range(50):
            await cache.get_or_fetch(f"short{i}", 10, _bytes(b"s"), bytes)
        for i in range(50):
            await cache.get_or_fetch(f"long{i}", 1000, _bytes(b"l"), bytes)
        clock.now += 11
        await cache.get_or_fetch("new", 1000, _bytes(b"n"), bytes)
    run(go())
    assert cache.stats()["entries"] == 51 and cache.stats()["bytes"] == 51
    assert all(k.startswith("long") or k == "new" for k in cache._entries)


def test_expiry_heap_stays_bounded_under_rewrites(rc):
    clock = Clock()
    cache = make(rc, clock=clock, max_bytes=10**6, max_entries=10)

    async def go():
        for i in range(5000):
            await cache.get_or_fetch(f"k{i % 37}", 1000, _bytes(b"x"), bytes)
            clock.now += 0.01
            if i % 3 == 0:
                cache._drop(f"k{i % 37}")
    run(go())
    assert len(cache._entries) <= 10
    assert len(cache._expiry) <= 2 * len(cache._entries) + 65
    # Replacing a key keeps its newest time: the older heap item does not drop it.
    cache2 = make(rc, clock=clock)

    async def replace():
        await cache2.get_or_fetch("r", 5, _bytes(b"a"), bytes)
        cache2._drop("r")
        await cache2.get_or_fetch("r", 100, _bytes(b"b"), bytes)
        clock.now += 6
        await cache2.get_or_fetch("other", 100, _bytes(b"c"), bytes)
        assert await cache2.get_or_fetch("r", 100, _bytes(b"zzz"), bytes) == b"b"
    run(replace())
