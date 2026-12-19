# SPDX-License-Identifier: MIT
# Copyright (c) James Jenrette / 1102tools
"""Federal Register MCP server.

Free, no-auth access to all Federal Register content since 1994: proposed
rules, final rules, notices, presidential documents, and corrections.

Complements eCFR (what the regulation currently says) by showing what is
changing, what has changed, and what comment periods are open.
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import random
import re
import time
import urllib.parse
from collections import OrderedDict
from contextvars import ContextVar
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

try:
    from zoneinfo import ZoneInfo as _ZoneInfo

    _EASTERN_TZ: Any = _ZoneInfo("America/New_York")
except Exception:  # no tz database in the image: fall back to the US rules below
    _EASTERN_TZ = None

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from ._pacing import government_limited_message, government_unavailable_message
from ._throughput import FederalRegisterPacer
from ._response_cache import DAY, HOUR, MINUTE, ResponseCache, cache_key, skip_store
from .constants import (
    BASE_URL,
    DEFAULT_FIELDS,
    DEFAULT_TIMEOUT,
    FACET_NAMES,
    PRESIDENTIAL_FIELDS,
    USER_AGENT,
)

mcp = MCPServer("federal-register", version=__version__)


# ---------------------------------------------------------------------------
# Validators
# ---------------------------------------------------------------------------


class _UserInputError(ValueError, ToolError):
    """Deliberate input correction, visible to clients across supported SDKs.

    ValueError compatibility is retained for direct validator callers. Only
    explicit validation sites use this marker; unrelated parsing, transport
    and programming exceptions keep the SDK's unexpected-error handling.
    """


class GovernmentApiError(RuntimeError, ToolError):
    """The Federal Register itself is down, slow, limiting or garbled; visible to clients."""


class UpstreamValidationError(RuntimeError, ToolError):
    """The Federal Register API rejected the request (4xx); keep guidance visible to clients."""


_SERVICE = "Federal Register"


def _nth_sunday_utc(year: int, month: int, n: int, hour_utc: int) -> datetime:
    """The nth Sunday of a month (n=-1: the last one) at hour_utc, in UTC."""
    if n > 0:
        first = datetime(year, month, 1, hour_utc, tzinfo=timezone.utc)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))
    nxt = datetime(year + (month == 12), month % 12 + 1, 1, hour_utc, tzinfo=timezone.utc)
    last = nxt - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - 6) % 7)


def _eastern_fallback(moment: datetime) -> datetime:
    """US Eastern wall time without a tz database (2:00 AM local switch rules)."""
    year = moment.year
    if year >= 2007:
        start, end = _nth_sunday_utc(year, 3, 2, 7), _nth_sunday_utc(year, 11, 1, 6)
    else:
        start, end = _nth_sunday_utc(year, 4, 1, 7), _nth_sunday_utc(year, 10, -1, 6)
    if start <= moment < end:
        return moment - timedelta(hours=4)
    return moment - timedelta(hours=5)


def _eastern_today() -> str:
    if _EASTERN_TZ is not None:
        return datetime.now(_EASTERN_TZ).date().isoformat()
    return _eastern_fallback(datetime.now(timezone.utc)).date().isoformat()


def _unavailable(reason: str) -> GovernmentApiError:
    return GovernmentApiError(government_unavailable_message(_SERVICE, reason))


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_EARLIEST_FR_DATE = "1994-01-01"


def _validate_date(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    if not _DATE_RE.match(stripped):
        raise _UserInputError(
            f"{field_name} must be in YYYY-MM-DD format (e.g. '2026-01-15'). "
            f"Got {value!r}. ISO 8601 datetimes and 'YYYY/MM/DD' are rejected."
        )
    try:
        date.fromisoformat(stripped)
    except ValueError as exc:
        raise _UserInputError(f"{field_name}={value!r} is not a valid calendar date: {exc}") from exc
    return stripped


def _clamp(value: int, *, field: str, lo: int, hi: int) -> int:
    if value < lo:
        raise _UserInputError(f"{field} must be >= {lo}. Got {value}.")
    if value > hi:
        raise _UserInputError(
            f"{field} exceeds maximum of {hi}. Got {value}. Paginate with 'page' instead."
        )
    return value


def _reject_empty_list(value: list[Any] | None, field: str) -> list[Any] | None:
    if value is None:
        return None
    if len(value) == 0:
        raise _UserInputError(
            f"{field}=[] is silently ignored by the API (matches everything). "
            f"Omit {field} entirely to search without it."
        )
    return value


def _check_date_range(gte: str | None, lte: str | None, field_pair: str) -> None:
    if gte and lte and gte > lte:
        raise _UserInputError(
            f"{field_pair}: gte ({gte}) is after lte ({lte}). "
            f"Check parameter order (gte = start / lte = end)."
        )


def _strip_or_none(value: str | None) -> str | None:
    """Normalize whitespace-only strings to None. Trim leading/trailing space."""
    if value is None:
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _require_min_length(value: str, *, field: str, minimum: int) -> str:
    stripped = value.strip()
    if len(stripped) < minimum:
        raise _UserInputError(
            f"{field} must be at least {minimum} characters after trimming whitespace. "
            f"Got {value!r} ({len(stripped)} chars). Short queries match too broadly "
            f"and return unrelated results."
        )
    return stripped


def _clamp_str_len(value: str | None, *, field: str, maximum: int) -> str | None:
    if value is None:
        return None
    if len(value) > maximum:
        raise _UserInputError(
            f"{field} exceeds maximum length of {maximum} chars. "
            f"Got {len(value)}. Very long query strings cause HTTP 414 errors."
        )
    return value


# Document numbers span several era-specific families, all verified against
# the live archive (round 6):
#   2026-07731     modern (2011+): 4-digit year, 5-digit sequence
#   94-16174       1994 through 2000s: 2-digit year, variable-length sequence
#   E9-12940       2005-2011 electronic-submission era (E prefix)
#   X94-70302      legacy special series (X and Z prefixes)
#   C1-2026-01234  corrections (C prefix wrapping any of the above)
# The pattern is a loose URL-safe shape check (optional correction prefix,
# up to two letters, 1-4 digit year part, 1-6 digit sequence). Genuinely
# unknown numbers are left for the API's own 404 to decide.
_DOC_NUMBER_RE = re.compile(r"^(?:C\d{1,2}-)?[A-Za-z]{0,2}\d{1,4}-\d{1,6}$")


def _validate_doc_number(value: str, *, field: str = "document_number") -> str:
    # Round 5 fix: handle None and non-string inputs cleanly
    # instead of crashing with AttributeError.
    if value is None:
        raise _UserInputError(f"{field} cannot be empty.")
    if not isinstance(value, str):
        raise _UserInputError(f"{field} must be a string. Got {type(value).__name__}.")
    stripped = value.strip().upper()
    if not stripped:
        raise _UserInputError(f"{field} cannot be empty.")
    if not _DOC_NUMBER_RE.match(stripped):
        raise _UserInputError(
            f"{field}={value!r} has invalid format. Accepted shapes: modern "
            f"'YYYY-NNNNN' (e.g. '2026-07731'), legacy pre-2011 forms such as "
            f"'E9-12940', 'X94-70302', or '94-16174', and correction numbers "
            f"like 'C1-2026-01234'."
        )
    return stripped


def _warn_pre_fr_date(value: str | None, field: str) -> str | None:
    """Dates before 1994 return nothing useful; reject with actionable message."""
    if value is None:
        return None
    if value < _EARLIEST_FR_DATE:
        raise _UserInputError(
            f"{field}={value!r} predates the Federal Register API (earliest date: "
            f"{_EARLIEST_FR_DATE}). The API will return empty results for pre-1994 dates."
        )
    return value


_CFR_PART_RE = re.compile(r"^\d{1,4}(-\d{1,4})?$")


def _validate_cfr(
    cfr_title: int | None, cfr_part: str | int | None
) -> tuple[str | None, str | None]:
    """Validate the CFR title/part filter pair.

    The API requires the title whenever a part is given (a part filter
    without its title is silently ignored upstream). Part accepts a single
    part ('52') or a range ('1-50'). Returns wire-ready strings.
    """
    if cfr_title is None and cfr_part is None:
        return None, None
    if cfr_part is not None and cfr_title is None:
        raise _UserInputError(
            "cfr_part requires cfr_title (the API silently ignores a part "
            "filter without its CFR title). Pass both, e.g. cfr_title=48, "
            "cfr_part='52'."
        )
    title_str: str | None = None
    if cfr_title is not None:
        if not 1 <= cfr_title <= 50:
            raise _UserInputError(f"cfr_title must be between 1 and 50. Got {cfr_title}.")
        title_str = str(cfr_title)
    part_str: str | None = None
    if cfr_part is not None:
        part_str = str(cfr_part).strip()
        if not _CFR_PART_RE.match(part_str):
            raise _UserInputError(
                f"cfr_part={cfr_part!r} must be a part number ('52') or a "
                f"part range ('1-50'). Section syntax like '52.212-4' is not "
                f"accepted; pass the part ('52')."
            )
        bounds = [int(p) for p in part_str.split("-")]
        if any(b < 1 for b in bounds):
            raise _UserInputError(
                f"cfr_part={cfr_part!r} must use positive part numbers (>= 1)."
            )
        if len(bounds) == 2 and bounds[0] > bounds[1]:
            raise _UserInputError(
                f"cfr_part={cfr_part!r} has start ({bounds[0]}) greater than end "
                f"({bounds[1]}). Pass an ascending range like '{bounds[1]}-{bounds[0]}'."
            )
    return title_str, part_str


_HTML_ERROR_RE = re.compile(r"<(?:!doctype|html)", re.IGNORECASE)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)


def _clean_error_body(text: str) -> str:
    """Strip HTML from upstream error bodies so error messages stay readable.

    Round 5 fix: coerce non-string inputs to string instead
    of crashing with TypeError when the API returns a None/dict/list body.
    """
    if text is None:
        return ""
    if not isinstance(text, str):
        text = str(text)
    if not _HTML_ERROR_RE.search(text):
        return text[:400]
    pieces: list[str] = []
    title = _TITLE_RE.search(text)
    if title:
        pieces.append(title.group(1).strip())
    h1 = _H1_RE.search(text)
    if h1 and (not title or h1.group(1).strip() != title.group(1).strip()):
        pieces.append(h1.group(1).strip())
    return " - ".join(pieces) if pieces else "upstream returned HTML error page"


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

_client: httpx.AsyncClient | None = None
_pacer = FederalRegisterPacer()
# Hosted only (MCP_RESPONSE_CACHE=1); see _cache_seconds for how long.
_cache = ResponseCache(max_bytes=48 * 1024 * 1024, max_entry_bytes=4 * 1024 * 1024)
_API_PATH = urllib.parse.urlsplit(BASE_URL).path
# The newest published document; its date changes when a new daily issue is out.
_NEWEST = f"{BASE_URL}/documents.json?per_page=1&order=newest&fields%5B%5D=publication_date"
# The newest publication date and when it was read; see _data_version.
_version: tuple[str | None, float] = (None, float("-inf"))
_version_lock: asyncio.Lock | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
    return _client


def _format_error(status: int, body: str) -> str:
    cleaned = _clean_error_body(body)
    if status == 400:
        return (
            f"HTTP 400: Bad request. Check parameter syntax, date formats (YYYY-MM-DD), "
            f"agency slugs, and document numbers. API response: {cleaned}"
        )
    if status == 404:
        return (
            f"HTTP 404: Resource not found. For get_document/get_documents_batch, "
            f"verify the document_number. For other endpoints the path may be invalid. "
            f"API response: {cleaned}"
        )
    if status == 414:
        return (
            f"HTTP 414: Request URI too long. "
            f"Shorten long query strings (term, docket_id, regulation_id_number)."
        )
    if status == 422:
        return (
            f"HTTP 422: Invalid parameters. Check agency slugs, document type codes "
            f"(PRORULE, RULE, NOTICE, PRESDOCU), date formats (YYYY-MM-DD), "
            f"and field names. API response: {cleaned}"
        )
    if status == 429:
        return government_limited_message(_SERVICE)
    return f"HTTP {status}: {cleaned}"


def _expected_container_for_url(url: str) -> type[dict[str, Any]] | type[list[Any]] | tuple[type, ...]:
    path = urllib.parse.urlsplit(url).path
    if path == f"{_API_PATH}/agencies.json":
        return list
    if path.startswith(f"{_API_PATH}/documents") or path.startswith(f"{_API_PATH}/public-inspection-documents"):
        return dict
    return (dict, list)


def _ensure_json_container(
    data: Any,
    *,
    url: str,
    expected: type[dict[str, Any]] | type[list[Any]] | tuple[type, ...] | None = None,
) -> dict[str, Any] | list[Any]:
    """Guarantee the expected JSON container (dict OR list) from the Federal
    Register API. Document/facet/pi endpoints return dicts; /agencies.json
    returns a list. Anything else (wrong container, None, int, string)
    indicates a CDN/proxy issue rather than a real empty result, and used to
    leak into tool output as a type confusion. Surface it clearly.
    """
    want = _expected_container_for_url(url) if expected is None else expected
    if isinstance(data, want):
        return data
    # Wrong container type, None (an empty body), a number or a string: a CDN,
    # proxy or outage problem on the government's side, never a real empty result.
    raise _unavailable("sent an unreadable response")


def _load_json(content: bytes) -> Any:
    """Parse a 200 body; a non-JSON page (HTML outage notice) is unreadable."""
    try:
        return json.loads(content)
    except ValueError as exc:  # JSONDecodeError and bad UTF-8 are both ValueError
        raise _unavailable("sent an unreadable response") from exc


def _cache_seconds(url: str, versioned: bool = False) -> float:
    """How long a hosted answer is kept, by endpoint.

    An answer filed under the newest publication date (``versioned``) is kept a
    full day: the next daily issue changes the date, which retires it. Public
    inspection changes during the day and keeps its 10 minutes either way.
    """
    path = urllib.parse.urlsplit(url).path
    if path == f"{_API_PATH}/public-inspection-documents/current.json":
        return 10 * MINUTE  # changes during the business day
    if path == f"{_API_PATH}/agencies.json":
        return DAY
    if path.startswith(f"{_API_PATH}/documents/") and not path.startswith(f"{_API_PATH}/documents/facets/"):
        return DAY  # published documents (single or batch) don't change
    if versioned:
        return DAY  # until the next daily issue
    return HOUR  # searches, open comment periods, FAR case history, facet counts


# ---------------------------------------------------------------------------
# Local Federal Register copy (hosted origin only)
# ---------------------------------------------------------------------------
#
# On the origin server a separate service holds a copy of the Federal Register
# (every document record since 1994 and their full text) and answers most API
# questions itself. It is used only when FEDERAL_REGISTER_COPY_URL is set and
# the running tool is listed in FEDERAL_REGISTER_COPY_TOOLS ("*" = all tools);
# local installs, the PyPI package and the backup container never set it.
# Anything the copy will not answer (a "pass", an error, a timeout) goes to the
# live API exactly as before; when the live API is down or limiting, an older
# copy answer is used instead of failing.

COPY_URL_ENV = "FEDERAL_REGISTER_COPY_URL"
COPY_TOOLS_ENV = "FEDERAL_REGISTER_COPY_TOOLS"
COPY_MODE_ENV = "FEDERAL_REGISTER_COPY_MODE"
COPY_SHADOW_RATE_ENV = "FEDERAL_REGISTER_COPY_SHADOW_RATE"
_COPY_TIMEOUT = 8.0  # seconds, the whole copy request (keyword searches can take a few)

# Name of the tool the current call is running, set by _with_running_tool.
_running_tool: ContextVar[str | None] = ContextVar("federal_register_running_tool", default=None)
# Per hosted request: "copy" or "live" for each upstream question; see http.py.
_answer_sources: ContextVar[list[str] | None] = ContextVar("federal_register_answer_sources", default=None)
# Per hosted request: total ms spent asking the copy, and whether an older copy
# answer stood in for a live API outage (not kept at the edge); see http.py.
_copy_trace: ContextVar[dict[str, Any] | None] = ContextVar("federal_register_copy_trace", default=None)
# The source ("copy" or "live") of each cached answer, so a cache hit still
# reports where its answer came from. Bounded like the cache's entry count.
_cached_sources: OrderedDict[str, str] = OrderedDict()
_CACHED_SOURCES_MAX = 65536
_copy_client: httpx.AsyncClient | None = None
# Aggregate counters only, per tool: never arguments, addresses or user ids.
_copy_stats: dict[str, dict[str, Any]] = {}
_copy_background: set[asyncio.Task] = set()


def _copy_url() -> str | None:
    return os.environ.get(COPY_URL_ENV, "").strip().rstrip("/") or None


def _copy_tools() -> set[str]:
    return {t.strip() for t in os.environ.get(COPY_TOOLS_ENV, "").split(",") if t.strip()}


def _copy_mode() -> tuple[str, str] | None:
    """(copy URL, "on" | "shadow") when the running tool may use the copy."""
    url = _copy_url()
    tool = _running_tool.get()
    if url is None or tool is None:
        return None
    tools = _copy_tools()
    if "*" not in tools and tool not in tools:
        return None
    mode = os.environ.get(COPY_MODE_ENV, "").strip().lower() or "on"
    return (url, mode) if mode in ("on", "shadow") else None


def _shadow_rate() -> float:
    try:
        rate = float(os.environ.get(COPY_SHADOW_RATE_ENV, "1.0"))
    except ValueError:
        return 1.0
    return min(1.0, max(0.0, rate)) if rate == rate else 1.0


def _copy_stat(tool: str) -> dict[str, Any]:
    return _copy_stats.setdefault(tool, {
        "answered": 0, "passed": 0, "rescued": 0, "matched": 0, "mismatched": 0, "mismatch_fields": {},
    })


def copy_stats() -> dict[str, Any] | None:
    """Copy counters for the origin's /health, or None when the copy is not configured."""
    if _copy_url() is None:
        return None
    tools = sorted(_copy_tools())
    mode = os.environ.get(COPY_MODE_ENV, "").strip().lower() or "on"
    return {
        "mode": mode if tools else "off",
        "tools": tools,
        "counts": {
            tool: {**counts, "mismatch_fields": dict(counts["mismatch_fields"])}
            for tool, counts in sorted(_copy_stats.items())
        },
    }


def _record_source(source: str) -> None:
    holder = _answer_sources.get()
    if holder is not None and _copy_url() is not None:
        holder.append(source)


async def _ask_copy(url: str, api_url: str, *, stale_ok: bool = False) -> bytes | None:
    """The copy's answer as JSON bytes, or None to use the live API."""
    asked = time.monotonic()
    try:
        return await _ask_copy_timed(url, api_url, stale_ok=stale_ok)
    finally:
        trace = _copy_trace.get()
        if trace is not None:
            trace["ms"] += (time.monotonic() - asked) * 1000


async def _ask_copy_timed(url: str, api_url: str, *, stale_ok: bool = False) -> bytes | None:
    global _copy_client
    if _copy_client is None:
        _copy_client = httpx.AsyncClient(timeout=_COPY_TIMEOUT)
    try:
        r = await asyncio.wait_for(
            _copy_client.post(f"{url}/answer", json={"url": api_url, "stale_ok": stale_ok}), _COPY_TIMEOUT,
        )
        if r.status_code != 200:
            return None
        reply = r.json()
        if not isinstance(reply, dict) or "answer" not in reply:
            return None
        content = json.dumps(reply["answer"], separators=(",", ":")).encode("utf-8")
        _ensure_json_container(reply["answer"], url=api_url)
        return content
    except Exception:  # timeout, connection error, bad JSON, wrong shape: the live API answers
        return None


# Fields that change during the day on federalregister.gov; a nightly copy may lag.
_VOLATILE_FIELDS = frozenset({"page_views", "regulations_dot_gov_info", "dockets"})


def _differing_fields(live: Any, copy: Any) -> list[str]:
    if isinstance(live, dict) and isinstance(copy, dict):
        return [k for k in sorted(set(live) | set(copy))
                if k not in _VOLATILE_FIELDS and live.get(k) != copy.get(k)
                and not (k == "results" and _same_results(live.get(k), copy.get(k)))]
    return [] if live == copy else ["(answer)"]


def _same_results(live: Any, copy: Any) -> bool:
    if not isinstance(live, list) or not isinstance(copy, list) or len(live) != len(copy):
        return False
    return all(not _differing_fields(a, b) for a, b in zip(live, copy))


async def _shadow_compare(tool: str, copy_task: asyncio.Task, live_content: bytes) -> None:
    found = await copy_task
    stat = _copy_stat(tool)
    if found is None:
        stat["passed"] += 1
        return
    stat["answered"] += 1
    try:
        fields = _differing_fields(json.loads(live_content), json.loads(found))
    except ValueError:
        return
    if fields:
        stat["mismatched"] += 1
        for field in fields:
            stat["mismatch_fields"][field] = stat["mismatch_fields"].get(field, 0) + 1
    else:
        stat["matched"] += 1


def _is_outage(exc: BaseException) -> bool:
    """The live API is down, slow or limiting (not a request it rejected)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return isinstance(exc, (httpx.TimeoutException, httpx.RequestError, GovernmentApiError))


async def _fetch(url: str) -> bytes:
    """One Federal Register answer: from the local copy when enabled, else live."""
    copy = _copy_mode()
    if copy is None:
        content = await _fetch_live(url)
        _record_source("live")
        return content
    copy_url, mode = copy
    tool = _running_tool.get() or ""
    if mode == "on":
        found = await _ask_copy(copy_url, url)
        if found is not None:
            _copy_stat(tool)["answered"] += 1
            _record_source("copy")
            return found
        _copy_stat(tool)["passed"] += 1
        copy_task = None
    else:
        copy_task = (asyncio.create_task(_ask_copy(copy_url, url))
                     if random.random() < _shadow_rate() else None)
    try:
        content = await _fetch_live(url)
    except BaseException as exc:
        if copy_task is not None:
            copy_task.cancel()
        if isinstance(exc, Exception) and _is_outage(exc):
            # The Federal Register is down or limiting: an older copy beats no answer.
            found = await _ask_copy(copy_url, url, stale_ok=True)
            if found is not None:
                _copy_stat(tool)["rescued"] += 1
                _record_source("copy")
                trace = _copy_trace.get()
                if trace is not None:
                    trace["stale"] = True
                # Served, but not kept: after the outage a hit would repeat it.
                skip_store()
                return found
        raise
    if copy_task is not None:
        task = asyncio.create_task(_shadow_compare(tool, copy_task, content))
        _copy_background.add(task)
        task.add_done_callback(_copy_background.discard)
    _record_source("live")
    return content


async def _fetch_live(url: str) -> bytes:
    """One paced Federal Register request; only cache misses get here."""
    async with _pacer.request_slot() as pacing:
        r = await _get_client().get(url)
        pacing.observe_response(r)
        pacing.raise_if_rate_limited(r, service=_SERVICE, error_type=GovernmentApiError)
    r.raise_for_status()
    return r.content


def _uses_data_version(url: str) -> bool:
    """True for search/facet URLs whose cache entries retire on a new daily issue."""
    path = urllib.parse.urlsplit(url).path
    if path == f"{_API_PATH}/public-inspection-documents/current.json":
        return False
    if path == f"{_API_PATH}/agencies.json":
        return False
    if path.startswith(f"{_API_PATH}/documents/") and not path.startswith(f"{_API_PATH}/documents/facets/"):
        return False
    return True


async def _data_version() -> str | None:
    """The newest publication date, read at most every 15 minutes (hosted only).

    Hosted search and facet answers are filed under it, so each new daily issue
    retires the searches kept from the day before. It is read straight from the
    Federal Register, outside the cache, so it never counts as a hit or miss.
    If another coroutine is already refreshing it and we have a previous date,
    return the previous date instead of stalling behind the lock. If it can't
    be read, answers use the shorter times and it is read again after a minute.
    It never moves back to an older date (an older copy standing in for an
    outage), which would refile today's searches under yesterday's.
    """
    global _version, _version_lock
    if not _cache.enabled:
        return None
    value, read_at = _version
    if time.monotonic() - read_at < 15 * MINUTE:
        return value
    if _version_lock is None:
        _version_lock = asyncio.Lock()
    if _version_lock.locked() and value is not None:
        return value
    async with _version_lock:
        value, read_at = _version
        if time.monotonic() - read_at < 15 * MINUTE:
            return value
        try:
            payload = json.loads(await _fetch(_NEWEST))
            results = (payload.get("results") or []) if isinstance(payload, dict) else []
            found = results[0].get("publication_date") if results and isinstance(results[0], dict) else None
            if isinstance(found, str) and found and (value is None or found >= value):
                value = found
                _version = (value, time.monotonic())
            else:
                _version = (value, time.monotonic() - 14 * MINUTE)
        except Exception:
            _version = (value, time.monotonic() - 14 * MINUTE)
    return value


async def _get(url: str) -> Any:
    version = await _data_version() if _uses_data_version(url) else None
    key = cache_key("GET", url)
    if version:
        key = f"{version}|{key}"
    fetched = False

    async def fetch() -> bytes:
        nonlocal fetched
        fetched = True
        holder = _answer_sources.get()
        before = len(holder) if holder is not None else 0
        content = await _fetch(url)
        if holder is not None and len(holder) > before:
            _cached_sources[key] = holder[-1]
            _cached_sources.move_to_end(key)
            while len(_cached_sources) > _CACHED_SOURCES_MAX:
                _cached_sources.popitem(last=False)
        return content

    try:
        result = await _cache.get_or_fetch(
            key, _cache_seconds(url, versioned=version is not None), fetch,
            lambda content: _ensure_json_container(_load_json(content), url=url),
        )
        if not fetched:
            # A cache hit: report the source the stored answer came from.
            source = _cached_sources.get(key)
            if source is not None:
                _record_source(source)
        return result
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        if status == 429:
            raise GovernmentApiError(government_limited_message(_SERVICE)) from e
        if status >= 500:
            raise _unavailable(f"error {status}") from e
        raise UpstreamValidationError(_format_error(status, e.response.text[:500])) from e
    except httpx.TimeoutException as e:
        raise _unavailable("timed out") from e
    except httpx.RequestError as e:
        raise _unavailable("could not connect") from e
    except ToolError:
        raise
    except RuntimeError as e:
        raise ToolError(str(e)) from e


_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f]")


def _validate_no_control_chars(value: Any, *, field: str) -> Any:
    """Reject control characters (null byte, newline, tab, CR) in free-text
    values. The Federal Register API silently accepts them, leaving users
    with confusing 'no filter applied' results."""
    if value is None:
        return None
    if isinstance(value, str) and _CONTROL_CHARS_RE.search(value):
        raise _UserInputError(
            f"{field}={value!r} contains control characters "
            f"(null byte / newline / tab / CR). Remove them and retry."
        )
    return value


def _reject_empty_strings_in_list(
    value: list[str] | None, *, field: str
) -> list[str] | None:
    """Reject an all-empty-strings list. Federal Register silently
    treats `[""]` as 'no filter', the same way `[]` would be. Our
    `_reject_empty_list` only catches the empty-list case."""
    if value is None:
        return None
    for i, v in enumerate(value):
        if isinstance(v, str):
            _validate_no_control_chars(v, field=f"{field}[{i}]")
    cleaned = [str(v).strip() for v in value if v is not None and str(v).strip()]
    if not cleaned:
        raise _UserInputError(
            f"{field}={value!r} contains only empty / whitespace strings. "
            f"Pass real values or omit the parameter."
        )
    return cleaned


def _build_search_params(
    *,
    agencies: list[str] | None = None,
    doc_types: list[str] | None = None,
    term: str | None = None,
    docket_id: str | None = None,
    regulation_id_number: str | None = None,
    pub_date_gte: str | None = None,
    pub_date_lte: str | None = None,
    comment_date_gte: str | None = None,
    comment_date_lte: str | None = None,
    effective_date_gte: str | None = None,
    effective_date_lte: str | None = None,
    correction: bool | None = None,
    significant: bool | None = None,
    cfr_title: str | None = None,
    cfr_part: str | None = None,
    presidential_document_type: list[str] | None = None,
    executive_order_number: int | None = None,
    fields: list[str] | None = None,
    per_page: int = 20,
    page: int = 1,
    order: str = "newest",
) -> str:
    params: list[tuple[str, str]] = []

    if agencies:
        for a in agencies:
            params.append(("conditions[agencies][]", a))
    if doc_types:
        for t in doc_types:
            params.append(("conditions[type][]", t))
    if term:
        params.append(("conditions[term]", term))
    if docket_id:
        params.append(("conditions[docket_id]", docket_id))
    if regulation_id_number:
        params.append(("conditions[regulation_id_number]", regulation_id_number))
    if pub_date_gte:
        params.append(("conditions[publication_date][gte]", pub_date_gte))
    if pub_date_lte:
        params.append(("conditions[publication_date][lte]", pub_date_lte))
    if comment_date_gte:
        params.append(("conditions[comment_date][gte]", comment_date_gte))
    if comment_date_lte:
        params.append(("conditions[comment_date][lte]", comment_date_lte))
    if effective_date_gte:
        params.append(("conditions[effective_date][gte]", effective_date_gte))
    if effective_date_lte:
        params.append(("conditions[effective_date][lte]", effective_date_lte))
    if correction is not None:
        params.append(("conditions[correction]", "1" if correction else "0"))
    if significant is not None:
        params.append(("conditions[significant]", "1" if significant else "0"))
    if cfr_title:
        params.append(("conditions[cfr][title]", cfr_title))
    if cfr_part:
        params.append(("conditions[cfr][part]", cfr_part))
    if presidential_document_type:
        for t in presidential_document_type:
            params.append(("conditions[presidential_document_type][]", t))
    if executive_order_number is not None:
        params.append(("conditions[executive_order_numbers][]", str(executive_order_number)))

    for f in (fields or DEFAULT_FIELDS):
        params.append(("fields[]", f))

    params.append(("per_page", str(per_page)))
    params.append(("page", str(page)))
    params.append(("order", order))

    return urllib.parse.urlencode(params)


def _drop_null_presidential_fields(data: Any) -> None:
    """Search results ask for the presidential fields (EO number, subtype,
    signing date, document number) on every document; keep them only where
    they have a value so other documents don't grow by four null keys."""
    if not isinstance(data, dict):
        return
    for doc in data.get("results") or []:
        if isinstance(doc, dict):
            for key in PRESIDENTIAL_FIELDS:
                if key in doc and doc[key] is None:
                    del doc[key]


# The API serves pages 1-50 only; any later page comes back as page 1.
_MAX_API_PAGE = 50
# The API stops counting search hits here.
_COUNT_CAP = 10_000


def _fix_paging(data: Any, *, per_page: int) -> None:
    """Replace the API's total_pages (reported as at most 50) with the true
    count and say how far paging can reach."""
    if not isinstance(data, dict):
        return
    count = data.get("count")
    if not isinstance(count, int) or count <= 0:
        return
    total_pages = -(-count // per_page)
    data["total_pages"] = total_pages
    if total_pages > _MAX_API_PAGE:
        data["max_reachable_page"] = _MAX_API_PAGE
        data["paging_note"] = (
            f"Only pages 1-{_MAX_API_PAGE} can be read ({_MAX_API_PAGE * per_page:,} of "
            f"{count:,} documents at per_page={per_page}). Use per_page=100 and/or "
            f"narrower publication date ranges to reach the rest."
        )


# ---------------------------------------------------------------------------
# FAR Council documents
# ---------------------------------------------------------------------------

# The FAR Council (DoD, GSA, NASA) files every FAR document jointly under
# those three agencies; OFPP was added to the tags only from about mid-2025,
# and the API's "Federal Acquisition Regulation System" agency holds two
# documents ever (2001, 2019). The API's agency filter is OR-only, so a FAR
# Council search asks for NASA (a co-signer of every FAR document, with a
# small volume of its own) and keeps the documents also filed by DoD and GSA.
_FAR_COUNCIL_AGENCIES = frozenset({
    "defense-department",
    "general-services-administration",
    "national-aeronautics-and-space-administration",
})
_FAR_COUNCIL_SCAN_AGENCY = "national-aeronautics-and-space-administration"
_FAR_COUNCIL_SCAN_CAP = 500
_EMPTY_FAR_SLUG = "federal-acquisition-regulation-system"
_EMPTY_FAR_SLUG_NOTE = (
    "The Federal Register agency 'federal-acquisition-regulation-system' holds "
    "only 2 documents ever (2001, 2019). FAR rules and notices are filed jointly "
    "under DoD, GSA and NASA (OFPP added only from about mid-2025). Use "
    "far_council=True instead."
)


def _is_far_council_doc(doc: dict[str, Any]) -> bool:
    slugs = {a.get("slug") for a in (doc.get("agencies") or []) if isinstance(a, dict)}
    return _FAR_COUNCIL_AGENCIES <= slugs


async def _far_council_search(
    filters: dict[str, Any], *, per_page: int, page: int, order: str,
) -> dict[str, Any]:
    scanned: list[dict[str, Any]] = []
    nasa_total = 0
    for page_num in range(1, _FAR_COUNCIL_SCAN_CAP // 100 + 1):
        qs = _build_search_params(
            agencies=[_FAR_COUNCIL_SCAN_AGENCY], **filters,
            per_page=100, page=page_num, order=order,
        )
        data = await _get(f"{BASE_URL}/documents.json?{qs}")
        nasa_total = data.get("count", 0) or 0
        page_results = data.get("results") or []
        scanned.extend(page_results)
        if len(page_results) < 100 or len(scanned) >= nasa_total:
            break
    matches = [d for d in scanned if _is_far_council_doc(d)]
    complete = len(scanned) >= nasa_total
    start = (page - 1) * per_page
    result: dict[str, Any] = {
        "description": (
            "FAR Council documents: filed jointly by DoD, GSA and NASA "
            f"(scanned {len(scanned)} of {nasa_total} NASA-filed documents matching the other filters)"
        ),
        "count": len(matches),
        "total_pages": max(1, -(-len(matches) // per_page)),
        "results": matches[start:start + per_page],
        "far_council": {
            "rule": "documents whose agencies include defense-department, "
                    "general-services-administration and "
                    "national-aeronautics-and-space-administration",
            "nasa_documents": nasa_total,
            "scanned": len(scanned),
            "scan_cap": _FAR_COUNCIL_SCAN_CAP,
            "complete": complete,
        },
    }
    if not complete:
        result["count_is_lower_bound"] = True
        result["note"] = (
            f"Only the first {len(scanned)} of {nasa_total} NASA-filed documents were "
            "scanned, so count is a lower bound. Narrow with a publication date "
            "range (one year is usually under 200 documents) for an exact count."
        )
    return result


# ---------------------------------------------------------------------------
# Core tools
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "Search Documents", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def search_documents(
    agencies: list[str] | None = None,
    doc_types: list[Literal["PRORULE", "RULE", "NOTICE", "PRESDOCU"]] | None = None,
    term: str | None = None,
    docket_id: str | None = None,
    regulation_id_number: str | None = None,
    pub_date_gte: str | None = None,
    pub_date_lte: str | None = None,
    comment_date_gte: str | None = None,
    comment_date_lte: str | None = None,
    effective_date_gte: str | None = None,
    effective_date_lte: str | None = None,
    correction: bool | None = None,
    significant: bool | None = None,
    cfr_title: int | None = None,
    cfr_part: str | int | None = None,
    presidential_document_type: list[Literal["executive_order", "proclamation", "memorandum", "determination", "notice", "presidential_order", "other"]] | None = None,
    executive_order_number: int | None = None,
    per_page: int = 20,
    page: int = 1,
    order: Literal["newest", "oldest", "relevance", "executive_order_number"] = "newest",
    far_council: bool = False,
) -> dict[str, Any]:
    """Search Federal Register documents.

    Finds proposed rules, final rules, notices, and presidential documents
    published in the Federal Register since 1994.

    Key parameters:
    - agencies: list of agency URL slugs (OR logic). Use list_agencies() to find slugs.
      Common: 'defense-department', 'general-services-administration',
      'small-business-administration', 'defense-acquisition-regulations-system'
      (DFARS), 'federal-procurement-policy-office' (OFPP and the CAS Board)
    - far_council: True for FAR rules, proposed rules and notices (the FAR
      Council's output). There is no single FAR agency slug: FAR documents
      are filed jointly under DoD, GSA and NASA, OFPP was added only from
      about mid-2025 (so the OFPP slug misses earlier FAR rules and adds CAS
      Board documents), and 'federal-acquisition-regulation-system' holds 2
      documents ever. far_council=True keeps documents filed by all three of
      DoD, GSA and NASA; count is exact when far_council.complete is true
      (narrow by date if not). Cannot be combined with agencies. For FAR
      clause changes only, cfr_title=48 + cfr_part='1-99' also works.
    - doc_types: PRORULE (proposed rule), RULE (final rule), NOTICE, PRESDOCU
    - term: full-text keyword search (strips stop words)
    - docket_id: docket identifier (token match). 'FAR Case 2023-008' = exact,
      'FAR Case 2023' = all 2023 cases; partial tokens like 'FAR Case 20'
      match nothing
    - regulation_id_number: RIN (precise match, e.g., '9000-AO56')
    - pub_date_gte/lte: publication date range (YYYY-MM-DD)
    - comment_date_gte/lte: comment close date range
    - effective_date_gte/lte: effective date range
    - correction: True finds only the Office of the Federal Register's own
      correction notices (C1- prefix documents). Agency-issued corrections
      ('Final rule; correction.', 'Correcting amendment.') are ordinary RULE
      documents and are not flagged: search doc_types=['RULE'] with
      term='correction' and check each document's action.
    - significant: True for EO 12866 significant rules only
    - cfr_title + cfr_part: documents affecting a CFR location, e.g.
      cfr_title=48, cfr_part='52' for FAR part 52 (part accepts ranges
      like '1-99'; cfr_part requires cfr_title)
    - presidential_document_type: executive_order, proclamation, memorandum,
      determination, notice, presidential_order, other. Use
      ['executive_order'] to count or list executive orders: doc_types=
      ['PRESDOCU'] alone also returns proclamations, memoranda and notices.
    - executive_order_number: one EO by number (e.g. 14275)
    - order: 'executive_order_number' sorts EOs by number (pair it with
      presidential_document_type=['executive_order'])

    Presidential documents carry executive_order_number, subtype (Executive
    Order, Proclamation, Memorandum, ...), signing_date and
    presidential_document_number; other documents omit those keys.

    Count caps at 10,000 for broad queries (count_capped=true says so); use
    get_facet_counts for the true number, or narrower date ranges.
    per_page capped at 100 to stay within MCP response size limits.

    Paging: the Federal Register serves only pages 1-50 of any search (a
    later page silently comes back as page 1), so page > 50 is refused.
    total_pages is the true page count; when it passes 50,
    max_reachable_page and paging_note say how to reach the rest (per_page=100
    reaches 5,000 documents; split the publication date range beyond that).
    """
    agencies = _reject_empty_list(agencies, "agencies")
    agencies = _reject_empty_strings_in_list(agencies, field="agencies")
    doc_types = _reject_empty_list(doc_types, "doc_types")
    per_page = _clamp(per_page, field="per_page", lo=1, hi=100)
    page = _clamp(page, field="page", lo=1, hi=10_000)
    _validate_no_control_chars(term, field="term")
    _validate_no_control_chars(docket_id, field="docket_id")
    _validate_no_control_chars(regulation_id_number, field="regulation_id_number")
    term = _clamp_str_len(_strip_or_none(term), field="term", maximum=500)
    docket_id = _clamp_str_len(_strip_or_none(docket_id), field="docket_id", maximum=200)
    regulation_id_number = _clamp_str_len(
        _strip_or_none(regulation_id_number), field="regulation_id_number", maximum=50
    )
    pub_date_gte = _warn_pre_fr_date(_validate_date(pub_date_gte, "pub_date_gte"), "pub_date_gte")
    pub_date_lte = _warn_pre_fr_date(_validate_date(pub_date_lte, "pub_date_lte"), "pub_date_lte")
    comment_date_gte = _validate_date(comment_date_gte, "comment_date_gte")
    comment_date_lte = _validate_date(comment_date_lte, "comment_date_lte")
    effective_date_gte = _validate_date(effective_date_gte, "effective_date_gte")
    effective_date_lte = _validate_date(effective_date_lte, "effective_date_lte")
    _check_date_range(pub_date_gte, pub_date_lte, "publication_date")
    _check_date_range(comment_date_gte, comment_date_lte, "comment_date")
    _check_date_range(effective_date_gte, effective_date_lte, "effective_date")
    cfr_title_str, cfr_part_str = _validate_cfr(cfr_title, cfr_part)
    presidential_document_type = _reject_empty_list(
        presidential_document_type, "presidential_document_type"
    )
    if executive_order_number is not None and executive_order_number < 1:
        raise _UserInputError(
            f"executive_order_number must be a positive EO number (e.g. 14275). Got {executive_order_number}."
        )
    if far_council and agencies:
        raise _UserInputError(
            "far_council=True cannot be combined with agencies: it already "
            "selects documents filed jointly by DoD, GSA and NASA. Drop agencies."
        )

    # Require at least one real filter. An unfiltered search_documents() call
    # silently returned the Federal Register's 10,000-doc "most recent"
    # default as if those were search hits, which is very confusing UX.
    if not any([
        far_council,
        agencies, doc_types, term, docket_id, regulation_id_number,
        pub_date_gte, pub_date_lte,
        comment_date_gte, comment_date_lte,
        effective_date_gte, effective_date_lte,
        correction is not None, significant is not None,
        cfr_title_str, presidential_document_type, executive_order_number,
    ]):
        raise _UserInputError(
            "search_documents requires at least one filter. Typical: "
            "term=<keywords>, agencies=[<slug>], doc_types=['RULE'], or a "
            "publication_date range. Calling without filters silently "
            "returns the Federal Register's 10,000-doc unfiltered default."
        )

    filters: dict[str, Any] = dict(
        doc_types=doc_types, term=term,
        docket_id=docket_id, regulation_id_number=regulation_id_number,
        pub_date_gte=pub_date_gte, pub_date_lte=pub_date_lte,
        comment_date_gte=comment_date_gte, comment_date_lte=comment_date_lte,
        effective_date_gte=effective_date_gte, effective_date_lte=effective_date_lte,
        correction=correction, significant=significant,
        cfr_title=cfr_title_str, cfr_part=cfr_part_str,
        presidential_document_type=presidential_document_type,
        executive_order_number=executive_order_number,
    )
    if far_council:
        max_far_page = -(-_FAR_COUNCIL_SCAN_CAP // per_page)
        if page > max_far_page:
            raise _UserInputError(
                f"page={page} exceeds the FAR Council scan cap of {_FAR_COUNCIL_SCAN_CAP} "
                f"documents (max page {max_far_page} at per_page={per_page}). "
                f"Use a smaller page, a larger per_page, or narrow with a publication date range."
            )
        data = await _far_council_search(filters, per_page=per_page, page=page, order=order)
        _drop_null_presidential_fields(data)
        return data
    if page > _MAX_API_PAGE:
        raise _UserInputError(
            f"page={page} is past the Federal Register's 50-page limit: the API "
            f"returns page 1 again for any later page. Use per_page=100 (pages "
            f"1-50 then reach 5,000 documents) or split the publication date "
            f"range into smaller searches."
        )

    # The API treats per_page=1 as 20. Ask for pages of 2 and keep the one
    # document that page `page` of size 1 would hold.
    wire_per_page, wire_page, pick = per_page, page, None
    if per_page == 1:
        wire_per_page, wire_page, pick = 2, (page + 1) // 2, (page - 1) % 2

    qs = _build_search_params(
        agencies=agencies, **filters,
        per_page=wire_per_page, page=wire_page, order=order,
    )
    data = await _get(f"{BASE_URL}/documents.json?{qs}")
    if isinstance(data, dict):
        if not isinstance(data.get("results"), list):
            data["results"] = []  # zero-hit answers can omit the key or return null
        if pick is not None:
            data["results"] = data["results"][pick:pick + 1]
        if isinstance(data.get("count"), int) and data["count"] >= _COUNT_CAP:
            data["count_capped"] = True
            data["count_note"] = (
                "The Federal Register stops counting search hits at 10,000, so the "
                "true number is higher. get_facet_counts (facet='type' or 'yearly') "
                "with the same filters gives the true number."
            )
    if agencies and _EMPTY_FAR_SLUG in agencies and isinstance(data, dict):
        data["note"] = _EMPTY_FAR_SLUG_NOTE
    _drop_null_presidential_fields(data)
    _fix_paging(data, per_page=per_page)
    return data


@mcp.tool(annotations={"title": "Get Document", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_document(
    document_number: str,
) -> dict[str, Any]:
    """Get full details for a single Federal Register document by number.

    Returns all available fields including full text URLs, docket info,
    RIN details, page views, topics, corrections, and CFR references.

    Document numbers look like '2026-03065' (modern), 'E9-12940' or
    'X94-70302' (legacy pre-2011 archive), or 'C1-2026-01234' (corrections).
    """
    dn = _validate_doc_number(document_number)
    return await _get(f"{BASE_URL}/documents/{dn}.json")


@mcp.tool(annotations={"title": "Get Documents Batch", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_documents_batch(
    document_numbers: list[str],
) -> dict[str, Any]:
    """Fetch multiple documents in one call (up to ~20).

    Pass a list of document numbers to fetch up to about 20 in one call.
    Always returns {count, results, [errors]}; errors.not_found lists any
    requested numbers the API could not locate. Results come back in the
    order requested. Image metadata (images, images_metadata) is left out
    to keep batches small; get_document returns it.
    """
    if not document_numbers:
        raise _UserInputError("document_numbers list cannot be empty.")
    if len(document_numbers) > 20:
        raise _UserInputError(f"Max 20 documents per batch. Got {len(document_numbers)}.")

    validated = [_validate_doc_number(d, field=f"document_numbers[{i}]")
                 for i, d in enumerate(document_numbers)]
    nums = ",".join(validated)
    data = await _get(f"{BASE_URL}/documents/{nums}.json")
    # Round 6 fix: a 1-document request (or a multi-request deduped to one
    # by the API) can come back as the bare document object with no
    # count/results wrapper. Normalize so callers can always iterate
    # data["results"].
    if isinstance(data, dict) and "results" not in data and "document_number" in data:
        data = {"count": 1, "results": [data]}
    if isinstance(data, dict):
        if not isinstance(data.get("results"), list):
            data["results"] = []
        if data.get("count") is None:
            data["count"] = len(data["results"])
        position = {n.upper(): i for i, n in reversed(list(enumerate(validated)))}
        results = [d for d in data["results"] if isinstance(d, dict)]
        for d in results:
            d.pop("images", None)
            d.pop("images_metadata", None)
        results.sort(key=lambda d: position.get(str(d.get("document_number") or "").upper(), len(position)))
        data["results"] = results
    return data


@mcp.tool(annotations={"title": "Get Facet Counts", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_facet_counts(
    facet: Literal[
        "type", "agency", "topic",
        "daily", "weekly", "monthly", "quarterly", "yearly",
    ],
    agencies: list[str] | None = None,
    doc_types: list[Literal["PRORULE", "RULE", "NOTICE", "PRESDOCU"]] | None = None,
    term: str | None = None,
    pub_date_gte: str | None = None,
    pub_date_lte: str | None = None,
    cfr_title: int | None = None,
    cfr_part: str | int | None = None,
    presidential_document_type: list[Literal["executive_order", "proclamation", "memorandum", "determination", "notice", "presidential_order", "other"]] | None = None,
) -> dict[str, Any]:
    """Get document counts grouped by type, agency, topic, or time period.

    Accepts the same filter conditions as search_documents. Returns
    aggregated counts without individual document results.

    Facets: type, agency, topic (categorical) plus daily, weekly, monthly,
    quarterly, yearly (publication-date buckets, useful for trend lines).

    Useful for understanding the volume of rulemaking by agency, type, or
    over time within a date range before drilling into specific documents.

    presidential_document_type (executive_order, proclamation, memorandum,
    determination, notice, presidential_order, other) narrows to one kind
    of presidential document, e.g. executive orders per month.

    At least one filter (agencies, doc_types, term, pub_date_gte/lte,
    cfr_title, or presidential_document_type) is required. An unfiltered
    facet query returns the entire all-time aggregate.

    FAR Council counts: facets cannot express "filed by DoD AND GSA AND
    NASA", and no single agency slug covers FAR documents (OFPP only from
    about mid-2025; 'federal-acquisition-regulation-system' holds 2 documents
    ever). Count FAR rules with search_documents(far_council=True,
    doc_types=[...], pub_date_gte/lte=...) and read its count.
    """
    agencies = _reject_empty_list(agencies, "agencies")
    agencies = _reject_empty_strings_in_list(agencies, field="agencies")
    doc_types = _reject_empty_list(doc_types, "doc_types")
    _validate_no_control_chars(term, field="term")
    term = _clamp_str_len(_strip_or_none(term), field="term", maximum=500)
    pub_date_gte = _warn_pre_fr_date(
        _validate_date(pub_date_gte, "pub_date_gte"), "pub_date_gte"
    )
    pub_date_lte = _warn_pre_fr_date(
        _validate_date(pub_date_lte, "pub_date_lte"), "pub_date_lte"
    )
    _check_date_range(pub_date_gte, pub_date_lte, "publication_date")
    cfr_title_str, cfr_part_str = _validate_cfr(cfr_title, cfr_part)
    presidential_document_type = _reject_empty_list(
        presidential_document_type, "presidential_document_type"
    )

    if not any([
        agencies, doc_types, term, pub_date_gte, pub_date_lte, cfr_title_str,
        presidential_document_type,
    ]):
        raise _UserInputError(
            "get_facet_counts requires at least one filter "
            "(agencies, doc_types, term, pub_date_gte/lte, cfr_title, or "
            "presidential_document_type). "
            "An unfiltered query returns all-time aggregates and is rarely useful."
        )

    params: list[tuple[str, str]] = []
    if agencies:
        for a in agencies:
            params.append(("conditions[agencies][]", a))
    if doc_types:
        for t in doc_types:
            params.append(("conditions[type][]", t))
    if term:
        params.append(("conditions[term]", term))
    if pub_date_gte:
        params.append(("conditions[publication_date][gte]", pub_date_gte))
    if pub_date_lte:
        params.append(("conditions[publication_date][lte]", pub_date_lte))
    if cfr_title_str:
        params.append(("conditions[cfr][title]", cfr_title_str))
    if cfr_part_str:
        params.append(("conditions[cfr][part]", cfr_part_str))
    for t in presidential_document_type or []:
        params.append(("conditions[presidential_document_type][]", t))

    qs = urllib.parse.urlencode(params) if params else ""
    url = f"{BASE_URL}/documents/facets/{facet}"
    if qs:
        url += f"?{qs}"
    data = await _get(url)
    if agencies and _EMPTY_FAR_SLUG in agencies and isinstance(data, dict):
        # Facet answers are keyed by bucket name; "note" cannot collide with
        # a document type, agency slug, topic or date bucket.
        data["note"] = _EMPTY_FAR_SLUG_NOTE
    return data


@mcp.tool(annotations={"title": "Get Public Inspection", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def get_public_inspection(
    agency_filter: str | None = None,
    keyword_filter: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Get current public inspection documents (pre-publication).

    Public inspection documents are FR documents filed for publication but
    not yet published. Updated business days only.

    The current-PI endpoint does NOT support server-side filtering. This
    tool fetches all current PI documents and filters client-side by
    agency and/or keyword in the title.

    Useful for getting early notice of upcoming regulatory actions.

    Parameters:
    - agency_filter: case-insensitive substring match against agency slugs,
      names, and short names. Sub-agencies are included: PI documents list
      only the FILING sub-agency, so the filter is also matched against the
      Federal Register agency list and every agency below a matching one
      counts ('defense-department' or 'DOD' also returns Army, Navy, Air
      Force, Corps of Engineers and Defense Logistics Agency filings).
      filters_applied.includes_sub_agencies says whether that worked.
    - keyword_filter: substring match against document titles
    - limit: max documents returned after filtering (default 50, max 500).
      Unfiltered dumps can exceed 170KB; narrow with filters or raise the cap.
    """
    limit = _clamp(limit, field="limit", lo=1, hi=500)
    _validate_no_control_chars(agency_filter, field="agency_filter")
    _validate_no_control_chars(keyword_filter, field="keyword_filter")
    agency_filter = _strip_or_none(agency_filter)
    keyword_filter = _strip_or_none(keyword_filter)

    data = await _get(f"{BASE_URL}/public-inspection-documents/current.json")

    results = data.get("results") or []
    includes_sub_agencies: bool | None = None

    if agency_filter:
        # Round 6 fix: PI documents carry only the filing sub-agency, and
        # slug-only matching made parent-agency filters silently return
        # nothing. Match against slug, name, and raw_name, and also try
        # the filter with hyphens as spaces so slug-style input can hit
        # the human-readable names. Short single-token acronyms (e.g. 'EPA',
        # 'DOD', 'VA') use exact short_name/slug equality or word/hyphen-
        # boundary tokens so 'EPA' does not match 'dEPAartment'.
        agency_lower = agency_filter.lower()
        agency_spaced = agency_lower.replace("-", " ")
        short_token_re = (
            re.compile(rf"(?<![a-z0-9]){re.escape(agency_lower)}(?![a-z0-9])")
            if re.fullmatch(r"[a-z0-9]{1,5}", agency_lower)
            else None
        )

        def _text_match(a: dict[str, Any], keys: tuple[str, ...]) -> bool:
            if short_token_re is not None:
                for k in ("short_name", "slug"):
                    if k in keys and str(a.get(k) or "").strip().lower() == agency_lower:
                        return True
                return any(
                    short_token_re.search(str(a.get(k) or "").lower()) is not None
                    for k in keys
                )
            blob = " ".join(str(a.get(k) or "") for k in keys).lower()
            return agency_lower in blob or agency_spaced in blob

        # FR-1 (1.0.13): a parent filter must also catch filings by its
        # sub-agencies (Army, Navy, DLA... under DoD). The agency list gives
        # each agency's parent_id; take every matching agency and everything
        # below it.
        family_ids: set[Any] = set()
        includes_sub_agencies = False
        try:
            agency_list = await _get(f"{BASE_URL}/agencies.json")
            if isinstance(agency_list, list):
                children: dict[Any, list[Any]] = {}
                for a in agency_list:
                    if isinstance(a, dict) and a.get("parent_id") is not None:
                        children.setdefault(a["parent_id"], []).append(a.get("id"))
                stack = [
                    a.get("id") for a in agency_list
                    if isinstance(a, dict) and a.get("id") is not None
                    and _text_match(a, ("slug", "name", "short_name"))
                ]
                while stack:
                    agency_id = stack.pop()
                    if agency_id in family_ids:
                        continue
                    family_ids.add(agency_id)
                    stack.extend(children.get(agency_id, []))
                includes_sub_agencies = True
        except Exception:
            # Agency list unavailable: fall back to matching the filing
            # agency only, and say so in filters_applied.
            family_ids = set()

        def _agency_match(doc: dict[str, Any]) -> bool:
            for a in (doc.get("agencies") or []):
                if not isinstance(a, dict):
                    continue
                if _text_match(a, ("slug", "name", "raw_name")):
                    return True
                if a.get("id") in family_ids or a.get("parent_id") in family_ids:
                    return True
            return False

        results = [d for d in results if _agency_match(d)]

    if keyword_filter:
        kw_lower = keyword_filter.lower()
        results = [
            d for d in results
            if kw_lower in (d.get("title") or "").lower()
        ]

    total_matched = len(results)
    truncated = total_matched > limit
    results = results[:limit]

    answer: dict[str, Any] = {
        "total_pi_documents": data.get("count") or 0,
        "filtered_count": total_matched,
        "returned": len(results),
        "truncated": truncated,
        "filters_applied": {
            "agency": agency_filter,
            "includes_sub_agencies": includes_sub_agencies,
            "keyword": keyword_filter,
            "limit": limit,
        },
        "documents": results,
    }
    if includes_sub_agencies is False:
        answer["note"] = (
            "The Federal Register agency hierarchy could not be loaded, so "
            "sub-agency filings under a parent agency were not expanded. "
            "Results reflect direct filing-agency text matches only; retry "
            "or filter by the specific sub-agency name."
        )
    return answer


@mcp.tool(annotations={"title": "List Agencies", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def list_agencies(
    query: str | None = None,
    include_detail: bool = False,
) -> dict[str, Any]:
    """List agencies with their IDs, names, slugs, and parent agencies.

    Use the 'slug' values with search_documents() and other tools.
    Common procurement slugs:
    - defense-department (DoD)
    - general-services-administration (GSA)
    - national-aeronautics-and-space-administration (NASA)
    - defense-acquisition-regulations-system (DARS/DFARS)
    - federal-procurement-policy-office (OFPP and the CAS Board)
    - small-business-administration (SBA)
    - veterans-affairs-department (VA)

    The FAR has no single slug. FAR rules and notices are filed jointly
    under DoD, GSA and NASA; OFPP was added only from about mid-2025, so
    the OFPP slug misses earlier FAR rules. The agency named 'Federal
    Acquisition Regulation System' (federal-acquisition-regulation-system)
    holds 2 documents ever; it carries a note in these results. For FAR
    documents use search_documents(far_council=True) or
    open_comment_periods(far_council=True).

    Parameters:
    - query: optional case-insensitive substring match against name, short_name,
      and slug. Recommended: narrow results before pulling full detail.
    - include_detail: if False (default), returns only id/name/short_name/slug/parent_id.
      If True, returns all fields (description, urls, etc.). The full dump is ~700KB.
    """
    _validate_no_control_chars(query, field="query")
    query = _clamp_str_len(_strip_or_none(query), field="query", maximum=200)
    data = await _get(f"{BASE_URL}/agencies.json")

    if not isinstance(data, list):
        raise _unavailable("sent an unreadable response")

    results = [a for a in data if isinstance(a, dict)]
    if query:
        q = query.lower()
        results = [
            a for a in results
            if q in (a.get("name") or "").lower()
            or q in (a.get("short_name") or "").lower()
            or q in (a.get("slug") or "").lower()
        ]

    if not include_detail:
        slim_fields = ("id", "name", "short_name", "slug", "parent_id")
        results = [{k: a.get(k) for k in slim_fields} for a in results]
    results = [
        {**a, "note": _EMPTY_FAR_SLUG_NOTE} if a.get("slug") == _EMPTY_FAR_SLUG else a
        for a in results
    ]

    return {
        "total_agencies": len(data),
        "returned": len(results),
        "query": query,
        "include_detail": include_detail,
        "agencies": results,
    }


# ---------------------------------------------------------------------------
# Workflow tools
# ---------------------------------------------------------------------------

_OPEN_COMMENT_SCAN_CAP = 500
_OPEN_COMMENT_PAGE_SIZE = 100
_COMMENT_DEADLINE_VERIFICATION_NOTE = (
    "Dates and total_open come from Federal Register API comments_close_on metadata. "
    "complete describes scanning matching indexed records, not verification of every "
    "currently open opportunity or its controlling deadline. Metadata can conflict "
    "with a publication's DATES section, especially after an extension or reopening; "
    "a zero result does not prove no comments are accepted. Use search_documents "
    "with the docket_id or subject term, then get_document to read DATES and the "
    "linked official publication, including later extension or reopening notices, "
    "before deciding the controlling deadline."
)


@mcp.tool(annotations={"title": "Open Comment Periods", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def open_comment_periods(
    agencies: list[str] | None = None,
    term: str | None = None,
    limit: int = 50,
    far_council: bool = False,
) -> dict[str, Any]:
    """Find source-reported open comment periods, soonest indexed deadline first.

    Covers proposed rules, notices, AND final/interim rules that accept
    comments (dozens of RULE-type documents have open periods at any time).
    Queries for comment close date >= today, scans up to 500 matching
    documents oldest-published first (where the soonest deadlines live),
    sorts by close date, and returns the first `limit`.

    Source scope: total_open is the API's matching metadata count;
    scanned is how many this call examined. When total_open exceeds
    scanned, narrow with agencies/term for complete indexed coverage. A very
    recently published document with an unusually short comment window
    can fall outside the scan in that oversubscribed case.

    complete means the matching indexed records were scanned, not that every
    currently open opportunity or controlling deadline was verified. The API's
    comments_close_on metadata can disagree with DATES after an extension or
    reopening. Even a zero result needs docket/subject search_documents and
    get_document DATES/linked publication checks before ruling out comments.

    Default: searches all agencies. Pass agency slugs to narrow scope,
    e.g. ['defense-acquisition-regulations-system'] for DFARS or
    ['general-services-administration'] for GSA and GSAR.

    Parameters:
    - far_council: True for open FAR proposed rules and FAR information
      collections (documents filed jointly by DoD, GSA and NASA; there is no
      single FAR agency slug and the OFPP tag only appears from about
      mid-2025). Cannot be combined with agencies.
    - limit: max documents returned after sorting (default 50, max 100).
      Unfiltered dumps across all agencies can approach 200KB; several
      broad agencies together (e.g. DoD + GSA) can pass 100KB, so lower
      limit for those.
    """
    agencies = _reject_empty_list(agencies, "agencies")
    limit = _clamp(limit, field="limit", lo=1, hi=100)

    today = _eastern_today()

    results: list[dict[str, Any]] = []
    total_open = 0
    count_is_lower_bound = False
    far_scan: dict[str, Any] | None = None
    max_pages = _OPEN_COMMENT_SCAN_CAP // _OPEN_COMMENT_PAGE_SIZE
    for page_num in range(1, max_pages + 1):
        data = await search_documents(
            agencies=agencies,
            doc_types=["PRORULE", "RULE", "NOTICE"],
            term=term,
            comment_date_gte=today,
            per_page=_OPEN_COMMENT_PAGE_SIZE,
            page=page_num,
            order="oldest",
            far_council=far_council,
        )
        total_open = data.get("count") or 0
        count_is_lower_bound = count_is_lower_bound or bool(
            data.get("count_is_lower_bound") or data.get("count_capped")
        )
        if far_council and isinstance(data.get("far_council"), dict):
            far_scan = data["far_council"]
        page_results = data.get("results") or []
        results.extend(page_results)
        if len(page_results) < _OPEN_COMMENT_PAGE_SIZE or len(results) >= total_open:
            break

    results.sort(key=lambda x: x.get("comments_close_on") or "9999-99-99")
    returned = results[:limit]

    complete = not count_is_lower_bound and len(results) >= total_open
    answer: dict[str, Any] = {
        "as_of": today,
        "total_open": total_open,
        "scanned": len(results),
        "scan_cap": _OPEN_COMMENT_SCAN_CAP,
        "returned": len(returned),
        "limit": limit,
        "documents": returned,
        "complete": complete,
        "truncated": not complete or len(returned) < total_open,
        "deadline_source": "Federal Register API comments_close_on metadata",
        "deadline_verification_note": _COMMENT_DEADLINE_VERIFICATION_NOTE,
    }
    if count_is_lower_bound:
        answer["total_open_is_lower_bound"] = True
    if far_scan is not None:
        answer["far_council"] = far_scan
    if not complete:
        answer["note"] = (
            "This is an incomplete scan. Documents outside the scan can close "
            "earlier than the returned deadlines; these are the soonest deadlines "
            "among scanned documents only. Narrow with agencies or term for "
            "exhaustive coverage. Use search_documents with comment_date_gte/lte "
            "to check a specific deadline window."
        )
    return answer


@mcp.tool(annotations={"title": "FAR Case History", "readOnlyHint": True, "destructiveHint": False, "openWorldHint": True})
async def far_case_history(docket_id: str) -> dict[str, Any]:
    """Get all Federal Register documents for a FAR/DFARS case or FAC.

    Pass a docket ID like 'FAR Case 2023-008' (or a FAC number like
    'FAC 2025-06'). Runs BOTH a docket-id search and a quoted full-text
    search, then merges the two result sets (deduped by document number)
    in chronological order to show the full rulemaking progression:
    ANPRM -> proposed rule -> final rule -> corrections. The dual query
    matters: FAC introduction and companion documents often carry only
    internal docket numbers, so a docket-only search returns a partial set.

    Docket matching is token-based, not substring: 'FAR Case 2023' matches
    all 2023 cases (token '2023' matches '2023-008'), but a partial token
    like 'FAR Case 20' matches nothing. Be specific to avoid false positives.

    Each document carries matched_by: 'docket' or 'docket+text' when its
    docket ids name the case, 'text' when it only mentions the case in its
    text (regulatory agendas, related or companion cases, FAC
    introductions, public meetings). Read 'text' matches with care.

    Each underlying search returns at most 100 documents. truncated=True
    flags that one of the searches hit that cap (docket_matches and
    term_matches carry the API's full counts); narrow the docket_id if so.

    Minimum docket_id length is 3 characters to prevent token matches that
    return unrelated documents (e.g. 'x' matched 65 random dockets in 0.1.x).
    """
    docket_id = _require_min_length(docket_id, field="docket_id", minimum=3)
    docket_id = _clamp_str_len(docket_id, field="docket_id", maximum=200)

    docket_data = await search_documents(
        docket_id=docket_id,
        per_page=100,
        order="oldest",
    )
    term_data = await search_documents(
        term=f'"{docket_id}"',
        per_page=100,
        order="oldest",
    )

    docket_results = docket_data.get("results", []) or []
    term_results = term_data.get("results", []) or []

    merged: dict[str, dict[str, Any]] = {}
    docket_numbers = {d.get("document_number") for d in docket_results}
    term_numbers = {d.get("document_number") for d in term_results}
    for i, doc in enumerate(docket_results + term_results):
        key = doc.get("document_number") or f"_missing_number_{i}"
        if key not in merged:
            number = doc.get("document_number")
            in_docket = number is not None and number in docket_numbers
            in_text = number is not None and number in term_numbers
            doc["matched_by"] = (
                "docket+text" if in_docket and in_text
                else "docket" if in_docket or (number is None and i < len(docket_results))
                else "text"
            )
            merged[key] = doc
    documents = sorted(
        merged.values(), key=lambda d: d.get("publication_date") or "9999-99-99"
    )

    docket_count = docket_data.get("count") or 0
    term_count = term_data.get("count") or 0
    truncated = (
        docket_count > len(docket_results) or term_count > len(term_results)
    )

    answer: dict[str, Any] = {
        "docket_id": docket_id,
        "total_documents": len(documents),
        "docket_matches": docket_count,
        "term_matches": term_count,
        "truncated": truncated,
        "documents": documents,
    }
    if truncated:
        answer["note"] = (
            "One or both underlying searches hit the 100-document cap "
            f"(docket_matches={docket_count}, term_matches={term_count}). "
            "Pass a more specific docket_id (e.g. 'FAR Case 2023-008') or use "
            "search_documents with a publication date range to retrieve the rest."
        )
    return answer


# ---------------------------------------------------------------------------
# Strict parameter validation
# ---------------------------------------------------------------------------

def _forbid_extra_params_on_all_tools() -> None:
    """Set extra='forbid' on every registered tool's pydantic arg model.

    MCPServer's default is extra='ignore', which silently drops unknown
    parameter names. A typo like search_documents(keyword='acquisition')
    (real param is `term`) would succeed with the typo silently discarded,
    leaving the tool to hit the API with no filter. extra='forbid' raises
    "Extra inputs are not permitted" on typos before any HTTP call.
    """
    for tool in mcp._tool_manager.list_tools():
        am = tool.fn_metadata.arg_model
        am.model_config = {**am.model_config, "extra": "forbid"}
        am.model_rebuild(force=True)


def _with_running_tool(name: str, fn):
    """Wrap a tool function so _fetch knows which tool is running."""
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


_forbid_extra_params_on_all_tools()
_track_running_tool_on_all_tools()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
