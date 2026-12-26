"""sam-notices-copy.py makes and repairs the copies, and the query server serves them only while they are current."""
import asyncio
import importlib.util
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


copy = load("sam_notices_copy", ROOT / "deploy/origin/sam-notices-copy.py")


class D1:
    def __init__(self):
        self.con = sqlite3.connect(":memory:", isolation_level=None)
        self.con.executescript((ROOT / "deploy/sam-gov/schema.sql").read_text())
        self.status("loaded_at", '"1"')
        self.queries = 0

    def status(self, key, value):
        self.con.execute("INSERT OR REPLACE INTO load_status VALUES (?, ?)", (key, value))

    def add(self, i, title="pump", h="h1", latest=1):
        self.con.execute("DELETE FROM opportunities WHERE notice_id = ?", (f"n{i}",))
        self.con.execute("INSERT INTO opportunities (rowid, notice_id, title, description, is_latest, row_hash, award_amount) VALUES (?,?,?,?,?,?,?)",
                         (i, f"n{i}", title, f"text {title}", latest, h, 5))

    def query(self, sql, params=None):
        self.queries += 1
        cur = self.con.execute(sql, params or [])
        return [dict(zip([d[0] for d in cur.description], r)) for r in cur]


def dump(con):
    return (con.execute("SELECT * FROM opportunities ORDER BY rowid").fetchall(),
            con.execute("SELECT * FROM load_status ORDER BY key").fetchall(),
            con.execute("SELECT rowid FROM opportunities_fts WHERE opportunities_fts MATCH 'pump' ORDER BY rowid").fetchall(),
            sorted(r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('index','trigger')")))


def test_the_first_notices_copy_is_exact_and_later_ones_are_left_to_the_sync(tmp_path, monkeypatch):
    monkeypatch.setattr(copy, "ROW_PAGE", 5)
    d1 = D1()
    for i in range(1, 31, 2):
        d1.add(i)
    assert copy.sync_notices(d1.query, tmp_path)["n"] == 15
    assert dump(sqlite3.connect(tmp_path / "sam-notices.sqlite")) == dump(d1.con)
    d1.queries = 0
    d1.add(40)
    assert copy.sync_notices(d1.query, tmp_path) == {"notices": "kept by sam-history-sync"}
    assert d1.queries == 0


def test_no_first_notices_copy_while_a_load_runs_or_totals_differ(tmp_path):
    d1 = D1()
    d1.add(1)
    d1.status("loading_started_at", '"x"')
    assert "waiting" in copy.sync_notices(d1.query, tmp_path)["notices"]
    d1.con.execute("DELETE FROM load_status WHERE key = 'loading_started_at'")

    def wrong_totals(sql, params=None):
        rows = d1.query(sql, params)
        return [{**rows[0], "n": 99}] if sql == copy.TOTALS_SQL else rows

    with pytest.raises(RuntimeError, match="does not match"):
        copy.sync_notices(wrong_totals, tmp_path)
    assert not (tmp_path / "sam-notices.sqlite").exists()


def attachments_state(path, rows):
    con = sqlite3.connect(path)
    con.execute("DROP TABLE IF EXISTS notices")
    con.execute("CREATE TABLE notices (notice_id TEXT, r2_key TEXT, updated_at TEXT, gz_bytes INTEGER)")
    con.executemany("INSERT INTO notices VALUES (?, ?, ?, 9)", rows)
    con.commit()
    con.close()


def test_attachments_copy_follows_changes_and_writes_the_status_last(tmp_path):
    state = tmp_path / "state.sqlite"
    r2 = {"_status.json": b'{"changed_at":1}', "notices/a.json.gz": b"A", "notices/b.json.gz": b"B"}
    attachments_state(state, [("a", None, "1"), ("b", None, "1"), ("c", None, "1")])

    def objects():
        return dict(sqlite3.connect(tmp_path / "sam-attachments.sqlite").execute("SELECT key, body FROM objects"))

    assert copy.sync_attachments(r2.get, state, tmp_path, limit=2)["left"] == 1
    assert "_status.json" not in objects() and not (tmp_path / "sam-attachments.checked").exists()
    copy.sync_attachments(r2.get, state, tmp_path)
    assert objects() == {**r2, "notices/c.json.gz": None}
    # Nothing missing: no question to Cloudflare at all, so its outage cannot make this copy look old.
    copy.sync_attachments(lambda key: pytest.fail(key), state, tmp_path)
    con = sqlite3.connect(tmp_path / "sam-attachments.sqlite")
    con.execute("INSERT INTO objects VALUES ('notices/new.json.gz', ?, 'N')", (copy.WAITING_FOR_R2,))
    con.commit()
    r2["notices/a.json.gz"] = b"A2"
    attachments_state(state, [("a", None, "2"), ("c", None, "1")])
    copy.sync_attachments(r2.get, state, tmp_path)
    assert objects() == {"_status.json": b'{"changed_at":1}', "notices/a.json.gz": b"A2", "notices/c.json.gz": None,
                         "notices/new.json.gz": "N"}


def test_the_attachments_job_and_the_repair_job_agree_on_the_waiting_mark():
    text = (ROOT / "deploy/origin/sam-attachments/sync.py").read_text()
    assert f'WAITING_FOR_R2 = "{copy.WAITING_FOR_R2}"' in text


def test_server_answers_from_the_copies_only_while_current(tmp_path, monkeypatch):
    pytest.importorskip("starlette")
    srv = load("sam_history_server_copy_test", ROOT / "deploy/origin/sam-history/server.py")
    d1 = D1()
    d1.add(1)
    copy.sync_notices(d1.query, tmp_path)
    attachments_state(tmp_path / "state.sqlite", [("a", None, "1")])
    copy.sync_attachments({"_status.json": b"{}", "notices/a.json.gz": b"\x1f\x8bA"}.get, tmp_path / "state.sqlite", tmp_path)
    monkeypatch.setattr(srv, "NOTICES_DB_PATH", str(tmp_path / "sam-notices.sqlite"))
    monkeypatch.setattr(srv, "ATTACHMENTS_DB_PATH", str(tmp_path / "sam-attachments.sqlite"))

    def call(method, path, body=b""):
        out = {}

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(m):
            out["status"] = m.get("status", out.get("status"))
            out["body"] = out.get("body", b"") + m.get("body", b"")

        asyncio.run(srv.app({"type": "http", "method": method, "path": path, "raw_path": path.encode(), "query_string": b"",
                             "headers": [], "http_version": "1.1", "scheme": "http", "server": ("x", 1), "client": None, "root_path": ""}, receive, send))
        return out["status"], out["body"]

    def ask(sql):
        return call("POST", "/notices/query", json.dumps({"sql": sql}).encode())

    status, body = ask("SELECT o.title FROM opportunities_fts JOIN opportunities o ON o.rowid = opportunities_fts.rowid WHERE opportunities_fts MATCH 'pump'")
    assert (status, json.loads(body)) == (200, {"results": [{"title": "pump"}]})
    assert ask("DELETE FROM opportunities")[0] == 400
    assert ask("SELECT * FROM copy_status")[0] == 400
    assert call("GET", "/attachments/notices/a.json.gz") == (200, b"\x1f\x8bA")
    assert call("GET", "/attachments/notices/zz.json.gz")[0] == 404
    # A new load is answered at once: the cached answer belongs to the old file.
    d1.add(1, "pump two", "h2")
    d1.status("loaded_at", '"2"')
    (tmp_path / "sam-notices.sqlite").rename(tmp_path / "old.sqlite")
    copy.sync_notices(d1.query, tmp_path)
    assert json.loads(ask("SELECT title FROM opportunities")[1]) == {"results": [{"title": "pump two"}]}
    old = time.time() - srv.COPY_MAX_AGE_SECONDS - 60
    for name in ("sam-notices", "sam-attachments"):
        os.utime(tmp_path / f"{name}.checked", (old, old))
    assert ask("SELECT title FROM opportunities")[0] == 503
    assert call("GET", "/attachments/notices/a.json.gz")[0] == 503


def test_the_copy_is_installed_routed_and_pinned():
    origin = ROOT / "deploy/origin"
    assert '"deploy/origin/sam-notices-copy.py:sam-notices-copy.py"' in (origin / "update.sh").read_text()
    gateway = (origin / "gateway.conf.template").read_text()
    assert "location = /notices/query" in gateway and "location ^~ /attachments/" in gateway
    pinned = re.findall(r'"(/var/lib/[^"]+\.sqlite)"', (origin / "ram-pin.py").read_text())
    assert {"/var/lib/sam-history/db/sam-notices.sqlite", "/var/lib/sam-history/db/sam-attachments.sqlite"} <= set(pinned)
