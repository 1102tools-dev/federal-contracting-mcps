"""sam_attachments_index.py builds the search index over attachment text and keeps it in step; the query server answers from it."""
import asyncio
import gzip
import importlib.util
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

from test_sam_attachments_queue import _load as load_job

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "deploy/sam-gov/test/fixtures/attachment-index"  # the Worker's own tests search it


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


index = load("sam_attachments_index", ROOT / "deploy/origin/sam_attachments_index.py")
A, B, C, D, E = (letter * 32 for letter in "abcde")


class Served:
    """The served bundles, and the index beside them."""

    def __init__(self, folder):
        self.path, self.live, self.building = folder / "sam-attachments.sqlite", folder / f"{index.NAME}.sqlite", folder / f"{index.NAME}.building"
        self.clock = 0
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE objects (key TEXT PRIMARY KEY, updated_at TEXT, body BLOB)")
            db.execute("INSERT INTO objects VALUES ('_status.json', '', x'7b7d')")

    def put(self, notice, *files, body=None):
        self.clock += 1
        body = body or gzip.compress(json.dumps({"files": [{"filename": name, "status": "ok", "text": text} for name, text in files]}).encode())
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT OR REPLACE INTO objects VALUES (?, ?, ?)", (f"notices/{notice}.json.gz", f"2026-12-30T00:00:{self.clock:02}", body))

    def drop(self, notice):
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM objects WHERE key = ?", (f"notices/{notice}.json.gz",))

    def update(self, **options):
        return index.update(self.path, **{"budget_s": 60, **options})

    def find(self, words):
        db = index.connect(self.live)
        try:
            return sorted(db.execute("SELECT DISTINCT nf.notice_id, nf.file FROM passages_fts f JOIN notice_files nf ON nf.text_id = f.rowid >> 16 "
                                     "WHERE passages_fts MATCH ?", (words,)).fetchall())
        finally:
            db.close()

    def check(self):
        """Every word of every passage is in the index, and nothing else is."""
        db = index.connect(self.live, write=True)
        try:
            db.execute("INSERT INTO passages_fts (passages_fts, rank) VALUES ('integrity-check', 1)")
            assert db.execute("SELECT count(*) FROM passages WHERE id >> 16 NOT IN (SELECT id FROM texts)").fetchone() == (0,)
            assert db.execute("SELECT count(*) FROM texts WHERE id NOT IN (SELECT text_id FROM notice_files WHERE text_id IS NOT NULL)").fetchone() == (0,)
        finally:
            db.close()


@pytest.fixture
def served(tmp_path, monkeypatch):
    monkeypatch.setattr(index, "MIN_FREE_BYTES", 0)
    return Served(tmp_path)


def test_passages_name_their_page_and_place():
    text = index.served_text("Cover \U0001f600\r\n\r\n\r\n--- Page 1 ---\n\nOne caf\u00e9.\n--- Page 2 ---\n  \n--- Page 3 ---\nThree.\n--- [Notes] ---\nEnd.")
    found = list(index.passages_of(text))
    assert [(page, words.strip()) for page, _at, _own, words in found] == [
        (None, "Cover \U0001f600"), (1, "One caf\u00e9."), (3, "Three."), (None, "--- [Notes] ---\nEnd.")]
    utf16 = text.encode("utf-16-le")
    for _page, at, own, words in found:
        assert utf16[2 * at:2 * (at + own)].decode("utf-16-le") == words


def test_a_long_page_is_cut_so_that_no_phrase_is_lost():
    text = " ".join(f"w{i}" for i in range(9000))
    found = list(index.passages_of(text))
    assert len(found) > 5 and all(len(words) <= index.PASSAGE_CHARS + index.OVERLAP_CHARS for *_, words in found)
    assert "".join(words[:own] for _page, _at, own, words in found) == text
    words = [passage.split() for *_, passage in found]
    assert all(any(f"w{i}" in passage and f"w{i + 3}" in passage for passage in words) for i in range(8996))
    assert {word for passage in words for word in passage} == set(text.split())  # no half words
    assert len(list(index.passages_of("x" * 30_000))) == 4


def test_the_index_follows_the_served_text(served):
    served.put(A, ("one.txt", "alpha bravo"), ("same.txt", "shared words"))
    served.put(B, ("same.txt", "shared words"), ("none.pdf", ""))
    assert served.update().startswith("built: 2 notices (2 texts in, 0 out), 0 failed, 0 left of 2")
    assert served.find("shared") == [(A, 1), (B, 0)] and served.find('"alpha bravo"') == [(A, 0)]
    assert not served.building.exists()
    assert served.update() == "in step: 2 notices"

    served.put(A, ("one.txt", "alpha charlie"), ("same.txt", "shared words"))  # read again or corrected
    served.put(C, ("new.txt", "delta"))
    assert served.update().startswith("updated: 2 notices (2 texts in, 1 out)")
    assert (served.find("bravo"), served.find("charlie"), served.find("delta"), served.find("shared")) == ([], [(A, 0)], [(C, 0)], [(A, 1), (B, 0)])

    served.drop(A)  # expired
    served.update()
    assert (served.find("charlie"), served.find("shared")) == ([], [(B, 0)])
    served.drop(B)
    served.update()
    assert served.find("shared") == []
    served.check()


def test_the_first_build_goes_on_where_it_stopped_and_is_served_when_whole(served):
    for letter in "abcdef":
        served.put(letter * 32, ("f.txt", f"text of {letter * 3}"))
    assert served.update(budget_s=-1) == "not updated: no time left in this run"
    asked = []
    stop = lambda after: lambda: asked.append(1) or len(asked) > after
    assert served.update(stop=stop(3)).startswith("building: 2 notices") and not served.live.exists()
    state = index.status(served.path)
    assert (state["serving"], state["notices_indexed"], state["notices_total"], state["notices_left"]) == (False, 2, 6, 4)
    served.put(A, ("f.txt", "changed meanwhile"))
    asked.clear()
    assert served.update(stop=stop(2)).startswith("building: 1 notices")
    assert served.update().startswith("built: ")
    assert len(served.find("text")) == 5 and served.find("meanwhile") == [(A, 0)]
    state = index.status(served.path)
    assert (state["serving"], state["notices_indexed"], state["files_indexed"], state["files_with_text"], state["notices_left"]) == (True, 6, 6, 6, 0)
    assert state["last_updated"] and state["mb"] is not None
    served.check()


def test_an_update_that_runs_out_of_time_is_served_as_far_as_it_came(served):
    served.put(A, ("f.txt", "first"))
    served.update()
    served.put(B, ("f.txt", "second"))
    served.put(C, ("f.txt", "third"))
    asked = []
    assert "1 left of 3" in served.update(stop=lambda: asked.append(1) or len(asked) > 2)
    assert served.find("first") and served.find("third") and not served.find("second")  # the last changed come first
    served.update()
    assert served.find("second")


def test_a_bundle_that_cannot_be_read_does_not_hold_up_the_others(served, capsys):
    served.put(A, ("f.txt", "good"))
    served.put(B, body=b"not gzip")
    assert "1 failed, 1 left of 2" in served.update()
    assert served.find("good") and "was not indexed" in capsys.readouterr().out
    served.put(B, ("f.txt", "good again"))
    served.update()
    assert len(served.find("good")) == 2


def test_an_update_that_was_killed_leaves_the_served_index_whole(served):
    served.put(A, ("f.txt", "first"))
    served.update()
    served.building.write_bytes(b"half a copy")
    served.put(B, ("f.txt", "second"))
    served.update()
    assert served.find("first") and served.find("second")
    served.check()


def test_another_version_is_built_anew_while_the_old_index_stays(served, monkeypatch):
    served.put(A, ("f.txt", "first"))
    served.put(B, ("f.txt", "second"))
    served.update()
    monkeypatch.setattr(index, "SCHEMA_VERSION", "2")
    before = served.live.read_bytes()
    asked = []
    served.update(stop=lambda: asked.append(1) or len(asked) > 2)
    assert served.live.read_bytes() == before and served.building.exists()
    assert served.update().startswith("built: ") and index.status(served.path)["serving"]


def test_too_little_disk_space_and_removal(served, monkeypatch):
    served.put(A, ("f.txt", "first"))
    monkeypatch.setattr(index, "MIN_FREE_BYTES", 10**18)
    with pytest.raises(OSError, match="GB free"):
        served.update()
    monkeypatch.setattr(index, "MIN_FREE_BYTES", 0)
    served.update()
    index.remove(served.path)
    assert [path.name for path in served.path.parent.iterdir()] == [served.path.name]


def test_the_job_updates_it_and_reports_it(served, tmp_path, monkeypatch, capsys):
    job = load_job(monkeypatch, tmp_path)
    monkeypatch.setattr(job, "SERVING_DB", served.path)
    monkeypatch.setattr(job.search_index(), "MIN_FREE_BYTES", 0)
    served.put(A, ("f.txt", "first"))
    began = job.time.time()
    monkeypatch.setattr(job, "queue_is_quiet", lambda: True)
    job.update_search_index(began)
    assert "no time left" in capsys.readouterr().out and not served.live.exists()
    monkeypatch.setattr(job, "queue_is_quiet", lambda: False)
    job.update_search_index(began - job.SEARCH_INDEX_LATEST_SECONDS - 1)
    assert "no time left" in capsys.readouterr().out
    job.update_search_index(began)
    assert "[SEARCH INDEX] built: 1 notices" in capsys.readouterr().out
    assert job.search_index_status()["serving"] and "index" in job.LOCAL_STATUS
    monkeypatch.setattr(job, "SEARCH_INDEX_MODE", "off")
    served.put(B, ("f.txt", "second"))
    job.update_search_index(began)
    assert not served.find("second") and job.search_index_status()["notices_left"] == 1
    monkeypatch.setattr(job, "SEARCH_INDEX_MODE", "remove")
    job.update_search_index(began)
    assert not served.live.exists()
    served.path.write_bytes(b"not a database")
    assert "error" in job.search_index_status()  # never ends a run


def test_the_worker_tests_search_an_index_made_by_this_code(served):
    """UPDATE_FIXTURE=1 makes it again."""
    for notice, bundle in json.loads((FIXTURE / "bundles.json").read_text()).items():
        served.put(notice, body=gzip.compress(json.dumps(bundle).encode()))
    served.update()
    path = FIXTURE / "index.sqlite"
    if os.environ.get("UPDATE_FIXTURE"):
        path.unlink(missing_ok=True)
        db = index.connect(served.live, write=True)
        db.execute("UPDATE meta SET value = '2026-12-30T00:00:00+00:00' WHERE key = 'updated_at'")
        db.execute("PRAGMA page_size = 1024")
        db.execute("VACUUM INTO ?", (str(path),))
        db.close()

    def holds(path):
        db = index.connect(path)
        try:
            return [db.execute(sql).fetchall() for sql in (
                "SELECT type, name, sql FROM sqlite_master ORDER BY 1, 2", "SELECT id, hash, chars, passages FROM texts ORDER BY id",
                "SELECT p.id, page, at, own, t.text FROM passages p JOIN passages_text t ON t.id = p.id ORDER BY p.id",
                "SELECT * FROM notice_files ORDER BY 1, 2", "SELECT notice_id FROM notices ORDER BY 1", "SELECT value FROM meta WHERE key = 'schema_version'")]
        finally:
            db.close()

    assert holds(path) == holds(served.live)


def test_the_wording_around_a_match():
    pytest.importorskip("starlette")
    srv = load("sam_history_server_wording_test", ROOT / "deploy/origin/sam-history/server.py")

    def wording(text):
        """The match is between < and >."""
        said = srv._wording(text.replace("<", srv.MATCH_OPEN).replace(">", srv.MATCH_CLOSE))
        assert said[0] in " x" and len(said) in (13, 25, 37), said
        return said[0] == "x", [said[at:at + 12] for at in range(1, len(said), 12)]

    before, after = "one two three four five six seven eight", "nine ten eleven twelve alpha beta gamma delta"
    aside, (beside, left, right) = wording(f"{before} <drone> {after}")
    assert not aside and len({beside, left, right}) == 3
    # Numbers, case, punctuation, and what is further off make no difference; nor does a second match.
    assert wording(f"Zero. One, two 3 THREE four-five six (seven) 8.1 eight: <DRONE> nine ten, eleven 12 twelve; alpha beta gamma <drone> delta more")[1][0] == beside
    assert wording(f"zero {before} <drone> {after} more")[1] == [beside, left, right]
    # One side alone is enough to share a key.
    assert wording(f"{before} <drone> other words come after it here in this one")[1][1] == left
    assert wording(f"other words come before it here in this one <drone> {after}")[1][2] == right
    # Few words on a side: only the key of both. One on the other side is not taken for it.
    assert len(wording("<drone> pilot")[1]) == 1 and wording("<drone> pilot")[1] != wording("pilot <drone>")[1]
    assert wording("")[1]

    for unticked in ("[ ] (2) Women-owned <small business> concern", "\u2610 <drone>", "\u25a1 a certified <drone>", "( ) <drone>", "____ (1) The offeror is a <drone> maker"):
        assert wording(unticked)[0], unticked
    for ticked in ("[X] (2) Women-owned <small business> concern", "\u2612 <drone>", "[ ] one two three four five <drone>", "drone() <drone>", "a drone_ is a <drone>"):
        assert not wording(ticked)[0], ticked
    for address in ("C:\\work\\<drone>\\plans", "www.<drone>.example", "help@<drone>", "<drone>@example.com", "my_<drone>"):
        assert wording(address)[0], address
    assert not wording("The end. <drone>. Next")[0]

    # Forms have lines of thousands of underscores and dots. A search holds the server's only slot, and Python, meanwhile.
    started = time.monotonic()
    for long in ("_" * 8000 + ":", "__ " + "1." * 4000 + ":", "__" + "(" * 8000, "[ " * 4000, "__" + " " * 8000 + ":"):
        srv._wording(f"{long} {srv.MATCH_OPEN}x{srv.MATCH_CLOSE} {long}")
    assert time.monotonic() - started < 1


def test_the_query_server_answers_from_it(served, tmp_path, monkeypatch):
    pytest.importorskip("starlette")
    srv = load("sam_history_server_index_test", ROOT / "deploy/origin/sam-history/server.py")
    monkeypatch.setattr(srv, "INDEX_DB_PATH", str(served.live))
    monkeypatch.setattr(srv, "NOTICES_DB_PATH", str(tmp_path / "sam-notices.sqlite"))
    monkeypatch.setattr(srv, "DB_PATH", str(tmp_path / "none.sqlite"))

    def ask(sql, *params, headers=((b"x-database", b"attachments-index"),)):
        out = {"body": b""}

        async def receive():
            return {"type": "http.request", "body": json.dumps({"sql": sql, "params": params}).encode(), "more_body": False}

        async def send(message):
            out["status"] = message.get("status", out.get("status"))
            out["body"] += message.get("body", b"")

        path = "/notices/query"
        asyncio.run(srv.app({"type": "http", "method": "POST", "path": path, "raw_path": path.encode(), "query_string": b"", "headers": list(headers),
                             "http_version": "1.1", "scheme": "http", "server": ("x", 1), "client": None, "root_path": ""}, receive, send))
        return out["status"], json.loads(out["body"])

    assert ask("SELECT 1")[0] == 503  # none yet
    text = "\U0001f600 zero trust, and Zero  Trust"
    served.put(A, ("f.txt", text), ("long.txt", "word " * 1605 + "zero trust " + "more " * 2000))
    served.update()
    assert ask("SELECT 1")[0] == 503  # no notices to filter by
    with sqlite3.connect(tmp_path / "sam-notices.sqlite") as db:
        db.executescript((ROOT / "deploy/sam-gov/schema.sql").read_text())
        db.execute("INSERT INTO opportunities (notice_id, title, is_latest, naics_code, row_hash) VALUES (?, 'x', 1, '541512', 'h')", (A,))
    (tmp_path / "sam-notices.checked").touch()

    sql = ("SELECT p.at, match_spans(highlight(passages_fts, 0, '[1102tools:<]', '[1102tools:>]'), p.own) AS spans, unpack(p.packed) AS text FROM passages_fts "
           "CROSS JOIN passages p ON p.id = passages_fts.rowid WHERE passages_fts MATCH ? ORDER BY passages_fts.rowid")
    status, answer = ask(sql, '"zero trust"')
    assert status == 200, answer
    first, *cut = answer["results"]
    utf16 = text.encode("utf-16-le")
    spans = json.loads(first["spans"])
    assert [utf16[2 * a:2 * b].decode("utf-16-le") for a, b in zip(spans[::2], spans[1::2])] == ["zero trust", "Zero  Trust"]
    # At a cut the phrase is in both passages, and counts in one.
    assert [len(json.loads(row["spans"])) for row in cut] == [0, 2]
    assert ask("SELECT o.naics_code FROM notices x JOIN opportunities o ON o.notice_id = x.notice_id") == (200, {"results": [{"naics_code": "541512"}]})

    # What tells two passages apart, for the ranking. Asked of the notices, it is a refused query, as from an older server.
    worded = "SELECT wording(snippet(passages_fts, 0, '[1102tools:<]', '[1102tools:>]', '', 64)) AS w FROM passages_fts WHERE passages_fts MATCH ?"
    status, answer = ask(worded, '"zero trust"')
    assert status == 200 and [len(row["w"]) for row in answer["results"]] == [13, 37, 25], answer
    assert ask("SELECT wording('x')", headers=()) == (400, {"error": "no such function: wording"})

    # Titles, of archived notices too once there is an archive.
    titled = "SELECT o.notice_id AS n FROM {0}_fts f CROSS JOIN {0} o ON o.rowid = +f.rowid WHERE {0}_fts MATCH '{{title}} : ' || ?"
    assert ask(titled.format("opportunities"), '("x")') == (200, {"results": [{"n": A}]})
    assert ask(titled.format("archived_opportunities"), '("hangar")')[0] == 400
    with sqlite3.connect(tmp_path / "sam-history.sqlite") as db:
        db.executescript((ROOT / "deploy/sam-gov/history-schema.sql").read_text())
        db.execute("INSERT INTO archived_opportunities (notice_id, title, posted_date, archived_on, source_file, row_hash) VALUES (?, 'Hangars', '2026-10-01', '2026-11-01', 'f', 'h')", (B,))
    monkeypatch.setattr(srv, "DB_PATH", str(tmp_path / "sam-history.sqlite"))
    assert ask(titled.format("archived_opportunities"), '("hangar")') == (200, {"results": [{"n": B}]})
    assert ask("DELETE FROM archived_opportunities_fts")[0] == 400

    # Without the header the same path is the notices', and neither reads the other's tables.
    assert ask("SELECT count(notice_id) AS n FROM opportunities", headers=())[1] == {"results": [{"n": 1}]}
    assert ask("SELECT key FROM meta", headers=())[0] == 400

    for refused in ("DELETE FROM texts", "SELECT * FROM sqlite_master", "SELECT load_extension('x')", "PRAGMA journal_mode"):
        assert ask(refused)[0] in (400, 403), refused

    served.put(B, ("f.txt", "a zero trust note"))
    served.update()
    assert len(ask(sql, '"zero trust"')[1]["results"]) == 4  # the new file answers at once
    os.utime(served.live.with_suffix(".checked"), (0, 0))
    assert ask("SELECT 1")[0] == 503  # not kept up
