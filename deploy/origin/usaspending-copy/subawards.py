"""Subaward answers from build_subawards.py's file: POST /api/v2/subawards/ (search_subawards),
GET /api/v2/awards/count/subaward/{id}/ (get_award_subaward_count) and award detail's subaward_count and
total_subaward_amount. Used by server.py only when USASPENDING_SUBAWARDS_DB names the file.

What live computes (usaspending-api):
  - /subawards/ (awards/v2/views/subawards.py): rows of rpt.subaward_search whose unique_award_key is the requested
    generated id (an integer asks by internal award id), ordered by the sort column (desc NULLS LAST, asc NULLS FIRST)
    then broker_subaward_id, limit + 1 rows read for hasNext. Fields: id = broker_subaward_id, subaward_number,
    description = subaward_description, action_date = sub_action_date, amount = subaward_amount, recipient_name =
    sub_awardee_or_recipient_legal.
  - subaward_count and total_subaward_amount (count/subaward_count.py reads Award.subaward_count; award detail reads
    both): etl update_*_award_with_subaward_counts, count(*) and sum(coalesce(subaward_amount, 0)) of the award's
    subaward_search rows; an award with none has 0 and null.
  - subaward_search (search/delta_models/subaward_search.py) joins broker subawards to awards on
    generated_unique_award_id = unique_award_key and keeps rows with a subaward number, action date and amount; the
    broker gives every subaward of a contract award the award's earliest FPDS action date as action_date.

What the bulk files hold (build_subawards.py): rows of subaward_search whose prime award's base action date is on or
after 2007-10-01 (the search index behind the bulk download), by sub_action_date window. The contract file's
subawardee_name is the same column as recipient_name (the assistance file's is the raw name: assistance passes). No
file carries broker_subaward_id: id is null, as every internal id in the copy, and its order is unknown.

An award is answered only when all hold, otherwise Pass:
  - a contract or IDV generated id (CONT_AWD_ / CONT_IDV_) the contracts copy holds;
  - the tail window is at most MAX_AGE_DAYS old (its generation day; with no tail, the file's data date, the oldest
    window's generation day), and every window from the award's first day through the tail's end is no older than
    its tier allows (build_subawards.TIERS: MAX_AGE_DAYS for the tail and windows that ended within 183 days,
    WARM_MAX_AGE_DAYS within two years, COLD_MAX_AGE_DAYS before). The windows are refreshed on the same tiers
    (get_subawards.sh REFRESH=1), and the answer's data date is the oldest of those windows' generation days. Why
    every window of the award's life: a subaward row sits in the window of its own sub_action_date (the bulk
    download's action_date filter, SubawardSearchTimePeriod), which can be any day of the prime award's life, and a
    late or corrected report can land in any of them; neither action_date (the prime's earliest action) nor
    last_modified_date (the prime award's, subaward_search.py) says which windows changed;
  - its prime base action date is on or after 2007-10-01: its rows in the file carry it (one value), or, with no rows,
    the contracts copy's earliest action of the award is its base (modification 0) and on or after that day;
  - the downloaded windows cover every day from the award's first action date through the newest TAIL window's end
    (a subaward dated before its prime award began, or after that end, would be missed: not checked further).
search_subawards also passes on: no award_id, an internal (numeric) id, ties on the sort value inside the page unless
the tied rows read the same, text orders where Postgres collations could differ (filec.collation_safe), more than
MAX_ROWS rows.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import threading
from decimal import Decimal
from typing import Any, Callable

import duckdb

import build_subawards
from filec import collation_safe

DB_PATH = os.environ.get("USASPENDING_SUBAWARDS_DB") or ""
MAX_AGE_DAYS = float(os.environ.get("USASPENDING_SUBAWARDS_MAX_AGE_DAYS", "3"))  # the tail and hot windows
WARM_MAX_AGE_DAYS = float(os.environ.get("USASPENDING_SUBAWARDS_WARM_MAX_AGE_DAYS", "10"))
COLD_MAX_AGE_DAYS = float(os.environ.get("USASPENDING_SUBAWARDS_COLD_MAX_AGE_DAYS", "35"))
INDEX_START = dt.date(2007, 10, 1)  # subaward_es_view.sql: the bulk download's subawards (prime base action date)
MAX_ROWS = 20_000
KEY_RE = re.compile(r"CONT_(?:AWD|IDV)_\S+")
SORTS = {"subaward_number": "text", "description": "text", "action_date": "date", "amount": "num",
         "recipient_name": "text"}  # "id" (broker_subaward_id) is in no file: passes
BODY_KEYS = {"page", "limit", "sort", "order", "award_id"}


class Pass(Exception):
    """Replaced by server.Pass when server.py imports this module."""


_LOCK = threading.Lock()
_STATE: dict[str, Any] = {"key": None, "meta": None, "error": None}
_TLS = threading.local()


def enabled() -> bool:
    return bool(DB_PATH)


def _stat(path: str) -> tuple | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def version() -> Any:
    """What a cached answer depends on: the file and the day (the file ages out)."""
    if not DB_PATH:
        return None
    return (_stat(DB_PATH), dt.date.today().isoformat())


def begin() -> None:
    _TLS.data_date = None


def used_data_date() -> str | None:
    """The subaward file's data date if this thread's current answer read it (reset by begin())."""
    return getattr(_TLS, "data_date", None)


def _connection() -> Any:
    st = _stat(DB_PATH)
    if st is None:
        raise Pass("subawards_missing")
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
    """(connection, meta with "ranges" as dates) for the current file, or Pass."""
    if not DB_PATH:
        raise Pass("subawards_off")
    con = _connection()
    with _LOCK:
        meta = _STATE["meta"] if _STATE["key"] == _TLS.stat else None
    if meta is None:
        try:
            meta = build_subawards.read_meta(con)
            if meta.get("schema") != build_subawards.SCHEMA:
                raise Pass("subawards_schema")
            meta["ranges"] = [(dt.date.fromisoformat(s), dt.date.fromisoformat(e)) for s, e in meta["coverage"]]
            tail = meta.get("tail")
            meta["tail_end"] = dt.date.fromisoformat(tail["end"]) if tail else None
            meta["day"] = dt.date.fromisoformat(meta["data_date"]) if meta.get("data_date") else None
            # (label, kind, first day used, end, generation day or None) per window loaded, by first day
            meta["windows"] = [(label, kind, eff, end, gen.date() if isinstance(gen, dt.datetime) else gen)
                               for label, kind, eff, end, gen in con.execute(
                                   "SELECT label, kind, eff_start, end_date, generated FROM sub_window "
                                   "ORDER BY eff_start").fetchall()]
            meta["tail_day"] = next((w[4] for w in meta["windows"] if tail and w[0] == tail["label"]), None)
        except (duckdb.Error, ValueError, KeyError, TypeError) as e:
            with _LOCK:
                _STATE["error"] = type(e).__name__
            raise Pass("subawards_unreadable") from None
        with _LOCK:
            _STATE.update(key=_TLS.stat, meta=meta, error=None)
    if meta["day"] is None:
        raise Pass("subawards_no_data_date")
    # Every answer reads the tail (an award's windows run through its end): a stale tail is stale for all. Older
    # windows are judged per answer (window_ages).
    day = meta["tail_day"] if meta.get("tail_end") else meta["day"]
    if day is None or not 0 <= (dt.date.today() - day).days <= MAX_AGE_DAYS:
        raise Pass("subawards_stale")
    return con, meta


def max_age(end: dt.date, kind: str, today: dt.date) -> float:
    """The oldest a window may be for an answer to use it, by its tier (build_subawards.TIERS)."""
    name = build_subawards.tier(end, kind, today)[0]
    return {"hot": MAX_AGE_DAYS, "warm": WARM_MAX_AGE_DAYS, "cold": COLD_MAX_AGE_DAYS}[name]


def stale_windows(meta: dict[str, Any], start: dt.date, end: dt.date, today: dt.date) -> tuple[list[str], Any]:
    """(labels of the windows holding any day from start through end that are older than their tier allows or of
    unknown age, the oldest generation day among those windows)."""
    bad, oldest = [], None
    for label, kind, eff, w_end, gen in meta["windows"]:
        if w_end < start or eff > end:
            continue
        if gen is None or not 0 <= (today - gen).days <= max_age(w_end, kind, today):
            bad.append(label)
        if gen is not None and (oldest is None or gen < oldest):
            oldest = gen
    return bad, oldest


def health() -> dict[str, Any]:
    if not DB_PATH:
        return {"enabled": False}
    out: dict[str, Any] = {"enabled": True, "present": _stat(DB_PATH) is not None}
    try:
        ready()
        out["ready"] = True
    except Pass as p:
        out.update(ready=False, reason=str(p))
    with _LOCK:
        meta = _STATE["meta"] or {}
        out.update(error=_STATE["error"], data_date=meta.get("data_date"), coverage=meta.get("coverage"),
                   tail=meta.get("tail"), built_at=meta.get("built_at"))
    today = dt.date.today()
    tiers: dict[str, int] = {}
    over = []
    for label, kind, _eff, end, gen in meta.get("windows") or ():
        name = build_subawards.tier(end, kind, today)[0]
        tiers[name] = tiers.get(name, 0) + 1
        if gen is None or not 0 <= (today - gen).days <= max_age(end, kind, today):
            over.append(label)
    if meta.get("windows"):
        # Answers whose award's life touches one of these pass (subaward_window_stale) until the refresh asks it.
        out.update(windows_by_tier=tiers, windows_over_max_age=over)
    return out


def covered(ranges: list[tuple[dt.date, dt.date]], start: dt.date, end: dt.date) -> bool:
    """True when one downloaded range holds every day from start through end (ranges are merged)."""
    return any(s <= start and end <= e for s, e in ranges)


def award_totals(award_id: str, award_info: Callable[[str], dict[str, Any]]) -> tuple[int, Decimal | None]:
    """(subaward_count, total_subaward_amount) exactly as live's award row holds them, or Pass. award_info gives the
    contracts copy's {"first_action_date", "has_base"} for the award (Pass when the copy does not hold it)."""
    if not isinstance(award_id, str) or not KEY_RE.fullmatch(award_id):
        raise Pass("award_id_form")
    con, meta = ready()
    info = award_info(award_id)
    first = info.get("first_action_date")
    if isinstance(first, dt.datetime):
        first = first.date()
    if not isinstance(first, dt.date):
        raise Pass("subaward_award_dates")
    got = con.execute("SELECT n, total, base_min, base_max FROM sub_award WHERE sa_key = ?", [award_id]).fetchone()
    if got:
        n, total, base_min, base_max = got
        if base_min != base_max or base_min is None or base_min < INDEX_START:
            raise Pass("subaward_base_dates")
        start = min(base_min, first)
    else:
        # No rows: the award may have none, or be left out of the bulk files (base action date before FY2008).
        if not info.get("has_base") or first < INDEX_START:
            raise Pass("subaward_award_before_index")
        n, total, start = 0, None, first
    if meta["tail_end"] is None:
        raise Pass("subawards_no_tail")
    if not covered(meta["ranges"], start, meta["tail_end"]):
        raise Pass("subaward_window_missing")
    stale, oldest = stale_windows(meta, start, meta["tail_end"], dt.date.today())
    if stale or oldest is None:
        raise Pass("subaward_window_stale")
    _TLS.data_date = oldest.isoformat()
    return int(n), (total if n else None)


def award_rows(award_id: str, award_info: Callable[[str], dict[str, Any]]) -> list[tuple]:
    """The award's subaward rows as (subaward_number, amount, action_date), after award_totals' checks; or Pass.
    dumpdb.py checks the database download's rows against these."""
    n, _total = award_totals(award_id, award_info)
    if n > MAX_ROWS:
        raise Pass("subawards_too_many_rows")
    con, _meta = ready()
    rows = con.execute("SELECT subaward_number, sa_amount, sa_action_date FROM sub_contract WHERE sa_key = ?",
                       [award_id]).fetchall()
    if len(rows) != n:
        raise Pass("subawards_rows_differ")
    return rows


def _money(v: Any) -> float | None:
    return None if v is None else float(v)


def _int(v: Any, default: int, lo: int, hi: int | None) -> int:
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, int) or v < lo or (hi is not None and v > hi):
        raise Pass("subawards_paging")
    return v


def search(body: Any, award_info: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
    """POST /api/v2/subawards/ for one contract or IDV award."""
    if not isinstance(body, dict) or set(body) - BODY_KEYS:
        raise Pass("subawards_body")
    award_id = body.get("award_id")
    if award_id is None:
        raise Pass("subawards_all_awards")  # every subaward: the files miss primes before FY2008
    if not isinstance(award_id, str) or award_id.isdigit():
        raise Pass("award_id_form")  # an internal award id: no file carries it
    limit = _int(body.get("limit"), 10, 1, 100)
    page = _int(body.get("page"), 1, 1, None)
    sort = body.get("sort", "subaward_number")
    order = body.get("order", "desc")
    if sort not in SORTS or order not in ("asc", "desc"):
        raise Pass("subawards_sort")
    n, _total = award_totals(award_id, award_info)
    if n > MAX_ROWS:
        raise Pass("subawards_too_many_rows")
    con, _meta = ready()
    rows = con.execute("SELECT subaward_number, subaward_description, sa_action_date, sa_amount, subawardee_name "
                       "FROM sub_contract WHERE sa_key = ?", [award_id]).fetchall()
    if len(rows) != n:
        raise Pass("subawards_rows_differ")
    col = {"subaward_number": 0, "description": 1, "action_date": 2, "amount": 3, "recipient_name": 4}[sort]
    # Postgres: desc NULLS LAST, asc NULLS FIRST; Python sorts the same with (is not None, value) reversed or not.
    rows.sort(key=lambda r: (r[col] is not None, r[col] if r[col] is not None else 0), reverse=order == "desc")
    if SORTS[sort] == "text":
        vals = [r[col] for r in rows if r[col] is not None]
        for a, b in zip(vals, vals[1:]):
            if a != b and not collation_safe(min(a, b), max(a, b)):
                raise Pass("subawards_collation")
    offset = (page - 1) * limit
    page_rows = rows[offset:offset + limit]
    # Ties: live breaks them by broker_subaward_id, which no file has. A tie group touching the page passes unless
    # its rows read the same (id is null in the copy).
    i = 0
    while i < len(rows):
        j = i
        while j + 1 < len(rows) and rows[j + 1][col] == rows[i][col]:
            j += 1
        if j > i and i < offset + limit and j >= offset and len(set(rows[i:j + 1])) > 1:
            raise Pass("sort_ties")
        i = j + 1
    has_next = len(rows) > offset + limit
    return {"page_metadata": {"page": page, "next": page + 1 if has_next else None,
                              "previous": page - 1 if page > 1 else None, "hasNext": has_next,
                              "hasPrevious": page > 1},
            "results": [{"id": None, "subaward_number": r[0], "description": r[1],
                         "action_date": r[2].isoformat() if r[2] else None, "amount": _money(r[3]),
                         "recipient_name": r[4]} for r in page_rows]}


def count(award_id: str, award_info: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
    """GET /api/v2/awards/count/subaward/{id}/."""
    n, _total = award_totals(award_id, award_info)
    return {"subawards": n}


def detail_fields(award_id: str, award_info: Callable[[str], dict[str, Any]]) -> dict[str, Any]:
    """Award detail's subaward_count and total_subaward_amount."""
    n, total = award_totals(award_id, award_info)
    return {"subaward_count": n, "total_subaward_amount": _money(total)}
