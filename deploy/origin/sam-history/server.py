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
    return Response(content=body, status_code=200, media_type="application/json")


app = Starlette(
    routes=[
        Route("/health", health, methods=["GET"]),
        Route("/query", query, methods=["POST"]),
    ],
)
