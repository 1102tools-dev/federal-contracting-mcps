# SPDX-License-Identifier: MIT
# Copyright (c) James Jenrette / 1102tools
"""Regulations.gov MCP server.

Federal rulemaking dockets, documents, public comments, and comment period
tracking. Requires a free api.data.gov key in REGULATIONS_GOV_API_KEY; without
it, data tools return setup instructions. The hosted deployment
(REGULATIONS_HOSTED=1) uses the publisher key.

Complements the Federal Register MCP (what was published) by providing the
rulemaking docket structure, public comments, and comment period status.
"""

from __future__ import annotations

import collections
import contextvars
import html as _html
import json as _json
import math
import os
import time
import re
import urllib.parse
from datetime import date as _date, datetime as _datetime, timedelta as _timedelta, timezone as _timezone
from typing import Any, Literal

try:
    from zoneinfo import ZoneInfo as _ZoneInfo

    _EASTERN: Any = _ZoneInfo("America/New_York")
except Exception:  # no tz database in the image: fall back to the US rules below
    _EASTERN = None

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from ._throughput import RegulationsGovPacer
from ._pacing import (
    FederalApiPacer,
    government_limited_message,
    government_unavailable_message,
    minutes_text,
)
from ._response_cache import HOUR, MINUTE, ResponseCache, cache_key
from .constants import (
    BASE_URL,
    DEFAULT_PAGE_SIZE,
    DEFAULT_TIMEOUT,
    MAX_TOOL_PAGE_SIZE,
    MIN_PAGE_SIZE,
    PROCUREMENT_AGENCIES,
    USER_AGENT,
)

class UserInputError(ValueError, ToolError):
    """Anticipated input repair guidance, compatible with helpers and MCP SDKs."""


class GovernmentApiError(ToolError):
    """Regulations.gov is down, slow, limiting, or returned a systemic error."""


class RateLimitError(GovernmentApiError):
    """Regulations.gov or the local hourly budget rejected the request due to rate limits."""


mcp = MCPServer(
    "regulationsgov",
    version=__version__,
    # Regulations.gov authenticates in the query string and HTTPX logs full
    # request URLs at INFO. Do not allow credentials into host stderr logs.
    log_level="WARNING",
)

# Every data tool calls the Regulations.gov API (open-world); the status tool
# only inspects local configuration.
_OPEN_WORLD = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
_LOCAL_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}


# ---------------------------------------------------------------------------
# Defensive helpers (ported from sam-gov / ecfr / bls-oews hardening)
# ---------------------------------------------------------------------------

def _safe_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    return [value]


def _clamp(value: int, *, field: str, lo: int, hi: int) -> int:
    if value < lo:
        raise UserInputError(f"{field} must be >= {lo}. Got {value}.")
    if value > hi:
        raise UserInputError(f"{field} exceeds maximum of {hi}. Got {value}. Paginate instead.")
    return value


_HTML_MARK_RE = re.compile(r"<(?:!doctype|html)", re.IGNORECASE)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.IGNORECASE | re.DOTALL)


def _redact_sensitive_text(text: str, api_key: str | None = None) -> str:
    """Remove raw and URL-encoded credential values from untrusted text."""
    result = text
    if api_key:
        variants = {
            api_key,
            urllib.parse.quote(api_key, safe=""),
            urllib.parse.quote_plus(api_key),
        }
        for value in sorted(variants, key=len, reverse=True):
            result = result.replace(value, "[REDACTED]")
    return result


def _redact_sensitive_payload(value: Any, api_key: str | None = None) -> Any:
    if isinstance(value, str):
        return _redact_sensitive_text(value, api_key)
    if isinstance(value, dict):
        return {
            key: _redact_sensitive_payload(item, api_key)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_sensitive_payload(item, api_key) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_sensitive_payload(item, api_key) for item in value)
    return value


def _clean_error_body(text: Any, api_key: str | None = None) -> str:
    if text is None:
        return "(empty body)"
    if isinstance(text, bytes):
        try:
            text = text.decode("utf-8", errors="replace")
        except Exception:
            text = repr(text)
    if not isinstance(text, str):
        text = str(text)
    if not text.strip():
        return "(empty body)"
    text = _redact_sensitive_text(text, api_key)
    if not _HTML_MARK_RE.search(text):
        return text[:400]
    pieces: list[str] = []
    title = _TITLE_RE.search(text)
    if title:
        pieces.append(re.sub(r"\s+", " ", title.group(1)).strip())
    h1 = _H1_RE.search(text)
    if h1:
        h1_text = re.sub(r"\s+", " ", h1.group(1)).strip()
        if h1_text and (not pieces or h1_text != pieces[0]):
            pieces.append(h1_text)
    return " - ".join(pieces) if pieces else "upstream returned HTML page"


# ---------------------------------------------------------------------------
# Input validation
# ---------------------------------------------------------------------------

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_SEARCH_TERM_MAX = 500
_ID_MAX_LEN = 128

_YYYYMMDD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_YYYYMMDD_HMS_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

# Valid sort fields per Regulations.gov API docs
_DOCUMENT_SORT_FIELDS = {
    "postedDate", "lastModifiedDate", "title", "documentId", "commentEndDate",
}
_COMMENT_SORT_FIELDS = {"postedDate", "lastModifiedDate", "documentId"}
_DOCKET_SORT_FIELDS = {"title", "docketId", "lastModifiedDate"}


def _validate_sort(value: Any, *, field: str, valid_fields: set[str]) -> str | None:
    """Validate a sort parameter: comma-separated fields, each with an
    optional leading '-'. The API documents multi-field sorts, and its own
    deep-pagination recipe requires 'lastModifiedDate,documentId'."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise UserInputError(f"{field} must be a string like '-postedDate'.")
    s = value.strip()
    if not s:
        raise UserInputError(
            f"{field} cannot be empty or whitespace. Omit {field} to use the default sort."
        )
    parts = [p.strip() for p in s.split(",")]
    if any(not p for p in parts):
        raise UserInputError(f"{field}={value!r} has an empty entry in the comma list.")
    for part in parts:
        bare = part[1:] if part.startswith("-") else part
        if bare not in valid_fields:
            sample = ", ".join(sorted(valid_fields))
            raise UserInputError(
                f"{field} entry {part!r} is not a valid sort field. "
                f"Use one of: {sample} (prefix with '-' for descending; "
                f"comma-separate for multi-field sorts)."
            )
    return ",".join(parts)


def _validate_date_ymd(value: str | None, *, field: str) -> str | None:
    """YYYY-MM-DD with real calendar check. Regulations.gov rejects everything else."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise UserInputError(f"{field} must be a YYYY-MM-DD string. Got {type(value).__name__}.")
    s = value.strip()
    if not s:
        raise UserInputError(
            f"{field} cannot be empty or whitespace. Pass None to skip the filter "
            f"or a YYYY-MM-DD date."
        )
    if not _YYYYMMDD_RE.match(s):
        raise UserInputError(
            f"{field}={value!r} must be YYYY-MM-DD (e.g. '2026-04-18'). "
            f"ISO 8601 with T/Z is rejected by the API."
        )
    try:
        parts = s.split("-")
        _date(int(parts[0]), int(parts[1]), int(parts[2]))
    except (ValueError, IndexError) as exc:
        raise UserInputError(f"{field}={value!r} is not a valid calendar date: {exc}") from exc
    return s


def _validate_datetime_ymdhms(value: str | None, *, field: str) -> str | None:
    """'YYYY-MM-DD HH:MM:SS' (space-separated). This is a Regulations.gov quirk;
    the modified-date filters require this exact format, not ISO 8601."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise UserInputError(f"{field} must be a datetime string.")
    s = value.strip()
    if not s:
        raise UserInputError(
            f"{field} cannot be empty or whitespace. Pass None to skip the filter "
            f"or 'YYYY-MM-DD HH:MM:SS'."
        )
    if not _YYYYMMDD_HMS_RE.match(s):
        raise UserInputError(
            f"{field}={value!r} must be 'YYYY-MM-DD HH:MM:SS' (space-separated, "
            f"24-hour time, no T or Z). Example: '2026-04-18 14:30:00'. "
            f"ISO 8601 is rejected by the API."
        )
    try:
        _datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except ValueError as exc:
        raise UserInputError(f"{field}={value!r} is not a valid datetime: {exc}") from exc
    return s


def _check_date_range(
    ge: str | None, le: str | None, *, field_pair: tuple[str, str]
) -> None:
    """Reject a range where the ge bound is after the le bound."""
    if ge and le and ge > le:
        raise UserInputError(
            f"{field_pair[0]}={ge!r} is after {field_pair[1]}={le!r}. "
            f"The 'ge' (>=) bound must be <= the 'le' (<=) bound."
        )


def _validate_search_term(value: str | None, *, field: str = "search_term") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise UserInputError(f"{field} must be a string.")
    # Check raw value for control chars BEFORE strip() eats \n/\r/\t.
    if _CONTROL_CHARS_RE.search(value) or any(c in value for c in ("\n", "\r", "\t")):
        raise UserInputError(
            f"{field}={value!r} contains control characters. Remove them and retry."
        )
    s = value.strip()
    if not s:
        raise UserInputError(
            f"{field} cannot be empty or whitespace. Pass None to skip the filter."
        )
    if len(s) > _SEARCH_TERM_MAX:
        raise UserInputError(
            f"{field} exceeds {_SEARCH_TERM_MAX} chars. Regulations.gov silently "
            f"truncates long searches -- narrow your query first."
        )
    return s


_AGENCY_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9\-_]{0,19}$")


def _validate_agency_id(value: str | None, *, field: str = "agency_id") -> str | None:
    """Agency IDs are short letter-prefixed codes (FAR, DARS, GSA, DoD, etc).
    Comma-separated lists are accepted: the API documents
    filter[agencyId]=GSA,EPA as the multi-agency form (verified live).

    Empty string is explicitly rejected so that callers do not accidentally
    issue an unfiltered query that returns every document in Regulations.gov
    (verified live: empty string returns ~1.95M records).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise UserInputError(f"{field} must be a string.")
    s = value.strip()
    if not s:
        raise UserInputError(
            f"{field} cannot be empty. An empty agency_id returns ALL "
            f"documents in Regulations.gov (~1.95M). Pass None to skip the "
            f"filter or a valid agency code like 'FAR', 'DARS', 'GSA'."
        )
    tokens = [t.strip() for t in s.split(",")]
    if any(not t for t in tokens):
        raise UserInputError(
            f"{field}={value!r} has an empty entry in the comma list. "
            f"Use 'FAR,GSA' with no trailing comma."
        )
    for token in tokens:
        if not _AGENCY_ID_RE.match(token):
            raise UserInputError(
                f"{field} entry {token!r} is not a valid agency code. Agency "
                f"codes are short letter-prefixed strings like 'FAR', 'DARS', "
                f"'GSA', 'DoD'; comma-separate for multiple agencies."
            )
    return ",".join(tokens)


_ID_SAFE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_.]{0,%d}$" % (_ID_MAX_LEN - 1))
_OBJECT_ID_RE = re.compile(r"^[0-9a-fA-F]{10,32}$")


def _validate_optional_id(value: str | None, *, field: str) -> str | None:
    """Optional-ID params: None skips the filter; empty string is REJECTED.

    Before this guard, docket_id='' silently dropped the filter and searched
    all ~2M documents / ~26M comments: the exact empty-string bug class the
    0.2.0 release headline-fixed for agency_id, left open here.
    """
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        raise UserInputError(
            f"{field} cannot be empty or whitespace. An empty {field} would "
            f"silently drop the filter and search the entire corpus. Pass "
            f"None to skip the filter."
        )
    return _validate_id(value, field=field)


def _validate_comment_on_id(value: str | None, *, field: str = "comment_on_id") -> str | None:
    """filter[commentOnId] takes the document's hex objectId, NOT its
    documentId. Passing a documentId (e.g. 'FAR-2023-0008-0024') returns
    zero comments with no error (verified live), which is the number-one
    cause of falsely-empty comment searches. Reject non-hex shapes with
    directions to the objectId."""
    s = _validate_optional_id(value, field=field)
    if s is None:
        return None
    if not _OBJECT_ID_RE.match(s):
        raise UserInputError(
            f"{field}={s!r} looks like a documentId, but the API requires the "
            f"document's hex objectId (e.g. '0900006486531e6b'). Get it from "
            f"get_document_detail or search_documents: it is the "
            f"attributes.objectId field. Passing a documentId silently "
            f"returns 0 comments."
        )
    return s


def _validate_id(value: Any, *, field: str) -> str:
    """Validate a Regulations.gov ID (document_id, docket_id, comment_id).

    IDs look like 'FAR-2023-0008', 'FAR-2023-0008-0023'. Slashes, control
    chars, and path traversal sequences all fail the API differently
    (500/301); pre-reject them so callers get a clear error.
    """
    if value is None:
        raise UserInputError(f"{field} is required.")
    if not isinstance(value, str):
        raise UserInputError(f"{field} must be a string.")
    # Check raw value for control chars BEFORE strip() eats them.
    if _CONTROL_CHARS_RE.search(value) or any(c in value for c in ("\n", "\r", "\t")):
        raise UserInputError(f"{field}={value!r} contains control characters.")
    s = value.strip()
    if not s:
        raise UserInputError(f"{field} cannot be empty.")
    if not _ID_SAFE_RE.match(s):
        raise UserInputError(
            f"{field}={value!r} contains characters outside [A-Za-z0-9_.-] "
            f"or starts with a non-alphanumeric. Example valid IDs: "
            f"'FAR-2023-0008', 'FAR-2023-0008-0023'."
        )
    return s


# ---------------------------------------------------------------------------
# Auth and HTTP
# ---------------------------------------------------------------------------

def _hosted() -> bool:
    """True in the 1102tools hosted container, which holds the publisher key."""
    return os.environ.get("REGULATIONS_HOSTED", "").strip() == "1"


def _configured_key() -> str:
    return os.environ.get("REGULATIONS_GOV_API_KEY", "").strip()


_HOSTED_KEY_MISSING = (
    "Regulations.gov service credential is not configured. This is a "
    "server-side problem with the hosted service, not something the user "
    "can fix; try again later."
)


def _get_api_key() -> str:
    key = _configured_key()
    if key:
        return key
    raise ToolError(_HOSTED_KEY_MISSING if _hosted() else _KEY_MISSING)


def _live_access_mode() -> str:
    if _hosted():
        return "hosted_publisher_key" if _configured_key() else "hosted_key_missing"
    return "configured_unverified" if _configured_key() else "key_missing"


_KEY_MISSING = (
    "Regulations.gov needs a free api.data.gov key: register at "
    "https://open.gsa.gov/api/regulationsgov/#getting-started, set "
    "REGULATIONS_GOV_API_KEY, and restart the server."
)


@mcp.tool(annotations={"title": "Check Regulations.gov Data Access", **_LOCAL_ONLY})
def get_access_status() -> dict[str, Any]:
    """Check Regulations.gov credential presence without returning or validating it."""
    mode = _live_access_mode()
    if _hosted():
        return {
            "service": "Regulations.gov API",
            "status": mode,
            "users_need_key": False,
            "validation": "presence_only",
        }
    return {
        "service": "Regulations.gov API",
        "status": mode,
        "credential_env": "REGULATIONS_GOV_API_KEY",
        "required_for": ["every Regulations.gov data tool"],
        "setup_url": "https://open.gsa.gov/api/regulationsgov/#getting-started",
        "validation": "presence_only",
        "restart_required": True,
    }


_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or getattr(_client, "is_closed", False):
        _client = httpx.AsyncClient(
            timeout=DEFAULT_TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
    return _client


def _pacer(api_key: str) -> FederalApiPacer:
    # Up to four Regulations.gov calls in flight; starts stay 0.6 seconds apart.
    return RegulationsGovPacer(credential=api_key)


# api.data.gov limits a registered key per rolling hour (1,000 by default), not per
# second, so a registered key can burst.
REGISTERED_KEY_INTERVAL = 0.6
HOURLY_UPSTREAM_CAP = max(1, int(os.environ.get("API_DATA_GOV_HOURLY_CAP", "950")))
_upstream_starts: collections.deque[float] = collections.deque()
_provider_retry_after: contextvars.ContextVar[list[int] | None] = contextvars.ContextVar(
    "regulations_provider_retry_after", default=None
)

# Hosted only (MCP_RESPONSE_CACHE=1): a bounded cache of Regulations.gov answers,
# stored after the API key is redacted from them. Docket, document and comment
# details are kept 6 hours; searches and open comment periods 15 minutes.
_cache = ResponseCache(max_bytes=48 * 1024 * 1024, max_entry_bytes=2 * 1024 * 1024)


def _cache_seconds(path: str) -> float:
    return 15 * MINUTE if path in ("documents", "comments", "dockets") else 6 * HOUR


class _EmptyBody(Exception):
    """A null body: answered as {} and never kept."""


def _reserve_hourly_upstream() -> None:
    now = time.monotonic()
    while _upstream_starts and _upstream_starts[0] <= now - 3600:
        _upstream_starts.popleft()
    cap = max(1, HOURLY_UPSTREAM_CAP)
    if len(_upstream_starts) >= cap:
        retry = minutes_text(_upstream_starts[0] + 3600 - now) if _upstream_starts else "a minute"
        if _hosted():
            raise RateLimitError(
                f"The hosted Regulations.gov server has used its shared hourly budget of "
                f"{cap:,} calls. Try again in {retry}. "
                f"For no shared limit, install it locally: https://1102tools.com/#local-or-hosted"
            )
        raise RateLimitError(
            f"This Regulations.gov install has used its hourly budget of "
            f"{cap:,} government calls. Try again in {retry}."
        )
    _upstream_starts.append(now)


_SERVICE = "Regulations.gov"
_LOCAL_KEY_LIMIT = "Your Regulations.gov API key allows 1,000 calls per hour by default."


def _rate_limit_detail() -> str | None:
    """Plain fact for a government 429: only a local install has its own key."""
    return None if _hosted() else _LOCAL_KEY_LIMIT


def _format_error(
    status: int,
    body: Any,
    api_key: str | None = None,
    *,
    has_search_terms: bool = True,
) -> str:
    cleaned = _clean_error_body(body, api_key)
    low = cleaned.lower() if isinstance(cleaned, str) else ""
    mode = _live_access_mode()
    if status == 401:
        if mode.startswith("hosted"):
            return (
                "HTTP 401: api.data.gov rejected this service's Regulations.gov "
                "credential. This is a server-side problem with the hosted "
                "service, not something the user can fix; try again later."
            )
        return (
            "HTTP 401: api.data.gov rejected the configured REGULATIONS_GOV_API_KEY. "
            "Check the key at https://open.gsa.gov/api/regulationsgov/#getting-started"
        )
    if status == 403:
        # 403 from api.data.gov means key rejected (API_KEY_INVALID /
        # API_KEY_MISSING). 403 from regulations.gov itself usually means its
        # WAF blocked angle brackets or other patterns in the search terms.
        if "api_key" in low or "api key" in low or "unauthorized" in low:
            if mode.startswith("hosted"):
                return (
                    "HTTP 403: api.data.gov rejected this service's Regulations.gov "
                    "credential. This is a server-side problem with the hosted "
                    "service, not something the user can fix; try again later."
                )
            return (
                "HTTP 403: api.data.gov rejected the configured REGULATIONS_GOV_API_KEY. "
                "Check the key at https://open.gsa.gov/api/regulationsgov/#getting-started"
            )
        if has_search_terms:
            return (
                "HTTP 403: Request blocked. Common cause: Regulations.gov's WAF "
                "rejects angle brackets and a handful of other patterns. Remove "
                "special characters from search terms."
            )
        return f"HTTP 403: Request blocked by Regulations.gov. API response: {cleaned}"
    if status == 429:
        return government_limited_message(_SERVICE, None, _rate_limit_detail())
    if status == 400:
        if "page" in low and "size" in low:
            return (
                f"HTTP 400: page_size must be {MIN_PAGE_SIZE}-{MAX_TOOL_PAGE_SIZE}. "
                f"API response: {cleaned}"
            )
        if "page number" in low:
            return (
                f"HTTP 400: page_number out of range. The API allows pages "
                f"1-40 (its own 400 names 40 as the max). For larger sets, "
                f"split the query into date windows: posted_date_ge/le on "
                f"documents and comments, last_modified_date_ge/le on dockets. "
                f"API: {cleaned}"
            )
        if "date" in low:
            return (
                f"HTTP 400: Date format error. postedDate and commentEndDate "
                f"use YYYY-MM-DD. lastModifiedDate requires "
                f"'YYYY-MM-DD HH:MM:SS' (space-separated, no T or Z). "
                f"API response: {cleaned}"
            )
        if "filter" in low:
            return (
                f"HTTP 400: Invalid filter. Values are CASE-SENSITIVE: "
                f"'Proposed Rule' not 'proposed rule', 'Rulemaking' not "
                f"'rulemaking'. API response: {cleaned}"
            )
        if "sort" in low:
            return (
                f"HTTP 400: Invalid sort field (prefix with '-' for descending). "
                f"Documents: {', '.join(sorted(_DOCUMENT_SORT_FIELDS))}. "
                f"Comments: {', '.join(sorted(_COMMENT_SORT_FIELDS))}. "
                f"Dockets: {', '.join(sorted(_DOCKET_SORT_FIELDS))}. "
                f"API response: {cleaned}"
            )
        return f"HTTP 400: {cleaned}"
    if status == 404:
        return (
            f"HTTP 404: Resource not found. Verify the ID (e.g. "
            f"'FAR-2023-0008-0001' is documentId; 'FAR-2023-0008' is docketId). "
            f"API response: {cleaned}"
        )
    if 300 <= status < 400:
        return f"HTTP {status}: Regulations.gov returned an unexpected redirect."
    if status >= 500:
        return government_unavailable_message(_SERVICE, f"error {status}")
    return f"HTTP {status}: The government's {_SERVICE} API rejected this request."


async def _get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """GET helper. Returns parsed JSON dict; empty/null bodies raise ToolError."""
    try:
        return await _cache.get_or_fetch(
            cache_key("GET", path, params), _cache_seconds(path),
            lambda: _fetch(path, params), _json.loads,
        )
    except _EmptyBody:
        raise ToolError(
            government_unavailable_message(_SERVICE, "sent an empty response")
        ) from None


async def _fetch(path: str, params: dict[str, Any] | None) -> bytes:
    """One paced, budgeted Regulations.gov request; only cache misses get here."""
    key = _get_api_key()
    # The key travels in the X-Api-Key header (as Regulations.gov documents),
    # never in the URL, so upstream and infrastructure URL logs cannot hold it.
    url = f"{BASE_URL}/{path}?{urllib.parse.urlencode(dict(params or {}))}"
    try:
        async with _pacer(key).request_slot() as pacing:
            _reserve_hourly_upstream()
            r = await _get_client().get(url, headers={"X-Api-Key": key})
            pacing.observe_response(r)
            if r.status_code == 429:
                wait_s = (
                    max(1, math.ceil(pacing.cooldown_until - pacing.now()))
                    if pacing.cooldown_until > pacing.now()
                    else 60
                )
                box = _provider_retry_after.get()
                if box is not None:
                    box.append(wait_s)
            pacing.raise_if_rate_limited(
                r,
                service=_SERVICE,
                guidance=_rate_limit_detail(),
                error_type=RateLimitError,
            )
    except httpx.TimeoutException:
        # No exception text: it can carry the request URL or headers.
        raise GovernmentApiError(government_unavailable_message(_SERVICE, "timed out")) from None
    except httpx.RequestError:
        raise GovernmentApiError(government_unavailable_message(_SERVICE, "could not connect")) from None
    except OSError:
        raise GovernmentApiError(
            government_unavailable_message(_SERVICE, "could not acquire a request pacing slot")
        ) from None
    except RuntimeError as e:
        raise ToolError(_redact_sensitive_text(str(e), key)) from e
    if not (200 <= r.status_code < 300):
        message = _format_error(
            r.status_code,
            r.text,
            key,
            has_search_terms=bool((params or {}).get("filter[searchTerm]")),
        )
        if r.status_code == 429:
            raise RateLimitError(message)
        if r.status_code >= 500 or r.status_code == 401:
            raise GovernmentApiError(message)
        raise ToolError(message)
    try:
        data = r.json()
    except (ValueError, _json.JSONDecodeError):
        raise ToolError(
            government_unavailable_message(_SERVICE, "sent an unreadable response")
        ) from None
    data = _redact_sensitive_payload(data, key)
    if data is None:
        raise _EmptyBody
    if not isinstance(data, dict):
        raise ToolError(
            government_unavailable_message(_SERVICE, "sent an unreadable response")
        )
    # Re-serialized after redaction, so the cache never holds the key.
    return _json.dumps(data).encode("utf-8")


def _validate_page_size(page_size: Any, max_size: int = MAX_TOOL_PAGE_SIZE) -> int:
    if not isinstance(page_size, int) or isinstance(page_size, bool):
        raise UserInputError(f"page_size must be an int {MIN_PAGE_SIZE}-{max_size}.")
    if page_size > max_size:
        raise UserInputError(
            f"page_size exceeds maximum of {max_size}. Got {page_size}. "
            f"Paginate with page_number instead."
        )
    return _clamp(page_size, field="page_size", lo=MIN_PAGE_SIZE, hi=max_size)


def _validate_page_number(page_number: Any) -> int:
    if not isinstance(page_number, int) or isinstance(page_number, bool):
        raise UserInputError("page_number must be a positive int.")
    # The published docs say 20 pages, but the live API accepts up to 40
    # (its own 400 at page 1000 says "Maximum value is 40", and page 21
    # returns real data). 40 x 250 = 10,000 reachable records per query.
    return _clamp(page_number, field="page_number", lo=1, hi=40)


_FACET_LIMIT = 10


def _agency_codes_from_aggregations(meta: dict[str, Any], limit: int = 25) -> list[str]:
    agg = _safe_dict(meta.get("aggregations")).get("agencyId")
    codes = []
    for entry in _as_list(agg):
        entry = _safe_dict(entry)
        code = entry.get("value") or entry.get("label")
        if isinstance(code, str) and code:
            codes.append(code)
    return codes[:limit]


def _nth_sunday_utc(year: int, month: int, n: int, hour_utc: int) -> _datetime:
    """The nth Sunday of a month (n=-1: the last one) at hour_utc, in UTC."""
    if n > 0:
        first = _datetime(year, month, 1, hour_utc, tzinfo=_timezone.utc)
        return first + _timedelta(days=(6 - first.weekday()) % 7 + 7 * (n - 1))
    nxt = _datetime(year + (month == 12), month % 12 + 1, 1, hour_utc, tzinfo=_timezone.utc)
    last = nxt - _timedelta(days=1)
    return last - _timedelta(days=(last.weekday() - 6) % 7)


def _eastern_fallback(moment: _datetime) -> tuple[_datetime, str]:
    """US Eastern time without a tz database (2:00 AM local switch rules)."""
    year = moment.year
    if year >= 2007:
        start, end = _nth_sunday_utc(year, 3, 2, 7), _nth_sunday_utc(year, 11, 1, 6)
    else:
        start, end = _nth_sunday_utc(year, 4, 1, 7), _nth_sunday_utc(year, 10, -1, 6)
    if start <= moment < end:
        return moment - _timedelta(hours=4), "EDT"
    return moment - _timedelta(hours=5), "EST"


_TZ_NO_COLON_RE = re.compile(r"([+-]\d{2})(\d{2})$")
_FRAC_SEC_RE = re.compile(r"\.(\d+)(?=[+-]\d{2}:\d{2}$|$)")


def _normalize_iso_timestamp(text: str) -> str:
    """Normalize Z, +HHMM offsets, and arbitrary fractional digits for Python 3.10+."""
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    else:
        text = _TZ_NO_COLON_RE.sub(r"\1:\2", text)
    return _FRAC_SEC_RE.sub(
        lambda m: "." + (m.group(1) + "000000")[:6],
        text,
    )


def _eastern_deadline(value: Any) -> str | None:
    """Regulations.gov stores deadlines as UTC instants: 11:59:59 PM Eastern on
    the closing day is written as 03:59:59Z or 04:59:59Z on the NEXT day.
    Return the instant as Eastern wall time, e.g. 'Oct 22, 2026 11:59 PM ET'."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if _YYYYMMDD_RE.match(text):  # a bare calendar date has no zone to convert
        try:
            day = _date.fromisoformat(text)
        except ValueError:
            return None
        return f"{day.strftime('%b')} {day.day}, {day.year}"
    try:
        moment = _datetime.fromisoformat(_normalize_iso_timestamp(text))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_timezone.utc)
    moment = moment.astimezone(_timezone.utc)
    if _EASTERN is not None:
        local = moment.astimezone(_EASTERN)
    else:
        local, _ = _eastern_fallback(moment)
    hour = local.hour % 12 or 12
    return (
        f"{local.strftime('%b')} {local.day}, {local.year} "
        f"{hour}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'} ET"
    )


_BREAK_RE = re.compile(r"<\s*(?:br\s*/?|/(?:p|div)\s*|/?li(?:\s[^<>]*)?)>", re.IGNORECASE)
_TAG_RE = re.compile(r"</?[A-Za-z][^<>]*>")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_TRAILING_SPACE_RE = re.compile(r"[ \t]+\n")


def _html_to_text(value: Any) -> Any:
    """Regulations.gov returns comment text and search snippets as HTML
    (&ldquo;, <br/>, <span style=...>, <mark><em>). Return plain text:
    breaks become newlines, tags go, entities are decoded."""
    if not isinstance(value, str) or ("<" not in value and "&" not in value):
        return value
    text = _BREAK_RE.sub("\n", value)
    text = _TAG_RE.sub("", text)
    text = _html.unescape(text).replace("\xa0", " ")
    text = _TRAILING_SPACE_RE.sub("\n", text)
    return _BLANK_LINES_RE.sub("\n\n", text).strip()


def _deadline_verification(attrs: dict[str, Any], document_id: Any) -> dict[str, Any]:
    """Explain what the provider date can establish, without replacing it."""
    verification: dict[str, Any] = {
        "status": "source_metadata_only",
        "controlling_deadline_established": False,
        "note": (
            "This date is reported by Regulations.gov metadata, not verified as the "
            "controlling deadline. Read the notice's DATES text and later extensions "
            "or corrections; a post-hearing deadline can apply only to eligible filers. "
            "If those sources are unavailable, the controlling date cannot be established."
        ),
    }
    if isinstance(document_id, str) and document_id.strip():
        verification["document_url"] = f"https://www.regulations.gov/document/{document_id.strip()}"
    if attrs.get("docketId"):
        verification["docket_url"] = f"https://www.regulations.gov/docket/{attrs['docketId']}"
    if attrs.get("frDocNum"):
        verification["federal_register_notice_url"] = (
            f"https://www.federalregister.gov/api/v1/documents/{attrs['frDocNum']}.json"
        )
    return verification


def _compact_record(value: Any) -> Any:
    """Drop JSON:API self-links and empty attributes from one record.

    A raw commentEndDate is a UTC instant that reads one day late, so it is
    renamed commentEndDateUtc and commentDeadlineEastern gives the deadline
    as Eastern wall time."""
    if not isinstance(value, dict):
        return value
    out = {k: v for k, v in value.items() if k != "links"}
    attrs = out.get("attributes")
    if isinstance(attrs, dict):
        attrs = {k: v for k, v in attrs.items() if v not in (None, "", [], {})}
        for field in ("comment", "highlightedContent"):
            if field in attrs:
                attrs[field] = _html_to_text(attrs[field])
        if "commentEndDate" in attrs:
            raw = attrs.pop("commentEndDate")
            eastern = _eastern_deadline(raw)
            if eastern:
                attrs["commentDeadlineEastern"] = eastern
            attrs["commentEndDateUtc"] = raw
            attrs["commentDeadlineVerification"] = _deadline_verification(attrs, out.get("id"))
        out["attributes"] = attrs
    return out


def _compact_listing(
    response: dict[str, Any], skip_facets: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Shrink a Regulations.gov search response without losing data rows.

    The API attaches meta.aggregations to every search: facet counts for
    every agency (about 300 entries), subtype, and dates, often larger than
    the rows themselves. They become meta.facets: the top counts per facet,
    as {value: count}. Rows lose JSON:API self-links and empty attributes.

    The API computes each facet without that facet's own filter, so with
    agency_id=DARS the agencyId facet counts every agency site-wide. Facets
    named in skip_facets (the ones the query filtered on) are dropped
    instead of passed through as if they described the results.
    """
    response = dict(response)
    response.pop("links", None)
    response["data"] = [_compact_record(r) for r in _as_list(response.get("data"))]
    meta = dict(_safe_dict(response.get("meta")))
    aggregations = _safe_dict(meta.pop("aggregations", None))
    facets: dict[str, Any] = {}
    for name, entries in aggregations.items():
        if name in skip_facets:
            continue
        counts = {}
        for entry in _as_list(entries):
            entry = _safe_dict(entry)
            raw_value = entry.get("value")
            label = raw_value if raw_value not in (None, "") else entry.get("label")
            count = entry.get("docCount")
            if label is not None and isinstance(count, int) and not isinstance(count, bool) and count > 0:
                counts[str(label)] = count
        if not counts:
            continue
        top = dict(sorted(counts.items(), key=lambda kv: -kv[1])[:_FACET_LIMIT])
        facets[name] = top
        if len(counts) > _FACET_LIMIT:
            facets[f"{name}_more"] = len(counts) - _FACET_LIMIT
    if facets:
        meta["facets"] = facets
    if meta:
        response["meta"] = meta
    else:
        response.pop("meta", None)
    return response


def _compact_detail(response: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
        raise ToolError(
            government_unavailable_message(_SERVICE, "sent an empty response")
        )
    response = dict(response)
    response.pop("links", None)
    response["data"] = _compact_record(response["data"])
    if isinstance(response.get("included"), list):
        response["included"] = [_compact_record(r) for r in response["included"]]
    return response


def _search_term_hint(search_term: str | None) -> tuple[str, ...]:
    if not search_term:
        return ()
    return (
        f"search_term {search_term!r} is spelled as intended; "
        "quoted phrases joined with OR (\"A\" OR \"B\") can return zero, so "
        "search one quoted phrase per call or use unquoted words",
    )


def _flag_no_data(
    response: dict[str, Any], *, context: str, page_size: int = 25, page_number: int = 1,
    hints: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Add a no_data hint when an agency/id filter silently returns zero,
    OR a paged_past_end hint when the caller walked past the last page."""
    data_items = _as_list(response.get("data"))
    meta = _safe_dict(response.get("meta"))
    total = meta.get("totalElements") if isinstance(meta, dict) else None
    if data_items:
        return response
    response = dict(response)
    is_int_total = isinstance(total, int) and not isinstance(total, bool)
    if total is None or (is_int_total and total == 0):
        checks = [
            "agency_id is an exact Regulations.gov agency code (e.g. FAR, DARS, GSA, DOD); "
            "codes are matched case-insensitively and unknown codes return zero "
            "results with no error",
            *hints,
            "date ranges are not inverted",
        ]
        response["no_data"] = True
        response["no_data_reason"] = (
            f"No results for this query ({context}). If you expected results, verify: "
            + "; ".join(f"({i}) {c}" for i, c in enumerate(checks, 1)) + "."
        )
        codes = _agency_codes_from_aggregations(meta)
        if codes and "agency_id=None" not in context:
            response["agency_codes_with_most_records"] = codes
    elif is_int_total and (page_number - 1) * page_size >= total:
        response["paged_past_end"] = True
        response["paged_past_end_reason"] = (
            f"No data on page {page_number} (page_size={page_size}), but total "
            f"matching records = {total}. You paged past the end. Last page "
            f"with data is page {max(1, (total + page_size - 1) // page_size)}."
        )
    elif is_int_total and total > 0:
        response["empty_page_warning"] = (
            f"Regulations.gov reported {total} matching records, but returned no items "
            f"on page {page_number} (page_size={page_size}). Retry the request or narrow the query."
        )
    return response


_MAX_PAGE_NUMBER = 40


def _flag_page_ceiling(
    response: dict[str, Any], *, page_size: int, page_number: int, split_by: str,
) -> dict[str, Any]:
    """The API serves 40 pages, then reports lastPage=true even when more
    records match. Say how many are out of reach and how to get them."""
    meta = _safe_dict(response.get("meta"))
    total = meta.get("totalElements")
    reachable = _MAX_PAGE_NUMBER * page_size
    if not isinstance(total, int) or isinstance(total, bool) or total <= reachable:
        return response
    beyond = total - reachable
    split = (
        f"split the query into {split_by} windows (or raise page_size up to "
        f"{MAX_TOOL_PAGE_SIZE})" if page_size < MAX_TOOL_PAGE_SIZE
        else f"split the query into {split_by} windows"
    )
    if page_number >= _MAX_PAGE_NUMBER and response.get("data"):
        response["truncated"] = True
        response["records_beyond_page_limit"] = beyond
        response["truncated_note"] = (
            f"Page {_MAX_PAGE_NUMBER} is the last page the API serves, but {total} records "
            f"match: {beyond} are beyond it. This is not the end of the results; "
            f"{split} to reach them."
        )
        if meta.get("lastPage") is True:
            response["meta"] = {**meta, "lastPage": False}
    else:
        response["page_limit_note"] = (
            f"{total} records match, but the API serves only {_MAX_PAGE_NUMBER} pages "
            f"({reachable} records at page_size={page_size}); {beyond} cannot be "
            f"reached by paging. To cover them all, {split}."
        )
    return response


_POSTED_COUNT_NOTE = (
    "This counts comments posted publicly on Regulations.gov, not comments "
    "received. The agency's received count can be far higher: identical "
    "mass-mail comments are often posted once (get_comment_detail shows "
    "duplicateComments) and some received comments are never posted. Report "
    "it as posted comments."
)


def _label_posted_count(response: dict[str, Any]) -> dict[str, Any]:
    total = _safe_dict(response.get("meta")).get("totalElements")
    if isinstance(total, int) and not isinstance(total, bool):
        response["posted_comments"] = total
        response["count_note"] = _POSTED_COUNT_NOTE
    return response


# ---------------------------------------------------------------------------
# Core tools
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "Search Documents", **_OPEN_WORLD})
async def search_documents(
    search_term: str | None = None,
    agency_id: str | None = None,
    document_type: Literal["Proposed Rule", "Rule", "Notice", "Supporting & Related Material", "Other"] | None = None,
    docket_id: str | None = None,
    within_comment_period: bool | None = None,
    posted_date_ge: str | None = None,
    posted_date_le: str | None = None,
    comment_end_date_ge: str | None = None,
    comment_end_date_le: str | None = None,
    sort: str = "-postedDate",
    page_size: int = DEFAULT_PAGE_SIZE,
    page_number: int = 1,
) -> dict[str, Any]:
    """Search Regulations.gov documents (proposed rules, final rules, notices).

    Filter values are CASE-SENSITIVE. Use exact casing:
    - document_type: 'Proposed Rule', 'Rule', 'Notice', 'Supporting & Related Material', 'Other'
    - Lowercase values silently return 0 results (no error)

    Key parameters:
    - search_term: full-text match, including attachment text. Results
      follow sort (newest first by default), not relevance, so an unquoted
      multi-word term puts loosely matching recent documents first; quote
      a phrase ('"Pay Equity and Transparency"') to match it exactly.
    - agency_id: FAR, DARS, GSA, SBA, OFPP, DOD, NASA, VA, etc.
      Comma-separate for multiple agencies ('FAR,GSA'). Empty string is rejected.
    - docket_id: e.g., 'FAR-2023-0008' for a specific FAR case
    - within_comment_period: True to find documents currently accepting
      comments. False is NOT supported by the API (it 400s); omit the
      parameter instead to search regardless of comment status.
    - posted_date_ge/le: YYYY-MM-DD format (calendar-checked)
    - comment_end_date_ge/le: YYYY-MM-DD format

    Response meta.facets gives the top counts by document type, agency,
    and comment period status; a facet the query filtered on is left out,
    because the API counts it site-wide. meta.totalElements is the full
    match count.

    Comment deadlines: attributes.commentDeadlineEastern is the date reported
    by Regulations.gov metadata in Eastern time (e.g. 'Oct 22, 2026 11:59 PM ET'). The raw
    commentEndDateUtc is the provider UTC instant. commentDeadlineVerification
    links to the notice/docket: read DATES, eligibility, and later extensions
    before treating this metadata date as controlling. If unavailable, the
    controlling deadline cannot be established.

    Page size: 5-100. page_number: 1-40. The API serves 40 pages; when more
    records match, page_limit_note (and truncated=true on page 40) says how
    many are out of reach. Split the query into posted_date_ge/le windows.

    sort: '-postedDate' (newest first, default), 'postedDate', '-commentEndDate',
    'lastModifiedDate', 'title', 'documentId'. Comma-separate for
    multi-field sorts ('lastModifiedDate,documentId').
    """
    return await _search_documents(
        search_term=search_term, agency_id=agency_id, document_type=document_type,
        docket_id=docket_id, within_comment_period=within_comment_period,
        posted_date_ge=posted_date_ge, posted_date_le=posted_date_le,
        comment_end_date_ge=comment_end_date_ge, comment_end_date_le=comment_end_date_le,
        sort=sort, page_size=page_size, page_number=page_number,
    )


async def _search_documents(
    *,
    search_term: str | None = None,
    agency_id: str | None = None,
    document_type: str | None = None,
    docket_id: str | None = None,
    within_comment_period: bool | None = None,
    posted_date_ge: str | None = None,
    posted_date_le: str | None = None,
    comment_end_date_ge: str | None = None,
    comment_end_date_le: str | None = None,
    sort: str = "-postedDate",
    page_size: int = DEFAULT_PAGE_SIZE,
    page_number: int = 1,
    max_page_size: int = MAX_TOOL_PAGE_SIZE,
) -> dict[str, Any]:
    page_size = _validate_page_size(page_size, max_page_size)
    page_number = _validate_page_number(page_number)
    search_term = _validate_search_term(search_term, field="search_term")
    agency_id = _validate_agency_id(agency_id, field="agency_id")
    docket_id = _validate_optional_id(docket_id, field="docket_id")
    if within_comment_period is False:
        raise UserInputError(
            "within_comment_period=False is not supported by the API "
            "(only 'true' is an acceptable filter value; false returns "
            "HTTP 400). Omit the parameter to search all documents "
            "regardless of comment-period status."
        )
    posted_date_ge = _validate_date_ymd(posted_date_ge, field="posted_date_ge")
    posted_date_le = _validate_date_ymd(posted_date_le, field="posted_date_le")
    comment_end_date_ge = _validate_date_ymd(comment_end_date_ge, field="comment_end_date_ge")
    comment_end_date_le = _validate_date_ymd(comment_end_date_le, field="comment_end_date_le")
    _check_date_range(posted_date_ge, posted_date_le,
                      field_pair=("posted_date_ge", "posted_date_le"))
    _check_date_range(comment_end_date_ge, comment_end_date_le,
                      field_pair=("comment_end_date_ge", "comment_end_date_le"))
    sort = _validate_sort(sort, field="sort", valid_fields=_DOCUMENT_SORT_FIELDS)

    params: dict[str, Any] = {
        "page[size]": page_size,
        "page[number]": page_number,
    }
    if sort:
        params["sort"] = sort
    if search_term:
        params["filter[searchTerm]"] = search_term
    if agency_id:
        params["filter[agencyId]"] = agency_id
    if document_type:
        params["filter[documentType]"] = document_type
    if docket_id:
        params["filter[docketId]"] = docket_id
    if within_comment_period:
        params["filter[withinCommentPeriod]"] = "true"
    if posted_date_ge:
        params["filter[postedDate][ge]"] = posted_date_ge
    if posted_date_le:
        params["filter[postedDate][le]"] = posted_date_le
    if comment_end_date_ge:
        params["filter[commentEndDate][ge]"] = comment_end_date_ge
    if comment_end_date_le:
        params["filter[commentEndDate][le]"] = comment_end_date_le

    result = await _get("documents", params)
    ctx = f"agency_id={agency_id!r}, document_type={document_type!r}"
    skip = tuple(name for name, used in (
        ("agencyId", agency_id), ("documentType", document_type),
        ("withinCommentPeriod", within_comment_period),
        ("postedDate", posted_date_ge or posted_date_le),
        ("commentEndDate", comment_end_date_ge or comment_end_date_le),
    ) if used)
    return _flag_page_ceiling(_compact_listing(_flag_no_data(
        result, context=ctx, page_size=page_size, page_number=page_number,
        hints=(*_search_term_hint(search_term),
               "document_type uses exact casing ('Proposed Rule', not 'proposed rule')"),
    ), skip), page_size=page_size, page_number=page_number, split_by="posted_date_ge/le")


@mcp.tool(annotations={"title": "Get Document Detail", **_OPEN_WORLD})
async def get_document_detail(
    document_id: str,
    include_attachments: bool = False,
) -> dict[str, Any]:
    """Get full details for a single Regulations.gov document.

    Returns fileFormats (download URLs), cfrPart, displayProperties, and
    other detail fields not available in search results.

    Set include_attachments=True to get attachment objects with download URLs.

    Comment deadlines: attributes.commentDeadlineEastern is the date reported
    by Regulations.gov metadata in Eastern time (e.g. 'Oct 22, 2026 11:59 PM ET'). The raw
    commentEndDateUtc is the provider UTC instant. commentDeadlineVerification
    links to the notice/docket: read DATES, eligibility, and later extensions
    before treating this metadata date as controlling. If unavailable, the
    controlling deadline cannot be established.

    document_id format: FAR-2023-0008-0023
    """
    document_id = _validate_id(document_id, field="document_id")
    params: dict[str, Any] = {}
    if include_attachments:
        params["include"] = "attachments"
    return _compact_detail(await _get(f"documents/{document_id}", params))


@mcp.tool(annotations={"title": "Search Comments", **_OPEN_WORLD})
async def search_comments(
    search_term: str | None = None,
    agency_id: str | None = None,
    comment_on_id: str | None = None,
    docket_id: str | None = None,
    posted_date_ge: str | None = None,
    posted_date_le: str | None = None,
    sort: str = "-postedDate",
    page_size: int = DEFAULT_PAGE_SIZE,
    page_number: int = 1,
    include_organization: bool = False,
) -> dict[str, Any]:
    """Search public comments on Regulations.gov.

    To find comments on a specific document, use comment_on_id with the
    hex objectId from document detail/search results (attributes.objectId,
    e.g. '0900006486531e6b'). The human-readable documentId is REJECTED
    here because the API silently returns 0 comments for it.

    docket_id filters comments to all documents in a docket.

    search_term is a full-text match, including attachment text; results
    follow sort, not relevance. Quote a phrase ('"Professional Services
    Council"') to match it exactly.

    posted_comments (= meta.totalElements) counts comments posted publicly,
    not comments received; mass-mail duplicates and unposted comments are
    not in it, so the agency's received count can be much higher.

    Search rows carry no organization (the API leaves it out), and many
    titles are only "Comment on FR Doc # ...". For "who commented" questions
    set include_organization=True (page_size up to 25): each row gets the
    submitter's organization from its comment detail. Rows without one were
    filed by individuals or the agency hid the field.

    Page size: 5-100; page_number 1-40. Comments sorted by '-postedDate' by
    default. The API serves 40 pages; when more comments match,
    page_limit_note (and truncated=true on page 40) says how many are out of
    reach. Split the query into posted_date_ge/le windows. Most comment text is in attachments; get_comment_detail with
    include_attachments=True returns their download URLs.
    """
    page_size = _validate_page_size(page_size)
    page_number = _validate_page_number(page_number)
    if not isinstance(include_organization, bool):
        raise UserInputError("include_organization must be true or false.")
    if include_organization and page_size > _ORG_LOOKUP_MAX_ROWS:
        raise UserInputError(
            f"include_organization=True reads one comment detail per row, so "
            f"page_size is capped at {_ORG_LOOKUP_MAX_ROWS} (got {page_size}). "
            f"Lower page_size and page through."
        )
    search_term = _validate_search_term(search_term, field="search_term")
    agency_id = _validate_agency_id(agency_id, field="agency_id")
    comment_on_id = _validate_comment_on_id(comment_on_id, field="comment_on_id")
    docket_id = _validate_optional_id(docket_id, field="docket_id")
    posted_date_ge = _validate_date_ymd(posted_date_ge, field="posted_date_ge")
    posted_date_le = _validate_date_ymd(posted_date_le, field="posted_date_le")
    _check_date_range(posted_date_ge, posted_date_le,
                      field_pair=("posted_date_ge", "posted_date_le"))
    sort = _validate_sort(sort, field="sort", valid_fields=_COMMENT_SORT_FIELDS)

    params: dict[str, Any] = {
        "page[size]": page_size,
        "page[number]": page_number,
    }
    if sort:
        params["sort"] = sort
    if search_term:
        params["filter[searchTerm]"] = search_term
    if agency_id:
        params["filter[agencyId]"] = agency_id
    if comment_on_id:
        params["filter[commentOnId]"] = comment_on_id
    if docket_id:
        params["filter[docketId]"] = docket_id
    if posted_date_ge:
        params["filter[postedDate][ge]"] = posted_date_ge
    if posted_date_le:
        params["filter[postedDate][le]"] = posted_date_le

    result = await _get("comments", params)
    ctx = (
        f"agency_id={agency_id!r}, docket_id={docket_id!r}, "
        f"comment_on_id={comment_on_id!r}"
    )
    skip = tuple(name for name, used in (
        ("agencyId", agency_id), ("postedDate", posted_date_ge or posted_date_le),
    ) if used)
    response = _flag_page_ceiling(_label_posted_count(_compact_listing(_flag_no_data(
        result, context=ctx, page_size=page_size, page_number=page_number,
        hints=(*_search_term_hint(search_term),
               "comment_on_id is the document's hex objectId, not its documentId"),
    ), skip)), page_size=page_size, page_number=page_number, split_by="posted_date_ge/le")
    if response.get("data"):
        if include_organization:
            await _add_organizations(response)
        else:
            response["organization_note"] = (
                "Search rows carry no organization. Repeat with "
                "include_organization=True (page_size up to 25) or call "
                "get_comment_detail before saying which groups commented."
            )
    return response


_ORG_LOOKUP_MAX_ROWS = 25
_ORG_LOOKUP_BUDGET_SECONDS = 30.0


def _is_systemic_lookup_error(exc: Exception) -> bool:
    """True when a sub-call error will also hit remaining rows (429, cap, 5xx, auth, network)."""
    if not isinstance(exc, ToolError) or isinstance(exc, UserInputError):
        return False
    if isinstance(exc, (RateLimitError, GovernmentApiError)):
        return True
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in (
            "429",
            "rate limit",
            "is limiting requests",
            "isn't responding right now",
            "too many requests",
            "hourly budget",
            "temporarily unavailable",
            "unavailable",
            "timed out",
            "could not connect",
            "http 401",
            "http 403",
            "http 5",
            "error 5",
            "credential",
        )
    )


async def _add_organizations(response: dict[str, Any]) -> None:
    """Fill attributes.organization on each row from its comment detail.

    Details go through the same cache, pacing, and hourly budget as any
    other call; a failed lookup is marked on the row instead of failing
    the search. Systemic failures (rate limits, hourly cap, 5xx, auth)
    or exceeding the wall-clock budget short-circuit remaining lookups
    instead of burning quota or breaching request deadlines."""
    found = failed = 0
    short_circuit = False
    deadline = time.monotonic() + _ORG_LOOKUP_BUDGET_SECONDS
    for row in _as_list(response.get("data")):
        if not isinstance(row, dict):
            failed += 1
            continue
        if not isinstance(row.get("attributes"), dict):
            row["attributes"] = {}
        attrs = row["attributes"]
        if not short_circuit and time.monotonic() >= deadline:
            short_circuit = True
        if short_circuit:
            attrs["organizationLookupFailed"] = True
            failed += 1
            continue
        raw_id = row.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            attrs["organizationLookupFailed"] = True
            failed += 1
            continue
        try:
            comment_id = _validate_id(raw_id, field="comment_id")
            detail = await _get(f"comments/{comment_id}", {})
        except (ToolError, ValueError) as exc:
            attrs["organizationLookupFailed"] = True
            failed += 1
            if _is_systemic_lookup_error(exc):
                short_circuit = True
            continue
        if not isinstance(detail, dict) or not isinstance(detail.get("data"), dict):
            attrs["organizationLookupFailed"] = True
            failed += 1
            continue
        org = _safe_dict(detail["data"].get("attributes")).get("organization")
        if isinstance(org, str) and org.strip():
            attrs["organization"] = org.strip()
            found += 1
    response["organization_lookup"] = {
        "rows_with_organization": found,
        "lookups_failed": failed,
        "note": (
            "Rows whose lookup failed have unknown organization; do not infer "
            "they were filed by individuals. A successful lookup without an "
            "organization means the source did not provide a public organization field."
        ),
    }


@mcp.tool(annotations={"title": "Get Comment Detail", **_OPEN_WORLD})
async def get_comment_detail(
    comment_id: str,
    include_attachments: bool = False,
) -> dict[str, Any]:
    """Get full details for a single comment.

    Returns the comment text field, organization, submitter info (if public),
    tracking number, and duplicate comment count. Many comments put their
    substance in attachments and the text field only says "See attached";
    include_attachments=True returns the attachment download URLs.

    Some fields (firstName, lastName, organization) are agency-configurable
    and may be hidden. The comment text comes back as plain text (HTML
    breaks become newlines; tags and entities are decoded).
    """
    comment_id = _validate_id(comment_id, field="comment_id")
    params: dict[str, Any] = {}
    if include_attachments:
        params["include"] = "attachments"
    return _compact_detail(await _get(f"comments/{comment_id}", params))


@mcp.tool(annotations={"title": "Search Dockets", **_OPEN_WORLD})
async def search_dockets(
    search_term: str | None = None,
    agency_id: str | None = None,
    docket_type: Literal["Rulemaking", "Nonrulemaking"] | None = None,
    last_modified_date_ge: str | None = None,
    last_modified_date_le: str | None = None,
    sort: str | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    page_number: int = 1,
) -> dict[str, Any]:
    """Search Regulations.gov dockets.

    Dockets are containers for related regulatory documents (proposed rules,
    comments, supporting materials). FAR cases, DFARS cases, and agency
    rulemaking actions each have a docket.

    docket_type is CASE-SENSITIVE: 'Rulemaking' or 'Nonrulemaking'.

    lastModifiedDate format: 'YYYY-MM-DD HH:MM:SS' (space-separated, NOT ISO).
    This is a Regulations.gov quirk; ISO 8601 is rejected.

    Limited filters: only searchTerm, agencyId, docketType, lastModifiedDate.

    sort: 'title', 'docketId', 'lastModifiedDate'; prefix '-' for descending
    ('-lastModifiedDate' lists the most recently active dockets first).
    Catch-all dockets such as DARS_FRDOC_0001 and SBA_FRDOC_0001 hold
    miscellaneous Federal Register documents and often top that list.

    Page size: 5-100; page_number 1-40. The API serves 40 pages; when more
    dockets match, page_limit_note (and truncated=true on page 40) says how
    many are out of reach. Split the query into last_modified_date_ge/le
    windows.
    """
    page_size = _validate_page_size(page_size)
    page_number = _validate_page_number(page_number)
    search_term = _validate_search_term(search_term, field="search_term")
    agency_id = _validate_agency_id(agency_id, field="agency_id")
    last_modified_date_ge = _validate_datetime_ymdhms(
        last_modified_date_ge, field="last_modified_date_ge"
    )
    last_modified_date_le = _validate_datetime_ymdhms(
        last_modified_date_le, field="last_modified_date_le"
    )
    _check_date_range(
        last_modified_date_ge, last_modified_date_le,
        field_pair=("last_modified_date_ge", "last_modified_date_le"),
    )
    sort = _validate_sort(sort, field="sort", valid_fields=_DOCKET_SORT_FIELDS)

    params: dict[str, Any] = {
        "page[size]": page_size,
        "page[number]": page_number,
    }
    if sort:
        params["sort"] = sort
    if search_term:
        params["filter[searchTerm]"] = search_term
    if agency_id:
        params["filter[agencyId]"] = agency_id
    if docket_type:
        params["filter[docketType]"] = docket_type
    if last_modified_date_ge:
        params["filter[lastModifiedDate][ge]"] = last_modified_date_ge
    if last_modified_date_le:
        params["filter[lastModifiedDate][le]"] = last_modified_date_le

    result = await _get("dockets", params)
    ctx = f"agency_id={agency_id!r}, docket_type={docket_type!r}"
    skip = tuple(name for name, used in (
        ("agencyId", agency_id), ("docketType", docket_type),
        ("lastModifiedDate", last_modified_date_ge or last_modified_date_le),
    ) if used)
    return _flag_page_ceiling(_compact_listing(_flag_no_data(
        result, context=ctx, page_size=page_size, page_number=page_number,
        hints=(*_search_term_hint(search_term),
               "docket_type uses exact casing ('Rulemaking', not 'rulemaking')"),
    ), skip), page_size=page_size, page_number=page_number, split_by="last_modified_date_ge/le")


@mcp.tool(annotations={"title": "Get Docket Detail", **_OPEN_WORLD})
async def get_docket_detail(docket_id: str) -> dict[str, Any]:
    """Get full details for a single docket.

    Returns title, abstract, RIN (links to Unified Agenda), agency,
    keywords, and modification date.

    docket_id format: FAR-2023-0008, DARS-2025-0071, SBA-2024-0002
    """
    docket_id = _validate_id(docket_id, field="docket_id")
    return _compact_detail(await _get(f"dockets/{docket_id}"))


# ---------------------------------------------------------------------------
# Workflow tools
# ---------------------------------------------------------------------------

def _page_fields(total: Any, page_size: int, page_number: int, returned: int) -> dict[str, Any]:
    """Pagination metadata shared by the workflow tools."""
    fields: dict[str, Any] = {"page_number": page_number, "page_size": page_size, "returned": returned}
    shown_through = (page_number - 1) * page_size + returned
    if isinstance(total, int) and not isinstance(total, bool) and total > shown_through and returned == page_size:
        fields["truncated"] = True
        if page_number < 40:  # the API serves at most 40 pages
            fields["next_page_number"] = page_number + 1
    return fields


def _workflow_diagnostics(result: dict[str, Any]) -> dict[str, Any]:
    """Keep search recovery guidance when presenting workflow summaries."""
    return {
        key: result[key] for key in (
            "no_data", "no_data_reason", "paged_past_end", "paged_past_end_reason",
            "empty_page_warning", "page_limit_note", "records_beyond_page_limit",
        ) if key in result
    }


def _continue_hint(fields: dict[str, Any], later: str) -> str:
    if "next_page_number" in fields:
        return f"Request page_number={fields['next_page_number']} for {later}."
    return "The API serves at most 40 pages; narrow the search to reach the rest."


@mcp.tool(annotations={"title": "Open Comment Periods", **_OPEN_WORLD})
async def open_comment_periods(
    agency_ids: list[str] | None = None,
    document_type: Literal["Proposed Rule", "Rule", "Notice", "Supporting & Related Material", "Other"] | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    page_number: int = 1,
) -> dict[str, Any]:
    """Find documents Regulations.gov reports as open for comment.

    Searches for documents where withinCommentPeriod=true, sorted by
    soonest reported closing date (ascending commentEndDate). Page 1 holds
    the earliest metadata dates; verify the notice before planning a submission. Returns document IDs, titles,
    agencies, document types and subtypes, Federal Register document
    numbers, comment deadlines, docket IDs, and the API-true total_open.
    comment_deadline is the Regulations.gov metadata date in Eastern time
    (e.g. 'Oct 22, 2026 11:59 PM ET'); comment_end_date_utc preserves its UTC
    instant. comment_deadline_verification links to the notice/docket. Read
    DATES, eligibility, and later extensions before treating it as controlling;
    if those sources are unavailable, the controlling date is not established.
    When more documents exist, truncated=true and next_page_number gives
    the page that continues the list (later pages have later reported dates).

    page_size: 5-100 documents per page (default 25). page_number: 1-40.

    Default searches FAR, DARS, GSA, SBA, OFPP, DOD, NASA, VA in a single
    comma-joined query. Pass agency_ids to narrow or expand the scope. An
    empty list is rejected; pass None to use the defaults. Most open DOD and
    VA documents are Paperwork Reduction Act and Privacy Act notices; for
    rules only, pass document_type='Proposed Rule' (exact casing).
    """
    if agency_ids is not None:
        if not isinstance(agency_ids, list):
            raise UserInputError("agency_ids must be a list of agency codes.")
        if len(agency_ids) == 0:
            raise UserInputError(
                "agency_ids cannot be empty. Pass None to use the default "
                "procurement-agency list, or a non-empty list of codes like "
                "['FAR', 'DARS']."
            )
        if len(agency_ids) > 20:
            raise UserInputError(
                f"agency_ids capped at 20 entries (got {len(agency_ids)})."
            )
        validated = []
        for i, a in enumerate(agency_ids):
            if isinstance(a, str) and "," in a:
                raise UserInputError(
                    f"agency_ids[{i}]={a!r} must be a single agency code without commas; "
                    f"pass each agency as a separate list item."
                )
            validated.append(_validate_agency_id(a, field=f"agency_ids[{i}]"))
        agencies = validated
    else:
        agencies = list(PROCUREMENT_AGENCIES)
    page_size = _validate_page_size(page_size)
    page_number = _validate_page_number(page_number)

    # One comma-joined call (documented multi-agency form) replaces the old
    # per-agency loop of 8 round-trips. Ascending sort is the load-bearing
    # fix: the old -commentEndDate DESCENDING sort plus a 50-row page kept
    # the FURTHEST deadlines and silently dropped the soonest-closing
    # documents, the exact ones this tool exists to surface.
    result = await _search_documents(
        agency_id=",".join(agencies),
        document_type=document_type,
        within_comment_period=True,
        sort="commentEndDate",
        page_size=page_size,
        page_number=page_number,
    )

    all_docs: list[dict[str, Any]] = []
    for item in _as_list(result.get("data")):
        item = _safe_dict(item)
        attrs = _safe_dict(item.get("attributes"))
        doc_id = item.get("id")
        doc_entry: dict[str, Any] = {
            "document_id": doc_id,
            "agency": attrs.get("agencyId"),
            "title": attrs.get("title"),
            "document_type": attrs.get("documentType"),
            "subtype": attrs.get("subtype"),
            "fr_doc_num": attrs.get("frDocNum"),
            "comment_deadline": attrs.get("commentDeadlineEastern"),
            "comment_end_date_utc": attrs.get("commentEndDateUtc"),
            **({"comment_deadline_verification": attrs["commentDeadlineVerification"]}
               if "commentDeadlineVerification" in attrs else {}),
            "docket_id": attrs.get("docketId"),
        }
        if isinstance(doc_id, str) and doc_id.strip():
            doc_entry["url"] = f"https://www.regulations.gov/document/{doc_id.strip()}"
        all_docs.append(doc_entry)

    dated = [d for d in all_docs if d.get("comment_end_date_utc")]
    dated.sort(key=lambda x: x["comment_end_date_utc"] or "")
    undated = [d for d in all_docs if not d.get("comment_end_date_utc")]

    api_total = _safe_dict(result.get("meta")).get("totalElements")
    total_open = (
        api_total if isinstance(api_total, int) and not isinstance(api_total, bool) else len(all_docs)
    )

    response: dict[str, Any] = {
        "agencies_searched": agencies,
        **_workflow_diagnostics(result),
        **({"document_type": document_type} if document_type else {}),
        "total_open": total_open,
        **_page_fields(api_total, page_size, page_number, len(all_docs)),
        "documents": dated + undated,
    }
    if response.get("truncated"):
        first = (page_number - 1) * page_size + 1
        response["truncated_note"] = (
            f"Showing open documents {first}-{first + len(all_docs) - 1} of {api_total}, "
            f"earliest reported dates first; later pages have later metadata dates. "
            + _continue_hint(response, f"more, or a larger page_size (up to {MAX_TOOL_PAGE_SIZE})")
        )
    if undated:
        response["undated_note"] = (
            f"{len(undated)} open document(s) on this page report no commentEndDate; "
            f"they are listed after the dated ones instead of being dropped."
        )
    return response


@mcp.tool(annotations={"title": "FAR Case History", **_OPEN_WORLD})
async def far_case_history(
    docket_id: str,
    page_size: int = DEFAULT_PAGE_SIZE,
    page_number: int = 1,
) -> dict[str, Any]:
    """Get the lifecycle of a FAR/DFARS rulemaking case, summary first.

    Returns the docket metadata (title, abstract, RIN linking to the
    Unified Agenda), the docket's total document count, counts by document
    type and of documents open for comment across the whole docket, and one
    page of its documents, most recent first, with types, subtypes, Federal
    Register document numbers, dates, and URLs. subtype tells a withdrawal,
    extension, or correction apart from a new proposed rule (a withdrawal
    keeps document_type 'Proposed Rule').
    comment_deadline is the Regulations.gov metadata date in Eastern time;
    comment_end_date_utc preserves its UTC instant. comment_deadline_verification
    links to the notice/docket. Read DATES, eligibility, and later extensions
    before treating it as controlling; if unavailable, the controlling date
    cannot be established. Page 1 also gives
    posted_comments for the whole docket: comments posted publicly, not
    comments received (mass-mail duplicates and unposted comments are not
    in it).
    When the docket has more documents, truncated=true and next_page_number
    gives the page that continues the list.

    page_size: 5-100 documents per page (default 25). page_number: 1-40.

    docket_id examples: FAR-2023-0008, DARS-2025-0071
    """
    docket_id = _validate_id(docket_id, field="docket_id")
    page_size = _validate_page_size(page_size)
    page_number = _validate_page_number(page_number)

    docket = await get_docket_detail(docket_id)
    docket_attrs = _safe_dict(_safe_dict(docket.get("data")).get("attributes"))

    docs_result = await _search_documents(
        docket_id=docket_id,
        sort="-postedDate",
        page_size=page_size,
        page_number=page_number,
    )
    documents: list[dict[str, Any]] = []
    for item in _as_list(docs_result.get("data")):
        item = _safe_dict(item)
        attrs = _safe_dict(item.get("attributes"))
        doc_id = item.get("id")
        doc_entry: dict[str, Any] = {
            "document_id": doc_id,
            "document_type": attrs.get("documentType"),
            "subtype": attrs.get("subtype"),
            "title": attrs.get("title"),
            "fr_doc_num": attrs.get("frDocNum"),
            "posted_date": attrs.get("postedDate"),
            "comment_deadline": attrs.get("commentDeadlineEastern"),
            "comment_end_date_utc": attrs.get("commentEndDateUtc"),
            **({"comment_deadline_verification": attrs["commentDeadlineVerification"]}
               if "commentDeadlineVerification" in attrs else {}),
            "within_comment_period": attrs.get("withinCommentPeriod"),
        }
        if isinstance(doc_id, str) and doc_id.strip():
            doc_entry["url"] = f"https://www.regulations.gov/document/{doc_id.strip()}"
        documents.append(doc_entry)
    meta = _safe_dict(docs_result.get("meta"))
    facets = _safe_dict(meta.get("facets"))
    api_total = meta.get("totalElements")
    total_documents = (
        api_total if isinstance(api_total, int) and not isinstance(api_total, bool) else len(documents)
    )

    out: dict[str, Any] = {
        "docket_id": docket_id,
        "title": docket_attrs.get("title"),
        "abstract": docket_attrs.get("dkAbstract"),
        "rin": docket_attrs.get("rin"),
        "agency": docket_attrs.get("agencyId"),
        "url": f"https://www.regulations.gov/docket/{docket_id}",
        "total_documents": total_documents,
    }
    if facets.get("documentType"):
        out["documents_by_type"] = facets["documentType"]
    if "withinCommentPeriod" in facets:
        wcp = _safe_dict(facets["withinCommentPeriod"])
        out["open_for_comment"] = wcp.get("true", wcp.get("True", 0))
    elif total_documents == 0:
        out["open_for_comment"] = 0
    if page_number == 1:
        try:
            comments = await _get("comments", {
                "page[size]": MIN_PAGE_SIZE, "page[number]": 1, "filter[docketId]": docket_id,
            })
        except ToolError as e:
            out["posted_comments_error"] = f"Comment count unavailable: {e}"
        else:
            posted = _safe_dict(comments.get("meta")).get("totalElements")
            if isinstance(posted, int) and not isinstance(posted, bool):
                out["posted_comments"] = posted
                out["count_note"] = _POSTED_COUNT_NOTE
            else:
                out["posted_comments_error"] = (
                    "Comment count unavailable: Regulations.gov did not return a comment total."
                )
    out.update(_workflow_diagnostics(docs_result))
    out.update(_page_fields(api_total, page_size, page_number, len(documents)))
    out["documents"] = documents
    if out.get("truncated"):
        first = (page_number - 1) * page_size + 1
        out["truncated_note"] = (
            f"Showing documents {first}-{first + len(documents) - 1} of {api_total}, most "
            f"recent first. " + _continue_hint(out, "older documents")
        )
    return out


# ---------------------------------------------------------------------------
# Strict parameter validation (cross-fix from sam-gov-mcp 0.3.1)
# ---------------------------------------------------------------------------

def _forbid_extra_params_on_all_tools() -> None:
    """Set extra='forbid' on every registered tool's pydantic arg model.

    MCPServer's default is extra='ignore', which silently drops unknown
    parameter names. A typo like search_documents(keyword='audit') (real
    param is `search_term`) succeeded with the typo silently discarded,
    returning unfiltered data. extra='forbid' raises "Extra inputs are
    not permitted" on typos before any HTTP call.
    """
    for tool in mcp._tool_manager.list_tools():
        am = tool.fn_metadata.arg_model
        am.model_config = {**am.model_config, "extra": "forbid"}
        am.model_rebuild(force=True)


_forbid_extra_params_on_all_tools()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
