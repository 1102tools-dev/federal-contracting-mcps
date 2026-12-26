#!/usr/bin/env python3
"""Keeps this server's copies of the SAM.gov active notices and attachment text (sam-notices-copy.timer).

The SAM.gov Worker answers from these copies first and uses Cloudflare (D1 for notices, R2 for
attachment text) only when this server cannot answer. Both copies hold exactly what Cloudflare holds:

  sam-notices.sqlite      every table, index and trigger of the D1 notices database, same rowids, so
                          the same SQL gives the same answer. Each new load is applied to a second file
                          that replaces the first in one step, only after its totals match D1's.
  sam-attachments.sqlite  objects(key, body): the R2 bundles, byte for byte, and _status.json, written
                          last because its changed_at is what retires cached answers.

After every pass that finds a copy current, its .checked file is touched. The query server stops using a
copy whose .checked file is old, so a stuck copy is replaced by Cloudflare's answers, not served stale.
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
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
HASH_PAGE = 20_000
ROW_PAGE = 1_000
CHANGED_PAGE = 90  # D1 takes at most 100 parameters
FULL_ABOVE = 5_000  # more changed rows than this: read the table in order instead of by id
LOADING_KEYS = ("loading_started_at", "archive_loading_started_at", "load_incomplete")
MAX_BUNDLES_PER_RUN = 400  # Cloudflare's API allows 1,200 requests per 5 minutes for the whole account
ALERT_AFTER_SECONDS = 3 * 3600  # a passing Cloudflare hiccup is not a failure; a copy this old is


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


def apply_rows(con: sqlite3.Connection, query) -> dict[str, int]:
    """Makes the local rows (and, through the triggers, the keyword index) match D1's."""
    remote: dict[int, tuple[str, str]] = {}
    last = 0
    while True:
        page = query(f"SELECT rowid AS id, notice_id, row_hash FROM opportunities WHERE rowid > ? ORDER BY rowid LIMIT {HASH_PAGE}", [last])
        remote.update((r["id"], (r["notice_id"], r["row_hash"])) for r in page)
        if len(page) < HASH_PAGE:
            break
        last = page[-1]["id"]
    local = {r[0]: (r[1], r[2]) for r in con.execute("SELECT rowid, notice_id, row_hash FROM opportunities")}
    stale = [i for i, v in local.items() if remote.get(i) != v]
    wanted = sorted(i for i, v in remote.items() if local.get(i) != v)
    con.executemany("DELETE FROM opportunities WHERE rowid = ?", [(i,) for i in stale])
    if len(wanted) > FULL_ABOVE:
        need, last = set(wanted), 0
        while True:
            page = query(f"SELECT * FROM opportunities WHERE rowid > ? ORDER BY rowid LIMIT {ROW_PAGE}", [last])
            insert(con, [r for r in page if r["rowid"] in need])
            if len(page) < ROW_PAGE:
                break
            last = page[-1]["rowid"]
    else:
        for start in range(0, len(wanted), CHANGED_PAGE):
            ids = wanted[start:start + CHANGED_PAGE]
            insert(con, query(f"SELECT * FROM opportunities WHERE rowid IN ({', '.join('?' * len(ids))})", ids))
    return {"removed": len(stale), "written": len(wanted)}


def sync_notices(query=d1_query, db_dir: Path = DB_DIR) -> dict:
    live, checked = db_dir / "sam-notices.sqlite", db_dir / "sam-notices.checked"
    status = query(STATUS_SQL)
    keys = {r["key"] for r in status}
    if keys & set(LOADING_KEYS) or "loaded_at" not in keys:
        return {"notices": "waiting for a load to finish"}
    schema = schema_of(query(SCHEMA_SQL))
    stamp = json.dumps([status, schema], separators=(",", ":"))
    current = None
    if live.exists():
        con = sqlite3.connect(f"file:{live}?mode=ro", uri=True)
        try:
            current = con.execute("SELECT value FROM copy_status WHERE key = 'stamp'").fetchone()[0]
        finally:
            con.close()
    if current == stamp:
        touch(checked)
        return {"notices": "current"}

    work = db_dir / "sam-notices.new"
    for leftover in (work, Path(f"{work}-journal")):
        leftover.unlink(missing_ok=True)
    same_schema = current is not None and json.loads(current)[1] == schema
    if same_schema:
        shutil.copyfile(live, work)
    con = sqlite3.connect(work, isolation_level=None)
    try:
        con.execute("PRAGMA synchronous = OFF")  # fsynced below, before it is used
        con.execute("PRAGMA cache_size = -262144")
        con.execute("BEGIN")
        if not same_schema:
            for sql in schema:
                con.execute(sql)
            con.execute("CREATE TABLE copy_status (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        changes = apply_rows(con, query)
        con.execute("DELETE FROM load_status")
        con.executemany("INSERT INTO load_status (key, value) VALUES (?, ?)",
                        [(r["key"], r["value"]) for r in query("SELECT key, value FROM load_status")])
        con.execute("INSERT OR REPLACE INTO copy_status (key, value) VALUES ('stamp', ?)", (stamp,))
        if not same_schema:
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
    return {"notices": "updated", **changes, **ours[0]}


# --- Attachment text -----------------------------------------------------------------------------

def sync_attachments(get=r2_get, state: Path = ATTACHMENTS_STATE, db_dir: Path = DB_DIR, limit: int = MAX_BUNDLES_PER_RUN) -> dict:
    status_raw = get("_status.json")
    if status_raw is None:
        raise RuntimeError("no _status.json in R2")
    source = sqlite3.connect(f"file:{state}?mode=ro", uri=True)
    try:
        wanted = {(k or f"notices/{n}.json.gz"): u or "" for n, k, u in source.execute("SELECT notice_id, r2_key, updated_at FROM notices WHERE gz_bytes > 0")}
    finally:
        source.close()
    path, checked = db_dir / "sam-attachments.sqlite", db_dir / "sam-attachments.checked"
    con = sqlite3.connect(path, isolation_level=None)
    try:
        os.chmod(path, 0o644)
        con.execute("CREATE TABLE IF NOT EXISTS objects (key TEXT PRIMARY KEY, updated_at TEXT NOT NULL, body BLOB)")
        have = dict(con.execute("SELECT key, updated_at FROM objects WHERE key <> '_status.json'"))
        todo = [k for k, u in wanted.items() if have.get(k) != u]
        gone = [k for k in have if k not in wanted]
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
        row = con.execute("SELECT body FROM objects WHERE key = '_status.json'").fetchone()
        if row is None or row[0] != status_raw:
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
            print(f"{name}: not confirmed current for {age / 3600:.1f} hours; Cloudflare answers instead", file=sys.stderr)
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
