"""Grants, loans, direct payments and other assistance, answered from the assistance copy (build_assistance.py).

Used by server.py only when USASPENDING_ASSISTANCE_DB names the copy's DuckDB file; without it nothing here runs and
the contracts copy behaves as before. The file is attached read-only to the query service's connections under a
name that changes whenever the file is replaced (sync.py swaps a new one in with a rename), so a query already
running keeps reading the old file.

Freshness: the copy counts as current through `checked_through`, the last day sync.py's daily export of changed
assistance transactions came back clean. A clean day with no changes rewrites no copy: sync.py records it in
<file without .duckdb>.checked.json next to the copy ({"copy_id", "checked_through", "complete", "coverage_end"}),
which counts only while its copy_id is the attached file's. Older than MAX_AGE_DAYS: answers pass to live.

Rule: answer only what USAspending would return exactly (its usaspending-api source is the reference; the README
lists each rule), otherwise raise Pass and the caller asks USAspending.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time
from decimal import Decimal
from typing import Any

import duckdb

import build_assistance

DB_PATH = os.environ.get("USASPENDING_ASSISTANCE_DB") or ""
CHECKED_PATH = os.path.splitext(DB_PATH)[0] + ".checked.json" if DB_PATH else ""
MAX_AGE_DAYS = int(os.environ.get("USASPENDING_ASSISTANCE_MAX_AGE_DAYS", "3"))
# "file": answer Total Outlays from the bulk files' total_outlayed_amount_for_overall_award, as the contracts copy
# does. USAspending's search index computes it differently (see README), so by default a page asking for it passes.
OUTLAYS_FROM_FILE = os.environ.get("USASPENDING_ASSISTANCE_OUTLAYS", "") == "file"
TEMP_DIR = os.environ.get("USASPENDING_COPY_TEMP_DIR", "/tmp")
SCHEMA = 2
RECHECK_SECONDS = 5.0
RETIRE_SECONDS = 120.0  # an old file stays attached this long after a new one appears (queries finish on it)
GAP_REASON = "assistance_current_fy_not_loaded"
MAX_RESULT_WINDOW = 10_000  # USAspending's award search refuses pages past this (ES_AWARDS_MAX_RESULT_WINDOW)


class Pass(Exception):
    """Replaced by server.Pass when server.py imports this module."""


# USAspending's award type groups (usaspending_api/awards/v2/lookups/lookups.py).
GRANTS = ["02", "03", "04", "05", "F001", "F002"]
DIRECT = ["06", "10", "F006", "F007"]
LOANS = ["07", "08", "F003", "F004"]
OTHER = ["09", "11", "-1", "F005", "F008", "F009", "F010"]
GROUPS = {"grants": GRANTS, "direct_payments": DIRECT, "loans": LOANS, "other": OTHER}
CODES = set(GRANTS + DIRECT + LOANS + OTHER)
VALID_TYPES = CODES - {"-1"}  # an award whose type is none of these is type "-1" in USAspending's award index
INSURANCE = ["09", "F005"]
# Spending over time buckets by the award's category (its latest transaction's type): insurance and other go to
# Other_Obligations; "-1" (and anything else) has no category and is in no bucket.
BUCKETS = {"Grant_Obligations": GRANTS, "Direct_Obligations": DIRECT, "Loan_Obligations": LOANS,
           "Other_Obligations": INSURANCE + ["11", "F008", "F009", "F010"]}
CONTRACT_ONLY = ("naics_codes", "psc_codes", "set_aside_type_codes", "extent_competed_type_codes",
                 "contract_pricing_type_codes")
TX_FILTERS = {"award_type_codes", "agencies", "recipient_search_text", "time_period", "place_of_performance_locations",
              "program_numbers", *CONTRACT_ONLY}
AWARD_FILTERS = TX_FILTERS | {"award_ids", "award_amounts"}

_LOCK = threading.Lock()
_STATE: dict[str, Any] = {"checked": 0.0, "stat": None, "alias": None, "n": 0, "retired": {}, "error": None,
                          "meta": None, "side_stat": None, "side": None}
_TLS = threading.local()


def enabled() -> bool:
    return bool(DB_PATH)


def is_assistance(codes: Any) -> bool:
    return bool(codes) and set(codes) <= CODES


def _q(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def _stat() -> tuple | None:
    try:
        st = os.stat(DB_PATH)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def version() -> Any:
    """What a cached answer that used the assistance copy depends on (the file's and the daily check record's
    identity, and the day: an answer cached yesterday is not served once the copy has gone stale), None when not in
    use."""
    if not DB_PATH:
        return None
    _sidecar()
    with _LOCK:
        side = _STATE["side_stat"]
    return (_current()[1], side, dt.date.today().toordinal())


def _current() -> tuple[str | None, tuple | None]:
    """(alias, stat) of the file to use now, re-reading the file's identity every RECHECK_SECONDS."""
    now = time.monotonic()
    with _LOCK:
        if now - _STATE["checked"] >= RECHECK_SECONDS or _STATE["alias"] is None:
            _STATE["checked"] = now
            st = _stat()
            if st != _STATE["stat"]:
                if _STATE["alias"]:
                    _STATE["retired"][_STATE["alias"]] = now
                _STATE["n"] += 1
                _STATE["stat"] = st
                _STATE["alias"] = f"asst_{os.getpid()}_{_STATE['n']}" if st else None
                _STATE["meta"] = None
        return _STATE["alias"], _STATE["stat"]


def _sidecar() -> dict[str, Any]:
    """The daily check record (re-read when the file changes; {} when missing or unreadable)."""
    try:
        st = os.stat(CHECKED_PATH)
        key = (st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    with _LOCK:
        if _STATE["side_stat"] == key:
            return _STATE["side"] or {}
    try:
        with open(CHECKED_PATH) as f:
            side = json.load(f)
        if not isinstance(side, dict):
            side = {}
    except (OSError, ValueError):
        side = {}
    with _LOCK:
        _STATE["side_stat"], _STATE["side"] = key, side
    return side


def effective(meta: dict[str, Any]) -> dict[str, Any]:
    """The file's ameta with the daily check record applied when it belongs to this file (checked_through moves
    with it, never back), and coverage and completeness worked out from them by build_assistance.coverage."""
    checked = str(meta.get("checked_through") or meta.get("data_date"))
    side = _sidecar()
    if side.get("copy_id") == build_assistance.copy_id(meta) and str(side.get("checked_through") or "") > checked:
        checked = str(side["checked_through"])
    try:
        cov = build_assistance.coverage(list(meta.get("fiscal_years") or []), str(meta.get("data_date")), checked,
                                        meta.get("full_fys_through"))
    except (TypeError, ValueError):
        return {**meta, "checked_through": checked}
    return {**meta, **cov}


def ready(db: Any) -> dict[str, Any]:
    """Attach the current assistance file on this connection and return its ameta (plus "alias"), or raise Pass."""
    if not DB_PATH:
        raise Pass("award_type_not_copied")
    alias, st = _current()
    if alias is None:
        raise Pass("assistance_missing")
    try:
        names = {r[0] for r in db.execute("SELECT database_name FROM duckdb_databases()").fetchall()}
        now = time.monotonic()
        for name in names:
            if name.startswith("asst_") and name != alias:
                retired = _STATE["retired"].get(name)
                if retired is None or now - retired > RETIRE_SECONDS:
                    db.execute(f"DETACH DATABASE IF EXISTS {name}")
        if alias not in names:
            db.execute("SET temp_directory = " + _q(TEMP_DIR))
            db.execute(f"ATTACH IF NOT EXISTS {_q(DB_PATH)} AS {alias} (READ_ONLY)")
        with _LOCK:
            meta = _STATE["meta"] if _STATE["alias"] == alias else None
        if meta is None:
            meta = {k: json.loads(v) for k, v in db.execute(f"SELECT k, v FROM {alias}.ameta").fetchall()}
            with _LOCK:
                if _STATE["alias"] == alias:
                    _STATE["meta"], _STATE["error"] = meta, None
    except (duckdb.Error, ValueError) as e:
        with _LOCK:
            _STATE["error"] = type(e).__name__
        raise Pass("assistance_unreadable")
    if meta.get("schema") != SCHEMA:
        raise Pass("assistance_schema")
    meta = effective(meta)
    try:
        age = (dt.date.today() - dt.date.fromisoformat(meta["checked_through"])).days
    except ValueError:
        raise Pass("assistance_stale")
    if age > MAX_AGE_DAYS:
        raise Pass("assistance_stale")
    _TLS.data_date = meta["checked_through"]
    return {**meta, "alias": alias}


def used_data_date() -> str | None:
    """The day the assistance copy is current through (checked_through) if this thread's current answer used it
    (reset by begin())."""
    return getattr(_TLS, "data_date", None)


def begin() -> None:
    _TLS.data_date = None


def health() -> dict[str, Any]:
    if not DB_PATH:
        return {"enabled": False}
    _current()
    with _LOCK:
        meta, present, error = _STATE["meta"], _STATE["stat"] is not None, _STATE["error"]
    meta = effective(meta) if meta else {}
    return {"enabled": True, "present": present, "error": error,
            "data_date": meta.get("data_date"), "checked_through": meta.get("checked_through"),
            "coverage_start": meta.get("coverage_start"), "coverage_end": meta.get("coverage_end"),
            "complete": meta.get("complete"), "newest_last_modified": meta.get("newest_last_modified")}


def fy_gap_start(meta: dict[str, Any]) -> str | None:
    """The first day of the data date's fiscal year when the copy holds no full file for it (None otherwise).
    Fifth-round sweep 2026-12-21: the copy held full files for FY2008-FY2026 only, with data dated 2026-12-14
    (FY2027), and counted itself complete (build_assistance.coverage takes a year without a full file to hold only
    actions changed after the data date). FY2027 actions changed between Oct 1 and the start of the Delta file
    and daily checks are in no file it read: grants in October 2026, copy $62.4B, live $258.5B; NASA grants with an
    action in FY2027 Q1, copy 503, live 995; Johns Hopkins grants by action date in FY2026, copy 2,368, live 2,345
    (a missing FY2027 action is their latest)."""
    try:
        fy = build_assistance.fiscal_year(str(meta.get("data_date")))
        held = int(meta.get("full_fys_through"))
    except (TypeError, ValueError):
        return None
    return f"{held}-10-01" if fy > held else None


def check_tx_window(meta: dict[str, Any], start: str, end: str) -> None:
    """Transaction-level answers: the window must lie inside what the copy holds."""
    if start < meta["coverage_start"]:
        raise Pass("window_before_copy")
    if end > meta["coverage_end"] and not meta.get("complete"):
        raise Pass("window_after_copy")
    gap = fy_gap_start(meta)
    if gap and end >= gap:
        raise Pass(GAP_REASON)


def check_awards(meta: dict[str, Any], gap: bool = True) -> None:
    """Award-level answers need every fiscal year: an award's latest action and totals can come from any year.
    gap=False: the caller checks fy_gap_start itself (after ruling out a contracts-only question)."""
    if not meta.get("complete"):
        raise Pass("needs_all_years")
    if gap and fy_gap_start(meta):
        raise Pass(GAP_REASON)  # an award's latest action (or the award itself) can be in the missing part


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------

def agency_sql(filters: dict[str, Any], a: str = "") -> tuple[list[str], list[Any]]:
    """USAspending's _Agencies filter: exact names; the awarding values OR together, the funding values OR together,
    and the two must both hold."""
    by_type: dict[str, list[tuple[str, list[Any]]]] = {}
    for ag in filters.get("agencies") or []:
        if not isinstance(ag, dict) or set(ag) - {"type", "tier", "name", "toptier_name"} \
                or ag.get("type") not in ("awarding", "funding") or not ag.get("name"):
            raise Pass("agency_shape")
        p = ag["type"]
        if ag.get("tier") == "toptier":
            cond, vals = f"{a}{p}_agency_name = ?", [ag["name"]]
        elif ag.get("tier") == "subtier":
            cond, vals = f"{a}{p}_sub_agency_name = ?", [ag["name"]]
            if ag.get("toptier_name") is not None:
                cond, vals = cond + f" AND {a}{p}_agency_name = ?", vals + [ag["toptier_name"]]
        else:
            raise Pass("agency_tier")
        by_type.setdefault(p, []).append((cond, vals))
    where: list[str] = []
    args: list[Any] = []
    for parts in by_type.values():
        where.append("(" + " OR ".join(f"({c})" for c, _v in parts) + ")")
        for _c, v in parts:
            args += v
    return where, args


_NAME_TERM = re.compile(r"^[ -~]+$")  # printable ASCII: USAspending upper-cases in Java, the copy in SQL
_ID_TERM = re.compile(r"^[0-9A-Z]+$")


def recipient_terms(filters: dict[str, Any]) -> list[str] | None:
    terms = filters.get("recipient_search_text")
    if not terms:
        return None
    if not isinstance(terms, list):
        raise Pass("recipient_shape")
    out = []
    for t in terms:
        if not isinstance(t, str) or not t or not _NAME_TERM.match(t):
            raise Pass("recipient_text")
        if len(t) > 1 and t.startswith('"') and t.endswith('"'):
            raise Pass("recipient_quoted")
        out.append(t.upper())
    return out


def recipient_match_sql(terms: list[str], name_cols: tuple[str, str], id_cols: tuple[str, ...],
                        reach: set[str] | None = None) -> tuple[str, list[Any]]:
    """USAspending's unquoted recipient_search_text: a phrase_prefix query on the names' ngram ("contains") fields,
    which matches when the upper-cased text occurs anywhere in the upper-cased name, plus a prefix match on the
    UEI/DUNS fields for a one-word term (their standard analyzer keeps the id as one token). reach (id_reach): the
    id-like terms that start some id in the table matched; the others' id comparisons are left out (all false)."""
    ors, args = [], []
    for t in terms:
        part = [f"contains(upper({c}), ?)" for c in name_cols]
        args += [t] * len(name_cols)
        if _ID_TERM.match(t) and (reach is None or t in reach):
            part += [f"starts_with({c}, ?)" for c in id_cols]
            args += [t] * len(id_cols)
        ors.append("(" + " OR ".join(part) + ")")
    return "(" + " OR ".join(ors) + ")", args


def id_reach(db: Any, table: str, terms: list[str], id_cols: tuple[str, ...]) -> set[str]:
    """The id-like terms that start at least one id in `table`: a LIMIT 1 probe each, much cheaper than a scan that
    reads the names as well (a term that starts no id reaches no one through an id)."""
    out = set()
    id_hit = " OR ".join(f"starts_with({c}, ?)" for c in id_cols)
    for t in dict.fromkeys(terms):
        if _ID_TERM.match(t) and db.execute(f"SELECT 1 FROM {table} WHERE {id_hit} LIMIT 1",
                                            [t] * len(id_cols)).fetchone():
            out.add(t)
    return out


def check_id_prefix(db: Any, table: str, terms: list[str], name_cols: tuple[str, str],
                    id_cols: tuple[str, ...]) -> set[str]:
    """A short one-word term is a prefix query on the id fields, which USAspending expands to at most 50 terms per
    index shard. When such a term reaches recipients only through an id (not through a name), the copy cannot tell
    which of them live finds: pass. Full-length ids (9-digit DUNS, 12-character UEI) expand to one term. Returns
    id_reach's terms (for recipient_match_sql)."""
    reach = id_reach(db, table, terms, id_cols)
    for t in terms:
        if t not in reach or len(t) >= 9:
            continue
        id_hit = " OR ".join(f"starts_with({c}, ?)" for c in id_cols)
        name_hit = " OR ".join(f"contains(upper(coalesce({c}, '')), ?)" for c in name_cols)
        n = db.execute(f"SELECT count(*) FROM (SELECT 1 FROM {table} WHERE ({id_hit}) AND NOT ({name_hit}) LIMIT 1)",
                       [t] * len(id_cols) + [t] * len(name_cols)).fetchone()[0]
        if n:
            raise Pass("recipient_id_prefix")
    return reach


TX_NAME_COLS = ("recipient_name", "recipient_parent_name")
AWARD_NAME_COLS = ("recipient_name", "recipient_parent_name_raw")
ID_COLS = ("recipient_uei", "recipient_duns", "recipient_parent_uei", "recipient_parent_duns")


def _pop(filters: dict[str, Any], where: list[str], args: list[Any], col: str) -> None:
    locs = filters.get("place_of_performance_locations") or []
    if not locs:
        return
    ors = []
    for loc in locs:
        if not isinstance(loc, dict) or set(loc) - {"country"} or not isinstance(loc.get("country"), str):
            # The assistance files carry no place-of-performance state code (only a name and a FIPS code that is
            # often empty), so state, county, district, city and zip filters pass.
            raise Pass("assistance_pop_location")
        ors.append(f"{col} = ?")
        args.append(loc["country"].upper())
    where.append("(" + " OR ".join(ors) + ")")


def _programs(filters: dict[str, Any]) -> list[str] | None:
    vals = filters.get("program_numbers")
    if not vals:
        return None
    if not isinstance(vals, list) or not all(isinstance(v, str) and v for v in vals):
        raise Pass("program_numbers_shape")
    return list(vals)


def tx_filters(meta: dict[str, Any], filters: dict[str, Any], codes: list[str] | None,
               start: str, end: str) -> tuple[list[str], list[Any], list[str] | None] | None:
    """WHERE parts (no alias) over aday/arday for transaction-level answers, the recipient terms (which need arday),
    or None when a contracts-only filter means no assistance transaction can match."""
    unknown = set(k for k, v in filters.items() if v) - TX_FILTERS
    if unknown:
        raise Pass("filter_" + sorted(unknown)[0])
    if any(filters.get(k) for k in CONTRACT_ONLY):
        return None
    where: list[str] = []
    args: list[Any] = []
    if codes:
        use = [c for c in codes if c in CODES]
        if not use:
            return None
        where.append("tx_type IN (" + ",".join("?" * len(use)) + ")")
        args += use
    aw, aa = agency_sql(filters)
    where += aw
    args += aa
    _pop(filters, where, args, "pop_country_code")
    progs = _programs(filters)
    if progs:
        where.append("cfda_number IN (" + ",".join("?" * len(progs)) + ")")
        args += progs
    where.append("action_date BETWEEN ? AND ?")
    args += [start, end]
    return where, args, recipient_terms(filters)


def _tx_source(db: Any, meta: dict[str, Any], terms: list[str] | None) -> tuple[str, list[str], list[Any]]:
    """The rollup to read: aday, or arday narrowed to the recipients the terms match."""
    A = meta["alias"]
    if not terms:
        return f"{A}.aday", [], []
    reach = check_id_prefix(db, f"{A}.arcp", terms, TX_NAME_COLS, ID_COLS)
    sql, args = recipient_match_sql(terms, TX_NAME_COLS, ID_COLS, reach)
    db.execute(f"CREATE OR REPLACE TEMP TABLE asst_rk AS SELECT rkey FROM {A}.arcp WHERE {sql}", args)
    return f"{A}.arday", ["rkey IN (SELECT rkey FROM asst_rk)"], []


def _bucket_sql() -> str:
    parts = " ".join(f"WHEN award_type_code IN ({','.join(_q(c) for c in v)}) THEN '{k}'" for k, v in BUCKETS.items())
    return f"CASE {parts} END"


FY = "(year(action_date) + CASE WHEN month(action_date) >= 10 THEN 1 ELSE 0 END)"
FM = "((month(action_date) + 2) % 12 + 1)"


def over_time_sums(db: Any, meta: dict[str, Any], filters: dict[str, Any], codes: list[str] | None, start: str,
                   end: str, group: str) -> dict[tuple[int, int], dict[str, Decimal]]:
    """{(fiscal year, part): {bucket: amount}}: USAspending sums generated_pragmatic_obligation of the matching
    transactions (the subsidy cost for loan transactions, else the obligation) into the award category's bucket."""
    built = tx_filters(meta, filters, codes, start, end)
    if built is None:
        return {}
    where, args, terms = built
    src, more, margs = _tx_source(db, meta, terms)
    part = "0" if group == "fiscal_year" else f"(({FM} - 1) // 3 + 1)" if group == "quarter" else FM
    sql = (f"SELECT {FY} AS fy, {part} AS p, {_bucket_sql()} AS b, sum(amount) FROM {src} "
           f"WHERE {' AND '.join(where + more)} GROUP BY ALL")
    out: dict[tuple[int, int], dict[str, Decimal]] = {}
    for fy, p, b, total in db.execute(sql, args + margs).fetchall():
        if b is None or total is None:
            continue
        d = out.setdefault((int(fy), int(p)), {})
        d[b] = d.get(b, Decimal(0)) + Decimal(total)
    return out


# Sub-agency categories pass: live's rows name each sub-agency from its own agency tables (code = the sub-tier
# abbreviation such as RUS, SBA or FEMA, plus ids, the top-tier agency's name and abbreviation, and slugs), which no
# assistance file carries; the copy's rows had code None (compare_live, 2026-12-20).
CATEGORY_COLS = {"awarding_agency": "awarding_agency_name", "funding_agency": "funding_agency_name"}


def category_sums(db: Any, meta: dict[str, Any], filters: dict[str, Any], codes: list[str] | None, start: str,
                  end: str, category: str) -> dict[str, Decimal]:
    """{agency or sub-agency name: amount} over the matching assistance transactions (generated_pragmatic_obligation).
    Codes and names are left out (code and assistance listing categories don't apply to these files' grouping)."""
    col = CATEGORY_COLS.get(category)
    if col is None:
        raise Pass("assistance_category_" + category)
    built = tx_filters(meta, filters, codes, start, end)
    if built is None:
        return {}
    where, args, terms = built
    src, more, margs = _tx_source(db, meta, terms)
    sql = f"SELECT {col}, sum(amount) FROM {src} WHERE {' AND '.join(where + more)} GROUP BY 1 HAVING {col} IS NOT NULL"
    return {k: Decimal(v) for k, v in db.execute(sql, args + margs).fetchall() if v is not None}


# ---------------------------------------------------------------------------
# Award-level answers (USAspending's award search index)
# ---------------------------------------------------------------------------

API_SEARCH_MIN_DATE = "2007-10-01"
API_MAX_DATE = "2027-09-30"
_AWARD_ID_OK = re.compile(r"^[0-9A-Za-z._/:-]+$")


def award_type_sql(codes: list[str], a: str = "a.") -> tuple[str, list[Any]]:
    """The award's type as USAspending's award index holds it: the latest transaction's, "-1" when not a known type."""
    use = [c for c in codes if c in CODES]
    conds, args = [], []
    known = [c for c in use if c != "-1"]
    if known:
        conds.append(f"{a}assistance_type_code IN (" + ",".join("?" * len(known)) + ")")
        args += known
    if "-1" in use:
        conds.append(f"({a}assistance_type_code IS NULL OR {a}assistance_type_code NOT IN "
                     f"({','.join(_q(c) for c in sorted(VALID_TYPES))}))")
    return "(" + " OR ".join(conds or ["FALSE"]) + ")", args


def award_filters(db: Any, meta: dict[str, Any], filters: dict[str, Any], *, counts: bool,
                  a: str = "a.") -> tuple[list[str], list[Any]] | None:
    """WHERE parts over aawards (alias a), or None when no assistance award can match (a contracts-only filter).
    counts: spending_by_award_count. It reads the window with its date_type, as award search does. Fourth-round sweep
    2026-12-21: the copy read a count's window by the default rule whatever its date_type; DHS with an action_date
    window of 2026-12-01 alone counted 236 grants and 57 direct payments, live 15 and 8 (with a last_modified_date
    window of 2026-12-01 to 12-10, 239 grants against live's 110)."""
    unknown = set(k for k, v in filters.items() if v) - AWARD_FILTERS
    if unknown:
        raise Pass("filter_" + sorted(unknown)[0])
    if any(filters.get(k) for k in CONTRACT_ONLY):
        return None
    A = meta["alias"]
    where: list[str] = []
    args: list[Any] = []
    codes = filters.get("award_type_codes")
    if codes:
        sql, more = award_type_sql(codes, a)
        where.append(sql)
        args += more
    aw, aa = agency_sql(filters, a)
    where += aw
    args += aa
    _pop(filters, where, args, f"{a}primary_place_of_performance_country_code")
    terms = recipient_terms(filters)
    if terms:
        reach = check_id_prefix(db, f"{A}.arcpa", terms, AWARD_NAME_COLS, ID_COLS)
        sql, more = recipient_match_sql(terms, AWARD_NAME_COLS, ID_COLS, reach)
        db.execute(f"CREATE OR REPLACE TEMP TABLE asst_ark AS SELECT award_rkey FROM {A}.arcpa WHERE {sql}", more)
        where.append(f"{a}award_rkey IN (SELECT award_rkey FROM asst_ark)")
    ids = filters.get("award_ids")
    if ids:
        if not isinstance(ids, list):
            raise Pass("award_ids_shape")
        for v in ids:
            # USAspending matches a regexp of the cleaned id against the whole displayed id (case-sensitive);
            # anything its cleaning changes, or quoted ids, pass.
            if not isinstance(v, str) or not _AWARD_ID_OK.match(v):
                raise Pass("award_id_form")
        rows = []
        for v in dict.fromkeys(ids):
            rows += [r[0] for r in db.execute(f"SELECT award_rowid FROM {A}.aaw_id WHERE id_hash = md5_number_upper(?) "
                                              f"AND award_display_id = ?", [v, v]).fetchall()]
        where.append(f"{a}award_rowid IN (" + ",".join(str(int(r)) for r in rows) + ")" if rows else "FALSE")
    for b in filters.get("award_amounts") or []:
        if not isinstance(b, dict) or set(b) - {"lower_bound", "upper_bound"}:
            raise Pass("award_amounts_shape")
    amounts = filters.get("award_amounts") or []
    if amounts:
        amt = (f"CASE WHEN {a}assistance_type_code IN ({','.join(_q(c) for c in LOANS)}) THEN {a}award_subsidy_cost "
               f"ELSE {a}award_obligation END")
        ors = []
        for b in amounts:
            conds = []
            if b.get("lower_bound") is not None:
                conds.append(f"{amt} >= ?")
                args.append(b["lower_bound"])
            if b.get("upper_bound") is not None:
                conds.append(f"{amt} <= ?")
                args.append(b["upper_bound"])
            ors.append("(" + " AND ".join(conds or ["TRUE"]) + ")")
        where.append("(" + " OR ".join(ors) + ")")
    periods = filters.get("time_period") or []
    if not periods:
        periods = [{}]
    ors = []
    for p in periods:
        if not isinstance(p, dict):
            raise Pass("time_period_shape")
        start = p.get("start_date") or API_SEARCH_MIN_DATE
        end = p.get("end_date") or API_MAX_DATE
        if start < meta["coverage_start"]:
            raise Pass("window_before_copy")
        dtype = p.get("date_type")
        if dtype is None:
            # An award whose history starts before the copy (agap) has its true first action before FY2008, so
            # its date_signed <= end whenever the copy's first action is (end is on or after FY2008's first day).
            ors.append(f"({a}action_date >= ? AND {a}award_first_action_date <= ?)")
            args += [start, end]
        elif dtype == "action_date":
            ors.append(f"({a}action_date BETWEEN ? AND ?)")
            args += [start, end]
        else:
            raise Pass("assistance_date_type")
    where.append("(" + " OR ".join(ors) + ")")
    progs = _programs(filters)
    if progs:
        db.execute(f"CREATE OR REPLACE TEMP TABLE asst_prog AS SELECT DISTINCT assistance_award_unique_key AS k "
                   f"FROM {A}.aaw_cfda WHERE cfda_number IN ({','.join('?' * len(progs))})", progs)
        cond = f"{a}assistance_award_unique_key IN (SELECT k FROM asst_prog)"
        # An award with history before FY2008 may carry the program only on its older transactions.
        gap = db.execute(f"SELECT count(*) FROM {A}.aawards {a[:-1]} WHERE {a}award_gap AND NOT {cond} AND "
                         + " AND ".join(where), args).fetchone()[0]
        if gap:
            raise Pass("assistance_program_history")
        where.append(cond)
    return where, args


def award_counts(db: Any, meta: dict[str, Any], filters: dict[str, Any]) -> dict[str, int]:
    """Award counts per assistance group (USAspending's count buckets by award type; "-1" counts as other)."""
    check_awards(meta, gap=False)
    built = award_filters(db, meta, filters, counts=True)
    if built is None:
        return {"grants": 0, "direct_payments": 0, "loans": 0, "other": 0}
    if fy_gap_start(meta):  # a contracts-only filter (NAICS, PSC, set-aside...) still counts no assistance award
        raise Pass(GAP_REASON)
    where, args = built
    A = meta["alias"]
    sums = ", ".join(f"count(*) FILTER (WHERE {award_type_sql(codes)[0]})" for codes in GROUPS.values())
    targs = [x for codes in GROUPS.values() for x in award_type_sql(codes)[1]]
    row = db.execute(f"SELECT {sums} FROM {A}.aawards a WHERE {' AND '.join(where)}", targs + args).fetchone()
    return dict(zip(GROUPS, (int(v) for v in row)))


def _money(v: Any) -> float | None:
    return None if v is None else float(v)


def _truthy_money(v: Any) -> Any:
    """spending_by_award converts amounts to float only when truthy: 0 stays the index's 0 (an int in JSON)."""
    if v is None:
        return None
    return float(v) if v else 0


def _day(v: Any) -> str | None:
    return None if v is None else str(v)[:10]


def _stamp(v: Any) -> str | None:
    return None if v is None else str(v)[:19].replace("T", " ")


def _type_desc(code: Any, desc: Any) -> Any:
    return desc if code in VALID_TYPES else "NOT SPECIFIED"


# Field -> (column, formatter) per group. Fields outside the group's map come back None (USAspending reads them from
# the hit with its group's field map). Gap-sensitive columns are marked in GAP_FIELDS.
BASE_FIELDS = {
    "Award ID": ("award_display_id", None),
    "Recipient Name": ("recipient_name", None),
    "Recipient UEI": ("recipient_uei", None),
    "Recipient DUNS Number": ("recipient_duns", None),
    "Awarding Agency": ("awarding_agency_name", None),
    "Awarding Agency Code": ("awarding_agency_code", None),
    "Awarding Sub Agency": ("awarding_sub_agency_name", None),
    "Awarding Sub Agency Code": ("awarding_sub_agency_code", None),
    "Funding Agency": ("funding_agency_name", None),
    "Funding Agency Code": ("funding_agency_code", None),
    "Funding Sub Agency": ("funding_sub_agency_name", None),
    "Funding Sub Agency Code": ("funding_sub_agency_code", None),
    "Place of Performance Country Code": ("primary_place_of_performance_country_code", None),
    "Description": ("award_description", None),
    "Last Modified Date": ("last_modified_date", _stamp),
    "generated_internal_id": (None, None),
}
NON_LOAN_FIELDS = {**BASE_FIELDS,
                   "Start Date": ("award_base_start_date", _day),
                   "End Date": ("period_of_performance_current_end_date", _day),
                   "Award Amount": ("award_obligation", _truthy_money),
                   "Total Outlays": ("total_outlayed_amount_for_overall_award", _truthy_money),
                   "Award Type": ("assistance_type_description", None),
                   "SAI Number": ("sai_number", None),
                   "CFDA Number": ("cfda_number", None)}
LOAN_FIELDS = {**BASE_FIELDS,
               "Issued Date": ("action_date", _day),
               "Loan Value": ("award_loan_value", _truthy_money),
               "Subsidy Cost": ("award_subsidy_cost", _truthy_money),
               "Award Type": ("assistance_type_description", None),
               "SAI Number": ("sai_number", None),
               "CFDA Number": ("cfda_number", None)}
# Fields any group may ask for that this group's map lacks (returned as None).
KNOWN_FIELDS = set(NON_LOAN_FIELDS) | set(LOAN_FIELDS) | {"Contract Award Type", "Last Date to Order", "NAICS", "PSC"}
SORT_COLS = {"Award ID", "Recipient Name", "Recipient UEI", "Awarding Agency", "Awarding Sub Agency", "Funding Agency",
             "Funding Sub Agency", "Last Modified Date", "Start Date", "End Date", "Award Amount", "Issued Date",
             "Loan Value", "Subsidy Cost", "CFDA Number", "SAI Number"}
AMOUNT_SORTS = {"Award Amount", "Loan Value", "Subsidy Cost", "Total Outlays"}


def award_group(codes: Any) -> str:
    """The one assistance group these award types fall in (USAspending refuses a mix), else Pass."""
    if not codes or not isinstance(codes, list):
        raise Pass("no_award_type")
    s = set(codes)
    if s <= set(LOANS):
        return "loans"
    if s <= set(GRANTS + DIRECT + OTHER):
        return "non_loan"
    raise Pass("award_type_mix")


def search_awards(db: Any, meta: dict[str, Any], body: dict[str, Any], toptier_id: Any, slug: Any,
                  search_message: str) -> dict[str, Any]:
    filters = body.get("filters") or {}
    check_awards(meta)
    group = award_group(filters.get("award_type_codes"))
    fmap = LOAN_FIELDS if group == "loans" else NON_LOAN_FIELDS
    fields = body.get("fields") or []
    if not isinstance(fields, list) or not fields:
        raise Pass("fields")
    for f in fields:
        if f not in KNOWN_FIELDS:
            raise Pass("field_" + str(f))
    if "Total Outlays" in fields and group != "loans" and not OUTLAYS_FROM_FILE:
        raise Pass("assistance_total_outlays")
    sort = body.get("sort") or fields[0]
    if sort not in SORT_COLS or sort not in fmap:
        raise Pass("sort_" + str(sort))
    order = "ASC" if body.get("order") == "asc" else "DESC"
    limit = int(body.get("limit") or 10)
    page = int(body.get("page") or 1)
    if limit < 1 or page < 1 or page * limit > MAX_RESULT_WINDOW:
        raise Pass("page_window")
    built = award_filters(db, meta, filters, counts=False)
    A = meta["alias"]
    if built is None:
        rows, names = [], []
    else:
        where, args = built
        col = fmap[sort][0]
        if sort == "Start Date" and db.execute(
                f"SELECT count(*) FROM {A}.aawards a WHERE a.award_gap AND {' AND '.join(where)}", args).fetchone()[0]:
            raise Pass("assistance_start_date_history")
        offset = (page - 1) * limit
        lo = max(offset - 1, 0)
        # One row before the page and one after: ties with either (USAspending breaks them by its internal award id,
        # which no file carries) make the page's rows or their order unknowable.
        got = db.execute(f"SELECT a.award_rowid, a.\"{col}\" FROM {A}.aawards a WHERE {' AND '.join(where)} "
                         f"ORDER BY a.\"{col}\" {order} NULLS LAST, a.award_rowid LIMIT ? OFFSET ?",
                         args + [limit + 1 + (offset - lo), lo]).fetchall()
        for x, y in zip(got, got[1:]):
            if x[1] == y[1]:
                raise Pass("sort_tie")
        page_ids = [r[0] for r in got[offset - lo:offset - lo + limit + 1]]
        need = {"award_rowid", "assistance_award_unique_key", "assistance_type_code", "awarding_agency_name",
                "award_gap", col}
        need |= {fmap[f][0] for f in fields if f in fmap and fmap[f][0]}
        cols = ", ".join(f'"{c}"' for c in sorted(need))
        by_id = {}
        if page_ids:
            res = db.execute(f"SELECT {cols} FROM {A}.aawards WHERE award_rowid IN "
                             f"({','.join(str(int(i)) for i in page_ids)})")
            names = [d[0] for d in res.description]
            for r in res.fetchall():
                d = dict(zip(names, r))
                by_id[d["award_rowid"]] = d
        rows = [by_id[i] for i in page_ids if i in by_id]
        names = list(need)
    has_next = len(rows) > limit
    rows = rows[:limit]
    results = []
    for d in rows:
        if d["award_gap"] and "Start Date" in fields and group != "loans":
            raise Pass("assistance_start_date_history")
        out: dict[str, Any] = {"internal_id": None}
        for f in fields:
            if f not in fmap:
                out[f] = None
                continue
            c, conv = fmap[f]
            if c is None:
                out[f] = d["assistance_award_unique_key"]
            elif f == "Award Type":
                out[f] = _type_desc(d["assistance_type_code"], d[c])
            else:
                out[f] = conv(d[c]) if conv else d[c]
        if "Awarding Agency" in fields:
            if not d["awarding_agency_name"]:
                raise Pass("awarding_agency_missing")
            out["awarding_agency_id"] = toptier_id(d["awarding_agency_name"])
            out["agency_slug"] = slug(d["awarding_agency_name"])
        out["generated_internal_id"] = d["assistance_award_unique_key"]
        results.append(out)
    last_sort = "None"
    if has_next and rows:
        last = rows[-1][fmap[sort][0]]
        if sort in AMOUNT_SORTS and last is not None:
            last_sort = str(int(round(float(last) * 100)))
        else:
            last_sort = str(last)
    return {
        "spending_level": "awards",
        "limit": limit,
        "results": results,
        "page_metadata": {"page": page, "hasNext": has_next, "last_record_unique_id": None,
                          "last_record_sort_value": last_sort},
        "messages": [search_message],
    }


def award_id_counts(db: Any, meta: dict[str, Any], ids: list[str]) -> dict[str, int]:
    """Counts per group of awards whose displayed id (FAIN or URI) is one of these ids."""
    check_awards(meta)
    return award_counts(db, meta, {"award_ids": ids})
