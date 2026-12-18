"""Hardened read-only SQLite HTTP query server for SAM.gov 6-year archive.

Listens on the internal Docker bridge behind the nginx gateway (which verifies
X-Origin-Auth and strips client IP headers). Enforces defense-in-depth at the
SQLite engine layer:
  1. Opened URI mode=ro + PRAGMA query_only=ON + PRAGMA trusted_schema=OFF
  2. C-level sqlite3.Connection.set_authorizer() allowlisting ONLY SELECT/READ
     on the 5 archive/FTS/status tables (denies writes, DDL, PRAGMA, ATTACH,
     WITH RECURSIVE, sqlite_master, and client-supplied transactions)
  3. 10-second set_progress_handler() interrupt deadline per request
  4. Bounded batch size, row count, response size, and concurrency semaphore

Speed:
  - Answer cache: identical requests against the same data version (file inode
    plus SQLite's header change counter, bumped by every committed write) are
    answered from memory. A sync commit changes the version, so stale answers
    are never served.
  - Index warmer: a background thread re-reads the B-trees every keyword search
    walks (the narrow rowid facet index and the FTS doc-size table) at start and
    every SAM_HISTORY_WARM_SECONDS, so other work on the host cannot push them
    out of the page cache and turn a 0.5 s search into a 5-10 s disk read.
"""
from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import contextlib
import json
import os
import re
import sqlite3
import threading
import time
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

DB_PATH = os.environ.get("SAM_HISTORY_DB", "/data/sam-history.sqlite")
RELEASE_SHA = os.environ.get("RELEASE_SHA", "development")
QUERY_TIMEOUT_SECONDS = float(os.environ.get("SAM_HISTORY_TIMEOUT_SECONDS", "10.0"))
MAX_CONCURRENT = int(os.environ.get("SAM_HISTORY_MAX_CONCURRENT", "8"))
FAST_MAX_CONCURRENT = int(os.environ.get("SAM_HISTORY_FAST_MAX_CONCURRENT", "8"))
MAX_BATCH_STMTS = 16
MAX_PARAMS = 500
MAX_ROWS_PER_STMT = 50_000
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_REQUEST_BYTES = 128 * 1024
CACHE_SIZE_KIB = -16384  # 16 MiB per worker thread; OS page cache holds the hot B-tree
MMAP_SIZE_BYTES = int(os.environ.get("SAM_HISTORY_MMAP_BYTES", str(4 * 1024 * 1024 * 1024)))  # 4 GiB zero-copy reads

ANSWER_CACHE_ENTRIES = int(os.environ.get("SAM_HISTORY_ANSWER_CACHE_ENTRIES", "2048"))
ANSWER_CACHE_BYTES = int(os.environ.get("SAM_HISTORY_ANSWER_CACHE_BYTES", str(96 * 1024 * 1024)))
ANSWER_CACHE_MAX_ENTRY_BYTES = 4 * 1024 * 1024
WARM_SECONDS = float(os.environ.get("SAM_HISTORY_WARM_SECONDS", "300"))
# B-trees every archived keyword search reads end to end; small enough to keep resident.
WARM_OBJECTS = tuple(
    n.strip() for n in os.environ.get(
        "SAM_HISTORY_WARM_OBJECTS",
        "archived_opportunities_fts_idx,archived_opportunities_fts_docsize,arch_rid_facets",
    ).split(",") if n.strip()
)

ALLOWED_TABLES = frozenset({
    "archived_opportunities",
    "archived_opportunities_fts",
    "archived_opportunities_fts_data",
    "archived_opportunities_fts_idx",
    "archived_opportunities_fts_docsize",
    "archived_opportunities_fts_config",
    "archived_opportunities_fts_content",
    "opportunity_changes",
    "opportunity_changes_fts",
    "opportunity_changes_fts_data",
    "opportunity_changes_fts_idx",
    "opportunity_changes_fts_docsize",
    "opportunity_changes_fts_config",
    "opportunity_changes_fts_content",
    "history_status",
})

BLOCKED_FUNCTIONS = frozenset({
    "load_extension",
    "fts3_tokenizer",
    "sqlite_compileoption_used",
    "sqlite_compileoption_get",
})

_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_CONCURRENT, thread_name_prefix="sqlite")
_FAST_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=FAST_MAX_CONCURRENT, thread_name_prefix="sqlite-fast")
_HEALTH_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="health")
_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT)
_FAST_SEMAPHORE = asyncio.Semaphore(FAST_MAX_CONCURRENT)
_TLS = threading.local()

_HEAVY_SQL_RE = re.compile(
    r"\b(?:match|group\s+by|like|glob)\b"
    r"|archived_opportunities_fts|opportunity_changes_fts"
    r"|\bindexed\s+by\s+(?:arch_facets|arch_rid_facets|arch_dept_posted|arch_deadline_posted"
    r"|arch_type_posted|arch_naics_posted|arch_set_aside_posted|arch_state_posted"
    r"|arch_subtier_posted|arch_pop_state_posted|arch_psc_posted|arch_posted_facets"
    r"|chg_detected|chg_dept_detected|chg_subtier_detected|chg_fts_cover)\b",
    re.IGNORECASE,
)
_FAST_SQL_RE = re.compile(
    r"\b(?:notice_id\s*=\s*\?|solicitation_number\s*=\s*\?|from\s+history_status\b"
    r"|indexed\s+by\s+arch_latest_posted\b.*\blimit\s+1\b)",
    re.IGNORECASE | re.DOTALL,
)


def _is_fast_query(stmts: list[tuple[str, list[Any]]]) -> bool:
    """True when every statement in the request is a fast point-lookup or metadata query.

    Routes get_opportunity / /api/explorer/notice / /warm / history_status onto a
    dedicated concurrency lane so heavy FTS5 / LIKE / GROUP BY scans cannot starve them.
    """
    if not stmts:
        return False
    for sql, _params in stmts:
        if _HEAVY_SQL_RE.search(sql):
            return False
        if not _FAST_SQL_RE.search(sql):
            return False
    return True


class ClientQueryError(Exception):
    """Invalid, disallowed, or oversized client query (maps to HTTP 400)."""


class QueryTimeoutError(Exception):
    """Query exceeded QUERY_TIMEOUT_SECONDS (maps to HTTP 504)."""


def _get_connection() -> sqlite3.Connection:
    cur_inode = os.stat(DB_PATH).st_ino
    conn: sqlite3.Connection | None = getattr(_TLS, "conn", None)
    cached_inode: int | None = getattr(_TLS, "inode", None)
    if conn is not None:
        if cached_inode == cur_inode:
            return conn
        try:
            conn.close()
        except sqlite3.Error:
            pass
        _TLS.conn = None
        _TLS.inode = None
    uri = f"file:{DB_PATH}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, check_same_thread=True)
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA trusted_schema = OFF")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute(f"PRAGMA cache_size = {CACHE_SIZE_KIB}")
    if MMAP_SIZE_BYTES > 0:
        conn.execute(f"PRAGMA mmap_size = {MMAP_SIZE_BYTES}")

    def authorizer(action: int, arg1: str | None, arg2: str | None, _db: str | None, _trigger: str | None) -> int:
        if action == sqlite3.SQLITE_TRANSACTION:
            return sqlite3.SQLITE_OK if getattr(_TLS, "allow_tx", False) else sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_PRAGMA:
            # SQLite FTS5 internally checks read-only PRAGMA data_version when opening a cursor.
            return sqlite3.SQLITE_OK if (arg1 == "data_version" and arg2 is None) else sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            if arg1 in ALLOWED_TABLES:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION:
            if arg2 and arg2.lower() in BLOCKED_FUNCTIONS:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    conn.set_authorizer(authorizer)
    _TLS.conn = conn
    _TLS.inode = cur_inode
    _TLS.allow_tx = False
    return conn


def _data_version() -> tuple[int, bytes]:
    """(inode, header change counter). The counter (bytes 24-27) changes on every commit."""
    fd = os.open(DB_PATH, os.O_RDONLY)
    try:
        return os.fstat(fd).st_ino, os.pread(fd, 4, 24)
    finally:
        os.close(fd)


class _AnswerCache:
    """Byte-bounded LRU of response bodies keyed on (data version, request).

    Used only from the event loop thread, so it needs no lock."""

    def __init__(self, max_entries: int, max_bytes: int) -> None:
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._d: collections.OrderedDict[Any, bytes] = collections.OrderedDict()
        self._bytes = 0
        self._version: Any = None
        self.hits = 0
        self.misses = 0

    def _check_version(self, version: Any) -> None:
        if version != self._version:
            self._d.clear()
            self._bytes = 0
            self._version = version

    def get(self, version: Any, key: str) -> bytes | None:
        self._check_version(version)
        body = self._d.get(key)
        if body is None:
            self.misses += 1
            return None
        self._d.move_to_end(key)
        self.hits += 1
        return body

    def put(self, version: Any, key: str, body: bytes) -> None:
        if self.max_entries <= 0 or len(body) > min(ANSWER_CACHE_MAX_ENTRY_BYTES, self.max_bytes):
            return
        self._check_version(version)
        old = self._d.pop(key, None)
        if old is not None:
            self._bytes -= len(old)
        self._d[key] = body
        self._bytes += len(body)
        while self._d and (len(self._d) > self.max_entries or self._bytes > self.max_bytes):
            _k, ev = self._d.popitem(last=False)
            self._bytes -= len(ev)

    def __len__(self) -> int:
        return len(self._d)


_ANSWERS = _AnswerCache(ANSWER_CACHE_ENTRIES, ANSWER_CACHE_BYTES)
_WARM_STATE: dict[str, Any] = {"runs": 0, "last_seconds": None, "last_error": None}


def _warm_once() -> float:
    """Reads every page of WARM_OBJECTS once (COUNT walks each B-tree's pages)."""
    started = time.monotonic()
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA query_only = ON")
        if MMAP_SIZE_BYTES > 0:
            conn.execute(f"PRAGMA mmap_size = {MMAP_SIZE_BYTES}")
        known = dict(conn.execute(
            "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'index')"
        ).fetchall())
        for name in WARM_OBJECTS:
            kind = known.get(name)
            if kind is None or not re.fullmatch(r"[A-Za-z0-9_]+", name):
                continue
            if kind == "index":
                table = conn.execute("SELECT tbl_name FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0]
                cols = [r[2] for r in conn.execute(f"PRAGMA index_info({name})") if r[2]]
                # COUNT(*) ignores INDEXED BY and counts the smallest index instead; counting the
                # index's last column forces a covering scan of this index's own pages.
                conn.execute(f'SELECT COUNT("{cols[-1]}") FROM {table} INDEXED BY {name}').fetchone()
            else:
                conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()
    finally:
        conn.close()
    return time.monotonic() - started


def _warm_loop() -> None:
    while True:
        try:
            _WARM_STATE["last_seconds"] = round(_warm_once(), 2)
            _WARM_STATE["last_error"] = None
            _WARM_STATE["runs"] += 1
        except Exception as exc:  # keep warming; the next pass retries
            _WARM_STATE["last_error"] = type(exc).__name__
        time.sleep(max(WARM_SECONDS, 30.0))


def start_warmer() -> None:
    if WARM_SECONDS > 0 and WARM_OBJECTS:
        threading.Thread(target=_warm_loop, name="warmer", daemon=True).start()


def _validate_statement(item: Any) -> tuple[str, list[Any]]:
    if not isinstance(item, dict):
        raise ClientQueryError("Each statement must be a JSON object.")
    sql = item.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise ClientQueryError("Statement sql must be a non-empty string.")
    if len(sql) > 32_768:
        raise ClientQueryError("Statement sql exceeds maximum length.")
    params = item.get("params", [])
    if params is None:
        params = []
    if not isinstance(params, list) or len(params) > MAX_PARAMS:
        raise ClientQueryError("Statement params must be a list within parameter limits.")
    for p in params:
        if p is not None and not isinstance(p, (bool, int, float, str)):
            raise ClientQueryError("Unsupported parameter type.")
    return sql, params


def _run_statements_sync(statements: list[tuple[str, list[Any]]], is_batch: bool) -> list[dict[str, Any]]:
    conn = _get_connection()
    deadline = time.monotonic() + QUERY_TIMEOUT_SECONDS
    timed_out = False

    def progress() -> int:
        nonlocal timed_out
        if time.monotonic() >= deadline:
            timed_out = True
            return 1
        return 0

    conn.set_progress_handler(progress, 10_000)
    in_tx = False
    try:
        if is_batch:
            _TLS.allow_tx = True
            try:
                conn.execute("BEGIN DEFERRED")
                in_tx = True
            finally:
                _TLS.allow_tx = False

        outputs: list[dict[str, Any]] = []
        for sql, params in statements:
            try:
                cur = conn.execute(sql, params)
            except sqlite3.Error as exc:
                if timed_out or "interrupted" in str(exc).lower():
                    raise QueryTimeoutError("Query timed out.") from exc
                err_code = getattr(exc, "sqlite_errorcode", None)
                msg = str(exc)
                low = msg.lower()
                if (
                    err_code == sqlite3.SQLITE_AUTH
                    or isinstance(exc, sqlite3.ProgrammingError)
                    or "not authorized" in low
                    or "authorization denied" in low
                    or "prohibited" in low
                    or "only execute one statement" in low
                    or "syntax error" in low
                    or "no such" in low
                ):
                    raise ClientQueryError(msg) from exc
                raise

            if cur.description is None:
                raise ClientQueryError("Only SELECT queries are permitted.")
            cols = [d[0] for d in cur.description]
            try:
                rows = cur.fetchmany(MAX_ROWS_PER_STMT + 1)
            except sqlite3.OperationalError as exc:
                if timed_out or "interrupted" in str(exc).lower():
                    raise QueryTimeoutError("Query timed out.") from exc
                raise
            finally:
                cur.close()
            if len(rows) > MAX_ROWS_PER_STMT:
                raise ClientQueryError(f"Query returned more than {MAX_ROWS_PER_STMT} rows.")
            outputs.append({"results": [dict(zip(cols, row)) for row in rows]})
        return outputs
    finally:
        conn.set_progress_handler(None, 0)
        if in_tx:
            _TLS.allow_tx = True
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            finally:
                _TLS.allow_tx = False


def _health_sync() -> dict[str, Any]:
    conn = _get_connection()
    cur = conn.execute(
        "SELECT key, value FROM history_status WHERE key IN ('loaded_at', 'file_date', 'archived_notices', 'latest_versions')"
    )
    meta: dict[str, Any] = {}
    for k, v in cur.fetchall():
        try:
            meta[k] = json.loads(v)
        except (TypeError, ValueError):
            meta[k] = v
    cur.close()
    if "loaded_at" not in meta:
        raise RuntimeError("history_status missing loaded_at")
    return {
        "status": "ok",
        "sqlite_version": sqlite3.sqlite_version,
        "release_sha": RELEASE_SHA,
        "file_date": meta.get("file_date"),
        "loaded_at": meta.get("loaded_at"),
        "archived_notices": meta.get("archived_notices"),
        "latest_versions": meta.get("latest_versions"),
        "answer_cache": {"entries": len(_ANSWERS), "hits": _ANSWERS.hits, "misses": _ANSWERS.misses},
        "warmer": dict(_WARM_STATE),
    }


async def health(_request: Request) -> Response:
    loop = asyncio.get_running_loop()
    try:
        info = await asyncio.wait_for(loop.run_in_executor(_HEALTH_EXECUTOR, _health_sync), timeout=3.0)
        return JSONResponse(info, status_code=200)
    except Exception as exc:
        return JSONResponse(
            {"status": "unavailable", "error": type(exc).__name__, "release_sha": RELEASE_SHA},
            status_code=503,
        )


async def query(request: Request) -> Response:
    raw = await request.body()
    if len(raw) > MAX_REQUEST_BYTES:
        return JSONResponse({"error": "Request body too large."}, status_code=413)
    try:
        payload = json.loads(raw)
    except ValueError:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "Body must be a JSON object."}, status_code=400)

    is_batch = "batch" in payload
    try:
        if is_batch:
            batch_items = payload["batch"]
            if not isinstance(batch_items, list) or not batch_items or len(batch_items) > MAX_BATCH_STMTS:
                raise ClientQueryError(f"batch must contain 1 to {MAX_BATCH_STMTS} statements.")
            stmts = [_validate_statement(item) for item in batch_items]
        else:
            stmts = [_validate_statement(payload)]
    except ClientQueryError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    cache_key = json.dumps([is_batch, stmts], separators=(",", ":"))
    try:
        version: Any = _data_version()
    except OSError:
        version = None
    if version is not None:
        cached = _ANSWERS.get(version, cache_key)
        if cached is not None:
            return Response(content=cached, status_code=200, media_type="application/json",
                            headers={"X-Answer-Cache": "hit"})

    fast = _is_fast_query(stmts)
    sem = _FAST_SEMAPHORE if fast else _SEMAPHORE
    executor = _FAST_EXECUTOR if fast else _EXECUTOR
    try:
        await asyncio.wait_for(sem.acquire(), timeout=2.0)
    except TimeoutError:
        return JSONResponse({"error": "Origin busy; try again shortly."}, status_code=503)

    loop = asyncio.get_running_loop()
    try:
        outputs = await loop.run_in_executor(executor, _run_statements_sync, stmts, is_batch)
    except ClientQueryError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except QueryTimeoutError:
        return JSONResponse({"error": "Query timed out."}, status_code=504)
    except sqlite3.OperationalError as exc:
        return JSONResponse({"error": f"Database unavailable: {type(exc).__name__}"}, status_code=503)
    except Exception:
        return JSONResponse({"error": "Internal query error."}, status_code=500)
    finally:
        sem.release()

    body = json.dumps({"batch": outputs} if is_batch else outputs[0], separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_RESPONSE_BYTES:
        return JSONResponse({"error": "Query response exceeds size limit."}, status_code=413)
    if version is not None:
        try:
            # Store only when no commit landed while the query ran.
            if _data_version() == version:
                _ANSWERS.put(version, cache_key, body)
        except OSError:
            pass
    return Response(content=body, status_code=200, media_type="application/json",
                    headers={"X-Answer-Cache": "miss"})


@contextlib.asynccontextmanager
async def lifespan(_app: Starlette):
    start_warmer()
    yield


app = Starlette(
    routes=[
        Route("/health", health, methods=["GET"]),
        Route("/query", query, methods=["POST"]),
    ],
    lifespan=lifespan,
)
