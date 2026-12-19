"""Hosted local contracts copy: answers some upstream requests before the live API.

A fake copy service (httpx.MockTransport) stands in for the origin's copy
container; a fake USAspending answers the live path through the real pacer and
budget file, as in test_hosted.py.
"""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from starlette.testclient import TestClient

from usaspending_gov_mcp import server
from usaspending_gov_mcp._response_cache import ResponseCache
from usaspending_gov_mcp._throughput import USASpendingPacer
from usaspending_gov_mcp.constants import BASE_URL
from usaspending_gov_mcp.http import create_app

AWARD_ID = "CONT_AWD_N0002424C0085_9700_N0002421D0001_9700"
LIVE_AWARD = {"id": 123456789, "generated_unique_award_id": AWARD_ID, "piid": "N0002424C0085",
              "total_obligation": 1250000.5, "description": "LIVE"}
COPY_AWARD = {"id": None, "generated_unique_award_id": AWARD_ID, "piid": "N0002424C0085",
              "total_obligation": 1250000.501, "description": "LIVE"}
COPY_URL = "http://usaspending-copy:8080"
REAL_MONOTONIC = time.monotonic  # the event loop's clock; the fixture fakes it
HEADERS = {"host": "localhost:8080", "accept": "application/json, text/event-stream"}


class FakeClock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def env(monkeypatch, tmp_path):
    clock = FakeClock()
    monkeypatch.setattr(server, "_pacer", USASpendingPacer(
        environment={"FEDERAL_API_MIN_INTERVAL_SECONDS": "0.6"},
        pacing_dir=tmp_path, clock=clock, sleep=clock.sleep))
    monkeypatch.setattr(server, "_cache", ResponseCache(
        enabled=True, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024, clock=clock))
    monkeypatch.setattr(server.time, "monotonic", clock)
    monkeypatch.setattr(server, "_version", (None, float("-inf")))
    monkeypatch.setattr(server, "_version_lock", None)
    monkeypatch.setattr(server, "_copy_stats", {})
    monkeypatch.setattr(server, "_copy_version_state", (None, float("-inf")))
    monkeypatch.setattr(server, "_copy_version_lock", None)
    monkeypatch.setattr(server, "_copy_slow", server.collections.OrderedDict())
    for name in (server.COPY_URL_ENV, server.COPY_TOOLS_ENV, server.COPY_MODE_ENV,
                 server.COPY_SHADOW_RATE_ENV, server.COPY_TIMEOUT_ENV, server.COPY_TOOL_TIMEOUTS_ENV):
        monkeypatch.delenv(name, raising=False)
    state = {"live": [], "copy": [], "copy_reply": None, "copy_delay": 0.0, "copy_health": None, "health_reads": 0}

    def live(request):
        state["live"].append(request.url.path)
        if request.url.path == "/api/v2/awards/last_updated/":
            return httpx.Response(200, json={"last_updated": "10/08/2026"})
        return httpx.Response(200, json=LIVE_AWARD)

    async def copy(request):
        if request.url.path == "/health":
            state["health_reads"] += 1
            health = state["copy_health"]
            return httpx.Response(200, json=health) if health is not None else httpx.Response(404)
        state["copy"].append(json.loads(request.content))
        if state["copy_delay"]:
            await asyncio.sleep(state["copy_delay"])
        reply = state["copy_reply"]
        if isinstance(reply, httpx.Response):
            return reply
        return httpx.Response(200, json=reply)

    async def run(coro_factory):
        server._client = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(live))
        server._copy_client = httpx.AsyncClient(transport=httpx.MockTransport(copy))
        try:
            result = await coro_factory()
            while server._copy_background:  # let shadow comparisons finish
                await asyncio.gather(*list(server._copy_background))
            return result
        finally:
            await server._client.aclose()
            await server._copy_client.aclose()
            server._client = None
            server._copy_client = None

    def budget_starts():
        files = list(tmp_path.glob("*.json"))
        return len(json.loads(files[0].read_text())["starts"]) if files else 0

    def enable(tools="get_award_detail", mode=None):
        monkeypatch.setenv(server.COPY_URL_ENV, COPY_URL)
        monkeypatch.setenv(server.COPY_TOOLS_ENV, tools)
        if mode:
            monkeypatch.setenv(server.COPY_MODE_ENV, mode)

    state.update(run=run, budget_starts=budget_starts, enable=enable)
    return state


def call(name, **args):
    """Call a tool the way the MCP server does, through its registered entry point."""
    return server.mcp._tool_manager.get_tool(name).fn(**args)


async def detail():
    result = await call("get_award_detail", generated_award_id=AWARD_ID)
    return {k: v for k, v in result.items() if k != "data_note"}  # the tool's own note


def test_off_by_default(env):
    env["copy_reply"] = {"answer": COPY_AWARD, "data_date": "2026-12-17"}
    result = asyncio.run(env["run"](detail))
    assert result == LIVE_AWARD
    assert env["copy"] == []
    assert server.copy_stats() is None


def test_tool_not_listed_takes_the_live_path(env):
    env["enable"](tools="search_awards, get_award_count")
    env["copy_reply"] = {"answer": COPY_AWARD, "data_date": "2026-12-17"}
    result = asyncio.run(env["run"](detail))
    assert result == LIVE_AWARD
    assert env["copy"] == []


def test_copy_answer_is_used_and_skips_pacer_budget_and_version_read(env):
    env["enable"]()
    env["copy_reply"] = {"answer": COPY_AWARD, "data_date": "2026-12-17"}
    result = asyncio.run(env["run"](detail))
    assert result == COPY_AWARD
    assert env["copy"] == [{"method": "GET", "path": f"/api/v2/awards/{AWARD_ID}/",
                            "params": {}, "body": None, "seconds": 6.0}]
    # Neither the award nor USAspending's load date was asked upstream.
    assert env["live"] == []
    assert env["budget_starts"]() == 0
    assert server.copy_stats()["counts"]["get_award_detail"]["answered"] == 1


def test_copy_pass_takes_the_live_path(env):
    env["enable"]()
    env["copy_reply"] = {"pass": "unsupported filter"}
    result = asyncio.run(env["run"](detail))
    assert result == LIVE_AWARD
    assert env["live"] == ["/api/v2/awards/last_updated/", f"/api/v2/awards/{AWARD_ID}/"]
    assert env["budget_starts"]() == 2
    counts = server.copy_stats()["counts"]["get_award_detail"]
    assert counts["passed"] == 1
    assert counts["pass_reasons"] == {"unsupported_filter": 1}
    assert counts["timeout"] == counts["error"] == counts["answered"] == 0


def test_copy_timeout_pass_counts_as_timeout(env):
    env["enable"]()
    env["copy_reply"] = {"pass": "timeout"}
    assert asyncio.run(env["run"](detail)) == LIVE_AWARD
    counts = server.copy_stats()["counts"]["get_award_detail"]
    assert counts["timeout"] == 1
    assert counts["passed"] == 0


def test_pass_reasons_are_bounded(env, monkeypatch):
    env["enable"]()
    monkeypatch.setattr(server, "_COPY_REASON_MAX", 2)
    for reason in ("a", "b", "c/../X", "a"):
        server._count_outcome("get_award_detail", "passed", reason)
    reasons = server.copy_stats()["counts"]["get_award_detail"]["pass_reasons"]
    assert reasons == {"a": 2, "b": 1, "other": 1}


def test_copy_timeout_setting(monkeypatch):
    monkeypatch.delenv(server.COPY_TIMEOUT_ENV, raising=False)
    assert server._copy_timeout() == 6.5
    monkeypatch.setenv(server.COPY_TIMEOUT_ENV, "8")
    assert server._copy_timeout() == 8.5
    for bad in ("nope", "0", "-1", "inf"):
        monkeypatch.setenv(server.COPY_TIMEOUT_ENV, bad)
        assert server._copy_timeout() == 6.5


@pytest.mark.parametrize("reply", [
    httpx.Response(503, json={"answer": COPY_AWARD, "data_date": "2026-12-17"}),
    httpx.Response(200, text="not json"),
    httpx.Response(200, json={"answer": COPY_AWARD}),  # no data date
    httpx.Response(200, json={"answer": [1, 2], "data_date": "2026-12-17"}),  # unreadable answer
])
def test_errors_and_malformed_replies_take_the_live_path(env, reply):
    env["enable"]()
    env["copy_reply"] = reply
    assert asyncio.run(env["run"](detail)) == LIVE_AWARD
    counts = server.copy_stats()["counts"]["get_award_detail"]
    assert counts["error"] == 1
    assert counts["passed"] == 0


def test_timeout_takes_the_live_path(env, monkeypatch):
    monkeypatch.setenv(server.COPY_TIMEOUT_ENV, "0.01")
    monkeypatch.setattr(server, "_COPY_TIMEOUT_MARGIN", 0.04)
    # asyncio's timers run on time.monotonic, which the fixture replaces with a fake clock.
    monkeypatch.setattr(server.time, "monotonic", REAL_MONOTONIC)
    env["enable"]()
    env["copy_reply"] = {"answer": COPY_AWARD, "data_date": "2026-12-17"}
    env["copy_delay"] = 1.0
    assert asyncio.run(env["run"](detail)) == LIVE_AWARD
    assert env["live"][-1] == f"/api/v2/awards/{AWARD_ID}/"
    assert server.copy_stats()["counts"]["get_award_detail"]["timeout"] == 1


def test_connection_error_takes_the_live_path(env):
    env["enable"]()

    async def broken():
        server._copy_client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("down"))))
        return await detail()

    assert asyncio.run(env["run"](broken)) == LIVE_AWARD
    assert server.copy_stats()["counts"]["get_award_detail"]["error"] == 1


def test_copy_failures_are_logged_by_type_only(env, capsys):
    """A copy failure that sends the call live is written to stderr (error type or HTTP status, never the request)."""
    env["enable"]()
    env["copy_reply"] = httpx.Response(503, json={"answer": COPY_AWARD, "data_date": "2026-12-17"})
    assert asyncio.run(env["run"](detail)) == LIVE_AWARD
    captured = capsys.readouterr()
    assert "usaspending copy: HTTP 503 from the copy; answering from the live API" in captured.err
    assert AWARD_ID not in captured.err and captured.out == ""


def test_shadow_returns_live_and_counts(env):
    env["enable"](mode="shadow")
    env["copy_reply"] = {"answer": COPY_AWARD, "data_date": "2026-12-17"}
    result = asyncio.run(env["run"](detail))
    # Live answer, paced and counted as before; the copy was asked too.
    assert result == LIVE_AWARD
    assert len(env["copy"]) == 1
    assert env["budget_starts"]() == 2
    counts = server.copy_stats()["counts"]["get_award_detail"]
    # The numeric id (null in the copy) and a 0.001 money difference both match.
    assert counts == {"answered": 1, "cached": 0, "passed": 0, "timeout": 0, "error": 0, "pass_reasons": {},
                      "matched": 1, "mismatched": 0, "mismatch_fields": {}}

    env["copy_reply"] = {"answer": {**COPY_AWARD, "description": "COPY", "piid": "X"},
                         "data_date": "2026-12-17"}
    asyncio.run(env["run"](detail))  # a cache hit still compares
    counts = server.copy_stats()["counts"]["get_award_detail"]
    assert counts["mismatched"] == 1
    assert counts["mismatch_fields"] == {"description": 1, "piid": 1}

    env["copy_reply"] = {"pass": "grant"}
    asyncio.run(env["run"](detail))
    assert server.copy_stats()["counts"]["get_award_detail"]["passed"] == 1
    assert server.copy_stats()["counts"]["get_award_detail"]["pass_reasons"] == {"grant": 1}
    assert server.copy_stats()["mode"] == "shadow"


def test_shadow_sample_rate_zero_never_asks_the_copy(env, monkeypatch):
    env["enable"](mode="shadow")
    monkeypatch.setenv(server.COPY_SHADOW_RATE_ENV, "0")
    assert asyncio.run(env["run"](detail)) == LIVE_AWARD
    assert env["copy"] == []


def test_comparison_rules():
    assert server._differing_fields({"a": 1.0, "id": 5}, {"a": 1.004, "id": None}) == []
    assert server._differing_fields({"a": 1.0}, {"a": 1.01}) == ["a"]
    assert server._differing_fields({"r": [{"award_id": 7, "x": 1}]}, {"r": [{"award_id": None, "x": 1}]}) == []
    assert server._differing_fields({"id": "CONT_A"}, {"id": "CONT_B"}) == ["id"]  # not numeric
    assert server._differing_fields({"a": 1}, {"a": 1, "b": 2}) == ["b"]


def test_http_header_reports_which_path_answered(env, monkeypatch):
    env["enable"]()
    env["copy_reply"] = {"answer": COPY_AWARD, "data_date": "2026-12-17"}
    live_client = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=LIVE_AWARD if "last_updated" not in r.url.path
                                 else {"last_updated": "10/08/2026"})))

    def copy(request):
        return httpx.Response(200, json=env["copy_reply"])

    monkeypatch.setattr(server, "_client", live_client)
    monkeypatch.setattr(server, "_copy_client", httpx.AsyncClient(transport=httpx.MockTransport(copy)))
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_award_detail", "arguments": {"generated_award_id": AWARD_ID}}}
    with TestClient(create_app()) as client:
        first = client.post("/mcp", headers=HEADERS, json=body)
        assert first.status_code == 200
        assert first.headers.get("x-1102tools-answer") == "copy"
        env["copy_reply"] = {"pass": "stale"}
        body["params"]["arguments"]["generated_award_id"] = AWARD_ID.replace("9700_N", "9700_M")
        second = client.post("/mcp", headers=HEADERS, json=body)
        assert second.headers.get("x-1102tools-answer") == "live"
        health = client.get("/health").json()
        assert health["copy"]["counts"]["get_award_detail"]["answered"] == 1
        assert health["copy"]["counts"]["get_award_detail"]["passed"] == 1
        assert health["copy"]["counts"]["get_award_detail"]["pass_reasons"] == {"stale": 1}
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "_copy_client", None)


def test_no_header_or_health_field_without_the_copy(env):
    with TestClient(create_app()) as client:
        resp = client.post("/mcp", headers=HEADERS,
                           json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert "x-1102tools-answer" not in resp.headers
        assert "copy" not in client.get("/health").json()


def test_running_tool_is_tracked_for_every_tool():
    for tool in server.mcp._tool_manager.list_tools():
        assert getattr(tool.fn, "__wrapped__", None) is not None, tool.name
    assert server._running_tool.get() is None


def test_copy_failure_marks_the_answer_not_for_the_edge(env, monkeypatch):
    """A copy error makes the live path stand in; that answer is not kept at the edge. A pass is."""
    env["enable"]()
    env["copy_reply"] = httpx.Response(500, text="down")
    live_client = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=LIVE_AWARD if "last_updated" not in r.url.path
                                 else {"last_updated": "10/08/2026"})))

    def copy(request):
        reply = env["copy_reply"]
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, json=reply)

    monkeypatch.setattr(server, "_client", live_client)
    monkeypatch.setattr(server, "_copy_client", httpx.AsyncClient(transport=httpx.MockTransport(copy)))
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_award_detail", "arguments": {"generated_award_id": AWARD_ID}}}
    with TestClient(create_app()) as client:
        failed = client.post("/mcp", headers=HEADERS, json=body)
        assert failed.headers.get("x-1102tools-answer") == "live"
        assert failed.headers.get("x-1102tools-no-edge-cache") == "1"
        env["copy_reply"] = {"pass": "unsupported_filter"}
        body["params"]["arguments"]["generated_award_id"] = AWARD_ID.replace("9700_N", "9700_M")
        passed = client.post("/mcp", headers=HEADERS, json=body)
        assert passed.headers.get("x-1102tools-answer") == "live"
        assert "x-1102tools-no-edge-cache" not in passed.headers
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "_copy_client", None)


# --- response cache in front of the copy ------------------------------------------------------------------

def _today():
    import datetime
    return str(datetime.date.today())


def test_repeat_is_answered_from_the_cache_without_asking_the_copy(env):
    env["enable"]()
    env["copy_health"] = {"ok": True, "disabled": False, "data_date": _today(), "base": "base-1"}
    env["copy_reply"] = {"answer": COPY_AWARD, "data_date": _today()}

    async def twice():
        return [await detail(), await detail()]

    assert asyncio.run(env["run"](twice)) == [COPY_AWARD, COPY_AWARD]
    assert len(env["copy"]) == 1 and env["health_reads"] == 1
    assert env["live"] == []
    counts = server.copy_stats()["counts"]["get_award_detail"]
    assert counts["answered"] == 1 and counts["cached"] == 1
    keys = list(server._cache._entries)
    assert len(keys) == 1 and keys[0].startswith(f"copy|{_today()}/base-1|")  # one entry, explicitly the copy's


def test_new_copy_version_retires_cached_answers(env):
    env["enable"]()
    env["copy_health"] = {"ok": True, "data_date": _today(), "base": "base-1"}
    env["copy_reply"] = {"answer": COPY_AWARD, "data_date": _today()}
    asyncio.run(env["run"](detail))
    env["copy_health"] = {"ok": True, "data_date": _today(), "base": "base-2"}
    server._copy_version_state = (server._copy_version_state[0], float("-inf"))  # a minute later
    asyncio.run(env["run"](detail))
    assert len(env["copy"]) == 2


def test_copy_and_live_answers_never_share_an_entry(env):
    env["enable"]()
    env["copy_health"] = {"ok": True, "data_date": _today(), "base": "base-1"}
    env["copy_reply"] = {"pass": "unsupported filter"}
    assert asyncio.run(env["run"](detail)) == LIVE_AWARD
    assert all(k.startswith("live|") for k in server._cache._entries)
    env["copy_reply"] = {"answer": COPY_AWARD, "data_date": _today()}
    assert asyncio.run(env["run"](detail)) == COPY_AWARD  # the live answer kept above is not used for the copy


@pytest.mark.parametrize("health", [None, {"ok": True, "disabled": True, "data_date": "2026-12-17"},
                                    {"ok": True, "data_date": "2020-01-01"}, {"ok": False}])
def test_without_a_usable_copy_version_the_copy_is_asked_each_time(env, health):
    env["enable"]()
    env["copy_health"] = health
    env["copy_reply"] = {"answer": COPY_AWARD, "data_date": _today()}

    async def twice():
        return [await detail(), await detail()]

    assert asyncio.run(env["run"](twice)) == [COPY_AWARD, COPY_AWARD]
    assert len(env["copy"]) == 2
    assert not any(k.startswith("copy|") for k in server._cache._entries)


def test_broad_search_tools_wait_less(monkeypatch):
    monkeypatch.delenv(server.COPY_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv(server.COPY_TOOL_TIMEOUTS_ENV, raising=False)
    assert server._copy_timeout("get_award_detail") == 6.5
    assert server._copy_timeout("search_awards") == server._copy_timeout("spending_over_time") == 4.5
    monkeypatch.setenv(server.COPY_TOOL_TIMEOUTS_ENV, "search_awards=2, get_award_detail=3,bad=x,=1")
    assert server._copy_query_seconds("search_awards") == 2.0 and server._copy_query_seconds("get_award_detail") == 3.0
    monkeypatch.setenv(server.COPY_TIMEOUT_ENV, "1")  # a per-tool limit never lengthens the copy's own
    assert server._copy_query_seconds("search_awards") == 1.0


def test_a_request_that_timed_out_goes_live_next_time(env, monkeypatch):
    monkeypatch.setenv(server.COPY_TIMEOUT_ENV, "0.01")
    monkeypatch.setattr(server, "_COPY_TIMEOUT_MARGIN", 0.04)
    monkeypatch.setattr(server.time, "monotonic", REAL_MONOTONIC)
    env["enable"]()
    env["copy_reply"] = {"pass": "timeout"}
    assert asyncio.run(env["run"](detail)) == LIVE_AWARD
    asked = len(env["copy"])
    assert asked == 1 and env["copy"][0]["seconds"] == 0.01
    assert asyncio.run(env["run"](detail)) == LIVE_AWARD
    assert len(env["copy"]) == asked  # not asked again
    counts = server.copy_stats()["counts"]["get_award_detail"]
    assert counts["timeout"] == 1 and counts["pass_reasons"] == {"slow_before": 1}


def test_copy_timeout_does_not_block_the_edge(env, monkeypatch):
    env["enable"]()
    live_client = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=LIVE_AWARD if "last_updated" not in r.url.path
                                 else {"last_updated": "10/08/2026"})))
    monkeypatch.setattr(server, "_client", live_client)
    monkeypatch.setattr(server, "_copy_client", httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"pass": "timeout"}))))
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_award_detail", "arguments": {"generated_award_id": AWARD_ID}}}
    with TestClient(create_app()) as client:
        resp = client.post("/mcp", headers=HEADERS, json=body)
        assert resp.headers.get("x-1102tools-answer") == "live"
        assert "x-1102tools-no-edge-cache" not in resp.headers
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "_copy_client", None)


def test_http_header_reports_the_copy_data_version(env, monkeypatch):
    """A copy answer carries X-1102tools-Data-Version, so the edge retires it after the nightly swap."""
    env["enable"]()
    state = {"base": "base-1", "reply": {"answer": COPY_AWARD, "data_date": _today()}}
    live_client = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=LIVE_AWARD if "last_updated" not in r.url.path
                                 else {"last_updated": "10/08/2026"})))

    def copy(request):
        if request.url.path == "/health":
            return httpx.Response(200, json={"ok": True, "data_date": _today(), "base": state["base"]})
        return httpx.Response(200, json=state["reply"])

    monkeypatch.setattr(server, "_client", live_client)
    monkeypatch.setattr(server, "_copy_client", httpx.AsyncClient(transport=httpx.MockTransport(copy)))
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "get_award_detail", "arguments": {"generated_award_id": AWARD_ID}}}
    with TestClient(create_app()) as client:
        first = client.post("/mcp", headers=HEADERS, json=body)
        assert first.headers.get("x-1102tools-answer") == "copy"
        assert first.headers.get("x-1102tools-data-version") == f"{_today()}/base-1"
        # Answered again from this server's cache: still the same copy version.
        again = client.post("/mcp", headers=HEADERS, json=body)
        assert again.headers.get("x-1102tools-data-version") == f"{_today()}/base-1"
        # The swap: the new copy's version is sent once it is read.
        state["base"] = "base-2"
        server._copy_version_state = (server._copy_version_state[0], float("-inf"))
        swapped = client.post("/mcp", headers=HEADERS, json=body)
        assert swapped.headers.get("x-1102tools-data-version") == f"{_today()}/base-2"
        # A live answer carries no data version.
        state["reply"] = {"pass": "stale"}
        body["params"]["arguments"]["generated_award_id"] = AWARD_ID.replace("9700_N", "9700_M")
        live = client.post("/mcp", headers=HEADERS, json=body)
        assert live.headers.get("x-1102tools-answer") == "live"
        assert "x-1102tools-data-version" not in live.headers
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "_copy_client", None)
