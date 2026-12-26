#!/usr/bin/env python3
"""Makes and repairs this server's copies of the SAM.gov active notices and attachment text (sam-notices-copy.timer).

The SAM.gov Worker answers from these copies first and uses Cloudflare (D1 for notices, R2 for
attachment text) only when this server cannot answer. Each copy is kept by the job that has the data:

  sam-notices.sqlite      loaded from SAM.gov's daily file by sam-history-sync, together with the archive.
                          This script only makes the first one, from D1 (same tables, indexes and rowids).
  sam-attachments.sqlite  objects(key, body): the bundles, byte for byte, and _status.json, saved by
                          sam-attachments-sync before it uploads them to R2. This script fetches from R2
                          only what is missing here, and drops notices past their 90 days.

So nothing here needs Cloudflare once the copies exist. Each keeper touches a .checked file; the query
server stops using a copy whose .checked file is old, and the Worker then asks Cloudflare.
"""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

NOTICES_D1_ID = "8875076f-cbb2-4ce8-9ea1-b152323fbbb0"
DB_DIR = Path(os.environ.get("SAM_COPY_DIR", "/var/lib/sam-history/db"))
ATTACHMENTS_STATE = Path(os.environ.get("SAM_ATTACHMENTS_STATE", "/var/lib/sam-attachments/state.sqlite"))
API = "https://api.cloudflare.com/client/v4/accounts"
ROW_PAGE = 1_000
LOADING_KEYS = ("loading_started_at", "archive_loading_started_at", "load_incomplete")
MAX_BUNDLES_PER_RUN = 400  # Cloudflare's API allows 1,200 requests per 5 minutes for the whole account
ALERT_AFTER_SECONDS = 5 * 3600  # one missed two-hour check is not a failure; two are
WAITING_FOR_R2 = "waiting for R2"  # sam-attachments-sync saved this bundle here but could not upload it yet


def request(url: str, token: str, body: bytes | None = None, attempts: int = 3) -> bytes | None:
    """The response body; None for 404."""
    headers = {"Authorization": f"Bearer {token}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers), timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            if attempt == attempts - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == attempts - 1:
                raise
        time.sleep(2 * 2 ** attempt)
    return None


def d1_query(sql: str, params: list | None = None) -> list[dict]:
    account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
    raw = request(f"{API}/{account}/d1/database/{NOTICES_D1_ID}/query", os.environ["CLOUDFLARE_D1_TOKEN"],
                  json.dumps({"sql": sql, "params": params or []}).encode())
    data = json.loads(raw or b"{}")
    if not data.get("success"):
        raise RuntimeError(f"D1 refused a query: {data.get('errors')}")
    return data["result"][0]["results"]


def r2_get(key: str) -> bytes | None:
    account, bucket = os.environ["CLOUDFLARE_ACCOUNT_ID"], os.environ.get("R2_BUCKET", "1102tools-sam-attachments")
    return request(f"{API}/{account}/r2/buckets/{bucket}/objects/{urllib.parse.quote(key, safe='/')}",
                   os.environ["CLOUDFLARE_API_TOKEN"])


def touch(path: Path) -> None:
    path.touch()
    os.utime(path)


# --- Notices -------------------------------------------------------------------------------------

STATUS_SQL = "SELECT key, CASE WHEN length(value) < 2000 THEN value ELSE length(value) END AS v FROM load_status ORDER BY key"
TOTALS_SQL = ("SELECT COUNT(*) AS n, COALESCE(SUM(is_latest), 0) AS latest, COALESCE(SUM(rowid), 0) AS ids, "
              "COALESCE(SUM(length(description)), 0) AS text FROM opportunities")
SCHEMA_SQL = ("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE '\\_cf%' ESCAPE '\\' "
              "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' AND name NOT LIKE 'opportunities\\_fts\\_%' ESCAPE '\\'")
SCHEMA_ORDER = {"table": 0, "index": 1, "trigger": 2, "view": 3}


def schema_of(rows: list[dict]) -> list[str]:
    return [r["sql"] for r in sorted(rows, key=lambda r: (SCHEMA_ORDER[r["type"]], r["sql"].upper().startswith("CREATE VIRTUAL"), r["name"]))]


def local_rows(con: sqlite3.Connection, sql: str) -> list[dict]:
    cur = con.execute(sql)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur]


def insert(con: sqlite3.Connection, rows: list[dict]) -> None:
    if rows:
        cols = list(rows[0])
        con.executemany(f"INSERT INTO opportunities ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                        [tuple(r[c] for c in cols) for r in rows])


def copy_rows(con: sqlite3.Connection, query) -> None:
    """Every notice, with its rowid (the triggers fill the keyword index)."""
    last = 0
    while True:
        page = query(f"SELECT * FROM opportunities WHERE rowid > ? ORDER BY rowid LIMIT {ROW_PAGE}", [last])
        insert(con, page)
        if len(page) < ROW_PAGE:
            return
        last = page[-1]["rowid"]


def sync_notices(query=d1_query, db_dir: Path = DB_DIR) -> dict:
    live, checked = db_dir / "sam-notices.sqlite", db_dir / "sam-notices.checked"
    if live.exists():
        return {"notices": "kept by sam-history-sync"}
    status = query(STATUS_SQL)
    keys = {r["key"] for r in status}
    if keys & set(LOADING_KEYS) or "loaded_at" not in keys:
        return {"notices": "waiting for a load to finish"}
    schema = schema_of(query(SCHEMA_SQL))
    work = db_dir / "sam-notices.new"
    for leftover in (work, Path(f"{work}-journal")):
        leftover.unlink(missing_ok=True)
    con = sqlite3.connect(work, isolation_level=None)
    try:
        con.execute("PRAGMA synchronous = OFF")  # fsynced below, before it is used
        con.execute("PRAGMA cache_size = -262144")
        con.execute("BEGIN")
        for sql in schema:
            con.execute(sql)
        copy_rows(con, query)
        con.execute("DELETE FROM load_status")
        con.executemany("INSERT INTO load_status (key, value) VALUES (?, ?)",
                        [(r["key"], r["value"]) for r in query("SELECT key, value FROM load_status")])
        con.execute("INSERT INTO opportunities_fts(opportunities_fts) VALUES ('optimize')")
        con.execute("COMMIT")
        ours, theirs = local_rows(con, TOTALS_SQL), query(TOTALS_SQL)
        if ours != theirs:
            raise RuntimeError(f"the notices copy does not match D1: {ours} vs {theirs}")
        if query(STATUS_SQL) != status:
            return {"notices": "a new load started; trying again next time"}
        con.execute("INSERT INTO opportunities_fts(opportunities_fts, rank) VALUES ('integrity-check', 1)")
        if con.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("the notices copy failed SQLite's check")
    finally:
        con.close()
    fd = os.open(work, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(work, 0o644)
    os.replace(work, live)
    touch(checked)
    return {"notices": "made from D1", **ours[0]}


# --- Attachment text -----------------------------------------------------------------------------

def sync_attachments(get=r2_get, state: Path = ATTACHMENTS_STATE, db_dir: Path = DB_DIR, limit: int = MAX_BUNDLES_PER_RUN) -> dict:
    source = sqlite3.connect(f"file:{state}?mode=ro", uri=True)
    try:
        wanted = {(k or f"notices/{n}.json.gz"): u or "" for n, k, u in source.execute("SELECT notice_id, r2_key, updated_at FROM notices WHERE gz_bytes > 0 OR r2_key IS NOT NULL")}
    finally:
        source.close()
    path, checked = db_dir / "sam-attachments.sqlite", db_dir / "sam-attachments.checked"
    con = sqlite3.connect(path, isolation_level=None)
    try:
        os.chmod(path, 0o644)
        con.execute("CREATE TABLE IF NOT EXISTS objects (key TEXT PRIMARY KEY, updated_at TEXT NOT NULL, body BLOB)")
        have = dict(con.execute("SELECT key, updated_at FROM objects WHERE key <> '_status.json'"))
        todo = [k for k, u in wanted.items() if have.get(k) not in (u, WAITING_FOR_R2)]
        gone = [k for k, u in have.items() if k not in wanted and u != WAITING_FOR_R2]
        batch = todo[:limit]
        with ThreadPoolExecutor(8) as pool:
            bodies = list(pool.map(get, batch))
        if batch or gone:
            con.execute("BEGIN IMMEDIATE")
            con.executemany("DELETE FROM objects WHERE key = ?", [(k,) for k in gone])
            # A bundle R2 does not have keeps an empty row, so it is not asked for again until it changes.
            con.executemany("INSERT OR REPLACE INTO objects (key, updated_at, body) VALUES (?, ?, ?)",
                            [(k, wanted[k], b) for k, b in zip(batch, bodies)])
            con.execute("COMMIT")
        left = len(todo) - len(batch)
        if left:
            return {"attachments": "copying", "copied": len(batch), "left": left}
        if con.execute("SELECT 1 FROM objects WHERE key = '_status.json'").fetchone() is None:
            status_raw = get("_status.json")
            if status_raw is None:
                raise RuntimeError("no _status.json in R2")
            con.execute("INSERT OR REPLACE INTO objects (key, updated_at, body) VALUES ('_status.json', '', ?)", (status_raw,))
    finally:
        con.close()
    touch(checked)
    return {"attachments": "updated" if batch or gone else "current", "copied": len(batch), "removed": len(gone), "bundles": len(wanted)}


def main() -> int:
    DB_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(DB_DIR.parent / ".sam-notices-copy.lock", "w")  # noqa: SIM115 - held until exit
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(json.dumps({"skipped": "another copy is running"}))
        return 0
    failed = False
    for name, step in (("sam-notices", sync_notices), ("sam-attachments", sync_attachments)):
        try:
            print(json.dumps(step()), flush=True)
        except Exception as exc:  # noqa: BLE001 - one copy's trouble must not stop the other
            print(f"{name}: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        try:
            age = time.time() - (DB_DIR / f"{name}.checked").stat().st_mtime
        except FileNotFoundError:
            continue  # the first copy is still being made
        if age > ALERT_AFTER_SECONDS:
            print(f"{name}: not confirmed current for {age / 3600:.1f} hours; Cloudflare answers once it is a day and a half", file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
