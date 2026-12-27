# SPDX-License-Identifier: MIT
# Copyright (c) James Jenrette / 1102tools
"""USASpending.gov MCP server.

Provides access to federal contract, grant, loan, and award data from
USASpending.gov. No API key required.

All tools are read-only. The server wraps the USASpending REST API at
https://api.usaspending.gov with actionable error handling and sensible
defaults matching common federal acquisition workflows.
"""

from __future__ import annotations

import asyncio
import collections
import functools
import json as _json
import os
import random
import re
import sys
import time
from contextvars import ContextVar
from datetime import date, timedelta
import math
from typing import Any, Literal

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from . import _tool_errors
from ._pacing import government_limited_message, government_unavailable_message
from ._throughput import USASpendingPacer
from ._response_cache import DAY, HOUR, MINUTE, ResponseCache, cache_key, limit_edge_ttl
from .constants import (
    AWARD_TYPE_GROUPS,
    BASE_URL,
    DEFAULT_ASSISTANCE_FIELDS,
    DEFAULT_CONTRACT_FIELDS,
    DEFAULT_GRANT_FIELDS,
    DEFAULT_IDV_FIELDS,
    DEFAULT_LOAN_FIELDS,
    DEFAULT_TIMEOUT,
    USER_AGENT,
)

class UserInputError(ValueError, ToolError):
    """Deliberate input/domain rejection, visible to clients on supported SDKs."""


class GovernmentApiError(RuntimeError, ToolError):
    """USASpending itself is down, slow, limiting or garbled; visible to clients."""


class UpstreamValidationError(RuntimeError, ToolError):
    """Expected 4xx validation/not-found rejection from USAspending; visible to clients."""


_SERVICE = "USAspending"


def _unavailable(reason: str) -> GovernmentApiError:
    return GovernmentApiError(government_unavailable_message(_SERVICE, reason))


mcp = MCPServer("usaspending", version=__version__)

USASPENDING_TOOL_PROFILE_ENV = "USASPENDING_TOOL_PROFILE"
ACQUISITION_AGENT_TOOLS = frozenset(
    {
        "search_awards",
        "get_award_count",
        "spending_over_time",
        "spending_by_category",
        "get_award_detail",
        "get_transactions",
        "get_award_funding",
        "get_idv_children",
        "lookup_piid",
        "autocomplete_psc",
        "autocomplete_naics",
        "list_toptier_agencies",
        "get_agency_overview",
        "get_agency_awards",
        "get_naics_details",
        "get_psc_filter_tree",
        "search_subawards",
        "search_recipients",
        "get_recipient_profile",
        "awards_last_updated",
    }
)


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------

_client: httpx.AsyncClient | None = None
_pacer = USASpendingPacer()
# Hosted only (MCP_RESPONSE_CACHE=1); see _cache_seconds for how long.
_cache = ResponseCache(max_bytes=48 * 1024 * 1024, max_entry_bytes=4 * 1024 * 1024)


_LAST_UPDATED = "/api/v2/awards/last_updated/"
# USAspending's load date and when it was read; see _data_version.
_version: tuple[str | None, float] = (None, float("-inf"))
_version_lock: asyncio.Lock | None = None


def _cache_seconds(path: str, versioned: bool = False) -> float:
    """How long a hosted answer is kept, by endpoint. USAspending reloads nightly.

    An answer filed under USAspending's current load date (``versioned``) is kept
    a full day: the next nightly load changes the date, which retires it, so it
    is never served from an older load. Without the date, the shorter times apply.
    """
    if path.startswith(("/api/v2/references/", "/api/v2/autocomplete/")) or path == "/api/v2/recipient/state/":
        return DAY  # reference lists, autocompletes, the state list
    if path == _LAST_UPDATED:
        return 15 * MINUTE
    if versioned:
        return DAY
    if path.startswith(("/api/v2/search/", "/api/v2/subawards/", "/api/v2/awards/count/")) or path in (
        "/api/v2/recipient/", "/api/v2/federal_accounts/",
    ):
        return HOUR  # searches, totals and counts
    return 6 * HOUR  # award, IDV, recipient, agency and federal-account details


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=DEFAULT_TIMEOUT,
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/json",
            },
        )
    return _client


_HTML_ERROR_RE = re.compile(r"<!doctype html>.*?</html>", re.IGNORECASE | re.DOTALL)


def _clean_error_body(text: str) -> str:
    """Strip HTML bodies from upstream error responses for clean messages."""
    if "<!doctype html>" in text.lower() or "<html" in text.lower():
        # Try to extract a <title> or <h1> for context
        title_match = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
        h1_match = re.search(r"<h1[^>]*>(.*?)</h1>", text, re.IGNORECASE | re.DOTALL)
        pieces = []
        if title_match:
            pieces.append(title_match.group(1).strip())
        if h1_match and (not title_match or h1_match.group(1).strip() != title_match.group(1).strip()):
            pieces.append(h1_match.group(1).strip())
        return " - ".join(pieces) if pieces else "upstream returned HTML error page"
    return text[:500]


REFUSED_MESSAGE = (
    "The government's USAspending API refused this request right now. "
    "This is on the government's side; try again in a few minutes, or check usaspending.gov."
)

# The government source's HTTP status behind this request's error, for the
# hosted server's X-1102tools-Upstream-Status header (http.py): the Worker logs
# it and falls back when the origin server's address was refused (403). Error
# text itself stays plain words, with no codes.
_upstream_status: ContextVar[list[int] | None] = ContextVar("usaspending_upstream_status", default=None)


def _note_upstream_status(status: int) -> None:
    holder = _upstream_status.get()
    if holder is not None:
        holder.append(status)


def _detail_text(detail: Any) -> str:
    """USAspending's own explanation as one short line of text (no dict or list reprs)."""
    if isinstance(detail, dict):
        detail = detail.get("detail") or detail.get("message") or detail.get("messages") or ""
    if isinstance(detail, (list, tuple)):
        detail = "; ".join(str(item) for item in detail if item)
    text = " ".join(str(detail or "").split())
    if not text or "<" in text and ">" in text:
        return ""
    return text[:300]


def _format_http_error(e: httpx.HTTPStatusError) -> str:
    """Translate a USAspending 4xx answer into plain words with a next step.

    400/422 are a problem with the request (with USAspending's own short
    explanation when it gave one); 404 is "not found"; anything else (401, 403,
    405, 408, 410, 413, 451, an HTML page ...) is the government's side
    refusing, worded as REFUSED_MESSAGE. No status codes or raw bodies.
    """
    status = e.response.status_code
    try:
        body = e.response.json()
        detail = body.get("detail") or body.get("messages") or body
    except Exception:
        detail = _clean_error_body(e.response.text)

    detail_str = str(detail)
    # Also clean detail_str if it somehow contains HTML
    if "<!doctype html>" in detail_str.lower() or "<html" in detail_str.lower():
        detail = _clean_error_body(detail_str)
        detail_str = str(detail)

    # Known error patterns with actionable guidance
    if status == 422 and "award_type_codes" in detail_str and "one group" in detail_str:
        return (
            "award_type_codes mixes award groups. "
            "Contracts [A,B,C,D], IDVs [IDV_*], Grants [02-05], "
            "Loans [07,08], Direct Payments [06,10], Other [09,11,-1] "
            "must each be asked for in separate requests."
        )
    if status == 422 and "psc_codes" in detail_str:
        return (
            "The psc_codes filter isn't in a form USAspending accepts. "
            "Use a simple list like ['R499','D399'], "
            "and don't include an empty 'exclude' key."
        )
    if status == 422 and "limit" in detail_str:
        return (
            "limit is over USAspending's maximum. "
            "Search endpoints allow up to 100 rows; the transactions endpoint up to 5000. "
            "Page through results with the 'page' parameter."
        )
    if status == 400 and "Sort value not found in requested fields" in detail_str:
        return (
            "The sort field isn't in the fields list. "
            "The field you sort by must also appear in the fields array."
        )
    if status == 400 and "keywords" in detail_str:
        return (
            "The keywords list is empty. "
            "Leave the 'keywords' filter out entirely rather than passing an empty list."
        )
    if status == 400 and "Loan Award mappings" in detail_str:
        return (
            "Loan searches can't use the 'Award Amount' field. "
            "For loans (codes 07, 08) use 'Loan Value' instead."
        )
    if status in (400, 422):
        explained = _detail_text(detail)
        return (
            "USAspending couldn't use this request"
            + (f": {explained.rstrip('.')}." if explained else ".")
            + " Check the filters and values, then try again."
        )
    if status == 404:
        # Tailor the hint to the endpoint family. The award-specific hint used
        # to fire on EVERY 404 (a federal-account 404 told callers to check
        # generated_internal_id), which was misleading. Round 10 audit finding.
        try:
            req_path = str(e.request.url.path)
        except Exception:
            req_path = ""
        if "/awards/" in req_path or "/idvs/" in req_path:
            return (
                "USAspending has no award with that ID. Find it with search_awards or "
                "lookup_piid, then pass the generated_internal_id they return."
            )
        return (
            "USAspending has no record for that identifier. Check the agency code, "
            "federal account number, recipient ID or other ID you passed."
        )
    if status == 429:
        return government_limited_message(_SERVICE)
    return REFUSED_MESSAGE


def _ensure_dict_response(data: Any, *, path: str) -> dict[str, Any]:
    """Guarantee a dict return type. USASpending always responds with a
    JSON object for every endpoint this MCP uses; anything else is a
    transport/infrastructure problem that should surface clearly rather
    than leak a None / list / int into the tool output.
    """
    if isinstance(data, dict):
        return data
    # None (an empty body) or a list/number/string: a CDN, proxy or outage
    # problem on the government's side, never a real empty result.
    raise _unavailable("sent an unreadable response")


def _load_json(content: bytes) -> Any:
    """Parse a 200 body; a non-JSON page (HTML outage notice) is unreadable."""
    try:
        return _json.loads(content)
    except ValueError as exc:  # JSONDecodeError and bad UTF-8 are both ValueError
        raise _unavailable("sent an unreadable response") from exc


_provider_retry_after: ContextVar[list[int] | None] = ContextVar(
    "usaspending_provider_retry_after", default=None,
)


async def _send(
    method: str, path: str, *, params: dict[str, Any] | None = None, body: Any = None,
) -> bytes:
    """One paced USAspending request; only cache misses get here."""
    trace = _source_trace.get()
    queued = time.monotonic()
    async with _pacer.request_slot() as pacing:
        sent = time.monotonic()
        try:
            if method == "POST":
                r = await _get_client().post(path, json=body)
            elif params is None:
                r = await _get_client().get(path)
            else:
                r = await _get_client().get(path, params=params)
        finally:
            if trace is not None:
                trace["wait_ms"] += (sent - queued) * 1000
                trace["ms"] += (time.monotonic() - sent) * 1000
        pacing.observe_response(r)
        if pacing.cooldown_until:
            holder = _provider_retry_after.get()
            if holder is not None:
                holder.append(max(1, math.ceil(pacing.cooldown_until - _pacer.clock())))
        pacing.raise_if_rate_limited(r, service=_SERVICE, error_type=GovernmentApiError)
    r.raise_for_status()
    return r.content


async def _data_version() -> str | None:
    """USAspending's last load date, read at most every 15 minutes (hosted only).

    Hosted answers are filed under it, so the nightly load retires every answer
    kept from the previous load. It is read straight from USAspending, outside
    the cache, so it never counts as a hit or miss. If it can't be read, answers
    fall back to the shorter times without it, and it is read again after a minute.
    """
    global _version, _version_lock
    if not _cache.enabled:
        return None
    value, read_at = _version
    if time.monotonic() - read_at < 15 * MINUTE:
        return value
    if _version_lock is None:
        _version_lock = asyncio.Lock()
    async with _version_lock:
        value, read_at = _version
        if time.monotonic() - read_at < 15 * MINUTE:
            return value
        try:
            found = _json.loads(await _send("GET", _LAST_UPDATED, params={})).get("last_updated")
            value = found if isinstance(found, str) and found else None
            _version = (value, time.monotonic())
        except Exception:
            value = None
            _version = (None, time.monotonic() - 14 * MINUTE)
    return value


async def _live(method: str, path: str, parse, *, params=None, body=None):
    """Send through the hosted cache, with actionable error translation."""
    version = None if path == _LAST_UPDATED else await _data_version()
    key = f"live|{cache_key(method, path, params, body)}"
    if version:
        key = f"live|{version}|{key[5:]}"
    try:
        return await _cache.get_or_fetch(
            key, _cache_seconds(path, versioned=version is not None),
            lambda: _send(method, path, params=params, body=body), parse,
        )
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        _note_upstream_status(status)
        if status == 429:
            raise GovernmentApiError(government_limited_message(_SERVICE)) from e
        if status >= 500:
            raise _unavailable("it answered with an error") from e
        if status in (400, 404, 422):
            raise UpstreamValidationError(_format_http_error(e)) from e
        # 401, 403, 405, 408, 410, 413, 451 ...: the government's side refused.
        raise GovernmentApiError(_format_http_error(e)) from e
    except httpx.TimeoutException as e:
        raise _unavailable("timed out") from e
    except httpx.RequestError as e:
        raise _unavailable("could not connect") from e
    except RuntimeError as e:
        if isinstance(e, ToolError):
            raise
        # Never echo internal exception text.
        raise ToolError(_tool_errors.unexpected_message(_SERVICE, "usaspending.gov")) from e


# ---------------------------------------------------------------------------
# Local contracts copy (hosted origin only)
# ---------------------------------------------------------------------------
#
# On the origin server a separate service holds a copy of USAspending's contract
# records and can answer some upstream requests itself. It is used only when
# USASPENDING_COPY_URL is set and the running tool is listed in
# USASPENDING_COPY_TOOLS; otherwise every call takes the live path unchanged
# (local installs, the PyPI package and the backup container never set it).
# Anything the copy will not or cannot answer (a "pass", an error, a timeout,
# a malformed reply) takes the live path exactly as before.

COPY_URL_ENV = "USASPENDING_COPY_URL"
COPY_TOOLS_ENV = "USASPENDING_COPY_TOOLS"
COPY_MODE_ENV = "USASPENDING_COPY_MODE"
COPY_SHADOW_RATE_ENV = "USASPENDING_COPY_SHADOW_RATE"
# How long the copy itself allows a query (its USASPENDING_COPY_QUERY_SECONDS).
# This server waits a little longer, so the copy's own timeout fires first and
# comes back as a counted "timeout" pass instead of a dropped connection.
COPY_TIMEOUT_ENV = "USASPENDING_COPY_TIMEOUT_SECONDS"
_COPY_TIMEOUT_DEFAULT = 6.0
_COPY_TIMEOUT_MARGIN = 0.5
# Pass reasons are kept as bounded counts only (some carry a filter or sort name).
_COPY_REASON_RE = re.compile(r"[^a-z0-9_]")
_COPY_REASON_MAX = 40
# The copy has no USAspending internal numeric ids; shadow checks skip them.
_COPY_IGNORED_IDS = frozenset({"internal_id", "id", "award_id"})
_MONEY_TOLERANCE = 0.005

# Name of the tool the current call is running, set by _with_running_tool.
_running_tool: ContextVar[str | None] = ContextVar("usaspending_running_tool", default=None)
# Per hosted request: "copy" or "live" for each upstream question; see http.py.
_answer_sources: ContextVar[list[str] | None] = ContextVar("usaspending_answer_sources", default=None)
# Per request: total ms spent asking the copy, and whether the copy failed
# (timeout or error) so the live path answered in its place. http.py reports
# both (X-1102tools-Copy-Ms, X-1102tools-No-Edge-Cache).
_copy_trace: ContextVar[dict[str, Any] | None] = ContextVar("usaspending_copy_trace", default=None)
# Per request: total ms USAspending itself took to answer (from sending a request to its full answer) and
# total ms spent waiting for a turn of the pacer first. http.py reports them as X-1102tools-Source-Ms and
# X-1102tools-Wait-Ms, so the speed card can show how much of a call's time was the government's.
_source_trace: ContextVar[dict[str, float] | None] = ContextVar("usaspending_source_trace", default=None)
_copy_client: httpx.AsyncClient | None = None
# Aggregate counters only, per tool: never arguments, addresses or user ids.
_copy_stats: dict[str, dict[str, Any]] = {}
_copy_background: set[asyncio.Task] = set()
_COPY_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _copy_url() -> str | None:
    url = os.environ.get(COPY_URL_ENV, "").strip()
    return url.rstrip("/") or None


def _copy_mode() -> tuple[str, str] | None:
    """(copy URL, "on" | "shadow") when the running tool may use the copy."""
    url = _copy_url()
    tool = _running_tool.get()
    if url is None or tool is None:
        return None
    tools = {t.strip() for t in os.environ.get(COPY_TOOLS_ENV, "").split(",") if t.strip()}
    if tool not in tools:
        return None
    mode = os.environ.get(COPY_MODE_ENV, "").strip().lower() or "on"
    return (url, mode) if mode in ("on", "shadow") else None


def _shadow_rate() -> float:
    try:
        rate = float(os.environ.get(COPY_SHADOW_RATE_ENV, "1.0"))
    except ValueError:
        return 1.0
    return min(1.0, max(0.0, rate)) if math.isfinite(rate) else 1.0


# Tools whose slow copy queries are broad searches: when the copy is not done by then, the live API is usually
# faster than waiting out the full limit. Measured on the origin (2026-12-18/19): copy answers for these took
# at most 3.2 s (search_awards) and 2.6 s (spending_over_time); every slower one ran into the 6 s limit and went
# live anyway, after ~6.5 s. Override with USASPENDING_COPY_TOOL_TIMEOUTS="tool=seconds,...".
COPY_TOOL_TIMEOUTS_ENV = "USASPENDING_COPY_TOOL_TIMEOUTS"
_COPY_TOOL_TIMEOUTS_DEFAULT = {"search_awards": 4.0, "spending_over_time": 4.0}


def _seconds(raw: str | None) -> float | None:
    try:
        seconds = float(raw or "")
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds > 0 else None


def _copy_query_seconds(tool: str | None = None) -> float:
    """How long the copy may spend on a query for this tool (sent to the copy, which stops there)."""
    seconds = _seconds(os.environ.get(COPY_TIMEOUT_ENV)) or _COPY_TIMEOUT_DEFAULT
    per_tool = dict(_COPY_TOOL_TIMEOUTS_DEFAULT)
    for item in os.environ.get(COPY_TOOL_TIMEOUTS_ENV, "").split(","):
        name, _, value = item.partition("=")
        if name.strip() and _seconds(value) is not None:
            per_tool[name.strip()] = _seconds(value)
    if tool in per_tool:
        seconds = min(seconds, per_tool[tool])
    return seconds


def _copy_timeout(tool: str | None = None) -> float:
    """Seconds to wait for the copy: its query limit plus a small margin."""
    return _copy_query_seconds(tool) + _COPY_TIMEOUT_MARGIN


# Requests the copy timed out on, by copy version and request: they go straight to the live path (whose answer
# the caches keep) until the copy's version changes or SLOW_SECONDS pass, instead of waiting out the limit again.
_COPY_SLOW_SECONDS = 6 * 3600.0
_COPY_SLOW_MAX = 1024
_copy_slow: "collections.OrderedDict[str, float]" = collections.OrderedDict()


def _copy_slow_seen(key: str) -> bool:
    expires = _copy_slow.get(key)
    if expires is None:
        return False
    if expires <= time.monotonic():
        del _copy_slow[key]
        return False
    return True


def _copy_slow_add(key: str) -> None:
    _copy_slow[key] = time.monotonic() + _COPY_SLOW_SECONDS
    _copy_slow.move_to_end(key)
    while len(_copy_slow) > _COPY_SLOW_MAX:
        _copy_slow.popitem(last=False)


def _copy_stat(tool: str) -> dict[str, Any]:
    return _copy_stats.setdefault(tool, {
        "answered": 0, "cached": 0, "passed": 0, "timeout": 0, "error": 0, "pass_reasons": {},
        "matched": 0, "mismatched": 0, "mismatch_fields": {},
    })


def _count_outcome(tool: str, kind: str, reason: str | None = None) -> None:
    """Count one copy outcome: answered, passed (with its reason), timeout or error."""
    stat = _copy_stat(tool)
    stat[kind] += 1
    if kind != "passed":
        return
    reason = _COPY_REASON_RE.sub("_", (reason or "unknown").lower())[:40] or "unknown"
    reasons = stat["pass_reasons"]
    if reason not in reasons and len(reasons) >= _COPY_REASON_MAX:
        reason = "other"
    reasons[reason] = reasons.get(reason, 0) + 1


def copy_stats() -> dict[str, Any] | None:
    """Copy counters for the origin's /health, or None when the copy is not configured."""
    if _copy_url() is None:
        return None
    tools = [t.strip() for t in os.environ.get(COPY_TOOLS_ENV, "").split(",") if t.strip()]
    mode = os.environ.get(COPY_MODE_ENV, "").strip().lower() or "on"
    return {
        "mode": mode if tools else "off",
        "tools": len(tools),
        "counts": {
            tool: {**counts, "pass_reasons": dict(counts["pass_reasons"]),
                   "mismatch_fields": dict(counts["mismatch_fields"])}
            for tool, counts in sorted(_copy_stats.items())
        },
    }


def _record_source(source: str) -> None:
    holder = _answer_sources.get()
    if holder is not None and _copy_url() is not None:
        holder.append(source)


async def _ask_copy(
    url: str, method: str, path: str, params: dict[str, Any] | None, body: Any,
) -> tuple[str, Any]:
    """What the copy said, as (kind, detail); only "answer" skips the live path.

    ("answer", (JSON bytes, data date)), ("passed", reason), ("timeout", None)
    or ("error", None) for a non-200, malformed reply or connection failure.
    """
    global _copy_client
    if _copy_client is None:
        _copy_client = httpx.AsyncClient()
    tool = _running_tool.get()
    wait = _copy_timeout(tool)
    try:
        r = await asyncio.wait_for(
            _copy_client.post(f"{url}/answer", json={
                "method": method, "path": path, "params": params, "body": body,
                "seconds": _copy_query_seconds(tool),
            }, timeout=wait),
            wait,
        )
        if r.status_code != 200:
            print(f"usaspending copy: HTTP {r.status_code} from the copy; answering from the live API",
                  file=sys.stderr, flush=True)
            return "error", None
        reply = r.json()
        if not isinstance(reply, dict):
            return "error", None
        if "answer" not in reply:
            if "pass" not in reply:
                return "error", None
            reason = str(reply["pass"])
            return ("timeout", None) if reason == "timeout" else ("passed", reason)
        data_date = reply.get("data_date")
        if not isinstance(data_date, str) or not _COPY_DATE_RE.match(data_date):
            return "error", None
        return "answer", (_json.dumps(reply["answer"], separators=(",", ":")).encode("utf-8"), data_date)
    except (asyncio.TimeoutError, httpx.TimeoutException):
        return "timeout", None
    except Exception as e:  # connection error, bad JSON: the live path answers
        # The error type only (its message can carry the request); stderr, never stdout (the stdio transport).
        print(f"usaspending copy: {type(e).__name__} from the copy; answering from the live API", file=sys.stderr,
              flush=True)
        return "error", None


_MISSING = object()


def _numeric(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _same(live: Any, copy: Any) -> bool:
    if _numeric(live) and _numeric(copy):
        return abs(live - copy) <= _MONEY_TOLERANCE
    if isinstance(live, dict) and isinstance(copy, dict):
        return not _differing_keys(live, copy)
    if isinstance(live, list) and isinstance(copy, list):
        return len(live) == len(copy) and all(_same(a, b) for a, b in zip(live, copy))
    return type(live) is type(copy) and live == copy


def _differing_keys(live: dict[str, Any], copy: dict[str, Any]) -> list[str]:
    differing = []
    for key in sorted(set(live) | set(copy)):
        a, b = live.get(key, _MISSING), copy.get(key, _MISSING)
        if key in _COPY_IGNORED_IDS and (_numeric(a) or _numeric(b)):
            continue
        if a is _MISSING or b is _MISSING or not _same(a, b):
            differing.append(key)
    return differing


def _differing_fields(live: Any, copy: Any) -> list[str]:
    """Top-level field names where the copy differs from the live answer."""
    if isinstance(live, dict) and isinstance(copy, dict):
        return _differing_keys(live, copy)
    return [] if _same(live, copy) else ["(answer)"]


async def _shadow_compare(tool: str, copy_task: asyncio.Task, live_content: bytes | None) -> None:
    kind, found = await copy_task
    stat = _copy_stat(tool)
    if kind != "answer":
        _count_outcome(tool, kind, found)
        return
    stat["answered"] += 1
    if live_content is None:
        return
    try:
        fields = _differing_fields(_json.loads(live_content), _json.loads(found[0]))
    except ValueError:
        return
    if fields:
        stat["mismatched"] += 1
        for field in fields:
            stat["mismatch_fields"][field] = stat["mismatch_fields"].get(field, 0) + 1
    else:
        stat["matched"] += 1


def _in_background(coro) -> None:
    task = asyncio.create_task(coro)
    _copy_background.add(task)
    task.add_done_callback(_copy_background.discard)


async def _cached(method: str, path: str, parse, *, params=None, body=None):
    """Answer from the local copy when enabled for this tool, else the live path."""
    copy = _copy_mode()
    if copy is None:
        result = await _live(method, path, parse, params=params, body=body)
        _record_source("live")
        return result
    url, mode = copy
    tool = _running_tool.get() or ""
    if mode == "shadow":
        if random.random() >= _shadow_rate():
            result = await _live(method, path, parse, params=params, body=body)
            _record_source("live")
            return result
        # Ask the copy alongside the live call; the user always gets the live answer.
        copy_task = asyncio.create_task(_ask_copy(url, method, path, params, body))
        seen: list[bytes] = []

        def capture(content: bytes):
            seen.append(content)
            return parse(content)

        try:
            result = await _live(method, path, capture, params=params, body=body)
        except BaseException:
            _in_background(_shadow_compare(tool, copy_task, None))
            raise
        _in_background(_shadow_compare(tool, copy_task, seen[-1] if seen else None))
        _record_source("live")
        return result

    # The response cache is asked first, under the copy's own data version, so a repeat neither queries the
    # copy nor stores a second copy of the answer. Copy answers are filed under "copy|<version>|", live ones
    # under "live|..." (see _live), so the two never share an entry. With no version known (copy unreachable,
    # disabled or stale) the copy is asked directly and nothing is kept here (the copy keeps its own answers).
    version = await _copy_version(url)
    trace = _copy_trace.get()
    slow_key = f"{version or ''}|{cache_key(method, path, params, body)}"
    if _copy_slow_seen(slow_key):
        _count_outcome(tool, "passed", "slow_before")
        result = await _live(method, path, parse, params=params, body=body)
        _record_source("live")
        return result

    async def from_copy() -> bytes:
        asked = time.monotonic()
        kind, found = await _ask_copy(url, method, path, params, body)
        if trace is not None:
            trace["ms"] += (time.monotonic() - asked) * 1000
        if kind != "answer":
            raise _CopyDeclined(kind, found)
        content, data_date = found
        if version is not None and not version.startswith(data_date):
            _copy_version_expire()  # the copy moved to a new data date: read its version again
        try:
            parse(content)
        except Exception:  # an answer the tool cannot read takes the live path
            raise _CopyDeclined("error", None) from None
        _copy_stat(tool)["answered"] += 1
        return content

    fetched = False

    async def fetch() -> bytes:
        nonlocal fetched
        fetched = True
        return await from_copy()

    try:
        if version is None:
            result = parse(await fetch())
        else:
            result = await _cache.get_or_fetch(f"copy|{version}|{cache_key(method, path, params, body)}",
                                               _cache_seconds(path, versioned=True), fetch, parse)
    except _CopyDeclined as declined:
        _count_outcome(tool, declined.kind, declined.found)
        if declined.kind == "timeout":
            # Too slow for the copy: remembered, so a repeat goes live at once. The live answer may be kept at
            # the edge like any other (the same request would time out on the copy again).
            _copy_slow_add(slow_key)
        elif trace is not None and declined.kind == "error":
            trace["failed"] = True
        result = await _live(method, path, parse, params=params, body=body)
        _record_source("live")
        return result
    # The copy answered (now or earlier): no pacer, no shared budget, no upstream version read.
    if not fetched:
        _copy_stat(tool)["cached"] += 1
    if trace is not None and version is not None:
        # Sent as X-1102tools-Data-Version (http.py): the edge retires answers from an older copy.
        trace.setdefault("versions", set()).add(version)
    _record_source("copy")
    return result


class _CopyDeclined(Exception):
    """The copy did not answer (pass, timeout, error or an unreadable answer): the live path answers."""

    def __init__(self, kind: str, found: Any):
        super().__init__(kind)
        self.kind, self.found = kind, found


# The copy's data version ("<data date>/<base>"), read from its /health at most every minute; see _copy_version.
_COPY_VERSION_SECONDS = 60.0
_COPY_MAX_AGE_DAYS = 3  # the copy's own USASPENDING_COPY_MAX_AGE_DAYS default: older, it passes everything
_copy_version_state: tuple[str | None, float] = (None, float("-inf"))
_copy_version_lock: asyncio.Lock | None = None


def _copy_version_expire() -> None:
    global _copy_version_state
    _copy_version_state = (_copy_version_state[0], float("-inf"))


async def _copy_version(url: str) -> str | None:
    """The copy's current data version, or None (cache off, copy unreachable, disabled, or too old to answer).

    Answers are filed under it, so the copy's nightly swap retires them within a minute. While one caller
    re-reads it, others use the previous value instead of waiting.
    """
    global _copy_version_state, _copy_version_lock, _copy_client
    if not _cache.enabled:
        return None
    value, read_at = _copy_version_state
    if time.monotonic() - read_at < _COPY_VERSION_SECONDS:
        return value
    if _copy_version_lock is None:
        _copy_version_lock = asyncio.Lock()
    if _copy_version_lock.locked() and value is not None:
        return value
    async with _copy_version_lock:
        value, read_at = _copy_version_state
        if time.monotonic() - read_at < _COPY_VERSION_SECONDS:
            return value
        if _copy_client is None:
            _copy_client = httpx.AsyncClient()
        try:
            r = await _copy_client.get(f"{url}/health", timeout=2.0)
            health = r.json() if r.status_code == 200 else None
            value = None
            if isinstance(health, dict) and health.get("ok") and not health.get("disabled"):
                data_date, base = health.get("data_date"), health.get("base")
                if isinstance(data_date, str) and _COPY_DATE_RE.match(data_date):
                    age = (date.today() - date.fromisoformat(data_date)).days
                    if age <= _COPY_MAX_AGE_DAYS:
                        value = f"{data_date}/{base}" if isinstance(base, str) and base else data_date
            _copy_version_state = (value, time.monotonic())
        except Exception:  # unreachable or odd: ask the copy directly, and read again in 10 s
            value = None
            _copy_version_state = (None, time.monotonic() - _COPY_VERSION_SECONDS + 10)
    return value


async def _post(path: str, json: dict[str, Any]) -> dict[str, Any]:
    """POST helper with actionable error translation."""
    return await _cached(
        "POST", path, lambda content: _ensure_dict_response(_load_json(content), path=path), body=json,
    )


async def _get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """GET helper with actionable error translation."""
    return await _cached(
        "GET", path, lambda content: _ensure_dict_response(_load_json(content), path=path),
        params=params or {},
    )


# ---------------------------------------------------------------------------
# Shared validators
# ---------------------------------------------------------------------------

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EARLIEST_SEARCH_DATE = "2007-10-01"


def _validate_date(value: str, field_name: str) -> str:
    """Validate YYYY-MM-DD format and parseability."""
    s = value.strip()
    if not _DATE_RE.match(s):
        raise UserInputError(
            f"{field_name} must be in YYYY-MM-DD format (e.g. '2026-01-15'). "
            f"Got {value!r}. ISO 8601 datetimes with timezones or 'YYYY/MM/DD' are rejected."
        )
    try:
        date.fromisoformat(s)
    except ValueError as exc:
        raise UserInputError(
            f"{field_name}={value!r} isn't a real calendar date. "
            "Check the month and day (YYYY-MM-DD, e.g. '2026-01-15')."
        ) from exc
    return s


def _today() -> date:
    return date.today()


def _current_fiscal_year() -> int:
    """Federal fiscal year (Oct-Sep). FY2026 runs 2025-10-01 to 2026-09-30."""
    today = _today()
    return today.year + 1 if today.month >= 10 else today.year


_DOD_NAMES = {"department of defense", "dod", "097", "096", "usace",
              "corps of engineers - civil works",
              "u.s. army corps of engineers - civil program financing only"}
_DOD_LAG_DAYS = 90


def _dod_lag_note(window_end: date | str | None, *, agencies: tuple[str | None, ...] = (),
                  award_types: Any = "contracts") -> str | None:
    """A caveat when an answer covers DoD contract actions too recent to be published.

    DoD contract and IDV actions appear in USAspending 90 days after their
    action date, so the last three months of any window look nearly empty
    for DoD (FY2026 Jul-Sep: $8.8B / $0.02B / $0.16B vs $27-72B a month
    earlier, seen 2026-10-10). Applies when the window reaches into those
    90 days, contracts or IDVs are in scope (or no award type was given),
    and DoD is named in either agency role, or no agency filter was given.
    """
    if window_end is None:
        return None
    if award_types not in (None, "contracts", "idvs", "all"):
        return None
    given = [a.strip().lower() for a in agencies if a and a.strip()]
    if given and not any(a in _DOD_NAMES or a == "097" for a in given):
        return None
    end = date.fromisoformat(window_end.strip()) if isinstance(window_end, str) else window_end
    cutoff = _today() - timedelta(days=_DOD_LAG_DAYS)
    if end <= cutoff:
        return None
    available = (min(end, _today()) + timedelta(days=_DOD_LAG_DAYS)).isoformat()
    return (
        f"DoD and U.S. Army Corps of Engineers (USACE) contract and IDV actions are "
        f"published {_DOD_LAG_DAYS} days after the action date, so their actions after "
        f"{cutoff.isoformat()} are mostly missing here and any DoD/USACE "
        f"(or government-wide) total for this period is understated "
        f"until about {available}. Don't compare it with earlier full years yet."
    )


def _add_note(result: Any, note: str | None) -> Any:
    if note and isinstance(result, dict):
        result["data_note"] = note
    return result


def _award_window_note(start: str | None, end: str | None, date_type: str | None) -> str | None:
    """Disclose the source's default award-envelope filter without changing it."""
    if date_type is not None or not (start or end):
        return None
    return (
        f"Default award date window: latest action on/after {start or _EARLIEST_SEARCH_DATE} "
        f"and first signing on/before {end or '2099-09-30'}. This interval overlap "
        "does not prove an action occurred inside the window; the returned awards "
        "and counts are not an in-window action population. For actual dated actions, "
        "use spending_by_transaction with the dates and paginate every page; "
        "deduplicate award identifiers for distinct awards. Use get_transactions "
        "for a discovered award's complete action dates. Explicit date_type='action_date' "
        "bounds only the latest action, not any action."
    )


def _agency_dod_lag_note(toptier_code: str, fy: int | str) -> str | None:
    """DoD (097) fiscal years whose last 90 days are not yet published."""
    if toptier_code not in ("097", "096"):
        return None
    return _dod_lag_note(date(int(fy), 9, 30), award_types=None)


def _window_end(start: str | None, end: str | None) -> str | None:
    """The end of a search window; open-ended and all-time searches include today."""
    if end:
        return end
    return _today().isoformat()


def _last_completed_fiscal_year() -> int:
    """The most recent fiscal year that has ended (FY2026 from 2026-10-01 on).

    Agency and state tools default to it. USAspending's own default is the
    current fiscal year, which for the first weeks after October 1 holds a
    few days of data (DoD showed $1,000,000 of contracts on 2026-10-10).
    """
    return _current_fiscal_year() - 1


def _echo_fiscal_year(
    result: Any, fy: int | str, *, defaulted: bool, key: str = "fiscal_year",
    param: str = "fiscal_year",
) -> Any:
    """Make every agency/state answer say which fiscal year it covers.

    Some endpoints echo the year, some (obligations_by_award_category,
    recipient/state) do not. When the caller gave no year, also say that the
    last completed fiscal year was used and how to ask for the current one.
    """
    if not isinstance(result, dict):
        return result
    if key not in result or result.get(key) in (None, ""):
        result[key] = int(fy) if str(fy).isdigit() else fy
    if defaulted:
        current = _current_fiscal_year()
        result["fiscal_year_note"] = (
            f"No {param} given, so this covers FY{fy}, the last completed federal "
            f"fiscal year (October {int(fy) - 1} through September {fy}). FY{current} "
            f"began October 1 and is only partly reported; pass {param}={current} "
            f"for it to date."
        )
    return result


_MAX_PAGE = 1000


def _validate_page(page: int, *, cap: int = _MAX_PAGE, field: str = "page") -> int:
    """Validate pagination page number within [1, cap]."""
    if page < 1:
        raise UserInputError(f"{field} must be >= 1. Got {page}.")
    if page > cap:
        raise UserInputError(
            f"{field} exceeds maximum of {cap}. Got {page}. "
            f"Narrow your filters instead of paginating past page {cap}."
        )
    return page


def _clamp_limit(limit: int, *, cap: int, field: str = "limit") -> int:
    """Clamp a limit to valid bounds, raising on nonsense values."""
    if limit < 1:
        raise UserInputError(f"{field} must be >= 1. Got {limit}.")
    if limit > cap:
        raise UserInputError(
            f"{field} exceeds maximum of {cap}. Got {limit}. "
            f"Paginate with the 'page' parameter instead."
        )
    return limit


def _coerce_code_list(codes: list[Any] | None, field: str) -> list[str] | None:
    """Coerce a list of codes (int or str) to strings. Rejects empty arrays
    AND arrays where every entry is empty / whitespace-only."""
    if codes is None:
        return None
    if len(codes) == 0:
        raise UserInputError(
            f"{field} was passed as an empty array. Omit the parameter instead of passing []."
        )
    for i, c in enumerate(codes):
        _validate_no_control_chars(str(c), field=f"{field}[{i}]")
    cleaned = [str(c).strip() for c in codes if str(c).strip()]
    if not cleaned:
        raise UserInputError(
            f"{field}={codes!r} contains only empty / whitespace strings. "
            f"Pass non-empty codes or omit the parameter."
        )
    return cleaned


_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f]")


def _validate_no_control_chars(value: str | None, *, field: str) -> str | None:
    """Reject null bytes, newlines, tabs, and other control characters.

    USASpending's API either 500s on these (autocomplete, transactions) or
    silently accepts them (keyword search), which makes tool results confusing.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return value
    if _CONTROL_CHARS_RE.search(value):
        raise UserInputError(
            f"{field}={value!r} contains control characters (null byte, newline, "
            f"tab, etc). Remove them and retry."
        )
    return value


def _validate_strings_no_control_chars(values: list[str] | None, *, field: str) -> None:
    """Apply _validate_no_control_chars to each entry in a list."""
    if values is None:
        return
    for i, v in enumerate(values):
        _validate_no_control_chars(v, field=f"{field}[{i}]")


# ---------------------------------------------------------------------------
# Filter construction helpers
# ---------------------------------------------------------------------------

# How a time window is applied (time_period[].date_type). Omitted, award
# search/count uses latest-action >= start and first-signing <= end overlap;
# this does not establish an action inside the window. The retained VA SDVOSB
# FY2026 default count 11,797 is overlap-matched, versus 5,125 first-signed
# awards with new_awards_only. Transaction queries default to action dates.
DateType = Literal["action_date", "date_signed", "last_modified_date", "new_awards_only"]


# recipient_names: at most this many names in one search (sent as one request).
_RECIPIENT_NAMES_MAX = 10


def _build_filters(
    *,
    keywords: list[str] | None = None,
    award_type_codes: list[str] | None = None,
    awarding_agency: str | None = None,
    awarding_subagency: str | None = None,
    funding_agency: str | None = None,
    recipient_name: str | None = None,
    recipient_names: list[str] | None = None,
    recipient_uei: str | None = None,
    award_ids: list[str | int] | None = None,
    naics_codes: list[str | int] | None = None,
    psc_codes: list[str | int] | None = None,
    set_aside_type_codes: list[str | int] | None = None,
    extent_competed_type_codes: list[str | int] | None = None,
    contract_pricing_type_codes: list[str | int] | None = None,
    time_period_start: str | None = None,
    time_period_end: str | None = None,
    date_type: str | None = None,
    award_amount_min: float | None = None,
    award_amount_max: float | None = None,
    place_of_performance_state: str | None = None,
    def_codes: list[str | int] | None = None,
    program_numbers: list[str | int] | None = None,
    award_type_param: str = "award_type_codes",
) -> dict[str, Any]:
    """Build a USASpending filters object from flattened parameters."""
    filters: dict[str, Any] = {}

    if keywords is not None:
        if len(keywords) == 0:
            raise UserInputError(
                "keywords was passed as an empty array. "
                "Omit the parameter instead of passing []."
            )
        _validate_strings_no_control_chars(keywords, field="keywords")
        stripped_keywords = [k.strip() for k in keywords]
        # USASpending API requires each keyword to be at least 3 characters
        short = [k for k in stripped_keywords if len(k) < 3]
        if short:
            raise UserInputError(
                f"USASpending requires keywords of at least 3 characters. "
                f"Too short: {short}. Use more specific terms."
            )
        filters["keywords"] = stripped_keywords
    if award_type_codes:
        filters["award_type_codes"] = award_type_codes

    def _clean_text_filter(value: str | None, field_name: str) -> str | None:
        if value is None:
            return None
        _validate_no_control_chars(value, field=field_name)
        cleaned = value.strip()
        if not cleaned:
            raise UserInputError(
                f"{field_name} cannot be empty or whitespace-only; omit the parameter instead."
            )
        return cleaned

    awarding_agency = _clean_text_filter(awarding_agency, "awarding_agency")
    awarding_subagency = _clean_text_filter(awarding_subagency, "awarding_subagency")
    funding_agency = _clean_text_filter(funding_agency, "funding_agency")
    recipient_name = _clean_text_filter(recipient_name, "recipient_name")

    agencies = []
    # Awarding agency: if subagency is specified, use a single subtier entry
    # with toptier_name context. Otherwise use the toptier alone.
    if awarding_subagency:
        entry: dict[str, Any] = {
            "type": "awarding",
            "tier": "subtier",
            "name": awarding_subagency,
        }
        if awarding_agency:
            entry["toptier_name"] = awarding_agency
        agencies.append(entry)
    elif awarding_agency:
        agencies.append({
            "type": "awarding",
            "tier": "toptier",
            "name": awarding_agency,
        })
    if funding_agency:
        agencies.append({
            "type": "funding",
            "tier": "toptier",
            "name": funding_agency,
        })
    if agencies:
        filters["agencies"] = agencies

    # recipient_search_text matches name, UEI, or DUNS. Do NOT send a UEI as
    # the API's recipient_id filter: that field expects a recipient hash
    # (UUID + -C/-R/-P suffix) and silently matches nothing for a UEI
    # (verified live 2026-08-16).
    recipient_terms: list[str] = []
    if recipient_name:
        recipient_terms.append(recipient_name)
    if recipient_names is not None:
        # One request with every name: USAspending matches a recipient when ANY
        # of the recipient_search_text values matches (a bool "should" with
        # minimum_should_match=1 in its query builder).
        if recipient_name is not None:
            raise UserInputError(
                "Use recipient_name for one recipient or recipient_names for several, not both."
            )
        if not recipient_names:
            raise UserInputError(
                "recipient_names was passed as an empty list. Pass at least one name, "
                "or use recipient_name for a single one."
            )
        if len(recipient_names) > _RECIPIENT_NAMES_MAX:
            raise UserInputError(
                f"recipient_names takes at most {_RECIPIENT_NAMES_MAX} names per call; "
                f"got {len(recipient_names)}. Split the list across calls."
            )
        seen_names: set[str] = set()
        for i, name in enumerate(recipient_names):
            cleaned_name = _clean_text_filter(name, f"recipient_names[{i}]")
            assert cleaned_name is not None
            if cleaned_name.upper() not in seen_names:
                seen_names.add(cleaned_name.upper())
                recipient_terms.append(cleaned_name)
    if recipient_uei is not None:
        cleaned_uei = _clean_text_filter(recipient_uei, "recipient_uei")
        assert cleaned_uei is not None
        if not _UEI_RE.match(cleaned_uei):
            raise UserInputError(
                f"recipient_uei={recipient_uei!r} is not a valid 12-character UEI. "
                f"Pass a 12-character alphanumeric UEI (e.g. 'ZFN2JJXBLZT3') or "
                f"use search_recipients() to look up the UEI."
            )
        recipient_terms.append(cleaned_uei.upper())
    if recipient_terms:
        filters["recipient_search_text"] = recipient_terms
    coerced_award_ids = _coerce_code_list(award_ids, "award_ids")
    if coerced_award_ids:
        filters["award_ids"] = [c.upper() for c in coerced_award_ids]
    coerced_naics = _coerce_code_list(naics_codes, "naics_codes")
    if coerced_naics:
        filters["naics_codes"] = coerced_naics
    coerced_psc = _coerce_code_list(psc_codes, "psc_codes")
    if coerced_psc:
        filters["psc_codes"] = coerced_psc
    # These three code filters are case-sensitive upstream: lowercase values
    # return HTTP 200 with zero results (unlike psc_codes, which the API
    # rejects loudly). Uppercase them, same treatment as
    # place_of_performance_state. Verified live 2026-08-16.
    coerced_set_aside = _coerce_code_list(set_aside_type_codes, "set_aside_type_codes")
    if coerced_set_aside:
        filters["set_aside_type_codes"] = [c.upper() for c in coerced_set_aside]
    coerced_extent = _coerce_code_list(extent_competed_type_codes, "extent_competed_type_codes")
    if coerced_extent:
        filters["extent_competed_type_codes"] = [c.upper() for c in coerced_extent]
    coerced_pricing = _coerce_code_list(contract_pricing_type_codes, "contract_pricing_type_codes")
    if coerced_pricing:
        filters["contract_pricing_type_codes"] = [c.upper() for c in coerced_pricing]
    if time_period_start or time_period_end:
        start = _validate_date(time_period_start, "time_period_start") if time_period_start else _EARLIEST_SEARCH_DATE
        end = _validate_date(time_period_end, "time_period_end") if time_period_end else "2099-09-30"
        if start > end:
            raise UserInputError(
                f"time_period_start ({start}) is after time_period_end ({end}). "
                f"Reverse the values or omit one."
            )
        period: dict[str, str] = {"start_date": start, "end_date": end}
        if date_type:
            period["date_type"] = date_type
        filters["time_period"] = [period]
    elif date_type:
        raise UserInputError(
            f"date_type={date_type!r} needs a time window: pass time_period_start "
            f"and/or time_period_end (e.g. a fiscal year, 2025-10-01 to 2026-09-30)."
        )
    if award_amount_min is not None or award_amount_max is not None:
        if (
            award_amount_min is not None
            and award_amount_max is not None
            and award_amount_min > award_amount_max
        ):
            raise UserInputError(
                f"award_amount_min ({award_amount_min}) is greater than "
                f"award_amount_max ({award_amount_max}). Reverse the values."
            )
        bounds: dict[str, float] = {}
        if award_amount_min is not None:
            bounds["lower_bound"] = award_amount_min
        if award_amount_max is not None:
            bounds["upper_bound"] = award_amount_max
        filters["award_amounts"] = [bounds]
    if place_of_performance_state is not None:
        _validate_no_control_chars(place_of_performance_state, field="place_of_performance_state")
        state = place_of_performance_state.strip().upper()
        if not re.match(r"^[A-Z]{2}$", state):
            raise UserInputError(
                f"place_of_performance_state must be a 2-letter USPS code (e.g. 'MD'). "
                f"Got {place_of_performance_state!r}."
            )
        filters["place_of_performance_locations"] = [{
            "country": "USA",
            "state": state,
        }]
    coerced_def = _coerce_code_list(def_codes, "def_codes")
    if coerced_def:
        filters["def_codes"] = coerced_def
    programs = _normalize_program_numbers(program_numbers)
    if programs:
        if award_type_codes and set(award_type_codes) <= _PROCUREMENT_CODES:
            if award_type_param == "award_type":
                hint = (
                    "Use award_type='grants', 'loans', "
                    "'direct_payments', or 'other'"
                )
            else:
                hint = (
                    "Use assistance award_type_codes (e.g. ['02', '03', '04', '05'] "
                    "for grants, ['07', '08'] for loans, ['06', '10'] for direct "
                    "payments, ['09', '11'] for other) or omit award_type_codes"
                )
            raise UserInputError(
                "program_numbers are assistance listing (CFDA) numbers, which only "
                f"exist on financial assistance. {hint}; contracts and IDVs have none."
            )
        filters["program_numbers"] = programs

    return filters


_PROCUREMENT_CODES = set(AWARD_TYPE_GROUPS["contracts"]) | set(AWARD_TYPE_GROUPS["idvs"])
_PROGRAM_NUMBER_RE = re.compile(r"^\d{2}\.\d{3}$")


def _normalize_program_numbers(codes: list[str | int] | None) -> list[str] | None:
    """Normalize assistance listing (CFDA) numbers to the dotted NN.NNN form.

    USASpending's program_numbers filter only matches '93.778'; '93778' and
    other shapes return HTTP 200 with zero results (verified live 2026-10-12).
    """
    coerced = _coerce_code_list(codes, "program_numbers")
    if not coerced:
        return None
    out: list[str] = []
    for code in coerced:
        value = f"{code[:2]}.{code[2:]}" if re.match(r"^\d{5}$", code) else code
        if not _PROGRAM_NUMBER_RE.match(value):
            raise UserInputError(
                f"program_numbers entry {code!r} is not an assistance listing number. "
                f"Use the NN.NNN form (e.g. '93.778' for Medicaid); "
                f"autocomplete_cfda() finds numbers by program name."
            )
        out.append(value)
    return out


def _resolve_award_type(
    award_type: Literal["contracts", "idvs", "grants", "loans", "direct_payments", "other"]
) -> list[str]:
    """Resolve an award type group name to its list of codes."""
    if award_type not in AWARD_TYPE_GROUPS:
        raise UserInputError(
            f"Unknown award_type '{award_type}'. "
            f"Valid: {list(AWARD_TYPE_GROUPS.keys())}"
        )
    return AWARD_TYPE_GROUPS[award_type]


# ---------------------------------------------------------------------------
# Search tools
# ---------------------------------------------------------------------------

# Every field USAspending sorts awards by, from its own error message
# (read live 2026-12-27). The first tuple is shared by all award types.
_AWARD_SORT_FIELDS = (
    "Award ID", "Recipient Name", "Recipient DUNS Number", "recipient_id",
    "Awarding Agency", "Awarding Agency Code", "Awarding Sub Agency",
    "Awarding Sub Agency Code", "Funding Agency", "Funding Agency Code",
    "Funding Sub Agency", "Funding Sub Agency Code",
    "Place of Performance City Code", "Place of Performance State Code",
    "Place of Performance Country Code", "Place of Performance Zip5",
    "Description", "Last Modified Date", "Base Obligation Date",
    "prime_award_recipient_id", "generated_internal_id", "def_codes",
    "COVID-19 Obligations", "COVID-19 Outlays", "Infrastructure Obligations",
    "Infrastructure Outlays", "Recipient UEI", "naics_code",
    "naics_description", "psc_code", "psc_description",
)
_ASSISTANCE_SORT_FIELDS = (
    "Start Date", "End Date", "Award Amount", "Total Outlays", "Award Type",
    "SAI Number", "CFDA Number", "Assistance Listings",
)
_AWARD_SORT_FIELDS_BY_TYPE = {
    "contracts": ("Start Date", "End Date", "Award Amount", "Total Outlays",
                  "Contract Award Type"),
    "idvs": ("Start Date", "Award Amount", "Total Outlays",
             "Contract Award Type", "Last Date to Order"),
    "loans": ("Issued Date", "Loan Value", "Subsidy Cost", "Award Type",
              "SAI Number", "CFDA Number", "Assistance Listings"),
}


def _sort_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _award_sort_field(sort: str, award_type: str, fields: list[str]) -> str:
    """USAspending's own spelling of a sort field.

    AI clients send 'award_amount' or 'awardAmount' for 'Award Amount', which
    USAspending refuses. Only case, spaces and punctuation are forgiven: a name
    that means something else ('Action Date') still gets an error, never a guess.
    """
    known = _AWARD_SORT_FIELDS + _AWARD_SORT_FIELDS_BY_TYPE.get(
        award_type, _ASSISTANCE_SORT_FIELDS)
    if sort in known:
        return sort
    wanted = _sort_key(sort)
    for name in known:
        if _sort_key(name) == wanted:
            return name
    # Loans have no 'Award Amount'; their amount field is 'Loan Value'.
    if award_type == "loans" and wanted == "awardamount":
        return "Loan Value"
    usable = [f for f in fields if f in known]
    raise UserInputError(
        f"sort={sort!r} is not a field USAspending can sort {award_type} by. "
        f"Use one of: {', '.join(usable)}."
    )


@mcp.tool(annotations={"title": "Search Awards", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def search_awards(
    award_type: Literal["contracts", "idvs", "grants", "loans", "direct_payments", "other"] = "contracts",
    keywords: list[str] | None = None,
    awarding_agency: str | None = None,
    awarding_subagency: str | None = None,
    funding_agency: str | None = None,
    recipient_name: str | None = None,
    recipient_names: list[str] | None = None,
    naics_codes: list[str | int] | None = None,
    psc_codes: list[str | int] | None = None,
    set_aside_type_codes: list[str | int] | None = None,
    extent_competed_type_codes: list[str | int] | None = None,
    contract_pricing_type_codes: list[str | int] | None = None,
    time_period_start: str | None = None,
    time_period_end: str | None = None,
    date_type: DateType | None = None,
    award_amount_min: float | None = None,
    award_amount_max: float | None = None,
    place_of_performance_state: str | None = None,
    award_ids: list[str | int] | None = None,
    def_codes: list[str | int] | None = None,
    program_numbers: list[str | int] | None = None,
    sort: str | None = None,
    order: Literal["asc", "desc"] = "desc",
    limit: int = 25,
    page: int = 1,
) -> dict[str, Any]:
    """Search federal awards (contracts, IDVs, grants, loans, etc.) on USASpending.gov.

    This is the primary workhorse for finding awards. Returns matching awards
    with standard fields (Award ID, Recipient, Description, Amount, Agencies,
    NAICS, PSC, dates). Use get_award_detail() with the generated_internal_id
    from results to get full award details.

    Important rules:
    - award_type groups cannot be mixed; pick one category per call
    - time_period_start/end use YYYY-MM-DD format
    - award_amount_min/max are in USD
    - place_of_performance_state is a 2-letter USPS code (e.g. 'MD', 'VA')
    - For loans, use award_type='loans' and sort='Loan Value'
    - def_codes filters to Disaster Emergency Fund codes (COVID-19, IIJA,
      IRA supplementals); see get_def_codes_reference() for the list

    Filtering to specific contracting commands (NAVSEA, AFRL, etc.):
    USASpending's subtier level is at the service branch (Department of the
    Navy, Army, Air Force), not the contracting command. To filter to a
    specific command, use keywords with the PIID office prefix instead:
    - NAVSEA contracts:  keywords=['N00024']
    - Army Contracting:  keywords=['W91CRB']
    - AFRL:              keywords=['FA8650']
    - NAVAIR:            keywords=['N00019']
    This performs a substring match on the PIID field and is more reliable
    than the award_ids filter for partial matches.

    Common filter value references:
    - set_aside_type_codes: SBA, SBP, 8A, 8AN, HZC, HZS, SDVOSBS, SDVOSBC,
      WOSB, WOSBSS, EDWOSB, EDWOSBSS, VSA
    - extent_competed_type_codes: A (Full & Open), B, C, D, E, F, G, CDO, NDO
    - contract_pricing_type_codes: J (FFP), Y (T&M), Z (LH), U (CPFF),
      V (CPIF), R (CPAF), L (FP Incentive), M (FP Award Fee)

    IMPORTANT: awarding_agency/funding_agency must be the FULL TOPTIER NAME,
    not a slug. Use 'Department of Defense', NOT 'department-of-defense'.
    Slugs silently return zero results, and so does any name that is not a
    toptier agency: the military departments are SUBTIERS, so pass
    awarding_agency='Department of Defense' with
    awarding_subagency='Department of the Navy' (never 'Department of the
    Navy' as awarding_agency). A mismatched pair (a subagency that does not
    belong to the given toptier) also silently returns zero results. Use
    list_toptier_agencies() and get_agency_sub_agencies() for exact names.

    Result caveats: recipient_name matches corporate affiliations, so a
    parent-company search can return joint ventures whose display names
    share no text with the query (a Hanford JV surfaces under 'Leidos');
    verify names before presenting a definitive list. Large pulls can
    exceed MCP client payload budgets (limit=100 has measured ~90K
    characters); page in batches of 25-30 for big result sets.

    "Award Amount" is the award's lifetime obligation, not the amount in
    the time window. There is no period-of-performance end-date filter, so
    expiring-contract (recompete) questions can't be filtered here: sorting
    by 'End Date' over an action-date window returns long-ended awards that
    had a closeout mod; filter the End Date column yourself.

    date_type controls the award date window. Omitted (the default),
    the latest action must be on/after the window start and the first signing
    on/before its end. This interval overlap does NOT prove an action occurred
    inside the window. For actual dated actions use spending_by_transaction,
    read every page, and deduplicate award identifiers for distinct awards;
    get_transactions provides a discovered award's complete action history.
    'action_date' bounds the latest action, not any action; 'date_signed'
    bounds first signing; 'last_modified_date' bounds the latest update.
    'new_awards_only' keeps awards first signed in the window.
    date_type needs time_period_start and/or time_period_end.

    program_numbers filters assistance awards by assistance listing (CFDA)
    number, e.g. ['93.778'] for Medicaid; use it with award_type='grants',
    'loans', 'direct_payments', or 'other'. autocomplete_cfda() finds numbers
    by program name.

    To cover several companies at once, pass recipient_names (up to 10)
    instead of recipient_name: one search that matches any of the names.
    """
    codes = _resolve_award_type(award_type)
    limit = _clamp_limit(limit, cap=100)
    page = _validate_page(page)

    # Reject control characters in free-text inputs. USASpending either
    # 500s on these or silently treats them as whitespace, both bad UX.
    _validate_strings_no_control_chars(keywords, field="keywords")
    _validate_no_control_chars(awarding_agency, field="awarding_agency")
    _validate_no_control_chars(awarding_subagency, field="awarding_subagency")
    _validate_no_control_chars(funding_agency, field="funding_agency")
    _validate_no_control_chars(recipient_name, field="recipient_name")
    # Negative amounts silently return default results as if no filter.
    if award_amount_min is not None and award_amount_min < 0:
        raise UserInputError(
            f"award_amount_min must be >= 0. Got {award_amount_min}. "
            f"Negative minimums are silently ignored by USASpending and "
            f"return unfiltered results."
        )
    if award_amount_max is not None and award_amount_max < 0:
        raise UserInputError(
            f"award_amount_max must be >= 0. Got {award_amount_max}."
        )

    if award_type == "contracts":
        fields = list(DEFAULT_CONTRACT_FIELDS)
    elif award_type == "idvs":
        fields = list(DEFAULT_IDV_FIELDS)
    elif award_type == "loans":
        fields = list(DEFAULT_LOAN_FIELDS)
    elif award_type == "grants":
        fields = list(DEFAULT_GRANT_FIELDS)
    else:
        # direct_payments / other: assistance field set ("Award Type",
        # not the contracts-only "Contract Award Type" which comes back null)
        fields = list(DEFAULT_ASSISTANCE_FIELDS)

    # Default sort differs for loans
    if sort is None:
        sort = "Loan Value" if award_type == "loans" else "Award Amount"

    sort = _award_sort_field(sort, award_type, fields)

    # CRITICAL: sort field MUST be in fields array
    if sort not in fields:
        fields.append(sort)

    filters = _build_filters(
        keywords=keywords,
        award_type_codes=codes,
        awarding_agency=awarding_agency,
        awarding_subagency=awarding_subagency,
        funding_agency=funding_agency,
        recipient_name=recipient_name,
        recipient_names=recipient_names,
        award_ids=award_ids,
        naics_codes=naics_codes,
        psc_codes=psc_codes,
        set_aside_type_codes=set_aside_type_codes,
        extent_competed_type_codes=extent_competed_type_codes,
        contract_pricing_type_codes=contract_pricing_type_codes,
        time_period_start=time_period_start,
        time_period_end=time_period_end,
        date_type=date_type,
        award_amount_min=award_amount_min,
        award_amount_max=award_amount_max,
        place_of_performance_state=place_of_performance_state,
        def_codes=def_codes,
        program_numbers=program_numbers,
        award_type_param="award_type",
    )
    # award_type_codes is always present because we always set it, but it's
    # a scope not a filter. Require at least one real filter so that empty
    # calls don't silently return unfiltered recent awards.
    real_filter_keys = [k for k in filters if k != "award_type_codes"]
    if not real_filter_keys:
        raise UserInputError(
            "search_awards requires at least one filter beyond award_type. "
            "Typical: keywords + time_period_start/end, or recipient_name, "
            "or awarding_agency, or naics_codes, or psc_codes. Calling "
            "without filters silently returns recent awards and is usually "
            "a typo in parameter names."
        )

    payload = {
        "subawards": False,
        "limit": limit,
        "page": page,
        "sort": sort,
        "order": order,
        "filters": filters,
        "fields": fields,
    }
    result = await _post("/api/v2/search/spending_by_award/", payload)
    scope_note = _award_window_note(time_period_start, time_period_end, date_type)
    if scope_note:
        result["time_period_note"] = scope_note
    return _add_note(result, _dod_lag_note(
        _window_end(time_period_start, time_period_end),
        agencies=(awarding_agency, funding_agency), award_types=award_type,
    ))


@mcp.tool(annotations={"title": "Get Award Count", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_award_count(
    award_type: Literal["contracts", "idvs", "grants", "loans", "direct_payments", "other"] = "contracts",
    keywords: list[str] | None = None,
    awarding_agency: str | None = None,
    awarding_subagency: str | None = None,
    funding_agency: str | None = None,
    recipient_name: str | None = None,
    recipient_names: list[str] | None = None,
    naics_codes: list[str | int] | None = None,
    psc_codes: list[str | int] | None = None,
    set_aside_type_codes: list[str | int] | None = None,
    extent_competed_type_codes: list[str | int] | None = None,
    contract_pricing_type_codes: list[str | int] | None = None,
    time_period_start: str | None = None,
    time_period_end: str | None = None,
    date_type: DateType | None = None,
    award_amount_min: float | None = None,
    award_amount_max: float | None = None,
    place_of_performance_state: str | None = None,
    def_codes: list[str | int] | None = None,
    program_numbers: list[str | int] | None = None,
) -> dict[str, Any]:
    """Count awards matching filters, broken down by award category.

    Returns counts grouped by: contracts, idvs, grants, loans, direct_payments, other.
    Use this for dimensional analysis: how many FFP vs T&M awards, how many
    competed vs sole-source, how many small business set-asides, etc.

    Unlike search_awards, this returns total counts across ALL award categories
    in a single call (not just the one specified in award_type). The award_type
    parameter is ignored here; filters apply to the count query directly.

    def_codes filters to Disaster Emergency Fund codes; see
    get_def_codes_reference().

    At least one filter is required (the API rejects empty filter sets with HTTP 400).
    Typical usage: pass time_period_start + time_period_end, or a keywords/agency filter.

    date_type controls the award date window. Omitted (the default),
    the latest action must be on/after the window start and the first signing
    on/before its end. This interval overlap does NOT prove an action occurred
    inside the window. For actual dated actions use spending_by_transaction,
    read every page, and deduplicate award identifiers for distinct awards;
    get_transactions provides a discovered award's complete action history.
    'action_date' bounds the latest action, not any action; 'date_signed'
    bounds first signing; 'last_modified_date' bounds the latest update.
    'new_awards_only' keeps awards first signed in the window.
    date_type needs time_period_start and/or time_period_end.

    program_numbers filters assistance awards by assistance listing (CFDA)
    number, e.g. ['93.778'] for Medicaid (counts appear in the assistance
    categories: grants, loans, direct_payments, other). autocomplete_cfda()
    finds numbers by program name.

    To cover several companies at once, pass recipient_names (up to 10)
    instead of recipient_name: one search that matches any of the names.
    """
    _validate_strings_no_control_chars(keywords, field="keywords")
    _validate_no_control_chars(awarding_agency, field="awarding_agency")
    _validate_no_control_chars(recipient_name, field="recipient_name")
    if award_amount_min is not None and award_amount_min < 0:
        raise UserInputError(f"award_amount_min must be >= 0. Got {award_amount_min}.")
    if award_amount_max is not None and award_amount_max < 0:
        raise UserInputError(f"award_amount_max must be >= 0. Got {award_amount_max}.")

    filters = _build_filters(
        keywords=keywords,
        awarding_agency=awarding_agency,
        awarding_subagency=awarding_subagency,
        funding_agency=funding_agency,
        recipient_name=recipient_name,
        recipient_names=recipient_names,
        naics_codes=naics_codes,
        psc_codes=psc_codes,
        set_aside_type_codes=set_aside_type_codes,
        extent_competed_type_codes=extent_competed_type_codes,
        contract_pricing_type_codes=contract_pricing_type_codes,
        time_period_start=time_period_start,
        time_period_end=time_period_end,
        date_type=date_type,
        award_amount_min=award_amount_min,
        award_amount_max=award_amount_max,
        place_of_performance_state=place_of_performance_state,
        def_codes=def_codes,
        program_numbers=program_numbers,
    )
    if not filters:
        raise UserInputError(
            "get_award_count requires at least one filter. "
            "Typical: time_period_start + time_period_end, or keywords, or awarding_agency."
        )
    result = await _post("/api/v2/search/spending_by_award_count/", {"filters": filters})
    scope_note = _award_window_note(time_period_start, time_period_end, date_type)
    if scope_note:
        result["time_period_note"] = scope_note
    return _add_note(result, _dod_lag_note(
        _window_end(time_period_start, time_period_end),
        agencies=(awarding_agency, funding_agency), award_types=None,
    ))


@mcp.tool(annotations={"title": "Spending Over Time", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def spending_over_time(
    group: Literal["fiscal_year", "quarter", "month"] = "fiscal_year",
    keywords: list[str] | None = None,
    awarding_agency: str | None = None,
    awarding_subagency: str | None = None,
    funding_agency: str | None = None,
    extent_competed_type_codes: list[str | int] | None = None,
    contract_pricing_type_codes: list[str | int] | None = None,
    recipient_name: str | None = None,
    recipient_names: list[str] | None = None,
    naics_codes: list[str | int] | None = None,
    psc_codes: list[str | int] | None = None,
    award_type: Literal["contracts", "idvs", "grants", "loans", "direct_payments", "other"] | None = None,
    time_period_start: str | None = None,
    time_period_end: str | None = None,
    date_type: DateType | None = None,
    def_codes: list[str | int] | None = None,
    program_numbers: list[str | int] | None = None,
) -> dict[str, Any]:
    """Aggregate spending amounts over time, grouped by fiscal year, quarter, or month.

    Use this to visualize spending trends, identify fiscal-year-end spikes,
    or compare spending patterns across years.

    Note: The API returns fiscal_year as a STRING. Cast to int for numeric
    comparisons. quarter and month are FISCAL periods (month 1 = October,
    quarter 1 = October-December). Buckets are clipped to the window, so a
    calendar-2025 window returns a partial fiscal_year '2025' (January-
    September only) and a partial '2026' (October-December); neither is
    that whole fiscal year.

    DoD contract actions are published 90 days late, so when the window
    reaches into the last 90 days and DoD is in scope the answer carries a
    data_note: those months are understated, so don't read them as a drop.

    awarding_agency must be a TOPTIER agency name ('Department of Defense').
    Military departments are subtiers: pass
    awarding_subagency='Department of the Navy'. A non-toptier name in
    awarding_agency (or a subagency that does not belong to the given
    toptier) silently returns all-zero aggregates.

    At least one filter is required (the API rejects empty filter sets with HTTP 400).
    Typical usage: pass time_period_start + time_period_end.

    date_type controls the transaction date window. Omitted (the default)
    or 'action_date', it selects transaction actions inside the window.
    'date_signed' selects the associated award's first signing date;
    'last_modified_date' selects transaction update dates. 'new_awards_only'
    retains in-window actions associated with awards first signed in the
    window. These are transaction obligation totals, not new-award counts:
    use new_awards_over_time for counts. Award search/count tools use a
    different default interval-overlap rule.
    date_type needs time_period_start and/or time_period_end.

    program_numbers filters assistance awards by assistance listing (CFDA)
    number, e.g. ['93.778'] for Medicaid; use it with award_type='grants',
    'loans', 'direct_payments', or 'other'. autocomplete_cfda() finds numbers
    by program name.

    To cover several companies at once, pass recipient_names (up to 10)
    instead of recipient_name: one search that matches any of the names.
    """
    _validate_strings_no_control_chars(keywords, field="keywords")
    _validate_no_control_chars(awarding_agency, field="awarding_agency")
    _validate_no_control_chars(recipient_name, field="recipient_name")
    award_type_codes = _resolve_award_type(award_type) if award_type else None
    filters = _build_filters(
        keywords=keywords,
        award_type_codes=award_type_codes,
        awarding_agency=awarding_agency,
        awarding_subagency=awarding_subagency,
        funding_agency=funding_agency,
        extent_competed_type_codes=extent_competed_type_codes,
        contract_pricing_type_codes=contract_pricing_type_codes,
        recipient_name=recipient_name,
        recipient_names=recipient_names,
        naics_codes=naics_codes,
        psc_codes=psc_codes,
        time_period_start=time_period_start,
        time_period_end=time_period_end,
        date_type=date_type,
        def_codes=def_codes,
        program_numbers=program_numbers,
        award_type_param="award_type",
    )
    # award_type_codes alone (without other filters) is not enough: the API
    # treats award_type_codes as a scope, not a filter, and still 400s.
    has_real_filter = any(k for k in filters if k != "award_type_codes")
    if not has_real_filter:
        raise UserInputError(
            "spending_over_time requires at least one filter beyond award_type. "
            "Typical: time_period_start + time_period_end, or keywords, or awarding_agency."
        )
    result = await _post(
        "/api/v2/search/spending_over_time/",
        {"group": group, "filters": filters},
    )
    return _add_note(result, _dod_lag_note(
        _window_end(time_period_start, time_period_end),
        agencies=(awarding_agency, funding_agency), award_types=award_type,
    ))


@mcp.tool(annotations={"title": "Spending by Category", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def spending_by_category(
    category: Literal[
        "awarding_agency", "awarding_subagency", "funding_agency", "funding_subagency",
        "recipient", "cfda", "naics", "psc", "country", "county", "district",
        "state_territory", "federal_account", "defc"
    ],
    keywords: list[str] | None = None,
    awarding_agency: str | None = None,
    awarding_subagency: str | None = None,
    funding_agency: str | None = None,
    recipient_name: str | None = None,
    recipient_names: list[str] | None = None,
    extent_competed_type_codes: list[str | int] | None = None,
    contract_pricing_type_codes: list[str | int] | None = None,
    naics_codes: list[str | int] | None = None,
    psc_codes: list[str | int] | None = None,
    award_type: Literal["contracts", "idvs", "grants", "loans", "direct_payments", "other"] | None = None,
    set_aside_type_codes: list[str | int] | None = None,
    time_period_start: str | None = None,
    time_period_end: str | None = None,
    date_type: DateType | None = None,
    def_codes: list[str | int] | None = None,
    program_numbers: list[str | int] | None = None,
    limit: int = 10,
    page: int = 1,
) -> dict[str, Any]:
    """Aggregate spending by a dimension (top vendors, top agencies, top NAICS, etc.).

    The 'category' parameter controls the grouping dimension. Common uses:
    - category='recipient': top vendors for a filter set (vendor landscape analysis)
    - category='awarding_subagency': which contracting offices within an agency
    - category='naics': which work categories got the most spending
    - category='psc': which product/service codes got the most spending
    - category='state_territory': geographic distribution
    - category='cfda': grant assistance listings

    Note: recipient category returns vendor names in ALL CAPS and may contain
    duplicates (subsidiaries, rebrands, re-registrations). For precise market
    share, apply name normalization to the returned 'name' field.

    At least one filter is required. An unfiltered call would silently
    aggregate the entire USASpending database (all years, all agencies),
    which is never what a caller wants.

    date_type controls the transaction date window. Omitted (the default)
    or 'action_date', it selects transaction actions inside the window.
    'date_signed' selects the associated award's first signing date;
    'last_modified_date' selects transaction update dates. 'new_awards_only'
    retains in-window actions associated with awards first signed in the
    window. These are transaction obligation totals, not new-award counts:
    use new_awards_over_time for counts. Award search/count tools use a
    different default interval-overlap rule.
    date_type needs time_period_start and/or time_period_end.

    program_numbers filters assistance awards by assistance listing (CFDA)
    number, e.g. ['93.778'] for Medicaid; use it with award_type='grants',
    'loans', 'direct_payments', or 'other'. autocomplete_cfda() finds numbers
    by program name.

    To cover several companies at once, pass recipient_names (up to 10)
    instead of recipient_name: one search that matches any of the names.
    """
    limit = _clamp_limit(limit, cap=100)
    page = _validate_page(page)
    _validate_strings_no_control_chars(keywords, field="keywords")
    _validate_no_control_chars(awarding_agency, field="awarding_agency")
    award_type_codes = _resolve_award_type(award_type) if award_type else None
    filters = _build_filters(
        keywords=keywords,
        award_type_codes=award_type_codes,
        awarding_agency=awarding_agency,
        awarding_subagency=awarding_subagency,
        funding_agency=funding_agency,
        recipient_name=recipient_name,
        recipient_names=recipient_names,
        extent_competed_type_codes=extent_competed_type_codes,
        contract_pricing_type_codes=contract_pricing_type_codes,
        naics_codes=naics_codes,
        psc_codes=psc_codes,
        set_aside_type_codes=set_aside_type_codes,
        time_period_start=time_period_start,
        time_period_end=time_period_end,
        date_type=date_type,
        def_codes=def_codes,
        program_numbers=program_numbers,
        award_type_param="award_type",
    )
    # Same guard as search_awards: award_type_codes is a scope, not a filter.
    # Without it an unfiltered call returns an all-time all-agency aggregate
    # (a $40T "MULTIPLE RECIPIENTS" row) with no hint it is unscoped.
    has_real_filter = any(k for k in filters if k != "award_type_codes")
    if not has_real_filter:
        raise UserInputError(
            "spending_by_category requires at least one filter beyond award_type. "
            "Typical: time_period_start + time_period_end, or keywords, or awarding_agency."
        )
    result = await _post(
        f"/api/v2/search/spending_by_category/{category}/",
        {"filters": filters, "limit": limit, "page": page},
    )
    return _add_note(result, _dod_lag_note(
        _window_end(time_period_start, time_period_end),
        agencies=(awarding_agency, funding_agency), award_types=award_type,
    ))


# ---------------------------------------------------------------------------
# Detail tools
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "Get Award Detail", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_award_detail(generated_award_id: str) -> dict[str, Any]:
    """Fetch full details for a single award by its generated_internal_id.

    Use the generated_internal_id value returned by search_awards to fetch
    the complete award record. Returns: PIID, full description, total
    obligation, recipient details, parent award info, latest transaction
    contract data (competition, set-aside, pricing type), period of
    performance, place of performance, NAICS hierarchy, PSC hierarchy,
    base and all options value, and sub-award totals. Award-level outlays and
    total_account_obligation are partial or lagged File C measures, not a
    reliable amount paid; compare with total_obligation for coverage.

    Accepts either a generated award id (CONT_AWD_*, CONT_IDV_*, ASST_NON_*,
    ASST_AGG_*) or the numeric internal database id from a prior response.

    Example generated_award_id format: CONT_AWD_N0002424C0085_9700_N0002421D0001_9700
    """
    if not isinstance(generated_award_id, str) or not generated_award_id.strip():
        raise UserInputError(
            "generated_award_id cannot be empty. Pass the generated_internal_id "
            "field from search_awards results (e.g. CONT_AWD_...)."
        )
    _validate_no_control_chars(generated_award_id, field="generated_award_id")
    award_id = generated_award_id.strip()
    # The API also accepts the numeric internal award id; anything else must
    # be a well-formed generated id. Before the round 10 audit this tool did
    # no format validation at all, so path metacharacters could walk the
    # request onto arbitrary API endpoints ('../references/toptier_agencies'
    # returned the agency list dressed up as award detail).
    # A bare contract number is looked up first.
    award_id, id_note = await _resolve_award_id(award_id, field="generated_award_id")
    result = _with_id_note(await _get(f"/api/v2/awards/{award_id}/"), id_note)
    return _add_note(result, "Award-level outlays and total_account_obligation come from File C. "
                     "They can be partial or lagged and do not establish the amount paid to the contractor. "
                     "Compare total_account_obligation with total_obligation for File C coverage.")


@mcp.tool(annotations={"title": "Get Transactions", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_transactions(
    generated_award_id: str,
    limit: int = 100,
    page: int = 1,
    sort: str = "action_date",
    order: Literal["asc", "desc"] = "asc",
) -> dict[str, Any]:
    """Fetch the full transaction (modification) history for an award.

    Every modification, option exercise, and de-obligation is a transaction.
    Modification number '0' is the original base award. Use to understand
    the full lifecycle of a contract including its descriptive text at each
    point in time.

    Returns per transaction: id, type, action_date, action_type,
    modification_number, description, federal_action_obligation.
    """
    limit = _clamp_limit(limit, cap=5000)
    award_id = _validate_award_id_or_numeric(generated_award_id, field="generated_award_id")
    page = _validate_page(page)
    return await _post(
        "/api/v2/transactions/",
        {
            "award_id": award_id,
            "limit": limit,
            "page": page,
            "sort": sort,
            "order": order,
        },
    )


@mcp.tool(annotations={"title": "Get Award Funding", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_award_funding(
    generated_award_id: str,
    limit: int = 50,
    page: int = 1,
    sort: str = "reporting_fiscal_date",
    order: Literal["asc", "desc"] = "desc",
) -> dict[str, Any]:
    """Fetch File C funding data for an award: federal account, object class, program activity.

    Shows which Treasury accounts, object classes, and program activities
    funded an award. File C can be partial or lagged; these rows do not
    establish the full award obligation or amount paid to the contractor.

    Sort fields: reporting_fiscal_date, account_title,
    transaction_obligated_amount, object_class.
    """
    limit = _clamp_limit(limit, cap=100)
    award_id = _validate_award_id_or_numeric(generated_award_id, field="generated_award_id")
    page = _validate_page(page)
    result = await _post(
        "/api/v2/awards/funding/",
        {
            "award_id": award_id,
            "limit": limit,
            "page": page,
            "sort": sort,
            "order": order,
        },
    )

    return _add_note(result, "File C funding can be partial or lagged; these rows are not the full "
                     "award obligation or amount paid. Compare with get_award_detail total_obligation "
                     "and total_account_obligation for coverage.")

@mcp.tool(annotations={"title": "Get IDV Children", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_idv_children(
    generated_idv_id: str,
    child_type: Literal["child_awards", "child_idvs", "grandchild_awards"] = "child_awards",
    limit: int = 50,
    page: int = 1,
    sort: str = "period_of_performance_start_date",
    order: Literal["asc", "desc"] = "desc",
) -> dict[str, Any]:
    """Fetch child awards (task/delivery orders) under an IDV.

    For a Multiple Award IDV, child_awards returns the task orders or delivery
    orders placed against it. For a parent IDV, child_idvs returns the
    downstream IDV structure. grandchild_awards walks the hierarchy.

    Field name differences from search_awards: children use 'piid' (not
    'Award ID'), 'obligated_amount' (not 'Award Amount'), and
    'generated_unique_award_id' (not 'generated_internal_id').

    An active vehicle can legitimately return zero children here:
    USASpending's award cross-linking has gaps. Treat an empty result as a
    reporting gap, not proof that no orders exist. Try get_idv_activity()
    on the same id. A search_awards call with keywords=['<IDV PIID>'] only
    finds orders whose description happens to cite the IDV, so it misses
    orders (often the largest) and is no proof of completeness.
    """
    limit = _clamp_limit(limit, cap=100)
    page = _validate_page(page)
    idv_id, id_note = await _resolve_idv_award_id(generated_idv_id, field="generated_idv_id")
    return _with_id_note(await _post(
        "/api/v2/idvs/awards/",
        {
            "award_id": idv_id,
            "type": child_type,
            "limit": limit,
            "page": page,
            "sort": sort,
            "order": order,
        },
    ), id_note)


# ---------------------------------------------------------------------------
# Workflow / convenience tools
# ---------------------------------------------------------------------------

_PIID_FIELDS = {
    "contract": [
        "Award ID", "Recipient Name", "Description",
        "Award Amount", "Start Date", "End Date",
        "Awarding Agency", "Awarding Sub Agency",
        "generated_internal_id",
    ],
    "idv": [
        "Award ID", "Recipient Name", "Description",
        "Award Amount", "Start Date", "Last Date to Order",
        "Awarding Agency", "Awarding Sub Agency",
        "generated_internal_id",
    ],
}


def _parent_idv_piid(generated_id: Any) -> str | None:
    """Parent IDV PIID from a contract's generated id.

    CONT_AWD_<piid>_<agency>_<parent piid>_<parent agency>; '-NONE-' means
    a standalone contract. IDV ids (CONT_IDV_<piid>_<agency>) have none.
    """
    if not isinstance(generated_id, str) or not generated_id.startswith("CONT_AWD_"):
        return None
    parts = generated_id.split("_")
    if len(parts) != 6 or parts[4] == "-NONE-":
        return None
    return parts[4]


async def _piid_search(filters: dict[str, Any], kind: str, limit: int) -> dict[str, Any]:
    group = "contracts" if kind == "contract" else "idvs"
    result = await _post(
        "/api/v2/search/spending_by_award/",
        {
            "subawards": False,
            "limit": limit,
            "page": 1,
            "sort": "Award Amount",
            "order": "desc",
            "filters": {**filters, "award_type_codes": AWARD_TYPE_GROUPS[group]},
            "fields": _PIID_FIELDS[kind],
        },
    )
    rows = result.get("results") or []
    for row in rows:
        if isinstance(row, dict):
            row["award_type"] = kind
            if kind == "contract":
                row["parent_idv_piid"] = _parent_idv_piid(row.get("generated_internal_id"))
    return {"rows": rows, "hasNext": bool((result.get("page_metadata") or {}).get("hasNext"))}


_PIID_AMBIGUOUS_HELP = (
    "Order numbers repeat under different parent IDVs, so identify the "
    "award by parent_idv_piid and Awarding Agency, or narrow with "
    "search_awards(award_ids=[...], awarding_agency=..., time window)."
)
_PIID_FUZZY_HELP = (
    "These are keyword "
    "matches (the term appears in the award's own PIID or description "
    "text), not lookups: an award's parent IDV is not searched, so "
    "orders under a vehicle are missing unless their description cites "
    "it. For a vehicle's orders use get_idv_activity() on the IDV."
)
_PIID_NONE_HELP = (
    "Try grants/loans/direct_payments via search_awards with the "
    "appropriate award_type parameter, or widen the time_period range."
)
# piids: at most this many contract numbers per call, looked up this many at a
# time (each still waits its turn with the USAspending pacer), and whatever has
# not finished after this many seconds comes back as "timed out".
_PIID_BATCH_MAX = 20
_PIID_BATCH_CONCURRENCY = 5
_PIID_BATCH_SECONDS = 45.0


async def _lookup_one_piid(piid: str, limit: int) -> dict[str, Any]:
    """lookup_piid for one contract number."""
    piid = (piid or "").strip()
    if len(piid) < 3:
        raise UserInputError(
            f"piid must be at least 3 characters (USASpending keyword search minimum). "
            f"Got {piid!r}."
        )
    _validate_no_control_chars(piid, field="piid")
    limit = _clamp_limit(limit, cap=100)

    # Exact pass. award_ids is an exact, case-sensitive match on the award's
    # own PIID (verified live 2026-10-10: 'gs00q14oadu108' finds nothing,
    # 'GS00Q14OADU108' finds the OASIS IDV), and PIIDs are stored uppercase.
    ids = list(dict.fromkeys([piid.upper(), piid]))
    counts = await _post("/api/v2/search/spending_by_award_count/", {"filters": {"award_ids": ids}})
    counted = counts.get("results") or {}
    n_contracts = int(counted.get("contracts") or 0)
    n_idvs = int(counted.get("idvs") or 0)
    if n_contracts or n_idvs:
        rows: list[dict[str, Any]] = []
        has_next = False
        for kind, n in (("contract", n_contracts), ("idv", n_idvs)):
            if n:
                found = await _piid_search({"award_ids": ids}, kind, limit)
                rows.extend(found["rows"])
                has_next = has_next or found["hasNext"]
        total = n_contracts + n_idvs
        kinds = [k for k, n in (("contract", n_contracts), ("idv", n_idvs)) if n]
        out: dict[str, Any] = {
            "match": "exact",
            "piid": piid.upper(),
            "award_type": kinds[0] if len(kinds) == 1 else "contract_and_idv",
            "exact_match_count": {"contracts": n_contracts, "idvs": n_idvs},
            "ambiguous": total > 1,
            "results": rows,
            "page_metadata": {"page": 1, "hasNext": has_next},
        }
        if total > 1:
            out["note"] = (
                f"Ambiguous: {total:,} awards have PIID {piid.upper()} exactly "
                f"({n_contracts:,} contracts, {n_idvs:,} IDVs); the largest are shown. "
                + _PIID_AMBIGUOUS_HELP
            )
        return out

    # No exact PIID: fall back to full-text keyword search, labeled fuzzy.
    rows = []
    has_next = False
    for kind in ("contract", "idv"):
        found = await _piid_search({"keywords": [piid]}, kind, limit)
        rows.extend(found["rows"])
        has_next = has_next or found["hasNext"]
    if rows:
        return {
            "match": "fuzzy",
            "piid": piid.upper(),
            "award_type": None,
            "exact_match_count": {"contracts": 0, "idvs": 0},
            "ambiguous": False,
            "results": rows,
            "page_metadata": {"page": 1, "hasNext": has_next},
            "note": f"No award has PIID {piid.upper()} exactly. " + _PIID_FUZZY_HELP,
        }

    return {
        "match": "none",
        "piid": piid.upper(),
        "award_type": None,
        "exact_match_count": {"contracts": 0, "idvs": 0},
        "ambiguous": False,
        "results": [],
        "message": f"No contracts or IDVs found matching '{piid}'. " + _PIID_NONE_HELP,
    }




@mcp.tool(annotations={"title": "Lookup PIID", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def lookup_piid(
    piid: str | None = None,
    piids: list[str] | None = None,
    limit: int = 5,
) -> dict[str, Any]:
    """Look up awards by their exact PIID, across contracts AND IDVs.

    Looks for awards whose own PIID is exactly this value (the award_ids
    filter), in both contracts and IDVs, and says how many share it.
    match='exact' rows are the awards themselves: an IDV PIID returns the
    IDV (award_type='idv'; its Award Amount is what was obligated on the IDV
    record itself, usually 0, so use get_idv_amounts() for the order total).
    PIIDs are not unique: task and delivery order numbers like '0001' repeat
    under different parent IDVs, so check 'ambiguous' and tell matches apart
    by parent_idv_piid and Awarding Agency.

    Only when nothing has that exact PIID does it fall back to keyword
    search, and those rows come back as match='fuzzy': keyword search
    matches the award's own PIID and its description text, NOT its parent
    IDV, so a vehicle PIID or prefix returns only orders whose description
    happens to cite it. For the orders under a vehicle use get_idv_activity()
    or get_idv_children() with the IDV's generated_internal_id; for a
    contracting-office prefix (N00024, W91CRB, FA8650) use search_awards
    keywords with a time window.

    limit applies to contracts and to IDVs separately. Use
    get_award_detail() with a returned generated_internal_id for the full
    record. Handy for enriching PRISM, Contract Court, or FPDS exports where
    you have a PIID but don't know whether it's a contract or IDV.

    To check a list of contract numbers, pass piids (up to 20) in one call
    instead of one call per number: each is looked up as above and answered
    in order under lookups, with a summary; one that fails or runs out of
    time gets its own error entry and the rest still answer.
    """
    if piids is not None:
        if piid is not None:
            raise UserInputError(
                "Use piid for one contract number or piids for several, not both."
            )
        limit = _clamp_limit(limit, cap=100)
        return await _lookup_piid_batch(piids, limit)
    if piid is None:
        raise UserInputError(
            "lookup_piid needs piid (one contract number) or piids "
            f"(a list of up to {_PIID_BATCH_MAX})."
        )
    return await _lookup_one_piid(piid, limit)


async def _lookup_piid_batch(piids: list[str], limit: int) -> dict[str, Any]:
    """lookup_piid for several contract numbers: in order, each on its own."""
    if not piids:
        raise UserInputError(
            "piids was passed as an empty list. Pass at least one contract number, "
            "or use piid for a single one."
        )
    if len(piids) > _PIID_BATCH_MAX:
        raise UserInputError(
            f"piids takes at most {_PIID_BATCH_MAX} contract numbers per call; "
            f"got {len(piids)}. Split the list across calls."
        )
    unique: list[str] = []
    seen: set[str] = set()
    for value in piids:
        cleaned = value.strip()
        key = cleaned.upper()
        if key in seen:
            continue
        seen.add(key)
        unique.append(cleaned)
    dropped = len(piids) - len(unique)

    gate = asyncio.Semaphore(_PIID_BATCH_CONCURRENCY)

    async def one(value: str) -> dict[str, Any]:
        async with gate:
            return await _lookup_one_piid(value, limit)

    tasks = [asyncio.create_task(one(v)) for v in unique]
    try:
        await asyncio.wait(tasks, timeout=_PIID_BATCH_SECONDS)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        # Let cancelled lookups unwind (release pacer slots) before answering.
        await asyncio.gather(*tasks, return_exceptions=True)

    lookups: list[dict[str, Any]] = []
    tally = {"exact": 0, "fuzzy": 0, "none": 0, "failed": 0, "timed_out": 0, "ambiguous": 0}
    notes: list[str] = []
    gov_errors: list[BaseException] = []

    def note_once(text: str) -> None:
        if text not in notes:
            notes.append(text)

    for value, task in zip(unique, tasks):
        label = value.upper()
        if task.cancelled():
            tally["timed_out"] += 1
            lookups.append({"piid": label, "error": "timed out; retry this number"})
            continue
        exc = task.exception()
        if exc is not None:
            tally["failed"] += 1
            if isinstance(exc, ToolError):
                text = str(exc)
                if isinstance(exc, GovernmentApiError):
                    gov_errors.append(exc)
            else:
                print(f"lookup_piid batch item failed: {type(exc).__name__}", file=sys.stderr)
                text = _tool_errors.unexpected_message(_SERVICE, "usaspending.gov")
            lookups.append({"piid": label, "error": text})
            continue
        answer = dict(task.result())
        match = answer.get("match")
        if match == "exact":
            tally["exact"] += 1
            if answer.get("ambiguous"):
                tally["ambiguous"] += 1
                note = answer.get("note")
                if isinstance(note, str) and note.endswith(_PIID_AMBIGUOUS_HELP):
                    answer["note"] = note[: -len(_PIID_AMBIGUOUS_HELP)].rstrip()
                    note_once(_PIID_AMBIGUOUS_HELP)
        elif match == "fuzzy":
            tally["fuzzy"] += 1
            note = answer.get("note")
            if isinstance(note, str) and note.endswith(_PIID_FUZZY_HELP):
                answer["note"] = f"No award has PIID {label} exactly; keyword matches shown."
                note_once(_PIID_FUZZY_HELP)
        else:
            tally["none"] += 1
            message = answer.get("message")
            if isinstance(message, str) and message.endswith(_PIID_NONE_HELP):
                answer["message"] = message[: -len(_PIID_NONE_HELP)].rstrip()
                note_once(_PIID_NONE_HELP)
        lookups.append({"piid": label, **answer})

    answered = len(unique) - tally["failed"] - tally["timed_out"]
    if answered == 0 and tally["timed_out"] == 0 and len(gov_errors) == len(unique):
        # Every lookup was refused or failed on the government's side: say so
        # as the call's own error, like a single lookup would.
        raise gov_errors[0]
    if tally["failed"] or tally["timed_out"]:
        # A partial answer: never kept at the edge, so a retry asks again.
        limit_edge_ttl(0)

    parts = [f"{tally['exact']} found"]
    if tally["fuzzy"]:
        parts.append(f"{tally['fuzzy']} with keyword matches only")
    parts.append(f"{tally['none']} not found")
    if tally["failed"]:
        parts.append(f"{tally['failed']} failed")
    if tally["timed_out"]:
        parts.append(f"{tally['timed_out']} timed out")
    summary = f"Looked up {len(unique)} contract number{'s' if len(unique) != 1 else ''}: " + ", ".join(parts) + "."
    if tally["ambiguous"]:
        summary += (
            f" {tally['ambiguous']} found number{'s are' if tally['ambiguous'] != 1 else ' is'} "
            "shared by several awards (ambiguous)."
        )
    if dropped:
        summary += f" {dropped} repeated number{'s' if dropped != 1 else ''} dropped."
    if tally["timed_out"]:
        summary += " Retry the timed-out numbers in another call."
    out: dict[str, Any] = {
        "summary": summary,
        "lookupCount": len(unique),
        "limit": limit,
        "lookups": lookups,
    }
    if notes:
        out["notes"] = notes
    return out


# ---------------------------------------------------------------------------
# Autocomplete tools
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "Autocomplete PSC", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def autocomplete_psc(search_text: str, limit: int = 10) -> dict[str, Any]:
    """Autocomplete lookup for Product/Service Codes (PSC).

    Use exact four-character codes ('R499', 'D302') or description keywords
    ('professional', 'application'). Returns matching PSC entries with
    code and description. Two-character families such as 'D3' can return
    no autocomplete matches even when their descendant codes exist.
    For partial PSC families or prefix expansion, use get_psc_filter_tree()
    instead: path='Service/D/D3/' lists the D3 descendants; start with
    path='Service/A/' to discover and drill into an AJ family.

    Minimum 2 characters required. Single-character queries return first-N
    alphabetical results from the upstream API (useless for matching) and
    empty strings return HTTP 400.
    """
    _validate_no_control_chars(search_text, field="search_text")
    search_text = (search_text or "").strip()
    if len(search_text) < 2:
        return {
            "results": [],
            "_note": "autocomplete_psc requires at least 2 characters; upstream API returns arbitrary first-N results otherwise.",
        }
    if len(search_text) > 200:
        raise UserInputError(
            f"search_text exceeds 200 chars (got {len(search_text)}). "
            f"Autocomplete is intended for prefix / keyword lookups."
        )
    limit = _clamp_limit(limit, cap=100)
    return await _post(
        "/api/v2/autocomplete/psc/",
        {"search_text": search_text, "limit": limit},
    )


@mcp.tool(annotations={"title": "Autocomplete NAICS", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def autocomplete_naics(
    search_text: str,
    limit: int = 10,
    exclude_retired: bool = True,
) -> dict[str, Any]:
    """Autocomplete lookup for NAICS codes.

    Accepts partial codes ('541') or keywords ('software'). Returns matching
    NAICS entries with code and description.

    Minimum 2 characters required. Short queries silently match substrings
    inside parenthetical notes (e.g. 'x' matches 'except') and produce
    nonsense results, so we require 2+ chars.

    exclude_retired defaults to True. The upstream NAICS taxonomy still
    returns codes retired in 2012/2017/2022; these are almost never what
    callers want. Set exclude_retired=False to include them.
    """
    _validate_no_control_chars(search_text, field="search_text")
    search_text = (search_text or "").strip()
    if len(search_text) < 2:
        return {
            "results": [],
            "_note": "autocomplete_naics requires at least 2 characters; upstream substring-matches into parenthetical notes otherwise.",
        }
    if len(search_text) > 200:
        raise UserInputError(
            f"search_text exceeds 200 chars (got {len(search_text)})."
        )
    limit = _clamp_limit(limit, cap=100)
    # Request the full 500-result upstream window when filtering retired codes
    # so high-retired-ratio queries don't starve below the requested limit.
    upstream_limit = 500 if exclude_retired else limit
    response = await _post(
        "/api/v2/autocomplete/naics/",
        {"search_text": search_text, "limit": upstream_limit},
    )
    if exclude_retired:
        results = response.get("results") or []
        current = [r for r in results if r.get("year_retired") is None]
        retired_count = len(results) - len(current)
        active = current[:limit]
        response["results"] = active
        omitted = len(current) - len(active)
        if len(results) >= upstream_limit and len(active) < limit:
            response["_note"] = (
                f"Filtered {retired_count} retired codes from the upstream {upstream_limit}-result "
                f"window. Upstream cap ({upstream_limit}) was reached before {limit} current codes "
                f"were found; additional matching current codes may exist beyond the upstream window. "
                "Narrow search_text to find specific codes, or pass exclude_retired=False to include retired codes."
            )
        else:
            response["_note"] = (
                f"Filtered {retired_count} retired codes from the fetched matches. "
                f"{omitted} additional current codes were omitted by limit={limit}. "
                "Increase limit to request more current matches. "
                "Pass exclude_retired=False to include retired codes."
            )
    return response


# ---------------------------------------------------------------------------
# Reference tools
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "List Toptier Agencies", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def list_toptier_agencies() -> dict[str, Any]:
    """List all top-tier federal agencies tracked by USASpending.

    Returns agency codes, names, abbreviations, and current-year budgetary
    resources. Use the returned 'toptier_code' values with get_agency_overview().
    """
    return await _get("/api/v2/references/toptier_agencies/")


def _normalize_toptier(toptier_code: str, *, field: str = "toptier_code") -> str:
    """Normalize a toptier agency code: strip, validate numeric, left-pad to
    3 digits, require 3-4 digits after padding.

    This is the single normalizer for all eight agency tools. Before the
    round 10 audit, get_agency_overview and get_agency_awards padded '97' to
    '097' while the other six agency tools rejected it, so the same input
    behaved differently across the family.
    """
    if toptier_code is None or not str(toptier_code).strip():
        raise UserInputError(
            f"{field} cannot be empty: pass a 3-4 digit numeric agency code "
            f"(e.g. '097' for DoD). Use list_toptier_agencies() to find valid codes."
        )
    code = str(toptier_code).strip()
    if not code.isdigit():
        raise UserInputError(
            f"{field}={toptier_code!r} must be a 3-4 digit numeric agency code "
            f"(e.g. '097' for DoD, '075' for HHS); shorter all-digit inputs are "
            f"zero-padded automatically. Use list_toptier_agencies() to find "
            f"valid codes."
        )
    code = code.zfill(3)
    if len(code) > 4:
        raise UserInputError(
            f"{field}={toptier_code!r} has too many digits: toptier codes are "
            f"a 3-4 digit numeric agency code (e.g. '097' for DoD, '075' for HHS)."
        )
    return code


def _validate_fiscal_year(fiscal_year: int) -> int:
    """Reject fiscal years outside the API's accepted window (2008 .. current FY)."""
    current = _current_fiscal_year()
    if fiscal_year < 2008:
        raise UserInputError(
            f"fiscal_year must be >= 2008 (USASpending data starts FY2008). Got {fiscal_year}."
        )
    if fiscal_year > current:
        raise UserInputError(
            f"fiscal_year must be <= {current} (current FY). Got {fiscal_year}."
        )
    return fiscal_year


@mcp.tool(annotations={"title": "Get Agency Overview", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_agency_overview(
    toptier_code: str,
    fiscal_year: int | None = None,
) -> dict[str, Any]:
    """Get descriptive information for an agency: name, mission, website,
    data notes and DEF codes. It has no dollar figures; for spending use
    get_agency_obligations_by_award_category() (split by award type) or
    get_agency_budgetary_resources() (obligations and outlays by year).

    toptier_code is the 3- or 4-digit agency code (e.g. '097' for DoD,
    '075' for HHS, '080' for NASA). Shorter inputs like '97' are left-padded
    to '097' automatically. Get valid codes via list_toptier_agencies().

    fiscal_year defaults to the last completed fiscal year, not the current
    one (USAspending's own default). The answer always carries fiscal_year.
    """
    code = _normalize_toptier(toptier_code)
    defaulted = fiscal_year is None
    fy = _last_completed_fiscal_year() if defaulted else _validate_fiscal_year(fiscal_year)
    result = await _get(f"/api/v2/agency/{code}/", params={"fiscal_year": str(fy)})
    return _echo_fiscal_year(result, fy, defaulted=defaulted)


@mcp.tool(annotations={"title": "Get Agency Awards", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_agency_awards(
    toptier_code: str,
    fiscal_year: int | None = None,
) -> dict[str, Any]:
    """Get one obligation total and transaction count for an agency's awards
    in a fiscal year.

    The total covers ALL award types together (contracts, IDVs, grants,
    loans, direct payments, other), so for most civilian agencies it is far
    larger than contract spending (VA FY2026: $313B here vs $84B contracts).
    For the split by award type use get_agency_obligations_by_award_category().
    toptier_code is auto-padded to 3 digits if a shorter numeric value is
    supplied.

    fiscal_year defaults to the last completed fiscal year, not the current
    one (USAspending's own default, which right after October 1 holds only a
    few days of data). The answer always carries fiscal_year.
    """
    code = _normalize_toptier(toptier_code)
    defaulted = fiscal_year is None
    fy = _last_completed_fiscal_year() if defaulted else _validate_fiscal_year(fiscal_year)
    result = await _get(f"/api/v2/agency/{code}/awards/", params={"fiscal_year": str(fy)})
    result = _add_note(result, _agency_dod_lag_note(code, fy))
    return _echo_fiscal_year(result, fy, defaulted=defaulted)


@mcp.tool(annotations={"title": "Get NAICS Details", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_naics_details(code: str) -> dict[str, Any]:
    """Get details for a NAICS code (2-6 digits).

    Returns the NAICS description, parent categories, and child subcategories
    if applicable.
    """
    if not code or not code.strip().isdigit():
        raise UserInputError(
            f"NAICS code must be numeric (2, 4, or 6 digits). Got {code!r}."
        )
    return await _get(f"/api/v2/references/naics/{code.strip()}/")


@mcp.tool(annotations={"title": "Get PSC Filter Tree", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_psc_filter_tree(
    path: str = "",
) -> dict[str, Any]:
    """Get the PSC hierarchy tree.

    Pass an empty path for the top-level. Drill down with paths like
    'Service/R/' to get the service professional services tree, or
    'Product/5' for product codes starting with 5.
    """
    # The drill-down path is interpolated into the URL: '/' is the legitimate
    # level separator, and spaces appear in top-level names like
    # 'Research and Development'. Reject control characters, '..' segments,
    # and any character outside the strict allowlist (including '?', '#', '%',
    # and '\\') so query/fragment injection and path traversal cannot occur.
    _validate_no_control_chars(path, field="path")
    if path and (".." in path or not _PSC_TREE_PATH_RE.fullmatch(path)):
        raise UserInputError(
            f"path={path!r} contains invalid URL path characters. "
            f"PSC tree paths look like 'Service/R', 'Product/5', or 'Research and Development'."
        )
    # P2 bug fix in 0.2.8: USASpending PSC filter tree endpoint requires
    # a trailing slash. Without it, the API returns HTTP 301 redirect.
    # Caught by round 6 live audit.
    endpoint = "/api/v2/references/filter_tree/psc/"
    if path:
        endpoint = f"{endpoint}{path.lstrip('/').rstrip('/')}/"
    return await _get(endpoint)


@mcp.tool(annotations={"title": "Get State Profile", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_state_profile(state_fips: str, year: str | int | None = None) -> dict[str, Any]:
    """Get the federal award totals for recipients located in a US state.

    Examples: '06' = California, '48' = Texas, '24' = Maryland, '51' = Virginia.
    Returns one summary: state name and code, total_prime_amount and
    total_prime_awards (all award types together), loan face value,
    award_amount_per_capita, total_outlays, and population / median household
    income (older Census vintages: see pop_year and mhi_year). It has no
    breakdown by agency, recipient or district; for those use
    spending_by_geography() or spending_by_category() with a time window.

    year: a fiscal year like 2026, 'all' (every year on file) or 'latest'
    (USAspending's own default: the current fiscal year to date, which right
    after October 1 holds only a few days of data). Defaults to the last
    completed fiscal year. The answer always carries fiscal_year.
    """
    if not state_fips or not state_fips.strip().isdigit() or len(state_fips.strip()) != 2:
        raise UserInputError(
            f"state_fips must be a 2-digit numeric FIPS code (e.g., '06' for CA, '51' for VA). "
            f"Got {state_fips!r}."
        )
    defaulted = year is None or not str(year).strip()
    if defaulted:
        year_str = str(_last_completed_fiscal_year())
    else:
        year_str = str(year).strip().lower()
        if year_str not in ("all", "latest"):
            year_str = str(_validate_fiscal_year(_parse_year_int(year_str, field="year")))
    result = await _get(f"/api/v2/recipient/state/{state_fips.strip()}/", params={"year": year_str})
    end = date(int(year_str), 9, 30) if year_str.isdigit() else _today()
    result = _add_note(result, _dod_lag_note(end, award_types=None))
    return _echo_fiscal_year(result, year_str, defaulted=defaulted, param="year")


def _parse_year_int(value: str, *, field: str) -> int:
    try:
        return int(value)
    except ValueError as exc:
        raise UserInputError(
            f"{field} must be a fiscal year like 2026, 'all', or 'latest'. Got {value!r}."
        ) from exc


# ===========================================================================
# v0.3 expansion: subawards, recipient depth, agency depth, award depth,
# transaction/geography/timeline search, IDV depth, autocomplete helpers,
# reference data, federal accounts.
# ===========================================================================


# ---------------------------------------------------------------------------
# Subawards (FFATA)
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "Search Subawards", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def search_subawards(
    award_id: str | None = None,
    sort: Literal["amount", "action_date", "subaward_number", "recipient_name", "description"] = "amount",
    order: Literal["asc", "desc"] = "desc",
    limit: int = 25,
    page: int = 1,
) -> dict[str, Any]:
    """Search FFATA subaward reports on USASpending.

    Returns the FFATA subaward records (subcontracts under prime contracts and
    subawards under prime grants). Complementary to the SAM.gov FFATA endpoints
    but expressed at the USASpending data model.

    award_id: optional generated_internal_id (CONT_AWD_..., ASST_NON_..., etc.)
    to scope subawards to a single prime award. If omitted, returns subawards
    across all primes for the page.

    Pagination uses page (1-indexed) and limit (1-100).
    """
    limit = _clamp_limit(limit, cap=100)
    page = _validate_page(page)
    payload: dict[str, Any] = {
        "sort": sort,
        "order": order,
        "limit": limit,
        "page": page,
    }
    id_note = None
    if award_id is not None:
        award_id = _validate_no_control_chars(award_id, field="award_id")
        if not award_id.strip():
            raise UserInputError("award_id cannot be empty whitespace; omit instead.")
        payload["award_id"], id_note = await _resolve_award_id(award_id, field="award_id")
    return _with_id_note(await _post("/api/v2/subawards/", payload), id_note)


@mcp.tool(annotations={"title": "Spending by Subaward Grouped", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def spending_by_subaward_grouped(
    time_period_start: str | None = None,
    time_period_end: str | None = None,
    award_type_codes: list[str] | None = None,
    awarding_agency: str | None = None,
    funding_agency: str | None = None,
    naics_codes: list[str | int] | None = None,
    psc_codes: list[str | int] | None = None,
    set_aside_type_codes: list[str | int] | None = None,
    def_codes: list[str | int] | None = None,
    program_numbers: list[str | int] | None = None,
    sort: str | None = None,
    order: Literal["asc", "desc"] = "desc",
    limit: int = 25,
    page: int = 1,
) -> dict[str, Any]:
    """Find matching prime awards and their cumulative FFATA report totals.

    Filters select prime records, but subaward_count and subaward_obligation
    cover all reported subawards under each prime, not just subaward actions
    within time_period_start/end. This ranking is not a fiscal-period
    subaward ranking. For dated reports, pass a returned
    award_generated_internal_id to search_subawards(award_id=...), read every
    page, and retain action_date values inside the desired period.

    sort accepts: award_id, subaward_count, award_generated_internal_id,
    subaward_obligation. (These differ from search_subawards, which sorts by
    amount/action_date/etc.) Anything else returns HTTP 400 from the API.

    page_metadata.hasNext is worked out here: the endpoint itself always
    says false, even with more pages. Rows include primes with no
    subawards (subaward_count 0). subaward_obligation sums FFATA reports,
    which can repeat cumulative amounts, so a subaward_to_award_ratio
    above 1 is a reporting artefact, not more subcontracting than the prime.

    program_numbers filters assistance awards by assistance listing (CFDA)
    number, e.g. ['93.778'] for Medicaid; omit award_type_codes or pass
    assistance codes (e.g. ['02', '03', '04', '05'] for grants, ['07', '08']
    for loans, ['06', '10'] for direct payments, ['09', '11'] for other).
    autocomplete_cfda() finds numbers by program name.
    """
    limit = _clamp_limit(limit, cap=100)
    page = _validate_page(page)
    _validate_no_control_chars(sort, field="sort")
    coerced_award_types = _coerce_code_list(award_type_codes, "award_type_codes")
    if coerced_award_types:
        coerced_award_types = [c.upper() for c in coerced_award_types]
    filters = _build_filters(
        award_type_codes=coerced_award_types,
        awarding_agency=awarding_agency,
        funding_agency=funding_agency,
        naics_codes=naics_codes,
        psc_codes=psc_codes,
        set_aside_type_codes=set_aside_type_codes,
        time_period_start=time_period_start,
        time_period_end=time_period_end,
        def_codes=def_codes,
        program_numbers=program_numbers,
    )
    has_real_filter = any(k for k in filters if k != "award_type_codes")
    if not has_real_filter:
        raise UserInputError(
            "spending_by_subaward_grouped requires at least one filter beyond award_type_codes. "
            "Typical: time_period_start + time_period_end, or awarding_agency, or naics_codes/psc_codes."
        )
    payload: dict[str, Any] = {
        "filters": filters,
        "limit": limit,
        "page": page,
        "order": order,
    }
    if sort:
        payload["sort"] = sort
    path = "/api/v2/search/spending_by_subaward_grouped/"
    result = await _post(path, payload)
    # Upstream hasNext is always false (verified live 2026-10-10: DHS
    # FY2026 page 2 at limit 5 returns 5 more primes, still hasNext false).
    # A full page means there may be more: ask for the single next row.
    rows = result.get("results") or []
    has_next = False
    if len(rows) >= limit:
        probe = await _post(path, {**payload, "limit": 1, "page": page * limit + 1})
        has_next = bool(probe.get("results"))
    meta = result.get("page_metadata") if isinstance(result.get("page_metadata"), dict) else {}
    result["page_metadata"] = {**meta, "page": page, "hasNext": has_next}
    periods = filters.get("time_period") or []
    window = "; ".join(f"{period['start_date']} through {period['end_date']}" for period in periods)
    scope = f" The requested filter window is {window}." if window else ""
    return _add_note(result, (
        "Filters select matching prime records. subaward_count and subaward_obligation "
        "are cumulative reported totals for those primes, not subaward actions limited "
        "to the requested date window; this is not a fiscal-period subaward ranking."
        + scope + " For dated results, pass award_generated_internal_id to "
        "search_subawards(award_id=...), read every page, and retain action_date values "
        "inside the desired period. FFATA reports may repeat cumulative amounts, so "
        "summing their reported amounts does not establish net new subcontract spending."
    ))


# ---------------------------------------------------------------------------
# Recipient depth
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "Search Recipients", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def search_recipients(
    keyword: str | None = None,
    award_type: Literal["all", "contracts", "grants", "loans", "direct_payments", "other"] = "all",
    sort: Literal["amount", "name", "duns", "uei"] = "amount",
    order: Literal["asc", "desc"] = "desc",
    limit: int = 25,
    page: int = 1,
) -> dict[str, Any]:
    """Search USASpending recipients (vendors and grantees) by keyword.

    Returns paginated recipients with their UEI, DUNS, name, and a recipient
    'id' hash for get_recipient_profile() and new_awards_over_time().
    For get_recipient_children(), use the UEI (or legacy DUNS) from the
    parent (-P) row, not a recipient hash.

    keyword can match recipient name, UEI, or DUNS. If omitted, returns the
    top recipients ranked by `sort`.
    """
    limit = _clamp_limit(limit, cap=100)
    page = _validate_page(page)
    keyword = _validate_no_control_chars(keyword, field="keyword")
    payload: dict[str, Any] = {
        "limit": limit,
        "page": page,
        "order": order,
        "sort": sort,
        "award_type": award_type,
    }
    if keyword and keyword.strip():
        payload["keyword"] = keyword.strip()
    result = await _post("/api/v2/recipient/", payload)
    return _add_note(result, "Recipient search amounts cover the trailing 12 months. Parent (-P) rows "
                     "include child (-C) rows; do not sum both levels. Recipient profiles use a separate "
                     "rollup and may differ from transaction-search totals or name matches.")


# Case-insensitive: the API accepts uppercase hex (verified live), and the
# lowercase-only version of this regex falsely rejected pasted uppercase
# hashes. We lowercase before sending so the wire format stays canonical.
_RECIPIENT_HASH_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-[CRP]$",
    re.IGNORECASE,
)


def _validate_recipient_hash(value: str, *, field: str = "recipient_hash") -> str:
    """USASpending recipient IDs look like '7fe0d08f-685f-...-R' (UUID + -C/-R/-P)."""
    if not value or not value.strip():
        raise UserInputError(f"{field} cannot be empty.")
    s = value.strip()
    if not _RECIPIENT_HASH_RE.match(s):
        raise UserInputError(
            f"{field}={value!r} is not a valid recipient hash. "
            f"Expected UUID format with -C/-R/-P suffix (e.g. "
            f"'7fe0d08f-685f-a9cc-f9f6-f9e6c6c20e22-R'). Use search_recipients() "
            f"to find the correct hash (its results carry it in the 'id' field; "
            f"autocomplete_recipient does not return hashes)."
        )
    # Canonical wire format: lowercase hex, uppercase level suffix.
    return s[:-1].lower() + s[-1].upper()


def _normalize_year(year: str | int | None, *, field: str = "year") -> str | None:
    """Coerce and validate the recipient 'year' query param: 2008..current FY,
    or the keywords 'all' and 'latest'. Returns None for None/blank so the
    param is omitted entirely."""
    if year is None:
        return None
    s = str(year).strip()
    if not s:
        return None
    lower = s.lower()
    if lower in ("all", "latest"):
        return lower
    return str(_validate_fiscal_year(_parse_year_int(s, field=field)))


@mcp.tool(annotations={"title": "Get Recipient Profile", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_recipient_profile(
    recipient_hash: str,
    year: str | int | None = None,
) -> dict[str, Any]:
    """Get full profile for a recipient by their USASpending hash.

    Returns recipient details: name, UEI, DUNS, business categories, location,
    parent (if any), and lifetime award totals. The hash is the 'id' field
    returned by search_recipients(). (autocomplete_recipient does NOT return
    hashes; it is a name lookup only.)

    year: optional 'all' or a fiscal year like 2026 (int or str both
    accepted). Default is 'latest' (trailing 12 months). Parent (-P) totals
    include their children. Profiles use a separate recipient rollup and can
    differ from transaction searches by recipient_name and award-type scope.
    """
    recipient_hash = _validate_recipient_hash(recipient_hash)
    params = {}
    year_str = _normalize_year(year)
    if year_str:
        params["year"] = year_str
    return await _get(f"/api/v2/recipient/{recipient_hash}/", params=params)


_UEI_RE = re.compile(r"^[A-Z0-9]{12}$", re.IGNORECASE)
_DUNS_RE = re.compile(r"^\d{9}$")


@mcp.tool(annotations={"title": "Get Recipient Children", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_recipient_children(
    uei_or_duns: str,
    year: str | int | None = None,
) -> dict[str, Any]:
    """Get the child recipients (subsidiaries) of a parent recipient.

    Pass the parent recipient's 12-character UEI (or legacy 9-digit DUNS).
    Do NOT pass a recipient hash: the /recipient/children/ endpoint is the
    one recipient endpoint keyed by UEI/DUNS, and it rejects hashes with
    HTTP 400. Get the UEI from search_recipients() results (the 'uei' field
    of the -P row) or from get_recipient_profile().

    Returns the child recipients, each with its own -C suffixed recipient_id
    hash usable with get_recipient_profile(). Useful for mapping corporate
    structures (e.g. Lockheed Martin parent -> all its subsidiaries).

    year: optional 'all', 'latest', or a fiscal year like 2026.

    The upstream endpoint returns a JSON array; it is wrapped here as
    {"results": [...], "total": N} to keep the dict-only response invariant.
    """
    if not uei_or_duns or not str(uei_or_duns).strip():
        raise UserInputError("uei_or_duns cannot be empty.")
    ident = str(uei_or_duns).strip()
    _validate_no_control_chars(ident, field="uei_or_duns")
    if _RECIPIENT_HASH_RE.match(ident):
        raise UserInputError(
            f"uei_or_duns={uei_or_duns!r} looks like a recipient hash. The "
            f"children endpoint takes a UEI or DUNS, not a hash (the API "
            f"rejects hashes with HTTP 400). Use search_recipients() and pass "
            f"the 'uei' field of the parent (-P) row instead."
        )
    if _DUNS_RE.match(ident):
        pass  # legacy 9-digit DUNS, send as-is
    elif _UEI_RE.match(ident):
        ident = ident.upper()  # UEIs are canonically uppercase
    else:
        raise UserInputError(
            f"uei_or_duns={uei_or_duns!r} is not a 12-character UEI or 9-digit "
            f"DUNS. Find the parent recipient's UEI via search_recipients()."
        )
    params = {}
    year_str = _normalize_year(year)
    if year_str:
        params["year"] = year_str
    # The endpoint returns a top-level JSON array (like /recipient/state/),
    # so this tool bypasses _get and wraps the array. Before the round 10
    # audit this call went through _get, whose dict-only guard would have
    # rejected every successful response; nobody noticed because the hash
    # validation above the call meant no request could ever succeed.
    return await _cached(
        "GET", f"/api/v2/recipient/children/{ident}/", _parse_recipient_children, params=params,
    )


def _parse_recipient_children(content: bytes) -> dict[str, Any]:
    data = _load_json(content)
    if isinstance(data, list):
        return {"results": data, "total": len(data)}
    if isinstance(data, dict):
        return data
    raise _unavailable("sent an unreadable response")


@mcp.tool(annotations={"title": "Autocomplete Recipient", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def autocomplete_recipient(
    search_text: str,
    limit: int = 10,
) -> dict[str, Any]:
    """Find recipient names by partial name or UEI/DUNS.

    This is a recipient-name lookup; it does not supply the recipient hash
    for get_recipient_profile() or new_awards_over_time(), and its UEI/DUNS
    fields may be null. Pass a returned name to search_recipients(): use
    its 'id' hash for profiles/trends, and the UEI (or legacy DUNS) from
    the parent (-P) row for get_recipient_children().
    """
    limit = _clamp_limit(limit, cap=500)
    search_text = _validate_no_control_chars(search_text, field="search_text") or ""
    if not search_text.strip():
        raise UserInputError("search_text cannot be empty.")
    payload = {"search_text": search_text.strip(), "limit": limit}
    return await _post("/api/v2/autocomplete/recipient/", payload)


@mcp.tool(annotations={"title": "List States", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def list_states() -> dict[str, Any]:
    """List all states with their FIPS codes and award totals.

    Returns the full list of US states/territories with FIPS codes you can
    pass to get_state_profile().

    The /recipient/state/ endpoint returns a JSON array (not an object). We
    wrap it in {"results": [...]} to keep the tool return type consistent
    with every other endpoint in this MCP.
    """
    return await _cached("GET", "/api/v2/recipient/state/", _parse_state_list)


def _parse_state_list(content: bytes) -> dict[str, Any]:
    data = _load_json(content)
    if isinstance(data, list):
        return {"results": data, "total": len(data)}
    if isinstance(data, dict):
        return data
    raise _unavailable("sent an unreadable response")


# ---------------------------------------------------------------------------
# Agency depth
# ---------------------------------------------------------------------------

def _validate_fy(fy: int | str | None, *, field: str = "fiscal_year") -> str | None:
    if fy is None:
        return None
    try:
        fy_int = int(str(fy).strip())
    except (TypeError, ValueError) as exc:
        raise UserInputError(f"{field} must be an int year like 2026. Got {fy!r}.") from exc
    current = _current_fiscal_year()
    # Cap at the CURRENT fiscal year. The old bound of current + 1 let a
    # guaranteed-to-fail year through: the API 422s anything above the
    # current FY ("Field 'fiscal_year' value '2027' is above max '2026'").
    if fy_int < 2017 or fy_int > current:
        raise UserInputError(
            f"{field}={fy_int} out of range. USASpending agency and federal "
            f"account profile data covers FY2017 through FY{current} "
            f"(the current fiscal year)."
        )
    return str(fy_int)


@mcp.tool(annotations={"title": "Get Agency Budgetary Resources", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_agency_budgetary_resources(toptier_code: str) -> dict[str, Any]:
    """Get an agency's budgetary resources by fiscal year.

    Returns agency budgetary resources, obligations and outlays for each
    fiscal year on file, plus government-wide budgetary resources and the
    agency's obligations by reported fiscal period. This endpoint does not
    provide a discretionary-versus-mandatory breakdown.
    """
    toptier_code = _normalize_toptier(toptier_code)
    return await _get(f"/api/v2/agency/{toptier_code}/budgetary_resources/")


@mcp.tool(annotations={"title": "Get Agency Sub-Agencies", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_agency_sub_agencies(
    toptier_code: str,
    fiscal_year: int | str | None = None,
    page: int = 1,
    limit: int = 25,
    order: Literal["asc", "desc"] = "desc",
    sort: Literal["name", "total_obligations", "transaction_count", "new_award_count"] = "total_obligations",
) -> dict[str, Any]:
    """List the subordinate (subtier) organizations of a toptier agency.

    Returns each sub-agency with its obligations, transaction count, and
    new-award count for the given fiscal year. Useful for finding the
    canonical subtier name to pass into search_awards() awarding_subagency.

    sort accepts name, total_obligations, transaction_count, or
    new_award_count (this endpoint has no outlay column; a former
    'total_outlays' option was rejected by the API with HTTP 400).

    fiscal_year defaults to the last completed fiscal year, not the current
    one (USAspending's own default, which right after October 1 holds only a
    few days of data). The answer always carries fiscal_year.
    """
    toptier_code = _normalize_toptier(toptier_code)
    defaulted = fiscal_year is None
    fy = str(_last_completed_fiscal_year()) if defaulted else _validate_fy(fiscal_year)
    page = _validate_page(page)
    limit = _clamp_limit(limit, cap=100)
    params: dict[str, Any] = {
        "page": str(page), "limit": str(limit), "order": order, "sort": sort, "fiscal_year": fy,
    }
    result = await _get(f"/api/v2/agency/{toptier_code}/sub_agency/", params=params)
    result = _add_note(result, _agency_dod_lag_note(toptier_code, fy))
    return _echo_fiscal_year(result, fy, defaulted=defaulted)


@mcp.tool(annotations={"title": "Get Agency Federal Accounts", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_agency_federal_accounts(
    toptier_code: str,
    fiscal_year: int | str | None = None,
    page: int = 1,
    limit: int = 25,
    order: Literal["asc", "desc"] = "desc",
    sort: Literal["name", "obligated_amount", "gross_outlay_amount"] = "obligated_amount",
) -> dict[str, Any]:
    """List the Treasury Account Symbols (federal accounts) used by an agency.

    Returns each federal account with its obligated amount and gross outlay
    for the given fiscal year. Useful for understanding how an agency's
    money flows through Treasury.

    fiscal_year defaults to the last completed fiscal year, not the current
    one (USAspending's own default, which right after October 1 holds only a
    few days of data). The answer always carries fiscal_year.
    """
    toptier_code = _normalize_toptier(toptier_code)
    defaulted = fiscal_year is None
    fy = str(_last_completed_fiscal_year()) if defaulted else _validate_fy(fiscal_year)
    page = _validate_page(page)
    limit = _clamp_limit(limit, cap=100)
    params: dict[str, Any] = {
        "page": str(page), "limit": str(limit), "order": order, "sort": sort, "fiscal_year": fy,
    }
    result = await _get(f"/api/v2/agency/{toptier_code}/federal_account/", params=params)
    return _echo_fiscal_year(result, fy, defaulted=defaulted)


@mcp.tool(annotations={"title": "Get Agency Object Classes", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_agency_object_classes(
    toptier_code: str,
    fiscal_year: int | str | None = None,
    page: int = 1,
    limit: int = 25,
    order: Literal["asc", "desc"] = "desc",
    sort: Literal["name", "obligated_amount", "gross_outlay_amount"] = "obligated_amount",
) -> dict[str, Any]:
    """List the object class breakdown (what an agency spends money on).

    Object classes are OMB categories: Personnel Compensation, Travel,
    Contractual Services, Equipment, Grants, etc. Useful for understanding
    what types of expenditures an agency makes.

    fiscal_year defaults to the last completed fiscal year, not the current
    one (USAspending's own default, which right after October 1 holds only a
    few days of data). The answer always carries fiscal_year.
    """
    toptier_code = _normalize_toptier(toptier_code)
    defaulted = fiscal_year is None
    fy = str(_last_completed_fiscal_year()) if defaulted else _validate_fy(fiscal_year)
    page = _validate_page(page)
    limit = _clamp_limit(limit, cap=100)
    params: dict[str, Any] = {
        "page": str(page), "limit": str(limit), "order": order, "sort": sort, "fiscal_year": fy,
    }
    result = await _get(f"/api/v2/agency/{toptier_code}/object_class/", params=params)
    return _echo_fiscal_year(result, fy, defaulted=defaulted)


@mcp.tool(annotations={"title": "Get Agency Program Activities", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_agency_program_activities(
    toptier_code: str,
    fiscal_year: int | str | None = None,
    page: int = 1,
    limit: int = 25,
    order: Literal["asc", "desc"] = "desc",
    sort: Literal["name", "obligated_amount", "gross_outlay_amount"] = "obligated_amount",
) -> dict[str, Any]:
    """List the program activities (specific programs) within an agency.

    Program activities are the specific named programs that obligate funds
    (e.g., 'Cybersecurity and Infrastructure Security Agency'). Useful for
    pinpointing which program funds a specific activity.

    fiscal_year defaults to the last completed fiscal year, not the current
    one (USAspending's own default, which right after October 1 holds only a
    few days of data). The answer always carries fiscal_year.
    """
    toptier_code = _normalize_toptier(toptier_code)
    defaulted = fiscal_year is None
    fy = str(_last_completed_fiscal_year()) if defaulted else _validate_fy(fiscal_year)
    page = _validate_page(page)
    limit = _clamp_limit(limit, cap=100)
    params: dict[str, Any] = {
        "page": str(page), "limit": str(limit), "order": order, "sort": sort, "fiscal_year": fy,
    }
    result = await _get(f"/api/v2/agency/{toptier_code}/program_activity/", params=params)
    return _echo_fiscal_year(result, fy, defaulted=defaulted)


@mcp.tool(annotations={"title": "Get Agency Obligations by Award Category", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_agency_obligations_by_award_category(
    toptier_code: str,
    fiscal_year: int | str | None = None,
) -> dict[str, Any]:
    """Get an agency's obligation breakdown by award category.

    Returns total obligated dollars split by category: contracts, IDVs, grants,
    loans, direct payments, other. Quick way to see what mix of award types
    an agency uses (heavy contractor agency vs grant-issuing agency vs mixed).
    For DoD ('097') a fiscal year whose last 90 days are not yet published
    (DoD's 90-day delay) carries a data_note saying the total is understated.

    fiscal_year defaults to the last completed fiscal year, not the current
    one (USAspending's own default, which right after October 1 holds only a
    few days of data). The answer always carries fiscal_year.
    """
    toptier_code = _normalize_toptier(toptier_code)
    defaulted = fiscal_year is None
    fy = str(_last_completed_fiscal_year()) if defaulted else _validate_fy(fiscal_year)
    result = await _get(
        f"/api/v2/agency/{toptier_code}/obligations_by_award_category/",
        params={"fiscal_year": fy},
    )
    result = _add_note(result, _agency_dod_lag_note(toptier_code, fy))
    return _echo_fiscal_year(result, fy, defaulted=defaulted)


# ---------------------------------------------------------------------------
# Award depth
# ---------------------------------------------------------------------------

_PSC_TREE_PATH_RE = re.compile(r"^[A-Za-z0-9_ /-]+$")
_GENERATED_AWARD_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _validate_generated_award_id(
    award_id: str, *, field: str = "award_id", allow_numeric_hint: bool = False,
) -> str:
    """Generated award IDs look like 'CONT_AWD_W912QR25C0022_9700_...' or
    'CONT_IDV_GS00Q14OADU131_4732_...' or 'ASST_NON_FA86502125028_097'.
    """
    if not award_id or not award_id.strip():
        raise UserInputError(f"{field} cannot be empty.")
    award_id = _validate_no_control_chars(award_id.strip(), field=field) or ""
    # These ids are interpolated into URL paths. Enforce a strict allowlist so
    # path traversal ('..', '/', '\\'), encoding ('%'), and query/fragment
    # injection ('?', '#') are rejected outright.
    if not _GENERATED_AWARD_ID_RE.fullmatch(award_id):
        raise UserInputError(
            f"{field}={award_id!r} contains invalid URL path characters. "
            f"Generated award ids may only contain letters, digits, '_', and '-'; "
            f"pass the id exactly as returned by search_awards()."
        )
    if not award_id.startswith(("CONT_AWD_", "CONT_IDV_", "ASST_NON_", "ASST_AGG_")):
        numeric_hint = " (or a numeric internal award id)" if allow_numeric_hint else ""
        raise UserInputError(
            f"{field}={award_id!r} is not a valid generated award id. "
            f"Expected prefix: CONT_AWD_, CONT_IDV_, ASST_NON_, or ASST_AGG_"
            f"{numeric_hint}. If you have a bare PIID, resolve it "
            f"first with lookup_piid() or find the generated_internal_id from search_awards() results."
        )
    return award_id


def _validate_award_id_or_numeric(value: str, *, field: str = "generated_award_id") -> str:
    """Accept a valid generated award id or a numeric internal database id."""
    if not isinstance(value, str) or not value.strip():
        raise UserInputError(f"{field} cannot be empty.")
    award_id = _validate_no_control_chars(value.strip(), field=field) or ""
    if award_id.isdigit():
        return award_id
    return _validate_generated_award_id(award_id, field=field, allow_numeric_hint=True)


@mcp.tool(annotations={"title": "Get Award Funding Rollup", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_award_funding_rollup(award_id: str) -> dict[str, Any]:
    """Get a rollup of an award's funding totals.

    Returns total transaction obligated amount, awarding agency count,
    funding agency count, and federal account count for a single award.
    Useful for a one-line summary of an award's funding picture.
    """
    award_id = _validate_award_id_or_numeric(award_id, field="award_id")
    result = await _post("/api/v2/awards/funding_rollup/", {"award_id": award_id})
    return _add_note(result, "File C funding can be partial or lagged; this rollup is not "
                     "the full award obligation or amount paid. Compare with "
                     "get_award_detail total_obligation for award obligations.")


@mcp.tool(annotations={"title": "Get Award Subaward Count", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_award_subaward_count(award_id: str) -> dict[str, Any]:
    """Count of subawards (FFATA subcontracts/subawards) reported on an award."""
    award_id = _validate_award_id_or_numeric(award_id, field="award_id")
    return await _get(f"/api/v2/awards/count/subaward/{award_id}/")


@mcp.tool(annotations={"title": "Get Award Federal Account Count", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_award_federal_account_count(award_id: str) -> dict[str, Any]:
    """Count of distinct federal accounts (TAS) funding an award."""
    award_id = _validate_award_id_or_numeric(award_id, field="award_id")
    return await _get(f"/api/v2/awards/count/federal_account/{award_id}/")


@mcp.tool(annotations={"title": "Get Award Transaction Count", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_award_transaction_count(award_id: str) -> dict[str, Any]:
    """Count of transactions (modifications) on an award."""
    award_id = _validate_award_id_or_numeric(award_id, field="award_id")
    return await _get(f"/api/v2/awards/count/transaction/{award_id}/")


@mcp.tool(annotations={"title": "Awards Last Updated", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def awards_last_updated() -> dict[str, Any]:
    """Get the timestamp of the last USASpending award data refresh.

    Use this to determine data freshness when comparing to other sources
    (SAM.gov Contract Awards API for example).
    """
    return await _get("/api/v2/awards/last_updated/")


# ---------------------------------------------------------------------------
# Search depth (transactions, geography, timeline)
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "Spending by Transaction", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def spending_by_transaction(
    award_type: Literal["contracts", "idvs", "grants", "loans", "direct_payments", "other"] = "contracts",
    keywords: list[str] | None = None,
    awarding_agency: str | None = None,
    funding_agency: str | None = None,
    recipient_uei: str | None = None,
    naics_codes: list[str | int] | None = None,
    program_numbers: list[str | int] | None = None,
    psc_codes: list[str | int] | None = None,
    set_aside_type_codes: list[str | int] | None = None,
    time_period_start: str | None = None,
    time_period_end: str | None = None,
    award_amount_min: float | None = None,
    award_amount_max: float | None = None,
    sort: str = "Action Date",
    order: Literal["asc", "desc"] = "desc",
    limit: int = 25,
    page: int = 1,
) -> dict[str, Any]:
    """Search at the transaction (modification) level.

    Unlike search_awards which returns one row per award, this returns one
    row per transaction (initial action plus every modification). Useful for
    tracking obligation events over time, ceiling adjustments, deobligations,
    and admin mods.

    recipient_uei is matched through the API's recipient text search (which
    covers name, UEI, and DUNS), so pass the plain 12-character UEI.

    Returns standard transaction fields: Action Date, Mod, Award ID,
    Action Type, Awarding Agency, Recipient Name.

    program_numbers filters assistance awards by assistance listing (CFDA)
    number, e.g. ['93.778'] for Medicaid; use it with award_type='grants',
    'loans', 'direct_payments', or 'other'. autocomplete_cfda() finds numbers
    by program name.
    """
    codes = _resolve_award_type(award_type)
    limit = _clamp_limit(limit, cap=100)
    page = _validate_page(page)
    _validate_no_control_chars(sort, field="sort")
    if award_amount_min is not None and award_amount_min < 0:
        raise UserInputError(
            f"award_amount_min must be >= 0. Got {award_amount_min}. "
            f"Negative minimums are silently ignored by USASpending and "
            f"return unfiltered results."
        )
    if award_amount_max is not None and award_amount_max < 0:
        raise UserInputError(
            f"award_amount_max must be >= 0. Got {award_amount_max}."
        )
    filters = _build_filters(
        keywords=keywords,
        award_type_codes=codes,
        awarding_agency=awarding_agency,
        funding_agency=funding_agency,
        recipient_uei=recipient_uei,
        naics_codes=naics_codes,
        program_numbers=program_numbers,
        psc_codes=psc_codes,
        set_aside_type_codes=set_aside_type_codes,
        time_period_start=time_period_start,
        time_period_end=time_period_end,
        award_amount_min=award_amount_min,
        award_amount_max=award_amount_max,
        award_type_param="award_type",
    )
    has_real_filter = any(k for k in filters if k != "award_type_codes")
    if not has_real_filter:
        raise UserInputError(
            "spending_by_transaction requires at least one filter beyond award_type. "
            "Typical: time_period_start + time_period_end, or awarding_agency, "
            "or recipient_uei, or keywords/naics_codes/psc_codes."
        )
    fields = [
        "Action Date", "Mod", "Award ID", "Action Type",
        "Awarding Agency", "Recipient Name", "Transaction Amount",
        "Transaction Description", "internal_id", "generated_internal_id",
    ]
    if sort not in fields:
        fields.append(sort)
    payload = {
        "filters": filters, "fields": fields,
        "sort": sort, "order": order, "limit": limit, "page": page,
    }
    result = await _post("/api/v2/search/spending_by_transaction/", payload)
    return _add_note(result, _dod_lag_note(
        _window_end(time_period_start, time_period_end),
        agencies=(awarding_agency, funding_agency), award_types=award_type,
    ))


@mcp.tool(annotations={"title": "Spending by Geography", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def spending_by_geography(
    scope: Literal["recipient_location", "place_of_performance"] = "place_of_performance",
    geo_layer: Literal["state", "county", "district"] = "state",
    award_type: Literal["contracts", "idvs", "grants", "loans", "direct_payments", "other", "all"] = "all",
    time_period_start: str | None = None,
    time_period_end: str | None = None,
    awarding_agency: str | None = None,
    funding_agency: str | None = None,
    naics_codes: list[str | int] | None = None,
    psc_codes: list[str | int] | None = None,
    def_codes: list[str | int] | None = None,
    program_numbers: list[str | int] | None = None,
) -> dict[str, Any]:
    """Geographic breakdown of spending.

    scope: 'recipient_location' (where the recipient is) or 'place_of_performance'
    (where the work happens).
    geo_layer: 'state', 'county', or 'district'.

    At least one filter is required. The API returns HTTP 500 on an empty
    filter set, so the requirement is enforced here with a clear error.

    program_numbers filters assistance awards by assistance listing (CFDA)
    number, e.g. ['93.778'] for Medicaid; use it with award_type='grants',
    'loans', 'direct_payments', or 'other'. autocomplete_cfda() finds numbers
    by program name.
    """
    codes = None if award_type == "all" else _resolve_award_type(award_type)
    filters = _build_filters(
        award_type_codes=codes,
        awarding_agency=awarding_agency,
        funding_agency=funding_agency,
        naics_codes=naics_codes,
        psc_codes=psc_codes,
        time_period_start=time_period_start,
        time_period_end=time_period_end,
        def_codes=def_codes,
        program_numbers=program_numbers,
        award_type_param="award_type",
    )
    # Same guard as search_awards. Unfiltered calls 500 upstream; award_type
    # alone is a scope, not a filter.
    has_real_filter = any(k for k in filters if k != "award_type_codes")
    if not has_real_filter:
        raise UserInputError(
            "spending_by_geography requires at least one filter beyond award_type. "
            "Typical: time_period_start + time_period_end, or awarding_agency, "
            "or naics_codes/psc_codes."
        )
    payload = {"filters": filters, "scope": scope, "geo_layer": geo_layer}
    result = await _post("/api/v2/search/spending_by_geography/", payload)
    return _add_note(result, _dod_lag_note(
        _window_end(time_period_start, time_period_end),
        agencies=(awarding_agency, funding_agency), award_types=award_type,
    ))


@mcp.tool(annotations={"title": "New Awards Over Time", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def new_awards_over_time(
    recipient_id: str,
    group: Literal["fiscal_year", "quarter", "month"] = "month",
    time_period_start: str | None = None,
    time_period_end: str | None = None,
) -> dict[str, Any]:
    """Pipeline trend of new awards to a recipient over time.

    REQUIRES recipient_id (the recipient hash with -P suffix for parent-level
    rollup, or -R for a single recipient). Returns counts of new awards
    grouped by month, quarter, or fiscal year.

    The endpoint rejects calls without recipient_id with HTTP 422, and it
    also requires a time_period. When you omit the dates, a default range
    covering all searchable data (2007-10-01 through 2099-09-30) is sent
    automatically.
    """
    recipient_id = _validate_recipient_hash(recipient_id, field="recipient_id")
    filters: dict[str, Any] = {"recipient_id": recipient_id}
    # The API requires filters.time_period (HTTP 422 "'filters|time_period'
    # is a required field" otherwise, verified live 2026-08-16), so always
    # send one, defaulting to the full searchable range.
    start = _validate_date(time_period_start, "time_period_start") if time_period_start else _EARLIEST_SEARCH_DATE
    end = _validate_date(time_period_end, "time_period_end") if time_period_end else "2099-09-30"
    if start > end:
        raise UserInputError(
            f"time_period_start ({start}) is after time_period_end ({end}). "
            f"Reverse the values or omit one."
        )
    filters["time_period"] = [{"start_date": start, "end_date": end}]
    # The upstream annual histogram uses calendar years but labels them
    # fiscal_year. Its quarter/month histograms correctly use federal FYs.
    # Counts are exact distinct award_ids, each with one date_signed, so
    # fiscal quarters partition these new awards without double counting.
    source_group = "quarter" if group == "fiscal_year" else group
    payload = {"group": source_group, "filters": filters}
    result = await _post("/api/v2/search/new_awards_over_time/", payload)
    if group == "fiscal_year":
        rows = result.get("results")
        by_year: dict[str, int] = {}
        if isinstance(rows, list):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                tp = row.get("time_period")
                year = tp.get("fiscal_year") if isinstance(tp, dict) else None
                count = row.get("new_award_count_in_period")
                if year is not None and isinstance(count, (int, float)):
                    year_key = str(year)
                    by_year[year_key] = by_year.get(year_key, 0) + int(count)
        result = {
            **result,
            "group": "fiscal_year",
            "results": [
                {"new_award_count_in_period": by_year[year],
                 "time_period": {"fiscal_year": year}}
                for year in sorted(by_year, key=lambda y: (0, int(y)) if y.isdigit() else (1, y))
            ],
        }
    result = _add_note(result, _dod_lag_note(end, award_types=None))
    if isinstance(result, dict):
        result["time_period_note"] = (
            "Buckets use federal fiscal years (October through September): month 1 "
            "is October, month 12 is September; quarter 1 is October-December. "
            "Only the requested date window is included, so a fiscal-year bucket "
            "can represent a partial year."
        )
    return result


# ---------------------------------------------------------------------------
# IDV depth
# ---------------------------------------------------------------------------

def _validate_idv_award_id(award_id: str, *, field: str = "award_id") -> str:
    """IDV-specific endpoints require CONT_IDV_ prefix."""
    award_id = _validate_generated_award_id(award_id, field=field)
    if not award_id.startswith("CONT_IDV_"):
        raise UserInputError(
            f"{field}={award_id!r} is not an IDV award id (CONT_IDV_*). "
            f"This endpoint is IDV-only. For non-IDV contracts use the awards "
            f"endpoints instead."
        )
    return award_id


# A bare PIID such as 'GS00Q14OADU131': letters, digits and dashes with at
# least one digit, so a word like 'bogus' still gets the generated-id error.
_BARE_PIID = re.compile(r"^(?=.*\d)[A-Za-z0-9-]{5,50}$")


async def _resolve_idv_award_id(award_id: str, *, field: str = "award_id") -> tuple[str, str | None]:
    """Accept the IDV ids AI clients actually send, not only CONT_IDV_*.

    The Claude directory showed get_idv_amounts failing on about a third of
    calls (Nov 2026): clients passed the numeric internal_id that lookup_piid
    lists first, or the bare PIID. USAspending's IDV endpoints accept the
    numeric id as-is (verified live 2026-11-03), and a bare PIID is resolved
    to its IDV through the same exact award_ids search lookup_piid uses.
    Returns the id to send and a note when the id was resolved.
    """
    if not isinstance(award_id, str) or not award_id.strip():
        raise UserInputError(f"{field} cannot be empty.")
    raw = _validate_no_control_chars(award_id.strip(), field=field) or ""
    if raw.isdigit():
        return raw, None
    if raw.upper().startswith(("CONT_", "ASST_")) or not _BARE_PIID.match(raw):
        if raw.lower().startswith("cont_idv_") and not raw.startswith("CONT_IDV_"):
            raw = raw.upper()
        return _validate_idv_award_id(raw, field=field), None
    piid = raw.upper()
    found = await _piid_search({"award_ids": list(dict.fromkeys([piid, raw]))}, "idv", 5)
    ids = [r.get("generated_internal_id") for r in found["rows"] if isinstance(r, dict)]
    ids = [i for i in ids if isinstance(i, str) and i.startswith("CONT_IDV_")]
    if len(ids) == 1:
        return ids[0], f"{field}={raw!r} is a PIID; answered for its IDV {ids[0]}."
    if not ids:
        raise UserInputError(
            f"{field}={raw!r} is not an IDV PIID or a generated IDV id (CONT_IDV_*). "
            f"If it is a contract or task order, use lookup_piid() and the awards "
            f"endpoints instead."
        )
    raise UserInputError(
        f"{field}={raw!r} matches {len(ids)}{'+' if found['hasNext'] else ''} IDVs: "
        f"{', '.join(ids)}. Pass the one you mean."
    )


async def _resolve_award_id(award_id: str, *, field: str) -> tuple[str, str | None]:
    """Accept a bare contract number where a generated award id is expected.

    It is resolved only when exactly one contract or IDV carries that number:
    order numbers repeat under different parents, so several matches are listed
    for the caller to choose from, never guessed. Returns the id to send and a
    note when it was resolved.
    """
    raw = _validate_no_control_chars(award_id.strip(), field=field) or ""
    if (raw.isdigit() or raw.upper().startswith(("CONT_", "ASST_"))
            or not _BARE_PIID.match(raw)):
        return _validate_award_id_or_numeric(raw, field=field), None
    ids = list(dict.fromkeys([raw.upper(), raw]))
    matches: list[dict[str, Any]] = []
    more = False
    for kind in ("contract", "idv"):
        found = await _piid_search({"award_ids": ids}, kind, 10)
        matches += [r for r in found["rows"]
                    if isinstance(r, dict) and r.get("generated_internal_id")]
        more = more or found["hasNext"]
        if len(matches) > 1 or more:
            break  # already ambiguous: don't spend another government call
    if len(matches) == 1 and not more:
        only = _validate_generated_award_id(matches[0]["generated_internal_id"], field=field)
        return only, f"{field}={raw!r} is a contract number; answered for its award {only}."
    if not matches:
        raise UserInputError(
            f"USAspending has no award with the contract number {raw!r}. Check it with lookup_piid(), or for a grant or loan use "
            f"search_awards() and pass the generated_internal_id it returns."
        )
    listed = "; ".join(
        f"{r['generated_internal_id']} ({r.get('Recipient Name') or 'recipient not given'}, "
        f"{r.get('Awarding Agency') or 'agency not given'})" for r in matches
    )
    raise UserInputError(
        f"{field}={raw!r} is not a valid generated award id on its own: it matches "
        f"{'at least ' if more else ''}{len(matches)} awards. Pass the id of the one you "
        f"mean: {listed}."
    )


def _with_id_note(result: Any, note: str | None) -> Any:
    if note and isinstance(result, dict):
        result["award_id_note"] = note
    return result


@mcp.tool(annotations={"title": "Get IDV Amounts", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_idv_amounts(award_id: str) -> dict[str, Any]:
    """Top-line amounts for an Indefinite Delivery Vehicle (IDV).

    Returns child IDV count, child award count, child award total obligation,
    and base/option values rolled up across all task/delivery orders under
    the IDV. Pass a CONT_IDV_* generated_internal_id.
    """
    award_id, id_note = await _resolve_idv_award_id(award_id)
    result = _with_id_note(await _get(f"/api/v2/idvs/amounts/{award_id}/"), id_note)
    return _add_note(result, "Child award obligations and option values describe reported "
                     "contracts; child account obligations and outlays come from File C "
                     "and can be partial or lagged. File C outlays do not establish the "
                     "amount paid to each contractor.")


@mcp.tool(annotations={"title": "Get IDV Funding", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_idv_funding(
    award_id: str,
    sort: Literal["reporting_fiscal_date", "transaction_obligated_amount", "piid"] = "reporting_fiscal_date",
    order: Literal["asc", "desc"] = "desc",
    limit: int = 25,
    page: int = 1,
) -> dict[str, Any]:
    """List File C funding records associated with an IDV.

    Rows can identify the IDV itself as well as associated awards; they are
    not a complete list of child orders. File C coverage can be partial or
    lagged and does not establish the full child-order obligation or amount
    paid. Use get_idv_amounts() for reported child-order obligation totals
    and get_idv_activity() or get_idv_children() for child-order records.
    """
    limit = _clamp_limit(limit, cap=100)
    page = _validate_page(page)
    award_id, id_note = await _resolve_idv_award_id(award_id)
    payload = {
        "award_id": award_id, "sort": sort, "order": order,
        "limit": limit, "page": page,
    }
    result = _with_id_note(await _post("/api/v2/idvs/funding/", payload), id_note)
    return _add_note(result, "File C funding records associated with this IDV can be partial "
                     "or lagged; they do not establish the full child-order obligation or "
                     "amount paid. Use get_idv_amounts for child-order obligation totals.")


@mcp.tool(annotations={"title": "Get IDV Funding Rollup", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_idv_funding_rollup(award_id: str) -> dict[str, Any]:
    """Funding rollup totals for an IDV (single dict, not paginated)."""
    award_id, id_note = await _resolve_idv_award_id(award_id)
    result = _with_id_note(await _post("/api/v2/idvs/funding_rollup/", {"award_id": award_id}), id_note)
    return _add_note(result, "File C funding can be partial or lagged; this rollup is not "
                     "the full child-order obligation or amount paid. Compare with "
                     "get_idv_amounts for child-order obligation totals.")


@mcp.tool(annotations={"title": "Get IDV Activity", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_idv_activity(
    award_id: str,
    hide_edge_cases: bool = False,
    limit: int = 25,
    page: int = 1,
) -> dict[str, Any]:
    """List child task/delivery orders awarded under an IDV.

    Results are ALWAYS sorted by obligated amount, descending; the endpoint
    accepts no sort or order parameters. (Earlier releases exposed sort/order
    here, but the API silently ignored them: the advertised default of
    period_of_performance_start_date was never the actual ordering. Round 10
    audit finding.) For date-ordered children use get_idv_children(), whose
    endpoint does honor sort/order.

    hide_edge_cases=True filters out child awards missing obligated/awarded
    amounts or end dates.
    """
    limit = _clamp_limit(limit, cap=100)
    page = _validate_page(page)
    award_id, id_note = await _resolve_idv_award_id(award_id)
    payload = {
        "award_id": award_id, "hide_edge_cases": hide_edge_cases,
        "limit": limit, "page": page,
    }
    return _with_id_note(await _post("/api/v2/idvs/activity/", payload), id_note)


# ---------------------------------------------------------------------------
# Autocomplete helpers
# ---------------------------------------------------------------------------

def _autocomplete_payload(search_text: str, limit: int) -> dict[str, Any]:
    search_text = _validate_no_control_chars(search_text, field="search_text") or ""
    if not search_text.strip():
        raise UserInputError("search_text cannot be empty.")
    return {"search_text": search_text.strip(), "limit": _clamp_limit(limit, cap=500)}


@mcp.tool(annotations={"title": "Autocomplete Awarding Agency", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def autocomplete_awarding_agency(search_text: str, limit: int = 10) -> dict[str, Any]:
    """Find awarding agency names by partial match.

    USASpending search filters require the EXACT awarding agency name
    (slugs return zero). Use this to resolve a partial name to the canonical
    one before passing to search_awards() awarding_agency parameter.
    """
    return await _post("/api/v2/autocomplete/awarding_agency/", _autocomplete_payload(search_text, limit))


@mcp.tool(annotations={"title": "Autocomplete Funding Agency", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def autocomplete_funding_agency(search_text: str, limit: int = 10) -> dict[str, Any]:
    """Find funding agency names by partial match (companion to awarding agency)."""
    return await _post("/api/v2/autocomplete/funding_agency/", _autocomplete_payload(search_text, limit))


@mcp.tool(annotations={"title": "Autocomplete CFDA", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def autocomplete_cfda(search_text: str, limit: int = 10) -> dict[str, Any]:
    """Find CFDA (Catalog of Federal Domestic Assistance) program numbers
    by partial title or program number. CFDA codes are used in grants."""
    return await _post("/api/v2/autocomplete/cfda/", _autocomplete_payload(search_text, limit))


@mcp.tool(annotations={"title": "Autocomplete Glossary", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def autocomplete_glossary(search_text: str, limit: int = 10) -> dict[str, Any]:
    """Find glossary terms (acquisition + spending vocabulary) by partial match."""
    return await _post("/api/v2/autocomplete/glossary/", _autocomplete_payload(search_text, limit))


# ---------------------------------------------------------------------------
# Reference data
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "Get Award Types Reference", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_award_types_reference() -> dict[str, Any]:
    """Return the full mapping of award type codes to descriptions.

    Returns the canonical reference: contracts (A=BPA Call, B=Purchase Order,
    C=Delivery Order, D=Definitive Contract), IDVs, grants, loans, etc.
    Authoritative source if you're unsure what a code letter means.
    """
    return await _get("/api/v2/references/award_types/")


@mcp.tool(annotations={"title": "Get DEF Codes Reference", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_def_codes_reference() -> dict[str, Any]:
    """Return all Disaster Emergency Fund (DEFC) codes with public laws.

    DEFCs are used to filter awards funded by specific supplemental
    appropriations (COVID-19, IIJA, IRA, etc.).
    """
    return await _get("/api/v2/references/def_codes/")


@mcp.tool(annotations={"title": "Get Glossary", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_glossary(
    page: int = 1,
    limit: int = 50,
) -> dict[str, Any]:
    """Get the full USASpending glossary of acquisition + spending terms."""
    page = _validate_page(page)
    limit = _clamp_limit(limit, cap=500)
    return await _get("/api/v2/references/glossary/", params={"page": str(page), "limit": str(limit)})


@mcp.tool(annotations={"title": "Get Submission Periods", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_submission_periods() -> dict[str, Any]:
    """List the reporting calendar and submission/certification deadlines.

    Returns available fiscal reporting periods and their scheduled start,
    due, certification and reveal dates. These are global calendar periods,
    not records of when individual agencies actually submitted or certified
    data. A listed period does not establish complete agency data coverage.
    """
    result = await _get("/api/v2/references/submission_periods/")
    return _add_note(result, "These are reporting-calendar periods and submission/certification "
                     "deadlines, not records of when individual agencies actually submitted "
                     "or certified data. A listed period does not establish complete agency "
                     "data coverage.")


# ---------------------------------------------------------------------------
# Federal accounts
# ---------------------------------------------------------------------------

_TAS_RE = re.compile(r"^[\w\-]+$")


def _validate_tas(tas: str, *, field: str = "account_code") -> str:
    if not tas or not tas.strip():
        raise UserInputError(f"{field} cannot be empty.")
    s = tas.strip()
    if not _TAS_RE.match(s):
        raise UserInputError(
            f"{field}={tas!r} contains invalid characters. Treasury account "
            f"symbols look like '097-0100' or similar alphanumeric/hyphen."
        )
    return s


@mcp.tool(annotations={"title": "List Federal Accounts", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def list_federal_accounts(
    keyword: str | None = None,
    fiscal_year: int | str | None = None,
    sort: dict[str, str] | None = None,
    page: int = 1,
    limit: int = 25,
) -> dict[str, Any]:
    """List Treasury federal accounts (TAS) with budgetary resources.

    keyword filters by account name or AID. fiscal_year controls the reported
    budgetary-resource values, not which account rows are included. When
    omitted, the source uses its latest available fiscal year, which may
    differ from the current fiscal year; check the returned fy value.
    sort is a dict like {'field':'budgetary_resources','direction':'desc'}.
    """
    page = _validate_page(page)
    limit = _clamp_limit(limit, cap=100)
    keyword = _validate_no_control_chars(keyword, field="keyword")
    fy = _validate_fy(fiscal_year)
    payload: dict[str, Any] = {"page": page, "limit": limit}
    if keyword and keyword.strip():
        payload["keyword"] = keyword.strip()
    if fy:
        payload["filters"] = {"fy": fy}
    if sort:
        payload["sort"] = sort
    try:
        return await _post("/api/v2/federal_accounts/", payload)
    except RuntimeError as exc:
        # A normal current-FY request can precede source reporting availability.
        # Only the authoritative available-year rejection is an anticipated
        # tool error; keep unrelated failures on their existing path.
        source_error = exc.__cause__
        if fy and isinstance(source_error, httpx.HTTPStatusError) and source_error.response.status_code == 400:
            try:
                source_body = source_error.response.json()
            except ValueError:
                source_body = None
            detail = source_body.get("detail") if isinstance(source_body, dict) else None
            if isinstance(detail, str) and re.fullmatch(
                r"Field 'filters' is outside valid values \[(?:'\d{4}'(?:, )?)+\]", detail,
            ):
                available = re.findall(r"'(\d{4})'", detail)
                if fy not in available:
                    raise ToolError(
                        f"USAspending has no federal account data for fiscal year {fy}; "
                        f"it has {', '.join(available)}. "
                        "Omit fiscal_year to get the latest year it has, "
                        "and check the returned fy before reading its resource values."
                    ) from exc
        raise


@mcp.tool(annotations={"title": "Get Federal Account Detail", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_federal_account_detail(account_code: str) -> dict[str, Any]:
    """Get an individual federal account's metadata + budgetary resources."""
    account_code = _validate_tas(account_code)
    return await _get(f"/api/v2/federal_accounts/{account_code}/")


@mcp.tool(annotations={"title": "Get Federal Account Object Classes", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_federal_account_object_classes(account_code: str) -> dict[str, Any]:
    """Get the object class breakdown of obligations for a federal account.

    IMPORTANT: the returned obligations are CUMULATIVE across all reported
    fiscal years (FY2017 onward, the DATA Act window), not a single year.
    They are NOT comparable to get_federal_account_fy_snapshot(), which is
    single-year (verified live: account 021-0725 summed to $3.38B here vs
    $0.42B obligated in its FY2024 snapshot). The upstream endpoint has no
    year control: a fiscal_year body parameter is accepted but ignored, so
    none is exposed here.

    Note: this endpoint requires POST (not GET like the other federal account
    sub-endpoints). Live audit caught this; the body is empty.
    """
    account_code = _validate_tas(account_code)
    result = await _post(f"/api/v2/federal_accounts/{account_code}/object_classes/total/", {})
    if isinstance(result, dict) and not (result.get("results") or []):
        result = _add_note(
            result,
            f"No object class rows were returned for account_code={account_code!r}. "
            f"Verify that the account exists with get_federal_account_detail(account_code={account_code!r}).",
        )
    return result


_PROGRAM_ACTIVITIES_MAX_PAGES = 5
_PROGRAM_ACTIVITIES_BUDGET_SECONDS = 25.0


@mcp.tool(annotations={"title": "Get Federal Account Program Activities", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_federal_account_program_activities(
    account_code: str,
    fiscal_year: int | str | None = None,
) -> dict[str, Any]:
    """List program activity codes and names associated with a federal account.

    The source lists distinct programs across all reported fiscal years; it
    has no fiscal-year filter and includes no dollar amounts. fiscal_year is
    retained for compatibility, but does not filter this list. The response
    explicitly discloses any requested year that was not applied.

    Retrieves up to 5 source pages internally (up to 500 records, subject to a
    25-second wall-clock budget) and reports whether the list is complete. For
    single-year account resources and obligations, use
    get_federal_account_fy_snapshot with the numeric account_id returned by
    list_federal_accounts. get_agency_program_activities provides fiscal-year
    program amounts for an agency, not for this individual federal account.
    """
    account_code = _validate_tas(account_code)
    fy = _validate_fy(fiscal_year)
    results: list[dict[str, Any]] = []
    first: dict[str, Any] | None = None
    metadata: dict[str, Any] = {}
    complete = False
    stopped_for_time_budget = False
    pages_retrieved = 0
    started = time.monotonic()
    for page in range(1, _PROGRAM_ACTIVITIES_MAX_PAGES + 1):
        if page > 1 and (time.monotonic() - started) >= _PROGRAM_ACTIVITIES_BUDGET_SECONDS:
            stopped_for_time_budget = True
            break
        part = await _get(
            f"/api/v2/federal_accounts/{account_code}/program_activities/",
            params={"page": page, "limit": 100},
        )
        part_results = part.get("results") if isinstance(part, dict) else None
        if not isinstance(part_results, list):
            if first is None:
                return part
            break
        pages_retrieved = page
        if first is None:
            first = part
        results.extend(part_results)
        raw_meta = part.get("page_metadata")
        metadata = raw_meta if isinstance(raw_meta, dict) else {}
        if not metadata.get("hasNext"):
            complete = True
            break
    assert first is not None
    result = {**first, "results": results}
    if pages_retrieved > 1 or not complete:
        first_meta = first.get("page_metadata")
        base_meta = first_meta if isinstance(first_meta, dict) else {}
        result["page_metadata"] = {
            **base_meta, "page": 1, "limit": len(results),
            "next": None if complete else metadata.get("next"),
            "hasNext": not complete,
        }
    result.update(
        requested_fiscal_year=fy,
        fiscal_year_filter_applied=False,
        program_activity_scope="all_reported_fiscal_years",
        program_activity_list_complete=complete,
        source_pages_retrieved=pages_retrieved,
    )
    if stopped_for_time_budget:
        result["stopped_for_time_budget"] = True
    note = (
        "Program activity codes and names span all reported fiscal years; "
        "this source does not filter by fiscal year or return program dollar amounts. "
    )
    if fy:
        note += f"The requested FY{fy} was not applied to this list. "
    if complete:
        note += f"The complete source list contains {len(results)} records. "
    elif stopped_for_time_budget:
        note += (
            f"Only partial source pages ({pages_retrieved}) were retrieved before "
            f"the {int(_PROGRAM_ACTIVITIES_BUDGET_SECONDS)}-second time budget was reached; "
            "the list is incomplete. "
        )
    else:
        note += (
            f"Only partial source pages were retrieved (capped at "
            f"{_PROGRAM_ACTIVITIES_MAX_PAGES} pages / {_PROGRAM_ACTIVITIES_MAX_PAGES * 100} records); "
            "the list is incomplete. "
        )
    if not results:
        note += (
            f"No program activities were returned for account_code={account_code!r}; "
            f"verify that the account exists with get_federal_account_detail(account_code={account_code!r}). "
        )
    note += (
        "For single-year account resources and obligations, use "
        "get_federal_account_fy_snapshot with the numeric account_id from "
        "list_federal_accounts. get_agency_program_activities returns "
        "fiscal-year amounts for the whole agency, not this account."
    )
    return _add_note(result, note)


@mcp.tool(annotations={"title": "Get Federal Account Fiscal Year Snapshot", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_federal_account_fy_snapshot(
    account_id: int | str,
    fiscal_year: int | str | None = None,
) -> dict[str, Any]:
    """Get a single-fiscal-year snapshot of a federal account's resources.

    Important: this endpoint takes the numeric `account_id` (e.g. 4595), NOT
    the alphanumeric `account_number` (e.g. "027-5183") used by the other
    federal-account endpoints. The list_federal_accounts response includes
    both fields per record. Pass the integer account_id here.
    """
    aid = str(account_id).strip()
    if not aid:
        raise UserInputError("account_id cannot be empty.")
    if not aid.isdigit():
        raise UserInputError(
            f"account_id={account_id!r} must be a positive numeric integer ID (e.g. 4595). "
            f"This endpoint differs from get_federal_account_detail which takes "
            f"the alphanumeric account_number. Pull both fields from "
            f"list_federal_accounts and pass the right one to each tool."
        )
    fy = _validate_fy(fiscal_year)
    if fy:
        result = await _get(f"/api/v2/federal_accounts/{aid}/fiscal_year_snapshot/{fy}/")
        if isinstance(result, dict) and not result:
            result = _add_note(
                dict(result),
                f"No fiscal year snapshot data was returned for account_id={aid} in FY{fy}. "
                f"USAspending may not have published FY{fy} snapshot data yet or the account "
                f"had no reported activity in FY{fy}. Omit fiscal_year to retrieve the latest "
                f"available snapshot, or verify account_id via list_federal_accounts().",
            )
        return result
    return await _get(f"/api/v2/federal_accounts/{aid}/fiscal_year_snapshot/")


# ---------------------------------------------------------------------------
# Strict parameter validation
# ---------------------------------------------------------------------------

def _apply_tool_profile() -> None:
    """Expose either the complete catalog or the acquisition-agent subset."""
    profile = os.environ.get(USASPENDING_TOOL_PROFILE_ENV, "full").strip() or "full"
    if profile == "full":
        return
    if profile != "acquisition-agent":
        raise RuntimeError(
            f"Unknown {USASPENDING_TOOL_PROFILE_ENV}={profile!r}. "
            "Supported profiles are 'full' and 'acquisition-agent'."
        )

    registered = {tool.name for tool in mcp._tool_manager.list_tools()}
    missing = ACQUISITION_AGENT_TOOLS - registered
    if missing:
        raise RuntimeError(
            "The acquisition-agent USASpending profile references unregistered "
            f"tools: {', '.join(sorted(missing))}."
        )
    for tool_name in registered - ACQUISITION_AGENT_TOOLS:
        mcp.remove_tool(tool_name)

def _forbid_extra_params_on_all_tools() -> None:
    """Set extra='forbid' on every registered tool's pydantic arg model.

    MCPServer's default is extra='ignore', which silently drops unknown
    parameter names. A typo like search_awards(keyword='cyber') (real
    param is `search_text`) would succeed with the typo discarded and
    return unfiltered data. extra='forbid' raises "Extra inputs are not
    permitted" on typos before any HTTP call.
    """
    for tool in mcp._tool_manager.list_tools():
        am = tool.fn_metadata.arg_model
        am.model_config = {**am.model_config, "extra": "forbid"}
        am.model_rebuild(force=True)


def _with_running_tool(name: str, fn):
    """Wrap a tool function so _cached knows which tool is running."""
    @functools.wraps(fn)
    async def run(*args, **kwargs):
        token = _running_tool.set(name)
        try:
            return await fn(*args, **kwargs)
        finally:
            _running_tool.reset(token)
    return run


def _track_running_tool_on_all_tools() -> None:
    """Record the running tool's name for every registered tool (see _copy_mode).

    Only the registered entry point is wrapped, so a tool body that calls
    another tool's function still counts as the tool the client called.
    """
    for tool in mcp._tool_manager.list_tools():
        tool.fn = _with_running_tool(tool.name, tool.fn)


_apply_tool_profile()
_forbid_extra_params_on_all_tools()
_track_running_tool_on_all_tools()


# ---------------------------------------------------------------------------
# Hosted edition (usaspending.1102tools.com)
# ---------------------------------------------------------------------------
#
# The hosted server offers the 23 tools people use; the local package (stdio,
# this module's main()) keeps every tool. Only the hosted HTTP app (http.py)
# turns the hosted edition on, per request, so nothing a local user sets can
# hide tools. A hosted call to a tool that is no longer offered (an old saved
# chat, or a client's cached tool list) gets a normal answer that points to
# the local version, not an error.

HOSTED_TOOLS = frozenset(
    {
        "search_awards",
        "get_award_detail",
        "get_transactions",
        "lookup_piid",
        "awards_last_updated",
        "search_subawards",
        "search_recipients",
        "spending_by_category",
        "spending_over_time",
        "get_idv_children",
        "autocomplete_recipient",
        "spending_by_transaction",
        "get_award_count",
        "get_idv_amounts",
        "get_recipient_profile",
        "get_idv_activity",
        "autocomplete_psc",
        "autocomplete_awarding_agency",
        "autocomplete_naics",
        "get_award_funding",
        "get_recipient_children",
        "get_award_subaward_count",
        "list_toptier_agencies",
    }
)
LOCAL_INSTALL_URL = (
    "https://github.com/1102tools-dev/federal-contracting-mcps/tree/main/"
    "servers/usaspending-gov-mcp#installation"
)
_hosted_edition: ContextVar[bool] = ContextVar("usaspending_hosted_edition", default=False)

# Hosted tool descriptions must not send the AI to a tool hosted does not
# offer. Each pattern must still match (tests check), so a docstring edit
# cannot quietly bring a hidden tool back into the hosted list.
_HOSTED_DESCRIPTION_EDITS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\s*autocomplete_cfda\(\)\s+finds\s+numbers\s+by\s+program\s+name\."), ""),
    (re.compile(r";\s*see\s+get_def_codes_reference\(\)(?:\s+for\s+the\s+list)?"), ""),
    (re.compile(r"\s+and\s+get_agency_sub_agencies\(\)\s+for\s+exact\s+names\."),
     " and autocomplete_awarding_agency() for exact names."),
    (re.compile(r":\s+use\s+new_awards_over_time\s+for\s+counts\."), "."),
    (re.compile(r"\s+(?:and|or)\s+new_awards_over_time\(\)"), ""),
    (re.compile(r"For partial PSC families or prefix expansion, use get_psc_filter_tree\(\)\s+instead:.*?AJ family\.", re.S),
     "For a partial PSC family, search a full code or a keyword instead."),
    (re.compile(r"\s*Use the returned 'toptier_code' values with get_agency_overview\(\)\."),
     " Pass a returned agency name as search_awards() awarding_agency."),
)


def _hosted_description(text: str | None) -> str | None:
    if not text:
        return text
    for pattern, replacement in _HOSTED_DESCRIPTION_EDITS:
        text = pattern.sub(replacement, text)
    return text


def _tool_titles() -> dict[str, str]:
    titles = {}
    for tool in mcp._tool_manager.list_tools():
        title = getattr(tool.annotations, "title", None) or tool.title or tool.name
        titles[tool.name] = title
    return titles


_REMOVED_ON_HOSTED: dict[str, str] = {
    name: title for name, title in _tool_titles().items() if name not in HOSTED_TOOLS
}


def removed_tool_notice(title: str) -> str:
    return (
        f"{title} is no longer part of the hosted USAspending server. It's still in "
        "the free local version, which runs in the Claude or ChatGPT desktop app: "
        f"{LOCAL_INSTALL_URL}. No setup skills needed: give your AI the link and ask "
        "it to install the server or walk you through it."
    )


def set_hosted_edition(on: bool = True):
    """Turn the hosted tool list on for the current context; returns a reset token."""
    return _hosted_edition.set(on)


def reset_hosted_edition(token) -> None:
    _hosted_edition.reset(token)


# Plain words for argument problems, unknown tools and unexpected failures.
_tool_errors.install(mcp, source=_SERVICE, site="usaspending.gov")

_full_list_tools = mcp.list_tools
_full_call_tool = mcp.call_tool


async def _list_tools_for_edition():
    tools = await _full_list_tools()
    if not _hosted_edition.get():
        return tools
    return [
        tool.model_copy(update={"description": _hosted_description(tool.description)})
        for tool in tools
        if tool.name in HOSTED_TOOLS
    ]


async def _call_tool_for_edition(name, arguments, context=None):
    if _hosted_edition.get() and name in _REMOVED_ON_HOSTED:
        from mcp.types import CallToolResult, TextContent

        holder = _answer_sources.get()
        if holder is not None:
            holder.append("removed")
        notice = removed_tool_notice(_REMOVED_ON_HOSTED[name])
        return CallToolResult(
            content=[TextContent(type="text", text=notice)],
            structured_content={"status": "removed_from_hosted", "message": notice,
                                "local_install": LOCAL_INSTALL_URL},
            is_error=False,
        )
    return await _full_call_tool(name, arguments, context)


# MCPServer's request handlers call self.list_tools() / self.call_tool(), so
# these instance attributes decide both, for every transport.
mcp.list_tools = _list_tools_for_edition
mcp.call_tool = _call_tool_for_edition


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """Run the MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
