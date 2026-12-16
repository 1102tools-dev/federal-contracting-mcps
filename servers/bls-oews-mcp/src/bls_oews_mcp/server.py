# SPDX-License-Identifier: MIT
# Copyright (c) James Jenrette / 1102tools
"""BLS OEWS MCP server.

Answers Bureau of Labor Statistics Occupational Employment and Wage
Statistics (OEWS) questions from the current OEWS release, bundled with the
package as a read-only SQLite database built from BLS's published flat files
(scripts/build_oews_db.py). No API key, no network calls, and no daily
query limit.

OEWS data lags about a year: the bundled release (data/manifest.json) is
the latest BLS has published. Do NOT query the current calendar year.
"""

from __future__ import annotations

import math
import re
from typing import Annotated, Any, Literal, Union

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BeforeValidator

from . import __version__, snapshot
from .constants import (
    COMMON_SOC_CODES,
    COUNT_DATATYPES,
    DATATYPE_LABELS,
    HOURLY_DATATYPES,
    IGCE_DATATYPES,
    MAX_SERIES,
    OEWS_CURRENT_YEAR,
    OEWS_RELEASE_NAME,
    RATIO_DATATYPES,
    RSE_DATATYPES,
    SERIES_ID_LENGTH,
    SPECIAL_VALUES,
    STATE_FIPS,
)

class UserInputError(ValueError, ToolError):
    """Expected user-input failure, visible with MCP 2.0 and 2.3 alike."""


mcp = MCPServer("bls-oews", version=__version__, log_level="WARNING")

# Every tool answers from the bundled database, so none reaches an outside
# system (openWorldHint False).
_LOCAL_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
_NO_DATA = {"raw": None, "formatted": "No data", "numeric": None, "suppressed": True}


# ---------------------------------------------------------------------------
# Validators and normalizers
# ---------------------------------------------------------------------------

# ASCII-only digit regex (Python's .isdigit() accepts Unicode digits like fullwidth)
_ASCII_DIGITS_RE = re.compile(r"^[0-9]+$")
_SOC_DASH_RE = re.compile(r"^[0-9]{2}-[0-9]+$")
_DATATYPE_RE = re.compile(r"^[0-9]{2}$")
_YEAR_RE = re.compile(r"^[0-9]{4}$")


def _reject_bool(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("Input should not be a boolean")
    return value


_NonBoolStrInt = Annotated[Union[str, int], BeforeValidator(_reject_bool)]
_NonBoolOptStrInt = Annotated[Union[str, int, None], BeforeValidator(_reject_bool)]
_NonBoolFloat = Annotated[float, BeforeValidator(_reject_bool)]

# OEWS data is available from 1997 onward (earliest published year), but only
# the current release is bundled. Historical OEWS tables are at
# bls.gov/oes/tables.htm.
OEWS_EARLIEST_YEAR = 1997
OEWS_LATEST_FUTURE_YEAR = int(OEWS_CURRENT_YEAR) + 1


def _as_list(value: Any) -> list[Any]:
    """Normalize XML-to-JSON single-item collapse. BLS (and any SOAP-backed API)
    sometimes returns a lone dict where a list is expected."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    return []


def _coerce_str_digits(value: Any, *, field: str, length: int | None = None) -> str:
    """Coerce a numeric-looking value (int or str) to an ASCII-digit string.

    Rejects Unicode digits (fullwidth, etc), whitespace, dashes. If length is
    given, enforces exact length after stripping."""
    if value is None:
        raise UserInputError(f"{field} cannot be None.")
    if isinstance(value, bool):
        raise UserInputError(f"{field} must be an integer or digit-string, not bool.")
    if isinstance(value, int):
        s = str(value)
    elif isinstance(value, str):
        s = value.strip()
    else:
        raise UserInputError(f"{field} must be an integer or string. Got {type(value).__name__}.")
    if not s:
        raise UserInputError(f"{field} cannot be empty.")
    if not _ASCII_DIGITS_RE.match(s):
        raise UserInputError(
            f"{field}={value!r} must contain only ASCII digits 0-9 "
            f"(no dashes, letters, whitespace, or Unicode digit characters)."
        )
    if length is not None and len(s) != length:
        raise UserInputError(
            f"{field}={value!r} must be exactly {length} digits. Got {len(s)}."
        )
    return s


def _validate_soc(value: Any, *, field: str = "occ_code") -> str:
    """Validate a SOC code. Accepts both '15-1252' (standard BLS format) and
    '151252' (API format); the dash is stripped before validation.

    Returns the un-dashed 6-digit form used in OEWS series IDs.
    """
    if value is None:
        raise UserInputError(f"{field} cannot be None.")
    if isinstance(value, bool):
        raise UserInputError(f"{field} must be an integer or digit-string, not bool.")
    if isinstance(value, int):
        s = str(value)
    elif isinstance(value, str):
        # Reject control chars before strip() eats them.
        if any(c in value for c in ("\x00", "\n", "\r", "\t")):
            raise UserInputError(
                f"{field}={value!r} contains control characters. "
                f"SOC codes are 6 digits with an optional single dash: '15-1252'."
            )
        # SOC codes are officially written as XX-XXXX. Accept a single dash
        # after the first 2 digits so users can paste "15-1252" directly from
        # BLS publications, while rejecting misplaced or repeated dashes.
        raw_s = value.strip()
        if not raw_s:
            raise UserInputError(f"{field} cannot be empty.")
        if "-" in raw_s:
            if not _SOC_DASH_RE.match(raw_s):
                raise UserInputError(
                    f"{field}={value!r} must be a SOC code like '15-1252' or '151252' "
                    f"(6 ASCII digits, optional single dash after the first 2). "
                    f"No letters, whitespace, or Unicode digits."
                )
            s = raw_s.replace("-", "")
        else:
            s = raw_s
    else:
        raise UserInputError(
            f"{field} must be an integer or string. Got {type(value).__name__}."
        )
    if not s:
        raise UserInputError(f"{field} cannot be empty.")
    if not _ASCII_DIGITS_RE.match(s):
        raise UserInputError(
            f"{field}={value!r} must be a SOC code like '15-1252' or '151252' "
            f"(6 ASCII digits, optional single dash after the first 2). "
            f"No letters, whitespace, or Unicode digits."
        )
    if len(s) != 6:
        raise UserInputError(
            f"{field}={value!r} must be exactly 6 digits (got {len(s)}). "
            f"SOC codes are 'XX-XXXX' format, e.g. '15-1252' (Software Developers)."
        )
    return s


def _validate_industry(value: Any, *, field: str = "industry") -> str:
    """Validate a 6-digit NAICS-like industry code."""
    return _coerce_str_digits(value, field=field, length=6)


def _validate_datatype(value: Any, *, field: str = "datatype") -> str:
    """Validate a 2-digit datatype code. Accepts int or str."""
    s = _coerce_str_digits(value, field=field, length=2)
    if s not in DATATYPE_LABELS:
        sample = ", ".join(sorted(DATATYPE_LABELS.keys()))
        raise UserInputError(
            f"{field}={value!r} is not a known OEWS datatype. Valid: {sample}."
        )
    return s


def _validate_year(value: Any, *, field: str = "year") -> str:
    """Validate a 4-digit year. Accepts int or str (stripped).

    Only the bundled OEWS release can be answered. Out-of-range years are
    rejected with a message pointing to the bulk-download alternative rather
    than returning empty rows that look like suppressed cells.
    """
    if value is None:
        return str(OEWS_CURRENT_YEAR)
    if isinstance(value, bool):
        raise UserInputError(f"{field} must be a year, not bool.")
    if isinstance(value, int):
        s = str(value)
    elif isinstance(value, str):
        s = value.strip()
    else:
        raise UserInputError(f"{field} must be an integer or year-string. Got {type(value).__name__}.")
    if not s:
        return str(OEWS_CURRENT_YEAR)
    if not _YEAR_RE.match(s):
        raise UserInputError(
            f"{field}={value!r} must be a 4-digit year (e.g. '2024' or 2024). "
            f"Decimals, whitespace, and leading zeros beyond 4 digits are rejected."
        )
    y = int(s)
    if y > int(OEWS_CURRENT_YEAR):
        raise UserInputError(
            f"{field}={y} is beyond the latest OEWS release ({OEWS_RELEASE_NAME}, "
            f"data year {OEWS_CURRENT_YEAR}). BLS publishes OEWS about a year in "
            f"arrears, so {y} estimates do not exist yet. "
            f"Omit the year or pass {OEWS_CURRENT_YEAR}."
        )
    if y < int(OEWS_CURRENT_YEAR):
        raise UserInputError(
            f"{field}={y} is before the current OEWS release. This server "
            f"answers from the current release only ({OEWS_RELEASE_NAME}, data "
            f"year {OEWS_CURRENT_YEAR}). For historical OEWS data, download "
            f"from bls.gov/oes/tables.htm. Omit the year argument to get "
            f"current data."
        )
    return s


def _normalize_whitespace_str(value: Any) -> str | None:
    """Strip and normalize an arbitrary str-like value, or return None."""
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        return s if s else None
    return str(value).strip() or None


# ---------------------------------------------------------------------------
# Bundled data
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "Check Bundled OEWS Data", **_LOCAL_ONLY})
def get_data_status() -> dict[str, Any]:
    """Report which OEWS release this server answers from and where it came from.

    Returns the bundled data year and release, the BLS source files with
    their SHA-256 and publication dates, the retrieval date, and row counts.
    No API key is used or needed.
    """
    meta = snapshot.manifest()
    return {
        "service": "BLS OEWS (bundled release)",
        "status": "bundled",
        "data_year": meta["data_year"],
        "release": meta["release"]["description"],
        "retrieved": meta["retrieved"],
        "counts": meta["counts"],
        "sources": {
            name: {"url": src["url"], "sha256": src["sha256"], "published": src.get("last_modified")}
            for name, src in sorted(meta["sources"].items())
        },
        "api_key_required": False,
        "next_release": (
            f"BLS publishes the next OEWS release (May {int(meta['data_year']) + 1} estimates) "
            f"in spring {int(meta['data_year']) + 2}."
        ),
        "update_note": (
            "BLS publishes OEWS wage data once a year, in the spring. "
            "This server checks weekly for a new release. "
            "You can check as often as you like, but lookups return the same numbers until BLS publishes the next one."
        ),
        "source": snapshot.source(),
    }


async def _query_series(
    series_ids: list[str],
    start_year: str | None = None,
) -> dict[str, Any]:
    """Look up OEWS series in the bundled release.

    Returns the same shape the BLS timeseries API uses ({"Results":
    {"series": [{"seriesID", "data": [{"year", "period", "periodName",
    "value", "footnotes"}]}]}}), with an empty data list for a series the
    release does not contain, so the tools parse one format.
    """
    if len(series_ids) > MAX_SERIES:
        raise UserInputError(
            f"Too many series ({len(series_ids)}). Max {MAX_SERIES} per request. "
            "Split into multiple calls."
        )
    year = start_year or OEWS_CURRENT_YEAR
    found = snapshot.lookup(series_ids) if year == OEWS_CURRENT_YEAR else {}
    series = []
    for sid in series_ids:
        hit = found.get(sid)
        data = []
        if hit is not None:
            value, notes = hit
            data.append({
                "year": OEWS_CURRENT_YEAR, "period": "A01", "periodName": "Annual",
                "value": value, "footnotes": notes,
            })
        series.append({"seriesID": sid, "data": data})
    return {"status": "REQUEST_SUCCEEDED", "Results": {"series": series}}


def _occupation_title(occ_code: str) -> str | None:
    return snapshot.occupation_name(occ_code) or COMMON_SOC_CODES.get(occ_code)


# ---------------------------------------------------------------------------
# Series ID helpers
# ---------------------------------------------------------------------------

def _build_series_id(
    prefix: str = "OEUN",
    area: str = "0000000",
    industry: str = "000000",
    occ_code: str = "000000",
    datatype: str = "04",
) -> str:
    """Build a 25-character OEWS series ID."""
    sid = f"{prefix}{area}{industry}{occ_code}{datatype}"
    if len(sid) != SERIES_ID_LENGTH:
        raise ValueError(
            f"Series ID must be {SERIES_ID_LENGTH} chars, got {len(sid)}: {sid}. "
            f"Components: prefix={prefix}({len(prefix)}), area={area}({len(area)}), "
            f"industry={industry}({len(industry)}), occ={occ_code}({len(occ_code)}), "
            f"datatype={datatype}({len(datatype)})"
        )
    return sid


def _normalize_area(area_input: Any) -> str:
    """Convert 2-digit FIPS, 5-digit MSA, or 7-digit full code to 7-char format.

    Requires ASCII digits only; rejects letters, unicode digits, whitespace.
    """
    if area_input is None:
        raise UserInputError("area_code cannot be None.")
    if isinstance(area_input, bool):
        raise UserInputError("area_code must be an integer or digit-string, not bool.")
    if isinstance(area_input, int):
        area = str(area_input)
    else:
        area = str(area_input).strip()
    if not area:
        raise UserInputError("area_code cannot be empty.")
    if not _ASCII_DIGITS_RE.match(area):
        raise UserInputError(
            f"area_code={area_input!r} must contain only ASCII digits 0-9. "
            f"Got characters other than digits."
        )
    if len(area) == 7:
        return area
    if len(area) == 5:
        return f"00{area}"
    if len(area) == 2:
        return f"{area}00000"
    if len(area) == 1:
        # Single-digit state FIPS (CA=6, AK=2, etc.) — auto-pad.
        return f"0{area}00000"
    raise UserInputError(
        f"Unrecognized area code '{area}' (length {len(area)}). "
        "Expected: 1-2 digit state FIPS (e.g., '6' for CA, '51' for VA), "
        "5-digit MSA (e.g., '47900'), or 7-digit full code (e.g., '0047900')."
    )


def _check_area_for_scope(scope: str, area: str, *, field: str = "area_code") -> None:
    """Catch scope/area mismatches before they return a silent empty result.

    A 2-digit state FIPS normalizes to 'NN00000', which under scope='metro'
    builds a syntactically valid OEUM series that cannot exist; a 5-digit MSA
    under scope='state' is the same trap in reverse. Bogus state FIPS codes
    are rejected against the full OEWS state/territory set.
    """
    if scope == "state":
        if not area.endswith("00000"):
            raise UserInputError(
                f"{field}={area!r} does not look like a state FIPS code. "
                f"scope='state' takes a 2-digit FIPS (e.g. '51' for VA). "
                f"For MSA codes use scope='metro'."
            )
        fips = area[:2]
        if fips not in STATE_FIPS:
            raise UserInputError(
                f"{field} FIPS {fips!r} is not a state/territory OEWS "
                f"publishes. Valid FIPS: {', '.join(sorted(STATE_FIPS))}."
            )
    elif scope == "metro":
        if area == "0000000":
            raise UserInputError(
                f"{field}={area!r} is the national area code, not an MSA code. "
                f"scope='metro' takes a 5-digit MSA (e.g. '47900' "
                f"for the DC metro). For national estimates use scope='national'."
            )
        if area.endswith("00000"):
            raise UserInputError(
                f"{field}={area!r} looks like a 2-digit state FIPS, not an "
                f"MSA code. scope='metro' takes a 5-digit MSA (e.g. '47900' "
                f"for the DC metro). For states use scope='state'."
            )


def _parse_value(value: Any, datatype: str, footnotes: list[str] | None = None) -> dict[str, Any]:
    """Parse a BLS data value, handling special codes and unusual types."""
    # Normalize: str-coerce non-strings, strip whitespace (BLS sometimes pads)
    if value is None:
        return {"raw": None, "formatted": "No data", "numeric": None, "suppressed": True}
    raw = value
    if isinstance(value, str):
        stripped = value.strip()
    else:
        stripped = str(value).strip()

    if stripped in SPECIAL_VALUES or stripped == "":
        # BLS attaches a footnote explaining WHY the cell is unpublished
        # (annual-only occupation, sample too small, etc). Don't editorialize:
        # wage top-coding ended, so "-" no longer implies a cap.
        msg = f"[Not published] {' '.join(footnotes)}" if footnotes else f"[Suppressed: {stripped or '(empty)'}]"
        return {"raw": raw, "formatted": msg, "numeric": None, "suppressed": True}

    try:
        parsed = float(stripped)
        if not math.isfinite(parsed):
            return {"raw": raw, "formatted": f"[Unparseable: {stripped}]", "numeric": None, "suppressed": False}
        if datatype in COUNT_DATATYPES:
            n = int(parsed)
            return {"raw": raw, "formatted": f"{n:,}", "numeric": n, "suppressed": False}
        elif datatype in RSE_DATATYPES:
            return {"raw": raw, "formatted": f"{parsed:,.1f}%", "numeric": parsed, "suppressed": False}
        elif datatype in RATIO_DATATYPES:
            # BLS publishes employment per 1,000 jobs (16) to 3 decimals and
            # the location quotient (17) to 2.
            places = 3 if datatype == "16" else 2
            return {"raw": raw, "formatted": f"{parsed:,.{places}f}", "numeric": parsed, "suppressed": False}
        elif datatype in HOURLY_DATATYPES:
            return {"raw": raw, "formatted": f"${parsed:,.2f}/hr", "numeric": parsed, "suppressed": False}
        else:
            n = int(parsed)
            return {"raw": raw, "formatted": f"${n:,}", "numeric": n, "suppressed": False}
    except (ValueError, TypeError, OverflowError):
        return {"raw": raw, "formatted": f"[Unparseable: {stripped}]", "numeric": None, "suppressed": False}


def _extract_first_data_entry(series_item: Any) -> dict[str, Any] | None:
    """Safely pull the first data entry from a series response, tolerating
    XML-to-JSON collapse, None entries, and missing keys. Returns None if no
    valid entry exists.
    """
    if not isinstance(series_item, dict):
        return None
    data = _as_list(series_item.get("data"))
    for entry in data:
        if isinstance(entry, dict):
            return entry
    return None


def _unpublished_reason(values: list[dict[str, Any]], datatypes: list[str]) -> str | None:
    """Explain existing unpublished cells using their BLS notes, not guesses."""
    cells = [value for value in values if value.get("raw") is not None]
    if not cells:
        return None
    notes = list(dict.fromkeys(
        value["formatted"] for value in cells
        if value.get("formatted", "").startswith("[Not published]")
    ))
    reason = "BLS includes requested cells but does not publish numeric values for these measures."
    if notes:
        reason += " " + " ".join(notes)
    if any("do not generally work year-round" in note for note in notes):
        if all(dt in HOURLY_DATATYPES for dt in datatypes):
            reason += " Try an annual wage measure, such as datatype '04'."
        elif all(dt in {"04", "11", "12", "13", "14", "15"} for dt in datatypes):
            reason += " Try an hourly wage measure, such as datatype '03'."
    return reason


def _safe_footnotes(entry: dict[str, Any]) -> list[str]:
    """Extract footnote text strings, tolerating dict/str/None footnotes fields."""
    raw = entry.get("footnotes")
    if raw is None:
        return []
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    items = _as_list(raw)
    out: list[str] = []
    for f in items:
        if isinstance(f, dict):
            text = f.get("text")
            if text:
                out.append(text)
        elif isinstance(f, str) and f.strip():
            out.append(f)
    return out


def _series_id_from(series_item: Any, fallback: str = "") -> str:
    """Extract seriesID from a series response item, tolerating int/missing."""
    if not isinstance(series_item, dict):
        return fallback
    sid = series_item.get("seriesID")
    if sid is None:
        return fallback
    return str(sid)


# ---------------------------------------------------------------------------
# Core tools
# ---------------------------------------------------------------------------

@mcp.tool(annotations={"title": "Get Wage Data", **_LOCAL_ONLY})
async def get_wage_data(
    occ_code: _NonBoolStrInt,
    scope: Literal["national", "state", "metro"] = "national",
    area_code: _NonBoolOptStrInt = None,
    industry: _NonBoolStrInt = "000000",
    datatypes: list[str] | None = None,
    year: _NonBoolOptStrInt = None,
) -> dict[str, Any]:
    """Get wage data for an occupation by SOC code.

    This is the primary tool for querying BLS OEWS wage statistics.

    occ_code: 6-digit SOC code without dash (e.g., '151252' for Software
    Developers, '131082' for Project Management Specialists). See
    list_common_soc_codes() for common mappings.

    scope + area_code:
    - 'national': no area_code needed (all US)
    - 'state': area_code = 2-digit state FIPS (e.g., '51' for VA, '11' for DC)
    - 'metro': area_code = 5-digit MSA code (e.g., '47900' for DC metro,
      '42660' for Seattle). See list_common_metros() for codes.

    industry: 6-digit industry code for national-only breakdowns.
    '000000' = all industries (default). Common:
    '541000' (Professional, Scientific, and Technical Services),
    '541500' (Computer Systems Design and Related Services),
    '999100' (Federal Executive Branch (OEWS Designation)).
    Industry breakdowns only work with scope='national'. Federal IT staff mostly fall under 15-1299 (Computer Occupations, All
    Other), so 999100 with 15-1252 rests on few employees.

    datatypes: list of 2-digit codes. Default uses IGCE set:
    - '04' = Annual Mean Wage
    - '13' = Annual Median
    - '11' = Annual 10th Percentile
    - '15' = Annual 90th Percentile
    Hourly percentiles: '03' (Mean), '06' (10th), '07' (25th), '08'
    (Median), '09' (75th), '10' (90th). Annual percentiles: '11' (10th),
    '12' (25th), '13' (Median), '14' (75th), '15' (90th). Other: '01'
    (Employment); '16' (Employment per 1,000 Jobs) and '17' (Location
    Quotient) exist at state/metro scope only.

    '02' (Employment RSE) and '05' (Mean Wage RSE) are relative standard
    errors in percent, a measure of each estimate's reliability.

    Data year defaults to the OEWS release bundled with this server
    (get_data_status reports it). Do NOT pass the current calendar year:
    OEWS publishes about a year in arrears. Other years are rejected.

    Special values ('-', '*', '#') mean BLS did not publish the cell; the
    attached footnote says why (annual-only occupation, sample too small).
    """
    occ_code = _validate_soc(occ_code)
    industry = _validate_industry(industry)
    year = _validate_year(year)

    if datatypes is None:
        datatypes = list(IGCE_DATATYPES)
    if not datatypes:
        raise UserInputError(
            "datatypes cannot be empty. Pass None for defaults or specify at least one code."
        )
    validated_datatypes = [_validate_datatype(dt, field="datatypes[i]") for dt in datatypes]
    # Dedup while preserving order
    seen: set[str] = set()
    validated_datatypes = [x for x in validated_datatypes if not (x in seen or seen.add(x))]
    if scope == "national" and any(dt in RATIO_DATATYPES for dt in validated_datatypes):
        raise UserInputError("Datatypes 16 and 17 are available only at state/metro scope; BLS does not publish national ratios.")

    prefix_map = {"national": "OEUN", "state": "OEUS", "metro": "OEUM"}
    prefix = prefix_map[scope]

    if scope == "national":
        if area_code is not None:
            # area_code is ignored at national scope; keep quiet but flag in response
            pass
        area = "0000000"
    else:
        if area_code is None or (isinstance(area_code, str) and not area_code.strip()):
            raise UserInputError(f"area_code is required for scope='{scope}'.")
        area = _normalize_area(area_code)
        _check_area_for_scope(scope, area)

    if industry != "000000" and scope != "national":
        raise UserInputError(
            "Industry-specific estimates are only available at the national level "
            "(scope='national'). Cannot combine state/metro scope with industry filter."
        )

    series_ids = [_build_series_id(prefix, area, industry, occ_code, dt) for dt in validated_datatypes]
    data = await _query_series(series_ids, start_year=year)

    results: dict[str, Any] = {}
    data_year: str | None = None
    data_period: str | None = None
    series_list = _as_list(data.get("Results", {}).get("series"))
    for series in series_list:
        if not isinstance(series, dict):
            continue
        sid = _series_id_from(series)
        dt = sid[-2:] if sid else ""
        label = DATATYPE_LABELS.get(dt, dt or "unknown")
        entry = _extract_first_data_entry(series)
        if entry:
            footnotes = _safe_footnotes(entry)
            results[label] = _parse_value(entry.get("value"), dt, footnotes)
            year_val = entry.get("year")
            period_val = entry.get("periodName")
            if year_val is not None:
                data_year = str(year_val)
            if period_val is not None:
                data_period = str(period_val)
        else:
            results[label] = {"raw": None, "formatted": "No data", "numeric": None, "suppressed": True}

    # Seed any requested datatype BLS omitted from the response entirely so
    # callers see an explicit "No data" instead of a silently absent key.
    for dt in validated_datatypes:
        label = DATATYPE_LABELS.get(dt, dt)
        if label not in results:
            results[label] = {"raw": None, "formatted": "No data", "numeric": None, "suppressed": True}

    response: dict[str, Any] = {
        "occ_code": occ_code,
        "occ_title": _occupation_title(occ_code),
        "scope": scope,
        "area_code": area_code if scope != "national" else None,
        "area_name": snapshot.area_name(area),
        "industry": industry,
        "data_year": data_year,
        "period": data_period,
        "wages": results,
    }

    # Flag no-data / all-suppressed cases so callers don't interpret
    # "suppressed: true" as "BLS suppressed this for privacy." Most of the
    # time the real cause is an unknown SOC, nonexistent area/industry code,
    # or a SOC that isn't surveyed in that area.
    wage_values = [
        v for v in results.values()
        if isinstance(v, dict) and v.get("numeric") is not None
    ]
    if not wage_values:
        response["no_data"] = True
        if snapshot.occupation_name(occ_code) is None:
            cause = (
                f"occ_code={occ_code} is not an occupation in the "
                f"{OEWS_RELEASE_NAME} OEWS release; the SOC code may not exist "
                f"or may have been retired. Verify it at bls.gov/soc."
            )
        elif snapshot.area_name(area) is None:
            cause = f"area_code={area_code!r} is not an OEWS area in the {OEWS_RELEASE_NAME} release."
        else:
            cause = _unpublished_reason(list(results.values()), validated_datatypes) or (
                f"BLS publishes no estimate for this occupation at this "
                f"area/industry level (or every requested cell is unreleased)."
            )
        response["no_data_reason"] = (
            f"No wage values for occ_code={occ_code} scope={scope} "
            f"area_code={area_code!r} industry={industry}. {cause}"
        )

    if scope == "national" and area_code is not None:
        response["_note"] = (
            f"area_code={area_code!r} was ignored because scope='national'. "
            "Use scope='state' or scope='metro' for geographic breakdowns."
        )
    response["source"] = snapshot.source()
    return response


@mcp.tool(annotations={"title": "Compare Metros", **_LOCAL_ONLY})
async def compare_metros(
    occ_code: _NonBoolStrInt,
    metro_codes: list[_NonBoolStrInt],
    datatype: _NonBoolStrInt = "04",
    year: _NonBoolOptStrInt = None,
) -> dict[str, Any]:
    """Compare wages for one occupation across multiple metro areas.

    Pass a list of 5-digit MSA codes (e.g., ['47900', '42660', '12580']
    for DC, Seattle, Baltimore). Returns the specified wage measure for
    each metro. Use list_common_metros() to find codes.

    datatype: '04' (Annual Mean, default), '13' (Median), '03' (Hourly Mean).

    Up to 50 metros per call.
    """
    occ_code = _validate_soc(occ_code)
    datatype = _validate_datatype(datatype)
    year = _validate_year(year)
    if not metro_codes:
        raise UserInputError("metro_codes list cannot be empty.")

    # Dedup on the NORMALIZED form: '47900' and '0047900' are the same metro
    # and must collapse to one series (first spelling wins the label).
    series_ids: list[str] = []
    metro_labels: dict[str, str] = {}
    collapsed: list[str] = []
    for code in metro_codes:
        raw_label = str(code).strip()
        area = _normalize_area(code)
        # Reject state-FIPS-sized inputs in a metros-only context: after
        # normalization a 2-digit state FIPS becomes 'NN00000' which is a
        # valid-looking 7-digit series component, but it means the national
        # state record, not a metro. That silently produces zero-result
        # series. Enforce that metro_codes look like metros.
        if area == "0000000":
            raise UserInputError(
                f"metro_codes[{code!r}] is the national area code, not an MSA code. "
                f"compare_metros requires MSA codes (5 or 7 digits)."
            )
        if area.endswith("00000"):
            raise UserInputError(
                f"metro_codes[{code!r}] looks like a 2-digit state FIPS. "
                f"compare_metros requires MSA codes (5 or 7 digits). "
                f"For states, use compare_occupations with scope='state' instead."
            )
        sid = _build_series_id("OEUM", area, "000000", occ_code, datatype)
        if sid in metro_labels:
            collapsed.append(raw_label)
            continue
        series_ids.append(sid)
        metro_labels[sid] = raw_label

    data = await _query_series(series_ids, start_year=year)

    occ_exists = snapshot.occupation_name(occ_code) is not None
    metro_names = {
        label: snapshot.area_name(sid[4:11]) for sid, label in metro_labels.items()
    }
    metros: dict[str, Any] = {}
    any_found = False
    series_list = _as_list(data.get("Results", {}).get("series"))
    for series in series_list:
        if not isinstance(series, dict):
            continue
        sid = _series_id_from(series)
        code = metro_labels.get(sid, sid or "unknown")
        entry = _extract_first_data_entry(series)
        if entry:
            any_found = True
            metros[code] = _parse_value(entry.get("value"), datatype, _safe_footnotes(entry))
        else:
            area_exists = metro_names.get(code) is not None
            metros[code] = {
                "raw": None, "formatted": "No data", "numeric": None,
                "suppressed": occ_exists and area_exists,
            }

    # Seed requested metros missing from the response entirely.
    for sid, code in metro_labels.items():
        if code not in metros:
            area_exists = metro_names.get(code) is not None
            metros[code] = {
                "raw": None, "formatted": "No data", "numeric": None,
                "suppressed": occ_exists and area_exists,
            }

    response: dict[str, Any] = {
        "occ_code": occ_code,
        "occ_title": _occupation_title(occ_code),
        "datatype": DATATYPE_LABELS.get(datatype, datatype),
        "data_year": OEWS_CURRENT_YEAR if any_found else None,
        "metros": metros,
        "metro_names": metro_names,
    }
    # Flag the all-no-data case: every metro returned empty.
    metros_with_values = [
        v for v in metros.values()
        if isinstance(v, dict) and v.get("numeric") is not None
    ]
    unknown_metros = [label for label, name in metro_names.items() if name is None]
    if metros and not metros_with_values:
        response["no_data"] = True
        if not occ_exists:
            cause = (
                f"occ_code={occ_code} is not an occupation in the "
                f"{OEWS_RELEASE_NAME} OEWS release; the SOC code may not exist "
                f"or may have been retired. Verify it at bls.gov/soc."
            )
        elif len(unknown_metros) == len(metros):
            cause = (
                f"None of the requested metro codes ({', '.join(unknown_metros)}) "
                f"are OEWS areas in the {OEWS_RELEASE_NAME} release."
            )
        else:
            cause = _unpublished_reason(list(metros.values()), [datatype]) or (
                f"BLS publishes no estimate for occ_code={occ_code} in the requested metros."
            )
        response["no_data_reason"] = cause
    notes: list[str] = []
    if collapsed:
        notes.append(
            f"Inputs {collapsed} normalized to the same series as another "
            f"input and were collapsed (first spelling wins)."
        )
    if unknown_metros and metros_with_values:
        notes.append(
            f"Unrecognized OEWS metro code(s) not in the {OEWS_RELEASE_NAME} release: "
            f"{', '.join(unknown_metros)}."
        )
    if notes:
        response["_note"] = " ".join(notes)
    response["source"] = snapshot.source()
    return response


@mcp.tool(annotations={"title": "Compare Occupations", **_LOCAL_ONLY})
async def compare_occupations(
    occ_codes: list[_NonBoolStrInt],
    scope: Literal["national", "state", "metro"] = "national",
    area_code: _NonBoolOptStrInt = None,
    datatype: _NonBoolStrInt = "04",
    year: _NonBoolOptStrInt = None,
) -> dict[str, Any]:
    """Compare wages across multiple occupations in one location.

    Pass a list of 6-digit SOC codes. Returns the specified wage measure
    for each occupation. Use list_common_soc_codes() to find codes.

    Up to 50 occupations per call.
    """
    if not occ_codes:
        raise UserInputError("occ_codes list cannot be empty.")

    datatype = _validate_datatype(datatype)
    year = _validate_year(year)
    if scope == "national" and datatype in RATIO_DATATYPES:
        raise UserInputError("Datatypes 16 and 17 are available only at state/metro scope; BLS does not publish national ratios.")

    prefix_map = {"national": "OEUN", "state": "OEUS", "metro": "OEUM"}
    prefix = prefix_map[scope]

    if scope == "national":
        area = "0000000"
    else:
        if area_code is None or (isinstance(area_code, str) and not area_code.strip()):
            raise UserInputError(f"area_code required for scope='{scope}'.")
        area = _normalize_area(area_code)
        _check_area_for_scope(scope, area)

    # Dedup on the NORMALIZED SOC: '15-1252' and '151252' are the same
    # occupation and must collapse to one series (first spelling wins).
    series_ids: list[str] = []
    occ_labels: dict[str, str] = {}
    collapsed: list[str] = []
    for code in occ_codes:
        raw_label = str(code).strip()
        validated = _validate_soc(code)
        sid = _build_series_id(prefix, area, "000000", validated, datatype)
        if sid in occ_labels:
            collapsed.append(raw_label)
            continue
        series_ids.append(sid)
        occ_labels[sid] = validated

    data = await _query_series(series_ids, start_year=year)

    area_name = snapshot.area_name(area)
    area_exists = area_name is not None
    unknown_occs = [
        code for code in occ_labels.values()
        if snapshot.occupation_name(code) is None
    ]
    occupations: dict[str, Any] = {}
    any_found = False
    series_list = _as_list(data.get("Results", {}).get("series"))
    for series in series_list:
        if not isinstance(series, dict):
            continue
        sid = _series_id_from(series)
        code = occ_labels.get(sid, sid or "unknown")
        label = _occupation_title(code) or code
        entry = _extract_first_data_entry(series)
        if entry:
            any_found = True
            occupations[f"{code} ({label})"] = _parse_value(
                entry.get("value"), datatype, _safe_footnotes(entry)
            )
        else:
            occ_exists = snapshot.occupation_name(code) is not None
            occupations[f"{code} ({label})"] = {
                "raw": None, "formatted": "No data", "numeric": None,
                "suppressed": occ_exists and area_exists,
            }

    # Seed requested occupations missing from the response entirely.
    for sid, code in occ_labels.items():
        label = _occupation_title(code) or code
        key = f"{code} ({label})"
        if key not in occupations:
            occ_exists = snapshot.occupation_name(code) is not None
            occupations[key] = {
                "raw": None, "formatted": "No data", "numeric": None,
                "suppressed": occ_exists and area_exists,
            }

    response: dict[str, Any] = {
        "scope": scope,
        "area_code": area_code if scope != "national" else None,
        "area_name": area_name,
        "datatype": DATATYPE_LABELS.get(datatype, datatype),
        "data_year": OEWS_CURRENT_YEAR if any_found else None,
        "occupations": occupations,
    }
    # Flag the all-no-data case, mirroring compare_metros: without this,
    # nonexistent SOCs are indistinguishable from privacy suppressions.
    occ_with_values = [
        v for v in occupations.values()
        if isinstance(v, dict) and v.get("numeric") is not None
    ]
    if not occ_with_values:
        response["no_data"] = True
        if not area_exists:
            cause = f"area_code={area_code!r} is not an OEWS area in the {OEWS_RELEASE_NAME} release."
        elif len(unknown_occs) == len(occ_labels):
            cause = (
                f"None of the requested SOC codes ({', '.join(unknown_occs)}) "
                f"are occupations in the {OEWS_RELEASE_NAME} OEWS release. Verify at bls.gov/soc."
            )
        else:
            cause = _unpublished_reason(list(occupations.values()), [datatype]) or (
                f"No BLS data for any requested occupation at scope={scope} "
                f"area_code={area_code!r}. BLS publishes no estimate for these "
                f"occupations at this geographic level."
            )
        response["no_data_reason"] = cause
    notes: list[str] = []
    if scope == "national" and area_code is not None:
        notes.append(
            f"area_code={area_code!r} was ignored because scope='national'. "
            "Use scope='state' or scope='metro' for geographic breakdowns."
        )
    if collapsed:
        notes.append(
            f"Inputs {collapsed} normalized to the same series as another "
            f"input and were collapsed (first spelling wins)."
        )
    if unknown_occs and occ_with_values:
        notes.append(
            f"Unrecognized SOC code(s) not in the {OEWS_RELEASE_NAME} release: "
            f"{', '.join(unknown_occs)}."
        )
    if notes:
        response["_note"] = " ".join(notes)
    response["source"] = snapshot.source()
    return response


# IGCE benchmarks: each annual figure with BLS's matching hourly figure, and
# the datatypes the IGCE requests for them.
_IGCE_BENCHMARKS = [
    ("Annual Mean Wage", "Hourly Mean Wage"),
    ("Annual 10th Percentile", "Hourly 10th Percentile"),
    ("Annual 25th Percentile", "Hourly 25th Percentile"),
    ("Annual Median", "Hourly Median"),
    ("Annual 75th Percentile", "Hourly 75th Percentile"),
    ("Annual 90th Percentile", "Hourly 90th Percentile"),
]
_IGCE_REQUEST = ["01", "02", "03", "04", "05", "06", "07", "08", "09", "10", "11", "12", "13", "14", "15"]
# Relative standard error (percent) above which the IGCE flags a thin estimate.
_RSE_WARNING = 10.0


@mcp.tool(annotations={"title": "IGCE Wage Benchmark", **_LOCAL_ONLY})
async def igce_wage_benchmark(
    occ_code: _NonBoolStrInt,
    scope: Literal["national", "state", "metro"] = "national",
    area_code: _NonBoolOptStrInt = None,
    burden_low: _NonBoolFloat = 1.8,
    burden_high: _NonBoolFloat = 2.2,
    year: _NonBoolOptStrInt = None,
) -> dict[str, Any]:
    """Get wage benchmarks formatted for IGCE development.

    Returns annual and hourly wages at the mean and the 10th, 25th, median,
    75th, and 90th percentiles (25th/75th are the usual junior/senior
    anchors), plus estimated burdened hourly rates using the specified
    burden multiplier range. Hourly figures are BLS's published hourly
    wages (annual / 2080 only where BLS publishes no hourly wage). Also
    returns the cell's employment and relative standard errors
    (reliability) and flags thin estimates.

    Wages are point-in-time estimates for the OEWS reference month
    (wage_period in the response), not current rates: escalate them to the
    period of performance before pricing.

    BLS wages are BASE wages (no fringe, overhead, G&A, or profit).
    Multiply by a burden factor to estimate fully-loaded rates:
    - 1.5x-1.7x: lean contractor
    - 1.8x-2.2x: mid-range professional services (default)
    - 2.0x-2.5x: large contractor with clearance overhead
    - 2.5x-3.0x: high-overhead (SCIF, deployed)

    The burdened range should roughly align with GSA CALC+ ceiling rates
    for comparable labor categories. If CALC+ >> burdened BLS, the role
    may require specialized skills or clearance overhead. Document the gap.

    Burden multipliers must be positive and burden_low <= burden_high.
    Reasonable range: 1.3 (lean) to 4.0 (high-overhead/clearance).
    """
    if (
        isinstance(burden_low, bool)
        or isinstance(burden_high, bool)
        or not isinstance(burden_low, (int, float))
        or not isinstance(burden_high, (int, float))
    ):
        raise UserInputError("burden_low and burden_high must be numeric.")
    if not math.isfinite(burden_low) or not math.isfinite(burden_high):
        raise UserInputError(
            f"Burden multipliers must be finite numbers. Got low={burden_low}, high={burden_high}."
        )
    if burden_low <= 0 or burden_high <= 0:
        raise UserInputError(
            f"Burden multipliers must be positive. Got low={burden_low}, high={burden_high}."
        )
    if burden_low > burden_high:
        raise UserInputError(
            f"burden_low ({burden_low}) must be <= burden_high ({burden_high})."
        )
    if burden_high > 10.0:
        raise UserInputError(
            f"burden_high={burden_high} is implausibly large. "
            f"Reasonable max ~4.0x for high-overhead (SCIF/deployed) work."
        )

    # Each annual benchmark rides with BLS's published hourly wage (BLS
    # computes annual as hourly x 2080, so hourly is the primary figure).
    # "03" also detects annual-only occupations: BLS suppresses the hourly
    # mean for jobs that do not work a standard year-round schedule (pilots,
    # teachers), and a 2080-hour derived rate misstates their cost.
    wage_data = await get_wage_data(
        occ_code=occ_code, scope=scope, area_code=area_code,
        datatypes=_IGCE_REQUEST, year=year,
    )

    wages = wage_data.get("wages", {})
    hourly_mean = wages.get("Hourly Mean Wage", {})
    annual_mean = wages.get("Annual Mean Wage", {})
    annual_only = (
        isinstance(hourly_mean, dict) and hourly_mean.get("numeric") is None
        and isinstance(annual_mean, dict) and annual_mean.get("numeric") is not None
    )
    benchmarks: dict[str, Any] = {}

    for label, hourly_label in _IGCE_BENCHMARKS:
        entry = wages.get(label, {})
        annual = entry.get("numeric")
        if annual and not entry.get("suppressed"):
            published = wages.get(hourly_label, {}).get("numeric")
            hourly = published if published is not None else round(annual / 2080, 2)
            benchmarks[label] = {
                "annual": f"${annual:,}",
                "hourly_base": f"${hourly:.2f}",
                "hourly_burdened_low": f"${round(hourly * burden_low, 2):.2f}",
                "hourly_burdened_high": f"${round(hourly * burden_high, 2):.2f}",
                "numeric_annual": annual,
                "numeric_hourly": hourly,
            }
        else:
            benchmarks[label] = {"annual": entry.get("formatted", "No data"), "suppressed": True}
            # Hourly-only occupations (actors, musicians) have real published
            # wages despite footnote 4 on every annual cell. Preserve them
            # without fabricating a 2080-hour annual salary.
            published = wages.get(hourly_label, {}).get("numeric")
            if published is not None:
                benchmarks[label].pop("suppressed")
                benchmarks[label].update({
                    "annual_suppressed": True,
                    "hourly_base": f"${published:.2f}",
                    "hourly_burdened_low": f"${round(published * burden_low, 2):.2f}",
                    "hourly_burdened_high": f"${round(published * burden_high, 2):.2f}",
                    "numeric_hourly": published,
                })

    # Title from the release's occupation list (un-dashed 6-digit form).
    normalized_soc = str(occ_code).replace("-", "").strip()
    occ_title_lookup = _occupation_title(normalized_soc)
    title_is_lookup_miss = occ_title_lookup is None

    response: dict[str, Any] = {
        "occ_code": normalized_soc,
        "occ_title": occ_title_lookup or normalized_soc,
        "scope": scope,
        "area_code": area_code if scope != "national" else None,
        "area_name": wage_data.get("area_name"),
        "data_year": wage_data.get("data_year") or OEWS_CURRENT_YEAR,
        "wage_period": OEWS_RELEASE_NAME,
        "burden_range": f"{burden_low}x - {burden_high}x",
        "benchmarks": benchmarks,
        "_escalation_note": (
            f"{OEWS_RELEASE_NAME} wages; escalate to the period of performance. "
            f"OEWS wages are estimates for {OEWS_RELEASE_NAME}, so these base "
            f"and burdened rates are {OEWS_RELEASE_NAME} rates, not current ones."
        ),
        # The sample behind the benchmark: a 110-person cell with a 19.5%
        # employment RSE should not read like a 69,060-person one.
        "reliability": {
            "employment": wages.get("Employment", _NO_DATA).get("formatted"),
            "employment_rse": wages.get("Employment RSE (%)", _NO_DATA).get("formatted"),
            "mean_wage_rse": wages.get("Mean Wage RSE (%)", _NO_DATA).get("formatted"),
        },
    }
    imprecise = []
    for name, label in (("employment RSE", "Employment RSE (%)"), ("mean wage RSE", "Mean Wage RSE (%)")):
        rse = wages.get(label, _NO_DATA)
        if rse.get("numeric") is not None and rse["numeric"] > _RSE_WARNING:
            imprecise.append(f"{name} {rse['formatted']}")
    if imprecise:
        response["_reliability_warning"] = (
            f"Thin estimate: {', '.join(imprecise)} (relative standard error; "
            f"the larger it is, the less precise the estimate). Employment "
            f"here is {response['reliability']['employment']}. Cross-check "
            f"against the state or national figure before relying on it."
        )
    base_note = "BLS wages are base wages only (no fringe/overhead/G&A/profit). Burdened rates are estimates."
    response["_note"] = f"{wage_data['_note']} {base_note}" if wage_data.get("_note") else base_note

    # Propagate the no_data flag from the underlying wage_data call so the
    # caller knows the benchmarks are all zero-value, not real suppressions.
    # Employment and RSEs can be published for a cell with no wage estimate,
    # so the IGCE judges "no data" by its wage benchmarks alone.
    has_benchmark = any("numeric_annual" in b or "numeric_hourly" in b for b in benchmarks.values())
    if wage_data.get("no_data"):
        response["no_data"] = True
        response["no_data_reason"] = wage_data.get("no_data_reason")
    elif not has_benchmark:
        # Say what BLS did publish: employment, and the footnote on the wage
        # cells (top-coded at a stated floor, or not released).
        employment = wages.get("Employment", _NO_DATA)
        published = (
            f"BLS publishes employment ({employment['formatted']}) for this cell but no wage estimate"
            if employment.get("numeric") is not None
            else "BLS publishes no wage estimate for this cell"
        )
        response["no_data"] = True
        response["no_data_reason"] = (
            f"No wage values for occ_code={wage_data['occ_code']} scope={scope} "
            f"area_code={area_code!r} industry=000000. {published}; Annual Mean "
            f"Wage reads: {annual_mean.get('formatted', 'No data')} A wider area "
            f"(scope='state' or scope='national') may publish one."
        )
    if annual_only:
        response["annual_only"] = True
        response["_hourly_warning"] = (
            "BLS publishes no hourly wage for this occupation because it "
            "does not generally work a 2080-hour year (think pilots or "
            "teachers). The hourly figures above are derived as annual/2080 "
            "and may materially misstate the true hourly rate. Benchmark "
            "against the annual figures instead."
        )
    if hourly_mean.get("numeric") is not None and annual_mean.get("numeric") is None:
        response["hourly_only"] = True
        response["_annual_warning"] = (
            "BLS publishes hourly wages but no annual salary for this occupation. "
            "The published hourly figures are not annualized; price the actual "
            "hours required instead of assuming a 2080-hour year."
        )
    if title_is_lookup_miss:
        response["_title_warning"] = (
            f"occ_code={occ_code!r} is not an occupation in the "
            f"{OEWS_RELEASE_NAME} OEWS release. Verify the code at bls.gov/soc "
            f"before relying on the benchmark -- typos or retired SOCs produce "
            f"all-zero benchmarks."
        )

    response["source"] = snapshot.source()
    return response


@mcp.tool(annotations={"title": "Detect Latest Year", **_LOCAL_ONLY})
async def detect_latest_year() -> dict[str, Any]:
    """Report the OEWS data year this server answers from.

    OEWS releases annually in spring, and this server bundles the current
    release. Every tool defaults to that year. When BLS publishes a newer
    release, a new package version bundles it.
    """
    meta = snapshot.manifest()
    year = meta["data_year"]
    return {
        "latest_year": year,
        "default_year": OEWS_CURRENT_YEAR,
        "release": meta["release"]["description"],
        "published": meta["sources"]["oe.data.0.Current"].get("last_modified"),
        "retrieved": meta["retrieved"],
        "newer_data_available": False,
        "message": (
            f"OEWS {year} ({meta['release']['description']} estimates) is the "
            f"bundled release and the default for every tool. BLS publishes "
            f"the next release (May {int(year) + 1} estimates) in spring "
            f"{int(year) + 2}; check bls.gov/oes for newer data."
        ),
        "source": snapshot.source(),
    }


@mcp.tool(annotations={"title": "List Common SOC Codes", **_LOCAL_ONLY})
async def list_common_soc_codes() -> dict[str, Any]:
    """List common SOC code mappings for federal IT and professional services.

    Use these codes with get_wage_data() and other tools. SOC codes are
    6 digits without a dash (e.g., '151252' not '15-1252').

    For the full SOC list: https://www.bls.gov/oes/current/oes_stru.htm
    """
    return {"soc_codes": COMMON_SOC_CODES, "source": snapshot.source()}


@mcp.tool(annotations={"title": "List Common Metros", **_LOCAL_ONLY})
async def list_common_metros() -> dict[str, Any]:
    """List common metro area MSA codes for wage lookups.

    Use these codes with get_wage_data(scope='metro', area_code=...).
    Pass the 5-digit MSA code (the tool auto-pads to 7 characters).

    For the full MSA list: https://www.bls.gov/oes/current/msa_def.htm
    """
    from .constants import COMMON_METROS
    return {"metros": COMMON_METROS, "source": snapshot.source()}


# ---------------------------------------------------------------------------
# Strict parameter validation
# ---------------------------------------------------------------------------

def _forbid_extra_params_on_all_tools() -> None:
    """Set extra='forbid' on every registered tool's pydantic arg model.

    MCPServer's default is extra='ignore', which silently drops unknown
    parameter names. A typo like get_wage_data(ocupation_code='15-1252')
    (with the real parameter soc_code) would succeed with the typo
    silently discarded, returning default-filter data with no indication
    of the problem. extra='forbid' surfaces typos immediately with
    "Extra inputs are not permitted".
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
    """Run the MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
