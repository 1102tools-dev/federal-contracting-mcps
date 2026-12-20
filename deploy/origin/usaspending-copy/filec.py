"""File C (award financial) answers: /api/v2/awards/funding/ and award detail's account sums, from build_filec.py's file.

Used by server.py only when USASPENDING_FILEC_DB names the file; without it nothing here runs. Each answer must be
exactly what USAspending returns (usaspending-api awards/v2/views/funding.py and awards/v2/data_layer/orm.py
fetch_account_details_award / fetch_total_outlays), otherwise Pass and the caller asks USAspending.

Freshness: the file is checked against USAspending's own submission records (<ref>/filec_submissions.json, written by
ref_snapshot.py --only filec: the revealed submission windows and every agency's publication dates). An award is
answered only when
  - the snapshot is under SNAPSHOT_MAX_HOURS old and the file holds every fiscal year from FY2017 to the newest
    revealed window's,
  - no agency that reported rows for the award, nor its awarding or funding agency, has a revealed submission the file
    lacks or that was published again since (build_filec.status),
  - the award has rows in the file (rows that are all zero are not in the download but live lists them; set
    USASPENDING_FILEC_EMPTY=answer to answer "no rows" anyway) and no File C row elsewhere shares its PIID (+ parent
    PIID), FAIN or URI unlinked or linked to another award (a row USAspending may link to it later),
  - the award's agencies in the contracts (or assistance) copy are the ones its File C rows name.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time
from decimal import Decimal
from typing import Any, Callable

import duckdb

import build_filec

DB_PATH = os.environ.get("USASPENDING_FILEC_DB") or ""
SNAPSHOT_MAX_HOURS = float(os.environ.get("USASPENDING_FILEC_SNAPSHOT_MAX_HOURS", "24"))
ANSWER_EMPTY = os.environ.get("USASPENDING_FILEC_EMPTY", "") == "answer"
REF_DIR = ""  # set by server.py: <USASPENDING_COPY_DIR>/ref
SNAPSHOT_NAME = "filec_submissions.json"
RECHECK_SECONDS = 5.0
MAX_ROWS = 20_000  # an award with more File C rows than this passes (sorted in Python)


class Pass(Exception):
    """Replaced by server.Pass when server.py imports this module."""


_LOCK = threading.Lock()
_STATE: dict[str, Any] = {"checked": 0.0, "key": None, "status": None, "meta": None, "snapshot": None,
                          "error": None}
_TLS = threading.local()


def enabled() -> bool:
    return bool(DB_PATH)


def _stat(path: str) -> tuple | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def _snapshot_path() -> str:
    return os.path.join(REF_DIR, SNAPSHOT_NAME)


def version() -> Any:
    """What a cached answer depends on: the file, the snapshot and the hour (the snapshot ages out)."""
    if not DB_PATH:
        return None
    return (_stat(DB_PATH), _stat(_snapshot_path()), int(time.time() // 3600))


def _connection() -> Any:
    st = _stat(DB_PATH)
    if st is None:
        raise Pass("filec_missing")
    if getattr(_TLS, "stat", None) != st:
        old = getattr(_TLS, "con", None)
        try:
            old and old.close()
        except Exception:
            pass
        _TLS.con = duckdb.connect(DB_PATH, read_only=True, config={"threads": 1})
        _TLS.stat = st
    return _TLS.con


def ready() -> tuple[Any, dict[str, Any]]:
    """(connection, status) for the current file and snapshot, or Pass."""
    if not DB_PATH:
        raise Pass("filec_off")
    con = _connection()
    key = (_TLS.stat, _stat(_snapshot_path()))
    with _LOCK:
        cached = _STATE["status"] if _STATE["key"] == key else None
        snap, meta = _STATE["snapshot"], _STATE["meta"]
    if cached is None:
        try:
            meta = build_filec.read_meta(con)
            subs = con.execute("SELECT * FROM fc_sub").fetchall()
        except (duckdb.Error, ValueError) as e:
            with _LOCK:
                _STATE["error"] = type(e).__name__
            raise Pass("filec_unreadable")
        if meta.get("schema") != build_filec.SCHEMA:
            raise Pass("filec_schema")
        try:
            with open(_snapshot_path()) as f:
                snap = json.load(f)
            if not isinstance(snap, dict):
                raise ValueError("not an object")
        except (OSError, ValueError):
            raise Pass("filec_no_snapshot")
        cached = build_filec.status(build_filec.file_subs(subs), snap, meta.get("fiscal_years"))
        with _LOCK:
            _STATE.update(key=key, status=cached, meta=meta, snapshot=snap, error=None)
    try:
        fetched = dt.datetime.fromisoformat(str(snap.get("fetched_at")))
    except ValueError:
        raise Pass("filec_no_snapshot") from None
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=dt.timezone.utc)
    age = (dt.datetime.now(dt.timezone.utc) - fetched).total_seconds() / 3600
    if not 0 <= age <= SNAPSHOT_MAX_HOURS:
        raise Pass("filec_snapshot_old")
    if cached["missing_fys"] or cached["newest_fy"] is None:
        raise Pass("filec_missing_fy")
    return con, cached


def published_toptiers() -> tuple[set[str], set[str]]:
    """(toptier codes, normalized names) of the agencies in the snapshot's publish dates: live's
    vw_published_dabs_toptier_agency (agencies with a submission in a revealed window), which decides award detail's
    has_agency_page and agency slugs. Pass unless the snapshot is fresh (ready())."""
    ready()
    with _LOCK:
        snap = _STATE["snapshot"] or {}
    codes, names = set(), set()
    for rows in (snap.get("publish_dates") or {}).values():
        for r in rows or []:
            if r.get("toptier_code"):
                codes.add(str(r["toptier_code"]))
            if r.get("agency_name"):
                names.add(build_filec.norm(r["agency_name"]))
    if not names:
        raise Pass("filec_no_publish_dates")
    return codes, names


def health() -> dict[str, Any]:
    if not DB_PATH:
        return {"enabled": False}
    out: dict[str, Any] = {"enabled": True, "present": _stat(DB_PATH) is not None}
    try:
        _con, st = ready()
        out.update(ready=True, stale_agencies=len(st["stale"]), refetch_fys=st["refetch_fys"])
    except Pass as p:
        out.update(ready=False, reason=str(p))
    with _LOCK:
        meta = _STATE["meta"] or {}
        out.update(error=_STATE["error"], fiscal_years=meta.get("fiscal_years"), built_at=meta.get("built_at"),
                   snapshot_fetched_at=(_STATE["snapshot"] or {}).get("fetched_at"))
    return out


ROW_COLS = ("reporting_agency_name", "reporting_fiscal_year", "reporting_fiscal_period", "reporting_fiscal_quarter",
            "quarterly", "federal_account_symbol", "federal_account_name", "agency_identifier_code",
            "main_account_code", "program_activity_code", "program_activity_name", "object_class_code",
            "object_class_name", "disaster_emergency_fund_code", "disaster_emergency_fund_name",
            "transaction_obligated_amount", "gross_outlay_amount", "ussgl487200", "ussgl497200",
            "awarding_agency_code", "funding_agency_code", "award_id_piid", "parent_award_id_piid", "award_id_fain",
            "award_id_uri")
KEY_RE = re.compile(r"(CONT_(?:AWD|IDV)|ASST_(?:NON|AGG))_\S+")


def award_rows(award_id: str, award_info: Callable[[str, list[dict]], dict[str, Any]],
               toptier_by_code: dict[str, str]) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """The award's File C rows, its agencies ({"awarding", "funding"} toptier names) and the status, after every
    check in the module docstring; otherwise Pass."""
    if not isinstance(award_id, str) or not KEY_RE.fullmatch(award_id):
        raise Pass("award_id_form")
    con, st = ready()
    cols = ", ".join(ROW_COLS)
    got = con.execute(f"SELECT {cols} FROM fc WHERE award_unique_key = ? LIMIT {MAX_ROWS + 1}", [award_id]).fetchall()
    if len(got) > MAX_ROWS:
        raise Pass("filec_too_many_rows")
    rows = [dict(zip(ROW_COLS, r)) for r in got]
    info = award_info(award_id, rows)  # raises Pass when the copy does not hold the award
    # Rows that USAspending could link to this award but has not (or has linked to another award).
    piid, parent, fain, uri = info.get("piid"), info.get("parent_piid"), info.get("fain"), info.get("uri")
    checks = []
    if piid:
        checks.append(("piid", piid))
    for kind, v in (("fain", fain), ("uri", uri)):
        if v:
            checks.append((kind, v))
    for kind, v in checks:
        for par, key in con.execute("SELECT parent, award_unique_key FROM fc_ids WHERE kind = ? AND id = ?",
                                    [kind, v]).fetchall():
            if key == award_id:
                continue
            if key is None or kind != "piid" or (par or None) == (parent or None):
                raise Pass("filec_shared_id")
    stale = st["stale"]
    agencies = {build_filec.norm(r["reporting_agency_name"]) for r in rows}
    agencies |= {build_filec.norm(n) for n in (info.get("awarding"), info.get("funding")) if n}
    if agencies & set(stale):
        raise Pass("filec_agency_stale")
    if not rows and not ANSWER_EMPTY:
        raise Pass("filec_no_rows")
    # The agencies USAspending names come from the award; its File C rows (as of the download) must agree.
    for r in rows:
        for code_col, kind in (("awarding_agency_code", "awarding"), ("funding_agency_code", "funding")):
            code = r[code_col]
            want = info.get(kind)
            have = toptier_by_code.get(code) if code else None
            if build_filec.norm(have) != build_filec.norm(want) or (want is None) != (code is None):
                raise Pass("filec_agency_changed")
    return rows, info, st


def _money(v: Any) -> float | None:
    return None if v is None else float(v)


def _revealed(r: dict[str, Any], st: dict[str, Any]) -> bool:
    return (r["reporting_fiscal_year"], r["reporting_fiscal_period"], bool(r["quarterly"])) in st["windows"]


# /api/v2/awards/funding/ sort fields (SORTABLE_COLUMNS): row columns, text or number. Postgres ORDER BY with one
# direction for every column, NULLS LAST ascending and NULLS FIRST descending; no tie-breaker.
SORTS = {
    "account_title": [("federal_account_name", "text")],
    "awarding_agency_name": [("awarding_agency_name", "text")],
    "disaster_emergency_fund_code": [("disaster_emergency_fund_code", "text")],
    "federal_account": [("federal_account_symbol", "text")],
    "funding_agency_name": [("funding_agency_name", "text")],
    "gross_outlay_amount": [("gross_outlay_amount", "num")],
    "object_class": [("object_class_code", "text"), ("object_class_name", "text")],
    "program_activity": [("program_activity_code", "text"), ("program_activity_name", "text")],
    "reporting_fiscal_date": [("reporting_fiscal_year", "num"), ("reporting_fiscal_period", "num")],
    "transaction_obligated_amount": [("transaction_obligated_amount", "num")],
}
DEFAULT_SORT = "federal_account"
BODY_KEYS = {"award_id", "limit", "page", "sort", "order"}


def _int(v: Any, default: int, lo: int, hi: int | None, what: str) -> int:
    if v is None:
        return default
    if not isinstance(v, int) or isinstance(v, bool) or v < lo or (hi is not None and v > hi):
        raise Pass(f"{what}_value")
    return v


def collation_safe(a: str, b: str) -> bool:
    """True when every usual Postgres collation orders two different texts as a byte comparison does: ASCII, the same
    order upper-cased, and a first difference (upper-cased) between letters or digits, or a prefix extended by one."""
    if not (a.isascii() and b.isascii()) or a.upper() == b.upper() or (a < b) != (a.upper() < b.upper()):
        return False
    ua, ub = a.upper(), b.upper()
    n = min(len(ua), len(ub))
    i = next((k for k in range(n) if ua[k] != ub[k]), n)
    if i == n:
        return any(c.isalnum() for c in (ua[n:] or ub[n:]))
    return ua[i].isalnum() and ub[i].isalnum()


def _sort_key(cols: list[tuple[str, str]]) -> Callable[[dict[str, Any]], tuple]:
    def key(r: dict[str, Any]) -> tuple:
        out = []
        for c, _kind in cols:
            v = r[c]
            out.append((v is None, v if v is not None else 0))
        return tuple(out)
    return key


def funding(body: Any, award_info: Callable, toptier_by_code: dict[str, str], slug: Callable[[str | None], Any]
            ) -> dict[str, Any]:
    """POST /api/v2/awards/funding/ (get_award_funding)."""
    if not isinstance(body, dict) or set(body) - BODY_KEYS:
        raise Pass("funding_body")
    award_id = body.get("award_id")
    if not isinstance(award_id, str):
        raise Pass("award_id_form")  # a numeric (internal) id: no file carries it
    limit = _int(body.get("limit"), 10, 1, 100, "limit")
    page = _int(body.get("page"), 1, 1, None, "page")
    sort = body.get("sort", DEFAULT_SORT)
    order = body.get("order", "desc")
    if sort not in SORTS or order not in ("asc", "desc"):
        raise Pass("funding_sort")
    rows, info, st = award_rows(award_id, award_info, toptier_by_code)
    if any(not _revealed(r, st) for r in rows):
        raise Pass("filec_unrevealed_rows")  # live shows a submission only once its window is revealed
    for r in rows:
        r["awarding_agency_name"], r["funding_agency_name"] = info.get("awarding"), info.get("funding")
    cols = SORTS[sort]
    rows.sort(key=_sort_key(cols), reverse=order == "desc")
    key = _sort_key(cols)
    for x, y in zip(rows, rows[1:]):
        for c, kind in cols:
            a, b = x[c], y[c]
            if a == b:
                continue
            if kind == "text" and a is not None and b is not None and not collation_safe(min(a, b), max(a, b)):
                raise Pass("funding_collation")
            break
    offset = (page - 1) * limit
    window = rows[max(offset - 1, 0):offset + limit + 1]
    if any(key(a) == key(b) for a, b in zip(window, window[1:])):
        raise Pass("sort_ties")  # live orders equal values as its query plan happens to
    page_rows = rows[offset:offset + limit]
    out = []
    for r in page_rows:
        out.append({
            "transaction_obligated_amount": _money(r["transaction_obligated_amount"]),
            "gross_outlay_amount": _money(r["gross_outlay_amount"]),
            "disaster_emergency_fund_code": r["disaster_emergency_fund_code"],
            "federal_account": r["federal_account_symbol"],
            "account_title": r["federal_account_name"],
            "funding_agency_name": r["funding_agency_name"],
            "funding_agency_id": None,  # USAspending's internal agency ids: in no file
            "funding_toptier_agency_id": None,
            "awarding_agency_name": r["awarding_agency_name"],
            "awarding_agency_id": None,
            "awarding_toptier_agency_id": None,
            "object_class": r["object_class_code"],
            "object_class_name": r["object_class_name"],
            "program_activity_code": r["program_activity_code"],
            "program_activity_name": r["program_activity_name"],
            "reporting_fiscal_year": r["reporting_fiscal_year"],
            "reporting_fiscal_quarter": r["reporting_fiscal_quarter"],
            "reporting_fiscal_month": r["reporting_fiscal_period"],
            "is_quarterly_submission": bool(r["quarterly"]),
            "awarding_agency_slug": slug(r["awarding_agency_name"]),
            "funding_agency_slug": slug(r["funding_agency_name"]),
        })
    has_next = len(rows) > offset + limit
    return {"results": out, "page_metadata": {"page": page, "next": page + 1 if has_next else None,
                                              "previous": page - 1 if page > 1 else None, "hasNext": has_next,
                                              "hasPrevious": page > 1}}


def _num(v: Any) -> Decimal:
    return v if v is not None else Decimal(0)


def account_details(award_id: str, award_info: Callable, toptier_by_code: dict[str, str]) -> dict[str, Any]:
    """Award detail's File C fields: total_account_outlay, total_account_obligation, account_outlays_by_defc,
    account_obligations_by_defc and total_outlay (fetch_account_details_award and fetch_total_outlays). Obligations
    sum every submission (no reveal filter there); outlays only each agency's final submission of each fiscal year
    (is_final_balances_for_fy)."""
    rows, _info, st = award_rows(award_id, award_info, toptier_by_code)
    finals = st["finals"]
    if {build_filec.norm(r["reporting_agency_name"]) for r in rows} & st["ambiguous"]:
        raise Pass("filec_final_unknown")

    def is_final(r: dict[str, Any]) -> bool:
        f = finals.get((build_filec.norm(r["reporting_agency_name"]), r["reporting_fiscal_year"]))
        return f == (r["reporting_fiscal_period"], bool(r["quarterly"]))

    def outlay(r: dict[str, Any]) -> Decimal:
        return _num(r["gross_outlay_amount"]) + _num(r["ussgl487200"]) + _num(r["ussgl497200"])

    by_code: dict[str, list[Decimal]] = {}
    for r in rows:
        code = r["disaster_emergency_fund_code"]
        if code is None or r["disaster_emergency_fund_name"] is None:
            continue  # inner join on the disaster code table: rows without a known code are not counted
        sums = by_code.setdefault(code, [Decimal(0), Decimal(0)])
        sums[0] += outlay(r) if is_final(r) else Decimal(0)
        sums[1] += _num(r["transaction_obligated_amount"])
    ordered = sorted(by_code.items(), key=lambda kv: kv[1][1], reverse=True)
    for (_c1, a), (_c2, b) in zip(ordered, ordered[1:]):
        if a[1] == b[1]:
            raise Pass("defc_order_ties")  # ORDER BY obligated_amount desc, no tie-breaker
    finals_rows = [r for r in rows if is_final(r)]
    total_outlay = None
    if finals_rows and sum((outlay(r) for r in finals_rows), Decimal(0)) != 0:
        vals = [outlay(r) for r in finals_rows if r["gross_outlay_amount"] is not None and r["gross_outlay_amount"] != 0]
        total_outlay = float(sum(vals, Decimal(0))) if vals else None
    tot_out = sum((v[0] for _c, v in ordered), Decimal(0))
    tot_obl = sum((v[1] for _c, v in ordered), Decimal(0))
    return {
        "total_account_outlay": float(tot_out) if ordered else 0,
        "total_account_obligation": float(tot_obl) if ordered else 0,
        "account_outlays_by_defc": [{"code": c, "amount": float(v[0])} for c, v in ordered],
        "account_obligations_by_defc": [{"code": c, "amount": float(v[1])} for c, v in ordered],
        "total_outlay": total_outlay,
    }

