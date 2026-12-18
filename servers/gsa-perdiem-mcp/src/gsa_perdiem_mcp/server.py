# SPDX-License-Identifier: MIT
# Copyright (c) James Jenrette / 1102tools
"""GSA Per Diem Rates MCP server.

Federal travel lodging and M&IE rates for CONUS locations. Rates are set
annually per fiscal year (Oct 1 - Sep 30).

ZIP, state, and M&IE lookups for bundled fiscal years are answered from
GSA's published rate, ZIP, and M&IE files (see snapshot.py); no key is
needed. City requests with a supplied county for a bundled year also need
no key or network call. City requests without a county call the GSA Per Diem API, which resolves city names
to rate areas. That call requires PERDIEM_API_KEY (free at
https://api.data.gov/signup/, 1,000 req/hr); without it city lookups return
setup instructions and the bundled lookups keep working. Hosted deployments
(PERDIEM_HOSTED=1) use the publisher's key.

These are maximum reimbursement ceilings, not actual hotel prices.
CONUS only. Non-foreign OCONUS (Alaska, Hawaii, territories) rates are
set by DoD (DTMO); foreign rates by the State Department.
"""

from __future__ import annotations

import collections
import copy
import json as _json
import os
import time
import re
import urllib.parse
from datetime import date as _date
from typing import Any

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__, _geo, snapshot
from ._throughput import GsaPerDiemPacer
from ._pacing import (
    FederalApiPacer,
    government_limited_message,
    government_unavailable_message,
    minutes_text,
)
from .constants import BASE_URL, DEFAULT_TIMEOUT, USER_AGENT


class UserInputError(ValueError, ToolError):
    """An anticipated caller validation error, also compatible with helper callers."""


mcp = MCPServer(
    "gsa-perdiem",
    version=__version__,
    # HTTPX INFO logs include request URLs, including query credentials used by
    # this API. Keep host stderr credential-safe by default.
    log_level="WARNING",
)

# Tool annotations. Every rate tool may call the GSA Per Diem API (city
# resolution, or fiscal years not in the bundled snapshot), so they are
# open-world; only the local status tool is closed-world.
_OPEN_WORLD = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
_LOCAL_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}


# ---------------------------------------------------------------------------
# Defensive helpers
# ---------------------------------------------------------------------------

def _safe_dict(value: Any) -> dict[str, Any]:
    """Return value if it's a dict, else {}."""
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    """Coerce value to list. Empty if None; single-item wrap if dict."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    return [value]


def _safe_int(value: Any, default: int = 0) -> int:
    """Coerce to int, handling None/''/'null'/float-strings/non-parseable."""
    if value in (None, "", "null", "None"):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return default


def _safe_number(value: Any, default: float = 0.0) -> float:
    """Coerce to float; 0.0 for None/NaN/unparseable."""
    if value in (None, "", "null", "None"):
        return default
    try:
        f = float(value)
        if f != f or f in (float("inf"), float("-inf")):  # NaN/Inf
            return default
        return f
    except (TypeError, ValueError):
        return default


def _clamp(value: int, *, field: str, lo: int, hi: int) -> int:
    if value < lo:
        raise UserInputError(f"{field} must be >= {lo}. Got {value}.")
    if value > hi:
        raise UserInputError(f"{field} exceeds maximum of {hi}. Got {value}.")
    return value


def _current_fiscal_year() -> int:
    """US federal FY runs Oct 1 - Sep 30. FY2026 = 2025-10-01 through 2026-09-30."""
    today = _date.today()
    return today.year + 1 if today.month >= 10 else today.year


def _validate_fiscal_year(value: Any, *, field: str = "fiscal_year") -> int:
    """Allow FY2020 through next-FY (for planning).

    Live-verified floor: the rates endpoints return empty for FY2015-2019
    (FY2020 is the earliest that serves data), so years below 2020 are
    rejected instead of producing an unhelpful "No rates found".
    """
    if value is None:
        return _current_fiscal_year()
    if isinstance(value, bool):
        raise UserInputError(f"{field} must be an int year like 2026, not bool.")
    try:
        fy = int(value)
    except (TypeError, ValueError) as exc:
        raise UserInputError(f"{field} must be an int year like 2026. Got {value!r}.") from exc
    current = _current_fiscal_year()
    lo = 2020
    hi = current + 1
    if fy < lo or fy > hi:
        raise UserInputError(
            f"{field}={fy} is out of range. GSA Per Diem data covers "
            f"FY{lo} through FY{hi} (current FY is {current})."
        )
    return fy


# USPS 2-letter state codes plus DC and territories. GSA Per Diem covers
# CONUS (50 states + DC) plus some insular areas.
_USPS_STATES = frozenset({
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL",
    "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME",
    "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH",
    "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI",
    "WY",
    # Territories (OCONUS; accepted so tools can explain, not error)
    "AS", "GU", "MP", "PR", "VI",
})

# GSA CONUS per diem does not cover these. Non-foreign OCONUS rates
# (AK, HI, territories) are set by DoD (DTMO); foreign by State Dept.
# The API accepts these codes but returns empty rate sets, which without
# this guard reads as "standard CONUS rate applies", a real IGCE trap.
_OCONUS_STATES = frozenset({"AK", "HI", "AS", "GU", "MP", "PR", "VI"})

_OCONUS_NOTE = (
    "GSA per diem covers CONUS only. Rates for Alaska, Hawaii, and the "
    "territories (non-foreign OCONUS) are set by DoD's Defense Travel "
    "Management Office at travel.dod.mil; foreign rates by the State "
    "Department at aoprals.state.gov. Do NOT apply the CONUS standard "
    "rate to these locations."
)


def _validate_state(value: Any, *, field: str = "state") -> str:
    if value is None:
        raise UserInputError(f"{field} is required.")
    if not isinstance(value, str):
        raise UserInputError(f"{field} must be a 2-letter USPS code. Got {type(value).__name__}.")
    s = value.strip().upper()
    if len(s) != 2 or not s.isalpha():
        raise UserInputError(
            f"{field} must be a 2-letter USPS code (e.g., 'DC', 'VA'). Got {value!r}."
        )
    if s not in _USPS_STATES:
        raise UserInputError(
            f"{field}={value!r} is not a valid USPS state/territory code. "
            f"Common codes: AL, AK, AZ, AR, CA, CO, CT, DC, ..."
        )
    return s


_ZIP5_RE = re.compile(r"^[0-9]{5}(?:-[0-9]{4})?$")


def _validate_zip(value: Any, *, field: str = "zip_code") -> str:
    if value is None:
        raise UserInputError(f"{field} is required.")
    if not isinstance(value, str):
        value = str(value)
    s = value.strip()
    # Validate the entire ZIP+4 before taking its five-digit prefix.
    if not _ZIP5_RE.fullmatch(s):
        raise UserInputError(
            f"{field} must be a 5-digit US ZIP (ZIP+4 also accepted, e.g., '02101' "
            f"or '02101-1234'). Got {value!r}."
        )
    return s[:5]


_CITY_INVALID_CHARS_RE = re.compile(r"[\x00-\x1f\\]")


def _validate_city(value: Any, *, field: str = "city") -> str:
    if value is None:
        raise UserInputError(f"{field} is required.")
    if not isinstance(value, str):
        raise UserInputError(f"{field} must be a string. Got {type(value).__name__}.")
    # Check raw value for control chars before stripping (strip() eats \n, \r, \t)
    if _CITY_INVALID_CHARS_RE.search(value):
        raise UserInputError(
            f"{field}={value!r} contains control characters or backslashes. "
            f"Use plain city names like 'Boston' or 'Saint Louis'."
        )
    # GSA publishes composite NSA names like "Boston / Cambridge"; users
    # paste them verbatim. Treat forward slashes as separators, not errors.
    value = value.replace("/", " ")
    s = re.sub(r"\s+", " ", value).strip()
    if not s:
        raise UserInputError(f"{field} cannot be empty or whitespace.")
    if len(s) > 100:
        raise UserInputError(f"{field} exceeds 100 chars. Got {len(s)}.")
    # Reject path-traversal sequences. Slashes were replaced with spaces
    # above and the URL encoder never emits raw slashes, but '..' alone is
    # still worth blocking.
    if ".." in s:
        raise UserInputError(
            f"{field}={value!r} contains '..' which is not a valid city name."
        )
    return s


_MONTH_SHORTS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun",
                 "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MONTH_FULL = ("January", "February", "March", "April", "May", "June",
               "July", "August", "September", "October", "November", "December")
_MONTH_LOOKUP = {m.lower(): m for m in _MONTH_SHORTS}
_MONTH_LOOKUP.update({full.lower(): _MONTH_SHORTS[i] for i, full in enumerate(_MONTH_FULL)})


def _validate_travel_month(value: Any, *, field: str = "travel_month") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise UserInputError(f"{field} must be a month name like 'Jan' or 'January'.")
    s = value.strip()
    if not s:
        return None
    # Exact 3-letter abbreviation or exact full name, case-insensitive.
    # Prefix matching is deliberately NOT done: it silently accepted any
    # word whose first three letters spelled a month ("Mayhem" -> May).
    month = _MONTH_LOOKUP.get(s.lower())
    if month is None:
        raise UserInputError(
            f"{field}={value!r} must be an exact month: 'Jan'-'Dec' or "
            f"'January'-'December' (case-insensitive)."
        )
    return month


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
# Auth and HTTP
# ---------------------------------------------------------------------------

def _hosted() -> bool:
    """True in the 1102tools hosted container, which holds the publisher key."""
    return os.environ.get("PERDIEM_HOSTED", "").strip() == "1"


def _get_api_key() -> str:
    key = os.environ.get("PERDIEM_API_KEY", "").strip()
    if key:
        return key
    if _hosted():
        raise ToolError(
            "GSA Per Diem service credential is not configured. This is a "
            "server-side problem with the hosted service; ZIP, state, and M&IE "
            "lookups for bundled fiscal years still work."
        )
    raise ToolError(_KEY_MISSING)


def _live_access_mode() -> str:
    configured = bool(os.environ.get("PERDIEM_API_KEY", "").strip())
    if _hosted():
        return "hosted_publisher_key" if configured else "hosted_key_missing"
    return "configured_unverified" if configured else "key_missing"


_KEY_MISSING = (
    "This request uses the GSA Per Diem API, which needs a free api.data.gov "
    "key: register at https://api.data.gov/signup/, set PERDIEM_API_KEY, and "
    "restart the server. ZIP, state, and M&IE lookups for bundled fiscal "
    "years work without a key. City lookups, estimates, and comparisons with "
    "a supplied county for a bundled fiscal year also work without a key."
)


_LIVE_TOOLS = ["lookup_city_perdiem", "estimate_travel_cost", "compare_locations"]
_BUNDLED_TOOLS = ["lookup_zip_perdiem", "lookup_state_rates", "get_mie_breakdown"]


@mcp.tool(annotations={"title": "Get Per Diem Data Status", **_LOCAL_ONLY})
def get_data_status() -> dict[str, Any]:
    """Report which fiscal years are bundled, their GSA source files, and which tools call the GSA API.

    ZIP, state, and M&IE lookups for bundled fiscal years are answered
    from GSA's published files with no network call. City requests with a
    supplied county for a bundled year also need no key or network call.
    City-name requests without a county, and unbundled years, use the live
    GSA Per Diem API. Credential
    presence is reported without revealing or validating any value.
    """
    years = snapshot.available_years()
    sources = {}
    for fy in years:
        meta = snapshot.manifest()["fiscal_years"][str(fy)]
        sources[str(fy)] = {
            "zip_file": meta["zip"]["url"],
            "zip_file_published": meta["zip"].get("published"),
            "zip_file_sha256": meta["zip"]["sha256"],
            "rate_file": meta["rates"]["url"],
            "mie_file": meta["mie"]["url"],
            "mie_file_covers": meta["mie"].get("covers"),
        }
    mode = _live_access_mode()
    out: dict[str, Any] = {
        "service": "GSA Per Diem",
        "current_fiscal_year": _current_fiscal_year(),
        "bundled_fiscal_years": years,
        "bundled_sources": sources,
        "bundled_tools": _BUNDLED_TOOLS,
        "live_api_tools": _LIVE_TOOLS,
        "live_api_also_used_for": (
            "ZIP, state, and M&IE lookups for fiscal years not bundled"
            + (f" (bundled: FY{years[0]}-FY{years[-1]})" if years else "")
        ),
        "live_lookup_access": mode,
    }
    if mode == "key_missing":
        out["credential_env"] = "PERDIEM_API_KEY"
        out["setup_url"] = "https://api.data.gov/signup/"
        out["access_note"] = _KEY_MISSING
    elif mode == "configured_unverified":
        out["credential_env"] = "PERDIEM_API_KEY"
        out["validation"] = "presence_only"
    return out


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
    # Up to four GSA Per Diem calls in flight; starts stay 0.6 seconds apart.
    return GsaPerDiemPacer(credential=api_key)


# api.data.gov limits a registered key per rolling hour (1,000 by default), not per
# second, so a registered key can burst.
REGISTERED_KEY_INTERVAL = 0.6
HOURLY_UPSTREAM_CAP = int(os.environ.get("API_DATA_GOV_HOURLY_CAP", "950"))
_upstream_starts: collections.deque[float] = collections.deque()

# Hosted deployments opt in to a bounded response cache (off by default locally).
RESPONSE_CACHE_SECONDS = float(os.environ.get("MCP_RESPONSE_CACHE_SECONDS", "0") or 0)
_RESPONSE_CACHE_MAX_ENTRIES = 2048
_response_cache: dict[str, tuple[float, Any]] = {}


def _reserve_hourly_upstream() -> None:
    now = time.monotonic()
    while _upstream_starts and _upstream_starts[0] <= now - 3600:
        _upstream_starts.popleft()
    if len(_upstream_starts) >= HOURLY_UPSTREAM_CAP:
        retry = int(_upstream_starts[0] + 3600 - now) + 1 if _upstream_starts else 3600
        wait = minutes_text(retry)
        if _hosted():
            raise ToolError(
                f"The hosted GSA Per Diem server has used its shared hourly budget of "
                f"{HOURLY_UPSTREAM_CAP} calls. Try again in {wait}. "
                f"For no shared limit, install it locally: https://1102tools.com/#local-or-hosted"
            )
        raise ToolError(
            f"This GSA Per Diem install has used its hourly budget of "
            f"{HOURLY_UPSTREAM_CAP} government calls. Try again in {wait}."
        )
    _upstream_starts.append(now)


def _cache_get(cache_key: str) -> Any:
    if RESPONSE_CACHE_SECONDS <= 0:
        return None
    hit = _response_cache.get(cache_key)
    if hit is None:
        return None
    expires, value = hit
    if expires <= time.monotonic():
        _response_cache.pop(cache_key, None)
        return None
    return copy.deepcopy(value)


def _cache_put(cache_key: str, value: Any) -> None:
    if RESPONSE_CACHE_SECONDS <= 0:
        return
    if len(_response_cache) >= _RESPONSE_CACHE_MAX_ENTRIES:
        _response_cache.pop(next(iter(_response_cache)))
    _response_cache[cache_key] = (time.monotonic() + RESPONSE_CACHE_SECONDS, copy.deepcopy(value))


def _format_error(status: int, body: Any, api_key: str | None = None) -> str:
    """Plain user-facing text for an HTTP error. Never includes the response body."""
    mode = _live_access_mode()
    if status == 403:
        if mode.startswith("hosted"):
            return (
                "HTTP 403: the GSA Per Diem API rejected this service's credential. "
                "This is a server-side issue; ZIP, state, and M&IE lookups for "
                "bundled fiscal years still work without it."
            )
        return (
            "HTTP 403: api.data.gov rejected the configured PERDIEM_API_KEY. "
            "Check the key at https://api.data.gov/signup/."
        )
    if status == 429:
        return government_limited_message(_SERVICE, None, _rate_limit_fact())
    if status == 404:
        return (
            "HTTP 404: Endpoint not found. If you passed a city with '..' or a "
            "slash, it may have been rejected by the API router."
        )
    if status >= 500:
        return government_unavailable_message(_SERVICE, f"error {status}")
    return f"HTTP {status}: The government's {_SERVICE} API rejected this request."


_SERVICE = "GSA Per Diem"


def _rate_limit_fact() -> str | None:
    """The one plain fact worth adding to a 429: a local key's hourly limit."""
    if _live_access_mode().startswith("hosted"):
        return None
    return "A PERDIEM_API_KEY allows 1,000 calls an hour by default."


async def _get(path: str) -> Any:
    """GET helper with API key injection. Returns parsed JSON."""
    cached = _cache_get(path)
    if cached is not None:
        return cached
    key = _get_api_key()
    _reserve_hourly_upstream()
    # The key travels in api.data.gov's X-Api-Key header, never in the URL, so
    # upstream and infrastructure URL logs cannot hold it.
    url = f"{BASE_URL}/{path}"
    try:
        async with _pacer(key).request_slot() as pacing:
            r = await _get_client().get(url, headers={"X-Api-Key": key})
            pacing.observe_response(r)
            pacing.raise_if_rate_limited(
                r,
                service=_SERVICE,
                guidance=_rate_limit_fact(),
                error_type=ToolError,
            )
    except httpx.TimeoutException as e:
        raise ToolError(government_unavailable_message(_SERVICE, "timed out")) from e
    except httpx.RequestError as e:
        raise ToolError(
            government_unavailable_message(_SERVICE, "could not connect")
        ) from e
    except RuntimeError as e:
        raise ToolError(_redact_sensitive_text(str(e), key)) from e
    if r.status_code >= 400:
        raise ToolError(_format_error(r.status_code, r.text, key))
    try:
        payload = _redact_sensitive_payload(r.json(), key)
    except (ValueError, _json.JSONDecodeError) as e:
        raise ToolError(
            government_unavailable_message(_SERVICE, "sent an unreadable response")
        ) from e
    _cache_put(path, payload)
    return payload


# ---------------------------------------------------------------------------
# Response parsing helpers
# ---------------------------------------------------------------------------

def _parse_rate_entry(entry: Any) -> dict[str, Any]:
    """Parse one rate entry from the API response.

    Defensive against None entry, None months, single-dict month collapse,
    None/string values, missing keys.
    """
    entry = _safe_dict(entry)
    months_raw = _as_list(_safe_dict(entry.get("months")).get("month"))
    months: dict[str, int] = {}
    months_without_data: list[str] = []
    for m in months_raw:
        m = _safe_dict(m)
        short = m.get("short")
        if not isinstance(short, str) or not short:
            continue
        # A null or unparseable value must NOT become $0: it would poison
        # lodging_min, flip has_seasonal_variation, and price lodging at $0
        # downstream. Track it as missing instead.
        value = _safe_int(m.get("value"), default=0)
        if value > 0:
            months[short] = value
        else:
            months_without_data.append(short)

    city = entry.get("city") or ""
    if not isinstance(city, str):
        city = str(city) if city is not None else ""
    # Some FY2026 API rows carry trailing spaces ("State College "); names
    # must match the bundled GSA files exactly for rate-area identification.
    city = re.sub(r"\s+", " ", city).strip()

    # The API uses the literal string "Standard Rate" for the standard-rate row.
    # `standardRate` field is unreliable (always "false"), so we match by name.
    is_standard = city.strip().lower() == "standard rate"

    lodging_values = list(months.values()) if months else []
    lodging_min = min(lodging_values) if lodging_values else 0
    lodging_max = max(lodging_values) if lodging_values else 0

    county = entry.get("county")
    if not isinstance(county, str) or not county:
        county = "N/A"

    meals = _safe_int(entry.get("meals"), default=0)

    out = {
        "city": city or None,
        "county": county,
        "meals": meals,
        "is_standard_rate": is_standard,
        "lodging_by_month": months,
        "lodging_min": lodging_min,
        "lodging_max": lodging_max,
        "has_seasonal_variation": bool(lodging_values) and lodging_min != lodging_max,
        "has_monthly_data": bool(months),
    }
    if months_without_data:
        out["months_without_data"] = months_without_data
    return out


def _normalize_for_match(s: str) -> str:
    """Normalize a city string for matching: lowercase, strip common punctuation
    (including the slashes GSA uses in composite NSA names), collapse
    whitespace. Handles ASCII and typographic apostrophes."""
    s = s.lower()
    for ch in ("'", "\u2019", "\u2018", ".", ",", "-", "/"):
        s = s.replace(ch, " ")
    return re.sub(r"\s+", " ", s).strip()


def _is_composite_part(query: str, nsa_name: str) -> bool:
    """True when the normalized query is one whole slash-separated part of
    an NSA name ("Woburn" in "Burlington / Woburn"), never a substring of a
    part ("Milton" is not part of "Hamilton")."""
    q = _normalize_for_match(query)
    return bool(q) and q in {_normalize_for_match(part) for part in nsa_name.split("/")}


def _select_best_rate(
    response: Any,
    query_city: str | None = None,
) -> dict[str, Any] | None:
    """Select the best matching rate from an API response.

    Priority (when query_city given):
      1. Exact city match (after normalization)
      2. Composite name match ("Boston" -> "Boston / Cambridge")
      3. API-resolved NSA, match_type='api_resolved': the city endpoint does
         city-to-county-to-NSA resolution server-side, so a response with
         NSA rows and NO Standard Rate row means GSA resolved the query to
         those rate areas even though no name matches (live-verified:
         Washington/DC -> "District of Columbia", McLean/VA -> DC NSA,
         Penasco/NM -> Taos). Among several rows, prefer the one whose
         county mentions the query; other rows are listed in
         `other_candidates` so nothing is silently discarded.
      4. Standard Rate with match_type='standard_fallback': the response
         carries a Standard Rate row, meaning the query fell through to the
         state-wide default (unlisted city).

    Without query_city: returns first NSA, else first entry.

    Defensive against None response, list response, malformed rates.
    Adds `match_type` to the returned dict so callers can detect when the
    query didn't match exactly.
    """
    response = _safe_dict(response)
    rates = _as_list(response.get("rates"))
    if not rates:
        return None
    first = _safe_dict(rates[0])
    raw_entries = _as_list(first.get("rate"))
    if not raw_entries:
        return None

    parsed = [_parse_rate_entry(e) for e in raw_entries]
    parsed = [p for p in parsed if p.get("city")]  # drop entries with no city
    if not parsed:
        return None

    def tag(rate: dict[str, Any], match_type: str) -> dict[str, Any]:
        out = dict(rate)
        out["match_type"] = match_type
        return out

    if query_city:
        q = _normalize_for_match(query_city)
        # Exact match
        exact = [p for p in parsed if p["city"] and _normalize_for_match(p["city"]) == q]
        if exact:
            return tag(exact[0], "exact")
        # Composite name match: a whole part ("Boston" in "Boston / Cambridge")
        composite = [
            p for p in parsed
            if p["city"]
            and _is_composite_part(query_city, p["city"])
            and not p["is_standard_rate"]
        ]
        if composite:
            return tag(composite[0], "composite")

        standard = [p for p in parsed if p["is_standard_rate"]]
        nsa = [p for p in parsed if not p["is_standard_rate"]]

        # No Standard Rate row present: GSA resolved the query city to the
        # returned NSA(s). Trust the resolution instead of warning on it.
        if nsa and not standard:
            county_hits = [
                p for p in nsa
                if q and q in _normalize_for_match(str(p.get("county") or ""))
            ]
            chosen = county_hits[0] if county_hits else nsa[0]
            out = tag(chosen, "api_resolved")
            others = [p["city"] for p in nsa if p is not chosen]
            if others:
                out["other_candidates"] = others
            return out

        # Standard Rate row present and nothing matched: the query fell
        # through to the state-wide default rate.
        if standard:
            return tag(standard[0], "standard_fallback")
        return tag(parsed[0], "api_resolved")

    # No query_city: caller wants any representative rate.
    nsa = [p for p in parsed if not p["is_standard_rate"]]
    if nsa:
        return tag(nsa[0], "first_nsa")
    return tag(parsed[0], "standard_only")


def _normalize_city_for_url(city: str) -> str:
    """Normalize a city name for the GSA URL path.

    GSA's URL routing rejects apostrophes and some hyphens. We replace them
    with spaces; URL encoding then turns those into %20. We do NOT preserve
    slashes -- they're encoded so path traversal is impossible.
    """
    # Apostrophe / hyphen become spaces (GSA quirk)
    s = city.replace("'", " ").replace("\u2019", " ").replace("-", " ")
    # Collapse multiple spaces
    s = re.sub(r"\s+", " ", s).strip()
    # safe='' encodes /, ., :, everything except unreserved chars.
    return urllib.parse.quote(s, safe="")


# ---------------------------------------------------------------------------
# Rate records and resolution
# ---------------------------------------------------------------------------

def _from_area_record(rec: dict[str, Any]) -> dict[str, Any]:
    """Convert a snapshot area record into the parsed-entry shape used by the tools."""
    months = rec["lodging_by_month"]
    values = list(months.values())
    return {
        "city": rec["destination"],
        "county": rec["location_defined"],
        "state": rec["state"],
        "meals": rec["meals"],
        "is_standard_rate": rec["is_standard_rate"],
        "lodging_by_month": dict(months),
        "lodging_min": min(values),
        "lodging_max": max(values),
        "has_seasonal_variation": min(values) != max(values),
        "has_monthly_data": True,
        "_area_id": rec["area_id"],
    }


def _parsed_entries(response: Any) -> list[dict[str, Any]]:
    response = _safe_dict(response)
    rates = _as_list(response.get("rates"))
    if not rates:
        return []
    raw_entries = _as_list(_safe_dict(rates[0]).get("rate"))
    return [p for p in (_parse_rate_entry(e) for e in raw_entries) if p.get("city")]


def _rate_signature(p: dict[str, Any]) -> tuple:
    return (tuple(sorted(p["lodging_by_month"].items())), p["meals"])


def _candidate_summary(p: dict[str, Any]) -> dict[str, Any]:
    out = {
        "destination": p["city"],
        "location_defined": p["county"],
        "is_standard_rate": p["is_standard_rate"],
        "lodging_range": _format_lodging_range(p),
        "lodging_by_month": p["lodging_by_month"],
        "mie_daily": p["meals"],
        "max_daily_total": p["lodging_max"] + p["meals"],
    }
    if p.get("state"):
        out["state"] = p["state"]
    return out


def _api_source(path: str) -> dict[str, Any]:
    return {"kind": "gsa_per_diem_api", "endpoint": f"{BASE_URL}/{path}"}


def _area_id_for(snap: snapshot.Year, state: str, p: dict[str, Any]) -> Any:
    if "_area_id" in p:
        return p["_area_id"]
    if p["is_standard_rate"]:
        return snapshot.STANDARD
    return snap.destination_id(state, p["city"])


_COUNTY_WORD_RE = re.compile(r"\b(counties|county|parishes|parish)\b", re.IGNORECASE)


def _norm_county(text: str) -> str:
    """Fold accents, St./Saint, punctuation, and County/Parish words for unbundled matching."""
    return _geo.norm(_COUNTY_WORD_RE.sub("", text))


def _is_full_state_list(snap: snapshot.Year | None, state: str, nsa: list[dict[str, Any]]) -> bool:
    """GSA answers an unrecognized city with every rate area in the state."""
    if snap is None:
        return False
    names = {snap.destinations[i]["name"] for i in snap.state_destination_ids(state)}
    return len(names) >= 2 and names <= {p["city"] for p in nsa}


def _census_suggestion(snap: snapshot.Year | None, state: str, city: str) -> dict[str, Any] | None:
    if snap is None:
        return None
    areas, counties = snap.census_areas(state, city)
    if len(areas) != 1:
        return None
    rec = _from_area_record(snap.area_rate(next(iter(areas)), state))
    out = _candidate_summary(rec)
    out["basis"] = (
        "Census 2020 place/county records"
        + (f" place {city!r} in {', '.join(c.split('|', 1)[1].title() for c in counties)} County"
           if counties else "")
        + "; not a GSA determination"
    )
    return out


def _resolve_city(
    response: Any, city: str, state: str, year: int
) -> dict[str, Any]:
    """Interpret a GSA city-endpoint response without guessing.

    Returns {"status": resolved|ambiguous|unresolved|no_data, ...}.
    """
    parsed = _parsed_entries(response)
    if not parsed:
        return {"status": "no_data"}
    snap = snapshot.load_year(year)
    q = _normalize_for_match(city)

    exact = [p for p in parsed if _normalize_for_match(p["city"]) == q]
    if exact:
        return {"status": "resolved", "rate": exact[0], "match_type": "exact"}

    standard = [p for p in parsed if p["is_standard_rate"]]
    nsa = [p for p in parsed if not p["is_standard_rate"]]

    composite = [p for p in nsa if _is_composite_part(city, p["city"])]
    if len(composite) == 1:
        return {"status": "resolved", "rate": composite[0], "match_type": "composite"}

    # A list of every rate area in the state means GSA did not recognize the
    # city; no name match inside that list is GSA's answer.
    if standard and nsa and _is_full_state_list(snap, state, nsa):
        return {"status": "unresolved", "suggestion": _census_suggestion(snap, state, city)}

    candidates = nsa + standard[:1]
    if len(candidates) == 1:
        only = candidates[0]
        return {
            "status": "resolved",
            "rate": only,
            "match_type": "standard_fallback" if only["is_standard_rate"] else "api_resolved",
        }

    # GSA returned several rate areas (the place's ZIPs span a boundary).
    # Break the tie only when Census places the city in exactly one of them.
    if snap is not None:
        areas, _counties = snap.census_areas(state, city)
        hits = [p for p in candidates if _area_id_for(snap, state, p) in areas]
        if len(hits) == 1:
            chosen = hits[0]
            return {
                "status": "resolved",
                "rate": chosen,
                "match_type": "census_tiebreak",
                "other_candidates": [p["city"] for p in candidates if p is not chosen],
            }
    return {"status": "ambiguous", "candidates": candidates}


def _resolve_city_by_county(
    snap: snapshot.Year, city: str, state: str, county: str
) -> dict[str, Any]:
    area = snap.area_for_county(state, county, place=city)
    if area is None:
        return {"status": "invalid_county"}
    rec = _from_area_record(snap.area_rate(area, state))
    return {"status": "resolved", "rate": rec, "match_type": "county"}


def _resolve_city_locally(snap: snapshot.Year, city: str, state: str) -> dict[str, Any] | None:
    """Settle a city lookup from bundled data, or None to ask GSA.

    Census place records plus GSA's county definitions settle most city
    lookups without calling GSA. Names Census doesn't list, and places whose
    counties sit in different rate areas, still go to GSA's city lookup.
    """
    # A city named exactly like one of the state's rate areas is that area, the
    # same exact-name match GSA's city lookup makes (Chicago spans counties in
    # more than one area, but "Chicago" is a listed destination).
    q = _normalize_for_match(city)
    named = [i for i in snap.state_destination_ids(state)
             if _normalize_for_match(snap.destinations[i]["name"]) == q]
    if len(named) == 1:
        rec = _from_area_record(snap.area_rate(named[0], state))
        return {"status": "resolved", "rate": rec, "match_type": "exact"}
    areas, _counties = snap.census_areas(state, city)
    if len(areas) != 1:
        return None
    (area,) = areas
    rec = _from_area_record(snap.area_rate(area, state))
    if _normalize_for_match(rec["city"]) == q:
        match_type = "exact"
    elif area == snapshot.STANDARD:
        match_type = "standard_local"
    else:
        match_type = "census_local"
    return {"status": "resolved", "rate": rec, "match_type": match_type}


async def _lookup_city(
    city: str, state: str, year: int, county: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve a city (optionally with county) to a rate. Returns (resolution, source)."""
    snap = snapshot.load_year(year)
    if county and snap is not None:
        return _resolve_city_by_county(snap, city, state, county), snap.source
    local = _resolve_city_locally(snap, city, state) if not county and snap is not None else None
    if local is not None:
        return local, snap.source
    path = f"city/{_normalize_city_for_url(city)}/state/{state}/year/{year}"
    response = await _get(path)
    if county:
        # No bundled data for this year: filter GSA's candidates by county text.
        cq = _norm_county(county)
        parsed = [p for p in _parsed_entries(response)
                  if cq and cq in _norm_county(str(p.get("county") or ""))]
        if len(parsed) == 1:
            return {"status": "resolved", "rate": parsed[0], "match_type": "county"}, _api_source(path)
        return {"status": "invalid_county"}, _api_source(path)
    return _resolve_city(response, city, state, year), _api_source(path)


def _unresolved_payload(res: dict[str, Any], city: str, state: str) -> dict[str, Any]:
    status = res["status"]
    out: dict[str, Any] = {"status": status}
    if status == "ambiguous":
        out["candidates"] = [_candidate_summary(p) for p in res["candidates"]]
        out["note"] = (
            f"GSA lists more than one rate area for {city}, {state}. Per diem follows the "
            f"county or locality of the work location; supplying county selects one."
        )
    elif status == "unresolved":
        out["note"] = (
            f"GSA's city lookup did not recognize {city!r} in {state}; it returned every "
            f"rate area in the state rather than a match. Supplying county, or using "
            f"lookup_zip_perdiem, determines the rate."
        )
        if res.get("suggestion"):
            out["census_suggestion"] = res["suggestion"]
    elif status == "invalid_county":
        out["note"] = (
            f"The supplied county is not a recognized {state} county or county-equivalent, "
            f"or does not match the supplied city or locality's county for a special rate area. "
            f"Check the work location's city and county."
        )
    return out


# ---------------------------------------------------------------------------
# Core tools
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "Lookup City Per Diem", **_OPEN_WORLD})
async def lookup_city_perdiem(
    city: str,
    state: str,
    fiscal_year: int | None = None,
    county: str | None = None,
) -> dict[str, Any]:
    """Look up federal per diem rates for a city and state.

    Returns lodging rates (monthly breakdown for seasonal locations) and
    M&IE (meals and incidental expenses) for the specified fiscal year.

    state: 2-letter USPS code (e.g., 'DC', 'VA', 'MD', 'CA').
    fiscal_year: defaults to current FY. FY runs Oct 1 - Sep 30, so
    FY2026 = 2025-10-01 through 2026-09-30.
    county: optional county or independent city (e.g., 'Fairfax',
    'Hampden', 'Richmond city'). When given for a bundled fiscal year the
    rate is determined from GSA's county definitions without an API call.

    Without county, the GSA Per Diem API resolves the city name to rate
    areas. The result's status is:
    - resolved: one rate applies (exact name, composite name such as
      'Boston / Cambridge', GSA's own city-to-county resolution, or a
      Census county tie-break among GSA's candidates)
    - ambiguous: GSA lists several rate areas for the city; candidates are
      returned and no single rate is chosen
    - unresolved: GSA did not recognize the city; no rate is asserted

    CONUS only: AK, HI, and territories return a pointer to DoD/State rates.
    """
    city_clean = _validate_city(city, field="city")
    state_upper = _validate_state(state, field="state")
    year = _validate_fiscal_year(fiscal_year, field="fiscal_year")
    county_clean = _validate_county(county)
    query = {"city": city_clean, "state": state_upper, "fiscal_year": year}
    if county_clean:
        query["county"] = county_clean

    if state_upper in _OCONUS_STATES:
        return {"query": query, "oconus": True, "error": _OCONUS_NOTE}

    res, source = await _lookup_city(city_clean, state_upper, year, county_clean)
    if res["status"] == "no_data":
        out = {"query": query, "error": f"No rates found for {city_clean}, {state_upper} in FY{year}."
               + _no_rates_hint(year)}
    elif res["status"] != "resolved":
        out = {"query": query, **_unresolved_payload(res, city_clean, state_upper), "source": source}
    else:
        best = res["rate"]
        out = {
            "query": query,
            "status": "resolved",
            "matched_city": best["city"],
            "match_type": res["match_type"],
            "match_note": _match_note(res["match_type"], city_clean, best, res.get("other_candidates")),
            "county": best["county"],
            "is_standard_rate": best["is_standard_rate"],
            "lodging_by_month": best["lodging_by_month"],
            "lodging_range": _format_lodging_range(best),
            "mie_daily": best["meals"],
            "mie_first_last_day": round(best["meals"] * 0.75, 2),
            "max_daily_total": best["lodging_max"] + best["meals"],
            "has_monthly_data": best["has_monthly_data"],
            "source": source,
        }
        if res.get("other_candidates"):
            out["other_candidates"] = res["other_candidates"]
        if best.get("months_without_data"):
            out["months_without_data"] = best["months_without_data"]
    return out


def _match_note(
    match_type: str | None,
    query_city: str,
    best: dict[str, Any] | None = None,
    others: list[str] | None = None,
) -> str | None:
    """Human-readable note explaining non-exact matches."""
    best = best or {}
    if match_type in (None, "exact"):
        return None
    if match_type == "composite":
        return f"{query_city!r} is part of a composite NSA name."
    if match_type == "standard_fallback":
        return (
            f"GSA resolved {query_city!r} to the Standard Rate: it is not in a "
            f"listed non-standard area for this state."
        )
    if match_type == "api_resolved":
        return (
            f"GSA resolved {query_city!r} to the {best.get('city')!r} rate "
            f"area (county: {best.get('county')}). This is the API's own "
            f"city-to-county resolution, not a name-match failure."
        )
    if match_type == "census_tiebreak":
        return (
            f"GSA listed several rate areas for {query_city!r} ({[best.get('city')] + (others or [])}). "
            f"Census 2020 place records put {query_city!r} only in the "
            f"{best.get('city')!r} area, so that rate is shown."
        )
    if match_type == "county":
        return "Rate determined from GSA's county definitions for the supplied county."
    if match_type == "census_local":
        return (
            f"Census 2020 place records put {query_city!r} in the {best.get('city')!r} "
            f"rate area under GSA's county definitions."
        )
    if match_type == "standard_local":
        return (
            f"{query_city!r} is not in a listed non-standard area for this state under "
            f"GSA's county definitions, so the Standard Rate applies."
        )
    return None


def _no_rates_hint(year: int) -> str:
    """Extra context for empty results when querying the upcoming FY."""
    if year > _current_fiscal_year():
        return (
            f" FY{year} rates may simply not be published yet; GSA posts "
            f"new-FY rates in late August."
        )
    return ""


def _format_lodging_range(rate: dict[str, Any]) -> str:
    lo = rate.get("lodging_min", 0)
    hi = rate.get("lodging_max", 0)
    if not rate.get("has_monthly_data"):
        return "no monthly lodging data available"
    if rate.get("has_seasonal_variation"):
        return f"${lo}-${hi}/night"
    return f"${lo}/night"


def _validate_county(value: Any, *, field: str = "county") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise UserInputError(f"{field} must be a string county name like 'Fairfax'.")
    s = re.sub(r"\s+", " ", value).strip()
    if not s:
        return None
    if len(s) > 80 or _CITY_INVALID_CHARS_RE.search(s):
        raise UserInputError(f"{field}={value!r} is not a valid county name.")
    return s


@mcp.tool(annotations={"title": "Lookup ZIP Per Diem", **_OPEN_WORLD})
async def lookup_zip_perdiem(
    zip_code: str,
    fiscal_year: int | None = None,
    county: str | None = None,
) -> dict[str, Any]:
    """Look up federal per diem rates by ZIP code.

    Accepts 5-digit ZIPs or ZIP+4 (e.g., '02101' or '02101-1234').
    Bundled fiscal years are answered from GSA's published ZIP file with
    no API call; other years use the GSA Per Diem API.

    GSA sets rates by county or locality, and about 1,800 ZIPs span more
    than one rate area. The result's status is 'resolved' when every rate
    area GSA lists for the ZIP has the same rate, otherwise 'ambiguous'
    with all candidates and no single rate chosen. county (optional)
    selects the candidate for that county.
    """
    zip5 = _validate_zip(zip_code, field="zip_code")
    year = _validate_fiscal_year(fiscal_year, field="fiscal_year")
    county_clean = _validate_county(county)
    base: dict[str, Any] = {"zip_code": zip5, "fiscal_year": year}
    if county_clean:
        base["county"] = county_clean

    snap = snapshot.load_year(year)
    if snap is not None:
        areas = snap.zip_areas(zip5)
        candidates = [_from_area_record(snap.area_rate(a, st)) for a, st in areas]
        source = snap.source
        if county_clean and candidates:
            wanted: set[tuple[Any, str]] = set()
            for st in {st for _, st in areas}:
                for area in snap.areas_for_county(st, county_clean):
                    area_st = st if area == snapshot.STANDARD else snap.destinations[int(area)]["state"]
                    wanted.add((area, area_st))
            if not wanted:
                return {**base, "status": "invalid_county",
                        "note": "No county or county-equivalent in this ZIP's state(s) matches the supplied county.",
                        "source": source}
            candidates = [p for p in candidates if (p["_area_id"], p["state"]) in wanted]
    else:
        path = f"zip/{zip5}/year/{year}"
        candidates = _parsed_entries(await _get(path))
        source = _api_source(path)
        if county_clean:
            cq = _norm_county(county_clean)
            candidates = [p for p in candidates
                          if cq and cq in _norm_county(str(p.get("county") or ""))]

    if not candidates:
        return {
            **base,
            "error": (
                ("No rate area for this ZIP matches the supplied county." if county_clean else
                 "No rates found for this ZIP.")
                + _no_rates_hint(year)
                + ("" if county_clean else " If this ZIP is in Alaska, Hawaii, or a territory: " + _OCONUS_NOTE)
            ),
            "source": source,
        }

    distinct = {_rate_signature(p) for p in candidates}
    if len(distinct) > 1:
        return {
            **base,
            "status": "ambiguous",
            "candidates": [_candidate_summary(p) for p in candidates],
            "note": (
                f"ZIP {zip5} spans {len(candidates)} per diem rate areas with different rates. "
                f"GSA assigns rates by the county or locality of the work location, not by "
                f"ZIP; supplying county selects one."
            ),
            "source": source,
        }

    best = next((p for p in candidates if not p["is_standard_rate"]), candidates[0])
    out = {
        **base,
        "status": "resolved",
        "matched_city": best["city"],
        "match_type": "county" if county_clean else "zip",
        "county": best["county"],
        "is_standard_rate": best["is_standard_rate"],
        "lodging_by_month": best["lodging_by_month"],
        "lodging_range": _format_lodging_range(best),
        "mie_daily": best["meals"],
        "mie_first_last_day": round(best["meals"] * 0.75, 2),
        "max_daily_total": best["lodging_max"] + best["meals"],
        "has_monthly_data": best["has_monthly_data"],
        "source": source,
    }
    if county_clean:
        # "county" above is the rate area's definition; keep the caller's input too.
        out["county_supplied"] = county_clean
    if len(candidates) > 1:
        out["same_rate_areas"] = [p["city"] for p in candidates]
    return out


@mcp.tool(annotations={"title": "Lookup State Rates", **_OPEN_WORLD})
async def lookup_state_rates(
    state: str,
    fiscal_year: int | None = None,
) -> dict[str, Any]:
    """Get all Non-Standard Area (NSA) per diem rates for a state.

    Returns every city/county with rates above the standard rate in that
    state, plus the state's standard rate. Seasonal areas include their
    lodging rate for each month (lodging_by_month). Useful for comparing rates
    across cities within a state or for building a travel IGCE with
    multiple destinations. Bundled fiscal years are answered from GSA's
    published files with no API call.

    CONUS only: AK, HI, and territories return a pointer to DoD/State rates
    instead of an empty list that would falsely imply the standard CONUS
    rate applies there.
    """
    state_upper = _validate_state(state, field="state")
    year = _validate_fiscal_year(fiscal_year, field="fiscal_year")

    if state_upper in _OCONUS_STATES:
        return {
            "state": state_upper,
            "fiscal_year": year,
            "oconus": True,
            "error": _OCONUS_NOTE,
        }

    snap = snapshot.load_year(year)
    standard: dict[str, Any] | None = None
    if snap is not None:
        parsed = [_from_area_record(snap.area_rate(i, state_upper))
                  for i in snap.state_destination_ids(state_upper)]
        parsed.sort(key=lambda p: p["city"])
        std = _from_area_record(snap.area_rate(snapshot.STANDARD, state_upper))
        standard = {"lodging": std["lodging_max"], "mie": std["meals"]}
        source = snap.source
    else:
        path = f"state/{state_upper}/year/{year}"
        parsed = _parsed_entries(await _get(path))
        source = _api_source(path)
        if not parsed:
            return {
                "state": state_upper,
                "fiscal_year": year,
                "nsa_count": 0,
                "rates": [],
                "note": (
                    f"The API returned no rate data for {state_upper} in FY{year}."
                    + _no_rates_hint(year)
                ),
                "source": source,
            }
        std_rows = [p for p in parsed if p["is_standard_rate"]]
        if std_rows:
            standard = {"lodging": std_rows[0]["lodging_max"], "mie": std_rows[0]["meals"]}
    nsa_only = [p for p in parsed if not p["is_standard_rate"]]

    out = {
        "state": state_upper,
        "fiscal_year": year,
        "nsa_count": len(nsa_only),
        "rates": [
            {
                "city": r["city"],
                "county": r["county"],
                "lodging_max": r["lodging_max"],
                "lodging_min": r["lodging_min"],
                "mie": r["meals"],
                "max_daily": r["lodging_max"] + r["meals"],
                "seasonal": r["has_seasonal_variation"],
                # Season months, so "Virginia Beach in July" needs no second call.
                **({"lodging_by_month": r["lodging_by_month"]} if r["has_seasonal_variation"] else {}),
            }
            for r in nsa_only
        ],
        "source": source,
    }
    if standard:
        out["standard_rate"] = standard
    return out


@mcp.tool(annotations={"title": "Get M&IE Breakdown", **_OPEN_WORLD})
async def get_mie_breakdown(fiscal_year: int | None = None) -> dict[str, Any]:
    """Get the M&IE (meals and incidental expenses) tier breakdown table.

    Returns all M&IE tiers with breakfast, lunch, dinner, incidental, and
    first/last day (75%) amounts, for showing the meal component of a
    per diem estimate. Bundled fiscal years come from GSA's published
    M&IE breakdown with no API call.

    M&IE does NOT vary seasonally (unlike lodging). The tier is set per
    location and applies year-round.
    """
    year = _validate_fiscal_year(fiscal_year, field="fiscal_year")
    snap = snapshot.load_year(year)
    if snap is not None:
        out = {
            "fiscal_year": year,
            "tiers": [
                {
                    "total": t["total"],
                    "breakfast": t["breakfast"],
                    "lunch": t["lunch"],
                    "dinner": t["dinner"],
                    "incidental": t["incidental"],
                    "first_last_day_75pct": t["first_last_day"],
                }
                for t in snap.mie_tiers
            ],
            "source": snap.source,
        }
        covers = snap.source.get("mie_file_covers") or ""
        first = re.match(r"FY(\d{4})\b", covers)
        if first and int(first.group(1)) != year:
            out["mie_note"] = (
                f"GSA names its M&IE breakdown file for FY{first.group(1)}, the first fiscal "
                f"year it applies to; GSA lists it for {covers}, which includes FY{year}."
            )
        return out

    path = f"conus/mie/{year}"
    data = await _get(path)
    if isinstance(data, list):
        tiers_raw = data
    else:
        data_d = _safe_dict(data)
        tiers_raw = data_d.get("mieData")
        if tiers_raw is None:
            tiers_raw = data_d.get("rates")
    tiers_raw = _as_list(tiers_raw)

    out: list[dict[str, Any]] = []
    for t in tiers_raw:
        t = _safe_dict(t)
        total = _safe_number(t.get("total"))
        if total <= 0:
            continue
        raw_fl = _safe_number(t.get("FirstLastDay"))
        first_last = raw_fl if raw_fl > 0 else round(total * 0.75, 2)
        out.append({
            "total": total,
            "breakfast": _safe_number(t.get("breakfast")),
            "lunch": _safe_number(t.get("lunch")),
            "dinner": _safe_number(t.get("dinner")),
            "incidental": _safe_number(t.get("incidental")),
            "first_last_day_75pct": first_last,
        })

    result: dict[str, Any] = {"fiscal_year": year, "tiers": out, "source": _api_source(path)}
    if not out:
        result["note"] = f"The API returned no M&IE breakdown data for FY{year}." + _no_rates_hint(year)
    return result


# ---------------------------------------------------------------------------
# Workflow tools
# ---------------------------------------------------------------------------

_MONTH_NUMBER = {m: i for i, m in enumerate(_MONTH_SHORTS, 1)}


def _fiscal_year_for_month(month: str, today: _date | None = None) -> int:
    """FY of the next occurrence of a month (this month counts as next)."""
    today = today or _date.today()
    n = _MONTH_NUMBER[month]
    cal_year = today.year if n >= today.month else today.year + 1
    return cal_year + 1 if n >= 10 else cal_year


@mcp.tool(annotations={"title": "Estimate Travel Cost", **_OPEN_WORLD})
async def estimate_travel_cost(
    city: str,
    state: str,
    num_nights: int,
    travel_month: str | None = None,
    fiscal_year: int | None = None,
    county: str | None = None,
) -> dict[str, Any]:
    """Estimate total per diem cost for a trip.

    Calculates lodging + M&IE for the specified number of nights.
    First and last travel days use 75% M&IE per 41 CFR 301-11.20.

    travel_month: 3-letter abbreviation (Jan, Feb, ..., Dec). Every night is
    priced at that month's rate; for a trip that crosses into another month
    or fiscal year, add only each month's lodging_total at the applicable
    fiscal year rate. Calculate M&IE once across the actual trip days,
    using 75% only on the actual departure and return days. Do not add
    separate monthly mie_total or grand_total values: each estimate
    assumes a new trip.
    If omitted, uses the max monthly lodging rate (conservative estimate
    for IGCE).
    fiscal_year: if omitted, the FY of the next occurrence of travel_month
    (or the current FY when no month is given). Pass it for a trip that
    already happened.
    county: optional; selects the rate area when the city spans more than
    one (see lookup_city_perdiem).

    No estimate is produced when the city is ambiguous or unresolved; the
    candidate rate areas are returned instead.

    Does NOT include airfare or ground transportation.

    Formula:
    - Lodging = nightly_rate * num_nights
    - M&IE = full_day_rate * (travel_days - 2) + first/last_day_rate * 2
    - Travel days = num_nights + 1

    num_nights bounded 1-365.
    """
    city_clean = _validate_city(city, field="city")
    state_upper = _validate_state(state, field="state")
    num_nights = _clamp(int(num_nights), field="num_nights", lo=1, hi=365)
    travel_month = _validate_travel_month(travel_month, field="travel_month")
    if fiscal_year is None and travel_month:
        year = _validate_fiscal_year(_fiscal_year_for_month(travel_month), field="fiscal_year")
        fy_basis = f"next {travel_month} (FY{year})"
    else:
        year = _validate_fiscal_year(fiscal_year, field="fiscal_year")
        fy_basis = "requested" if fiscal_year is not None else "current fiscal year"
    county_clean = _validate_county(county)
    query = {"city": city_clean, "state": state_upper, "fiscal_year": year}
    if county_clean:
        query["county"] = county_clean

    if state_upper in _OCONUS_STATES:
        return {"query": query, "oconus": True, "error": _OCONUS_NOTE}

    res, source = await _lookup_city(city_clean, state_upper, year, county_clean)
    if res["status"] == "no_data":
        out = {"query": query, "error": f"No rates found for {city_clean}, {state_upper} in FY{year}."
               + _no_rates_hint(year)}
        return out
    if res["status"] != "resolved":
        out = {
            "query": query,
            **_unresolved_payload(res, city_clean, state_upper),
            "error": f"No single per diem rate can be determined for {city_clean}, {state_upper}; "
                     f"no estimate was produced.",
            "source": source,
        }
        return out
    best = res["rate"]

    month_fallback_note: str | None = None
    if travel_month and travel_month in best["lodging_by_month"]:
        nightly = best["lodging_by_month"][travel_month]
        rate_month = travel_month
    else:
        nightly = best["lodging_max"]
        rate_month = "MAX"
        if travel_month:
            month_fallback_note = (
                f"No published lodging rate for {travel_month}; used the "
                f"max monthly rate instead."
            )

    daily_mie = best["meals"]
    # A $0 lodging or M&IE rate is missing data, not a real rate. Refuse to
    # produce a dollar estimate that silently prices a component at zero.
    if nightly <= 0 or daily_mie <= 0:
        return {
            "query": query,
            "matched_city": best["city"],
            "match_type": res["match_type"],
            "error": (
                f"Rate data for {best['city']!r} is incomplete "
                f"(nightly lodging={nightly}, M&IE={daily_mie}); refusing to "
                f"build an estimate that prices a component at $0. Try "
                f"lookup_state_rates or a different fiscal year."
                + _no_rates_hint(year)
            ),
        }

    lodging_total = nightly * num_nights
    travel_days = num_nights + 1
    first_last_mie = round(daily_mie * 0.75, 2)

    if travel_days <= 1:
        mie_total = first_last_mie
    elif travel_days == 2:
        mie_total = first_last_mie * 2
    else:
        mie_total = (daily_mie * (travel_days - 2)) + (first_last_mie * 2)

    out = {
        "destination": best["city"],
        "state": state_upper,
        "fiscal_year": year,
        "fiscal_year_basis": fy_basis,
        "status": "resolved",
        "match_type": res["match_type"],
        "match_note": _match_note(res["match_type"], city_clean, best, res.get("other_candidates")),
        "num_nights": num_nights,
        "travel_days": travel_days,
        "nightly_lodging": nightly,
        "lodging_total": lodging_total,
        "daily_mie": daily_mie,
        "first_last_day_mie": first_last_mie,
        "mie_total": round(mie_total, 2),
        "grand_total": round(lodging_total + mie_total, 2),
        "rate_month": rate_month,
        "source": source,
        "_note": "Per diem only (lodging + M&IE). Airfare and ground transport not included.",
    }
    if month_fallback_note:
        out["month_fallback_note"] = month_fallback_note
    if rate_month != "MAX" and num_nights > 1:
        out["rate_month_note"] = (
            f"All {num_nights} nights are priced at the FY{year} {rate_month} rate. "
            f"If the trip crosses into another month or fiscal year, add only each month's "
            f"lodging_total using the applicable fiscal year. Calculate M&IE once for the entire trip, "
            f"using the applicable daily rate and 75% only on the actual departure and return days. "
            f"Do not add the separate estimates' mie_total or grand_total: each assumes a new trip."
        )
    if travel_days >= 31:
        out["long_term_note"] = (
            "Long stay (31 or more travel days): an agency may prescribe a reduced "
            "per diem rate (41 CFR 301-11.22), and agency rules such as DoD's Joint "
            "Travel Regulations may reduce long-term TDY rates. This estimate uses "
            "GSA's full maximum rates."
        )
    if res.get("other_candidates"):
        out["other_candidates"] = res["other_candidates"]
    return out


_MAX_COMPARE_LOCATIONS = 25
_COMPARE_LOC_KEYS = frozenset({"city", "state", "county"})


@mcp.tool(annotations={"title": "Compare Locations", **_OPEN_WORLD})
async def compare_locations(
    locations: list[dict[str, str]],
    fiscal_year: int | None = None,
) -> dict[str, Any]:
    """Compare per diem rates across multiple locations.

    locations: list of {"city": "...", "state": "XX"} dicts (optionally
    with "county"), max 25 entries. Returns rates sorted by max daily
    total (highest first). Ambiguous or unresolved cities are listed with
    their status and candidate rate areas instead of a rate.

    Useful for travel IGCE development when comparing destination costs.
    """
    if not isinstance(locations, list) or not locations:
        raise UserInputError("locations must be a non-empty list of {city, state} dicts.")
    if len(locations) > _MAX_COMPARE_LOCATIONS:
        raise UserInputError(
            f"compare_locations accepts up to {_MAX_COMPARE_LOCATIONS} locations. "
            f"Got {len(locations)}. Batch your comparisons."
        )

    year = _validate_fiscal_year(fiscal_year, field="fiscal_year")
    results: list[dict[str, Any]] = []

    # Pre-validate everything first so we fail fast on bad input rather
    # than halfway through a set of network calls.
    prepared: list[tuple[str, str, str | None]] = []
    for i, loc in enumerate(locations):
        if not isinstance(loc, dict):
            raise UserInputError(
                f"locations[{i}] must be a dict with 'city' and 'state'. Got {type(loc).__name__}."
            )
        extra = sorted(k for k in loc if k not in _COMPARE_LOC_KEYS)
        if extra:
            raise UserInputError(
                f"locations[{i}] has unknown key(s): {', '.join(extra)}. Allowed keys: city, state, county."
            )
        try:
            city_clean = _validate_city(loc.get("city"), field=f"locations[{i}].city")
            state_upper = _validate_state(loc.get("state"), field=f"locations[{i}].state")
            county_clean = _validate_county(loc.get("county"), field=f"locations[{i}].county")
        except ValueError as e:
            results.append({
                "location": f"{loc.get('city','?')}, {loc.get('state','?')}",
                "error": str(e),
            })
            continue
        prepared.append((city_clean, state_upper, county_clean))

    for city_clean, state_upper, county_clean in prepared:
        # Label rows by the QUERY, not the matched entry: labeling Arlington
        # by its matched NSA produced nonsense like "District of Columbia, VA".
        label = f"{city_clean}, {state_upper}"
        if state_upper in _OCONUS_STATES:
            results.append({"location": label, "oconus": True, "error": _OCONUS_NOTE})
            continue
        try:
            res, source = await _lookup_city(city_clean, state_upper, year, county_clean)
            if res["status"] == "resolved":
                best = res["rate"]
                results.append({
                    "location": label,
                    "status": "resolved",
                    "matched_city": best["city"],
                    "match_type": res["match_type"],
                    "is_standard_rate": best["is_standard_rate"],
                    "lodging_max": best["lodging_max"],
                    "lodging_min": best["lodging_min"],
                    "mie": best["meals"],
                    "max_daily_total": best["lodging_max"] + best["meals"],
                    "seasonal": best["has_seasonal_variation"],
                    "source": source,
                })
            elif res["status"] == "no_data":
                results.append({
                    "location": label,
                    "error": "no rates found" + _no_rates_hint(year),
                    "source": source,
                })
            else:
                entry = {"location": label, **_unresolved_payload(res, city_clean, state_upper), "source": source}
                if "candidates" in entry:
                    entry["candidates"] = [
                        {"destination": c["destination"], "max_daily_total": c["max_daily_total"]}
                        for c in entry["candidates"]
                    ]
                results.append(entry)
        except (RuntimeError, ToolError) as e:
            results.append({
                "location": label,
                "error": str(e),
            })

    results.sort(key=lambda x: x.get("max_daily_total", 0), reverse=True)
    out: dict[str, Any] = {"fiscal_year": year, "locations": results}
    return out


# ---------------------------------------------------------------------------
# Strict parameter validation
# ---------------------------------------------------------------------------

def _forbid_extra_params_on_all_tools() -> None:
    """Set extra='forbid' on every registered tool's pydantic arg model.

    MCPServer's default is extra='ignore', which silently drops unknown
    parameter names. A typo like lookup_city_perdiem(state_code='VA')
    (real param is `state`) would succeed with the typo discarded and
    run without the intended filter. extra='forbid' raises "Extra inputs
    are not permitted" on typos before any HTTP call.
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
