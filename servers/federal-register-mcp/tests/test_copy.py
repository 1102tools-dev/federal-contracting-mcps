"""The hosted origin's local Federal Register copy: copy first, live on a pass, copy on a live outage."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

import federal_register_mcp.server as srv

DOC = {"document_number": "2026-03065", "title": "Copy title", "type": "Rule"}


@pytest.fixture
def copy_env(monkeypatch):
    monkeypatch.setenv(srv.COPY_URL_ENV, "http://copy:8080")
    monkeypatch.setenv(srv.COPY_TOOLS_ENV, "get_document")
    monkeypatch.delenv(srv.COPY_MODE_ENV, raising=False)
    monkeypatch.setattr(srv, "_copy_stats", {})
    monkeypatch.setattr(srv, "_cache", srv.ResponseCache(enabled=False, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024))


def _patch(monkeypatch, *, copy=None, live=None, live_error=None, stale=None):
    calls = {"copy": 0, "live": 0, "stale": 0}

    async def fake_ask(url, api_url, *, stale_ok=False):
        if stale_ok:
            calls["stale"] += 1
            return None if stale is None else json.dumps(stale).encode()
        calls["copy"] += 1
        return None if copy is None else json.dumps(copy).encode()

    async def fake_live(url):
        calls["live"] += 1
        if live_error is not None:
            raise live_error
        return json.dumps(live).encode()

    monkeypatch.setattr(srv, "_ask_copy", fake_ask)
    monkeypatch.setattr(srv, "_fetch_live", fake_live)
    return calls


def _run(tool: str, coro_fn):
    async def go():
        sources: list[str] = []
        token = srv._answer_sources.set(sources)
        run_token = srv._running_tool.set(tool)
        try:
            return await coro_fn(), sources
        finally:
            srv._running_tool.reset(run_token)
            srv._answer_sources.reset(token)
    return asyncio.run(go())


def test_copy_answers_without_live_call(copy_env, monkeypatch):
    calls = _patch(monkeypatch, copy=DOC, live={"document_number": "2026-03065", "title": "Live"})
    data, sources = _run("get_document", lambda: srv._get(f"{srv.BASE_URL}/documents/2026-03065.json"))
    assert data["title"] == "Copy title"
    assert calls == {"copy": 1, "live": 0, "stale": 0}
    assert sources == ["copy"]
    assert srv.copy_stats()["counts"]["get_document"]["answered"] == 1


def test_pass_goes_live(copy_env, monkeypatch):
    calls = _patch(monkeypatch, copy=None, live={"document_number": "2026-03065", "title": "Live"})
    data, sources = _run("get_document", lambda: srv._get(f"{srv.BASE_URL}/documents/2026-03065.json"))
    assert data["title"] == "Live"
    assert calls["live"] == 1 and sources == ["live"]
    assert srv.copy_stats()["counts"]["get_document"]["passed"] == 1


def test_tool_not_listed_never_asks_copy(copy_env, monkeypatch):
    calls = _patch(monkeypatch, copy=DOC, live={"count": 0, "results": []})
    _run("search_documents", lambda: srv._get(f"{srv.BASE_URL}/documents.json?per_page=5"))
    assert calls["copy"] == 0 and calls["live"] == 1


def test_star_enables_every_tool(copy_env, monkeypatch):
    monkeypatch.setenv(srv.COPY_TOOLS_ENV, "*")
    calls = _patch(monkeypatch, copy={"count": 0, "results": []}, live={"count": 9, "results": []})
    data, _ = _run("search_documents", lambda: srv._get(f"{srv.BASE_URL}/documents.json?per_page=5"))
    assert data["count"] == 0 and calls["live"] == 0


def test_live_outage_uses_older_copy(copy_env, monkeypatch):
    request = httpx.Request("GET", "https://www.federalregister.gov/api/v1/documents/2026-03065.json")
    error = httpx.HTTPStatusError("down", request=request, response=httpx.Response(503, request=request))
    calls = _patch(monkeypatch, copy=None, live_error=error, stale=DOC)
    data, sources = _run("get_document", lambda: srv._get(f"{srv.BASE_URL}/documents/2026-03065.json"))
    assert data["title"] == "Copy title" and calls["stale"] == 1 and sources == ["copy"]
    assert srv.copy_stats()["counts"]["get_document"]["rescued"] == 1


def test_outage_answer_from_older_copy_is_not_kept(copy_env, monkeypatch):
    """A stand-in served during an outage is not stored, so recovery answers live."""
    monkeypatch.setattr(srv, "_cache", srv.ResponseCache(enabled=True, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024))
    request = httpx.Request("GET", "https://www.federalregister.gov/api/v1/documents/2026-03065.json")
    error = httpx.HTTPStatusError("down", request=request, response=httpx.Response(503, request=request))
    url = f"{srv.BASE_URL}/documents/2026-03065.json"
    calls = _patch(monkeypatch, copy=None, live_error=error, stale=DOC)
    data, _ = _run("get_document", lambda: srv._get(url))
    assert data["title"] == "Copy title"
    assert srv._cache.stats()["entries"] == 0
    # The live API is back: the next ask goes live, not to a stored stand-in.
    calls = _patch(monkeypatch, copy=None, live={"document_number": "2026-03065", "title": "Live"})
    data, sources = _run("get_document", lambda: srv._get(url))
    assert data["title"] == "Live" and calls["live"] == 1 and sources == ["live"]
    assert srv._cache.stats()["entries"] == 1


def test_outage_answer_limits_its_edge_life(copy_env, monkeypatch):
    from federal_register_mcp import _response_cache as rc
    monkeypatch.setattr(srv, "_cache", srv.ResponseCache(enabled=True, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024))
    request = httpx.Request("GET", "https://www.federalregister.gov/api/v1/documents/2026-03065.json")
    error = httpx.HTTPStatusError("down", request=request, response=httpx.Response(503, request=request))
    _patch(monkeypatch, copy=None, live_error=error, stale=DOC)
    life = [float("inf")]
    token = rc._request_life.set(life)
    try:
        _run("get_document", lambda: srv._get(f"{srv.BASE_URL}/documents/2026-03065.json"))
    finally:
        rc._request_life.reset(token)
    assert life[0] <= 60


def test_data_version_never_moves_back(monkeypatch):
    monkeypatch.setattr(srv, "_cache", srv.ResponseCache(enabled=True, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024))
    monkeypatch.setattr(srv, "_version", ("2026-03-10", float("-inf")))
    monkeypatch.setattr(srv, "_version_lock", None)

    async def older(url):
        return json.dumps({"results": [{"publication_date": "2026-03-09"}]}).encode()

    monkeypatch.setattr(srv, "_fetch", older)
    assert asyncio.run(srv._data_version()) == "2026-03-10"


def test_live_rejection_is_not_rescued(copy_env, monkeypatch):
    request = httpx.Request("GET", "https://www.federalregister.gov/api/v1/documents/2099-99999.json")
    error = httpx.HTTPStatusError("nope", request=request, response=httpx.Response(404, request=request))
    calls = _patch(monkeypatch, copy=None, live_error=error, stale=DOC)
    with pytest.raises(Exception):
        _run("get_document", lambda: srv._get(f"{srv.BASE_URL}/documents/2099-99999.json"))
    assert calls["stale"] == 0


def test_without_copy_url_nothing_changes(monkeypatch):
    monkeypatch.delenv(srv.COPY_URL_ENV, raising=False)
    monkeypatch.setattr(srv, "_cache", srv.ResponseCache(enabled=False, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024))
    calls = _patch(monkeypatch, copy=DOC, live={"document_number": "2026-03065", "title": "Live"})
    data, sources = _run("get_document", lambda: srv._get(f"{srv.BASE_URL}/documents/2026-03065.json"))
    assert data["title"] == "Live" and calls["copy"] == 0 and sources == []
    assert srv.copy_stats() is None


def test_shadow_returns_live_and_counts_match(copy_env, monkeypatch):
    monkeypatch.setenv(srv.COPY_MODE_ENV, "shadow")
    live = {"document_number": "2026-03065", "title": "Copy title", "type": "Rule", "page_views": {"count": 9}}
    calls = _patch(monkeypatch, copy=DOC, live=live)

    async def go():
        token = srv._running_tool.set("get_document")
        try:
            data = await srv._get(f"{srv.BASE_URL}/documents/2026-03065.json")
            await asyncio.gather(*srv._copy_background)
            return data
        finally:
            srv._running_tool.reset(token)

    data = asyncio.run(go())
    assert data["page_views"] == {"count": 9} and calls["live"] == 1
    assert srv.copy_stats()["counts"]["get_document"]["matched"] == 1


def test_every_tool_records_its_name():
    names = {t.name for t in srv.mcp._tool_manager.list_tools()}
    assert "get_document" in names
    for tool in srv.mcp._tool_manager.list_tools():
        assert getattr(tool.fn, "__wrapped__", None) is not None


def test_cache_hit_still_reports_where_its_answer_came_from(copy_env, monkeypatch):
    monkeypatch.setattr(srv, "_cache", srv.ResponseCache(enabled=True, max_bytes=1024 * 1024, max_entry_bytes=256 * 1024))
    monkeypatch.setattr(srv, "_cached_sources", srv.OrderedDict())
    calls = _patch(monkeypatch, copy=DOC, live={"document_number": "2026-03065", "title": "Live"})
    url = f"{srv.BASE_URL}/documents/2026-03065.json"
    _, first = _run("get_document", lambda: srv._get(url))
    data, second = _run("get_document", lambda: srv._get(url))
    assert calls["copy"] == 1  # the second answer came from this server's cache
    assert first == ["copy"] and second == ["copy"] and data["title"] == "Copy title"


def test_older_copy_during_an_outage_is_marked_not_for_the_edge(copy_env, monkeypatch):
    request = httpx.Request("GET", "https://www.federalregister.gov/api/v1/documents/2026-03065.json")
    error = httpx.HTTPStatusError("down", request=request, response=httpx.Response(503, request=request))
    _patch(monkeypatch, copy=None, live_error=error, stale=DOC)
    trace = {"ms": 0.0, "stale": False}

    async def go():
        token = srv._copy_trace.set(trace)
        try:
            return await srv._get(f"{srv.BASE_URL}/documents/2026-03065.json")
        finally:
            srv._copy_trace.reset(token)

    _run("get_document", go)
    assert trace["stale"] is True
