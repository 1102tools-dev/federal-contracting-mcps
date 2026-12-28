"""Read-only SQLite query server for the origin's SAM.gov public entity and exclusion copy.

Same contract as the sam-history server (POST /query with {sql, params} or
{batch: [...]}, GET /health), so the Worker's remote SQLite client reads it the way
it reads D1. Behind the nginx gateway, which checks X-Origin-Auth. Defense in depth:
  1. URI mode=ro + PRAGMA query_only + trusted_schema=OFF
  2. an authorizer that allows only SELECT and reads of the entity, exclusion,
     name-index and status tables, and no-column reads of the Worker's CTEs
     (no writes, DDL, PRAGMA, ATTACH, sqlite_master)
  3. a per-request deadline (progress handler) and bounded batch, rows and response
  4. a concurrency limit
A loader commit or a swapped-in rebuild changes the data version, which empties the
answer cache, and a rebuild's new file is picked up by inode.

The loader keeps the file in WAL mode, so a long write (the daily exclusions swap rebuilds
about 170,000 rows and their name index in one transaction) never locks readers out. This
server's data folder is mounted read-only: SQLite reads a WAL database there through the
-wal and -shm files the loader leaves in place (it never deletes them), opening them
read-only. The data version is PRAGMA data_version, which a WAL commit changes (the file
header's change counter it used before does not change on WAL commits).
"""
from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import ctypes
import json
import os
import threading
import time
from typing import Any

# SQLite counts every allocation under one process-wide lock, so name searches running at the same time wait for
# each other: six took 8.9 s together, and 0.5 s with the counting off. It can only be turned off before SQLite
# starts, which importing sqlite3 does. SQLITE_CONFIG_MEMSTATUS is 9.
try:
    ctypes.CDLL("libsqlite3.so.0").sqlite3_config(ctypes.c_int(9), ctypes.c_int(0))
except (OSError, AttributeError):  # another platform's library name: slower, never wrong
    pass
import sqlite3  # noqa: E402

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

DB_PATH = os.environ.get("SAM_ENTITIES_DB", "/data/sam-entities.sqlite")
RELEASE_SHA = os.environ.get("RELEASE_SHA", "development")
QUERY_TIMEOUT_SECONDS = float(os.environ.get("SAM_ENTITIES_TIMEOUT_SECONDS", "8.0"))
MAX_CONCURRENT = int(os.environ.get("SAM_ENTITIES_MAX_CONCURRENT", "6"))
CACHE_SIZE_KIB = -int(os.environ.get("SAM_ENTITIES_CACHE_KIB", "32768"))
MMAP_SIZE_BYTES = int(os.environ.get("SAM_ENTITIES_MMAP_BYTES", "0"))
# How long a reader waits for a lock (WAL readers wait only while the loader switches journal mode or recovers).
BUSY_TIMEOUT_MS = int(os.environ.get("SAM_ENTITIES_BUSY_TIMEOUT_MS", "15000"))
ANSWER_CACHE_ENTRIES = int(os.environ.get("SAM_ENTITIES_ANSWER_CACHE_ENTRIES", "2048"))
ANSWER_CACHE_BYTES = int(os.environ.get("SAM_ENTITIES_ANSWER_CACHE_BYTES", str(64 * 1024 * 1024)))
ANSWER_CACHE_MAX_ENTRY_BYTES = 2 * 1024 * 1024
MAX_BATCH_STMTS = 16
MAX_PARAMS = 500
MAX_SQL_CHARS = 100_000  # D1's own statement limit: the Worker's SQL was written against it ("Last, First" exclusion names reach ~36 KB)
MAX_ROWS_PER_STMT = 50_000
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_REQUEST_BYTES = 128 * 1024

_FTS_SUFFIXES = ("", "_data", "_idx", "_docsize", "_config", "_content")
ALLOWED_TABLES = frozenset({
    "entities", "entity_naics", "entity_business_types", "entity_sba_certs", "entity_naics_sorted",
    "entity_quarantine", "exclusions", "extract_status", "public_refresh_runs", "name_index_status",
    "entity_api_runs",
    # Read-only table-valued JSON functions the entity search uses (SBA ranking, name-index candidates).
    "json_each", "json_tree",
    *(f"entities_name_index{s}" for s in _FTS_SUFFIXES),
    *(f"exclusions_name_index{s}" for s in _FTS_SUFFIXES),
})
# The Worker's CTE names. SQLite asks to read a CTE (with an empty column name) when a query reads none of its
# columns, as the entity name search's total count does (SELECT 1 FROM matched_keys); reading a CTE reads only
# tables the authorizer already checked. Allowed only for that no-column read; none of these is a table here.
WORKER_CTES = frozenset({"cand", "candidates", "counts", "matched_keys", "matched_names", "matches", "naics_hits", "sba_hits", "selected"})
BLOCKED_FUNCTIONS = frozenset({"load_extension", "fts3_tokenizer", "sqlite_compileoption_used", "sqlite_compileoption_get", "readfile", "writefile"})

_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_CONCURRENT, thread_name_prefix="sqlite")
_HEALTH_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="health")
_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT)
_TLS = threading.local()


class ClientQueryError(Exception):
    """Invalid, disallowed or oversized query (HTTP 400)."""


class QueryTimeoutError(Exception):
    """Query passed QUERY_TIMEOUT_SECONDS (HTTP 504)."""


def authorizer(action: int, arg1: str | None, arg2: str | None, _db: str | None, _trigger: str | None) -> int:
    if action == sqlite3.SQLITE_TRANSACTION:
        return sqlite3.SQLITE_OK if getattr(_TLS, "allow_tx", False) else sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA:
        # FTS5 reads PRAGMA data_version when it opens a cursor.
        return sqlite3.SQLITE_OK if (arg1 == "data_version" and arg2 is None) else sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ:
        return sqlite3.SQLITE_OK if arg1 in ALLOWED_TABLES or (arg2 == "" and arg1 in WORKER_CTES) else sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        return sqlite3.SQLITE_DENY if arg2 and arg2.lower() in BLOCKED_FUNCTIONS else sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def connect(path: str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None, check_same_thread=True)
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA trusted_schema = OFF")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute(f"PRAGMA cache_size = {CACHE_SIZE_KIB}")
    if MMAP_SIZE_BYTES > 0:
        conn.execute(f"PRAGMA mmap_size = {MMAP_SIZE_BYTES}")
    conn.set_authorizer(authorizer)
    return conn


def _get_connection() -> sqlite3.Connection:
    inode = os.stat(DB_PATH).st_ino
    conn = getattr(_TLS, "conn", None)
    if conn is not None and getattr(_TLS, "inode", None) == inode:
        return conn
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
    _TLS.conn, _TLS.inode, _TLS.allow_tx = connect(), inode, False
    return _TLS.conn


_VERSION: dict[str, Any] = {"conn": None, "inode": None, "opened": 0}


def _data_version() -> tuple[int, int, int] | None:
    """(inode, connection number, PRAGMA data_version): changes on every commit, WAL or not, and on a swapped file.

    PRAGMA data_version counts other connections' commits as seen by one connection, so one connection
    (event-loop thread only) is kept for it and replaced when the file is. It never waits for a lock (this
    runs on the event loop): None when the file is locked, and then the answer cache is not used. Raises
    OSError when the file is missing or unreadable."""
    inode = os.stat(DB_PATH).st_ino
    conn = _VERSION["conn"]
    try:
        if conn is None or _VERSION["inode"] != inode:
            if conn is not None:
                _VERSION["conn"] = None
                conn.close()
            conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, isolation_level=None, timeout=0)
            _VERSION.update(conn=conn, inode=inode, opened=_VERSION["opened"] + 1)
        return inode, _VERSION["opened"], conn.execute("PRAGMA data_version").fetchone()[0]
    except sqlite3.Error as exc:
        if (getattr(exc, "sqlite_errorcode", 0) or 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return None
        if _VERSION["conn"] is conn and conn is not None:
            _VERSION["conn"] = None
            conn.close()
        raise OSError(f"data version unreadable: {type(exc).__name__}") from exc


class AnswerCache:
    """Byte-bounded LRU of response bodies for one data version (event-loop thread only)."""

    def __init__(self, max_entries: int, max_bytes: int) -> None:
        self.max_entries, self.max_bytes = max_entries, max_bytes
        self._d: collections.OrderedDict[str, bytes] = collections.OrderedDict()
        self._bytes, self._version, self.hits, self.misses = 0, None, 0, 0

    def _check(self, version: Any) -> None:
        if version != self._version:
            self._d.clear()
            self._bytes, self._version = 0, version

    def get(self, version: Any, key: str) -> bytes | None:
        self._check(version)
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
        self._check(version)
        old = self._d.pop(key, None)
        if old is not None:
            self._bytes -= len(old)
        self._d[key] = body
        self._bytes += len(body)
        while self._d and (len(self._d) > self.max_entries or self._bytes > self.max_bytes):
            _k, evicted = self._d.popitem(last=False)
            self._bytes -= len(evicted)


_ANSWERS = AnswerCache(ANSWER_CACHE_ENTRIES, ANSWER_CACHE_BYTES)


def validate_statement(item: Any) -> tuple[str, list[Any]]:
    if not isinstance(item, dict):
        raise ClientQueryError("Each statement must be a JSON object.")
    sql = item.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise ClientQueryError("Statement sql must be a non-empty string.")
    if len(sql) > MAX_SQL_CHARS:
        raise ClientQueryError("Statement sql exceeds maximum length.")
    params = item.get("params") or []
    if not isinstance(params, list) or len(params) > MAX_PARAMS:
        raise ClientQueryError("Statement params must be a list within parameter limits.")
    if any(p is not None and not isinstance(p, (bool, int, float, str)) for p in params):
        raise ClientQueryError("Unsupported parameter type.")
    return sql, params


def run_statements(conn: sqlite3.Connection, statements: list[tuple[str, list[Any]]], is_batch: bool) -> list[dict[str, Any]]:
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
        if is_batch:  # one read snapshot for the whole batch, as D1 gives
            _TLS.allow_tx = True
            try:
                conn.execute("BEGIN DEFERRED")
                in_tx = True
            finally:
                _TLS.allow_tx = False
        outputs = []
        for sql, params in statements:
            try:
                cur = conn.execute(sql, params)
            except sqlite3.Error as exc:
                if timed_out or "interrupted" in str(exc).lower():
                    raise QueryTimeoutError("Query timed out.") from exc
                low = str(exc).lower()
                if (getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_AUTH or isinstance(exc, sqlite3.ProgrammingError)
                        or any(s in low for s in ("not authorized", "prohibited", "one statement", "syntax error", "no such"))):
                    raise ClientQueryError(str(exc)) from exc
                raise
            try:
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


def _run(statements: list[tuple[str, list[Any]]], is_batch: bool) -> list[dict[str, Any]]:
    return run_statements(_get_connection(), statements, is_batch)


def health_info(conn: sqlite3.Connection) -> dict[str, Any]:
    conn.row_factory = sqlite3.Row
    try:
        rows = {r["kind"]: dict(r) for r in conn.execute("SELECT * FROM extract_status")}
    finally:
        conn.row_factory = None
    entities = rows.get("entities")
    if not entities or "exclusions" not in rows:
        raise RuntimeError("extract_status incomplete")
    return {
        "status": "ok", "release_sha": RELEASE_SHA, "sqlite_version": sqlite3.sqlite_version,
        "entities": {k: entities.get(k) for k in ("file_date", "loaded_at", "row_count", "updates_through", "api_backfill_at")},
        "exclusions": {k: rows["exclusions"].get(k) for k in ("file_date", "loaded_at", "row_count")},
        "answer_cache": {"entries": len(_ANSWERS._d), "hits": _ANSWERS.hits, "misses": _ANSWERS.misses},
    }


async def health(_request: Request) -> Response:
    loop = asyncio.get_running_loop()
    try:
        info = await asyncio.wait_for(loop.run_in_executor(_HEALTH_EXECUTOR, lambda: health_info(_get_connection())), timeout=3.0)
        return JSONResponse(info)
    except Exception as exc:
        return JSONResponse({"status": "unavailable", "error": type(exc).__name__, "release_sha": RELEASE_SHA}, status_code=503)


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
            items = payload["batch"]
            if not isinstance(items, list) or not items or len(items) > MAX_BATCH_STMTS:
                raise ClientQueryError(f"batch must contain 1 to {MAX_BATCH_STMTS} statements.")
            stmts = [validate_statement(item) for item in items]
        else:
            stmts = [validate_statement(payload)]
    except ClientQueryError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    key = json.dumps([is_batch, stmts], separators=(",", ":"))
    try:
        version: Any = _data_version()
    except OSError:
        return JSONResponse({"error": "Database unavailable."}, status_code=503)
    cached = _ANSWERS.get(version, key) if version is not None else None
    if cached is not None:
        return Response(content=cached, media_type="application/json", headers={"X-Answer-Cache": "hit"})
    try:
        await asyncio.wait_for(_SEMAPHORE.acquire(), timeout=2.0)
    except TimeoutError:
        return JSONResponse({"error": "Origin busy; try again shortly."}, status_code=503)
    loop = asyncio.get_running_loop()
    try:
        outputs = await loop.run_in_executor(_EXECUTOR, _run, stmts, is_batch)
    except ClientQueryError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except QueryTimeoutError:
        return JSONResponse({"error": "Query timed out."}, status_code=504)
    except (sqlite3.OperationalError, OSError) as exc:
        return JSONResponse({"error": f"Database unavailable: {type(exc).__name__}"}, status_code=503)
    except Exception:
        return JSONResponse({"error": "Internal query error."}, status_code=500)
    finally:
        _SEMAPHORE.release()
    body = json.dumps({"batch": outputs} if is_batch else outputs[0], separators=(",", ":")).encode()
    if len(body) > MAX_RESPONSE_BYTES:
        return JSONResponse({"error": "Query response exceeds size limit."}, status_code=413)
    try:
        if version is not None and _data_version() == version:  # no commit landed while it ran
            _ANSWERS.put(version, key, body)
    except OSError:
        pass
    return Response(content=body, media_type="application/json", headers={"X-Answer-Cache": "miss"})


app = Starlette(routes=[Route("/health", health, methods=["GET"]), Route("/query", query, methods=["POST"])])
