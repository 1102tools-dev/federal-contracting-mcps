# SPDX-License-Identifier: MIT
# Copyright (c) James Jenrette / 1102tools
"""Bounded, hosted-only cache of government API answers, with miss coalescing.

The canonical copy is shared/response_cache.py; scripts/sync_response_cache.py
vendors it into each live-API server as ``_response_cache.py``.

It is off unless MCP_RESPONSE_CACHE=1, which only the hosted Dockerfiles set,
so the PyPI packages behave exactly as before. An entry holds the raw bytes of
one good government answer. The caller's ``parse`` turns bytes into its result
on a miss and on every hit, so a cached answer is the one an uncached call made
when the entry was filled, and nothing shares a mutable object. ``parse`` also
validates: if it raises, nothing is stored.

Callers check the cache before entering their pacer, so a hit uses no spacing,
no in-flight slot and no budget. Identical misses that overlap share the one
government call already running; different questions still queue in the pacer
as before. Errors, refusals, timeouts and cancellations are never stored.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import os
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, TypeVar

ENABLE_ENV = "MCP_RESPONSE_CACHE"
# Optional size overrides for the machine running the hosted service: the Origin
# gives each cache more room than the small Cloudflare backup containers.
SIZE_ENV = "MCP_RESPONSE_CACHE_MB"
ENTRIES_ENV = "MCP_RESPONSE_CACHE_ENTRIES"

MINUTE = 60.0
HOUR = 3600.0
DAY = 86400.0

T = TypeVar("T")

# Calls from 1102tools' own health checks and release verifier carry this
# header. They still use the cache normally, but are counted apart so the
# hit and miss counts on /health describe real users only.
MONITOR_HEADER = b"x-1102tools-monitor"
_monitor_call: contextvars.ContextVar[bool] = contextvars.ContextVar("monitor_call", default=False)


def is_monitor_scope(scope: Mapping[str, Any]) -> bool:
    """True when an ASGI request is one of 1102tools' own monitoring calls."""
    return any(name.lower() == MONITOR_HEADER and value == b"1" for name, value in scope.get("headers", ()))


def mark_monitor_call(monitor: bool) -> contextvars.Token[bool]:
    """Count this request's cache use as monitoring; reset with the token."""
    return _monitor_call.set(monitor)


def reset_monitor_call(token: contextvars.Token[bool]) -> None:
    _monitor_call.reset(token)


def monitor_call_active() -> bool:
    """True while handling one of 1102tools' own monitoring calls."""
    return _monitor_call.get()


# Per-request tally of cache hits and misses, so each tool call can report
# whether this server answered it from its cache (see ToolCallTrace).
_request_tally: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar("request_tally", default=None)


def enabled_from_env(environment: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environment is None else environment
    return env.get(ENABLE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def positive_int_from_env(name: str, environment: Mapping[str, str] | None = None) -> int | None:
    """A positive whole number from the environment, or None if unset or invalid."""
    env = os.environ if environment is None else environment
    try:
        value = int(env.get(name, "").strip())
    except ValueError:
        return None
    return value if value > 0 else None


def cache_key(method: str, url: str, params: Any = None, body: Any = None) -> str:
    """A fixed-size key for one upstream request.

    Query parameters are sorted by name; repeated names keep their order. The
    body is canonical JSON. Callers never pass credentials: API keys travel in
    headers, which are not part of the key.
    """
    parsed = urllib.parse.urlsplit(url)
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    if params:
        items = params.items() if isinstance(params, Mapping) else params
        pairs += [(str(k), str(v)) for k, v in items]
    pairs.sort(key=lambda kv: kv[0])
    canonical = json.dumps(
        [method.upper(), parsed.scheme, parsed.netloc, parsed.path, pairs, body],
        sort_keys=True, separators=(",", ":"), default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ResponseCache:
    def __init__(
        self,
        *,
        max_bytes: int,
        max_entry_bytes: int,
        max_entries: int = 4096,
        enabled: bool | None = None,
        clock: Callable[[], float] = time.monotonic,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        self.enabled = enabled_from_env(environment) if enabled is None else enabled
        if enabled is None:
            # Configured from the environment like ``enabled``: the hosting machine
            # may give the cache more room (MiB) or more entries than the defaults.
            size_mb = positive_int_from_env(SIZE_ENV, environment)
            if size_mb:
                max_bytes = size_mb * 1024 * 1024
            entries = positive_int_from_env(ENTRIES_ENV, environment)
            if entries:
                max_entries = entries
        self.max_bytes = max_bytes
        self.max_entry_bytes = max_entry_bytes
        self.max_entries = max_entries
        self.clock = clock
        self._entries: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        self._inflight: dict[str, asyncio.Future[bytes | None]] = {}
        self.bytes = 0
        self.hits = 0
        self.misses = 0
        self.monitor_hits = 0
        self.monitor_misses = 0

    def stats(self) -> dict[str, Any]:
        """Counts since start: answers without a government call, calls made.

        ``hits`` and ``misses`` count real users; 1102tools' own monitoring
        calls are counted under ``monitor``.
        """
        return {
            "hits": self.hits,
            "misses": self.misses,
            "entries": len(self._entries),
            "bytes": self.bytes,
            "monitor": {"hits": self.monitor_hits, "misses": self.monitor_misses},
        }

    def _count(self, hit: bool) -> None:
        tally = _request_tally.get()
        if tally is not None:
            tally[0 if hit else 1] += 1
        monitor = monitor_call_active()
        if hit and monitor:
            self.monitor_hits += 1
        elif hit:
            self.hits += 1
        elif monitor:
            self.monitor_misses += 1
        else:
            self.misses += 1

    def _drop(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self.bytes -= len(entry[1])

    def _lookup(self, key: str) -> bytes | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry[0] <= self.clock():
            self._drop(key)
            return None
        self._entries.move_to_end(key)
        return entry[1]

    def _store(self, key: str, ttl: float, content: bytes) -> None:
        size = len(content)
        if size > self.max_entry_bytes or size > self.max_bytes or self.max_entries < 1:
            return
        self._drop(key)
        now = self.clock()
        for expired in [k for k, (expires, _) in self._entries.items() if expires <= now]:
            self._drop(expired)
        # Least recently used first.
        while self._entries and (
            len(self._entries) >= self.max_entries or self.bytes + size > self.max_bytes
        ):
            self._drop(next(iter(self._entries)))
        self._entries[key] = (now + ttl, content)
        self.bytes += size

    async def get_or_fetch(
        self,
        key: str,
        ttl: float,
        fetch: Callable[[], Awaitable[bytes]],
        parse: Callable[[bytes], T],
    ) -> T:
        """Return ``parse(content)`` for a cached or freshly fetched answer.

        ``fetch`` makes the paced government call and raises on any error;
        it runs only on a miss.
        """
        if not self.enabled or ttl <= 0:
            return parse(await fetch())
        while True:
            content = self._lookup(key)
            if content is not None:
                self._count(hit=True)
                return parse(content)
            pending = self._inflight.get(key)
            if pending is None:
                break
            # The same question is already on its way to the government.
            # shield: a waiter's cancellation must not cancel the shared call.
            content = await asyncio.shield(pending)
            if content is not None:
                self._count(hit=True)
                return parse(content)
            # That call failed and stored nothing: ask again ourselves.

        future: asyncio.Future[bytes | None] = asyncio.get_running_loop().create_future()
        self._inflight[key] = future
        shared: bytes | None = None
        try:
            self._count(hit=False)
            content = await fetch()
            result = parse(content)
            self._store(key, ttl, content)
            shared = content
            return result
        finally:
            del self._inflight[key]
            future.set_result(shared)


# --- Tool-call trace ------------------------------------------------------------
#
# Hosted only (MCP_RESPONSE_CACHE=1): one JSON line on stdout per tools/call,
# with the Worker's random request ID, the tool name, the time taken, whether
# this server's cache answered it and, where the server reports them, which
# path answered (copy or live) and the copy's time. Never arguments, answers
# or addresses. Each answer also carries X-1102tools-Origin-Cache (hit or miss)
# and X-1102tools-Server-Ms, which the Worker logs on its own tool_call line.

REQUEST_ID_HEADER = b"x-1102tools-request-id"
_REQUEST_ID_CHARS = frozenset("0123456789abcdef")
_TOOL_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_")
_MAX_TRACE_BODY = 65536


def _request_id(scope: Mapping[str, Any]) -> str | None:
    for name, value in scope.get("headers", ()):
        if name.lower() == REQUEST_ID_HEADER:
            rid = value.decode("latin-1")
            if 8 <= len(rid) <= 64 and set(rid) <= _REQUEST_ID_CHARS:
                return rid
            return None
    return None


def _tool_name(body: bytes) -> str | None:
    """The tools/call tool name in a request body, "other" for an odd one, else None."""
    try:
        message = json.loads(body)
    except ValueError:
        return None
    if not isinstance(message, dict) or message.get("method") != "tools/call":
        return None
    params = message.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    if isinstance(name, str) and 0 < len(name) <= 64 and name[0].isalpha() and set(name) <= _TOOL_NAME_CHARS:
        return name
    return "other"


def cache_label(tally: list[int]) -> str | None:
    """hit when every cached lookup hit, miss when any missed, None with no lookups."""
    if tally[1]:
        return "miss"
    if tally[0]:
        return "hit"
    return None


class ToolCallTrace:
    """ASGI wrapper: per-request cache tally, trace headers and one log line per tool call."""

    def __init__(self, app, *, enabled: bool | None = None, clock: Callable[[], float] = time.monotonic,
                 emit: Callable[[str], None] | None = None) -> None:
        self._traced = app
        self.enabled = enabled_from_env() if enabled is None else enabled
        self.clock = clock
        self.emit = emit or (lambda line: print(line, flush=True))

    def __getattr__(self, name: str) -> Any:
        # The wrapped app's attributes (its inner app, admission limits, line stats) stay reachable.
        if name == "_traced":
            raise AttributeError(name)
        return getattr(self._traced, name)

    async def __call__(self, scope, receive, send):
        if not self.enabled or scope.get("type") != "http" or scope.get("path") != "/mcp" or scope.get("method") != "POST":
            return await self._traced(scope, receive, send)
        started = self.clock()
        body = bytearray()
        tally = [0, 0]
        token = _request_tally.set(tally)
        status = 0
        sent: dict[str, str] = {}

        async def receive_body():
            message = await receive()
            if message.get("type") == "http.request" and len(body) < _MAX_TRACE_BODY:
                body.extend(message.get("body", b"")[: _MAX_TRACE_BODY - len(body)])
            return message

        async def send_traced(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message.get("status", 0))
                headers = list(message.get("headers", []))
                for name, value in headers:
                    key = name.decode("latin-1").lower()
                    if key in ("x-1102tools-answer", "x-1102tools-copy-ms", "x-1102tools-no-edge-cache"):
                        sent[key] = value.decode("latin-1")
                label = cache_label(tally)
                if label:
                    headers.append((b"x-1102tools-origin-cache", label.encode("ascii")))
                ms = int((self.clock() - started) * 1000)
                headers.append((b"x-1102tools-server-ms", str(ms).encode("ascii")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            return await self._traced(scope, receive_body, send_traced)
        finally:
            _request_tally.reset(token)
            tool = _tool_name(bytes(body))
            if tool is not None:
                record: dict[str, Any] = {
                    "event": "tool_call", "rid": _request_id(scope), "tool": tool, "status": status,
                    "ms": int((self.clock() - started) * 1000), "origin_cache": cache_label(tally),
                }
                answer = sent.get("x-1102tools-answer")
                if answer in ("copy", "live"):
                    record["answer"] = answer
                copy_ms = sent.get("x-1102tools-copy-ms", "")
                if copy_ms.isdigit():
                    record["copy_ms"] = int(copy_ms)
                if sent.get("x-1102tools-no-edge-cache") == "1":
                    record["edge_cache"] = "skip"
                try:
                    self.emit(json.dumps(record, separators=(",", ":")))
                except Exception:  # logging never changes an answer
                    pass
