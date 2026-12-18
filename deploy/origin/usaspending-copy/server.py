"""Read-only USAspending contracts copy: answers some api.usaspending.gov requests locally.

POST /answer {"method", "path", "params", "body"} returns either
    {"answer": <the JSON USAspending would return>, "data_date": "YYYY-MM-DD"}
or  {"pass": "<reason>"} when the copy cannot answer exactly (the caller then asks USAspending).

GET /health returns {"ok", "data_date", "disabled", "release_sha"}.

Data (mounted read-only at USASPENDING_COPY_DIR):
    manifest.json          {"base": "<folder>", "data_date", "last_updated", "coverage_start", "coverage_end"}
    <base>/copy.duckdb     tx, awards (see load.py)
    <base>/fts.sqlite      award_text keyword index, rowid = awards.award_rowid
    ref/toptier_agencies.json
    DISABLED               if present, every request passes through

Rule: when in doubt, pass. A wrong answer is worse than a slower one.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import re
import sqlite3
import threading
import time
from datetime import date
from typing import Any

import duckdb
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

DATA_DIR = os.environ.get("USASPENDING_COPY_DIR", "/data")
RELEASE_SHA = os.environ.get("RELEASE_SHA", "development")
QUERY_SECONDS = float(os.environ.get("USASPENDING_COPY_QUERY_SECONDS", "3"))
THREADS = int(os.environ.get("USASPENDING_COPY_THREADS", "3"))
MEMORY = os.environ.get("USASPENDING_COPY_MEMORY", "4GB")
WORKERS = int(os.environ.get("USASPENDING_COPY_WORKERS", "6"))
MAX_KEYWORD_MATCHES = 400_000

SEARCH_MESSAGE = (
    "For searches, time period start and end dates are currently limited to an earliest date of 2007-10-01.  "
    "For data going back to 2000-10-01, use either the Custom Award Download feature on the website or one of "
    "our download or bulk_download API endpoints as listed on https://api.usaspending.gov/docs/endpoints. "
)
CONTRACT_CODES = ["A", "B", "C", "D"]
IDV_CODES = ["IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C", "IDV_C", "IDV_D", "IDV_E"]

_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="copy")
_TLS = threading.local()


class Pass(Exception):
    """The copy cannot answer this exactly."""


# ---------------------------------------------------------------------------
# Data files
# ---------------------------------------------------------------------------

class Snapshot:
    def __init__(self) -> None:
        self.loaded_at = 0.0
        self.manifest: dict[str, Any] | None = None
        self.mtime = None
        self.toptier: dict[str, dict[str, Any]] = {}

    def refresh(self) -> None:
        path = os.path.join(DATA_DIR, "manifest.json")
        if time.monotonic() - self.loaded_at < 5:
            return
        self.loaded_at = time.monotonic()
        try:
            mtime = os.stat(path).st_mtime_ns
        except FileNotFoundError:
            self.manifest = None
            return
        if mtime == self.mtime:
            return
        with open(path) as f:
            self.manifest = json.load(f)
        self.mtime = mtime
        try:
            with open(os.path.join(DATA_DIR, "ref", "toptier_agencies.json")) as f:
                rows = json.load(f)
            rows = rows.get("results", rows) if isinstance(rows, dict) else rows
            self.toptier = {r["agency_name"]: r for r in rows}
        except (OSError, ValueError, KeyError):
            self.toptier = {}

    def disabled(self) -> bool:
        return os.path.exists(os.path.join(DATA_DIR, "DISABLED"))


SNAP = Snapshot()


def _connections() -> tuple[Any, sqlite3.Connection]:
    m = SNAP.manifest
    if m is None:
        raise Pass("no_manifest")
    base = os.path.join(DATA_DIR, m["base"])
    if getattr(_TLS, "base", None) != base:
        for c in (getattr(_TLS, "db", None), getattr(_TLS, "fts", None)):
            try:
                c and c.close()
            except Exception:
                pass
        db = duckdb.connect(os.path.join(base, "copy.duckdb"), read_only=True,
                            config={"threads": THREADS, "memory_limit": MEMORY})
        fts = sqlite3.connect(f"file:{os.path.join(base, 'fts.sqlite')}?mode=ro", uri=True, check_same_thread=False)
        fts.execute("PRAGMA query_only = ON")
        _TLS.db, _TLS.fts, _TLS.base = db, fts, base
    return _TLS.db, _TLS.fts


# ---------------------------------------------------------------------------
# Value formatting (USAspending's JSON conventions)
# ---------------------------------------------------------------------------

def _money(v: Any) -> float | None:
    return None if v is None else float(v)


def _day(v: Any) -> str | None:
    return None if v is None else str(v)[:10]


def _stamp(v: Any) -> str | None:
    return None if v is None else str(v)[:19].replace("T", " ")


def _code_desc(code: Any, desc: Any) -> dict[str, Any] | None:
    if code is None and desc is None:
        return None
    return {"code": code, "description": desc}


def _slug(name: str | None) -> str | None:
    row = SNAP.toptier.get(name or "")
    return row.get("agency_slug") if row else None


def _toptier_id(name: str | None) -> int | None:
    row = SNAP.toptier.get(name or "")
    return row.get("agency_id") if row else None


# ---------------------------------------------------------------------------
# Filters -> SQL over the awards table (alias a)
# ---------------------------------------------------------------------------

SUPPORTED_FILTERS = {
    "keywords", "award_type_codes", "agencies", "recipient_search_text", "award_ids", "naics_codes", "psc_codes",
    "set_aside_type_codes", "extent_competed_type_codes", "contract_pricing_type_codes", "time_period",
    "award_amounts", "place_of_performance_locations",
}


def _group(codes: list[str] | None) -> str:
    if not codes:
        raise Pass("no_award_type")
    s = set(codes)
    if s == set(CONTRACT_CODES):
        return "contracts"
    if s == set(IDV_CODES):
        return "idvs"
    if s <= set(CONTRACT_CODES):
        return "contracts_subset"
    raise Pass("award_type_not_copied")


def _check_window(filters: dict[str, Any]) -> None:
    m = SNAP.manifest or {}
    cov_start, cov_end = m.get("coverage_start"), m.get("coverage_end")
    periods = filters.get("time_period")
    if not periods:
        if not m.get("complete"):
            raise Pass("needs_all_years")
        return
    for p in periods:
        start = p.get("start_date") or "2007-10-01"
        end = p.get("end_date") or "2099-12-31"
        if cov_start and start < cov_start:
            raise Pass("window_before_copy")
        if cov_end and end > cov_end and not m.get("complete"):
            raise Pass("window_after_copy")


def _keyword_rowids(fts: sqlite3.Connection, words: list[str]) -> set[int]:
    ids: set[int] = set()
    for w in words:
        tokens = re.findall(r"[0-9A-Za-z]+", w)
        if not tokens:
            raise Pass("keyword_no_tokens")
        phrase = '"' + " ".join(tokens) + '"*'
        rows = fts.execute("SELECT rowid FROM award_text WHERE award_text MATCH ? LIMIT ?",
                           (phrase, MAX_KEYWORD_MATCHES + 1)).fetchall()
        if len(rows) > MAX_KEYWORD_MATCHES:
            raise Pass("keyword_too_broad")
        ids.update(r[0] for r in rows)
    return ids


def _where(filters: dict[str, Any], fts: sqlite3.Connection) -> tuple[list[str], list[Any], set[int] | None, list[str]]:
    unknown = set(filters) - SUPPORTED_FILTERS
    if unknown:
        raise Pass("filter_" + sorted(unknown)[0])
    where: list[str] = []
    args: list[Any] = []
    group = _group(filters.get("award_type_codes"))
    if group == "idvs":
        where.append("a.award_or_idv_flag = 'IDV'")
    elif group == "contracts":
        where.append("a.award_or_idv_flag = 'AWARD'")
    else:
        where.append("a.award_type_code IN (" + ",".join("?" * len(filters["award_type_codes"])) + ")")
        args += filters["award_type_codes"]

    for ag in filters.get("agencies") or []:
        if set(ag) - {"type", "tier", "name", "toptier_name"} or ag.get("type") not in ("awarding", "funding"):
            raise Pass("agency_shape")
        prefix = "awarding" if ag["type"] == "awarding" else "funding"
        if ag.get("tier") == "toptier":
            where.append(f"a.{prefix}_agency_name = ?")
            args.append(ag["name"])
        elif ag.get("tier") == "subtier":
            where.append(f"a.{prefix}_sub_agency_name = ?")
            args.append(ag["name"])
            if ag.get("toptier_name"):
                where.append(f"a.{prefix}_agency_name = ?")
                args.append(ag["toptier_name"])
        else:
            raise Pass("agency_tier")

    terms = filters.get("recipient_search_text")
    if terms:
        ors = []
        for t in terms:
            if t.startswith('"') and t.endswith('"'):
                raise Pass("recipient_exact")
            up = t.upper()
            ors.append("(upper(a.recipient_name) LIKE ? OR upper(a.recipient_parent_name) LIKE ? "
                       "OR a.recipient_uei LIKE ? OR a.recipient_duns LIKE ? "
                       "OR a.recipient_parent_uei LIKE ? OR a.recipient_parent_duns LIKE ?)")
            args += [f"%{up}%", f"%{up}%", f"{up}%", f"{up}%", f"{up}%", f"{up}%"]
        where.append("(" + " OR ".join(ors) + ")")

    ids = filters.get("award_ids")
    if ids:
        for v in ids:
            if v.startswith('"'):
                raise Pass("award_id_quoted")
        where.append("upper(a.award_id_piid) IN (" + ",".join("?" * len(ids)) + ")")
        args += [v.upper() for v in ids]

    for key, col in (("set_aside_type_codes", "type_of_set_aside_code"),
                     ("extent_competed_type_codes", "extent_competed_code"),
                     ("contract_pricing_type_codes", "type_of_contract_pricing_code")):
        vals = filters.get(key)
        if vals:
            where.append(f"a.{col} IN (" + ",".join("?" * len(vals)) + ")")
            args += list(vals)

    naics = filters.get("naics_codes")
    if naics:
        if not isinstance(naics, list):
            raise Pass("naics_shape")
        where.append("(" + " OR ".join("a.naics_code LIKE ?" for _ in naics) + ")")
        args += [f"{c}%" for c in naics]
    psc = filters.get("psc_codes")
    if psc:
        if not isinstance(psc, list):
            raise Pass("psc_shape")
        where.append("a.product_or_service_code IN (" + ",".join("?" * len(psc)) + ")")
        args += list(psc)

    for p in filters.get("time_period") or []:
        if len(filters["time_period"]) > 1:
            raise Pass("many_periods")
        start = p.get("start_date") or "2007-10-01"
        end = p.get("end_date") or "2099-12-31"
        dt = p.get("date_type")
        if dt is None:
            where.append("a.action_date >= ? AND a.award_first_action_date <= ?")
            args += [start, end]
        elif dt == "action_date":
            where.append("a.action_date BETWEEN ? AND ?")
            args += [start, end]
        elif dt in ("date_signed", "new_awards_only"):
            raise Pass("date_type_" + dt)  # upstream counts differ (tested 2026-12-18); not copied yet
        elif dt == "last_modified_date":
            where.append("CAST(a.last_modified_date AS DATE) BETWEEN ? AND ?")
            args += [start, end]
        else:
            raise Pass("date_type")

    for b in filters.get("award_amounts") or []:
        if len(filters["award_amounts"]) > 1:
            raise Pass("many_amounts")
        if b.get("lower_bound") is not None:
            where.append("a.total_dollars_obligated >= ?")
            args.append(b["lower_bound"])
        if b.get("upper_bound") is not None:
            where.append("a.total_dollars_obligated <= ?")
            args.append(b["upper_bound"])

    for loc in filters.get("place_of_performance_locations") or []:
        if len(filters["place_of_performance_locations"]) > 1 or set(loc) - {"country", "state"}:
            raise Pass("pop_shape")
        if loc.get("country"):
            where.append("a.primary_place_of_performance_country_code = ?")
            args.append(loc["country"].upper())
        if loc.get("state"):
            where.append("a.primary_place_of_performance_state_code = ?")
            args.append(loc["state"].upper())

    rowids = None
    if filters.get("keywords"):
        words = filters["keywords"]
        rowids = _keyword_rowids(fts, words)
        piid_or = " OR ".join("upper(a.award_id_piid) LIKE ?" for _ in words)
        args_kw = [w.upper() + "%" for w in words]
        return where, args, rowids, [piid_or, *args_kw]  # type: ignore[list-item]
    return where, args, rowids, []


def _from_where(db: Any, filters: dict[str, Any], fts: sqlite3.Connection) -> tuple[str, list[Any]]:
    where, args, rowids, kw = _where(filters, fts)
    if rowids is not None:
        db.execute("CREATE OR REPLACE TEMP TABLE kw_ids (award_rowid BIGINT)")
        if rowids:
            db.executemany("INSERT INTO kw_ids VALUES (?)", [(r,) for r in rowids])
        piid_or = kw[0]
        where.append(f"(a.award_rowid IN (SELECT award_rowid FROM kw_ids) OR {piid_or})")
        args += kw[1:]
    sql = " FROM awards a WHERE " + " AND ".join(where or ["TRUE"])
    return sql, args


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

AWARD_FIELDS = {
    "Award ID": ("award_id_piid", None),
    "Recipient Name": ("recipient_name", None),
    "Recipient UEI": ("recipient_uei", None),
    "Description": ("prime_award_base_transaction_description", None),
    "Awarding Agency": ("awarding_agency_name", None),
    "Awarding Sub Agency": ("awarding_sub_agency_name", None),
    "Funding Agency": ("funding_agency_name", None),
    "Funding Sub Agency": ("funding_sub_agency_name", None),
    "Award Amount": ("total_dollars_obligated", _money),
    "Total Outlays": ("total_outlayed_amount_for_overall_award", _money),
    "Contract Award Type": ("award_type", None),
    "Start Date": ("period_of_performance_start_date", _day),
    "End Date": ("period_of_performance_current_end_date", _day),
    "Last Date to Order": ("ordering_period_end_date", _day),
    "generated_internal_id": ("contract_award_unique_key", None),
    "Last Modified Date": ("last_modified_date", _stamp),
}
SORTABLE = {"Award ID", "Recipient Name", "Award Amount", "Start Date", "End Date", "Last Date to Order",
            "Awarding Agency", "Awarding Sub Agency", "Funding Agency", "Description", "Contract Award Type",
            "Last Modified Date", "Total Outlays"}


def spending_by_award(body: dict[str, Any]) -> dict[str, Any]:
    if body.get("subawards") or body.get("spending_level") not in (None, "awards"):
        raise Pass("subawards")
    if set(body) - {"subawards", "limit", "page", "sort", "order", "filters", "fields", "spending_level"}:
        raise Pass("body_keys")
    filters = body.get("filters") or {}
    _check_window(filters)
    fields = body.get("fields") or []
    for f in fields:
        if f not in AWARD_FIELDS and f not in ("NAICS", "PSC"):
            raise Pass("field_" + f)
    sort = body.get("sort") or "Award Amount"
    if sort not in SORTABLE:
        raise Pass("sort_" + sort)
    order = "ASC" if body.get("order") == "asc" else "DESC"
    limit = int(body.get("limit") or 10)
    page = int(body.get("page") or 1)
    db, fts = _connections()
    frm, args = _from_where(db, filters, fts)
    col = AWARD_FIELDS[sort][0]
    rows = db.execute(
        "SELECT a.*" + frm + f" ORDER BY a.\"{col}\" {order} NULLS LAST, a.contract_award_unique_key {order} "
        "LIMIT ? OFFSET ?", [*args, limit + 1, (page - 1) * limit]).fetchall()
    names = [d[0] for d in db.description]
    has_next = len(rows) > limit
    rows = rows[:limit]
    results = []
    for r in rows:
        row = dict(zip(names, r))
        out: dict[str, Any] = {"internal_id": None}
        for f in fields:
            if f == "NAICS":
                out[f] = _code_desc(row["naics_code"], row["naics_description"])
            elif f == "PSC":
                out[f] = _code_desc(row["product_or_service_code"], row["product_or_service_code_description"])
            else:
                c, conv = AWARD_FIELDS[f]
                out[f] = conv(row[c]) if conv else row[c]
        out["awarding_agency_id"] = _toptier_id(row["awarding_agency_name"])
        out["agency_slug"] = _slug(row["awarding_agency_name"])
        results.append(out)
    last_sort = None
    if has_next and rows:
        last = dict(zip(names, rows[-1]))[col]
        if sort in ("Award Amount", "Total Outlays") and last is not None:
            last_sort = str(int(round(float(last) * 100)))
        else:
            last_sort = str(last)
    return {
        "spending_level": "awards",
        "limit": limit,
        "results": results,
        "page_metadata": {"page": page, "hasNext": has_next, "last_record_unique_id": None,
                          "last_record_sort_value": last_sort if has_next else "None"},
        "messages": [SEARCH_MESSAGE],
    }


def spending_by_award_count(body: dict[str, Any]) -> dict[str, Any]:
    filters = dict(body.get("filters") or {})
    if set(body) - {"filters", "subawards", "spending_level"} or body.get("subawards"):
        raise Pass("body_keys")
    if "award_type_codes" in filters:
        raise Pass("count_with_type")  # the tools count across all groups
    # Assistance counts are known to be zero only when a filter exists solely on contracts:
    # a PIID lookup, or a NAICS / PSC / set-aside / competition / pricing filter.
    contract_only = {"award_ids", "naics_codes", "psc_codes", "set_aside_type_codes",
                     "extent_competed_type_codes", "contract_pricing_type_codes"}
    if not contract_only & set(k for k, v in filters.items() if v):
        raise Pass("count_includes_assistance")
    _check_window(filters)
    db, fts = _connections()
    counts = {}
    for group, codes in (("contracts", CONTRACT_CODES), ("idvs", IDV_CODES)):
        frm, args = _from_where(db, {**filters, "award_type_codes": codes}, fts)
        counts[group] = db.execute("SELECT count(*)" + frm, args).fetchone()[0]
    # A PIID-shaped id never names a grant, loan or other assistance award (those use FAIN/URI).
    return {
        "results": {"contracts": counts["contracts"], "direct_payments": 0, "grants": 0, "idvs": counts["idvs"],
                    "loans": 0, "other": 0},
        "spending_level": "awards",
        "messages": [SEARCH_MESSAGE],
    }


def transactions(body: dict[str, Any]) -> dict[str, Any]:
    award_id = body.get("award_id")
    if not isinstance(award_id, str) or not award_id.startswith(("CONT_AWD_", "CONT_IDV_")):
        raise Pass("award_id_form")
    sort = body.get("sort") or "action_date"
    sort_cols = {"action_date": "action_date", "modification_number": "modification_number",
                 "federal_action_obligation": "federal_action_obligation"}
    if sort not in sort_cols:
        raise Pass("tx_sort")
    order = "DESC" if body.get("order") == "desc" else "ASC"
    limit = int(body.get("limit") or 10)
    page = int(body.get("page") or 1)
    db, _ = _connections()
    found = db.execute("SELECT count(*) FROM awards WHERE contract_award_unique_key = ?", [award_id]).fetchone()[0]
    if not found:
        raise Pass("award_not_in_copy")
    first = db.execute("SELECT min(action_date) FROM tx WHERE contract_award_unique_key = ?", [award_id]).fetchone()[0]
    cov = (SNAP.manifest or {}).get("coverage_start")
    if cov and first is not None and str(first) <= cov:
        raise Pass("award_older_than_copy")
    rows = db.execute(
        f"SELECT * FROM tx WHERE contract_award_unique_key = ? ORDER BY \"{sort_cols[sort]}\" {order}, "
        f"modification_number {order}, contract_transaction_unique_key {order} LIMIT ? OFFSET ?",
        [award_id, limit + 1, (page - 1) * limit]).fetchall()
    names = [d[0] for d in db.description]
    has_next = len(rows) > limit
    out = []
    for r in rows[:limit]:
        t = dict(zip(names, r))
        is_idv = t["award_or_idv_flag"] == "IDV"
        out.append({
            "id": "CONT_TX_" + t["contract_transaction_unique_key"],
            "type": ("IDV_" + t["idv_type_code"]) if is_idv and t["idv_type_code"] else t["award_type_code"],
            "type_description": t["idv_type"] if is_idv else t["award_type"],
            "action_date": _day(t["action_date"]),
            "action_type": t["action_type_code"],
            "action_type_description": t["action_type"],
            "modification_number": t["modification_number"],
            "description": t["transaction_description"],
            "federal_action_obligation": _money(t["federal_action_obligation"]),
            "face_value_loan_guarantee": 0.0,
            "original_loan_subsidy_cost": 0.0,
        })
    return {
        "page_metadata": {"page": page, "next": page + 1 if has_next else None,
                          "previous": page - 1 if page > 1 else None, "hasNext": has_next,
                          "hasPrevious": page > 1},
        "results": out,
    }


_IDV_KEY = re.compile(r"^CONT_IDV_(.+)_([0-9A-Z]{4})$")
CHILD_SORTS = {"period_of_performance_start_date", "period_of_performance_current_end_date", "last_date_to_order",
               "obligated_amount", "piid", "description", "award_type", "funding_agency"}
CHILD_SORT_COLS = {"period_of_performance_start_date": "period_of_performance_start_date",
                   "period_of_performance_current_end_date": "period_of_performance_current_end_date",
                   "last_date_to_order": "ordering_period_end_date", "obligated_amount": "total_dollars_obligated",
                   "piid": "award_id_piid", "description": "prime_award_base_transaction_description",
                   "award_type": "award_type", "funding_agency": "funding_agency_name"}


def idv_awards(body: dict[str, Any]) -> dict[str, Any]:
    award_id = body.get("award_id")
    m = _IDV_KEY.match(award_id) if isinstance(award_id, str) else None
    if not m:
        raise Pass("idv_id_form")
    if not (SNAP.manifest or {}).get("complete"):
        raise Pass("needs_all_years")
    kind = body.get("type") or "child_awards"
    sort = body.get("sort") or "period_of_performance_start_date"
    if sort not in CHILD_SORTS:
        raise Pass("child_sort")
    order = "ASC" if body.get("order") == "asc" else "DESC"
    limit = int(body.get("limit") or 10)
    page = int(body.get("page") or 1)
    piid, agency = m.group(1), m.group(2)
    db, _ = _connections()
    if not db.execute("SELECT count(*) FROM awards WHERE contract_award_unique_key = ?", [award_id]).fetchone()[0]:
        raise Pass("idv_not_in_copy")
    if kind == "child_awards":
        cond, args = "a.parent_award_id_piid = ? AND a.parent_award_agency_id = ? AND a.award_or_idv_flag = 'AWARD'", [piid, agency]
    elif kind == "child_idvs":
        cond, args = "a.parent_award_id_piid = ? AND a.parent_award_agency_id = ? AND a.award_or_idv_flag = 'IDV'", [piid, agency]
    elif kind == "grandchild_awards":
        cond = ("a.award_or_idv_flag = 'AWARD' AND (a.parent_award_id_piid, a.parent_award_agency_id) IN ("
                "SELECT award_id_piid, awarding_sub_agency_code FROM awards WHERE parent_award_id_piid = ? "
                "AND parent_award_agency_id = ? AND award_or_idv_flag = 'IDV')")
        args = [piid, agency]
    else:
        raise Pass("child_type")
    col = CHILD_SORT_COLS[sort]
    rows = db.execute(f"SELECT a.* FROM awards a WHERE {cond} ORDER BY a.\"{col}\" {order} NULLS LAST, "
                      f"a.contract_award_unique_key {order} LIMIT ? OFFSET ?",
                      [*args, limit + 1, (page - 1) * limit]).fetchall()
    names = [d[0] for d in db.description]
    has_next = len(rows) > limit
    out = []
    for r in rows[:limit]:
        a = dict(zip(names, r))
        is_idv = a["award_or_idv_flag"] == "IDV"
        out.append({
            "award_id": None,
            "award_type": a["idv_type"] if is_idv else a["award_type"],
            "description": a["prime_award_base_transaction_description"],
            "funding_agency": a["funding_agency_name"],
            "awarding_agency": a["awarding_agency_name"],
            "funding_agency_id": None,
            "awarding_agency_id": None,
            "generated_unique_award_id": a["contract_award_unique_key"],
            "last_date_to_order": _day(a["ordering_period_end_date"]),
            "obligated_amount": _money(a["total_dollars_obligated"]),
            "period_of_performance_current_end_date": _day(a["period_of_performance_current_end_date"]),
            "period_of_performance_start_date": _day(a["period_of_performance_start_date"]),
            "piid": a["award_id_piid"],
            "funding_agency_slug": _slug(a["funding_agency_name"]),
            "awarding_agency_slug": _slug(a["awarding_agency_name"]),
        })
    return {
        "results": out,
        "page_metadata": {"page": page, "next": page + 1 if has_next else None,
                          "previous": page - 1 if page > 1 else None, "hasNext": has_next,
                          "hasPrevious": page > 1},
    }


def _recipient_hash(uei: str | None, duns: str | None, has_parent: bool) -> str | None:
    import hashlib
    import uuid
    if uei:
        key = "uei-" + uei
    elif duns:
        key = "duns-" + duns
    else:
        return None
    return str(uuid.UUID(hashlib.md5(key.upper().encode()).hexdigest())) + ("-C" if has_parent else "-R")


def idv_activity(body: dict[str, Any]) -> dict[str, Any]:
    award_id = body.get("award_id")
    m = _IDV_KEY.match(award_id) if isinstance(award_id, str) else None
    if not m:
        raise Pass("idv_id_form")
    if not (SNAP.manifest or {}).get("complete"):
        raise Pass("needs_all_years")
    if set(body) - {"award_id", "hide_edge_cases", "limit", "page"}:
        raise Pass("body_keys")
    limit = int(body.get("limit") or 10)
    page = int(body.get("page") or 1)
    piid, agency = m.group(1), m.group(2)
    db, _ = _connections()
    if not db.execute("SELECT count(*) FROM awards WHERE contract_award_unique_key = ?", [award_id]).fetchone()[0]:
        raise Pass("idv_not_in_copy")
    edge = ("AND a.total_dollars_obligated IS NOT NULL AND a.base_and_all_options_value IS NOT NULL "
            "AND a.period_of_performance_potential_end_date IS NOT NULL") if body.get("hide_edge_cases") else ""
    base = f"""
      WITH kids AS (
        SELECT a.*, FALSE AS grandchild, ? AS parent_key FROM awards a
        WHERE a.parent_award_id_piid = ? AND a.parent_award_agency_id = ? AND a.award_or_idv_flag = 'AWARD' {edge}
        UNION ALL
        SELECT a.*, TRUE AS grandchild, p.contract_award_unique_key AS parent_key FROM awards a
        JOIN awards p ON a.parent_award_id_piid = p.award_id_piid AND a.parent_award_agency_id = p.awarding_sub_agency_code
        WHERE p.parent_award_id_piid = ? AND p.parent_award_agency_id = ? AND p.award_or_idv_flag = 'IDV'
          AND a.award_or_idv_flag = 'AWARD' {edge}
      )"""
    args = [award_id, piid, agency, piid, agency]
    total = db.execute(base + " SELECT count(*) FROM kids", args).fetchone()[0]
    rows = db.execute(base + " SELECT * FROM kids ORDER BY total_dollars_obligated DESC NULLS LAST, "
                      "contract_award_unique_key DESC LIMIT ? OFFSET ?", [*args, limit, (page - 1) * limit]).fetchall()
    names = [d[0] for d in db.description]
    out = []
    for r in rows:
        a = dict(zip(names, r))
        parent_key = a["parent_key"]
        pm = _IDV_KEY.match(parent_key or "")
        out.append({
            "award_id": None,
            "awarding_agency": a["awarding_agency_name"],
            "awarding_agency_id": None,
            "generated_unique_award_id": a["contract_award_unique_key"],
            "period_of_performance_potential_end_date": (str(a["period_of_performance_potential_end_date"])[:10] + " 00:00:00")
            if a["period_of_performance_potential_end_date"] is not None else None,
            "parent_award_id": None,
            "parent_generated_unique_award_id": parent_key,
            "parent_award_piid": pm.group(1) if pm else a["parent_award_id_piid"],
            "obligated_amount": _money(a["total_dollars_obligated"]),
            "awarded_amount": _money(a["base_and_all_options_value"]),
            "period_of_performance_start_date": _day(a["period_of_performance_start_date"]),
            "piid": a["award_id_piid"],
            "recipient_name": a["recipient_name"],
            "recipient_id": _recipient_hash(a["recipient_uei"], a["recipient_duns"],
                                            bool(a["recipient_parent_uei"] or a["recipient_parent_duns"])),
            "grandchild": bool(a["grandchild"]),
            "awarding_agency_slug": _slug(a["awarding_agency_name"]),
        })
    has_next = page * limit < total
    return {
        "results": out,
        "page_metadata": {"page": page, "total": total, "limit": limit, "next": page + 1 if has_next else None,
                          "previous": page - 1 if page > 1 else None, "hasNext": has_next, "hasPrevious": page > 1},
    }


TX_FIELDS = {
    "Action Date": ("action_date", _day), "Mod": ("modification_number", None), "Award ID": ("award_id_piid", None),
    "Action Type": ("action_type_code", None), "Awarding Agency": ("awarding_agency_name", None),
    "Awarding Sub Agency": ("awarding_sub_agency_name", None), "Recipient Name": ("recipient_name", None),
    "Transaction Amount": ("federal_action_obligation", _money),
    "Transaction Description": ("transaction_description", None),
    "generated_internal_id": ("contract_award_unique_key", None),
}


def spending_by_transaction(body: dict[str, Any]) -> dict[str, Any]:
    if set(body) - {"filters", "fields", "sort", "order", "limit", "page"}:
        raise Pass("body_keys")
    filters = dict(body.get("filters") or {})
    if filters.get("keywords"):
        raise Pass("tx_keywords")  # transaction keyword rules differ; not copied yet
    _check_window(filters)
    fields = body.get("fields") or []
    for f in fields:
        if f not in TX_FIELDS and f != "internal_id":
            raise Pass("field_" + f)
    sort = body.get("sort") or "Transaction Amount"
    if sort not in TX_FIELDS:
        raise Pass("sort_" + sort)
    # Transactions are filtered on their own action date and fields, so swap the award table for tx.
    periods = filters.pop("time_period", None) or []
    db, fts = _connections()
    where, args, _rowids, _kw = _where(filters, fts)
    for p in periods:
        if len(periods) > 1 or p.get("date_type") not in (None, "action_date"):
            raise Pass("tx_period")
        where.append("a.action_date BETWEEN ? AND ?")
        args += [p.get("start_date") or "2007-10-01", p.get("end_date") or "2099-12-31"]
    if any("total_dollars_obligated" in w for w in where):
        raise Pass("tx_amounts")  # award_amounts on transactions bound the transaction amount upstream
    order = "ASC" if body.get("order") == "asc" else "DESC"
    limit = int(body.get("limit") or 10)
    page = int(body.get("page") or 1)
    col = TX_FIELDS[sort][0]
    rows = db.execute("SELECT a.* FROM tx a WHERE " + " AND ".join(where) +
                      f" ORDER BY a.\"{col}\" {order} NULLS LAST, a.contract_transaction_unique_key {order} LIMIT ? OFFSET ?",
                      [*args, limit + 1, (page - 1) * limit]).fetchall()
    names = [d[0] for d in db.description]
    has_next = len(rows) > limit
    out = []
    for r in rows[:limit]:
        t = dict(zip(names, r))
        row: dict[str, Any] = {}
        for f in fields:
            if f == "internal_id":
                row[f] = None
            else:
                c, conv = TX_FIELDS[f]
                row[f] = conv(t[c]) if conv else t[c]
        out.append(row)
    return {
        "limit": limit,
        "results": out,
        "page_metadata": {"page": page, "next": page + 1 if has_next else None,
                          "previous": page - 1 if page > 1 else None, "hasNext": has_next, "hasPrevious": page > 1},
        "messages": [SEARCH_MESSAGE],
    }


def last_updated(_params: dict[str, Any] | None) -> dict[str, Any]:
    m = SNAP.manifest or {}
    if not m.get("last_updated"):
        raise Pass("no_date")
    return {"last_updated": m["last_updated"]}


ROUTES = {
    ("POST", "/api/v2/search/spending_by_award/"): spending_by_award,
    ("POST", "/api/v2/search/spending_by_award_count/"): spending_by_award_count,
    ("POST", "/api/v2/transactions/"): transactions,
    ("POST", "/api/v2/idvs/awards/"): idv_awards,
    ("POST", "/api/v2/idvs/activity/"): idv_activity,
    ("POST", "/api/v2/search/spending_by_transaction/"): spending_by_transaction,
    ("GET", "/api/v2/awards/last_updated/"): last_updated,
}


def _answer_sync(method: str, path: str, params: Any, body: Any) -> dict[str, Any]:
    SNAP.refresh()
    if SNAP.disabled():
        return {"pass": "disabled"}
    if SNAP.manifest is None:
        return {"pass": "no_manifest"}
    fn = ROUTES.get((method, path))
    if fn is None:
        return {"pass": "endpoint"}
    try:
        answer = fn(body if method == "POST" else params)
    except Pass as p:
        return {"pass": str(p)}
    except (duckdb.Error, sqlite3.Error, ValueError, TypeError, KeyError) as e:
        return {"pass": "error_" + type(e).__name__}
    return {"answer": answer, "data_date": SNAP.manifest.get("data_date")}


async def answer(request: Request) -> JSONResponse:
    try:
        req = await request.json()
    except ValueError:
        return JSONResponse({"pass": "bad_json"})
    if not isinstance(req, dict):
        return JSONResponse({"pass": "bad_json"})
    loop = asyncio.get_running_loop()
    fut = loop.run_in_executor(_EXECUTOR, _answer_sync, str(req.get("method", "")).upper(), req.get("path"),
                               req.get("params"), req.get("body") or {})
    try:
        result = await asyncio.wait_for(fut, QUERY_SECONDS)
    except asyncio.TimeoutError:
        return JSONResponse({"pass": "timeout"})
    return JSONResponse(result)


async def health(_request: Request) -> JSONResponse:
    SNAP.refresh()
    m = SNAP.manifest or {}
    return JSONResponse({"ok": SNAP.manifest is not None, "data_date": m.get("data_date"),
                         "disabled": SNAP.disabled(), "release_sha": RELEASE_SHA,
                         "coverage_start": m.get("coverage_start"), "coverage_end": m.get("coverage_end"),
                         "complete": bool(m.get("complete"))})


app = Starlette(routes=[Route("/answer", answer, methods=["POST"]), Route("/health", health, methods=["GET"])])
