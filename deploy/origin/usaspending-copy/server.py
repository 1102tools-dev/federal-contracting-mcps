"""Read-only USAspending contracts copy: answers some api.usaspending.gov requests locally.

POST /answer {"method", "path", "params", "body"} returns either
    {"answer": <the JSON USAspending would return>, "data_date": "YYYY-MM-DD"}
or  {"pass": "<reason>"} when the copy cannot answer exactly (the caller then asks USAspending).

GET /health returns {"ok", "data_date", "disabled", "release_sha", ..., "warm", "stats"}.
GET /stats returns the counters alone: per endpoint pattern, how many calls were answered, passed (by
reason), timed out or failed, and a latency histogram. Counts only; no arguments or values are kept.

Data (mounted read-only at USASPENDING_COPY_DIR):
    manifest.json          {"base": "<folder>", "data_date", "last_updated", "coverage_start", "coverage_end"}
    <base>/copy.duckdb     tx, awards (see load.py)
    <base>/fts.sqlite      award_text keyword index, rowid = awards.award_rowid
                           (a slim contentless copy at <hot>/<base>/fts-slim.sqlite is preferred, see _fts_path)
    ref/toptier_agencies.json
    ref/filec_submissions.json  USAspending's submission windows and publication dates (filec.py freshness)
    ref/cfda.json, ref/glossary.json  live's CFDA and glossary rows in table order (ref_answers.py)
    DISABLED               if present, every request passes through
File C (optional, USASPENDING_FILEC_DB): build_filec.py's DuckDB file, read by filec.py for /awards/funding/ and
award detail's account sums.
Subawards (optional, USASPENDING_SUBAWARDS_DB): build_subawards.py's DuckDB file, read by subawards.py for
/subawards/, /awards/count/subaward/{id}/ and award detail's subaward totals.

Rule: FPDS (the bulk contract files) is the source of truth. Answer from the copy wherever it can
give USAspending's response shape; internal numeric ids are null. Speed beats exact parity.
"""
from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import contextlib
import itertools
import json
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
from typing import Any

import duckdb
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

DATA_DIR = os.environ.get("USASPENDING_COPY_DIR", "/data")
HOT_DIR = os.environ.get("USASPENDING_COPY_HOT_DIR", "/hot")
RELEASE_SHA = os.environ.get("RELEASE_SHA", "development")
QUERY_SECONDS = float(os.environ.get("USASPENDING_COPY_QUERY_SECONDS", "6"))
THREADS = int(os.environ.get("USASPENDING_COPY_THREADS", "3"))
MEMORY = os.environ.get("USASPENDING_COPY_MEMORY", "4GB")
WORKERS = int(os.environ.get("USASPENDING_COPY_WORKERS", "6"))
# When every worker is already busy, a new question waits at most this long before going live (a classroom burst
# would otherwise queue each question for the full limit, then go live anyway).
BUSY_SECONDS = float(os.environ.get("USASPENDING_COPY_BUSY_SECONDS", "1"))
# Keyword transaction searches: live answers them in about 0.5 s, so a slow copy search goes live after this long
# (speed check 2026-12-20: keyword searches timing out at 3 s took 3.9 s in all, against 0.5 s from live).
TX_KEYWORD_SECONDS = float(os.environ.get("USASPENDING_COPY_TX_KEYWORD_SECONDS", "1.5"))
# Award searches and counts with recipient text: with build_hot.py's recipient name tables they take well under a
# second (the count's assistance part about one more); without them (a hot file built before those tables) the name
# scan takes 3-6 s, so such a question goes live after this long instead of after QUERY_SECONDS.
RCP_TEXT_SECONDS = float(os.environ.get("USASPENDING_COPY_RCP_TEXT_SECONDS", "3"))
RCP_TEXT_PATHS = ("/api/v2/search/spending_by_award/", "/api/v2/search/spending_by_award_count/")
_IN_FLIGHT = 0  # questions handed to the executor and not finished (event-loop only)
MAX_KEYWORD_MATCHES = 1_500_000
FTS_MMAP_BYTES = int(os.environ.get("USASPENDING_COPY_FTS_MMAP_BYTES", str(8 * 1024 ** 3)))
FTS_CACHE_KIB = -abs(int(os.environ.get("USASPENDING_COPY_FTS_CACHE_KIB", "262144")))  # negative = KiB
WARM_AT_START = os.environ.get("USASPENDING_COPY_WARM", "1") != "0"
USE_HOT = os.environ.get("USASPENDING_COPY_USE_HOT", "1") != "0"
HOT_TEMP_DIR = os.environ.get("USASPENDING_COPY_TEMP_DIR", "/tmp")  # attaching needs a writable temp directory
HOT_RECHECK_SECONDS = 30.0
# Endpoints whose copy answer cannot equal live's (data no award file carries; see README "Passes by design"). They
# pass unless named here (comma list: award_detail, recipients), for side-by-side checks only.
INEXACT = {x.strip() for x in os.environ.get("USASPENDING_COPY_INEXACT", "").split(",") if x.strip()}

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


import assistance as asst  # noqa: E402  (grants, loans and other assistance; off unless USASPENDING_ASSISTANCE_DB)

asst.Pass = Pass
import filec as fc  # noqa: E402  (File C account rows; off unless USASPENDING_FILEC_DB)

fc.Pass = Pass
fc.REF_DIR = os.path.join(DATA_DIR, "ref")
import subawards as sa  # noqa: E402  (subaward rows; off unless USASPENDING_SUBAWARDS_DB)

sa.Pass = Pass
import ref_answers as ra  # noqa: E402  (CFDA and glossary autocompletes from ref/cfda.json and ref/glossary.json)

ra.Pass = Pass
import award_detail as ad  # noqa: E402  (contract and IDV award detail: exact or pass)

ad.Pass = Pass
ad.srv = sys.modules[__name__]
import dumpdb as dd  # noqa: E402  (USAspending's database download; off unless USASPENDING_DUMP_DB)

dd.Pass = Pass
dd.REF_DIR = os.path.join(DATA_DIR, "ref")


# ---------------------------------------------------------------------------
# Data files
# ---------------------------------------------------------------------------

REF_FILES = ("toptier_agencies.json", "psc.json", "naics.json", "agencies.json", "toptier_agencies_api.json",
             "cfda.json", "glossary.json")
_ref_tables: dict[str, Any] = {}  # tables derived from the reference files, rebuilt when they change


class Snapshot:
    def __init__(self) -> None:
        self.loaded_at = 0.0
        self.manifest: dict[str, Any] | None = None
        self.mtime = None
        self.toptier: dict[str, dict[str, Any]] = {}
        self.ref: dict[str, list[dict[str, Any]]] = {}
        self.ref_meta: dict[str, dict[str, Any]] = {}
        self.toptier_api: dict[str, Any] | None = None
        self.answers_ref: dict[str, dict[str, Any]] = {}  # cfda.json, glossary.json (ref_answers.py)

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
        # The reference files may be replaced without a new manifest (ref_snapshot.py runs on its own): their
        # times are part of the check.
        for name in REF_FILES:
            try:
                mtime = (mtime, os.stat(os.path.join(DATA_DIR, "ref", name)).st_mtime_ns)
            except OSError:
                mtime = (mtime, None)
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
        # Optional reference snapshots (ref_snapshot.py). Without them, autocompletes use the copy's own
        # distinct values (no numeric ids or retired years).
        self.ref = {}
        self.ref_meta = {}
        for name in ("psc", "naics", "agencies"):
            try:
                with open(os.path.join(DATA_DIR, "ref", name + ".json")) as f:
                    data = json.load(f)
                self.ref[name] = data.get("rows", data) if isinstance(data, dict) else data
                self.ref_meta[name] = data if isinstance(data, dict) else {}
            except (OSError, ValueError):
                pass
        _ref_tables.clear()
        # GET /api/v2/references/toptier_agencies/ exactly as live answered it (ref_snapshot.py), with its time.
        try:
            with open(os.path.join(DATA_DIR, "ref", "toptier_agencies_api.json")) as f:
                self.toptier_api = json.load(f)
        except (OSError, ValueError):
            self.toptier_api = None
        self.answers_ref = {}
        for name in ("cfda", "glossary"):
            try:
                with open(os.path.join(DATA_DIR, "ref", name + ".json")) as f:
                    self.answers_ref[name] = json.load(f)
            except (OSError, ValueError):
                pass

    def disabled(self) -> bool:
        return os.path.exists(os.path.join(DATA_DIR, "DISABLED"))


SNAP = Snapshot()


def _slim_matches(path: str, base_name: str) -> bool:
    """True when <HOT_DIR>/<base>/fts-slim.sqlite was built for this base: its slim_meta names the base
    and holds as many rows as the base has awards (base.json). The slim index is contentless
    (content='', columnsize=0) and merged to one segment; queries only read rowids, so it answers the same."""
    try:
        with open(os.path.join(DATA_DIR, base_name, "base.json")) as f:
            awards = json.load(f).get("awards")
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT base, src_rows FROM slim_meta").fetchone()
        finally:
            con.close()
    except (OSError, ValueError, sqlite3.Error):
        return False
    return bool(row) and row[0] == base_name and awards is not None and row[1] == awards


def _fts_path(base_name: str) -> tuple[str, str]:
    """The keyword index to open: the slim copy on the fast internal disk when it matches this base,
    else a full copy there when it is complete (same size, not older than the data copy), else the
    data copy. Returns (path, "slim" | "hot" | "data")."""
    slim = os.path.join(HOT_DIR, base_name, "fts-slim.sqlite")
    if os.path.exists(slim) and _slim_matches(slim, base_name):
        return slim, "slim"
    data = os.path.join(DATA_DIR, base_name, "fts.sqlite")
    hot = os.path.join(HOT_DIR, base_name, "fts.sqlite")
    try:
        h, d = os.stat(hot), os.stat(data)
        if h.st_size == d.st_size and h.st_mtime >= d.st_mtime:
            return hot, "hot"
    except OSError:
        pass
    return data, "data"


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
        fts_path, _kind = _fts_path(m["base"])
        fts = sqlite3.connect(f"file:{fts_path}?mode=ro", uri=True, check_same_thread=False)
        fts.execute("PRAGMA query_only = ON")
        # Read-only safe: map the index into memory and keep a larger page cache per connection.
        fts.execute(f"PRAGMA mmap_size = {FTS_MMAP_BYTES}")
        fts.execute(f"PRAGMA cache_size = {FTS_CACHE_KIB}")
        _TLS.db, _TLS.fts, _TLS.base = db, fts, base
        _TLS.hot, _TLS.hot_checked = False, None
    _hot_check(_TLS.db, m["base"])
    holder = getattr(_TLS, "holder", None)
    if holder is not None:
        holder["db"], holder["fts"] = _TLS.db, _TLS.fts
    return _TLS.db, _TLS.fts


# Hot side file (build_hot.py): <HOT_DIR>/<base>/hot.duckdb, attached READ_ONLY as `hot` when its meta.base
# matches the live base. Every reader falls back to copy.duckdb when it is not attached.
_HOT_LOCK = threading.Lock()
_HOT: dict[str, Any] = {"base": None, "attached": False, "tables": [], "error": None, "gen": 0}


def _hot_path(base_name: str) -> str:
    return os.path.join(HOT_DIR, base_name, "hot.duckdb")


def _hot_reset() -> None:
    """Make every connection look for the hot file again on its next query."""
    with _HOT_LOCK:
        _HOT["gen"] += 1


def _hot_check(db: Any, base_name: str) -> None:
    """Attach (or detach) the hot file on this connection. Re-checked every HOT_RECHECK_SECONDS while absent,
    and whenever _hot_reset() is called; once attached it stays for the life of the connection (one base)."""
    gen = _HOT["gen"]
    checked = getattr(_TLS, "hot_checked", None)
    if checked is not None and checked[0] == gen and (
            getattr(_TLS, "hot", False) or time.monotonic() - checked[1] < HOT_RECHECK_SECONDS):
        return
    _TLS.hot_checked = (gen, time.monotonic())
    ok, tables, err = False, [], None
    path = _hot_path(base_name)
    try:
        attached = bool(db.execute("SELECT count(*) FROM duckdb_databases() WHERE database_name = 'hot'").fetchone()[0])
        if USE_HOT and os.path.exists(path):
            if attached:
                cur = db.execute("SELECT path FROM duckdb_databases() WHERE database_name = 'hot'").fetchone()[0]
                if os.path.abspath(cur or "") != os.path.abspath(path):
                    db.execute("DETACH hot")
                    attached = False
            if not attached:
                db.execute("SET temp_directory = '" + HOT_TEMP_DIR.replace("'", "''") + "'")
                db.execute("ATTACH IF NOT EXISTS '" + path.replace("'", "''") + "' AS hot (READ_ONLY)")
            meta = db.execute("SELECT base FROM hot.meta LIMIT 1").fetchone()
            if meta and meta[0] == base_name:
                ok = True
                tables = sorted(r[0] for r in db.execute(
                    "SELECT table_name FROM duckdb_tables() WHERE database_name = 'hot'").fetchall())
            else:
                err = "meta_base_mismatch"
                db.execute("DETACH hot")
        elif attached:
            db.execute("DETACH hot")
    except duckdb.Error as e:
        err = type(e).__name__
        try:
            db.execute("DETACH DATABASE IF EXISTS hot")
        except duckdb.Error:
            pass
    _TLS.hot = ok
    _TLS.hot_tables = set(tables)
    _TLS.hot_cols = {}
    with _HOT_LOCK:
        _HOT.update(base=base_name, attached=ok, tables=tables, error=err)


def _hot(table: str) -> bool:
    """True when this thread's connection has the hot file attached with `table` in it."""
    return bool(USE_HOT and getattr(_TLS, "hot", False) and table in getattr(_TLS, "hot_tables", ()))


def _hot_columns(db: Any, table: str) -> set[str]:
    cache = _TLS.hot_cols
    if table not in cache:
        cache[table] = {r[0] for r in db.execute(
            "SELECT column_name FROM duckdb_columns() WHERE database_name = 'hot' AND table_name = ?", [table]).fetchall()}
    return cache[table]


# hot.award_display (one row per award, sorted by award_rowid) with hot.award_key / hot.piid_key (sorted by a
# DuckDB hash of the key): display, detail and PIID reads from the side file instead of copy.duckdb's awards.
HASH_PROBE = "CONT_AWD_HASH_PROBE"  # build_hot.py stores hash(HASH_PROBE) as meta.hash_probe


def _keys_ok(db: Any) -> bool:
    """True when hot.award_key and hot.piid_key are attached and were hashed the way this DuckDB hashes."""
    if not (_hot("award_key") and _hot("piid_key") and _hot("award_display")):
        return False
    cache = _TLS.hot_cols
    if "\0hash_ok" not in cache:
        ok = "hash_probe" in _hot_columns(db, "meta") and bool(db.execute(
            "SELECT coalesce((SELECT hash_probe FROM hot.meta LIMIT 1) = hash(?::VARCHAR), FALSE)",
            [HASH_PROBE]).fetchone()[0])
        cache["\0hash_ok"] = ok
    return cache["\0hash_ok"]


def _col_set(cols: Any) -> set[str]:
    if isinstance(cols, str):
        cols = cols.split(",")
    return {c.strip().strip('"') for c in cols if c.strip()}


def _display(db: Any, cols: Any) -> bool:
    """True when hot.award_display holds every one of these columns (a column list string or an iterable)."""
    return _keys_ok(db) and _col_set(cols) | {"award_rowid"} <= _hot_columns(db, "award_display")


def _rowids_by_key(db: Any, keys: Any) -> list[int]:
    """award_rowids of these award keys, from hot.award_key (one row group each)."""
    out: list[int] = []
    for k in dict.fromkeys(keys):
        out += [r[0] for r in db.execute("SELECT award_rowid FROM hot.award_key WHERE key_hash = hash(?::VARCHAR) "
                                         "AND contract_award_unique_key = ?", [k, k]).fetchall()]
    return out


def _piid_rows(db: Any, piid: str) -> list[tuple[int, str]]:
    """(award_rowid, award_or_idv_flag) of every award with this PIID, from hot.piid_key."""
    return [tuple(r) for r in db.execute("SELECT award_rowid, award_or_idv_flag FROM hot.piid_key WHERE "
                                         "piid_hash = hash(?::VARCHAR) AND award_id_piid = ?", [piid, piid]).fetchall()]


def _key_exists(db: Any, key: str) -> bool:
    if _keys_ok(db):
        return bool(_rowids_by_key(db, [key]))
    return bool(db.execute("SELECT count(*) FROM awards WHERE contract_award_unique_key = ?", [key]).fetchone()[0])


def _display_by_rowid(db: Any, cols: str, rowids: list[int]) -> tuple[list[tuple], list[str]]:
    """SELECT award_rowid, <cols> from hot.award_display for these rows (any order; caller orders)."""
    if not rowids:
        db.execute(f"SELECT award_rowid, {cols} FROM hot.award_display WHERE FALSE")
        return [], [d[0] for d in db.description]
    rows = db.execute(f"SELECT award_rowid, {cols} FROM hot.award_display WHERE award_rowid IN "
                      f"({','.join('?' * len(rowids))})", list(rowids)).fetchall()
    return rows, [d[0] for d in db.description]


def _awards_by_rowid(db: Any, cols: Any) -> str:
    """The table to read these columns of awards by award_rowid from: the hot copy when it holds them all."""
    return "hot.award_display" if _display(db, cols) else "awards"


def _kids_source(db: Any, cols: str) -> str:
    """Where to read an IDV's children with these columns: the hot copy sorted by parent PIID when it holds them all."""
    if _hot("idv_kids") and {c.strip() for c in cols.split(",")} <= _hot_columns(db, "idv_kids"):
        return "hot.idv_kids"
    return "awards"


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

# An award's obligated total: the sum of its transactions' obligations (load.py stores it per award), which is what
# USAspending reports. The bulk files' total_dollars_obligated on the award's latest row can be stale or wrong.
OBLIGATION = "award_sum_obligation"

# Awards whose history starts before the copy. The contract files start at FY2007 (2006-10-01) while USAspending's
# award records go back to FY2001, so an award begun earlier holds only the transactions the copy has: its Award
# Amount, start date, first action (which the default search window reads) and transaction list are short. 2026-12-21
# sweep: DTFT6004D00013 (begun 2004, live $21.7M) came back $0.00 starting 2008-01-25; NAS902007 listed 9 of its 49
# transactions; the DHS NAICS 541512 FY2024 IDV count was 45 against live's 46 (DTCG2303AHFG127, begun 2003, missing).
# The trace in the copy: the award's earliest transaction is not its base (modification 0), award_has_base false
# (441k of 77M awards on 2026-12-21, nearly all last active before FY2012). Every answer that reads such an award's
# totals, dates, membership or transactions passes ("award_history_before_copy").
# Also short: an award whose base row sits in the copy dated before FY2007 (a stray row USAspending re-exported; 17
# awards on 2026-12-21). The copy holds the base and its later actions but none of the actions between the base and
# FY2007. Second-round sweep 2026-12-21: 223034416 (FDA, base 2003-05-01, a P00006 on 2026-12-14) showed Award Amount
# $11,108.67 and 2 transactions; live $131,839.81 and 3 (modification 4 of 2005-05-01 is not in the copy). Such an
# award counts as short whenever its first action is before FILES_START (_early_base for the columns without dates).
FILES_START = "2006-10-01"  # the contract files' first action date (FY2007)
# A search with no time window still reads only what live's search indexes hold: awards whose latest action is on
# or after SEARCH_START and transactions dated on or after it (live loads nothing earlier into them; its own messages
# say searches start at 2007-10-01). The contract files start a year earlier (FILES_START), so without this the copy
# counted and summed FY2007. Third-round sweep 2026-12-21: VA NAICS 325412 with no window, copy 99,980 contracts,
# live 76,680 (exactly the copy's awards last active on or after 2007-10-01); spending by recipient, Cardinal Health
# copy $306.74M, live $304.23M (its FY2007 transactions, $2.51M); V765PPVFY07APRTOAUG (VA, $269M, all of it in
# 2007) found by contract number in the copy, not in live.
SEARCH_START = "2007-10-01"
HISTORY_COLS = frozenset({"award_has_base", "award_first_action_date"})
INCOMPLETE_SQL = f"(a.award_has_base IS NOT TRUE OR a.award_first_action_date < DATE '{FILES_START}')"


def _history_short(rows: list[tuple], date_i: int, mod_i: int, key_i: int) -> bool:
    """Whether these transactions (all of one award) miss history before the copy: the earliest is not the base
    (as award_has_base reads it; no dated row: not provable either), or it is dated before the contract files."""
    dated = [r for r in rows if r[date_i] is not None]
    if not dated:
        return True
    first = min(dated, key=lambda r: (r[date_i], r[key_i] or ""))
    return first[mod_i] != "0" or str(first[date_i])[:10] < FILES_START


def _early_base() -> frozenset[str]:
    """Award keys whose base is in the copy but dated before FILES_START (see INCOMPLETE_SQL): for answers that read
    columns without award_first_action_date (the IDV children side table). Once per copy (about 0.1 s)."""
    SNAP.refresh()
    key = _warm_key()
    with _WARM_LOCK:
        if key is not None and _WARM["key"] == key and "early_base" in _WARM["data"]:
            return _WARM["data"]["early_base"]
    db, _ = _connections()
    got = frozenset(r[0] for r in db.execute(
        "SELECT contract_award_unique_key FROM awards a WHERE a.award_has_base "
        f"AND a.award_first_action_date < DATE '{FILES_START}'").fetchall())
    if key is not None:
        _warm_put(key, "early_base", got)
    return got


def _short_award(has_base: Any, key: Any) -> bool:
    """Whether an award (its award_has_base and key) holds history before the copy (INCOMPLETE_SQL)."""
    return has_base is not True or key in _early_base()


def _idv_short(db: Any, award_id: str) -> bool:
    """Whether an IDV holds history before the copy (INCOMPLETE_SQL). Its children and grandchildren lists, activity
    and amounts then miss the orders placed before the contract files that never had a later action: live lists
    them. Second-round sweep 2026-12-21: ING05WRCN0500 (begun 2005) listed 10 child awards against live's 15
    (ING05500W0001-W0005, 2005-08 to 2006-05, missing), GS05P04GAC0181 12 against 16."""
    if _keys_ok(db) and _display(db, ("award_has_base",)):
        got, _names = _display_by_rowid(db, "award_has_base", _rowids_by_key(db, [award_id]))
        row = got[0][1:] if got else None
    else:
        row = db.execute("SELECT award_has_base FROM awards WHERE contract_award_unique_key = ?", [award_id]).fetchone()
    return row is None or _short_award(row[0], award_id)


_PSC_NODE = re.compile(r"^[0-9A-Z]{1,4}$")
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


# FPDS deletions the copy cannot see yet. The daily changes carry new and changed transactions only; deletions
# reach the copy with the next full file or monthly Delta file (sync.py). When an agency re-reports a contract,
# FPDS deletes the award's transactions and enters them again under new transaction numbers, so for a while the copy
# holds both. compare_live 2026-12-20 (awarding_subagency, DoD, FY2026): USN copy +$156.4M. FPDS re-reported
# N0001923F2625 on 2026-12-17/18 (mods 0 to P00005 as transaction number 0, every _4/_5 record deleted, P00006 on
# not entered again yet); the FPDS feed and live's transactions list hold only the six new records, the copy kept
# every _4/_5 record (P00017 to P00026: $152.0M in FY2026). N0017826FD402 (+$4.3M) and N0001920F0340 the same.
# The trace in the copy: an (award, modification) holding a record first reported (initial_report_date) after the
# base's oldest source file, beside one first reported more than REKEY_GAP_DAYS earlier. Until a deletion list
# clears the older records, every answer that reads such an award passes ("pending_fpds_deletes").
REKEY_MARGIN_DAYS = 7  # a source file can be written a few days after the data in it
REKEY_GAP_DAYS = 7
MAX_REKEYED_AWARDS = 200  # more than this: something larger is going on; every guarded answer passes
MAX_REKEYED_ROWS = 20_000  # more transactions than this: not kept in memory; answers needing them (_rekey_rows) pass


def _rekey_cutoff(base: str) -> Any:
    """The day from which a newly reported record can sit beside records FPDS has deleted: the oldest date in the
    base's source file names (full files and exports, as sync.covered_through reads them) less REKEY_MARGIN_DAYS.
    None when base.json names no dated file."""
    import datetime as _dt
    try:
        with open(os.path.join(DATA_DIR, base, "base.json")) as f:
            names = json.load(f).get("source_files") or []
    except (OSError, ValueError, AttributeError):
        return None
    days = []
    for n in names:
        m = re.search(r"_(\d{4})-?(\d{2})-?(\d{2})(?:[._]|_H)", str(n))
        if m:
            try:
                days.append(_dt.date(int(m[1]), int(m[2]), int(m[3])))
            except ValueError:
                pass
    return min(days) - _dt.timedelta(days=REKEY_MARGIN_DAYS) if days else None


def _rekeyed_compute(db: Any, key: tuple[str, str]) -> dict[str, Any] | None:
    """{"keys": award keys, "rowids": rowids of every tx row of those awards, "rows": (column names, rows) of those
    rows' REKEY_COLS, read once here (about 5 s on the full copy for 245 rows: a cold read of wide text columns),
    None past MAX_REKEYED_ROWS}; None when it cannot be told (no dated source file, or tx has no
    initial_report_date): the guarded answers then pass."""
    cutoff = _rekey_cutoff(key[0])
    if cutoff is None:
        return None
    db.execute("SELECT * FROM tx LIMIT 0")
    if "initial_report_date" not in {d[0] for d in db.description}:
        return None
    keys = sorted(r[0] for r in db.execute(f"""
        WITH n AS (SELECT contract_award_unique_key k, modification_number m, max(initial_report_date) i1
                   FROM tx WHERE initial_report_date >= ? GROUP BY 1, 2)
        SELECT DISTINCT t.contract_award_unique_key FROM tx t
        JOIN n ON t.contract_award_unique_key = n.k AND t.modification_number IS NOT DISTINCT FROM n.m
        WHERE t.initial_report_date < n.i1 - INTERVAL {int(REKEY_GAP_DAYS)} DAY""", [cutoff]).fetchall())
    rowids: list[int] = []
    if keys and len(keys) <= MAX_REKEYED_AWARDS:
        rowids = [r[0] for r in db.execute(
            f"SELECT rowid FROM tx WHERE contract_award_unique_key IN ({','.join('?' * len(keys))})", keys).fetchall()]
    rows: tuple[tuple[str, ...], tuple[tuple, ...]] | None = None
    if len(rowids) <= MAX_REKEYED_ROWS:
        db.execute("SELECT * FROM tx LIMIT 0")
        have = {d[0] for d in db.description}
        cols = [c for c in dict.fromkeys(REKEY_COLS) if c in have]
        got = db.execute(f"SELECT rowid, {', '.join(cols)} FROM tx WHERE rowid IN (SELECT unnest(?::BIGINT[]))",
                         [sorted(rowids)]).fetchall() if rowids else []
        rows = (("rid", *cols), tuple(got))
    return {"keys": tuple(keys), "rowids": tuple(sorted(rowids)), "rows": rows}


_REKEY_LOCK = threading.Lock()


def _rekeyed_once(db: Any, key: tuple[str, str]) -> dict[str, Any] | None:
    """_rekeyed_compute once per base: the background build and requests that arrive before it is done wait for one
    computation (about 6-8 s on the full copy) instead of each scanning the table."""
    with _REKEY_LOCK:
        with _WARM_LOCK:
            if _WARM["key"] == key and "rekeyed" in _WARM["data"]:
                return _WARM["data"]["rekeyed"]
        got = _rekeyed_compute(db, key)
        _warm_put(key, "rekeyed", got)
        return got


def _rekeyed() -> dict[str, Any]:
    """The re-reported awards of the live base (warm list)."""
    got = _warm_get("rekeyed", lambda db: _rekeyed_once(db, _warm_key()))
    if got is None:
        raise Pass("no_rekey_check")
    if len(got["keys"]) > MAX_REKEYED_AWARDS:
        raise Pass("pending_fpds_deletes")
    return got


def _rekeyed_award(*keys: Any) -> None:
    """Pass when any of these award keys was re-reported."""
    bad = set(_rekeyed()["keys"])
    if bad and any(k in bad for k in keys):
        raise Pass("pending_fpds_deletes")


def _rekey_guard(db: Any, where: list[str], args: list[Any]) -> None:
    """Pass when a transaction of a re-reported award meets these conditions over tx (alias a). Its rows are read by
    rowid (measured 2026-12-20 on 99M rows: 10-40 ms; copying them to a temp table was 1-13 s)."""
    if _rekey_hit(db, where, args):
        raise Pass("pending_fpds_deletes")


def _rekey_hit(db: Any, where: list[str], args: list[Any]) -> bool:
    """Whether a transaction of a re-reported award meets these conditions over tx (alias a). Read from the kept
    copy of those rows (rekey_rows) when it holds every column the conditions name: about 1 ms, against 0.1-0.2 s
    for reading them from tx by rowid with text conditions (measured 2026-12-20, 245 rows)."""
    got = _rekeyed()
    ids = got["rowids"]
    if not ids:
        return False
    rows = got.get("rows")
    if rows is not None and _where_columns(where) <= set(rows[0][1:]):
        try:
            _rekey_table(db)
            return db.execute("SELECT 1 FROM rekey_rows a WHERE " + " AND ".join(where or ["TRUE"]) + " LIMIT 1",
                              args).fetchone() is not None
        except duckdb.Error:  # a condition on a column it lacks without the a. prefix: read tx
            pass
    return db.execute(f"SELECT 1 FROM tx a WHERE a.rowid IN ({','.join('?' * len(ids))}) AND "
                      + " AND ".join(where or ["TRUE"]) + " LIMIT 1", [*ids, *args]).fetchone() is not None


# Which answers a re-reported award can change. Only its rows are wrong, and not every one of them can be told: FPDS
# deleted every _4/_5 record of N0001923F2625, P00006 on as well, which were not entered again (so dropping only the
# records a newer one replaced would not give live's six rows). The copy cannot list FPDS's deletes, so it never
# answers without them; it passes when one of the award's transactions could be among the rows an answer reads.
# Transaction answers (rows, sums) read a transaction's own fields, which stay what they are for the rows FPDS keeps,
# so the full filter is applied to the award's rows as the answer applies it. Two parts read the award instead:
# recipient text (the keyword index, one entry per award) and the keyword search's name and code fields. The award's
# text is its latest transaction's, and which transaction is latest once the deletes arrive is not known: those parts
# match when any transaction of the award has text that would match (REKEY_TEXT_COLS, the same tokenizer and queries).
REKEY_TEXT_COLS = ("recipient_name", "naics_description", "product_or_service_code_description",
                   "product_or_service_code", "prime_award_base_transaction_description", "recipient_uei",
                   "recipient_duns", "recipient_parent_uei", "recipient_parent_duns")
# Every column the guards read from those rows (the text above and NAME_COLS, and what _where filters awards on).
REKEY_COLS = ("contract_award_unique_key", "award_id_piid", "transaction_description", *REKEY_TEXT_COLS,
              "awarding_agency_name", "awarding_sub_agency_name", "funding_agency_name", "funding_sub_agency_name",
              "recipient_parent_name", "recipient_parent_name_raw", "primary_place_of_performance_city_name",
              "primary_place_of_performance_county_name", "primary_place_of_performance_country_name",
              "recipient_city_name", "recipient_county_name", "recipient_country_name",
              "award_or_idv_flag", "award_type_code", "type_of_set_aside_code", "extent_competed_code",
              "type_of_contract_pricing_code", "naics_code", "action_date", "last_modified_date",
              "primary_place_of_performance_country_code", "primary_place_of_performance_state_code",
              "federal_action_obligation")


def _rekey_rows() -> tuple[tuple[str, ...], tuple[tuple, ...]]:
    """(column names, rows) of every transaction of the re-reported awards (_rekeyed_compute); pass when they were
    too many to keep."""
    rows = _rekeyed().get("rows")
    if rows is None:
        raise Pass("pending_fpds_deletes")
    return rows


def _rekey_table(db: Any) -> None:
    """TEMP TABLE rekey_rows on this connection: _rekey_rows with tx's column types (rid = tx rowid). Made once per
    connection and list."""
    names, data = _rekey_rows()
    tag = (getattr(_TLS, "base", None), id(data), len(data))  # a new base opens a new connection and list
    if getattr(_TLS, "rekey_table", None) == (id(db), tag):
        return
    db.execute(f"CREATE OR REPLACE TEMP TABLE rekey_rows AS SELECT rowid AS rid, {', '.join(names[1:])} FROM tx "
               "LIMIT 0")
    one = "(" + ",".join("?" * len(names)) + ")"
    for i in range(0, len(data), 200):  # many rows per statement (executemany costs about 1 ms a row)
        part = data[i:i + 200]
        db.execute("INSERT INTO rekey_rows VALUES " + ",".join([one] * len(part)), [v for r in part for v in r])
    _TLS.rekey_table = (id(db), tag)


def _rekey_text(fts: sqlite3.Connection) -> tuple[sqlite3.Connection, list[dict[str, Any]]]:
    """(an in-memory keyword index holding one entry per transaction of the re-reported awards, laid out as
    award_text with rowid = tx rowid; those rows with their award key, PIID, transaction description and NAME_COLS).
    A column the answers read that tx lacks: pass."""
    names, data = _rekey_rows()
    want = ["contract_award_unique_key", "award_id_piid", "transaction_description", *REKEY_TEXT_COLS, *NAME_COLS]
    if set(want) - set(names):
        raise Pass("pending_fpds_deletes")
    rows = [dict(zip(names, r)) for r in data]
    sql = (fts.execute("SELECT sql FROM sqlite_master WHERE name = 'award_text'").fetchone() or [""])[0]
    m = re.search(r"tokenize\s*=\s*'([^']*)'", sql or "")
    mem = sqlite3.connect(":memory:")
    mem.execute("CREATE VIRTUAL TABLE award_text USING fts5(recipient_name, naics_description, psc_description, "
                f"psc_code, description, tx_descriptions, recipient_ids, "
                f"tokenize='{m[1] if m else 'unicode61 remove_diacritics 2'}', detail=full)")
    mem.executemany("INSERT INTO award_text(rowid, recipient_name, naics_description, psc_description, psc_code, "
                    "description, tx_descriptions, recipient_ids) VALUES (?,?,?,?,?,?,?,?)",
                    [(r["rid"], r["recipient_name"], r["naics_description"], r["product_or_service_code_description"],
                      r["product_or_service_code"], r["prime_award_base_transaction_description"],
                      r["transaction_description"],
                      " ".join(str(r[c]) for c in ("recipient_uei", "recipient_duns", "recipient_parent_uei",
                                                    "recipient_parent_duns") if r[c] is not None))
                     for r in rows])
    return mem, rows


def _rekey_text_conds(fts: sqlite3.Connection, terms: Any, words: Any,
                      mode: str) -> tuple[list[str], list[Any]]:
    """Conditions over alias a (a transaction of a re-reported award) that hold whenever the answer's recipient
    text (terms) and keywords (words) could match it, before or after FPDS's deletes arrive. mode "tx": keywords as
    the transaction search and categories match them (_tx_keyword_match, the wider field list included); "award":
    as the award search does (_keyword_rowids, _piid_like_rowids)."""
    if not terms and not words:
        return [], []
    mem, rows = _rekey_text(fts)
    key_of = {r["rid"]: r["contract_award_unique_key"] for r in rows}

    def keys(q: str) -> set[str]:
        return {key_of[r[0]] for r in mem.execute("SELECT rowid FROM award_text WHERE award_text MATCH ?", (q,))}
    where: list[str] = []
    args: list[Any] = []
    if terms:
        if not isinstance(terms, list):
            raise Pass("recipient_shape")
        hit: set[str] = set()
        for t in terms:  # as _recipient_rowids; the name-scan form (_recipient_like) on the row itself
            t = str(t)
            exact = len(t) > 1 and t.startswith('"') and t.endswith('"')
            tokens = re.findall(r"[0-9A-Za-z]+", t)
            if not tokens:
                raise Pass("recipient_no_tokens")
            hit |= keys('{recipient_name recipient_ids} : "' + " ".join(tokens) + '"' + ("" if exact else "*"))
        # The answers' own rule (_recipient_live) on the row, with every name either kind of answer reads.
        like, more = _rcp_match_sql(asst.recipient_terms({"recipient_search_text": terms}),
                                              tuple("a." + c for c in dict.fromkeys(AWARD_RCP_NAMES + TX_RCP_NAMES)),
                                              tuple("a." + c for c in RCP_ID_COLS))
        where.append(f"(a.contract_award_unique_key IN (SELECT unnest(?::VARCHAR[])) OR {like})")
        args += [sorted(hit), *more]
    if words:
        if not isinstance(words, list):
            raise Pass("keywords_shape")
        hit = set()
        pats: list[str] = []
        for w in map(str, words):
            tokens = re.findall(r"[0-9A-Za-z]+", w)
            if not tokens:
                raise Pass("keyword_no_tokens")
            if mode == "award":
                rule = _desc_rule(w, "description")
                if not rule:
                    raise Pass("keyword_no_tokens")
                hit |= keys(KW_AWARD_COLS + " : (" + _keyword_match(tokens) + ")") | keys(rule[0])
            else:
                rule = _desc_rule(w)
                if not rule:
                    raise Pass("keyword_no_tokens")
                pats.append(rule[1])
                hit |= keys(KW_AWARD_COLS + ' : "' + " ".join(tokens) + '"*')
                toks = _TOKEN.findall(w.lower())
                body = re.compile(_phrase_pat(toks, False, "[^0-9a-z_\n]+", lead=False))
                hit |= {r["contract_award_unique_key"] for r in rows for c in NAME_COLS
                        if r[c] and _name_hits(body, toks[0], (str(r[c]).lower(), str(r[c]).lower()))}
            u = w.strip().upper()
            if re.fullmatch(r"[0-9A-Z-]+", u):  # _piid_like_rowids: a prefix of the contract number
                hit |= {r["contract_award_unique_key"] for r in rows
                        if str(r["award_id_piid"] or "").upper().startswith(u)}
        if pats:
            where.append("(a.contract_award_unique_key IN (SELECT unnest(?::VARCHAR[])) OR "
                         "regexp_matches(lower(coalesce(a.transaction_description, '')), ?))")
            args += [sorted(hit), "|".join(pats)]
        else:
            where.append("a.contract_award_unique_key IN (SELECT unnest(?::VARCHAR[]))")
            args.append(sorted(hit))
    return where, args


def _rekey_tx_guard(db: Any, fts: sqlite3.Connection, filters: dict[str, Any], more: list[str], more_args: list[Any],
                    words: Any = None) -> None:
    """Pass when a transaction of a re-reported award could be among the rows of a transaction answer (rows, sums):
    the answer's filters (_where over tx, plus `more`), with recipient text and keywords matched as
    _rekey_text_conds says."""
    if not _rekeyed()["rowids"]:
        return
    f = {k: v for k, v in filters.items() if k not in ("recipient_search_text", "keywords")}
    where, args, _r, _k = _where(f, fts, "tx")
    where, args = [*where, *more], [*args, *more_args]
    if not _rekey_hit(db, where, args):
        return
    tw, ta = _rekey_text_conds(fts, filters.get("recipient_search_text"), words, "tx")
    _rekey_guard(db, [*where, *tw], [*args, *ta])


def _rekey_awards_guard(db: Any, fts: sqlite3.Connection, filters: dict[str, Any]) -> None:
    """Pass when a re-reported award could meet an award search's filters, now or once FPDS's deletes arrive. Its
    award row is its latest transaction's fields plus sums over its transactions (load.AWARDS_SQL); after the
    deletes the latest is one of its transactions now, and the sums are not known. So each of its transactions is
    tried as the award row: every filter on its own fields, the earliest action date as now (it can only move
    later, which only narrows "first action on or before the end"), recipient text and keywords per
    _rekey_text_conds, and the filters on sums (award_amounts, a signing-date window) left out."""
    ids = _rekeyed()["rowids"]
    if not ids:
        return
    f = {k: v for k, v in filters.items() if k not in ("recipient_search_text", "keywords", "award_amounts")}
    if f.get("time_period"):
        f["time_period"] = [p for p in f["time_period"]
                            if not (isinstance(p, dict) and p.get("date_type") in ("date_signed", "new_awards_only"))]
    where, args, _r, _k = _where(f, fts)
    tw, ta = _rekey_text_conds(fts, filters.get("recipient_search_text"), filters.get("keywords"), "award")
    if _where_columns([*where, *tw]) - set(_rekey_rows()[0]) - {"award_first_action_date"}:
        raise Pass("pending_fpds_deletes")  # a filter on a column the kept rows lack
    _rekey_table(db)
    if db.execute("SELECT 1 FROM (SELECT *, min(action_date) OVER (PARTITION BY contract_award_unique_key) AS "
                  "award_first_action_date FROM rekey_rows) a WHERE " + " AND ".join([*where, *tw] or ["TRUE"]) +
                  " LIMIT 1", [*args, *ta]).fetchone():
        raise Pass("pending_fpds_deletes")


# Award search reads the award's own fields only (USAspending's award index: recipient, NAICS and PSC names, PSC code,
# the award description, UEI/DUNS). Modification descriptions (tx_descriptions) are not in it: matching them made
# the copy return awards live does not (2026-12-19 audit: N6523619F3501 for "cybersecurity assessment").
class _KwRows(set):
    """Award rowids a keyword search matches. desc_only: those only the description matches; pat: the RE2 pattern a
    lowercased description must match for them (the keyword index splits words at "_", live does not)."""
    desc_only: set[int] = set()
    pat: str | None = None


def _keyword_rowids(fts: sqlite3.Connection, words: list[str]) -> _KwRows:
    """Live stems the award description (singular_stemmer), not the other fields. 2026-12-24: "elevator maintenance"
    in FY2021, live 547 contracts, copy 523: the missing ones say "elevators maintenance"."""
    named: set[int] = set()
    desc: set[int] = set()
    pats: list[str] = []
    for w in words:
        tokens = re.findall(r"[0-9A-Za-z]+", w)
        rule = _desc_rule(w, "description")
        if not tokens or not rule:
            raise Pass("keyword_no_tokens")
        for q, into in ((KW_AWARD_COLS + " : (" + _keyword_match(tokens) + ")", named), (rule[0], desc)):
            rows = fts.execute("SELECT rowid FROM award_text WHERE award_text MATCH ? LIMIT ?",
                               (q, MAX_KEYWORD_MATCHES + 1)).fetchall()
            if len(rows) > MAX_KEYWORD_MATCHES:
                raise Pass("keyword_too_broad")
            into.update(r[0] for r in rows)
        pats.append(rule[1])
    out = _KwRows(named | desc)
    out.desc_only, out.pat = desc - named, "|".join(pats)
    return out


def _keyword_match(tokens: list[str]) -> str:
    """FTS5 query for one keyword, as live's phrase_prefix: the words in order, the last one a prefix. Fourth-round
    sweep 2026-12-21: a multi-word keyword was matched as the exact phrase plus the plural of its last word (#372, for
    speed), so "software engineer" in FY2026 counted 15 contracts and 0 IDVs, live 238 and 100 ("software
    engineering"). A slow match runs into the query limit and goes to live."""
    return '"' + " ".join(tokens) + '"*'


def _recipient_rowids(fts: sqlite3.Connection, terms: list[str]) -> set[int] | None:
    """Awards whose recipient name or UEI/DUNS (own or parent's) match, through the keyword index's
    recipient columns. A quoted term is an exact phrase; otherwise the last word may be partial.
    None when a term matches too many awards to list (the caller then scans instead)."""
    ids: set[int] = set()
    for t in terms:
        t = str(t)
        exact = len(t) > 1 and t.startswith('"') and t.endswith('"')
        tokens = re.findall(r"[0-9A-Za-z]+", t)
        if not tokens:
            raise Pass("recipient_no_tokens")
        phrase = '{recipient_name recipient_ids} : "' + " ".join(tokens) + '"' + ("" if exact else "*")
        rows = fts.execute("SELECT rowid FROM award_text WHERE award_text MATCH ? LIMIT ?",
                           (phrase, MAX_KEYWORD_MATCHES + 1)).fetchall()
        if len(rows) > MAX_KEYWORD_MATCHES:
            return None
        ids.update(r[0] for r in rows)
    return ids


# Recipient text as live matches it (assistance.recipient_match_sql, the same rule the assistance copy uses): an unquoted
# term is a phrase_prefix query on the names' ngram "contains" fields, so it matches when the upper-cased text occurs
# anywhere in the upper-cased name, plus a prefix match on the UEI / DUNS fields for a one-word term. The names are the
# award index's recipient name and raw parent name (recipient_parent_name_raw) for award answers, and the transaction
# index's recipient and parent name for transaction answers (sums, categories, transaction search), each transaction
# on its own names. Third-round sweep 2026-12-21: the copy matched the keyword index's recipient name by word prefix
# and took every transaction of the matched awards. "saic" signed or active in FY2025: copy 8 contracts and 5 IDVs,
# live 52 and 15 (MOSAIC ATM and others; the live rule on the copy gives 52 and 15). "booz allen" with no window: live
# 1,043 IDVs, the copy 1,033; the 13 more are exactly the awards whose raw parent name is Booz Allen's (Riverside
# Engineering, Liberty IT Solutions, Middle Bay Solutions II and others). NAICS 541512 for "booz allen" in FY2025:
# copy $2,739.19M, live $2,749.24M (the live rule on the copy's transactions: $2,749,239,151.22, live's figure).
AWARD_RCP_NAMES = ("recipient_name", "recipient_parent_name_raw")
TX_RCP_NAMES = ("recipient_name", "recipient_parent_name")
RCP_ID_COLS = ("recipient_uei", "recipient_duns", "recipient_parent_uei", "recipient_parent_duns")


def _rcp_match_sql(terms: list[str], name_cols: tuple[str, ...], id_cols: tuple[str, ...]) -> tuple[str, list[Any]]:
    """assistance.recipient_match_sql's rule (the upper-cased text anywhere in a name, an id-like one-word term as a
    prefix of the ids) written as ILIKE: the terms are printable ASCII (recipient_terms), on which ILIKE and
    contains(upper(name)) agree for every ASCII name, and ILIKE scans the 77M award names faster."""
    ors, args = [], []
    for t in terms:
        if re.search(r"[%_\\]", t):  # a LIKE wildcard in the text: compare as text (an ESCAPE clause is slow)
            part = [f"contains(upper({c}), ?)" for c in name_cols]
            args += [t] * len(name_cols)
        else:
            part = [f"{c} ILIKE ?" for c in name_cols]
            args += [f"%{t}%"] * len(name_cols)
        if id_cols and asst._ID_TERM.match(t):
            part += [f"starts_with({c}, ?)" for c in id_cols]
            args += [t] * len(id_cols)
        ors.append("(" + " OR ".join(part) + ")")
    return "(" + " OR ".join(ors) + ")", args


_WHOLE_ID = re.compile(r"^(?=.*[0-9])(?:[0-9A-Z]{12}|[0-9]{9})$")  # a whole UEI or DUNS


def _recipient_live(db: Any, terms: Any, table: str, a: str = "a.") -> tuple[str, list[Any]]:
    """The recipient text condition over alias a of `table` (awards, or tx and its per-transaction tables), or Pass:
    quoted or non-ASCII text, and a short one-word term that reaches a recipient through an id only (live expands an
    id prefix to at most 50 terms per index shard, so which of those recipients it finds is not known)."""
    up = asst.recipient_terms({"recipient_search_text": terms})
    names = AWARD_RCP_NAMES if table == "awards" else TX_RCP_NAMES
    # Award answers check against the recipient name alone: then every recipient whose id an id-like term starts is
    # also found by its name, and the award match below can leave the id columns out (they double its scan).
    seen = ("recipient_name",) if table == "awards" else TX_RCP_NAMES
    if table == "awards" and all(_WHOLE_ID.match(t) for t in up):
        # Whole UEIs / DUNS (what the tools send for a UEI): the keyword index's id column finds the awards that
        # carry them (live's prefix on a whole id is that id); such a string never sits inside a name.
        rows: set[int] = set()
        for t in up:
            rows.update(r[0] for r in _TLS.fts.execute("SELECT rowid FROM award_text WHERE award_text MATCH ?",
                                                       ('{recipient_ids} : "' + t + '"*',)))
        db.execute("CREATE OR REPLACE TEMP TABLE rcp_whole AS SELECT unnest(?::BIGINT[]) AS award_rowid",
                   [sorted(rows)])
        _TLS.rcp_key = None
        return f"{a}award_rowid IN (SELECT award_rowid FROM rcp_whole)", []
    for t in up:
        if not asst._ID_TERM.match(t):
            continue
        if len(t) >= 9 and table != "awards":
            continue  # a whole DUNS or UEI: one term, as the copy matches it
        # Every recipient id with its transactions' names (a narrow table when the hot copy is there).
        src = "hot.recipient_month" if _hot("recipient_month") else "tx"
        id_hit = " OR ".join(f"starts_with({c}, ?)" for c in RCP_ID_COLS)
        # First whether any id starts with it at all (hot.rcp_id: recipient_month's distinct ids, sorted), which is
        # cheap; the check below (an id hit whose names lack the text) upper-cases every row's names.
        if src == "hot.recipient_month" and _hot("rcp_id"):
            probe, probe_args = "SELECT 1 FROM hot.rcp_id WHERE starts_with(id, ?) LIMIT 1", [t]
        else:
            probe, probe_args = f"SELECT 1 FROM {src} WHERE {id_hit} LIMIT 1", [t] * len(RCP_ID_COLS)
        if not db.execute(probe, probe_args).fetchone():
            continue
        name_hit = " OR ".join(f"contains(upper(coalesce({c}, '')), ?)" for c in seen)
        if db.execute(f"SELECT 1 FROM {src} WHERE ({id_hit}) AND NOT ({name_hit}) LIMIT 1",
                      [t] * (len(RCP_ID_COLS) + len(seen))).fetchone():
            if len(t) < 9:
                raise Pass("recipient_id_prefix")
            break  # a whole id: the award match below reads the id columns too
    else:
        if table == "awards":
            # No id reaches a recipient its name does not: names alone.
            sql, args = _rcp_match_sql(up, tuple(a + c for c in names), ())
            return _recipient_award_ids(db, up, sql, args, a, names_only=True)
    sql, args = _rcp_match_sql(up, tuple(a + c for c in names), tuple(a + c for c in RCP_ID_COLS))
    if table != "awards":
        return sql, args
    return _recipient_award_ids(db, up, sql, args, a)


# Above this many (award, name) pairs under the matched names, the listing through hot.rcp_award is not tried (its
# distinct ids would be built in memory only to find more than MAX_KEYWORD_MATCHES): the condition itself is used.
RCP_PAIRS_MAX = 4 * MAX_KEYWORD_MATCHES


def _recipient_award_ids(db: Any, up: list[str], sql: str, args: list[Any], a: str,
                         names_only: bool = False) -> tuple[str, list[Any]]:
    """Award answers: the matched award ids, found once per question (a count asks for contracts and IDVs, each with
    the history check: one search instead of several); the answers then read the hot copy by id. names_only (sql
    matches the name columns alone) with hot.rcp_name / hot.rcp_award (build_hot.py): the same rule on the distinct
    names, then their awards by name_id (an award matches when any of its names does), about 0.05 s against 3-6 s
    for the scan. Otherwise the scan of the base table's name columns (the hot display table lacks the raw parent
    name)."""
    key = (id(db), getattr(_TLS, "base", None), tuple(up), sql)
    if getattr(_TLS, "rcp_key", None) != key:
        _TLS.rcp_key = None
        if names_only and _hot("rcp_name") and _hot("rcp_award"):
            nsql, nargs = _rcp_match_sql(up, ("name",), ())
            hit = db.execute(f"SELECT name_id, awards FROM hot.rcp_name WHERE {nsql}", nargs).fetchall()
            if sum(r[1] for r in hit) > RCP_PAIRS_MAX:
                return sql, args  # far too many to list: the condition itself
            # The ids as a list (a subquery on rcp_name would not prune rcp_award's row groups by name_id).
            db.execute("CREATE OR REPLACE TEMP TABLE rcp_ids AS SELECT DISTINCT award_rowid FROM hot.rcp_award "
                       "WHERE name_id IN (SELECT unnest(?::INTEGER[])) LIMIT ?",
                       [[r[0] for r in hit], MAX_KEYWORD_MATCHES + 1])
        else:
            db.execute("CREATE OR REPLACE TEMP TABLE rcp_ids AS SELECT a.award_rowid FROM awards a WHERE " + sql
                       + " LIMIT ?", [*args, MAX_KEYWORD_MATCHES + 1])
        _TLS.rcp_n = db.execute("SELECT count(*) FROM rcp_ids").fetchone()[0]
        _TLS.rcp_key = key
    if _TLS.rcp_n > MAX_KEYWORD_MATCHES:
        return sql, args  # too many to list: the condition itself
    return f"{a}award_rowid IN (SELECT award_rowid FROM rcp_ids)", []


def _recipient_like(terms: list[Any], a: str = "a.") -> tuple[str, list[Any]]:
    """The scan form of the recipient match (used when a term matches too many awards to list)."""
    ors, args = [], []
    for t in terms:
        up = str(t).strip('"').upper()
        if up.isascii():
            part = [f"{a}recipient_name ILIKE ?", f"{a}recipient_parent_name ILIKE ?"]
        else:
            part = [f"upper({a}recipient_name) LIKE ?", f"upper({a}recipient_parent_name) LIKE ?"]
        args += [f"%{up}%", f"%{up}%"]
        if not re.search(r"[^0-9A-Z-]", up):  # UEI / DUNS values hold only 0-9, A-Z and '-'
            part += [f"{a}recipient_uei LIKE ?", f"{a}recipient_duns LIKE ?", f"{a}recipient_parent_uei LIKE ?",
                     f"{a}recipient_parent_duns LIKE ?"]
            args += [f"{up}%"] * 4
        ors.append("(" + " OR ".join(part) + ")")
    return "(" + " OR ".join(ors) + ")", args


def _recipient_too_broad(fts: sqlite3.Connection, terms: list[Any]) -> bool:
    """Whether _recipient_rowids would give up (None) on these terms, counting matches without listing them."""
    for t in terms:
        t = str(t)
        exact = len(t) > 1 and t.startswith('"') and t.endswith('"')
        tokens = re.findall(r"[0-9A-Za-z]+", t)
        if not tokens:
            raise Pass("recipient_no_tokens")
        phrase = '{recipient_name recipient_ids} : "' + " ".join(tokens) + '"' + ("" if exact else "*")
        n = fts.execute("SELECT count(*) FROM (SELECT rowid FROM award_text WHERE award_text MATCH ? LIMIT ?)",
                        (phrase, MAX_KEYWORD_MATCHES + 1)).fetchone()[0]
        if n > MAX_KEYWORD_MATCHES:
            return True
    return False


def _where(filters: dict[str, Any], fts: sqlite3.Connection,
           table: str = "awards", relax_history: bool = False) -> tuple[list[str], list[Any], set[int] | None, list[str]]:
    """WHERE parts over `table` (awards, or tx for transaction-level answers), aliased a. relax_history: the
    conditions an award with history before the copy could meet in live (_history_guard): its first action is
    earlier than the copy's, so the default window keeps only "latest action on or after the start", and its
    obligated total is unknown, so award amounts are left out."""
    unknown = set(filters) - SUPPORTED_FILTERS
    if unknown:
        raise Pass("filter_" + sorted(unknown)[0])
    where: list[str] = []
    args: list[Any] = []
    group = "all" if filters.get("award_type_codes") == ["*ALL*"] else _group(filters.get("award_type_codes"))
    if group == "all":
        pass
    elif group == "idvs":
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
        # Live's rule (_recipient_live): the text anywhere in the name or the parent's name, not the keyword index's
        # word-prefix match on the recipient name alone.
        sql, more = _recipient_live(_TLS.db, terms, table)
        where.append(sql)
        args += more

    ids = filters.get("award_ids")
    if ids:
        for v in ids:
            if v.startswith('"'):
                raise Pass("award_id_quoted")
        where.append("a.award_id_piid IN (" + ",".join("?" * len(ids)) + ")")  # stored uppercase; keeps the index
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
        # Live reads each listed code as a node of the PSC tree: a family ("D", "D3", "R4", "AC1") matches every
        # code under it, as NAICS does. Fourth-round sweep 2026-12-21: DHS FY2025 with psc_codes ["D3"], the copy
        # counted 0 contracts and 0 IDVs, live 531 and 84 (the copy matched the four-character code exactly); by
        # category with ["R4"] the copy listed nothing, live R425, R408, R499... Anything but upper-case letters and
        # digits (live refuses lower case) passes.
        if not isinstance(psc, list) or not all(isinstance(c, str) and _PSC_NODE.match(c) for c in psc):
            raise Pass("psc_shape")
        where.append("(" + " OR ".join("starts_with(a.product_or_service_code, ?)" for _ in psc) + ")")
        args += list(psc)

    if not filters.get("time_period"):
        # No window: only what live's search indexes hold (SEARCH_START). Callers that take the window out of the
        # filters (transactions, categories, over time) add their own, which starts no earlier.
        where.append("a.action_date >= ?")
        args.append(SEARCH_START)
    for p in filters.get("time_period") or []:
        if len(filters["time_period"]) > 1:
            raise Pass("many_periods")
        start = p.get("start_date") or "2007-10-01"
        end = p.get("end_date") or "2099-12-31"
        dt = p.get("date_type")
        if dt is None and relax_history:
            where.append("a.action_date >= ?")
            args.append(start)
        elif dt is None:
            where.append("a.action_date >= ? AND a.award_first_action_date <= ?")
            args += [start, end]
        elif dt == "action_date":
            where.append("a.action_date BETWEEN ? AND ?")
            args += [start, end]
        elif dt in ("date_signed", "new_awards_only") and relax_history:
            # Its signing is on or before the copy's first action of it: in the window only if that is not before.
            where.append("a.award_first_action_date >= ?")
            args.append(start)
        elif dt in ("date_signed", "new_awards_only"):
            # The award's first action (its signing) falls in the window. Counts can differ slightly from live.
            where.append("a.award_first_action_date BETWEEN ? AND ?")
            args += [start, end]
        elif dt == "last_modified_date":
            where.append("CAST(a.last_modified_date AS DATE) BETWEEN ? AND ?")
            args += [start, end]
        else:
            raise Pass("date_type")

    for b in [] if relax_history else filters.get("award_amounts") or []:
        if len(filters["award_amounts"]) > 1:
            raise Pass("many_amounts")
        if b.get("lower_bound") is not None:
            where.append(f"a.{OBLIGATION} >= ?")
            args.append(b["lower_bound"])
        if b.get("upper_bound") is not None:
            where.append(f"a.{OBLIGATION} <= ?")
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


def _from_where(db: Any, filters: dict[str, Any], fts: sqlite3.Connection,
                need: set[str] | frozenset[str] = frozenset(), history: list | None = None) -> tuple[str, list[Any]]:
    """FROM + WHERE over awards (alias a). `need` names the other columns of a the caller reads (its sort).
    history: a list that receives (FROM + WHERE, args) over the same rows for the awards with history before the
    copy that could meet these filters in live (_where relax_history, INCOMPLETE_SQL); see _history_guard."""
    where, args, rowids, kw = _where(filters, fts)
    hwhere: list[str] = []
    hargs: list[Any] = []
    if history is not None:
        # Keywords only pick the rows (kw_ids below); the relaxed conditions are the rest.
        hwhere, hargs, _r, _k = _where({k: v for k, v in filters.items() if k != "keywords"}, fts,
                                       relax_history=True)
        hwhere = [*hwhere, INCOMPLETE_SQL]
        need = set(need) | HISTORY_COLS | _where_columns(hwhere)
    cols = sorted(_where_columns(where) | set(need) | {"award_rowid", "contract_award_unique_key", "award_id_piid"})
    awards = "hot.award_display" if _display(db, cols) else "awards"  # the side file holds every column read here
    source = awards
    if rowids is not None:
        by_piid = _piid_like_rowids(db, filters.get("keywords") or [])
        desc_only = rowids.desc_only - by_piid
        db.execute("CREATE OR REPLACE TEMP TABLE kw_ids AS SELECT unnest(?::BIGINT[]) AS award_rowid, FALSE AS kw_desc "
                   "UNION ALL SELECT unnest(?::BIGINT[]), TRUE",
                   [sorted((rowids | by_piid) - desc_only), sorted(desc_only)])
        source = f"(SELECT * FROM {awards} SEMI JOIN kw_ids USING (award_rowid))"
        if desc_only and (awards == "awards" or _display(db, [*cols, KW_DESC])):
            # Of the awards only the description matches, those with a "_" in it are checked again (see _KwRows).
            pat = rowids.pat.replace("'", "''")
            source = (f"(SELECT a.* FROM {awards} a JOIN kw_ids k USING (award_rowid) WHERE NOT (k.kw_desc AND "
                      f"contains(a.{KW_DESC}, '_') AND NOT regexp_matches(lower(a.{KW_DESC}), '{pat}')))")
    ids = filters.get("award_ids")
    if ids and rowids is None:
        # Pull only these contract numbers through the index; any other filter on the full table scans it.
        # Only the columns the filters, sort and paging read: a cold read of all ~300 columns is slow.
        col_sql = ", ".join(f'"{c}"' for c in cols)
        db.execute(f"CREATE OR REPLACE TEMP TABLE piid_rows AS SELECT {col_sql} FROM {awards} WHERE FALSE")
        for v in dict.fromkeys(str(x).upper() for x in ids):
            if awards == "awards":
                db.execute(f"INSERT INTO piid_rows SELECT {col_sql} FROM awards WHERE award_id_piid = ?", [v])
                continue
            found = [r[0] for r in _piid_rows(db, v)]
            if found:
                db.execute(f"INSERT INTO piid_rows SELECT {col_sql} FROM hot.award_display WHERE award_rowid IN "
                           f"({','.join('?' * len(found))})", found)
        source = "piid_rows"
    sql = f" FROM {source} a WHERE " + " AND ".join(where or ["TRUE"])
    if history is not None:
        history.append((f" FROM {source} a WHERE " + " AND ".join(hwhere), hargs))
    return sql, args


def _history_guard(db: Any, history: list, strict: tuple[str, list[Any]] | None = None,
                   amounts: bool = False) -> None:
    """Pass ("award_history_before_copy") when an award with history before the copy could change the answer.
    `history` is what _from_where put there. Without `strict` (award search: its rows show Award Amount and Start
    Date, and its sorts read them) any such award that could match passes. With `strict` (counts, which read
    membership only): it passes when such an award matches the relaxed filters but not the copy's own (live counts
    it, the copy does not), or when `amounts` (an award amount filter or a signing-date window: its total or signing
    date is unknown) and any could match."""
    hsql, hargs = history[0]
    if strict is None or amounts:
        if db.execute("SELECT 1" + hsql + " LIMIT 1", hargs).fetchone():
            raise Pass("award_history_before_copy")
        return
    ssql, sargs = strict
    loose = db.execute("SELECT count(*)" + hsql, hargs).fetchone()[0]
    if loose and loose != db.execute("SELECT count(*)" + ssql + " AND " + INCOMPLETE_SQL, sargs).fetchone()[0]:
        raise Pass("award_history_before_copy")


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
    "Award Amount": (OBLIGATION, _money),
    "Total Outlays": ("total_outlayed_amount_for_overall_award", _money),
    "Contract Award Type": ("award_type", None),
    "Award Type": ("award_type", None),
    "Start Date": ("award_base_start_date", _day),
    "End Date": ("period_of_performance_current_end_date", _day),
    "Last Date to Order": ("ordering_period_end_date", _day),
    "generated_internal_id": ("contract_award_unique_key", None),
    "Last Modified Date": ("last_modified_date", _stamp),
}
SORTABLE = {"Award ID", "Recipient Name", "Award Amount", "Start Date", "End Date", "Last Date to Order",
            "Awarding Agency", "Awarding Sub Agency", "Funding Agency", "Description", "Contract Award Type",
            "Last Modified Date", "Total Outlays"}


def _two_phase(db: Any, cols: str, frm: str, args: list[Any], order_by: str, limit: int,
               offset: int) -> tuple[list[tuple], list[str]]:
    """Filter, sort and page on award ids alone, then read the display columns for just those rows
    (sorting wide rows made keyword searches take tens of seconds). Rows come back in the page's order."""
    ids = [r[0] for r in db.execute("SELECT a.award_rowid" + frm + f" ORDER BY {order_by} LIMIT ? OFFSET ?",
                                    [*args, limit, offset]).fetchall()]
    src = _awards_by_rowid(db, cols)  # hot.award_display: sorted by award_rowid, a page reads its row groups only
    if not ids:
        db.execute(f"SELECT award_rowid, {cols} FROM {src} WHERE FALSE")
        return [], [d[0] for d in db.description][1:]
    got = db.execute(f"SELECT award_rowid, {cols} FROM {src} WHERE award_rowid IN ({','.join('?' * len(ids))})",
                     ids).fetchall()
    names = [d[0] for d in db.description][1:]
    by_id = {r[0]: r[1:] for r in got}
    return [by_id[i] for i in ids if i in by_id], names


def _zero_outlays(db: Any, rowids: list[int]) -> set[int]:
    """Which of these awards, whose outlay the bulk files leave blank, live shows as 0 rather than null: those with
    account data. The files name the accounts that funded an award once an agency has reported it in its account
    submissions, and live's outlay is null only without one (2026-12-24: 334 of 334 blank outlays sorted this way,
    147 live zeros and 187 live nulls)."""
    if not rowids:
        return set()
    return {r[0] for r in db.execute(
        f"SELECT award_rowid FROM awards WHERE award_rowid IN ({','.join('?' * len(rowids))}) "
        "AND coalesce(treasury_accounts_funding_this_award, '') <> ''", list(rowids)).fetchall()}


def spending_by_award(body: dict[str, Any]) -> dict[str, Any]:
    if body.get("subawards") or body.get("spending_level") not in (None, "awards"):
        raise Pass("subawards")
    if set(body) - {"subawards", "limit", "page", "sort", "order", "filters", "fields", "spending_level"}:
        raise Pass("body_keys")
    filters = body.get("filters") or {}
    codes = filters.get("award_type_codes")
    if asst.enabled() and isinstance(codes, list) and set(codes) & asst.CODES:
        if not set(codes) <= asst.CODES:
            raise Pass("award_type_mix")
        db, _fts = _connections()
        return asst.search_awards(db, asst.ready(db), body, _toptier_id, _slug, SEARCH_MESSAGE)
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
    col = AWARD_FIELDS[sort][0]
    history: list = []
    frm, args = _from_where(db, filters, fts, {col}, history)
    _history_guard(db, history)
    need = {"naics_code", "naics_description", "product_or_service_code", "product_or_service_code_description",
            "awarding_agency_name", "contract_award_unique_key", col}
    need |= {AWARD_FIELDS[f][0] for f in fields if f in AWARD_FIELDS}
    outlay_col = AWARD_FIELDS["Total Outlays"][0]
    if outlay_col in need:
        need.add("award_rowid")
    cols = ", ".join(f'"{c}"' for c in sorted(need))
    _rekey_awards_guard(db, fts, filters)
    rows, names = _two_phase(db, cols, frm, args, f"a.\"{col}\" {order} NULLS LAST, a.contract_award_unique_key {order}",
                             limit + 1, (page - 1) * limit)
    if sort == "Total Outlays":
        # A blank outlay that live holds as 0 sorts among the zeros there and last here: only pages before them agree.
        at = names.index(outlay_col)
        if any(r[at] is None or (r[at] >= 0 if order == "ASC" else r[at] <= 0) for r in rows):
            raise Pass("outlay_sort_blank")
    has_next = len(rows) > limit
    rows = rows[:limit]
    zero = set()
    if "Total Outlays" in fields:
        at, rid = names.index(outlay_col), names.index("award_rowid")
        zero = _zero_outlays(db, [r[rid] for r in rows if r[at] is None])
    psc_names = _psc_names() if "PSC" in fields else {}
    results = []
    for r in rows:
        row = dict(zip(names, r))
        if row.get("award_rowid") in zero:
            row[outlay_col] = 0.0
        out: dict[str, Any] = {"internal_id": None}
        for f in fields:
            if f == "NAICS":
                out[f] = _code_desc(row["naics_code"], row["naics_description"])
            elif f == "PSC":
                # Live names a code from its PSC table; the award carries the name as it was filed.
                psc = row["product_or_service_code"]
                out[f] = _code_desc(psc, psc_names.get(str(psc)) or row["product_or_service_code_description"])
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


CONTRACTS_ONLY_NOTE = ("Answered from a copy of USAspending's contract data: contracts and IDVs only. Grants, loans, "
                       "direct payments and other assistance are not included (shown as 0).")


def _contracts_only_pass(note: bool) -> None:
    """A question that also covers grants, loans or other assistance the copy cannot answer goes to live, unless
    USASPENDING_COPY_INEXACT lists contracts_only. The contracts-only answer said so in its messages, but its zeros
    were wrong (2026-12-24, FY2026 "body armor": the copy said 0 grants, live 36)."""
    if note and "contracts_only" not in INEXACT:
        raise Pass("contracts_only")


def spending_by_award_count(body: dict[str, Any]) -> dict[str, Any]:
    filters = dict(body.get("filters") or {})
    if set(body) - {"filters", "subawards", "spending_level"} or body.get("subawards"):
        raise Pass("body_keys")
    if "award_type_codes" in filters:
        raise Pass("count_with_type")  # the tools count across all groups
    # Assistance counts are known to be zero only when a filter exists solely on contracts (a PIID lookup,
    # or a NAICS / PSC / set-aside / competition / pricing filter). Otherwise the copy still answers, for
    # contracts and IDVs only, and says so in messages.
    contract_only = {"award_ids", "naics_codes", "psc_codes", "set_aside_type_codes",
                     "extent_competed_type_codes", "contract_pricing_type_codes"}
    note = not contract_only & set(k for k, v in filters.items() if v)
    _check_window(filters)
    db, fts = _connections()
    assisted = _assistance_counts(db, filters)  # None: the copy holds no assistance answer for this question
    contract_filters = filters
    if assisted is not None:
        note = False
        contract_filters = {k: v for k, v in filters.items() if k != "program_numbers"}
    _contracts_only_pass(note)
    counts = {}
    ids = filters.get("award_ids")
    if set(k for k, v in filters.items() if v) == {"award_ids"} and all(isinstance(v, str) and not v.startswith('"') for v in ids):
        # Contract-number lookup: one indexed equality per id (an IN list with a type filter skips the index).
        # No window: only awards last active on or after SEARCH_START, as live's award index holds.
        counts = {"contracts": 0, "idvs": 0}
        for v in dict.fromkeys(x.upper() for x in ids):
            if _keys_ok(db) and _display(db, ("award_or_idv_flag", "action_date")):
                got, _names = _display_by_rowid(db, "award_or_idv_flag, action_date", [r[0] for r in _piid_rows(db, v)])
                for _rid, flag, day in got:
                    if day is not None and str(day)[:10] >= SEARCH_START:
                        counts["idvs" if flag == "IDV" else "contracts"] += 1
                continue
            for flag, n in db.execute("SELECT award_or_idv_flag, count(*) FROM awards WHERE award_id_piid = ? "
                                      "AND action_date >= ? GROUP BY 1", [v, SEARCH_START]).fetchall():
                counts["idvs" if flag == "IDV" else "contracts"] += n
    if assisted is not None and filters.get("program_numbers"):  # contracts carry no assistance listing
        counts = {"contracts": 0, "idvs": 0}
    for group, codes in (() if counts else (("contracts", CONTRACT_CODES), ("idvs", IDV_CODES))):
        # A re-reported award counts once whatever its transactions say only for a contract-number lookup (its PIID
        # and award/IDV flag are on every transaction): any other filter is checked (_rekey_awards_guard).
        _rekey_awards_guard(db, fts, {**contract_filters, "award_type_codes": codes})
        history: list = []
        frm, args = _from_where(db, {**contract_filters, "award_type_codes": codes}, fts, history=history)
        # A signing-date window (date_signed, new_awards_only) reads its signing date, which the copy does not hold:
        # second-round sweep 2026-12-21, Coast Guard NAICS 334511 signed in FY2025: the copy counted 256 contracts,
        # live 208; the 48 more were awards begun before the copy whose first action in the copy is in FY2025.
        signed = any(isinstance(p, dict) and p.get("date_type") in ("date_signed", "new_awards_only")
                     for p in contract_filters.get("time_period") or [])
        _history_guard(db, history, (frm, args), amounts=bool(contract_filters.get("award_amounts")) or signed)
        counts[group] = db.execute("SELECT count(*)" + frm, args).fetchone()[0]
    # Without the assistance copy, a PIID-shaped id never names a grant, loan or other assistance award (those use
    # FAIN/URI) and other questions are answered for contracts and IDVs only (said in messages).
    a = assisted or {}
    return {
        "results": {"contracts": counts["contracts"], "direct_payments": a.get("direct_payments", 0),
                    "grants": a.get("grants", 0), "idvs": counts["idvs"], "loans": a.get("loans", 0),
                    "other": a.get("other", 0)},
        "spending_level": "awards",
        "messages": [SEARCH_MESSAGE] + ([CONTRACTS_ONLY_NOTE] if note else []),
    }


def _assistance_counts(db: Any, filters: dict[str, Any]) -> dict[str, int] | None:
    """Assistance award counts for spending_by_award_count, or None when the assistance copy is off, not usable now,
    or cannot answer these filters exactly (the count then stays contracts-only, as without it)."""
    if not asst.enabled():
        return None
    try:
        meta = asst.ready(db)
        return asst.award_counts(db, meta, filters)
    except Pass as p:
        # The assistance copy missing part of the current fiscal year (asst.fy_gap_start): the whole count goes live,
        # not a contracts-only answer showing 0 grants.
        if filters.get("program_numbers") or str(p) == asst.GAP_REASON:
            raise
        return None


_IDC_BY_TEXT = {"INDEFINITE DELIVERY / REQUIREMENTS": "A", "INDEFINITE DELIVERY / INDEFINITE QUANTITY": "B",
                "INDEFINITE DELIVERY / DEFINITE QUANTITY": "C"}


# Only the columns an answer uses: a cold read of all ~300 columns takes seconds on the origin server's disk.
TX_COLS = ("contract_transaction_unique_key, award_or_idv_flag, award_type_code, award_type, idv_type_code, idv_type, type_of_idc_code, type_of_idc, action_date, action_type_code, action_type, modification_number, transaction_description, federal_action_obligation")
CHILD_COLS = ("contract_award_unique_key, award_id_piid, parent_award_agency_id, award_or_idv_flag, award_has_base, "
              "award_type, idv_type, prime_award_base_transaction_description, funding_agency_name, "
              "awarding_agency_name, ordering_period_end_date, award_sum_obligation, "
              "period_of_performance_current_end_date, award_base_start_date")


def _idc_type(t: dict[str, Any]) -> tuple[str, str]:
    """Live labels an IDC transaction by its IDC kind (IDV_B_A/B/C and its long name). Other IDV kinds'
    live wording isn't confirmed, so those pass to live rather than guess."""
    text = (t.get("type_of_idc") or "").strip().upper()
    code = t.get("type_of_idc_code") or _IDC_BY_TEXT.get(text)
    if t.get("idv_type_code") != "B" or code not in ("A", "B", "C") or text not in _IDC_BY_TEXT:
        raise Pass("idv_type_label")
    return "IDV_B_" + code, text


def transactions(body: dict[str, Any]) -> dict[str, Any]:
    award_id = body.get("award_id")
    if asst.enabled() and isinstance(award_id, str) and award_id.startswith("ASST_"):
        # USAspending's transactions endpoint returns the stored (nullable) amounts; the assistance files print every
        # empty amount as 0, so the copy cannot tell 0 from null.
        raise Pass("assistance_transactions")
    if not isinstance(award_id, str) or not award_id.startswith(("CONT_AWD_", "CONT_IDV_")):
        raise Pass("award_id_form")
    _rekeyed_award(award_id)
    sort = body.get("sort") or "action_date"
    sort_cols = {"action_date": "action_date", "modification_number": "modification_number",
                 "federal_action_obligation": "federal_action_obligation"}
    if sort not in sort_cols:
        raise Pass("tx_sort")
    order = "DESC" if body.get("order") == "desc" else "ASC"
    limit = int(body.get("limit") or 10)
    page = int(body.get("page") or 1)
    db, _ = _connections()
    # Fetch by the indexed key alone and sort here: ORDER BY ... LIMIT makes DuckDB scan every transaction.
    src = "hot.tx_by_award" if _hot("tx_by_award") else "tx"  # hot: one award's rows sit together
    every = db.execute("SELECT " + TX_COLS + f" FROM {src} WHERE contract_award_unique_key = ?", [award_id]).fetchall()
    if not every:
        raise Pass("award_not_in_copy")
    names = [d[0] for d in db.description]
    ci, mi, ki = names.index(sort_cols[sort]), names.index("modification_number"), names.index("contract_transaction_unique_key")
    if _history_short(every, names.index("action_date"), mi, ki):
        raise Pass("award_history_before_copy")  # live lists the earlier transactions too (see INCOMPLETE_SQL)
    present = [r for r in every if r[ci] is not None]
    present.sort(key=lambda r: (r[ci], r[mi] or "", r[ki]), reverse=(order == "DESC"))
    ordered = present + sorted((r for r in every if r[ci] is None), key=lambda r: (r[mi] or "", r[ki]),
                               reverse=(order == "DESC"))
    rows = ordered[(page - 1) * limit:(page - 1) * limit + limit + 1]
    has_next = len(rows) > limit
    out = []
    for r in rows[:limit]:
        t = dict(zip(names, r))
        is_idv = t["award_or_idv_flag"] == "IDV"
        out.append({
            "id": "CONT_TX_" + t["contract_transaction_unique_key"],
            "type": _idc_type(t)[0] if is_idv else t["award_type_code"],
            "type_description": _idc_type(t)[1] if is_idv else t["award_type"],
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
CHILD_SORT_COLS = {"period_of_performance_start_date": "award_base_start_date",
                   "period_of_performance_current_end_date": "period_of_performance_current_end_date",
                   "last_date_to_order": "ordering_period_end_date", "obligated_amount": OBLIGATION,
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
    if not _key_exists(db, award_id):
        raise Pass("idv_not_in_copy")
    if _idv_short(db, award_id):
        raise Pass("idv_history_before_copy")
    if kind == "child_awards":
        cond, args = "a.parent_award_id_piid = ? AND a.parent_award_agency_id = ? AND a.award_or_idv_flag = 'AWARD'", [piid, agency]
    elif kind == "child_idvs":
        cond, args = "a.parent_award_id_piid = ? AND a.parent_award_agency_id = ? AND a.award_or_idv_flag = 'IDV'", [piid, agency]
    elif kind == "grandchild_awards":
        # Orders name their parent by the agency in its key. A child IDV's current agency code can differ from it:
        # GSA moved GS02FXA005 from 4730 to 4732, and its 433 orders still say 4730 (2026-12-24).
        # The child IDVs come from the hot copy sorted by parent PIID when it is there (the base has no indexes).
        kids = "hot.idv_kids" if _kids_source(db, AMOUNT_COLS + ", parent_award_id_piid") == "hot.idv_kids" else "awards"
        cond = ("a.award_or_idv_flag = 'AWARD' AND (a.parent_award_id_piid, a.parent_award_agency_id) IN ("
                f"SELECT award_id_piid, right(contract_award_unique_key, 4) FROM {kids} WHERE parent_award_id_piid = ? "
                "AND parent_award_agency_id = ? AND award_or_idv_flag = 'IDV')")
        args = [piid, agency]
    else:
        raise Pass("child_type")
    col = CHILD_SORT_COLS[sort]
    # A re-reported child (see _rekeyed_compute) on any page changes the amounts and the order: pass. The SQL paths
    # ask the same source with the same conditions; the in-memory path checks its list below.
    bad = _rekeyed()["keys"]
    src = "hot.idv_kids" if _kids_source(db, CHILD_COLS) == "hot.idv_kids" else "awards"
    if bad and (src == "hot.idv_kids" or kind == "grandchild_awards") and db.execute(
            f"SELECT 1 FROM {src} a WHERE {cond} AND a.contract_award_unique_key IN ({','.join('?' * len(bad))}) "
            "LIMIT 1", [*args, *bad]).fetchone():
        raise Pass("pending_fpds_deletes")
    # A child with history before the copy (see INCOMPLETE_SQL): its amount and start date are short, so it may
    # sit anywhere in live's order. The in-memory path checks its list below.
    early = sorted(_early_base())
    short = "a.award_has_base IS NOT TRUE" + (
        f" OR a.contract_award_unique_key IN ({','.join('?' * len(early))})" if early else "")
    if (src == "hot.idv_kids" or kind == "grandchild_awards") and db.execute(
            f"SELECT 1 FROM {src} a WHERE {cond} AND ({short}) LIMIT 1", [*args, *early]).fetchone():
        raise Pass("award_history_before_copy")
    # A child IDV with history before the copy: its grandchildren list misses the orders placed before (_idv_short).
    if kind == "grandchild_awards" and db.execute(
            f"SELECT 1 FROM {src} a WHERE a.parent_award_id_piid = ? AND a.parent_award_agency_id = ? "
            f"AND a.award_or_idv_flag = 'IDV' AND ({short}) LIMIT 1", [piid, agency, *early]).fetchone():
        raise Pass("idv_history_before_copy")
    if _kids_source(db, CHILD_COLS) == "hot.idv_kids":  # every child and grandchild has a parent PIID
        # Sorted by parent PIID: the filter, sort and page run in SQL (an IDV can have 700k+ children).
        rows = db.execute(f"SELECT {CHILD_COLS} FROM hot.idv_kids a WHERE {cond} ORDER BY a.\"{col}\" {order} "
                          f"NULLS LAST, a.contract_award_unique_key {order} LIMIT ? OFFSET ?",
                          [*args, limit + 1, (page - 1) * limit]).fetchall()
        names = [d[0] for d in db.description]
    elif kind in ("child_awards", "child_idvs"):
        # Indexed fetch on the parent PIID alone, then filter and sort here (ORDER BY ... LIMIT scans the table).
        every = db.execute("SELECT " + CHILD_COLS + f" FROM {_kids_source(db, CHILD_COLS)} WHERE parent_award_id_piid = ?",
                           [piid]).fetchall()
        names = [d[0] for d in db.description]
        ai, fi, ci, ki = (names.index(n) for n in ("parent_award_agency_id", "award_or_idv_flag", col,
                                                   "contract_award_unique_key"))
        want = "AWARD" if kind == "child_awards" else "IDV"
        mine = [r for r in every if r[ai] == agency and r[fi] == want]
        _rekeyed_award(*(r[ki] for r in mine))
        bi = names.index("award_has_base")
        if any(_short_award(r[bi], r[ki]) for r in mine):
            raise Pass("award_history_before_copy")
        present = sorted((r for r in mine if r[ci] is not None), key=lambda r: (r[ci], r[ki]), reverse=(order == "DESC"))
        nulls = sorted((r for r in mine if r[ci] is None), key=lambda r: r[ki], reverse=(order == "DESC"))
        rows = (present + nulls)[(page - 1) * limit:(page - 1) * limit + limit + 1]
    else:
        rows, names = _two_phase(db, CHILD_COLS, f" FROM awards a WHERE {cond}", args,
                                 f"a.\"{col}\" {order} NULLS LAST, a.contract_award_unique_key {order}",
                                 limit + 1, (page - 1) * limit)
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
            "obligated_amount": _money(a[OBLIGATION]),
            "period_of_performance_current_end_date": _day(a["period_of_performance_current_end_date"]),
            "period_of_performance_start_date": _day(a["award_base_start_date"]),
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


def _recipient_hash(uei: str | None, duns: str | None, has_parent: bool, name: str | None = None) -> str | None:
    import hashlib
    import uuid
    if uei:
        key = "uei-" + uei
    elif duns:
        key = "duns-" + duns
    elif name:
        key = "name-" + name
    else:
        return None
    return str(uuid.UUID(hashlib.md5(key.upper().encode()).hexdigest())) + ("-C" if has_parent else "-R")


ACT_KEY_COLS = ("contract_award_unique_key, award_id_piid, parent_award_id_piid, parent_award_agency_id, award_or_idv_flag, "
                "awarding_sub_agency_code, award_sum_obligation, award_has_base")
ACT_EDGE_COLS = ", potential_total_value_of_award, period_of_performance_potential_end_date"
ACT_PAGE_COLS = ("contract_award_unique_key, award_has_base, awarding_agency_name, potential_total_value_of_award, "
                 "period_of_performance_potential_end_date, award_base_start_date, recipient_name, recipient_uei, "
                 "recipient_duns, recipient_parent_uei, recipient_parent_duns")

MAX_ACTIVITY_CHILDREN = 50_000



def _rows(db: Any, sql: str, args: list[Any]) -> list[dict[str, Any]]:
    rows = db.execute(sql, args).fetchall()
    names = [d[0] for d in db.description]
    return [dict(zip(names, r)) for r in rows]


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
    if not _key_exists(db, award_id):
        raise Pass("idv_not_in_copy")
    if _idv_short(db, award_id):
        raise Pass("idv_history_before_copy")
    hide = bool(body.get("hide_edge_cases"))
    cols = ACT_KEY_COLS + (ACT_EDGE_COLS if hide else "")
    def keep(a):
        return a["award_or_idv_flag"] == "AWARD" and (not hide or (
            a[OBLIGATION] is not None and a["potential_total_value_of_award"] is not None
            and a["period_of_performance_potential_end_date"] is not None))
    # Parent-PIID equality / IN list alone uses the index; any second condition makes DuckDB scan all 77M awards.
    # Fetch only the columns that filter and sort, then the display columns for the one page.
    kids_src = _kids_source(db, cols)
    level1 = [a for a in _rows(db, f"SELECT {cols} FROM {kids_src} WHERE parent_award_id_piid = ?", [piid])
              if a["parent_award_agency_id"] == agency]
    if len(level1) > MAX_ACTIVITY_CHILDREN:
        raise Pass("idv_too_many_children")
    kids = [(a, False, award_id) for a in level1 if keep(a)]
    parents = [p for p in level1 if p["award_or_idv_flag"] == "IDV" and p["award_id_piid"] is not None
               and _IDV_KEY.match(p["contract_award_unique_key"] or "")]
    if any(_short_award(p["award_has_base"], p["contract_award_unique_key"]) for p in parents):
        raise Pass("idv_history_before_copy")  # a child IDV's grandchildren miss orders before the copy (_idv_short)
    if parents:
        piids = list(dict.fromkeys(p["award_id_piid"] for p in parents))
        by_parent = {}
        for a in _rows(db, f"SELECT {cols} FROM {kids_src} WHERE parent_award_id_piid IN ({','.join('?' * len(piids))})", piids):
            by_parent.setdefault(a["parent_award_id_piid"], []).append(a)
        for p in parents:
            kids += [(a, True, p["contract_award_unique_key"]) for a in by_parent.get(p["award_id_piid"], [])
                     # The agency in the child IDV's key, not its current code (see grandchild_awards in idv_children).
                     if a["parent_award_agency_id"] == p["contract_award_unique_key"][-4:] and keep(a)]
    _rekeyed_award(*(k[0]["contract_award_unique_key"] for k in kids))
    if any(_short_award(k[0]["award_has_base"], k[0]["contract_award_unique_key"]) for k in kids):
        raise Pass("award_history_before_copy")  # its amount is short: live's order and page differ (INCOMPLETE_SQL)
    total = len(kids)
    present = sorted((k for k in kids if k[0][OBLIGATION] is not None),
                     key=lambda k: (k[0][OBLIGATION], k[0]["contract_award_unique_key"]), reverse=True)
    nulls = sorted((k for k in kids if k[0][OBLIGATION] is None),
                   key=lambda k: k[0]["contract_award_unique_key"], reverse=True)
    picked = (present + nulls)[(page - 1) * limit:(page - 1) * limit + limit]
    keys = list(dict.fromkeys(k[0]["contract_award_unique_key"] for k in picked))
    if keys and _display(db, ACT_PAGE_COLS):
        got, names = _display_by_rowid(db, ACT_PAGE_COLS, _rowids_by_key(db, keys))
        extra = {r["contract_award_unique_key"]: r for r in (dict(zip(names[1:], g[1:])) for g in got)}
    else:
        extra = {r["contract_award_unique_key"]: r for r in _rows(
            db, f"SELECT {ACT_PAGE_COLS} FROM awards WHERE contract_award_unique_key IN ({','.join('?' * len(keys))})",
            keys)} if keys else {}
    rows = [{**a, **extra[a["contract_award_unique_key"]], "grandchild": g, "parent_key": pk} for a, g, pk in picked]
    sums = _tx_sums(db, keys)  # awarded = the award's summed base-and-all-options value, as live computes it
    out = []
    for a in rows:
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
            "obligated_amount": _money(a[OBLIGATION]),
            "awarded_amount": _money(sums.get(a["contract_award_unique_key"], (None, None, None))[2]),
            "period_of_performance_start_date": _day(a["award_base_start_date"]),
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


MAX_NAME_LITERALS = 5000  # matched name values written into the SQL (pushed into the scan); more go as a list
MAX_TX_KEYWORD_AWARDS = int(os.environ.get("USASPENDING_COPY_MAX_TX_KEYWORD_AWARDS", "50000"))
_A_COL = re.compile(r'\ba\."?([a-z_0-9]+)"?')


def _where_columns(where: list[str]) -> set[str]:
    """Columns of alias a that these WHERE parts read."""
    return {m for w in where for m in _A_COL.findall(w)}


def _piid_like_rowids(db: Any, words: list[Any]) -> set[int]:
    """Contract numbers are not in the keyword index. Live also matches every keyword as a prefix of the award's
    contract number, ignoring case. Fourth-round sweep 2026-12-21: the copy matched only a whole contract number,
    so "70B04C25F0000013" (or "70b04c25f0000013") counted 0 awards, live 4 (70B04C25F00000133 to 139), and
    lookup_piid's fallback search answered "no match"; a keyword such as "hhsn" missed every HHSN contract. A
    keyword with a space or other character no contract number holds matches none. PIIDs are stored upper case."""
    out: set[int] = set()
    for w in words:
        w = str(w).strip().upper()
        if not re.fullmatch(r"[0-9A-Z-]+", w):
            continue
        if _hot("piid_prefix"):
            # Sorted by PIID: the range reads only the row groups that hold the prefix.
            rows = db.execute("SELECT award_rowid FROM hot.piid_prefix WHERE award_id_piid >= ? AND award_id_piid < ? "
                              "AND starts_with(award_id_piid, ?) LIMIT ?",
                              [w, w[:-1] + chr(ord(w[-1]) + 1), w, MAX_KEYWORD_MATCHES + 1]).fetchall()
        elif _hot("award_display"):
            raise Pass("keyword_piid_prefix")  # a hot file built before piid_prefix: a scan of every PIID is slow
        else:
            rows = db.execute("SELECT award_rowid FROM awards WHERE starts_with(award_id_piid, ?) LIMIT ?",
                              [w, MAX_KEYWORD_MATCHES + 1]).fetchall()
        if len(rows) > MAX_KEYWORD_MATCHES:
            raise Pass("keyword_too_broad")
        out |= {r[0] for r in rows}
    return out


# Keywords upstream (usaspending-api common/query_with_filters.py) run on the transaction index, matched per
# transaction. spending_by_category and spending_over_time send them as `keywords` (_Keywords): per keyword a
# phrase_prefix multi_match (the words in order, the last one a prefix) on the transaction's recipient name, NAICS
# and PSC descriptions, PSC code, recipient and parent UEI/DUNS and transaction_description (that field stemmed
# singular, Lucene's minimal_english), plus a prefix match on the PIID. spending_by_transaction sends them as
# `keyword_search` (_KeywordSearch): the same phrase_prefix over more fields (agency and sub-agency names, parent
# recipient name, NAICS code, award type, place of performance and recipient city / county / country / ZIP,
# modification number) plus exact terms on location codes, business categories and contract numbers.
# The award description is not a field in either. So a transaction matches when its award's name / code fields
# match (every transaction of that award), or when its own description does; the award-level text is the award's
# latest transaction, which upstream's per-transaction values almost always equal. For the wider transaction
# search, a keyword that matches any agency, parent, place or award type name, or looks like a code, is passed on.
KW_DESC = "prime_award_base_transaction_description"
KW_AWARD_COLS = "{recipient_name naics_description psc_description psc_code recipient_ids}"
_TOKEN = re.compile(r"[0-9a-z]+")
_SEP = "[^0-9a-z_]+"


def _min_stem(w: str) -> str:
    """Lucene EnglishMinimalStemmer, the singular_stemmer on upstream's transaction_description."""
    n = len(w)
    if n < 3 or w[-1] != "s" or w[-2] in "us":
        return w
    if w[-2] == "e":
        if n > 3 and w[-3] == "i" and w[-4] not in "ae":
            return w[:-3] + "y"
        if w[-3] in "iaoe":
            return w
    return w[:-1]


def _stem_forms(stem: str) -> list[str]:
    """Words the stemmer turns into `stem` (the stem itself, +s, -y+ies)."""
    c = [stem, stem + "s"] + ([stem[:-1] + "ies"] if stem.endswith("y") else [])
    return [f for f in dict.fromkeys(c) if _min_stem(f) == stem]


def _phrase_pat(toks: list[str], stem: bool, sep: str = _SEP, lead: bool = True) -> str:
    """RE2 / re pattern over lowercased text for upstream's phrase_prefix: the words in order, the last a prefix.
    With stem, toks are stems and each earlier word may be any form that stems to it. lead=False: without the
    word boundary before the first word (the caller checks it)."""
    *head, last = toks
    forms = [_stem_forms(t) if stem else [t] for t in head]
    last_alt = [f for f in _stem_forms(last) if not f.startswith(last)] if stem else []
    bound = "[^0-9a-z_]" if sep == _SEP else "[^0-9a-z_\\n]"
    return (("(?:^|" + bound + ")" if lead else "") + "".join("(?:" + "|".join(f) + ")" + sep for f in forms) +
            "(?:" + "|".join([last + "[0-9a-z_]*", *last_alt]) + ")")


def _desc_rule(word: str, col: str = "tx_descriptions") -> tuple[str, str] | None:
    """(FTS5 query on `col` that finds every award holding a match, RE2 pattern over a lowercased
    transaction description) for one keyword, as upstream's phrase_prefix on the stemmed description field."""
    toks = [_min_stem(t) for t in _TOKEN.findall(word.lower())]
    if not toks:
        return None
    *head, last = toks
    forms = [_stem_forms(t) for t in head]
    last_alt = [f for f in _stem_forms(last) if not f.startswith(last)]
    combos = [[]]
    for f in forms:
        combos = [c + [x] for c in combos for x in f]
    if len(combos) * (1 + len(last_alt)) <= 16:
        phrases = ['"' + " ".join(c + [x]) + '"' + ("*" if x == last else "") for c in combos for x in [last, *last_alt]]
        q = " OR ".join(phrases)
    else:  # many word forms: every word anywhere, the description check in DuckDB keeps the phrase
        q = " AND ".join("(" + " OR ".join(f'"{x}"' for x in f) + ")" for f in forms)
        q = (q + " AND " if q else "") + "(" + " OR ".join([f'"{last}"*', *(f'"{x}"' for x in last_alt)]) + ")"
    return "{" + col + "} : (" + q + ")", _phrase_pat(toks, True)


# Fields only the transaction search reads that the keyword index does not hold: per column its distinct values,
# lowercased, one per line (built once per hot file). Upstream's award type descriptions are fixed.
NAME_COLS = ("awarding_agency_name", "awarding_sub_agency_name", "funding_agency_name", "funding_sub_agency_name",
             "recipient_parent_name", "primary_place_of_performance_city_name",
             "primary_place_of_performance_county_name", "primary_place_of_performance_country_name",
             "recipient_city_name", "recipient_county_name", "recipient_country_name")
TYPE_DESCRIPTIONS = ("BPA Call", "Purchase Order", "Delivery Order", "Definitive Contract",
                     "GWAC Government Wide Acquisition Contract",
                     "IDC Multi-Agency Contract, Other Indefinite Delivery Contract",
                     "IDC Indefinite Delivery Contract / Requirements",
                     "IDC Indefinite Delivery Contract / Indefinite Quantity",
                     "IDC Indefinite Delivery Contract / Definite Quantity", "FSS Federal Supply Schedule",
                     "BOA Basic Ordering Agreement", "BPA Blanket Purchase Agreement")
# Single-word business categories (exact, case-sensitive terms upstream); the rest hold an underscore.
BUSINESS_WORDS = {"foundation", "government", "hospital", "individuals", "nonprofit"}
_NAMES: dict[str, dict[str, str]] = {}
_NAMES_LOCK = threading.Lock()


def _name_src(db: Any) -> str:
    return "hot.award_display" if _display(db, NAME_COLS) else "awards"


def _name_text(db: Any, src: str | None = None) -> dict[str, tuple[str, str]]:
    """Per column (its distinct values one per line, the same lowercased); the lowercased text has the same
    offsets (values whose lowercase changes length are left out). src: hot.tx_names (col, value) rows, or an
    award table (default _name_src)."""
    src = src or _name_src(db)
    path = (db.execute("SELECT path FROM duckdb_databases() WHERE database_name = 'hot'").fetchone() or [""])[0]
    key = f"{src}|{path}|{(SNAP.manifest or {}).get('base')}"
    with _NAMES_LOCK:
        if key not in _NAMES:
            got = {"": "\n".join(TYPE_DESCRIPTIONS)}
            ok = "length(lower({c})) = length({c}) AND {c} NOT LIKE '%' || chr(10) || '%'"
            for c in NAME_COLS:
                if src == "hot.tx_names":
                    sql = f"SELECT value FROM hot.tx_names WHERE col = '{c}' AND {ok.format(c='value')}"
                else:
                    sql = f"SELECT DISTINCT {c} FROM {src} WHERE {c} IS NOT NULL AND {ok.format(c=c)}"
                got[c] = "\n".join(v for (v,) in db.execute(sql).fetchall())
            _NAMES.clear()
            _NAMES[key] = {c: (t, t.lower()) for c, t in got.items()}
        return _NAMES[key]


_WORD_CHARS = frozenset("0123456789abcdefghijklmnopqrstuvwxyz_")


def _name_hits(body: re.Pattern, first: str, texts: tuple[str, str]) -> set[str]:
    """Lines of the text where `body` (a _phrase_pat without its leading boundary) matches at a word start.
    Every match begins with `first`, so only its occurrences are tried (a plain substring search)."""
    orig, low = texts
    out: set[str] = set()
    i = low.find(first)
    while i >= 0:
        if (i == 0 or low[i - 1] not in _WORD_CHARS) and body.match(low, i):
            start, end = low.rfind("\n", 0, i) + 1, low.find("\n", i)
            end = len(low) if end < 0 else end
            out.add(orig[start:end])
            i = low.find(first, end)
        else:
            i = low.find(first, i + 1)
    return out


def _tx_search_names(db: Any, word: str, src: str | None = None) -> dict[str, set[str]]:
    """Per name column, the values a transaction-search keyword matches through upstream's wider field list
    beyond the keyword index: agency and sub-agency, parent recipient, place and recipient location names.
    Passes a code-like term (location codes, NAICS, ZIP, modification numbers, business categories, query
    syntax) or an award type name."""
    terms = word.split()
    if (re.search(r'[_:*?~()"\\]', word) or {"AND", "OR", "NOT"} & set(terms)
            or any(re.fullmatch(r"[A-Z]{2,3}", t) or t in BUSINESS_WORDS for t in terms)):
        raise Pass("tx_keyword_code")
    toks = _TOKEN.findall(word.lower())
    body = re.compile(_phrase_pat(toks, False, "[^0-9a-z_\n]+", lead=False))
    names = _name_text(db, src)
    if _name_hits(body, toks[0], names[""]):
        raise Pass("tx_keyword_names")
    return {c: hits for c in NAME_COLS if (hits := _name_hits(body, toks[0], names[c]))}


def _tx_search_extra(db: Any, word: str) -> set[int]:
    """Award rowids a transaction-search keyword matches through _tx_search_names (every transaction of those
    awards, by the award's own name values)."""
    hits = _tx_search_names(db, word)
    if not hits:
        return set()
    where = " OR ".join(f"{c} IN (SELECT unnest(?::VARCHAR[]))" for c in hits)
    return {r[0] for r in db.execute(f"SELECT award_rowid FROM {_name_src(db)} WHERE {where}",
                                     [sorted(v) for v in hits.values()]).fetchall()}


def _piid_like(word: str) -> bool:
    w = word.strip().upper()
    return bool(re.fullmatch(r"[0-9A-Z-]{9,}", w) and re.search(r"[0-9]", w) and re.search(r"[A-Z]", w))


def _tx_piid_prefix_guard(db: Any, words: Any) -> None:
    """Pass ("tx_keyword_piid_prefix") when a transaction-search keyword begins a longer contract number. Live's
    transaction search (keyword_search) matches contract numbers only whole; the award search and counts match a
    prefix (_piid_like_rowids), which the transaction search shares. Fifth-round sweep 2026-12-21: "70B04C25F0000013"
    FY2025-FY2027, copy 5 transactions (70B04C25F00000133 to 139), live 0; "hhsn" in FY2027 Q1, copy 46, live 8."""
    for w in words if isinstance(words, list) else []:
        u = str(w).strip().upper()
        if not u or not re.fullmatch(r"[0-9A-Z-]+", u):
            continue  # no contract number holds a space or other character
        if _hot("piid_prefix"):
            # Sorted by PIID: strictly after u and before its successor means a longer PIID that starts with u.
            hit = db.execute("SELECT 1 FROM hot.piid_prefix WHERE award_id_piid > ? AND award_id_piid < ? "
                             "AND starts_with(award_id_piid, ?) LIMIT 1", [u, u[:-1] + chr(ord(u[-1]) + 1), u]).fetchone()
        elif _hot("award_display"):
            raise Pass("tx_keyword_piid_prefix")  # a hot file built before piid_prefix: as _piid_like_rowids
        else:
            hit = db.execute("SELECT 1 FROM awards WHERE starts_with(award_id_piid, ?) AND award_id_piid <> ? LIMIT 1",
                             [u, u]).fetchone()
        if hit:
            raise Pass("tx_keyword_piid_prefix")


def _tx_keyword_match(db: Any, fts: sqlite3.Connection, words: Any, wide: bool = False,
                      names: dict[str, set[str]] | None = None) -> tuple[set[int], set[int], str | None]:
    """(award rowids whose every transaction matches, award rowids where only some transaction descriptions
    may match, RE2 pattern a lowercased transaction_description must match for those). wide: the transaction
    search's field list (see _tx_search_extra). names: instead of adding the awards of matched name values to
    the first set, put the values per column in this dict (matched per transaction from hot.tx_names)."""
    if not isinstance(words, list):
        raise Pass("keywords_shape")
    whole: set[int] = set()
    some: set[int] = set()
    pats: list[str] = []
    for w in words:
        w = str(w)
        tokens = re.findall(r"[0-9A-Za-z]+", w)
        rule = _desc_rule(w)
        if not tokens or not rule:
            raise Pass("keyword_no_tokens")
        if any(re.search(r"[0-9]", t) for t in tokens) and not _piid_like(w):
            raise Pass("tx_keyword_code")  # upstream matches it as a PIID / code prefix
        if wide and names is not None:
            for c, hits in _tx_search_names(db, w, "hot.tx_names").items():
                names.setdefault(c, set()).update(hits)
        elif wide:
            whole |= _tx_search_extra(db, w)
        for q, into in ((KW_AWARD_COLS + ' : "' + " ".join(tokens) + '"*', whole), (rule[0], some)):
            rows = fts.execute("SELECT rowid FROM award_text WHERE award_text MATCH ? LIMIT ?",
                               (q, MAX_KEYWORD_MATCHES + 1)).fetchall()
            if len(rows) > MAX_KEYWORD_MATCHES:
                raise Pass("tx_keywords_too_broad")
            into.update(r[0] for r in rows)
        pats.append(rule[1])
    whole |= _piid_like_rowids(db, words)
    some -= whole
    if len(whole) + len(some) > MAX_TX_KEYWORD_AWARDS:
        raise Pass("tx_keywords_too_broad")
    return whole, some, ("|".join(pats) if some else None)


TX_KW_WHERE = ("(a.contract_award_unique_key IN (SELECT contract_award_unique_key FROM txkw_keys WHERE whole) "
               "OR regexp_matches(lower(coalesce(a.transaction_description, '')), ?))")


def _tx_keyword_keys(db: Any, fts: sqlite3.Connection, words: Any, wide: bool = False) -> tuple[int, str]:
    """Keywords -> TEMP TABLE txkw_keys(contract_award_unique_key, whole) of the awards that may hold a matching
    transaction. Returns (how many awards, RE2 pattern for TX_KW_WHERE). Transactions are then read for those
    awards only and filtered with TX_KW_WHERE."""
    whole, some, pat = _tx_keyword_match(db, fts, words, wide)
    src = _awards_by_rowid(db, {"contract_award_unique_key"})
    db.execute(f"CREATE OR REPLACE TEMP TABLE txkw_keys AS SELECT contract_award_unique_key, "
               f"award_rowid IN (SELECT unnest(?::BIGINT[])) AS whole FROM {src} "
               "WHERE award_rowid IN (SELECT unnest(?::BIGINT[]))", [sorted(whole), sorted(whole | some)])
    return len(whole) + len(some), pat or "a^"


def spending_by_transaction(body: dict[str, Any]) -> dict[str, Any]:
    if set(body) - {"filters", "fields", "sort", "order", "limit", "page"}:
        raise Pass("body_keys")
    filters = dict(body.get("filters") or {})
    words = filters.pop("keywords", None)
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
    # award_amounts on transactions bound the transaction amount upstream.
    amounts = filters.pop("award_amounts", None) or []
    db, fts = _connections()
    where, args, _rowids, _kw = _where(filters, fts, "tx")
    more: list[str] = []
    more_args: list[Any] = []
    for p in periods:
        if len(periods) > 1 or p.get("date_type") not in (None, "action_date"):
            raise Pass("tx_period")
        more.append("a.action_date BETWEEN ? AND ?")
        more_args += [p.get("start_date") or "2007-10-01", p.get("end_date") or "2099-12-31"]
    for b in amounts:
        if len(amounts) > 1:
            raise Pass("many_amounts")
        if b.get("lower_bound") is not None:
            more.append("a.federal_action_obligation >= ?")
            more_args.append(b["lower_bound"])
        if b.get("upper_bound") is not None:
            more.append("a.federal_action_obligation <= ?")
            more_args.append(b["upper_bound"])
    where, args = [*where, *more], [*args, *more_args]
    order = "ASC" if body.get("order") == "asc" else "DESC"
    limit = int(body.get("limit") or 10)
    page = int(body.get("page") or 1)
    col = TX_FIELDS[sort][0]
    order_by = f"a.\"{col}\" {order} NULLS LAST, a.contract_transaction_unique_key {order}"
    show = sorted({TX_FIELDS[f][0] for f in fields if f in TX_FIELDS} | {col, "contract_transaction_unique_key"})
    show_sql = ", ".join(f'a."{c}"' for c in show)
    # Live sorts its transaction index on the one field with no tie-breaker (Elasticsearch then keeps its own
    # document order), so rows with equal sort values come back in no fixed order. Which rows are on the page is
    # still fixed unless a tie crosses a page edge: read one row before the page and one after it, and pass when
    # the row before ties the first row of the page or the row after ties the last (see _tx_page_rows). Ties inside
    # the page are answered in the copy's order (contract_transaction_unique_key); live's order among them is not
    # defined, so compare_live.py compares these answers as sets of rows.
    offset = (page - 1) * limit
    if offset + limit > TX_MAX_WINDOW:
        raise Pass("tx_past_window")
    lo = offset - 1 if offset else 0
    want = limit + 1 + (1 if offset else 0)
    if words:
        _tx_piid_prefix_guard(db, words)
        rows = _tx_keyword_rows(db, fts, words, where, args, col, order_by, show, want, lo)
    else:
        rows = db.execute(f"SELECT {show_sql} FROM tx a WHERE " + " AND ".join(where or ["TRUE"]) +
                          f" ORDER BY {order_by} LIMIT ? OFFSET ?", [*args, want, lo]).fetchall()
    # The page first (a tie at its edge passes without the guard's work), then the guard: after the answer, so
    # the keywords are checked (and pass on their own terms) first. A matched transaction of a re-reported award
    # anywhere in the result can be a deleted row on the page or move the page: pass.
    rows, has_next = _tx_page_rows(rows, show.index(col), limit, bool(offset), col in TX_ORDERED_COLS)
    _rekey_tx_guard(db, fts, filters, more, more_args, words)
    names = show
    out = []
    for r in rows:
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
        "messages": [SEARCH_MESSAGE] + ([TX_KEYWORD_MESSAGE] if words else []),
    }


# Live (spending_by_transaction.py) renames "keywords" to "keyword_search" before listing the filters it did not
# recognize, so every keyword search also says this filter was not used (generic_helper.unused_filters_message on a
# one-element set). compare_live 2026-12-20: keyword questions had this second message and the copy's did not.
TX_KEYWORD_MESSAGE = ("The following filters from the request were not used: {'keyword_search'}. See "
                      "https://api.usaspending.gov/docs/endpoints for a list of appropriate filters")


# Sort columns whose order the copy and live's index agree on whatever the collation: dates and money. A text
# sort (PIID, modification number, names) on a cut page could pick other rows than live's keyword sort does.
TX_ORDERED_COLS = {"action_date", "federal_action_obligation"}
TX_MAX_WINDOW = 10_000  # Elasticsearch's result window: pages reaching past it pass


def _tx_page_rows(rows: list[tuple], i: int, limit: int, before: bool, ordered: bool) -> tuple[list[tuple], bool]:
    """(the page's rows, whether more follow) from rows read with one extra row after the page and, when `before`,
    one before it. Column i is the sort value. Live has no tie-breaker, so which rows are on the page is fixed only
    when no tie crosses a page edge: pass (sort_ties_at_edge) when the row before the page ties the page's first row
    or the row after ties its last. Ties inside the page are fine. A whole result on one page (nothing before,
    nothing after) is always fixed; a cut page sorted on text passes (tx_text_sort_cut), see TX_ORDERED_COLS."""
    def tie(a: tuple, b: tuple) -> bool:
        return a[i] == b[i] or (a[i] is None and b[i] is None)
    page = rows[1:] if before else rows
    has_next = len(page) > limit
    cut = has_next or (before and len(rows) > len(page))
    if cut and not ordered:
        raise Pass("tx_text_sort_cut")
    if before and len(rows) > 1 and tie(rows[0], rows[1]):
        raise Pass("sort_ties_at_edge")
    if has_next and tie(page[limit - 1], page[limit]):
        raise Pass("sort_ties_at_edge")
    return page[:limit], has_next


def _tx_keyword_rows(db: Any, fts: sqlite3.Connection, words: Any, where: list[str], args: list[Any], col: str,
                     order_by: str, show: list[str], limit: int, offset: int) -> list[tuple]:
    """Transactions of the keyword-matched awards. With the hot file, everything is read from it (see
    _tx_keyword_rows_hot); otherwise filter, sort and page tx by the matched award keys."""
    if _hot("tx_kw") and _hot("tx_names"):
        got = _tx_keyword_rows_kw(db, fts, words, where, args, col, order_by, show, limit, offset)
        if got is not None:
            return got
    if _hot("tx_by_award"):
        got = _tx_keyword_rows_hot(db, fts, words, where, args, col, order_by, show, limit, offset)
        if got is not None:
            return got
    n, pat = _tx_keyword_keys(db, fts, words, wide=True)
    if not n:
        return []
    where = [*where, "a.contract_award_unique_key IN (SELECT contract_award_unique_key FROM txkw_keys)", TX_KW_WHERE]
    show_sql = ", ".join(f'a."{c}"' for c in show)
    return db.execute(f"SELECT {show_sql} FROM tx a WHERE {' AND '.join(where)} ORDER BY {order_by} LIMIT ? OFFSET ?",
                      [*args, pat, limit, offset]).fetchall()


# hot.tx_by_award is sorted by award key, but DuckDB keeps only an 8-byte prefix of string min/max, so the
# key's zonemaps cannot prune ("CONT_AWD" starts every key). Instead keep every TX_BLOCK-th row's award key
# in memory (about 100k strings, built once per hot file in a few seconds) and turn each matched award key
# into the rowid range that must hold its transactions; rowid ranges do prune.
TX_BLOCK = 1024
_TX_SAMPLES: dict[str, tuple[int, list[str]]] = {}
_TX_SAMPLES_LOCK = threading.Lock()
TX_AWARD_COLS = ("award_id_piid", "recipient_name", "awarding_agency_name", "awarding_sub_agency_name")


def _tx_samples(db: Any) -> tuple[int, list[str]]:
    """(rows in hot.tx_by_award, award key of every TX_BLOCK-th row) for the attached hot file."""
    path = db.execute("SELECT path FROM duckdb_databases() WHERE database_name = 'hot'").fetchone()[0]
    with _TX_SAMPLES_LOCK:
        if path not in _TX_SAMPLES:
            n = db.execute("SELECT count(*) FROM hot.tx_by_award").fetchone()[0]
            keys = [r[0] for r in db.execute(
                "SELECT contract_award_unique_key FROM hot.tx_by_award WHERE rowid IN (SELECT unnest(range(0, ?, ?))) "
                "ORDER BY rowid", [n, TX_BLOCK]).fetchall()]
            _TX_SAMPLES.clear()
            _TX_SAMPLES[path] = (n, keys)
        return _TX_SAMPLES[path]


def _tx_own_cols(db: Any, rows: list[dict[str, Any]], cols: list[str]) -> None:
    """Fill `cols` (TX_AWARD_COLS) of these page rows from each transaction's own record. The award's row holds the
    latest action's names, so an award whose vendor was renamed would show the new name on its older actions
    (75F40123F80012 mod 0 is PLANET LABS INC. in FPDS and on live, mod P00001 PLANET LABS PBC). Rows need their
    transaction key and action_date: tx is sorted by date, so the dates prune the read."""
    if not (cols and rows):
        return
    days = ", ".join(f"DATE '{d}'" for d in sorted({str(r["action_date"])[:10] for r in rows if r["action_date"]}))
    when = f"action_date IN ({days})" if days else "FALSE"
    if any(r["action_date"] is None for r in rows):
        when = f"({when} OR action_date IS NULL)"
    own = {k: v for k, *v in db.execute(
        f"SELECT contract_transaction_unique_key, {', '.join(cols)} FROM tx WHERE {when} "
        "AND contract_transaction_unique_key IN (SELECT unnest(?::VARCHAR[]))",
        [[r["contract_transaction_unique_key"] for r in rows]]).fetchall()}
    for r in rows:
        r.update(zip(cols, own.get(r["contract_transaction_unique_key"], [None] * len(cols))))


def _tx_ranges(samples: tuple[int, list[str]], keys: list[str]) -> list[tuple[int, int]]:
    """Merged rowid ranges [lo, hi] of hot.tx_by_award that hold every transaction of these (sorted) keys."""
    import bisect
    n, sample = samples
    out: list[list[int]] = []
    for k in keys:
        lo = max(bisect.bisect_left(sample, k) - 1, 0) * TX_BLOCK  # the block where k may start
        hi = min(bisect.bisect_right(sample, k) * TX_BLOCK, n) - 1  # the block where it must have ended
        if out and lo <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return [(a, b) for a, b in out]


def _tx_keyword_rows_hot(db: Any, fts: sqlite3.Connection, words: Any, where: list[str], args: list[Any], col: str,
                         order_by: str, show: list[str], limit: int, offset: int) -> list[tuple] | None:
    """The hot-file path: keyword rowids -> award keys from hot.award_display (its rowid is award_rowid - 1) ->
    rowid ranges of hot.tx_by_award -> filter, sort and page there -> the page's award-level columns (PIID,
    recipient and agency names) from hot.award_display. None when the hot file lacks a column needed."""
    tx_cols = _hot_columns(db, "tx_by_award")
    need = _where_columns(where) | {col, "contract_transaction_unique_key", "contract_award_unique_key", "action_date"}
    award_cols = [c for c in show if c not in tx_cols]
    if not (need <= tx_cols and set(award_cols) <= set(TX_AWARD_COLS) and _display(db, award_cols)):
        return None
    whole, some, pat = _tx_keyword_match(db, fts, words, wide=True)
    rowids = whole | some
    if not rowids:
        return []
    got = db.execute("SELECT award_rowid, contract_award_unique_key FROM hot.award_display "
                     "WHERE rowid IN (SELECT unnest(?::BIGINT[]))", [[r - 1 for r in sorted(rowids)]]).fetchall()
    key_of = {r: k for r, k in got if r in rowids}
    if len(key_of) != len(rowids):  # award_display is not laid out by award_rowid: read it by award_rowid
        key_of = dict(db.execute("SELECT award_rowid, contract_award_unique_key FROM hot.award_display "
                                 "WHERE award_rowid IN (SELECT unnest(?::BIGINT[]))", [sorted(rowids)]).fetchall())
    keys = sorted(set(key_of.values()))
    ranges = _tx_ranges(_tx_samples(db), keys)
    whole_keys = {key_of[r] for r in whole if r in key_of}
    db.execute("CREATE OR REPLACE TEMP TABLE txkw_keys AS SELECT k AS contract_award_unique_key, k IN "
               "(SELECT unnest(?::VARCHAR[])) AS whole FROM unnest(?::VARCHAR[]) t(k)", [sorted(whole_keys), keys])
    db.execute("CREATE OR REPLACE TEMP TABLE txkw_rng AS SELECT unnest(?::BIGINT[]) AS lo, unnest(?::BIGINT[]) AS hi",
               [[a for a, _ in ranges], [b for _, b in ranges]])
    tx_show = [c for c in show if c in tx_cols]
    names = list(dict.fromkeys([*tx_show, "contract_award_unique_key", "contract_transaction_unique_key", "action_date"]))
    sel = ", ".join(f'a."{c}"' for c in names)
    w = " AND ".join([*where, "a.rowid IN (SELECT unnest(range(lo, hi + 1)) FROM txkw_rng)",
                      "a.contract_award_unique_key IN (SELECT contract_award_unique_key FROM txkw_keys)",
                      TX_KW_WHERE])
    page = db.execute(f"SELECT {sel} FROM hot.tx_by_award a WHERE {w} ORDER BY {order_by} LIMIT ? OFFSET ?",
                      [*args, pat or "a^", limit, offset]).fetchall()
    rows = [dict(zip(names, r)) for r in page]
    _tx_own_cols(db, rows, award_cols)
    return [tuple(r.get(c) for c in show) for r in rows]


# Fast keyword transaction search on hot.tx_kw (_tx_kw_fast). The page is the first rows in sort order that match,
# found one of two ways, each giving exactly the rows the full award lists would (_tx_keyword_rows_kw_sets):
#   walk   read the window's rows in sort order, a block at a time, and decide each row itself: its name values,
#          then its own description (the pattern, then the description index's own query run on that description
#          alone, in memory), then its award's name / code fields (the index's query run in memory on the values
#          the index holds for the award: from hot.tx_kw_text, read in row order beside tx_kw, or from
#          hot.award_display in hot files built before it), until the page and the row after it are found.
#          Cheap when matches are dense (a common word), dear when they are rare.
#   lists  list the keyword's name / code awards and description awards from the index (when it can within
#          TX_FTS_SECONDS and TX_LIST_AWARDS): then the first rows of the name / code awards and the first rows
#          with a matched name are read in sort order, and only the description awards' rows sorting before the
#          page's last row are tried against the pattern. Cheap when the lists are short.
# The lists are tried for TX_FTS_FIRST_SECONDS, then the walk decides TX_WALK_FIRST rows, then the lists are tried
# for TX_FTS_SECONDS, then the walk goes on to TX_WALK_ROWS rows or TX_WALK_SECONDS.
# A description the pattern matches that the index's query alone does not match (only the award's other
# descriptions could tell) stops the walk, and the full lists answer when neither way settles it, as before.
TX_FTS_FIRST_SECONDS = 0.05  # the brief first try of the lists
TX_FTS_SECONDS = float(os.environ.get("USASPENDING_COPY_TX_FTS_SECONDS", "0.5"))
TX_LIST_AWARDS = int(os.environ.get("USASPENDING_COPY_TX_LIST_AWARDS", "250000"))
TX_LIST_DECIDE = 65_536  # description-award rows the lists way may try before the full lists take over
TX_WALK_FIRST = 256  # rows the walk decides before the lists are tried
TX_WALK_CHUNK = 4096  # rows decided at a time after the first
TX_WALK_ROWS = int(os.environ.get("USASPENDING_COPY_TX_WALK_ROWS", "12288"))
TX_WALK_SECONDS = float(os.environ.get("USASPENDING_COPY_TX_WALK_SECONDS", "1.2"))
TX_WALK_STEPS = (256, 4096)  # rows per block of the walk (each block ends on a whole sort value), then the last
# The award fields of the keyword index (load.FTS_ROWS_SQL): index column -> award columns, joined by a space.
AWARD_TEXT = (("recipient_name", ("recipient_name",)), ("naics_description", ("naics_description",)),
              ("psc_description", ("product_or_service_code_description",)),
              ("psc_code", ("product_or_service_code",)),
              ("recipient_ids", ("recipient_uei", "recipient_duns", "recipient_parent_uei", "recipient_parent_duns")))
FTS_COLUMNS = ("recipient_name, naics_description, psc_description, psc_code, description, tx_descriptions, "
               "recipient_ids")
AWARD_TEXT_CACHE = 200_000  # awards whose index values are kept in memory (per hot file)
_AWARD_TEXT: dict[Any, tuple] = {}
_AWARD_TEXT_LOCK = threading.Lock()


class _WalkStop(Exception):
    """This fast way cannot settle the search."""


class _TooMany(Exception):
    """More awards match than the lists way takes."""


def _fts_tokenize(fts: sqlite3.Connection) -> str:
    """The keyword index's tokenizer (FTS5's default, unicode61, when it names none)."""
    sql = (fts.execute("SELECT sql FROM sqlite_master WHERE name = 'award_text'").fetchone() or [""])[0]
    m = re.search(r"tokenize\s*=\s*'([^']*)'", sql or "")
    return m[1] if m else "unicode61"


def _tx_kw_words(db: Any, words: Any, names: dict[str, set[str]]) -> list[tuple[list[str], tuple[str, str]]]:
    """Per keyword (its tokens, _desc_rule), after the checks _tx_keyword_match makes; the matched name values
    per column go into `names`."""
    if not isinstance(words, list):
        raise Pass("keywords_shape")
    out = []
    for w in map(str, words):
        tokens = re.findall(r"[0-9A-Za-z]+", w)
        rule = _desc_rule(w)
        if not tokens or not rule:
            raise Pass("keyword_no_tokens")
        if any(re.search(r"[0-9]", t) for t in tokens) and not _piid_like(w):
            raise Pass("tx_keyword_code")
        for c, hits in _tx_search_names(db, w, "hot.tx_names").items():
            names.setdefault(c, set()).update(hits)
        out.append((tokens, rule))
    return out


def _whole_query(tokens: list[str]) -> str:
    return KW_AWARD_COLS + ' : "' + " ".join(tokens) + '"*'


def _fts_list(fts: sqlite3.Connection, q: str, cap: int, deadline: float) -> list[int] | None:
    """Rowids matching q, or None when the deadline passes first; _TooMany when more than cap match."""
    late: list[bool] = []

    def tick() -> int:
        if time.monotonic() > deadline:
            late.append(True)
            return 1
        return 0
    fts.set_progress_handler(tick, 1000)
    try:
        rows = fts.execute("SELECT rowid FROM award_text WHERE award_text MATCH ? LIMIT ?",
                           (q, max(cap, 0) + 1)).fetchall()
    except sqlite3.OperationalError:
        if late and not (getattr(_TLS, "holder", None) or {}).get("cancelled"):
            return None
        raise
    finally:
        fts.set_progress_handler(None, 0)
    if len(rows) > cap:
        raise _TooMany()
    return [r[0] for r in rows]


def _name_parts(db: Any, names: dict[str, set[str]]) -> list[str]:
    """SQL over alias a, one per column: the transaction has one of the column's matched name values (a constant
    IN list; past MAX_NAME_LITERALS values a temp table). OR them for "has a matched name"; alone, each is a
    filter on one column that the scan applies itself (about 15 ms on a fiscal year, against 0.1-0.25 s ORed)."""
    parts = []
    for i, (c, hits) in enumerate(sorted(names.items())):
        if len(hits) <= MAX_NAME_LITERALS:
            parts.append(f"a.{c} IN (" + ", ".join("'" + v.replace("'", "''") + "'" for v in sorted(hits)) + ")")
        else:
            db.execute(f"CREATE OR REPLACE TEMP TABLE txkw_nm{i} AS SELECT unnest(?::VARCHAR[]) AS v", [sorted(hits)])
            parts.append(f"a.{c} IN (SELECT v FROM txkw_nm{i})")
    return parts


def _pattern_rows(db: Any, rids: list[int], pat: str, with_text: bool = False) -> list[tuple]:
    """Those hot.tx_kw rows whose lowercased description matches the pattern: (rowid[, description])."""
    return db.execute(f"SELECT a.rowid{', a.transaction_description' if with_text else ''} FROM hot.tx_kw a WHERE "
                      "a.rowid IN (SELECT unnest(?::BIGINT[])) AND regexp_matches(lower(coalesce("
                      "a.transaction_description, '')), ?)", [rids, pat]).fetchall()


TX_KW_TEXT_COLS = ("aw_recipient_name", "aw_naics_description", "aw_psc_description", "aw_psc_code", "aw_recipient_ids")


def _kw_text(db: Any) -> bool:
    """True when hot.tx_kw_text (build_hot.py) is attached with every column and as many rows as tx_kw."""
    cache = _TLS.hot_cols
    if "\0kw_text" not in cache:
        cache["\0kw_text"] = bool(
            _hot("tx_kw_text") and {"award_rowid", *TX_KW_TEXT_COLS} <= _hot_columns(db, "tx_kw_text")
            and db.execute("SELECT (SELECT count(*) FROM hot.tx_kw_text) = (SELECT count(*) FROM hot.tx_kw)").fetchone()[0])
    return cache["\0kw_text"]


def _award_text(db: Any, rows: dict[int, int]) -> dict[int, tuple]:
    """award_rowid -> the keyword index's award field values (AWARD_TEXT order) for these awards (award_rowid ->
    one of its hot.tx_kw rowids): read with the rows from hot.tx_kw_text when the hot file has it, else from
    hot.award_display (kept in memory, AWARD_TEXT_CACHE awards per hot file)."""
    path = db.execute("SELECT path FROM duckdb_databases() WHERE database_name = 'hot'").fetchone()[0]
    out: dict[int, tuple] = {}
    with _AWARD_TEXT_LOCK:
        if _AWARD_TEXT.get("\0path") != path:
            _AWARD_TEXT.clear()
            _AWARD_TEXT["\0path"] = path
        for r in rows:
            if r in _AWARD_TEXT:
                out[r] = _AWARD_TEXT[r]
    ask = [r for r in rows if r not in out]
    if ask and _kw_text(db):
        got = db.execute(f"SELECT award_rowid, {', '.join(TX_KW_TEXT_COLS)} FROM hot.tx_kw_text WHERE rowid IN "
                         "(SELECT unnest(?::BIGINT[]))", [sorted(rows[r] for r in ask)]).fetchall()
        out.update((g[0], tuple(g[1:])) for g in got if g[0] in rows)
    elif ask:
        cols = [c for _, src in AWARD_TEXT for c in src]
        got, names = _display_by_rowid(db, ", ".join(cols), ask)
        for r in got:
            d = dict(zip(names, r))
            out[d["award_rowid"]] = tuple(" ".join(str(d[c]) for c in src if d[c] is not None) if len(src) > 1
                                          else d[src[0]] for _, src in AWARD_TEXT)
    if ask:
        with _AWARD_TEXT_LOCK:
            if len(_AWARD_TEXT) + len(ask) > AWARD_TEXT_CACHE:
                _AWARD_TEXT.clear()
                _AWARD_TEXT["\0path"] = path
            _AWARD_TEXT.update((r, out[r]) for r in ask if r in out)
    if len(out) != len(rows):
        raise _WalkStop()
    return out


class _TxKwJudge:
    """Decides rows of hot.tx_kw (rowid, award_rowid, name_hit) for one keyword search on the walk: True (it
    matches), False, or None (only the full lists can tell)."""

    def __init__(self, db: Any, fts: sqlite3.Connection, plan: list, pat: str, whole: set[int]) -> None:
        self.db, self.fts, self.plan, self.pat = db, fts, plan, pat
        self.whole, self.not_whole = set(whole), set()
        self.mem = sqlite3.connect(":memory:")
        tok = _fts_tokenize(fts).replace("'", "''")
        for t in ("aw", "ds"):
            self.mem.execute(f"CREATE VIRTUAL TABLE {t} USING fts5({FTS_COLUMNS}, tokenize='{tok}', detail=full)")

    def _awards(self, rows: dict[int, int]) -> None:
        """Sort awards (award_rowid -> one of its rowids) into whole / not_whole by the index's name / code query
        run on their indexed values."""
        text = _award_text(self.db, rows)
        self.mem.execute("DELETE FROM aw")
        self.mem.executemany(f"INSERT INTO aw(rowid, {', '.join(c for c, _ in AWARD_TEXT)}) VALUES (?,?,?,?,?,?)",
                             [(r, *v) for r, v in text.items()])
        hit: set[int] = set()
        for tokens, _rule in self.plan:
            hit |= {r[0] for r in self.mem.execute("SELECT rowid FROM aw WHERE aw MATCH ?", (_whole_query(tokens),))}
        self.whole |= hit
        self.not_whole |= set(rows) - hit

    def decide(self, rows: list[tuple]) -> list[Any]:
        out: dict[int, Any] = {}
        rest = [(rid, aw) for rid, aw, nm in rows if not (nm or aw in self.whole)]
        if rest:
            got = _pattern_rows(self.db, [r[0] for r in rest], self.pat, with_text=True)
            if got:  # the description index lists the award when its query matches this description alone
                self.mem.execute("DELETE FROM ds")
                self.mem.executemany("INSERT INTO ds(rowid, tx_descriptions) VALUES (?, ?)", got)
                ok: set[int] = set()
                for _tokens, rule in self.plan:
                    ok |= {r[0] for r in self.mem.execute("SELECT rowid FROM ds WHERE ds MATCH ?", (rule[0],))}
                out.update((rid, True if rid in ok else None) for rid, _d in got)
            ask = {aw: rid for rid, aw in rest if out.get(rid) is not True and aw not in self.whole
                   and aw not in self.not_whole}
            if ask:
                self._awards(ask)
        return [True if nm or aw in self.whole or out.get(rid) is True else out.get(rid, False)
                for rid, aw, nm in rows]


def _tx_kw_walk_blocks(db: Any, nm: str, w: str, args: list[Any], col: str, desc: bool, order_by: str) -> Any:
    """The window's rows (rowid, award_rowid, name_hit) in sort order, block by block: TX_WALK_STEPS rows each
    and every row with the block's last sort value too (a block never splits a tie); the last block holds the
    rest of the window."""
    c = f'a."{col}"'
    prev = None
    for step in itertools.chain(TX_WALK_STEPS, itertools.repeat(TX_WALK_STEPS[-1])):
        beyond, bargs = ("TRUE", []) if prev is None else (f"({c} {'<' if desc else '>'} ? OR {c} IS NULL)", [prev])
        got = db.execute(f"SELECT {c} FROM hot.tx_kw a WHERE {w} AND {beyond} ORDER BY {c} "
                         f"{'DESC' if desc else 'ASC'} NULLS LAST LIMIT 1 OFFSET ?", [*args, *bargs, step - 1]).fetchone()
        edge = got[0] if got else None
        if edge is None:  # the rest of the window: fewer rows than the step, or only NULLs past it
            n = db.execute(f"SELECT count(*) FROM hot.tx_kw a WHERE {w} AND {beyond}", [*args, *bargs]).fetchone()[0]
            if n > 4 * TX_WALK_ROWS:
                raise _WalkStop()
            cond, cargs = beyond, bargs
        else:
            cond, cargs = f"{beyond} AND {c} {'>=' if desc else '<='} ?", [*bargs, edge]
        yield db.execute(f"SELECT a.rowid, a.award_rowid, {nm} FROM hot.tx_kw a WHERE {w} AND {cond} "
                         f"ORDER BY {order_by}", [*args, *cargs]).fetchall()
        if edge is None:
            return
        prev = edge


class _TxKwWalk:
    """The walk (see the note above TX_FTS_SECONDS), resumable: run(most) decides rows until `most` are decided
    in all; True when it is settled (got holds the first `need` matches, or every match when fewer)."""

    def __init__(self, judge: _TxKwJudge, blocks: Any, need: int) -> None:
        self.judge, self.blocks, self.need = judge, blocks, need
        self.block: list[tuple] = []
        self.i = self.done = 0
        self.got: list[int] = []

    def run(self, most: int, deadline: float | None = None) -> bool:
        while len(self.got) < self.need:
            if self.i >= len(self.block):
                nxt = next(self.blocks, None)
                if nxt is None:
                    return True
                self.block, self.i = nxt, 0
                continue
            if self.done >= most or (deadline is not None and time.monotonic() > deadline):
                return False
            size = min(TX_WALK_FIRST if self.done < TX_WALK_FIRST else TX_WALK_CHUNK, most - self.done)
            part = self.block[self.i:self.i + size]
            self.i += len(part)
            self.done += len(part)
            for row, ok in zip(part, self.judge.decide(part)):
                if ok is None:
                    raise _WalkStop()
                if ok:
                    self.got.append(row[0])
                    if len(self.got) == self.need:
                        break
        return True


def _tx_kw_lists(fts: sqlite3.Connection, plan: list, seconds: float) -> tuple[set[int], set[int]] | None:
    """(name / code awards, description awards) of the keywords when the index lists them all within `seconds`;
    else None. _TooMany past TX_LIST_AWARDS awards in all."""
    deadline = time.monotonic() + seconds
    whole: set[int] = set()
    desc: set[int] = set()
    for tokens, rule in plan:
        for q, into in ((_whole_query(tokens), whole), (rule[0], desc)):
            got = _fts_list(fts, q, TX_LIST_AWARDS - len(whole) - len(desc), deadline)
            if got is None:
                return None
            into.update(got)
    return whole, desc


def _at_or_before(col: str, desc: bool, value: Any, key: Any) -> tuple[str, list[Any]]:
    """SQL over alias a: the row sorts at or before (value, key) in the search's order (the sort column with
    NULLS LAST, then contract_transaction_unique_key the same way)."""
    if key is None:
        raise _WalkStop()
    c, k, op = f'a."{col}"', "a.contract_transaction_unique_key", ">" if desc else "<"
    if value is None:
        return f"({c} IS NOT NULL OR {k} {op}= ?)", [key]
    return f"({c} {op} ? OR ({c} = ? AND {k} {op}= ?))", [value, value, key]


def _tx_kw_by_lists(db: Any, whole: set[int], desc: set[int], pat: str, name_parts: list[str], w: str,
                    args: list[Any], col: str, desc_order: bool, order_by: str, need: int) -> list[int]:
    """The lists way: rowids of the first `need` matching rows (see the note above TX_FTS_SECONDS)."""
    rid_sql = "SELECT a.rowid FROM hot.tx_kw a WHERE a.rowid IN (SELECT unnest(?::BIGINT[])) ORDER BY " + order_by
    cand: set[int] = set()
    if whole:
        db.execute("CREATE OR REPLACE TEMP TABLE txkw_w AS SELECT unnest(?::BIGINT[]) AS award_rowid", [sorted(whole)])
        cand |= {r[0] for r in db.execute(f"SELECT a.rowid FROM hot.tx_kw a JOIN txkw_w USING (award_rowid) WHERE {w} "
                                          f"ORDER BY {order_by} LIMIT ?", [*args, need]).fetchall()}
    for part in name_parts:
        cand |= {r[0] for r in db.execute(f"SELECT a.rowid FROM hot.tx_kw a WHERE {w} AND {part} ORDER BY {order_by} "
                                          "LIMIT ?", [*args, need]).fetchall()}
    desc = desc - whole
    if desc:
        before, bargs = "TRUE", []
        if len(cand) >= need:  # only description rows sorting before the need-th of these can be on the page
            edge = db.execute(f"SELECT a.\"{col}\", a.contract_transaction_unique_key FROM hot.tx_kw a WHERE a.rowid IN "
                              f"(SELECT unnest(?::BIGINT[])) ORDER BY {order_by} LIMIT 1 OFFSET ?",
                              [sorted(cand), need - 1]).fetchone()
            before, bargs = _at_or_before(col, desc_order, edge[0], edge[1])
        db.execute("CREATE OR REPLACE TEMP TABLE txkw_d AS SELECT unnest(?::BIGINT[]) AS award_rowid", [sorted(desc)])
        rows = [r[0] for r in db.execute(f"SELECT a.rowid FROM hot.tx_kw a JOIN txkw_d USING (award_rowid) WHERE {w} "
                                         f"AND {before} ORDER BY {order_by} LIMIT ?",
                                         [*args, *bargs, TX_LIST_DECIDE + 1]).fetchall()]
        if len(rows) > TX_LIST_DECIDE:
            raise _WalkStop()
        found = 0
        for i in range(0, len(rows), TX_WALK_CHUNK):  # in sort order: past `need` matches the rest cannot count
            hit = _pattern_rows(db, rows[i:i + TX_WALK_CHUNK], pat)
            cand |= {r[0] for r in hit}
            found += len(hit)
            if found >= need:
                break
    if not cand:
        return []
    return [r[0] for r in db.execute(rid_sql + " LIMIT ?", [sorted(cand), need]).fetchall()]


def _tx_kw_fast(db: Any, fts: sqlite3.Connection, words: Any, where: list[str], args: list[Any], col: str,
                order_by: str, limit: int, offset: int) -> list[int] | None:
    """rowids of hot.tx_kw rows `limit` from `offset` of the keyword search in order_by order, or None when the
    fast ways cannot tell (see the note above TX_FTS_SECONDS)."""
    names: dict[str, set[str]] = {}
    plan = _tx_kw_words(db, words, names)
    pat = "|".join(rule[1] for _tokens, rule in plan)
    piid = _piid_like_rowids(db, words)
    name_parts = _name_parts(db, names)
    nm = "(" + " OR ".join(name_parts) + ")" if name_parts else "FALSE"
    w = " AND ".join(where or ["TRUE"])
    desc = f'a."{col}" DESC' in order_by
    need = offset + limit
    start = time.monotonic()
    lists_ok = [True]  # False once the lists are known to be too long or the lists way cannot settle the search

    def by_lists(seconds: float) -> list[int] | None:
        if not lists_ok[0]:
            return None
        try:
            lists = _tx_kw_lists(fts, plan, seconds)
            if lists is None:
                return None
            return _tx_kw_by_lists(db, lists[0] | piid, lists[1], pat, name_parts, w, args, col, desc, order_by, need)
        except (_TooMany, _WalkStop):
            lists_ok[0] = False
            return None
    # A rare keyword's lists come back in milliseconds: try them briefly first. Then the walk's first rows (a
    # common keyword matches near the top), the lists with the full time, and the rest of the walk (until
    # TX_WALK_SECONDS from the start: past that the full lists rarely finish within the answer's time either).
    got = by_lists(TX_FTS_FIRST_SECONDS)
    if got is not None:
        return got[offset:]
    walk: _TxKwWalk | None = _TxKwWalk(_TxKwJudge(db, fts, plan, pat, piid),
                                       _tx_kw_walk_blocks(db, nm, w, args, col, desc, order_by), need)
    try:
        if walk.run(TX_WALK_FIRST):
            return walk.got[offset:]
    except _WalkStop:
        walk = None
    got = by_lists(TX_FTS_SECONDS)
    if got is not None:
        return got[offset:]
    try:
        if walk is not None and walk.run(TX_WALK_ROWS, start + TX_WALK_SECONDS):
            return walk.got[offset:]
    except _WalkStop:
        pass
    return None


def _tx_keyword_rows_kw(db: Any, fts: sqlite3.Connection, words: Any, where: list[str], args: list[Any], col: str,
                        order_by: str, show: list[str], limit: int, offset: int) -> list[tuple] | None:
    """The tx_kw path (build_hot.py): hot.tx_kw holds each transaction's award_rowid, filter, sort, page and name
    columns in action_date order, so a date window reads only its own row groups. A transaction matches when its
    award's name / code fields match (every transaction of that award), its own agency, parent or place name
    does, or its own description does (the description pattern, on an award the description index lists). The
    rows are found in sort order (_tx_kw_fast: a short award list, else a walk down the sort order) and the page's
    award-level columns come from hot.award_display by award_rowid; when neither fast way settles it, the award
    lists are read in full (_tx_keyword_rows_kw_sets). None when a column needed is not there (the older paths
    answer)."""
    kw_cols = _hot_columns(db, "tx_kw")
    need = _where_columns(where) | {col, "contract_transaction_unique_key", "award_rowid", "transaction_description", "action_date",
                                    *NAME_COLS}
    award_cols = [c for c in show if c not in kw_cols]
    if not (need <= kw_cols and set(award_cols) <= {*TX_AWARD_COLS, "contract_award_unique_key"}
            and (not award_cols or _display(db, award_cols))):
        return None
    rids = _tx_kw_fast(db, fts, words, where, args, col, order_by, limit, offset)
    if rids is None:
        return _tx_keyword_rows_kw_sets(db, fts, words, where, args, order_by, show, limit, offset, kw_cols,
                                        award_cols)
    return _tx_kw_show(db, rids, show, kw_cols, award_cols)


def _tx_kw_show(db: Any, rids: list[int], show: list[str], kw_cols: set[str], award_cols: list[str]) -> list[tuple]:
    """The `show` columns of these hot.tx_kw rows, in this order (award-level columns from hot.award_display)."""
    tx_show = [c for c in show if c in kw_cols]
    names_out = list(dict.fromkeys([*tx_show, "award_rowid", "contract_transaction_unique_key", "action_date"]))
    sel = ", ".join(f'a."{c}"' for c in names_out)
    got = {r[0]: dict(zip(names_out, r[1:])) for r in db.execute(
        f"SELECT a.rowid, {sel} FROM hot.tx_kw a WHERE a.rowid IN (SELECT unnest(?::BIGINT[]))", [rids]).fetchall()}
    rows = [got[r] for r in rids]
    _tx_own_cols(db, rows, award_cols)
    return [tuple(r.get(c) for c in show) for r in rows]


def _tx_keyword_rows_kw_sets(db: Any, fts: sqlite3.Connection, words: Any, where: list[str], args: list[Any],
                             order_by: str, show: list[str], limit: int, offset: int, kw_cols: set[str],
                             award_cols: list[str]) -> list[tuple]:
    """Every matched award listed from the keyword index (MAX_TX_KEYWORD_AWARDS at most), then two passes over
    the window: rows of those awards or with a matched name, then the description pattern, sort and page."""
    names: dict[str, set[str]] = {}
    whole, some, pat = _tx_keyword_match(db, fts, words, wide=True, names=names)
    if not (whole or some or names):
        return []
    db.execute("CREATE OR REPLACE TEMP TABLE txkw_aw AS SELECT unnest(?::BIGINT[]) AS award_rowid, "
               "unnest(?::BOOLEAN[]) AS whole",
               [[*sorted(whole), *sorted(some)], [True] * len(whole) + [False] * len(some)])
    # Pass 1, narrow columns only, one scan of the window: rowids of transactions of matched awards or with a
    # matched name (a constant IN list per name column, filtered on the column's dictionary).
    w = " AND ".join(where or ["TRUE"])
    name_parts, name_args = [], []
    for c, hits in names.items():
        if len(hits) <= MAX_NAME_LITERALS:
            name_parts.append(f"a.{c} IN (" + ", ".join("'" + v.replace("'", "''") + "'" for v in sorted(hits)) + ")")
        else:
            name_parts.append(f"a.{c} IN (SELECT unnest(?::VARCHAR[]))")
            name_args.append(sorted(hits))
    nm = "(" + " OR ".join(name_parts) + ")" if name_parts else "FALSE"
    db.execute("CREATE OR REPLACE TEMP TABLE txkw_c AS SELECT rid, kw OR nm AS whole FROM ("
               f"SELECT a.rowid AS rid, coalesce(k.whole, FALSE) AS kw, k.award_rowid IS NOT NULL AS ka, {nm} AS nm "
               f"FROM hot.tx_kw a LEFT JOIN txkw_aw k USING (award_rowid) WHERE {w}) WHERE ka OR nm",
               [*name_args, *args])
    # Pass 2, those rows only: the description pattern for transactions of description-matched awards, then
    # sort and page.
    tx_show = [c for c in show if c in kw_cols]
    names_out = list(dict.fromkeys([*tx_show, "award_rowid", "contract_transaction_unique_key", "action_date"]))
    sel = ", ".join(f'a."{c}"' for c in names_out)
    rows = [dict(zip(names_out, r)) for r in db.execute(
        f"SELECT {sel} FROM hot.tx_kw a JOIN txkw_c c ON a.rowid = c.rid WHERE c.whole OR "
        f"regexp_matches(lower(coalesce(a.transaction_description, '')), ?) ORDER BY {order_by} LIMIT ? OFFSET ?",
        [pat or "a^", limit, offset]).fetchall()]
    _tx_own_cols(db, rows, award_cols)
    return [tuple(r.get(c) for c in show) for r in rows]


OVER_TIME_MESSAGES = ['For searches, time period start and end dates are currently limited to an earliest date of 2007-10-01.  For data going back to 2000-10-01, use either the Custom Award Download feature on the website or one of our download or bulk_download API endpoints as listed on https://api.usaspending.gov/docs/endpoints. ', "The 'subawards' field will be deprecated in the future. Set 'spending_level' to 'subawards' instead. See documentation for more information.", "You may see additional month, quarter and year results when searching for Awards or Subawards. This is due to Awards or Subawards overlapping with the time period specified but having an 'action date' outside of that time period."]
CONTRACT_ONLY_FILTERS = ("naics_codes", "psc_codes", "set_aside_type_codes", "extent_competed_type_codes",
                         "contract_pricing_type_codes")


def _fy_periods(start: str, end: str, group: str) -> list[tuple[int, int]]:
    """Every (fiscal_year, part) from start to end; part is the quarter or fiscal month (October = 1)."""
    import datetime as _dt
    s, e = _dt.date.fromisoformat(start), _dt.date.fromisoformat(end)
    out: list[tuple[int, int]] = []
    y, m = s.year, s.month
    while (y, m) <= (e.year, e.month):
        fy = y + 1 if m >= 10 else y
        fm = (m - 10) % 12 + 1
        key = (fy, 0) if group == "fiscal_year" else (fy, (fm - 1) // 3 + 1) if group == "quarter" else (fy, fm)
        if not out or out[-1] != key:
            out.append(key)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def spending_over_time(body: dict[str, Any]) -> dict[str, Any]:
    if set(body) - {"group", "filters"}:
        raise Pass("body_keys")
    group = body.get("group")
    if group not in ("fiscal_year", "quarter", "month"):
        raise Pass("group")
    filters = dict(body.get("filters") or {})
    if filters.get("keywords"):
        raise Pass("over_time_keywords")
    periods = filters.pop("time_period", None) or []
    # No window, or an open end, means all of USAspending's searchable history (FY2008 on) through today.
    if not periods:
        periods = [{}]
    if len(periods) != 1 or periods[0].get("date_type") not in (None, "action_date"):
        raise Pass("over_time_period")
    periods = [{**periods[0], "start_date": periods[0].get("start_date") or "2007-10-01",
                "end_date": periods[0].get("end_date") or __import__("datetime").date.today().isoformat()}]
    start, end = periods[0]["start_date"], periods[0]["end_date"]
    codes = filters.get("award_type_codes")
    if asst.enabled() and (not codes or set(codes) & asst.CODES):
        a_sums = _assistance_part(lambda db, meta: (asst.check_tx_window(meta, start, end),
                                                    asst.over_time_sums(db, meta, filters, codes, start, end,
                                                                        group))[1], codes)
        if a_sums is not None:
            sums: dict[tuple[int, int], dict[str, float]] = {}
            if _contracts_wanted(codes, filters):
                _check_window({"time_period": [{"start_date": start, "end_date": end}]})
                db, fts = _connections()
                cf = {k: v for k, v in filters.items() if k != "program_numbers"}
                parts = {"Contract_Obligations": CONTRACT_CODES, "Idv_Obligations": IDV_CODES}
                _over_time_guard(db, fts, cf, start, end)
                sums = _over_time_hot(db, fts, cf, codes, start, end, group, parts)
                if sums is None:
                    sums = _over_time_scan(db, fts, cf, codes, start, end, group, parts)
            return _over_time_results(sums, start, end, group, False, a_sums)
    _check_window({"time_period": [{"start_date": start, "end_date": end}]})
    note = not codes and not any(filters.get(k) for k in CONTRACT_ONLY_FILTERS)  # answered contracts-only
    if codes:
        copied = set(CONTRACT_CODES) | set(IDV_CODES)
        if not set(codes) & copied:
            raise Pass("award_type_not_copied")
        note = note or bool(set(codes) - copied)
    _contracts_only_pass(note)
    db, fts = _connections()
    parts = {"Contract_Obligations": CONTRACT_CODES, "Idv_Obligations": IDV_CODES}
    _over_time_guard(db, fts, filters, start, end)
    sums = _over_time_hot(db, fts, filters, codes, start, end, group, parts)
    if sums is None:
        sums = _over_time_scan(db, fts, filters, codes, start, end, group, parts)
    return _over_time_results(sums, start, end, group, note)


def _over_time_guard(db: Any, fts: sqlite3.Connection, filters: dict[str, Any], start: str, end: str) -> None:
    """_rekey_tx_guard for spending_over_time (either path): the award types summed (contract codes as asked, any
    IDV code as every IDV: the answer passes an IDV subset), and recipient text matched by both forms (the hot path
    scans names on the row, the full query uses the keyword index)."""
    codes = filters.get("award_type_codes")
    types: list[str] = []
    targs: list[Any] = []
    if codes:
        con = [c for c in codes if c in CONTRACT_CODES]
        if set(con) == set(CONTRACT_CODES):
            types.append("a.award_or_idv_flag = 'AWARD'")
        elif con:
            types.append("a.award_type_code IN (" + ",".join("?" * len(con)) + ")")
            targs += con
        if set(codes) & set(IDV_CODES):
            types.append("a.award_or_idv_flag = 'IDV'")
        if not types:
            return  # no contract or IDV type asked for: no transaction of the copy is summed
    more = (["(" + " OR ".join(types) + ")"] if types else []) + ["a.action_date BETWEEN ? AND ?"]
    _rekey_tx_guard(db, fts, {**filters, "award_type_codes": ["*ALL*"]}, more, [*targs, start, end])


def _contracts_wanted(codes: list[str] | None, filters: dict[str, Any]) -> bool:
    """Whether contracts or IDVs can match: some of their types asked for (or none named), and no assistance-listing
    filter (contracts carry none)."""
    return (not codes or bool(set(codes) & (set(CONTRACT_CODES) | set(IDV_CODES)))) \
        and not filters.get("program_numbers")


def _assistance_part(run: Any, codes: list[str] | None) -> Any:
    """run(db, meta) on the assistance copy. None when it cannot answer and contracts are asked for too (the caller
    then answers as without the assistance copy: contracts only, said in messages); Pass when only assistance is."""
    try:
        db, _fts = _connections()
        return run(db, asst.ready(db))
    except Pass as p:
        if str(p) == asst.GAP_REASON:  # part of the current fiscal year missing: live, not contracts-only
            raise
        if codes and not set(codes) & (set(CONTRACT_CODES) | set(IDV_CODES)):
            raise
        return None


def _over_time_scan(db: Any, fts: sqlite3.Connection, filters: dict[str, Any], codes: list[str] | None,
                    start: str, end: str, group: str, parts: dict[str, list[str]]) -> dict[tuple[int, int], dict[str, float]]:
    # Both groups in one scan: _where puts the award-type condition first; the rest is the same for both.
    type_sql: dict[str, str] = {}
    type_args: dict[str, list[Any]] = {}
    common: list[str] = []
    common_args: list[Any] = []
    for key, group_codes in parts.items():
        use = [c for c in (codes or group_codes) if c in group_codes]
        if not use:
            continue
        where, args, _r, _k = _where({**filters, "award_type_codes": use}, fts, "tx")
        targs = args[:len(use)] if where[0].startswith("a.award_type_code IN") else []
        type_sql[key], type_args[key] = where[0], targs
        common, common_args = where[1:], args[len(targs):]
    keys = list(type_sql)
    fy = "(year(a.action_date) + CASE WHEN month(a.action_date) >= 10 THEN 1 ELSE 0 END)"
    fm = "((month(a.action_date) + 2) % 12 + 1)"
    part = "0" if group == "fiscal_year" else f"(({fm} - 1) // 3 + 1)" if group == "quarter" else fm
    sums_sql = ", ".join(f"sum(a.federal_action_obligation) FILTER (WHERE {type_sql[k]})" for k in keys)
    any_type = "(" + " OR ".join(type_sql[k] for k in keys) + ")"
    targs = [x for k in keys for x in type_args[k]]
    sql = (f"SELECT {fy}, {part}, {sums_sql} FROM tx a WHERE {any_type} AND "
           + " AND ".join([*common, "a.action_date BETWEEN ? AND ?"]) + " GROUP BY 1, 2")
    sums: dict[tuple[int, int], dict[str, float]] = {}
    for row in db.execute(sql, [*targs, *targs, *common_args, start, end]).fetchall():
        for k, total in zip(keys, row[2:]):
            if total is not None:
                sums.setdefault((int(row[0]), int(row[1])), {})[k] = float(total)
    return sums


def _over_time_hot(db: Any, fts: sqlite3.Connection, filters: dict[str, Any], codes: list[str] | None,
                   start: str, end: str, group: str, parts: dict[str, list[str]]) -> dict[tuple[int, int], dict[str, float]] | None:
    """Sums from hot.recipient_month (one row per recipient, agency, award type and fiscal month) when the only
    filters are award types plus either recipient text (name-scan form) or toptier agencies, and the window covers
    whole fiscal months (the last month may be partial when nothing in it falls after the end date). None: answer
    with the transaction scan."""
    import datetime as _dt
    used = set(k for k, v in filters.items() if v)
    if not _hot("recipient_month") or used - {"award_type_codes", "recipient_search_text", "agencies"}:
        return None
    # Agencies only without recipient text (agencies with it: the full query, under the same recipient rule).
    if {"agencies", "recipient_search_text"} <= used:
        return None
    ag_sql: list[str] = []
    ag_args: list[Any] = []
    for ag in filters.get("agencies") or []:
        # recipient_month carries toptier awarding and funding agency names only; subtiers use the scan.
        if set(ag) - {"type", "tier", "name"} or ag.get("type") not in ("awarding", "funding") \
                or ag.get("tier") != "toptier":
            return None
        ag_sql.append(f"{ag['type']}_agency_name = ?")
        ag_args.append(ag["name"])
    s_day, e_day = _dt.date.fromisoformat(start), _dt.date.fromisoformat(end)
    if s_day.day != 1 or s_day > e_day:
        return None
    cols = _hot_columns(db, "recipient_month")
    has_flag = "award_or_idv_flag" in cols
    conds: dict[str, tuple[str, list[Any]]] = {}
    for key, group_codes in parts.items():
        use = [c for c in (codes or group_codes) if c in group_codes]
        if not use:
            continue
        if set(use) == set(CONTRACT_CODES):
            conds[key] = ("award_or_idv_flag = 'AWARD'", []) if has_flag else \
                ("award_type_code IN ('A','B','C','D')", [])
        elif set(use) == set(IDV_CODES):
            if not has_flag:
                return None
            conds[key] = ("award_or_idv_flag = 'IDV'", [])
        elif set(use) <= set(CONTRACT_CODES):
            conds[key] = ("award_type_code IN (" + ",".join("?" * len(use)) + ")", list(use))
        else:
            return None  # an IDV subset: _group passes it
    if not conds:
        return None
    terms = filters.get("recipient_search_text")
    rcp_sql, rcp_args = "TRUE", []
    if terms:
        # recipient_month holds each transaction's own recipient columns: live's transaction rule (_recipient_live)
        # on them, as the full query applies it to each transaction.
        rcp_sql, rcp_args = _recipient_live(db, terms, "tx", "")

    def fym(d: Any) -> tuple[int, int]:
        return (d.year + 1 if d.month >= 10 else d.year, (d.month - 10) % 12 + 1)
    (fy0, fm0), (fy1, fm1) = fym(s_day), fym(e_day)
    keys = list(conds)
    sums_sql = ", ".join(f"sum(r.obligation) FILTER (WHERE {conds[k][0]})" for k in keys)
    any_type = "(" + " OR ".join(conds[k][0] for k in keys) + ")"
    targs = [x for k in keys for x in conds[k][1]]
    win = "(fiscal_year::INTEGER * 100 + fiscal_month) BETWEEN ? AND ?"
    wargs = [fy0 * 100 + fm0, fy1 * 100 + fm1]
    # The recipient match reads only the row's own recipient columns, so one filtered scan of the table gives the
    # same rows as matching the distinct recipients first and joining back, without building that distinct set
    # (17M rows into memory, 2-3 s a call on the full copy; this scan takes well under half a second).
    sql = (f"SELECT fiscal_year, fiscal_month, max(last_action_date), {sums_sql} FROM hot.recipient_month r "
           f"WHERE {any_type} AND {win} AND {' AND '.join([rcp_sql, *ag_sql])} GROUP BY 1, 2")
    rows = db.execute(sql, [*targs, *targs, *wargs, *rcp_args, *ag_args]).fetchall()
    from decimal import Decimal
    exact: dict[tuple[int, int], dict[str, Decimal]] = {}
    for row in rows:
        y, fm, last = int(row[0]), int(row[1]), row[2]
        if (y, fm) == (fy1, fm1) and last is not None and str(last)[:10] > end:
            return None  # the window ends inside a month that has later activity
        part = 0 if group == "fiscal_year" else (fm - 1) // 3 + 1 if group == "quarter" else fm
        for k, total in zip(keys, row[3:]):
            if total is not None:
                d = exact.setdefault((y, part), {})
                d[k] = d.get(k, Decimal(0)) + Decimal(str(total))
    return {p: {k: float(v) for k, v in d.items()} for p, d in exact.items()}


def _over_time_results(sums: dict[tuple[int, int], dict[str, float]], start: str, end: str, group: str,
                       note: bool, assisted: dict[tuple[int, int], dict[str, Any]] | None = None) -> dict[str, Any]:
    results = []
    for y, q in _fy_periods(start, end, group):
        got = sums.get((y, q), {})
        c, i = round(got.get("Contract_Obligations", 0), 2), round(got.get("Idv_Obligations", 0), 2)
        a = {k: round(float(v), 2) for k, v in (assisted or {}).get((y, q), {}).items()}
        tp: dict[str, str] = {"fiscal_year": str(y)}
        if group == "quarter":
            tp["quarter"] = str(q)
        elif group == "month":
            tp["month"] = str(q)
        results.append({
            "aggregated_amount": round(c + i + sum(a.values()), 2), "time_period": tp,
            "Contract_Obligations": c, "Direct_Obligations": a.get("Direct_Obligations", 0),
            "Grant_Obligations": a.get("Grant_Obligations", 0), "Idv_Obligations": i,
            "Loan_Obligations": a.get("Loan_Obligations", 0), "Other_Obligations": a.get("Other_Obligations", 0),
            "total_outlays": None, "Contract_Outlays": None,
            "Direct_Outlays": None, "Grant_Outlays": None, "Idv_Outlays": None, "Loan_Outlays": None,
            "Other_Outlays": None,
        })
    return {"group": group, "results": results, "spending_level": "transactions",
            "messages": list(OVER_TIME_MESSAGES) + ([CONTRACTS_ONLY_NOTE] if note else [])}


CATEGORY_MESSAGES = ['For searches, time period start and end dates are currently limited to an earliest date of 2007-10-01.  For data going back to 2000-10-01, use either the Custom Award Download feature on the website or one of our download or bulk_download API endpoints as listed on https://api.usaspending.gov/docs/endpoints. ', "'subawards' will be deprecated in the future. Set ‘spending_level’ to ‘subawards’ instead. See documentation for more information. "]


# Categories the copy answers: (group-by column, name column) for the code-and-name ones, None for the rest.
# state_territory and country group on the place of performance.
CATEGORY_KEYS: dict[str, tuple[str, str] | None] = {
    "psc": ("product_or_service_code", "product_or_service_code_description"),
    "naics": ("naics_code", "naics_description"),
    "state_territory": ("primary_place_of_performance_state_code", "primary_place_of_performance_state_name"),
    "country": ("primary_place_of_performance_country_code", "primary_place_of_performance_country_name"),
    "recipient": None, "awarding_agency": None, "funding_agency": None,
    "awarding_subagency": None, "funding_subagency": None,
}
# Live (spending_by_agency_types.py) groups transactions on the sub-tier code and names each row from its agency
# tables: id (the sub-tier's agency id), code (the sub-tier abbreviation: USN, DLA ...), name, agency_id (the top-tier
# agency's own table id, DoD 126, VA 37, not the 1173 / 561 of /references/toptier_agencies/), agency_abbreviation,
# agency_name, agency_slug and subagency_slug (Django slugify of the two names). Before 2026-12-20 the copy grouped on
# the name and answered code None with no ids or slugs; then these passed. The copy answers them from agencies.json
# (ref_snapshot.py) only for a code it can name exactly (_subagency_names); any other row passes.
SUBAGENCY_PREFIX = {"awarding_subagency": "awarding", "funding_subagency": "funding"}


def _slugify(value: str) -> str:
    """Django's slugify (allow_unicode=False), as live makes agency_slug and subagency_slug."""
    value = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii")
    value = re.sub(r"[^\w\s-]", "", value.lower())
    return re.sub(r"[-\s]+", "-", value).strip("-_")


def _subagency_names() -> dict[str, dict[str, Any]] | None:
    """sub-tier code -> live's row fields (and the top-tier code, "_top"), from agencies.json. None without a
    snapshot that carries verified top-tier table ids (toptier_ids_verified; older files lack it: fail closed).
    A code is named only when it is proven: one agency row has it, that row's sub-tier name has no other known code
    (live's autocomplete rows merge same-named sub-tiers of a top tier, so a shared name would leave id and
    abbreviation unproven), the names are present and the top tier's table id is known. "Other known code" is
    judged within the row's top tier (subtier_codes_by_toptier: live merges same-named sub-tiers only within a top
    tier) when the file carries that map, otherwise across every top tier (subtier_code_by_name, older files).
    A shared-name code is also named when its award-detail proof (shared_name_codes) holds up.
    ref_snapshot.subtier_coverage counts codes by the same rules."""
    meta = SNAP.ref_meta.get("agencies") or {}
    if "subagency" not in _ref_tables:
        out: dict[str, dict[str, Any]] | None = None
        if meta.get("complete") is True and meta.get("toptier_ids_verified") is True:
            out = {}
            rows = {r.get("id"): r for r in SNAP.ref.get("agencies") or () if r.get("id") is not None}
            codes_by_name = meta.get("subtier_code_by_name") or {}
            by_top = meta.get("subtier_codes_by_toptier")
            same_name: dict[tuple[Any, str], int] = {}
            for r in rows.values():
                k = (r.get("toptier_code"), str(r.get("subtier_name") or "").upper())
                same_name[k] = same_name.get(k, 0) + 1
            for code, rid in (meta.get("id_by_subtier_code") or {}).items():
                r = rows.get(rid) if isinstance(rid, int) and not isinstance(rid, bool) else None
                if r is None or r.get("subtier_code") != code:
                    continue
                sub, top, tid = r.get("subtier_name"), r.get("toptier_name"), r.get("toptier_agency_id")
                if not sub or not top or not isinstance(tid, int) or isinstance(tid, bool):
                    continue
                if isinstance(by_top, dict):
                    known = (by_top.get(r.get("toptier_code")) or {}).get(sub.upper())
                else:
                    known = codes_by_name.get(sub)
                if known != [code] or same_name[(r.get("toptier_code"), sub.upper())] != 1:
                    continue
                out[code] = {"id": rid, "code": r.get("subtier_abbreviation"), "name": sub, "agency_id": tid,
                             "agency_abbreviation": r.get("toptier_abbreviation"), "agency_name": top,
                             "agency_slug": _slugify(top), "subagency_slug": _slugify(sub),
                             "_top": r.get("toptier_code")}
            # Codes whose name has several codes in its top tier (FAS 4730 / 4732 / 4735) have no agency row of
            # their own in the file; ref_snapshot.py proves each one's row from one award detail (live names a
            # code from the same Agency / SubtierAgency row there and in spending_by_agency_types.py). Only proofs
            # that hold up are used (ref_answers.shared_name_proofs); the rest pass as before.
            for code, p in ra.shared_name_proofs(meta, rows, out).items():
                sub, top = p["subtier_name"], p["toptier_name"]
                out[code] = {"id": p["id"], "code": p.get("subtier_abbreviation"), "name": sub,
                             "agency_id": p["toptier_agency_id"], "agency_abbreviation": p.get("toptier_abbreviation"),
                             "agency_name": top, "agency_slug": _slugify(top), "subagency_slug": _slugify(sub),
                             "_top": p["toptier_code"]}
        _ref_tables["subagency"] = out
    return _ref_tables["subagency"]


def _subagency_row(r: tuple, amt: float | None) -> dict[str, Any]:
    """Live's row for one sub-tier code bucket r = (code, amount, min name, max name, min top-tier code, max
    top-tier code). Passes unless the copy's transactions agree with the reference: one sub-tier name, the
    reference's, and one top-tier code, the reference's (a renamed or moved sub-tier is not proven)."""
    if amt is None:  # every obligation blank: live's sum is 0, not null
        raise Pass("category_amount_null")
    names = _subagency_names()
    if names is None:
        raise Pass("no_subagency_reference")
    ref = names.get(str(r[0]))
    if ref is None:
        # One sub-tier name with several codes in its top tier (FAS: 4730, 4732, 4735): live's agency rows merge
        # them under one id, and which id and abbreviation live shows for each code is not in the reference.
        by_top = (SNAP.ref_meta.get("agencies") or {}).get("subtier_codes_by_toptier") or {}
        if any(str(r[0]) in codes and len(codes) > 1 for m in by_top.values() if isinstance(m, dict)
               for codes in m.values() if isinstance(codes, list)):
            raise Pass("category_subagency_shared_name")
        raise Pass("category_subagency_unknown_code")
    if not (r[2] == r[3] == ref["name"]) or not (r[4] == r[5] == ref["_top"]):
        raise Pass("category_subagency_names")
    return {**{k: v for k, v in ref.items() if k != "_top"}, "amount": amt, "total_outlays": None}


_NAICS_NAMES: dict[str, Any] = {"src": None, "map": {}}


def _naics_names() -> dict[str, tuple[Any, Any]]:
    """code -> (description, year_retired) from ref/naics.json (ref_snapshot.py), as live's category rows show
    them (live reads both from its NAICS table); {} without it."""
    ref = SNAP.ref.get("naics")
    if _NAICS_NAMES["src"] is not ref:
        _NAICS_NAMES["map"] = {str(r["code"]): (r.get("description"), r.get("year_retired")) for r in ref or []
                               if r.get("code") and r.get("description")}
        _NAICS_NAMES["src"] = ref
    return _NAICS_NAMES["map"]


_PSC_NAMES: dict[str, Any] = {"src": None, "map": {}}


def _psc_names() -> dict[str, str]:
    """code -> description as live's category rows show it (live reads its PSC table, whose newer rows are in mixed
    case: 7E20, DE01; FPDS files them in capitals): psc.json "table", else the tree. {} without a snapshot."""
    ref = SNAP.ref.get("psc")
    if _PSC_NAMES["src"] is not ref:
        names = dict(_psc_codes() or {})
        for r in ((SNAP.ref_meta.get("psc") or {}).get("table") or {}).get("rows") or ():
            if r.get("product_or_service_code") and r.get("psc_description"):
                names[str(r["product_or_service_code"])] = r["psc_description"]
        _PSC_NAMES["map"], _PSC_NAMES["src"] = names, ref
    return _PSC_NAMES["map"]


def _fill_recipient_duns(db: Any, rows: list[tuple]) -> list[tuple]:
    """Category rows are (uei, amount, name, uei, duns, has_parent). Live's `code` is the DUNS of its recipient
    table, kept for a UEI after DUNS numbers stopped being filed (April 2022); a window after that has none, so
    take the one last filed with the UEI. A UEI never filed with one: live may know it from SAM, so pass."""
    need = sorted({r[3] for r in rows if r[3] and not r[4]})
    if not need:
        return rows
    found = dict(db.execute(f"""SELECT recipient_uei, arg_max(recipient_duns, action_date) FROM tx
        WHERE recipient_uei IN ({','.join('?' * len(need))}) AND recipient_duns IS NOT NULL GROUP BY 1""",
                            need).fetchall())
    if len(found) < len(need):
        raise Pass("category_recipient_duns_unknown")
    return [(*r[:4], r[4] or found.get(r[3]), *r[5:]) for r in rows]


def spending_by_category(body: dict[str, Any], category: str) -> dict[str, Any]:
    if set(body) - {"filters", "limit", "page"}:
        raise Pass("body_keys")
    if category not in CATEGORY_KEYS:
        raise Pass("category_" + category)
    filters = dict(body.get("filters") or {})
    words = filters.pop("keywords", None)
    if words:
        # compare_live 2026-12-20: the cybersecurity quarter's top 10 PSC rows differed from live's, and in a second
        # run NAICS rows did too (541990: live $27.4M, copy $43.0M). The cause applies to every category: live
        # matches each transaction on its own PSC, NAICS and recipient text, while the copy matches an award's
        # latest text (KW_AWARD_COLS) and brings in all its transactions. Every category with keywords goes to live
        # until the copy matches per transaction.
        raise Pass("category_keywords")
    periods = filters.pop("time_period", None) or []
    if len(periods) > 1 or (periods and periods[0].get("date_type") not in (None, "action_date")):
        raise Pass("category_period")
    codes = filters.get("award_type_codes")
    limit = int(body.get("limit") or 10)
    page = int(body.get("page") or 1)
    if asst.enabled() and (not codes or set(codes) & asst.CODES):
        merged = _category_with_assistance(category, filters, words, periods, codes, limit, page)
        if merged is not None:
            return merged
    _check_window({"time_period": periods} if periods else {})
    note = not codes and not any(filters.get(k) for k in CONTRACT_ONLY_FILTERS)  # answered contracts-only
    _contracts_only_pass(note)
    if not codes:
        filters["award_type_codes"] = ["*ALL*"]
    db, fts = _connections()
    if category in SUBAGENCY_PREFIX:
        if _subagency_names() is None:
            raise Pass("no_subagency_reference")
        # Live orders the buckets on the amount alone (Elasticsearch bucket_sort, no tie-breaker): equal amounts in
        # the page, or at either edge of it, could come in another order, so they pass.
        off = (page - 1) * limit
        before = 1 if off else 0
        rows = _category_rows(db, fts, category, filters, words, periods, limit + 1 + before, off - before)
        if any(x[1] == y[1] for x, y in zip(rows, rows[1:])):
            raise Pass("category_subagency_ties")
        return _category_answer(category, rows[before:], limit, page, note)
    rows = _category_rows(db, fts, category, filters, words, periods, limit + 1, (page - 1) * limit)
    if category == "recipient":
        rows = _fill_recipient_duns(db, rows[:limit]) + rows[limit:]
    return _category_answer(category, rows, limit, page, note)


def _category_rows(db: Any, fts: sqlite3.Connection, category: str, filters: dict[str, Any], words: Any,
                   periods: list[dict[str, Any]], limit: int | None, offset: int) -> list[tuple]:
    """(key, amount, extra...) per category value over contract and IDV transactions, largest first."""
    where, args, _r, _k = _where(filters, fts, "tx")
    more: list[str] = []
    more_args: list[Any] = []
    for p in periods:
        more.append("a.action_date BETWEEN ? AND ?")
        more_args += [p.get("start_date") or "2007-10-01", p.get("end_date") or "2099-12-31"]
    where, args = [*where, *more], [*args, *more_args]
    _rekey_tx_guard(db, fts, filters, more, more_args, words)
    if words:
        # Transactions matching the keywords on their own fields (as spending_by_transaction does).
        n, pat = _tx_keyword_keys(db, fts, words)
        if not n:
            where.append("FALSE")
        where += ["a.contract_award_unique_key IN (SELECT contract_award_unique_key FROM txkw_keys)", TX_KW_WHERE]
        args.append(pat)
    w = " AND ".join(where or ["TRUE"])
    if CATEGORY_KEYS[category]:
        code, desc = CATEGORY_KEYS[category]
        key, extra = f"a.{code}", f"arg_max(a.{desc}, a.action_date)"
    elif category in SUBAGENCY_PREFIX:
        p = SUBAGENCY_PREFIX[category]
        key = f"a.{p}_sub_agency_code"
        extra = (f"min(a.{p}_sub_agency_name), max(a.{p}_sub_agency_name), min(a.{p}_agency_code), "
                 f"max(a.{p}_agency_code)")
    elif category == "recipient":
        key = "coalesce(a.recipient_uei, a.recipient_duns, a.recipient_name)"
        extra = ("arg_max(a.recipient_name, a.action_date), arg_max(a.recipient_uei, a.action_date), "
                 "arg_max(a.recipient_duns, a.action_date), bool_or(a.recipient_parent_uei IS NOT NULL OR a.recipient_parent_duns IS NOT NULL)")
    else:
        col = "awarding_agency_name" if category == "awarding_agency" else "funding_agency_name"
        key, extra = f"a.{col}", f"min(a.{col})"
    page_sql = "" if limit is None else " LIMIT ? OFFSET ?"
    return db.execute(f"SELECT {key} AS k, sum(a.federal_action_obligation) AS amt, {extra} FROM tx a WHERE {w} "
                      f"GROUP BY 1 HAVING k IS NOT NULL ORDER BY amt DESC, k{page_sql}",
                      [*args, *([] if limit is None else [limit, offset])]).fetchall()


def _category_with_assistance(category: str, filters: dict[str, Any], words: Any, periods: list[dict[str, Any]],
                              codes: list[str] | None, limit: int, page: int) -> dict[str, Any] | None:
    """spending_by_category over contracts and assistance together. None: the assistance copy cannot answer and
    contracts are asked for too (answer as without it); Pass when only assistance is asked for."""
    from decimal import Decimal
    start = (periods[0].get("start_date") if periods else None) or "2007-10-01"
    end = (periods[0].get("end_date") if periods else None) or "2099-12-31"

    def run(db: Any, meta: dict[str, Any]) -> dict[str, Any]:
        if words:
            raise Pass("assistance_keywords")
        if category in ("psc", "naics"):
            # Assistance transactions carry no PSC or NAICS code: they add no rows. Still check the filters (a
            # missing part of the current fiscal year changes no row here).
            try:
                asst.check_tx_window(meta, start, end)
            except Pass as p:
                if str(p) != asst.GAP_REASON:
                    raise
            asst.tx_filters(meta, filters, codes, start, end)
            return {}
        if category not in asst.CATEGORY_COLS:
            raise Pass("assistance_category_" + category)
        asst.check_tx_window(meta, start, end)
        return asst.category_sums(db, meta, filters, codes, start, end, category)

    a_sums = _assistance_part(run, codes)
    if a_sums is None:
        return None
    totals: dict[Any, Decimal] = {k: Decimal(v) for k, v in a_sums.items()}
    if _contracts_wanted(codes, filters):
        _check_window({"time_period": periods} if periods else {})
        db, fts = _connections()
        cf = {k: v for k, v in filters.items() if k != "program_numbers"}
        if not cf.get("award_type_codes"):
            cf["award_type_codes"] = ["*ALL*"]
        else:
            cf["award_type_codes"] = [c for c in cf["award_type_codes"] if c not in asst.CODES]
        if category in ("psc", "naics"):
            rows = _category_rows(db, fts, category, cf, words, periods, limit + 1, (page - 1) * limit)
            return _category_answer(category, rows, limit, page, False)
        for r in _category_rows(db, fts, category, cf, words, periods, None, 0):
            totals[r[0]] = totals.get(r[0], Decimal(0)) + Decimal(str(r[1] or 0))
    elif category in ("psc", "naics"):
        return _category_answer(category, [], limit, page, False)
    ordered = sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))
    rows = [(k, v, k) for k, v in ordered[(page - 1) * limit:(page - 1) * limit + limit + 1]]
    return _category_answer(category, rows, limit, page, False)


def _category_answer(category: str, rows: list[tuple], limit: int, page: int, note: bool) -> dict[str, Any]:
    has_next = len(rows) > limit
    out = []
    for r in rows[:limit]:
        amt = _money(r[1])
        if category == "naics":
            # Live names NAICS rows from its NAICS table (not the filed description) and adds that row's
            # year_retired. A code the reference lacks: live's value is unknown, so pass.
            ref = _naics_names()
            if not ref:
                raise Pass("no_naics_reference")
            if str(r[0]) not in ref:
                raise Pass("category_naics_unknown_code")
            name, retired = ref[str(r[0])]
            out.append({"id": None, "code": r[0], "name": name, "year_retired": retired, "amount": amt,
                        "total_outlays": None})
        elif CATEGORY_KEYS[category]:
            name = r[2]
            if category == "psc":
                name = _psc_names().get(str(r[0]))
                if name is None:
                    raise Pass("category_psc_unknown_code")
            elif category == "state_territory" and name:
                name = name.title()  # live: "District Of Columbia"; FPDS files it in capitals
            out.append({"id": None, "code": r[0], "name": name, "amount": amt, "total_outlays": None})
        elif category in SUBAGENCY_PREFIX:
            out.append(_subagency_row(r, amt))
        elif category == "recipient":
            name, uei, duns, has_parent = r[2], r[3], r[4], r[5]
            out.append({"amount": amt, "recipient_id": _recipient_hash(uei, duns, bool(has_parent)), "name": name,
                        "code": duns, "uei": uei, "total_outlays": None})
        else:
            ref = SNAP.toptier.get(r[0] or "") or {}
            out.append({"id": ref.get("agency_id"), "code": ref.get("abbreviation"), "name": r[0],
                        "agency_slug": ref.get("agency_slug"), "amount": amt, "total_outlays": None})
    return {
        "category": category, "spending_level": "transactions", "limit": limit,
        "page_metadata": {"page": page, "next": page + 1 if has_next else None, "previous": page - 1 if page > 1 else None,
                          "hasNext": has_next, "hasPrevious": page > 1},
        "results": out, "messages": list(CATEGORY_MESSAGES) + ([CONTRACTS_ONLY_NOTE] if note else []),
    }


def last_updated(_params: dict[str, Any] | None) -> dict[str, Any]:
    m = SNAP.manifest or {}
    if not m.get("last_updated"):
        raise Pass("no_date")
    return {"last_updated": m["last_updated"]}


# ---------------------------------------------------------------------------
# awards/{generated id}: award detail (award_detail.py); _biz_categories also serves the recipient profile
# ---------------------------------------------------------------------------

_TRUE = ("t", "true", "y", "yes", "1")
_BIZ = [("nonprofit_organization", "Nonprofit Organization"), ("woman_owned_business", "Woman Owned Business"),
        ("women_owned_small_business", "Women Owned Small Business"), ("veteran_owned_business", "Veteran Owned Business"),
        ("service_disabled_veteran_owned_business", "Service Disabled Veteran Owned Business"),
        ("minority_owned_business", "Minority Owned Business"), ("c8a_program_participant", "8a Program Participant"),
        ("historically_underutilized_business_zone_hubzone_firm", "HUBZone Firm"),
        ("small_disadvantaged_business", "Small Disadvantaged Business"),
        ("foreign_owned", "Foreign Owned"), ("educational_institution", "Educational Institution"),
        ("us_government_entity", "Government")]


def _flag(v: Any) -> bool:
    return str(v or "").strip().lower() in _TRUE


def _biz_categories(a: dict[str, Any]) -> list[str]:
    out = {label for col, label in _BIZ if _flag(a.get(col))}
    size = (a.get("contracting_officers_determination_of_business_size") or "").upper()
    out.add("Small Business" if size.startswith("SMALL") else "Not Designated a Small Business")
    if _flag(a.get("for_profit_organization")) or _flag(a.get("nonprofit_organization")):
        out.add("Category Business")
    if (a.get("domestic_or_foreign_entity_code") or "") == "A":
        out.add("U.S.-Owned Business")
    return sorted(out)


# Every awards column award_detail.py reads (a cold read of all ~300 columns costs seconds on a slow disk).
AWARD_DETAIL_COLS = ad.COLS


def award_detail(award_id: str) -> dict[str, Any]:
    """GET /api/v2/awards/{id}/ (get_award_detail) for contracts and IDVs: exact or pass (award_detail.py). Needs the
    File C and subaward copies; INEXACT "award_detail" answers with unproven parts approximated or null."""
    return ad.answer(award_id, "award_detail" in INEXACT)


# ---------------------------------------------------------------------------
# File C (filec.py): /awards/funding/ and award detail's account sums
# ---------------------------------------------------------------------------

def _toptier_by_code() -> dict[str, str]:
    return {r.get("toptier_code"): name for name, r in SNAP.toptier.items() if r.get("toptier_code")}


def _filec_award(award_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The award as the copy holds it: toptier awarding and funding agency names (what /awards/funding/ shows, from
    the award) and the ids USAspending links File C rows by. Pass when the copy does not hold the award."""
    db, _ = _connections()
    if award_id.startswith("CONT_"):
        cols = ("awarding_agency_name", "funding_agency_name", "award_id_piid", "parent_award_id_piid")
        sel = ", ".join(cols)
        if _display(db, cols):
            got, _names = _display_by_rowid(db, sel, _rowids_by_key(db, [award_id]))
            row = got[0][1:] if got else None
        else:
            row = db.execute(f"SELECT {sel} FROM awards WHERE contract_award_unique_key = ?", [award_id]).fetchone()
        if not row:
            raise Pass("award_not_in_copy")
        return {"awarding": row[0], "funding": row[1], "piid": row[2], "parent_piid": row[3]}
    # Assistance: the award's displayed id (FAIN, or URI for aggregate records) finds it in the assistance copy.
    meta = asst.ready(db)
    A = meta["alias"]
    kind = "uri" if award_id.startswith("ASST_AGG_") else "fain"
    shown = {r[f"award_id_{kind}"] for r in rows if r.get(f"award_id_{kind}")} or {award_id[9:].rsplit("_", 1)[0]}
    for v in shown:
        rids = [r[0] for r in db.execute(f"SELECT award_rowid FROM {A}.aaw_id WHERE id_hash = md5_number_upper(?) "
                                         "AND award_display_id = ?", [v, v]).fetchall()]
        if not rids:
            continue
        got = db.execute(f"SELECT awarding_agency_name, funding_agency_name, award_id_fain, award_id_uri FROM {A}.aawards "
                         f"WHERE award_rowid IN ({','.join(str(int(x)) for x in rids)}) "
                         "AND assistance_award_unique_key = ?", [award_id]).fetchone()
        if got:
            return {"awarding": got[0], "funding": got[1], "fain": got[2], "uri": got[3]}
    raise Pass("award_not_in_copy")


def award_funding(body: dict[str, Any]) -> dict[str, Any]:
    """POST /api/v2/awards/funding/ (get_award_funding), from the File C copy: exact or pass (filec.py)."""
    return fc.funding(body, _filec_award, _toptier_by_code(), _slug)


# ---------------------------------------------------------------------------
# Subawards (subawards.py): /subawards/, /awards/count/subaward/{id}/ and award detail's subaward totals
# ---------------------------------------------------------------------------

SUB_AWARD_COLS = ("award_first_action_date", "award_has_base")


def _sub_award(award_id: str) -> dict[str, Any]:
    """The contracts copy's earliest action date of the award and whether that action is its base (modification 0):
    what tells an award with no subaward rows from one the bulk files leave out. Pass when the copy does not hold it
    or the award has pending FPDS deletes."""
    _rekeyed_award(award_id)
    db, _ = _connections()
    sel = ", ".join(SUB_AWARD_COLS)
    if _display(db, SUB_AWARD_COLS):
        got, _names = _display_by_rowid(db, sel, _rowids_by_key(db, [award_id]))
        row = got[0][1:] if got else None
    else:
        row = db.execute(f"SELECT {sel} FROM awards WHERE contract_award_unique_key = ?", [award_id]).fetchone()
    if not row:
        raise Pass("award_not_in_copy")
    return {"first_action_date": row[0], "has_base": bool(row[1])}


def subawards_search(body: dict[str, Any]) -> dict[str, Any]:
    """POST /api/v2/subawards/ (search_subawards) for one contract or IDV award: exact or pass (subawards.py)."""
    return sa.search(body, _sub_award)


def subaward_count(award_id: str) -> dict[str, Any]:
    """GET /api/v2/awards/count/subaward/{id}/ (get_award_subaward_count): exact or pass (subawards.py)."""
    return sa.count(award_id, _sub_award)


def _sub_files_rows(award_id: str) -> list[tuple]:
    """The files-based subaward copy's rows for a contract or IDV award (dumpdb.py checks the download's against
    them); Pass when that copy is off or cannot vouch for the award."""
    if not sa.enabled():
        raise Pass("subawards_off")
    return sa.award_rows(award_id, _sub_award)


# ---------------------------------------------------------------------------
# USAspending's database download (dumpdb.py): the eight tools above answered from USAspending's own tables when
# USASPENDING_DUMP_DB is set; the handlers above answer whatever it passes on.
# ---------------------------------------------------------------------------

def _dump_first(from_dump: Any, from_copy: Any) -> Any:
    def run(*args: Any) -> Any:
        if not dd.enabled():
            return from_copy(*args)
        try:
            return from_dump(*args)
        except Pass as first:
            try:
                return from_copy(*args)
            except Pass:
                raise first from None
    return run


def _dump_award_info(award_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The contracts (or assistance) copy's agencies for an award, when the copy holds it; for an award only the
    download knows, no check (an empty dict)."""
    try:
        return _filec_award(award_id, rows)
    except Pass:
        return {}


def dump_award_funding(body: dict[str, Any]) -> dict[str, Any]:
    return dd.funding(body, _dump_award_info, _slug)


def dump_subawards_search(body: dict[str, Any]) -> dict[str, Any]:
    return dd.subawards_search(body, _sub_files_rows)


def dump_subaward_count(award_id: str) -> dict[str, Any]:
    return dd.subaward_count(award_id, _sub_files_rows)


search_recipients_any = _dump_first(dd.search_recipients, lambda b: search_recipients(b))
autocomplete_recipient_any = _dump_first(dd.autocomplete_recipient, lambda b: autocomplete_recipient(b))
recipient_profile_any = _dump_first(dd.recipient_profile, lambda rid, p: recipient_profile(rid, p))
recipient_children_any = _dump_first(dd.recipient_children, lambda ident, p: recipient_children(ident, p))
award_funding_any = _dump_first(dump_award_funding, lambda b: award_funding(b))
subawards_search_any = _dump_first(dump_subawards_search, lambda b: subawards_search(b))
subaward_count_any = _dump_first(dump_subaward_count, lambda aid: subaward_count(aid))


# ---------------------------------------------------------------------------
# idvs/amounts/{generated id}: child and grandchild totals from the awards table (FPDS values)
# ---------------------------------------------------------------------------

AMOUNT_COLS = ("award_id_piid, awarding_sub_agency_code, parent_award_agency_id, award_or_idv_flag, "
               "contract_award_unique_key, award_has_base")
# Live's IDV amounts carry the children's and grandchildren's File C account obligations and outlays and their award
# outlays; the contract files hold none of them, and a null reads as "none reported" (2026-12-21 sweep:
# 47QSWA18D008Q child account obligations live $258.9M, outlays $182.6M; the copy said null). Until the copy fills
# them (from the File C copy), every IDV amounts answer passes; USASPENDING_COPY_INEXACT=idv_amounts answers with
# them null.
MAX_SUM_AWARDS = 3000  # child + grandchild awards whose transactions idv_amounts sums (about 1 ms each)
MAX_CHILD_IDVS = 5000


def _children(db: Any, piid: str, agency: str) -> list[tuple]:
    """An IDV's direct children: an indexed fetch on the parent PIID, then the agency check here."""
    rows = db.execute("SELECT " + AMOUNT_COLS + f" FROM {_kids_source(db, AMOUNT_COLS)} WHERE parent_award_id_piid = ?",
                      [piid]).fetchall()
    return [r for r in rows if r[2] == agency]


TX_SUM_COLS = ("contract_award_unique_key", "federal_action_obligation", "base_and_exercised_options_value",
               "base_and_all_options_value")


def _tx_sums(db: Any, keys: list[str]) -> dict[str, tuple[Any, Any, Any]]:
    """{award key: (obligated, base and exercised options, base and all options)}: sums over the award's
    transactions, which is how USAspending computes an award's totals. Read from the hot copy (sorted by award) when
    it holds the option values: one IN list for many awards, one equality each for a few."""
    out: dict[str, tuple[Any, Any, Any]] = {}
    # The base keeps no indexes (load.py drops them): a lookup on tx scans 99M rows; tx_by_award is sorted by award.
    src = "hot.tx_by_award" if _hot("tx_by_award") and set(TX_SUM_COLS) <= _hot_columns(db, "tx_by_award") else "tx"
    keys = list(dict.fromkeys(keys))
    if src != "tx" and len(keys) > 8:
        # Measured 2026-12-19 on 99M rows: one IN list ~2.5 s for 60 to 3,000 awards; 0.2-0.4 s per scattered key.
        for k, n, ob, ex, al in db.execute(
                "SELECT contract_award_unique_key, count(*), sum(federal_action_obligation), "
                "sum(base_and_exercised_options_value), sum(base_and_all_options_value) FROM hot.tx_by_award "
                f"WHERE contract_award_unique_key IN ({','.join('?' * len(keys))}) GROUP BY 1", keys).fetchall():
            if n:
                out[k] = (ob, ex, al)
        return out
    for k in keys:
        row = db.execute("SELECT count(*), sum(federal_action_obligation), sum(base_and_exercised_options_value), "
                         f"sum(base_and_all_options_value) FROM {src} WHERE contract_award_unique_key = ?", [k]).fetchone()
        if row and row[0]:
            out[k] = (row[1], row[2], row[3])
    return out


def _sums(db: Any, rows: list[tuple]) -> tuple[int, float, float, float]:
    from decimal import Decimal
    zero = Decimal(0)
    got = _tx_sums(db, [r[4] for r in rows])
    vals = [got.get(r[4], (None, None, None)) for r in rows]
    return (len(rows), float(sum((v[0] or zero for v in vals), zero)), float(sum((v[1] or zero for v in vals), zero)),
            float(sum((v[2] or zero for v in vals), zero)))


def idv_amounts(award_id: str) -> dict[str, Any]:
    m = _IDV_KEY.match(award_id) if isinstance(award_id, str) else None
    if not m:
        raise Pass("idv_id_form")
    if not (SNAP.manifest or {}).get("complete"):
        raise Pass("needs_all_years")
    if "idv_amounts" not in INEXACT:
        raise Pass("idv_amounts_file_c")
    piid, agency = m.group(1), m.group(2)
    db, _ = _connections()
    if not _key_exists(db, award_id):
        raise Pass("idv_not_in_copy")
    if _idv_short(db, award_id):
        raise Pass("idv_history_before_copy")
    kids = _children(db, piid, agency)
    child_idvs = [r for r in kids if r[3] == "IDV"]
    child_awards = [r for r in kids if r[3] == "AWARD"]
    # Grandchildren: every award under a child IDV, at any depth (USAspending's rollup less the direct children).
    grand: list[tuple] = []
    idvs = list(child_idvs)  # every IDV under it, at any depth
    seen = {(piid, agency)}
    queue = [(r[0], (r[4] or "")[-4:]) for r in child_idvs]  # the agency in its key, not its current code (see idv_children)
    while queue:
        key = queue.pop()
        if key in seen or key[0] is None:
            continue
        seen.add(key)
        if len(seen) > MAX_CHILD_IDVS:
            raise Pass("idv_too_many_children")
        for r in _children(db, *key):
            if r[3] == "IDV":
                queue.append((r[0], (r[4] or "")[-4:]))
                idvs.append(r)
            else:
                grand.append(r)
    if any(_short_award(r[5], r[4]) for r in idvs):
        raise Pass("idv_history_before_copy")  # its awards miss the orders placed before the copy (_idv_short)
    if len(child_awards) + len(grand) > MAX_SUM_AWARDS:
        raise Pass("idv_too_many_awards_to_sum")
    _rekeyed_award(award_id, *(r[4] for r in child_awards + grand))
    if any(_short_award(r[5], r[4]) for r in child_awards + grand):
        raise Pass("award_history_before_copy")  # its transactions sum short (INCOMPLETE_SQL)
    return _idv_amounts_out(award_id, len(child_idvs), _sums(db, child_awards), _sums(db, grand))


def _idv_amounts_out(award_id: str, n_child_idvs: int, child: tuple, grand: tuple) -> dict[str, Any]:
    cn, cobl, ccur, cpot = child
    gn, gobl, gcur, gpot = grand
    # File C (account) obligations and outlays are not in the contract files: null.
    return {
        "award_id": None, "generated_unique_award_id": award_id,
        "child_idv_count": n_child_idvs, "child_award_count": cn,
        "child_award_total_obligation": round(cobl, 2), "child_award_total_outlay": None,
        "child_award_base_and_all_options_value": round(cpot, 2),
        "child_award_base_exercised_options_val": round(ccur, 2),
        "child_total_account_outlay": None, "child_total_account_obligation": None,
        "child_account_outlays_by_defc": [], "child_account_obligations_by_defc": [],
        "grandchild_award_count": gn, "grandchild_award_total_obligation": round(gobl, 2),
        "grandchild_award_total_outlay": None,
        "grandchild_award_base_and_all_options_value": round(gpot, 2),
        "grandchild_award_base_exercised_options_val": round(gcur, 2),
        "grandchild_total_account_outlay": None, "grandchild_total_account_obligation": None,
        "grandchild_account_outlays_by_defc": [], "grandchild_account_obligations_by_defc": [],
    }


# ---------------------------------------------------------------------------
# Warm lists: built once per copy (and data date) in the background, then answered from memory.
#   recipients  trailing-12-month contract obligations per recipient (P / C / R rows, like /recipient/)
# A precomputed table in copy.duckdb (built by load.py) would make the first build unnecessary.
# ---------------------------------------------------------------------------

_WARM_LOCK = threading.Lock()
_WARM: dict[str, Any] = {"key": None, "state": "idle", "seconds": None, "error": None, "data": {}}
# Each served as soon as it is built (autocompletes read the reference files instead). rekeyed: _rekeyed_compute.
WARM_NAMES = ("recipients", "rekeyed")
HOT_WARM_TABLES = {"recipients": "recipient_12m"}


def _warm_key() -> tuple[str, str] | None:
    m = SNAP.manifest
    return (m["base"], str(m.get("data_date"))) if m else None


def _warm_start() -> None:
    key = _warm_key()
    if key is None:
        return
    with _WARM_LOCK:
        if _WARM["key"] == key and _WARM["state"] in ("building", "ready"):
            return
        if _WARM["key"] != key:
            _WARM["data"] = {}
        _WARM.update(key=key, state="building", error=None)
    threading.Thread(target=_warm_build, args=(key,), name="copy-warm", daemon=True).start()


def _warm_put(key: tuple[str, str], name: str, value: Any) -> None:
    with _WARM_LOCK:
        if _WARM["key"] != key:
            _WARM.update(key=key, state="idle", data={}, error=None)
        _WARM["data"][name] = value


def _warm_get(name: str, fallback: Any = None) -> Any:
    """A warm list: from memory once built; else from the hot file's precomputed table (then kept in memory);
    else `fallback(db)` (a cheap query for just this request) while the background build runs; else Pass."""
    SNAP.refresh()
    key = _warm_key()
    with _WARM_LOCK:
        if key is not None and _WARM["key"] == key and name in _WARM["data"]:
            return _WARM["data"][name]
    if key is not None:
        db, _ = _connections()
        got = _warm_from_hot(db, name, key)
        if got is not None:
            _warm_put(key, name, got)
            _warm_start()
            return got
        _warm_start()
        if fallback is not None:
            return fallback(db)
    raise Pass("warming")


def _warm_from_hot(db: Any, name: str, key: tuple[str, str]) -> Any:
    """The list from the hot file (build_hot.py), or None when the file or its table is not there."""
    table = HOT_WARM_TABLES.get(name)
    if not table or not _hot(table):
        return None
    if name == "recipients":
        import datetime as _dt
        if "recipient_12m_end" not in _hot_columns(db, "meta"):
            return None
        end = db.execute("SELECT recipient_12m_end FROM hot.meta LIMIT 1").fetchone()[0]
        try:
            if end is None or abs((_dt.date.fromisoformat(key[1]) - end).days) > MAX_AGE_DAYS:
                return None  # a window for another data date
        except ValueError:
            return None
        return _recipient_finish(db.execute("SELECT recipient_uei, recipient_duns, recipient_name, recipient_parent_uei, "
                                            "recipient_parent_duns, recipient_parent_name, amount "
                                            "FROM hot.recipient_12m").fetchall())
    return None


def _recipient_window(data_date: str) -> tuple[Any, Any]:
    """(start, end): the trailing 12 months ending on the data date; action_date > start AND <= end."""
    import datetime as _dt
    end = _dt.date.fromisoformat(data_date)
    start = end.replace(year=end.year - 1) if not (end.month == 2 and end.day == 29) else end - _dt.timedelta(days=365)
    return start, end


# Per recipient (UEI, else DUNS, else name): latest identifiers and names, and the window's obligations.
# build_hot.py stores this same query's rows as hot.recipient_12m.
RECIPIENT_12M_SQL = """
    SELECT arg_max(recipient_uei, action_date), arg_max(recipient_duns, action_date),
           arg_max(recipient_name, action_date), arg_max(recipient_parent_uei, action_date),
           arg_max(recipient_parent_duns, action_date), arg_max(recipient_parent_name, action_date),
           sum(federal_action_obligation)
    FROM tx WHERE action_date > ? AND action_date <= ?
    GROUP BY coalesce('uei-' || recipient_uei, 'duns-' || recipient_duns, 'name-' || recipient_name)"""


def _recipient_rows(db: Any, data_date: str) -> list[tuple]:
    """(id, duns, uei, name, level, amount, NAME, UEI, DUNS) sorted by amount desc; last 12 months of contracts."""
    return _recipient_finish(db.execute(RECIPIENT_12M_SQL, list(_recipient_window(data_date))).fetchall())


def _recipient_finish(rows: list[tuple]) -> list[tuple]:
    out: list[tuple] = []
    parents: dict[str, list] = {}
    from decimal import Decimal
    for uei, duns, name, puei, pduns, pname, amt in rows:
        amt = Decimal(0) if amt is None else Decimal(str(amt))
        has_parent = bool(puei or pduns)
        rid = _recipient_hash(uei, duns, has_parent, name)
        out.append((rid, duns, uei, name, "C" if has_parent else "R", amt))
        if has_parent:
            p = parents.setdefault("uei-" + puei if puei else "duns-" + pduns, [puei, pduns, pname, Decimal(0)])
            p[3] += amt
            if not p[2] and pname:
                p[2] = pname
    for puei, pduns, pname, amt in parents.values():
        h = _recipient_hash(puei, pduns, True)
        out.append((h[:-2] + "-P" if h else None, pduns, puei, pname, "P", amt))
    out = [(rid, duns, uei, name, lvl, round(float(amt), 2), (name or "").upper(), uei or "", duns or "")
           for rid, duns, uei, name, lvl, amt in out]
    out.sort(key=lambda r: (-r[5], r[3] or ""))
    return out


def _warm_compute(db: Any, name: str, key: tuple[str, str]) -> Any:
    if name == "rekeyed":
        return _rekeyed_once(db, key)
    return _recipient_rows(db, key[1])


def _warm_build(key: tuple[str, str]) -> None:
    t = time.monotonic()
    try:
        db, _ = _connections()
        # One indexed lookup per index, so the first real calls find them loaded. A base without indexes (load.py
        # drops them) would scan every row instead: skip it.
        has_idx = db.execute("SELECT count(*) FROM duckdb_indexes() WHERE database_name = current_database()").fetchone()[0]
        for sql in () if not has_idx else ("SELECT count(*) FROM tx WHERE contract_award_unique_key = 'x'",
                    "SELECT count(*) FROM awards WHERE contract_award_unique_key = 'x'",
                    "SELECT count(*) FROM awards WHERE parent_award_id_piid = 'x'",
                    "SELECT count(*) FROM awards WHERE award_id_piid = 'x'",
                    "SELECT count(*) FROM awards WHERE award_rowid = -1"):
            db.execute(sql).fetchall()
        for name in WARM_NAMES:
            with _WARM_LOCK:
                if _WARM["key"] != key:
                    return
                if name in _WARM["data"]:
                    continue
            got = _warm_from_hot(db, name, key)
            _warm_put(key, name, got if got is not None else _warm_compute(db, name, key))
        if _hot("tx_kw") and _hot("tx_names"):
            _name_text(db, "hot.tx_names")  # keyword transaction search reads it on every call
        elif _hot("tx_by_award"):
            _tx_samples(db)  # keyword transaction search reads it on every call
            _name_text(db)
    except Exception as e:  # noqa: BLE001 - reported on /health; requests keep passing
        with _WARM_LOCK:
            if _WARM["key"] == key:
                _WARM.update(state="failed", error=type(e).__name__)
        return
    _prime()
    with _WARM_LOCK:
        if _WARM["key"] == key:
            _WARM.update(state="ready", seconds=round(time.monotonic() - t, 1))


# Questions run once after a restart, before the copy takes questions, so the first real ones don't pay for a cold
# start (2026-12-20: right after a restart, keyword award searches took 2-5 s and went live). Errors are ignored.
_PRIME_FY = [{"start_date": "2025-10-01", "end_date": "2026-09-30"}]
_PRIME_FIELDS = ["Award ID", "Recipient Name", "Award Amount", "Start Date", "End Date", "Awarding Agency",
                 "Awarding Sub Agency", "Description"]
_PRIME = [
    ("POST", "/api/v2/search/spending_by_award/", {"filters": {"award_type_codes": ["A", "B", "C", "D"],
     "keywords": ["services"], "time_period": _PRIME_FY}, "fields": _PRIME_FIELDS, "sort": "Award Amount",
     "order": "desc", "limit": 10, "page": 1, "subawards": False}),
    ("POST", "/api/v2/search/spending_by_award/", {"filters": {"award_type_codes": ["A", "B", "C", "D"],
     "naics_codes": ["541512"], "time_period": _PRIME_FY}, "fields": _PRIME_FIELDS, "sort": "Award Amount",
     "order": "desc", "limit": 10, "page": 1, "subawards": False}),
    ("POST", "/api/v2/search/spending_over_time/", {"group": "fiscal_year", "filters": {
     "award_type_codes": ["A", "B", "C", "D"], "naics_codes": ["541512"], "time_period": _PRIME_FY}}),
    ("POST", "/api/v2/search/spending_by_category/naics/", {"filters": {"award_type_codes": ["A", "B", "C", "D"],
     "time_period": _PRIME_FY}, "limit": 10, "page": 1}),
]


def _prime() -> None:
    for method, path, body in _PRIME:
        try:
            _answer_sync(method, path, None, body)
        except Exception:  # noqa: BLE001 - priming is best effort
            pass


def _warming() -> bool:
    """True while the start-up warm build runs: questions go live at once instead of waiting on a cold copy."""
    if not WARM_AT_START:
        return False
    with _WARM_LOCK:
        return _WARM["state"] == "building"


# ---------------------------------------------------------------------------
# recipient/ (search_recipients) and autocompletes
# ---------------------------------------------------------------------------

def _page_meta(page: int, limit: int, total: int) -> dict[str, Any]:
    has_next = page * limit < total
    return {"page": page, "total": total, "limit": limit, "next": page + 1 if has_next else None,
            "previous": page - 1 if page > 1 else None, "hasNext": has_next, "hasPrevious": page > 1}


RECIPIENT_PASS = "recipient_names_from_sam"


def search_recipients(body: dict[str, Any]) -> dict[str, Any]:
    """Live reads rpt.recipient_profile (restock_recipient_profile.sql): one row per recipient hash and level from
    rpt.recipient_lookup, whose names are SAM's legal business names (upper-cased) before transaction names; C / R
    levels and P rows follow the transaction's parent UEI only; amount ties have no tie-breaker. The copy has no
    SAM names: it passes (INEXACT "recipients" answers from transaction names)."""
    if "recipients" not in INEXACT:
        raise Pass(RECIPIENT_PASS)
    if set(body) - {"keyword", "award_type", "sort", "order", "limit", "page"}:
        raise Pass("body_keys")
    if (body.get("award_type") or "all") != "contracts":
        raise Pass("recipient_award_type")
    sort = body.get("sort") or "amount"
    if sort not in ("amount", "name", "duns", "uei"):
        raise Pass("recipient_sort")
    desc = body.get("order", "desc") != "asc"
    limit = int(body.get("limit") or 50)
    page = int(body.get("page") or 1)
    rows = _warm_get("recipients")
    kw = str(body.get("keyword") or "").strip().upper()
    if kw:
        rows = [r for r in rows if kw in r[6] or r[7] == kw or r[8] == kw]
    if sort == "amount":
        if not desc:
            rows = rows[::-1]
    else:
        i = {"name": 3, "duns": 1, "uei": 2}[sort]
        present = sorted((r for r in rows if r[i]), key=lambda r: r[i], reverse=desc)
        rows = present + [r for r in rows if not r[i]]
    part = rows[(page - 1) * limit:page * limit]
    return {"page_metadata": _page_meta(page, limit, len(rows)),
            "results": [{"id": r[0], "duns": r[1], "uei": r[2], "name": r[3], "recipient_level": r[4],
                         "amount": r[5]} for r in part]}


RECIPIENT_AC_MESSAGES = ["The response value of 'recipient_level' is deprecated to avoid to confusion when returning "
                         "only a single Recipient in the response. The request value of 'recipient_levels' will "
                         "continue to limit the response."]
AGENCY_AC_MESSAGES = ["This endpoint is DEPRECATED. Please refer to the api contracts."]


def _ac_args(body: dict[str, Any]) -> tuple[str, int]:
    if set(body) - {"search_text", "limit"}:
        raise Pass("body_keys")
    text = str(body.get("search_text") or "").strip()
    if not text:
        raise Pass("search_text")
    return text, max(1, min(int(body.get("limit") or 10), 500))


_UEI_OR_DUNS = re.compile(r"^(?:[0-9A-Z]{12}|[0-9]{9})$")
AC_RECIPIENT_SCAN = 20000  # award ids read from the keyword index per query; an even sample when there are more


def _ac_recipient_query(tokens: list[str]) -> str:
    """FTS5 query over recipient names that matches what live's recipient autocomplete matches: the text as a phrase
    whose last word may be partial (anywhere in the name), or every word, whole, in any order."""
    phrase = '"' + " ".join(tokens) + '"*'
    if len(tokens) == 1:
        return "recipient_name : " + phrase
    every = " AND ".join('"' + t + '"' for t in tokens)
    return f"recipient_name : ({phrase} OR ({every}))"


def _ac_name_matches(name: str, tokens: list[str]) -> bool:
    """The same rule as _ac_recipient_query, on one name (a recipient's latest name may differ from the matched one)."""
    have = re.findall(r"[0-9a-z]+", name.lower())
    want = [t.lower() for t in tokens]
    if all(w in have for w in want):  # every word, whole, in any order
        return True
    n = len(want)
    return any(have[i:i + n - 1] == want[:-1] and have[i + n - 1].startswith(want[-1])
               for i in range(len(have) - n + 1))


def autocomplete_recipient(body: dict[str, Any]) -> dict[str, Any]:
    """Recipient names, matched and ranked the way live's recipient autocomplete does (USAspending's recipient
    index: a phrase whose last word may be partial, or all words in any order; names with more recipients first,
    then by name). The copy holds contract recipients only, so it answers only when it finds a full page of names:
    with fewer, live may hold more (grant, loan and other assistance recipients) and the call passes through."""
    if "recipients" not in INEXACT:
        raise Pass(RECIPIENT_PASS)  # live's recipient index holds recipient_profile rows (SAM names, one per level)
    text, limit = _ac_args(body)
    up = text.upper()
    if _UEI_OR_DUNS.match(up):
        raise Pass("recipient_id_text")  # live also matches UEI / DUNS values; not in this index
    tokens = re.findall(r"[0-9A-Za-z]+", text)
    if not tokens:
        raise Pass("search_text")
    db, fts = _connections()
    ids = [r[0] for r in fts.execute("SELECT rowid FROM award_text WHERE award_text MATCH ? LIMIT ?",
                                     (_ac_recipient_query(tokens), AC_RECIPIENT_SCAN * 5))]
    if not ids:
        raise Pass("recipient_not_in_copy")
    sample = ids[::max(1, len(ids) // AC_RECIPIENT_SCAN)][:AC_RECIPIENT_SCAN]
    cols = {"recipient_name", "recipient_uei", "recipient_duns", "action_date"}
    # Live counts recipient records per name (one per UEI / DUNS): each recipient's latest name, counted once.
    rows = db.execute(
        f"SELECT name, count(*) AS n FROM (SELECT coalesce(recipient_uei, recipient_duns, recipient_name) AS rid, "
        f"arg_max(recipient_name, action_date) AS name FROM {_awards_by_rowid(db, cols)} "
        "WHERE award_rowid IN (SELECT unnest(?::BIGINT[])) AND recipient_name IS NOT NULL GROUP BY 1) "
        "GROUP BY 1 ORDER BY n DESC, name", [sample]).fetchall()
    names = [r[0] for r in rows if _ac_name_matches(r[0], tokens)][:limit]
    if len(names) < limit:
        raise Pass("recipient_page_not_full")
    return {"count": len(names),
            "results": [{"recipient_name": n, "recipient_level": None, "uei": None, "duns": None} for n in names],
            "messages": list(RECIPIENT_AC_MESSAGES)}


# Recipient profile (/recipient/{id}/) and children (/recipient/children/{uei or duns}/). Live answers both from
# rpt.recipient_lookup (SAM legal names, SAM parents, SAM addresses and business types, alternate names) and its
# transaction index (amounts and counts for all award types, by recipient hash and level). The copy has the
# transactions' own names, parents and addresses only, so both pass; USASPENDING_COPY_INEXACT=recipients answers
# them from the contract transactions, for side-by-side checks with compare_live.py only.

_RECIPIENT_ID = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-([PCR])$")
_FY = re.compile(r"^(20[0-9]{2})$")
RECIPIENT_YEAR_START = "2007-10-01"  # live's "all" starts at FY2008; the copy's full files start at FY2007


def _recipient_year(params: Any, data_date: str) -> tuple[Any, Any]:
    """(start exclusive or None, end inclusive) for live's year parameter: latest (trailing 12 months, the
    default), all, or a fiscal year."""
    import datetime as _dt
    params = params or {}
    if set(params) - {"year"}:
        raise Pass("params")
    year = str(params.get("year") or "latest").strip().lower()
    if year == "latest":
        return _recipient_window(data_date)
    if year == "all":
        return _dt.date.fromisoformat(RECIPIENT_YEAR_START) - _dt.timedelta(days=1), _dt.date.fromisoformat(data_date)
    m = _FY.match(year)
    if not m:
        raise Pass("recipient_year")
    fy = int(m.group(1))
    return _dt.date(fy - 1, 9, 30), _dt.date(fy, 9, 30)


def _find_recipient(rid: str) -> tuple:
    """(id, duns, uei, name, level, ...) from the 12-month recipient list; a recipient with no contract action in
    the last 12 months is not in it (passes)."""
    for r in _warm_get("recipients"):
        if r[0] == rid:
            return r
    raise Pass("recipient_not_recent")


def recipient_profile(rid: str, params: Any) -> dict[str, Any]:
    if "recipients" not in INEXACT:
        raise Pass(RECIPIENT_PASS)
    m = _RECIPIENT_ID.match(rid)
    if not m:
        raise Pass("recipient_id")
    start, end = _recipient_year(params, str(SNAP.manifest.get("data_date")))
    row = _find_recipient(rid)
    _, duns, uei, name, level = row[:5]
    db, _ = _connections()
    if level == "P":
        who, arg = ("recipient_parent_uei = ?", uei) if uei else ("recipient_parent_duns = ?", duns)
    else:
        who, arg = ("recipient_uei = ?", uei) if uei else ("recipient_duns = ?", duns)
    amount, count = db.execute(f"SELECT coalesce(sum(federal_action_obligation), 0), count(*) FROM tx WHERE {who} "
                               "AND action_date > ? AND action_date <= ?", [arg, start, end]).fetchone()
    have = {r[0] for r in db.execute("SELECT column_name FROM (DESCRIBE tx)").fetchall()}
    cols = [c for c in AWARD_DETAIL_COLS if c in have]
    latest = _rows(db, f"SELECT {', '.join(cols)} FROM tx WHERE {who} ORDER BY action_date DESC LIMIT 1", [arg])
    a = latest[0] if latest else {c: None for c in cols}
    names = [r[0] for r in db.execute(f"SELECT DISTINCT recipient_name FROM tx WHERE {who} AND recipient_name IS NOT "
                                      "NULL ORDER BY 1", [arg]).fetchall()]
    parents = []
    pid = pname = pduns = puei = None
    if level == "C":
        puei, pduns = a.get("recipient_parent_uei"), a.get("recipient_parent_duns")
        pname = a.get("recipient_parent_name")
        h = _recipient_hash(puei, pduns, True)
        pid = h[:-2] + "-P" if h else None
        parents = [{"parent_id": pid, "parent_duns": pduns, "parent_uei": puei, "parent_name": pname}]
    elif level == "P":
        parents = [{"parent_id": rid, "parent_duns": duns, "parent_uei": uei, "parent_name": name}]
    zipc = (a.get("recipient_zip_4_code") or "").strip()
    cd = a.get("prime_award_transaction_recipient_cd_current")
    location = {"address_line1": a.get("recipient_address_line_1"), "address_line2": a.get("recipient_address_line_2"),
                "address_line3": None, "foreign_province": None, "city_name": a.get("recipient_city_name"),
                "county_name": a.get("recipient_county_name"), "state_code": a.get("recipient_state_code"),
                "zip": zipc[:5] or None, "zip4": zipc[5:9] or None, "country_name": a.get("recipient_country_name"),
                "country_code": a.get("recipient_country_code"),
                "congressional_code": cd.split("-")[-1] if cd else None}
    return {"name": name, "alternate_names": [n for n in names if n != name], "duns": duns, "uei": uei,
            "recipient_id": rid, "recipient_level": level, "parent_id": pid, "parent_name": pname,
            "parent_duns": pduns, "parent_uei": puei, "parents": parents,
            "business_types": _biz_categories(a) if latest else [], "location": location,
            "total_transaction_amount": round(float(amount), 2), "total_transactions": int(count),
            "total_face_value_loan_amount": 0, "total_face_value_loan_transactions": 0}


def recipient_children(ident: str, params: Any) -> list[dict[str, Any]]:
    """Live answers a JSON list: one row per child recipient (-C) of the parent UEI / DUNS, with the year's amount
    and the child's state."""
    if "recipients" not in INEXACT:
        raise Pass(RECIPIENT_PASS)
    if not _UEI_OR_DUNS.match(ident):
        raise Pass("recipient_children_id")
    start, end = _recipient_year(params, str(SNAP.manifest.get("data_date")))
    col = "recipient_parent_duns" if ident.isdigit() and len(ident) == 9 else "recipient_parent_uei"
    db, _ = _connections()
    rows = db.execute(
        "SELECT arg_max(recipient_uei, action_date), arg_max(recipient_duns, action_date), "
        "arg_max(recipient_name, action_date), sum(federal_action_obligation), arg_max(recipient_state_code, "
        f"action_date), count(*) FROM tx WHERE {col} = ? AND action_date > ? AND action_date <= ? "
        "GROUP BY coalesce('uei-' || recipient_uei, 'duns-' || recipient_duns, 'name-' || recipient_name) "
        "ORDER BY 6 DESC, 3", [ident, start, end]).fetchall()
    if not rows:
        raise Pass("recipient_children_none")  # live may know children from SAM that had no contract here
    return [{"recipient_id": _recipient_hash(u, d, True, n), "name": n, "duns": d, "uei": u,
             "amount": round(float(amt or 0), 2), "state_province": st} for u, d, n, amt, st, _c in rows]


# ---------------------------------------------------------------------------
# Reference autocompletes and the top-tier agency list: from the reference snapshots (ref_snapshot.py), never from
# the copy's own distinct values (those lack USAspending's numeric ids, retired years and codes no award uses).
# usaspending-api references/v2/views/autocomplete.py: icontains is Postgres UPPER(x) LIKE UPPER('%text%').
# ---------------------------------------------------------------------------

_ASCII_UP = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def _icontains(up: str, value: Any) -> bool:
    """Postgres `value ILIKE '%text%'` for an ASCII search text (upper-cased in `up`). Python and Postgres upper-case
    some non-ASCII letters differently (German sharp s becomes SS in Python only): a value where that changes the
    outcome passes."""
    if value is None:
        return False
    value = str(value)
    hit = up in value.translate(_ASCII_UP)
    if not value.isascii() and hit != (up in value.upper()):
        raise Pass("non_ascii_value")
    return hit


def _ac_text(body: dict[str, Any]) -> tuple[str, int]:
    """(search text, limit) as live validates them (AutocompleteRequest: text stripped, 1 <= limit <= 500); anything
    live would reject, and non-ASCII text, passes (live answers its own error)."""
    if set(body) - {"search_text", "limit"}:
        raise Pass("body_keys")
    text = body.get("search_text")
    if not isinstance(text, str) or not text.strip():
        raise Pass("search_text")
    limit = body.get("limit", 10)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise Pass("limit")
    text = text.strip()
    if not text.isascii():
        raise Pass("non_ascii_text")
    return text, limit


def _psc_codes() -> dict[str, str] | None:
    """The four-character rows of USAspending's PSC table, from psc.json (the PSC filter tree): every 4-character
    node, plus research and development codes ending in 0, which the tree shows under their first three characters
    (psc_filter_tree.py tier_2_search: id = code[:3]). The tree hides 1- and 3-character rows, so this is not the
    whole table: only exact 4-character lookups use it (the whole table is psc.json "table", _psc_table)."""
    if "psc4" not in _ref_tables:
        rows = SNAP.ref.get("psc")
        out: dict[str, str] = {}
        for r in rows or ():
            code, desc = str(r.get("code") or ""), r.get("description")
            if not (code.isascii() and code.isalnum() and code == code.upper()) or desc is None:
                continue
            if len(code) == 4:
                out[code] = desc
            elif len(code) == 3 and code[0] == "A":
                out.setdefault(code + "0", desc)
        _ref_tables["psc4"] = out or None
    return _ref_tables["psc4"]


PSC_MAX_HOURS = float(os.environ.get("USASPENDING_COPY_PSC_MAX_HOURS", "192"))


def _psc_table() -> dict[str, Any] | None:
    """psc.json "table" (ref_snapshot.py snap_psc): every row of live's PSC table it found, in live's table order as
    far as its answers prove it, with the group counts that say whether it is complete and live's own answers to
    the sweep's texts. None when the file predates it; Pass when it is unverified or last checked over
    USASPENDING_COPY_PSC_MAX_HOURS (192) ago (the weekly refresh failed)."""
    import datetime as _dt
    t = (SNAP.ref_meta.get("psc") or {}).get("table")
    if t is None:
        return None
    if not isinstance(t, dict) or not isinstance(t.get("rows"), list):
        raise Pass("psc_table_format")
    if t.get("consistent") is not True or t.get("verified") is not True:
        raise Pass("psc_table_unverified")
    try:
        checked = _dt.datetime.fromisoformat(str(t.get("checked_at")))
    except ValueError:
        raise Pass("psc_table_format") from None
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=_dt.timezone.utc)
    age = (_dt.datetime.now(_dt.timezone.utc) - checked).total_seconds() / 3600
    if not 0 <= age <= PSC_MAX_HOURS:
        raise Pass("psc_table_old")
    return t


def autocomplete_psc(body: dict[str, Any]) -> dict[str, Any]:
    """Live (references/v2/views/autocomplete.py): a 4-character text that is a PSC code returns that code alone;
    anything else matches descriptions (icontains) over the whole table, 1- and 3-character rows included, with no
    ORDER BY (table order), cut at the limit. A code in the filter tree answers from it; everything else answers
    from psc.json "table" by ref_answers.psc_answer (exact or pass); without that table description searches pass."""
    text, limit = _ac_text(body)
    codes = _psc_codes()
    up = text.upper()
    if codes is not None and len(text) == 4 and up in codes:
        return {"results": [{"product_or_service_code": up, "psc_description": codes[up]}]}
    table = _psc_table()
    if table is None:
        raise Pass("no_psc_reference" if codes is None else "psc_description_search")
    return ra.psc_answer(table, text, limit)


def _naics6() -> list[tuple[str, Any, Any]] | None:
    """Six-digit NAICS rows (code, description, year_retired) from naics.json, in code order."""
    if "naics6" not in _ref_tables:
        rows = {(str(r.get("code")), r.get("description"), r.get("year_retired")) for r in SNAP.ref.get("naics") or ()
                if len(str(r.get("code") or "")) == 6 and str(r.get("code")).isdigit()}
        _ref_tables["naics6"] = sorted(rows) or None
    return _ref_tables["naics6"]


def autocomplete_naics(body: dict[str, Any]) -> dict[str, Any]:
    """Live: digits match inside six-digit codes, other text inside descriptions (never both). The query has no
    ORDER BY, so live's row order is not defined (its answers have come back in code order, retired codes in place:
    servers/usaspending-gov-mcp/tests/fixtures/naics_current_retired_1021.json) and, when more rows match than the
    limit, neither is which rows it keeps. The copy answers only when every match fits within the limit (the set of
    rows is then fixed), in code order; otherwise it passes (naics_cut). compare_live.py compares the rows as a set."""
    text, limit = _ac_text(body)
    rows = _naics6()
    if rows is None:
        raise Pass("no_naics_reference")
    up = text.upper()
    if text.isnumeric():
        hits = [r for r in rows if text in r[0]]
    else:
        hits = [r for r in rows if _icontains(up, r[1])]
    if len(hits) > limit:
        raise Pass("naics_cut")
    return {"results": [{"naics": c, "naics_description": d, "year_retired": y} for c, d, y in hits[:limit]]}


def _collation_safe(a: str, b: str) -> bool:
    """True when every usual Postgres collation orders these two different upper-cased names the same way as a
    byte comparison: their first difference is between two ASCII letters or digits (C and glibc / ICU agree there,
    whether punctuation and spaces are ignored or not), or the shorter is a prefix and the longer adds a letter or
    digit. A first difference at a space or punctuation mark is not safe (glibc may skip it)."""
    if not (a.isascii() and b.isascii()):
        return False
    n = min(len(a), len(b))
    i = next((k for k in range(n) if a[k] != b[k]), n)
    if i == n:
        return any(c.isalnum() for c in (a[n:] or b[n:]))
    return a[i].isalnum() and b[i].isalnum()


def _agency_order(r: dict[str, Any]) -> tuple:
    """Live's ORDER BY: fema_sort, -toptier_flag, UPPER(toptier_name), UPPER(subtier_name)."""
    fema = (1 if r.get("subtier_abbreviation") == "FEMA" else 2) if r.get("toptier_abbreviation") == "FEMA" else 0
    return (fema, not r.get("toptier_flag"), str(r.get("toptier_name") or "").upper(),
            str(r.get("subtier_name") or "").upper())


def _autocomplete_agency(body: dict[str, Any], kind: str) -> dict[str, Any]:
    """Live (AgencyAutocompleteMatview): sub-agency name or abbreviation containing the text, among agencies cited as
    `kind` (has_awarding_data / has_funding_data); FEMA's rows after the others, then top tiers first, then by
    upper-cased top-tier and sub-tier names. From agencies.json only when its sweep found every agency of the view
    (complete: true); names whose order could depend on the database collation pass."""
    text, limit = _ac_text(body)
    meta = SNAP.ref_meta.get("agencies") or {}
    if meta.get("complete") is not True or kind not in (meta.get("complete_kinds") or ()):
        raise Pass("no_agency_reference")
    up = text.upper()
    hits = [r for r in SNAP.ref.get("agencies") or () if kind in (r.get("seen_as") or ())
            and (_icontains(up, r.get("subtier_name")) or _icontains(up, r.get("subtier_abbreviation")))]
    hits.sort(key=_agency_order)
    for x, y in zip(hits, hits[1:]):
        kx, ky = _agency_order(x), _agency_order(y)
        diff = next((i for i in range(4) if kx[i] != ky[i]), None)
        if diff is None or (diff >= 2 and not _collation_safe(kx[diff], ky[diff])):
            raise Pass("agency_name_order")
    return {"results": [{"id": r.get("id"), "toptier_flag": bool(r.get("toptier_flag")),
                         "toptier_agency": {"toptier_code": r.get("toptier_code"),
                                            "abbreviation": r.get("toptier_abbreviation"),
                                            "name": r.get("toptier_name")},
                         "subtier_agency": {"abbreviation": r.get("subtier_abbreviation"),
                                            "name": r.get("subtier_name")}} for r in hits[:limit]],
            "messages": list(AGENCY_AC_MESSAGES)}


TOPTIER_MAX_HOURS = float(os.environ.get("USASPENDING_COPY_TOPTIER_MAX_HOURS", "24"))


def toptier_agencies(params: dict[str, Any] | None) -> dict[str, Any]:
    """GET /api/v2/references/toptier_agencies/ (list_toptier_agencies). Its budget figures come from agency
    submissions (File A / GTAS), which no award file carries: the copy returns live's own answer as ref_snapshot.py
    stored it, only while that is under TOPTIER_MAX_HOURS old; live changes it when a submission window is
    revealed."""
    import datetime as _dt
    params = params or {}
    if set(params) - {"sort", "order"} or params.get("sort", "agency_name") != "agency_name" \
            or params.get("order", "asc") != "asc":
        raise Pass("toptier_params")
    snap = SNAP.toptier_api
    if not isinstance(snap, dict) or not isinstance(snap.get("response"), dict):
        raise Pass("no_toptier_snapshot")
    try:
        fetched = _dt.datetime.fromisoformat(str(snap.get("fetched_at")))
    except ValueError:
        raise Pass("no_toptier_snapshot") from None
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=_dt.timezone.utc)
    age = (_dt.datetime.now(_dt.timezone.utc) - fetched).total_seconds() / 3600
    if not 0 <= age <= TOPTIER_MAX_HOURS:
        raise Pass("toptier_snapshot_old")
    return snap["response"]


CFDA_MAX_HOURS = float(os.environ.get("USASPENDING_COPY_CFDA_MAX_HOURS", "30"))
GLOSSARY_MAX_HOURS = float(os.environ.get("USASPENDING_COPY_GLOSSARY_MAX_HOURS", "192"))


def _answers_ref(kind: str, max_hours: float) -> dict[str, Any]:
    """ref/<kind>.json when ref_snapshot.py found it complete, consistent and verified, and last checked it
    (checked_at) under max_hours ago."""
    import datetime as _dt
    snap = ra.usable(SNAP.answers_ref.get(kind), kind)
    try:
        checked = _dt.datetime.fromisoformat(str(snap.get("checked_at")))
    except ValueError:
        raise Pass(f"no_{kind}_snapshot") from None
    if checked.tzinfo is None:
        checked = checked.replace(tzinfo=_dt.timezone.utc)
    age = (_dt.datetime.now(_dt.timezone.utc) - checked).total_seconds() / 3600
    if not 0 <= age <= max_hours:
        raise Pass(f"{kind}_snapshot_old")
    return snap


def autocomplete_cfda(body: dict[str, Any]) -> dict[str, Any]:
    """POST /api/v2/autocomplete/cfda/: live's own CFDA rows (ref_snapshot.py --only cfda), matched with live's rule
    (ref_answers.cfda_answer: program number for digit-and-dot text, else title or popular name); an order the
    snapshot cannot prove passes."""
    text, limit = _ac_text(body)
    return ra.cfda_answer(_answers_ref("cfda", CFDA_MAX_HOURS), text, limit)


def autocomplete_glossary(body: dict[str, Any]) -> dict[str, Any]:
    """POST /api/v2/autocomplete/glossary/: live's glossary rows (ref_snapshot.py --only glossary), term containing
    the text, in live's table order (ref_answers.glossary_answer)."""
    text, limit = _ac_text(body)
    return ra.glossary_answer(_answers_ref("glossary", GLOSSARY_MAX_HOURS), text, limit)


ROUTES = {
    ("POST", "/api/v2/search/spending_by_award/"): spending_by_award,
    ("POST", "/api/v2/search/spending_by_award_count/"): spending_by_award_count,
    ("POST", "/api/v2/transactions/"): transactions,
    ("POST", "/api/v2/idvs/awards/"): idv_awards,
    ("POST", "/api/v2/idvs/activity/"): idv_activity,
    ("POST", "/api/v2/search/spending_by_transaction/"): spending_by_transaction,
    ("POST", "/api/v2/search/spending_over_time/"): spending_over_time,
    ("GET", "/api/v2/awards/last_updated/"): last_updated,
    ("POST", "/api/v2/recipient/"): lambda b: search_recipients_any(b),
    ("POST", "/api/v2/autocomplete/recipient/"): lambda b: autocomplete_recipient_any(b),
    ("POST", "/api/v2/autocomplete/psc/"): autocomplete_psc,
    ("POST", "/api/v2/autocomplete/naics/"): autocomplete_naics,
    ("POST", "/api/v2/autocomplete/awarding_agency/"): lambda b: _autocomplete_agency(b, "awarding"),
    ("POST", "/api/v2/autocomplete/funding_agency/"): lambda b: _autocomplete_agency(b, "funding"),
    ("POST", "/api/v2/autocomplete/cfda/"): autocomplete_cfda,
    ("POST", "/api/v2/autocomplete/glossary/"): autocomplete_glossary,
    ("GET", "/api/v2/references/toptier_agencies/"): toptier_agencies,
    ("POST", "/api/v2/awards/funding/"): lambda b: award_funding_any(b),
    ("POST", "/api/v2/subawards/"): lambda b: subawards_search_any(b),
}
# Paths that carry an id: (method or None for any, regex, handler taking the id, stats pattern).
ID_ROUTES = (
    ("POST", re.compile(r"/api/v2/search/spending_by_category/([a-z_]+)/"),
     lambda cat: (lambda b: spending_by_category(b, cat)), "/api/v2/search/spending_by_category/{category}/"),
    ("GET", re.compile(r"/api/v2/awards/(CONT_(?:AWD|IDV)_[^/]+)/"),
     lambda aid: (lambda _p: award_detail(aid)), "/api/v2/awards/{id}/"),
    ("GET", re.compile(r"/api/v2/awards/count/subaward/([^/]+)/"),
     lambda aid: (lambda _p: subaward_count_any(aid)), "/api/v2/awards/count/subaward/{id}/"),
    (None, re.compile(r"/api/v2/idvs/amounts/([^/]+)/"),
     lambda aid: (lambda _p: idv_amounts(aid)), "/api/v2/idvs/amounts/{id}/"),
    ("GET", re.compile(r"/api/v2/recipient/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-[PCR])/"),
     lambda rid: (lambda p: recipient_profile_any(rid, p)), "/api/v2/recipient/{id}/"),
    ("GET", re.compile(r"/api/v2/recipient/children/([^/]+)/"),
     lambda ident: (lambda p: recipient_children_any(ident, p)), "/api/v2/recipient/children/{id}/"),
)
CATEGORIES = {"awarding_agency", "awarding_subagency", "funding_agency", "funding_subagency", "recipient",
              "recipient_duns", "cfda", "psc", "naics", "country", "county", "district", "state_territory",
              "federal_account", "defc"}


MAX_AGE_DAYS = int(os.environ.get("USASPENDING_COPY_MAX_AGE_DAYS", "3"))


def _stale(m: dict[str, Any]) -> bool:
    """True when the copy's data date is more than MAX_AGE_DAYS old (or unreadable)."""
    import datetime as _dt
    try:
        age = (_dt.date.today() - _dt.date.fromisoformat(str(m.get("data_date")))).days
    except ValueError:
        return True
    return age > MAX_AGE_DAYS


def _route(method: str, path: Any) -> Any:
    fn = ROUTES.get((method, path))
    if fn is None and isinstance(path, str):
        for want, rx, make, _pattern in ID_ROUTES:
            m = rx.fullmatch(path)
            if m and want in (None, method):
                return make(m.group(1))
    return fn


# Answers kept in memory, keyed on the copy, data date, file times and the exact request (passes are never kept).
CACHE_ENTRIES = int(os.environ.get("USASPENDING_COPY_CACHE_ENTRIES", "512"))
_CACHE: collections.OrderedDict[tuple, dict[str, Any]] = collections.OrderedDict()
_CACHE_LOCK = threading.Lock()


def _log_error(method: str, path: Any, e: BaseException) -> None:
    """One stderr line per copy error that sends a call to live: the endpoint pattern and the error type only (never
    its message or the request, which can carry a caller's search text)."""
    print(f"copy error: {_path_pattern(method, path)} {type(e).__name__}; passed to live", file=sys.stderr, flush=True)


def _answer_sync(method: str, path: str, params: Any, body: Any) -> dict[str, Any]:
    SNAP.refresh()
    if SNAP.disabled():
        return {"pass": "disabled"}
    if SNAP.manifest is None:
        return {"pass": "no_manifest"}
    if _stale(SNAP.manifest):
        return {"pass": "stale"}
    fn = _route(method, path)
    if fn is None:
        return {"pass": "endpoint"}
    arg = body if method == "POST" else params
    asst.begin()
    sa.begin()
    dd.begin()
    _TLS.rcp_key = None  # the recipient ids _recipient_live keeps are for one question
    try:
        key = (SNAP.manifest["base"], SNAP.manifest.get("data_date"), asst.version(), fc.version(), sa.version(),
               dd.version(), str(SNAP.mtime), method, path,
               json.dumps(arg, sort_keys=True, default=str))
    except (TypeError, ValueError):
        key = None
    if key is not None:
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
            if hit is not None:
                _CACHE.move_to_end(key)
                return hit
    try:
        answer = fn(arg)
    except Pass as p:
        return {"pass": str(p)}
    except (duckdb.Error, sqlite3.Error, ValueError, TypeError, KeyError) as e:
        _log_error(method, path, e)
        return {"pass": "error_" + type(e).__name__}
    data_date = SNAP.manifest.get("data_date")
    if asst.used_data_date():  # the answer read the assistance copy too: the older of the two dates
        data_date = min(str(data_date), str(asst.used_data_date()))
    if sa.used_data_date():  # the subaward copy too
        data_date = min(str(data_date), str(sa.used_data_date()))
    if dd.used_data_date():  # the database download (or its daily delta) too
        data_date = min(str(data_date), str(dd.used_data_date()))
    result = {"answer": answer, "data_date": data_date}
    if key is not None:
        with _CACHE_LOCK:
            if _CACHE and next(iter(_CACHE))[:7] != key[:7]:
                _CACHE.clear()  # a new copy (or data date): older answers are retired
            _CACHE[key] = result
            while len(_CACHE) > CACHE_ENTRIES:
                _CACHE.popitem(last=False)
    return result


# ---------------------------------------------------------------------------
# Counters: per endpoint pattern, outcomes and a latency histogram. Counts only.
# ---------------------------------------------------------------------------

def _path_seconds(raw: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for item in raw.split(","):
        path, _, value = item.rpartition("=")
        try:
            if path.strip() and float(value) > 0:
                out[path.strip()] = float(value)
        except ValueError:
            pass
    return out


# Shorter query limits for some paths ("path=seconds,..."): a keyword transaction search the copy has not finished
# by then is sent to live (the caller remembers it as slow) instead of holding the call for the full limit.
PATH_SECONDS = _path_seconds(os.environ.get("USASPENDING_COPY_PATH_SECONDS",
                                            "/api/v2/search/spending_by_transaction/=3"))

LATENCY_BUCKETS = ((0.25, "<0.25"), (0.5, "<0.5"), (1.0, "<1"), (2.0, "<2"), (4.0, "<4"), (8.0, "<8"))
_STATS: dict[str, dict[str, dict[str, int]]] = {}
_STATS_SINCE = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
_MAX_REASONS = 200  # per path, so an odd input can never grow the table without bound


def _path_pattern(method: str, path: Any) -> str:
    if not isinstance(path, str):
        return "other"
    if (method, path) in ROUTES:
        return path
    for _want, rx, _make, pattern in ID_ROUTES:
        m = rx.fullmatch(path)
        if m:
            if "{category}" in pattern and m.group(1) in CATEGORIES:
                return pattern.replace("{category}", m.group(1))
            return pattern
    return "other"


def _outcome(result: dict[str, Any]) -> str:
    if "answer" in result:
        return "answered"
    reason = str(result.get("pass", "unknown"))
    if reason.startswith("error_"):
        return "error"
    # Reasons that embed a caller's field, sort or filter name keep only their kind; the copy's own reasons that
    # share a prefix stay whole (sort_ties_at_edge was counted as "sort_*", hiding why keyword searches passed).
    m = re.match(r"(field|sort|filter|category)_", reason)
    return m.group(1) + "_*" if m and reason not in OWN_REASONS else reason[:60]


OWN_REASONS = {"sort_ties_at_edge"}


def _record(pattern: str, outcome: str, seconds: float) -> None:
    entry = _STATS.setdefault(pattern, {"outcomes": {}, "latency": {}})
    outcomes = entry["outcomes"]
    if outcome not in outcomes and len(outcomes) >= _MAX_REASONS:
        outcome = "other"
    outcomes[outcome] = outcomes.get(outcome, 0) + 1
    label = next((name for limit, name in LATENCY_BUCKETS if seconds < limit), ">=8")
    entry["latency"][label] = entry["latency"].get(label, 0) + 1


def stats_snapshot() -> dict[str, Any]:
    paths = {}
    for pattern, entry in sorted(_STATS.items()):
        lat = {name: entry["latency"].get(name, 0) for _limit, name in LATENCY_BUCKETS}
        lat[">=8"] = entry["latency"].get(">=8", 0)
        paths[pattern] = {"calls": sum(entry["outcomes"].values()),
                          "outcomes": dict(sorted(entry["outcomes"].items(), key=lambda kv: -kv[1])),
                          "latency_seconds": lat}
    return {"since": _STATS_SINCE, "query_seconds": QUERY_SECONDS, "paths": paths}


async def answer(request: Request) -> JSONResponse:
    t0 = time.monotonic()
    try:
        req = await request.json()
    except ValueError:
        req = None
    if not isinstance(req, dict):
        _record("other", "bad_json", time.monotonic() - t0)
        return JSONResponse({"pass": "bad_json"})
    method, path = str(req.get("method", "")).upper(), req.get("path")
    if _warming():
        _record(_path_pattern(method, path) if isinstance(path, str) else "other", "warming", time.monotonic() - t0)
        return JSONResponse({"pass": "warming"})
    loop = asyncio.get_running_loop()
    holder: dict[str, Any] = {}
    global _IN_FLIGHT
    busy = _IN_FLIGHT >= WORKERS
    _IN_FLIGHT += 1
    fut = loop.run_in_executor(_EXECUTOR, _run_tracked, holder, method, path, req.get("params"), req.get("body") or {})
    fut.add_done_callback(_finished)
    # The caller may ask for a shorter limit (broad-search tools go live sooner); never a longer one.
    limit = min(QUERY_SECONDS, PATH_SECONDS.get(path, QUERY_SECONDS)) if isinstance(path, str) else QUERY_SECONDS
    if busy:
        limit = min(limit, BUSY_SECONDS)
    if path == "/api/v2/search/spending_by_transaction/" and _has_keywords(req.get("body")):
        limit = min(limit, TX_KEYWORD_SECONDS)
    if path in RCP_TEXT_PATHS and _has_recipient_text(req.get("body")):
        limit = min(limit, RCP_TEXT_SECONDS)
    try:
        asked = float(req.get("seconds") or 0)
        if 0 < asked < limit:
            limit = asked
    except (TypeError, ValueError):
        pass
    try:
        result = await asyncio.wait_for(asyncio.shield(fut), limit)
    except asyncio.TimeoutError:
        # Stop the query, or it keeps a worker and the CPU busy after the call has already gone live.
        holder["cancelled"] = True
        for conn in (holder.get("db"), holder.get("fts")):
            try:
                conn and conn.interrupt()
            except Exception:
                pass
        result = {"pass": "timeout"}
    except Exception as e:  # noqa: BLE001 - any failure is a pass; the caller asks USAspending
        _log_error(method, path, e)
        result = {"pass": "error_" + type(e).__name__}
    _record(_path_pattern(method, path), _outcome(result), time.monotonic() - t0)
    return JSONResponse(result)


def _has_keywords(body: Any) -> bool:
    f = body.get("filters") if isinstance(body, dict) else None
    return isinstance(f, dict) and bool(f.get("keywords"))


def _has_recipient_text(body: Any) -> bool:
    f = body.get("filters") if isinstance(body, dict) else None
    return isinstance(f, dict) and bool(f.get("recipient_search_text"))


def _finished(_fut: Any) -> None:
    global _IN_FLIGHT
    _IN_FLIGHT -= 1


def _run_tracked(holder: dict[str, Any], *args: Any) -> dict[str, Any]:
    if holder.get("cancelled"):  # went live while queued: don't spend a worker on it
        return {"pass": "timeout"}
    _TLS.holder = holder
    try:
        return _answer_sync(*args)
    except Exception:
        if holder.get("cancelled"):
            return {"pass": "timeout"}
        raise
    finally:
        _TLS.holder = None


def _warm_status() -> dict[str, Any]:
    with _WARM_LOCK:
        return {"state": _WARM["state"], "seconds": _WARM["seconds"], "error": _WARM["error"],
                "recipients": len(_WARM["data"].get("recipients") or ()) if "recipients" in _WARM["data"] else None,
                "lists": sorted(_WARM["data"])}


async def health(_request: Request) -> JSONResponse:
    SNAP.refresh()
    m = SNAP.manifest or {}
    return JSONResponse({"ok": SNAP.manifest is not None, "data_date": m.get("data_date"), "base": m.get("base"),
                         "disabled": SNAP.disabled(), "release_sha": RELEASE_SHA,
                         "coverage_start": m.get("coverage_start"), "coverage_end": m.get("coverage_end"),
                         "complete": bool(m.get("complete")),
                         "fts_path": _fts_path(m["base"])[1] if m.get("base") else None,
                         "hot_db": bool(_HOT["attached"] and _HOT["base"] == m.get("base")),
                         "hot_tables": list(_HOT["tables"]) if _HOT["base"] == m.get("base") else [],
                         "hot_error": _HOT["error"], "warm": _warm_status(), "stats": stats_snapshot(),
                         **({"assistance": asst.health()} if asst.enabled() else {}),
                         **({"filec": fc.health()} if fc.enabled() else {}),
                         **({"subawards": sa.health()} if sa.enabled() else {}),
                         **({"dump": dd.health()} if dd.enabled() else {})})


async def stats(_request: Request) -> JSONResponse:
    return JSONResponse(stats_snapshot())


@contextlib.asynccontextmanager
async def lifespan(_app: Starlette):
    if WARM_AT_START:
        SNAP.refresh()
        if SNAP.manifest is not None and not SNAP.disabled():
            _warm_start()
    yield


app = Starlette(routes=[Route("/answer", answer, methods=["POST"]), Route("/health", health, methods=["GET"]),
                        Route("/stats", stats, methods=["GET"])], lifespan=lifespan)
