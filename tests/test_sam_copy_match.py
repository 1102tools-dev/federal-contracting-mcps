"""sam-copy-match.py: cheap questions first, waits for unfinished loads, repairs the backup, alerts only when it stays wrong."""
import datetime as dt
import hashlib
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sam_copy_match", ROOT / "deploy/origin/sam-copy-match.py")
match = importlib.util.module_from_spec(spec)
spec.loader.exec_module(match)
T0 = dt.datetime(2026, 12, 27, 6, 50, tzinfo=dt.timezone.utc)


class Side:
    def __init__(self, sql):
        self.con, self.asked = sqlite3.connect(":memory:"), []
        self.con.executescript(sql)

    def query(self, sql, params=None):
        self.asked.append(sql)
        cur = self.con.execute(sql, params or [])
        return [dict(zip([d[0] for d in cur.description], r)) for r in cur] if cur.description else []

    def status(self, **kv):
        for k, v in kv.items():
            self.con.execute("INSERT OR REPLACE INTO load_status VALUES (?, ?)", (k, json.dumps(v)))

    def add(self, i, text="x"):
        self.con.execute("INSERT INTO opportunities (notice_id, title, row_hash) VALUES (?, ?, ?)",
                         (f"n{i}", text, hashlib.sha256(f"{i}{text}".encode()).hexdigest()))


class Cloud(Side):
    r2: dict = {}

    def checksums(self):
        self.asked.append("LIST")
        return {k: hashlib.md5(v).hexdigest() for k, v in self.r2.items()}

    def upload(self, key, body):
        self.r2[key] = body


@pytest.fixture
def sides(tmp_path, monkeypatch):
    monkeypatch.setattr(match, "attachments_running", lambda: False)
    schema = (ROOT / "deploy/sam-gov/schema.sql").read_text()
    here, cloud = Side(schema), Cloud(schema)
    for order, side in ((range(50), here), (reversed(range(50)), cloud)):  # rows in another order still match
        for i in order:
            side.add(i)
        side.status(source_sha256="s1", file_date="2026-12-27", archive_loaded_stamp=["a", None])
    here.status(loaded_at="here")
    cloud.status(loaded_at="there")
    files = Side("CREATE TABLE objects (key TEXT PRIMARY KEY, updated_at TEXT, body BLOB)")
    files.con.executemany("INSERT INTO objects VALUES (?, ?, ?)", [
        ("_status.json", "", b'{"changed_at": 1}'), ("notices/a.json.gz", "1", b"A"), ("notices/none.json.gz", "1", None),
        ("notices/new.json.gz", match.WAITING_FOR_R2, b"N")])
    cloud.r2 = {"_status.json": b"other", "notices/a.json.gz": b"A"}

    def run(hours=0):
        here.asked, cloud.asked = [], []
        code = match.run(here.query, files.query, cloud, tmp_path / "r.json", T0 + dt.timedelta(hours=hours))
        return code, json.loads((tmp_path / "r.json").read_text())
    return here, cloud, files, run


def test_a_match_is_one_fingerprint_and_then_one_small_question(sides):
    _here, cloud, _files, run = sides
    code, out = run()
    assert code == 0 and out["notices"]["state"] == out["attachments"]["state"] == "match"
    assert out["notices"]["notices"] == 50 and out["attachments"]["attachments"] == 1
    assert match.HASHES_SQL not in cloud.asked
    code, out = run(2)
    assert code == 0 and cloud.asked == [match.STAMPS_SQL] and out["matched_at"] == out["checked_at"]


def test_an_unfinished_or_older_load_is_waited_for_then_alerts(sides):
    here, cloud, _files, run = sides
    run()
    here.status(source_sha256="s2", loaded_at="here2")
    code, out = run(2)
    assert code == 0 and out["notices"]["state"] == "waiting" and match.FINGERPRINT_SQL not in cloud.asked
    cloud.status(source_sha256="s2", loading_started_at="x")
    code, out = run(4)
    assert (code, out["notices"]["why"]) == (0, "Cloudflare is still loading")
    assert run(10)[0] == 1
    cloud.con.execute("DELETE FROM load_status WHERE key = 'loading_started_at'")
    cloud.status(loaded_at="there2")
    code, out = run(12)
    assert code == 0 and out["notices"]["state"] == "match"


@pytest.mark.parametrize("damage", ["DELETE FROM opportunities WHERE notice_id = 'n7'",
                                    "UPDATE opportunities SET row_hash = replace(row_hash, '0', '1') WHERE notice_id = 'n7'"])
def test_a_difference_is_found_and_cloudflare_is_asked_to_load_again(sides, damage):
    _here, cloud, _files, run = sides
    cloud.con.execute(damage)
    code, out = run()
    assert code == 0 and out["notices"]["state"] == "repairing" and out["notices"]["examples"] == ["n7"]
    assert run(2)[1]["notices"]["state"] == "repairing"
    # The D1 loader skips a file it already has; the changed hash is what makes it load this one again.
    assert cloud.query("SELECT value FROM load_status WHERE key = 'source_sha256'")[0]["value"] == json.dumps(match.RELOAD)


def test_attachments_missing_on_cloudflare_are_uploaded(sides):
    _here, cloud, _files, run = sides
    cloud.r2["notices/a.json.gz"] = b"old"
    assert run()[1]["attachments"]["state"] == "repairing"
    assert cloud.r2["notices/a.json.gz"] == b"A" and "notices/new.json.gz" not in cloud.r2
    assert run(2)[1]["attachments"]["state"] == "match"


def test_cloudflare_being_unreachable_is_not_a_match(sides):
    _here, cloud, _files, run = sides
    run()
    cloud.query = lambda *_a: (_ for _ in ()).throw(OSError("down"))
    code, out = run(2)
    assert code == 0 and "could not finish" in out["notices"]["why"]
    assert run(10)[0] == 1


def test_it_is_installed():
    assert '"deploy/origin/sam-copy-match.py:sam-copy-match.py"' in (ROOT / "deploy/origin/update.sh").read_text()
