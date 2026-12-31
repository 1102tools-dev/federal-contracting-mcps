"""Reading stored Word and Excel files again with attachment_reader.py (deploy/origin/sam-attachments/sync.py): whole runs of
the job against a made-up SAM.gov, with the real reader.

Needs pymupdf, python-docx, openpyxl, olefile, xlrd and httpx. No network."""
from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import importlib.util
import io
import json
import re
import sqlite3
import types
import zipfile
from pathlib import Path

import pytest

for library in ("pymupdf", "docx", "openpyxl", "httpx"):
    pytest.importorskip(library)
import docx
import openpyxl
import pymupdf

from test_sam_attachments_queue import PRICING_XLS, SOW_DOC, SYNC, FakeSam, Resp, _bundle, _days_ago, _rid, _setup_run

A, B, C, D, NEW = "a" * 32, "b" * 32, "c" * 32, "d" * 32, "e" * 32
NOTHING = {"kind": None, "distinct_total": 0, "distinct_done": 0, "kept_old": 0, "not_downloadable": 0, "paused_until": None}


@pytest.fixture
def sync(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("SAM_ATTACHMENTS_DIR", str(tmp_path))
    spec = importlib.util.spec_from_file_location("sam_attachments_sync_reread", SYNC)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for name, value in {"SCRATCH_ROOT": tmp_path / "scratch", "SERVING_DB": tmp_path / "served.sqlite", "REBUNDLE_INTERVAL": 0.0}.items():
        monkeypatch.setattr(module, name, value)
    monkeypatch.setattr(module, "time", types.SimpleNamespace(**{k: getattr(module.time, k) for k in ("time", "monotonic")}, sleep=lambda _s: None))
    with sqlite3.connect(module.SERVING_DB) as served:
        served.execute("CREATE TABLE objects (key TEXT PRIMARY KEY, updated_at TEXT NOT NULL, body BLOB)")
    return module


def _saved(thing) -> bytes:
    out = io.BytesIO()
    thing.save(out)
    return out.getvalue()


def _word(before: str, after: str = "After the table") -> bytes:
    doc = docx.Document()
    doc.add_paragraph(before)
    table = doc.add_table(1, 2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Item", "Pump"
    doc.add_paragraph(after)
    return _saved(doc)


def _new_text(before: str) -> str:
    return f"{before}\nItem | Pump\nAfter the table"


def _old_text(before: str) -> str:
    return f"{before}\nAfter the table\nItem | Pump"


def _book() -> bytes:
    book = openpyxl.Workbook()
    for row in (["CLIN", "Site", "Accounts"], [None, "Navy Yard", 5], ["0002", "Annex", 6]):
        book.active.append(row)
    return _saved(book)


def _zip(**members: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for name, data in members.items():
            zf.writestr(name.replace("__", "."), data)
    return out.getvalue()


def _pdf(text: str) -> bytes:
    doc = pymupdf.open()
    doc.new_page().insert_textbox((50, 50, 550, 750), text * 20)
    return doc.tobytes()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Sam(FakeSam):
    """A SAM.gov whose files can be gone (answers: rid -> status of HEAD) or left out of a notice's list (hidden)."""

    def __init__(self, sync, files, notices) -> None:
        super().__init__(sync, files, notices)
        self.answers: dict[str, int] = {}
        self.hidden: set[str] = set()

    def head(self, url: str, **k):
        if status := self.answers.get(self._rid(url)):
            self.requests.append(url)
            return Resp(status)
        return super().head(url, **k)

    def get(self, url: str, **k):
        answer = super().get(url, **k)
        if url.endswith("/resources"):
            for group in answer.json()["_embedded"]["opportunityAttachmentList"]:
                group["attachments"] = [a for a in group["attachments"] if a["resourceId"] not in self.hidden]
        return answer


def _stored(sync, monkeypatch, notices: dict[str, tuple[int, list[tuple]]], *, links: set[str] = frozenset(), search=None):
    """Notices an earlier run finished: {id: (days ago, [(stored name, stored text, status, version, attachment's name, its bytes, the
    file's own bytes)])}. links: the ones whose links are recorded (the others are from before that). -> (Sam, R2, state)"""
    conn, files, rids, store = sync.init_db(), {}, {}, {}
    served = sqlite3.connect(sync.SERVING_DB)
    for nid, (days, held) in notices.items():
        entries, rids[nid] = [], []
        for name, text, status, version, attachment, sent, own in held:
            sha, rid = _sha(own), _rid(len(files) + 1)
            files[rid] = (attachment, sent)
            rids[nid].append(rid)
            pages = 1 if own.startswith(b"%PDF") else 0
            conn.execute("INSERT OR IGNORE INTO blobs (sha256, filename, ext, raw_bytes, text_chars, pdf_pages, scanned_pages, status, text_gz, extractor_version, "
                         "attempts, checked, text_rev) VALUES (?,?,?,?,?,?,0,?,?,?,1,2,?)",
                         (sha, name, Path(name).suffix.lower(), len(own), len(text), pages, status, gzip.compress(text.encode()), version, sync.TEXT_REV))
            entries.append(sync._cached_entry(name, sha, sync._blob_row(conn, sha)))
            conn.execute("INSERT INTO notice_files (notice_id, filename, sha256) VALUES (?,?,?)", (nid, name, sha))
            if nid in links:
                conn.execute("INSERT INTO notice_links VALUES (?,?,?,'[]',1)", (nid, rid, json.dumps([{"filename": name, "sha256": sha}])))
        key = f"notices/{nid}.json.gz"
        store[key] = gzip.compress(json.dumps({"notice_id": nid, "extracted_at": "2026-12-01", "files": entries, "skipped": [{"filename": "Plan.dwg", "status": "skipped_ext:.dwg"}]}).encode())
        served.execute("INSERT INTO objects VALUES (?, 'then', ?)", (key, store[key]))
        conn.execute("INSERT INTO notices (notice_id, posted_date, links_hash, files_extracted, gz_bytes, r2_key, updated_at, complete, indexed) VALUES (?,?,'h',?,1,?,'then',1,1)",
                     (nid, _days_ago(days), len(entries), key))
    conn.commit()
    served.commit()
    served.close()
    sam = Sam(sync, files, {nid: {"rids": r} for nid, r in rids.items()})
    _setup_run(sync, monkeypatch, sam, search=search, r2=store)
    return sam, store, conn


def _file(name: str, data: bytes, text: str, *, status: str = "ok", version: int | None = 2) -> tuple:
    return name, text, status, version, name, data, data


def _runs(sync, conn, times: int = 1) -> dict:
    for _ in range(times):
        conn.execute("UPDATE requeue SET next_try_at=NULL")
        conn.commit()
        status = sync.run_sync(7)
    assert not (status["last_error"] or "").startswith("circuit"), status["last_error"]
    return status


def _texts(store: dict, nid: str) -> list[str]:
    return [f["text"] for f in _bundle(store, nid)["files"]]


def _saved_texts(conn) -> list[str]:
    return [gzip.decompress(row[0]).decode() for row in conn.execute("SELECT text_gz FROM blobs_prev ORDER BY id")]


def test_which_files_are_read_again(sync) -> None:
    reason = lambda name, version, *, pages=0, tried=None, status="ok", chars=9: sync.blob_requeue_reason(name, status, chars, pages, 0, None, version, 1, tried)  # noqa: E731
    for name in ("a.docx", "A.DOCX", "x.zip/b.xlsx", "c.xlsm", "d.xls", "e.rtf", "f.doc"):
        assert [reason(name, v) for v in (None, 1, 2, 3)] == ["reader3"] * 3 + [None], name
        assert reason(name, 2, tried=3) is None and reason(name, None, tried=3) is None
        assert reason(name, 2, status="encrypted_office_file", chars=0) == "reader3"
    for name in ("b.pptx", "c.txt", "d.html", "e.zip", "f", "docx"):
        assert reason(name, 2) is None and sync.reader_of(name) == 2, name
    assert reason("a.pdf", 2) is None and sync.reader_of("a.pdf") == 3
    assert reason("really a pdf.docx", 2, pages=3) is None
    assert reason("a.docx", None, status="docx_error:BadZipFile", chars=0) == "status:docx_error:BadZipFile"  # never read at all: as before
    # The same in SQL.
    conn = sync.init_db()
    for i, (name, pages) in enumerate([("a.docx", 0), ("b.docx", 4), ("c.xls", None), ("d.pdf", 0), ("e", None)]):
        conn.execute("INSERT INTO blobs (sha256, filename, ext, pdf_pages) VALUES (?,?,?,?)", (i, name, Path(name).suffix, pages))
    for name, pages, reader in conn.execute(f"SELECT filename, pdf_pages, {sync._reader_sql()} FROM blobs"):
        assert reader == sync.reader_of(name, pages), name


def test_a_file_is_read_once_and_every_bundle_with_it_is_rebuilt(sync, monkeypatch, tmp_path: Path) -> None:
    originals = tmp_path / "originals"
    originals.mkdir()
    monkeypatch.setattr(sync, "_root_device", lambda: -1)
    monkeypatch.setattr(sync.shutil, "disk_usage", lambda _p: types.SimpleNamespace(total=1000, used=0, free=10**9))
    monkeypatch.setattr(sync, "ORIGINALS_DIR", str(originals))
    monkeypatch.setattr(sync, "ORIGINALS_CAP_BYTES", 10**9)
    shared, book, pdf = _word("Shared"), _book(), _pdf("A plain page. ")
    page = _file("Plan.pdf", pdf, "--- Page 1 ---\nAs read before")
    sam, store, conn = _stored(sync, monkeypatch, {
        A: (3, [_file("SOW.docx", shared, _old_text("Shared"), version=None), page]),
        B: (9, [_file("SOW copy.docx", shared, _old_text("Shared"), version=None), _file("Prices.xlsx", book, "=== Sheet: Sheet ===\nCLIN | Site | Accounts\nNavy Yard | 5\n0002 | Annex | 6")]),
        C: (20, [page]), D: (5, [_file("Again.docx", shared, _old_text("Shared"), version=None)])}, links={B})
    before = {nid: _bundle(store, nid) for nid in (A, B, C, D)}
    status = _runs(sync, conn)
    assert sorted(sam.downloads) == ["Prices.xlsx", "SOW.docx"]
    # The notice's own page is not asked, its list only when the link is not known, and nothing for a notice whose file is done.
    assert not [u for u in sam.requests if "/v2/" in u] and [u.split("/")[-2] for u in sam.requests if u.endswith("/resources")] == [A]
    assert status["reread"] == {"kind": "word_excel", "distinct_total": 2, "distinct_done": 2, "kept_old": 0, "not_downloadable": 0, "paused_until": None}
    assert status["queue_pending"] == 0 and status["last_run_reextracted"] == 2 and status["files_to_reextract"] == 0
    assert _texts(store, A)[0] == _texts(store, B)[0] == _texts(store, D)[0] == _new_text("Shared")
    assert _texts(store, B)[1] == "=== Sheet: Sheet ===\nCLIN | Site | Accounts\n| Navy Yard | 5\n0002 | Annex | 6"
    served = {k: json.loads(gzip.decompress(b)) for k, b in sqlite3.connect(sync.SERVING_DB).execute("SELECT key, body FROM objects WHERE key LIKE 'notices/%'")}
    for nid in (A, B, C, D):
        after = _bundle(store, nid)
        assert served[f"notices/{nid}.json.gz"] == after
        assert {k: v for k, v in after.items() if k != "files"} == {k: v for k, v in before[nid].items() if k != "files"}
        for old, new in zip(before[nid]["files"], after["files"], strict=True):
            if old["filename"] == "Plan.pdf":
                assert new == old
            else:
                assert (new["extractor_version"], new["status"], new["filename"], new["sha256"]) == (3, "ok", old["filename"], old["sha256"]) and "reread_tried" not in new
    assert sorted(_saved_texts(conn)) == sorted([before[A]["files"][0]["text"], before[B]["files"][1]["text"]])
    assert sorted(p.name for p in originals.iterdir()) == sorted([_sha(shared), _sha(book)])
    # Nothing is left to do.
    asked = len(sam.requests)
    assert _runs(sync, conn)["last_run_queue_tried"] == 0 and len(sam.requests) == asked


@pytest.mark.parametrize("answer", [("", 0, 0, "parse_timeout", 3), ("", 0, 0, "worker_error:out_of_memory", 3), ("", 0, 0, "docx_error:KeyError", 3),
                                    ("", 0, 0, "no_text_extracted", 3), ("  ", 0, 0, "ok", 3), ("Half", 0, 0, "parse_timeout_partial", 3), ("Cut", 0, 0, "ok_cut", 3)])
def test_a_failed_reading_keeps_the_text(sync, monkeypatch, answer) -> None:
    data, old = _word("Work"), _old_text("Work")
    sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("SOW.docx", data, old)]), B: (4, [_file("SOW.docx", data, old)])})
    before = _bundle(store, A)["files"][0]
    monkeypatch.setattr(sync.attachment_reader(), "read", lambda *_a, **_k: answer)
    status = _runs(sync, conn, 3)
    assert status["ok"] is False and "days behind" in status["last_error"]  # only that nothing new was posted here
    assert sam.downloads == ["SOW.docx"]  # once, also over three runs
    assert status["reread"] == {**NOTHING, "kind": "word_excel", "distinct_total": 1, "distinct_done": 1, "kept_old": 1}
    # As it was, and marked as not waiting any more.
    assert _bundle(store, A)["files"][0] == _bundle(store, B)["files"][0] == {**before, "reread_tried": 3}
    assert before["extractor_version"] == 2 and before["text"] == old and _saved_texts(conn) == []


def test_a_file_sam_gov_no_longer_gives_keeps_its_text(sync, monkeypatch) -> None:
    words = {name: _word(name) for name in ("Broken link", "Restricted", "Removed", "Elsewhere", "Nowhere", "Changed")}
    held = lambda name: _file(f"{name}.docx", words[name], _old_text(name))  # noqa: E731
    sam, store, conn = _stored(sync, monkeypatch, {
        A: (3, [held(n) for n in ("Broken link", "Restricted", "Removed", "Elsewhere", "Nowhere", "Changed")]),
        B: (9, [held("Elsewhere"), held("Nowhere")])})
    sam.answers = {_rid(1): 400, _rid(2): 403, _rid(4): 404, _rid(5): 404}
    sam.hidden = {_rid(3), _rid(8)}
    sam.files[_rid(6)] = ("Changed.docx", _word("Something else"))
    before = _bundle(store, A)["files"]
    status = _runs(sync, conn)
    # Elsewhere: the other notice still has it. Nowhere: neither does.
    assert status["reread"] == {**NOTHING, "kind": "word_excel", "distinct_total": 6, "distinct_done": 6, "not_downloadable": 5}
    after = _bundle(store, A)["files"]
    assert [f["filename"] for f in after] == [f["filename"] for f in before]
    for old, new in zip(before, after, strict=True):
        if old["filename"] == "Elsewhere.docx":
            assert new["text"] == _new_text("Elsewhere") and new["extractor_version"] == 3
        else:
            assert new == {**old, "reread_tried": 3}
    assert _bundle(store, B)["files"][1]["reread_tried"] == 3
    asked = len(sam.requests)
    assert _runs(sync, conn, 2)["queue_pending"] == 0 and len(sam.requests) == asked


def test_a_link_that_fails_for_now_is_asked_again_and_given_up_in_the_end(sync, monkeypatch) -> None:
    good, bad = _word("Good"), _word("Bad")
    sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("Good.docx", good, _old_text("Good")), _file("Bad.docx", bad, _old_text("Bad"))])}, links={A})
    sam.answers = {_rid(2): 500}
    status = _runs(sync, conn)
    assert status["reread"]["distinct_done"] == 1 and status["queue_pending"] == 1
    assert _texts(store, A) == [_new_text("Good"), _old_text("Bad")] and "reread_tried" not in _bundle(store, A)["files"][1]
    assert _runs(sync, conn, sync.MAX_QUEUE_IDLE_ATTEMPTS - 1)["reread"]["not_downloadable"] == 0
    status = _runs(sync, conn)
    assert status["reread"]["not_downloadable"] == 1 and status["queue_pending"] == 0 and sam.downloads == ["Good.docx"]
    assert _texts(store, A) == [_new_text("Good"), _old_text("Bad")] and _bundle(store, A)["files"][1]["reread_tried"] == 3


def test_new_notices_first_then_unfinished_then_newest_within_the_budget(sync, monkeypatch) -> None:
    fresh = _word("Fresh")
    opp = {"noticeId": NEW, "resourceLinks": [sync.public_download_url(_rid(90))], "postedDate": _days_ago(0)}
    sam, store, conn = _stored(sync, monkeypatch, {n: (days, [_file(f"{days}.docx", _word(str(days)), _old_text(str(days)))]) for n, days in ((A, 40), (B, 2), (C, 15))}, search=[opp])
    sam.files |= {_rid(90): ("Fresh.docx", fresh), _rid(91): ("Unfinished.txt", b"Text")}
    sam.notices[D] = {"rids": [_rid(91)]}
    sync.enqueue(conn, D, "transient", _days_ago(60))
    # No budget: what is new is read, and with the new reader; nothing is read again.
    monkeypatch.setattr(sync, "QUEUE_BUDGET_SECONDS", -1.0)
    status = _runs(sync, conn)
    assert sam.downloads == ["Fresh.docx"] and _texts(store, NEW) == [_new_text("Fresh")] and _bundle(store, NEW)["files"][0]["extractor_version"] == 3
    assert status["reread"] == {**NOTHING, "kind": "word_excel", "distinct_total": 3}
    # Time for two notices.
    monkeypatch.setattr(sync, "QUEUE_BUDGET_SECONDS", 3600.0)
    clock = [1_000_000.0]
    monkeypatch.setattr(sync.time, "time", lambda: clock[0])
    real = sync.fetch_link
    monkeypatch.setattr(sync, "fetch_link", lambda ctx, url, i, interval: (clock.__setitem__(0, clock[0] + 1801), real(ctx, url, i, interval))[1])
    status = _runs(sync, conn)
    assert sam.downloads[1:] == ["Unfinished.txt", "2.docx"] and status["reread"]["distinct_done"] == 1
    _runs(sync, conn)
    assert sam.downloads[3:] == ["15.docx", "40.docx"]
    assert sync.EXTRACTOR_VERSION == 2


def test_the_budget_the_pace_and_the_hours_are_as_they_were(sync, monkeypatch) -> None:
    assert (sync.QUEUE_BUDGET_SECONDS, sync.QUEUE_REQUEST_INTERVAL, sync.MAX_CONSECUTIVE_429) == (3600.0, 1.0, 3)
    unit = SYNC.parents[1].joinpath("sam-attachments-sync.service").read_text()
    assert "SAM_ATTACHMENTS_QUEUE_BUDGET_SECONDS=" not in unit and "\nEnvironment=SAM_ATTACHMENTS_QUEUE_QUIET_UTC=10:15-11:30\n" in unit and "SAM_ATTACHMENTS_REREAD" not in unit
    held = [_file(f"{i}.docx", _word(str(i)), _old_text(str(i))) for i in range(3)]
    sam, store, conn = _stored(sync, monkeypatch, {A: (3, held)}, links={A})
    paces = []
    real = sync.fetch_link
    monkeypatch.setattr(sync, "QUEUE_REQUEST_INTERVAL", 1.0)
    monkeypatch.setattr(sync, "fetch_link", lambda ctx, url, i, interval: (paces.append(interval), real(ctx, url, i, interval))[1])
    # The quiet hours begin while a notice is read: the rest of it waits, and that is no alarm.
    monkeypatch.setattr(sync, "queue_is_quiet", lambda: len(sam.downloads) >= 2)
    status = _runs(sync, conn)
    assert sam.downloads == ["0.docx", "1.docx"] and paces == [1.0, 1.0] and status["queue_pending"] == 1 and "tried none" not in status["last_error"]
    assert _texts(store, A) == [_old_text(str(i)) for i in range(3)]  # nor are bundles rebuilt then
    monkeypatch.setattr(sync, "queue_is_quiet", lambda: False)
    _runs(sync, conn)
    assert len(sam.downloads) == 3 and _texts(store, A) == [_new_text(str(i)) for i in range(3)]


def test_three_throttles_pause_reading_again(sync, monkeypatch) -> None:
    sam, _store, conn = _stored(sync, monkeypatch, {n: (i + 1, [_file(f"{i}.docx", _word(str(i)), _old_text(str(i)))]) for i, n in enumerate((A, B, C, D))})
    conn.execute("INSERT INTO notices (notice_id, posted_date, indexed) VALUES ('x', ?, 1)", (_days_ago(0),))
    sam.answers = {_rid(i): 429 for i in range(1, 5)}
    status = _runs(sync, conn)
    assert status["ok"] and status["last_run_429s"] == 3 and status["reread"]["paused_until"] and status["queue_pending"] == 4
    assert status["reread"]["distinct_done"] == status["reread"]["not_downloadable"] == 0
    asked = len(sam.requests)
    assert _runs(sync, conn, 2)["ok"] and len(sam.requests) == asked


def test_files_in_zips(sync, monkeypatch) -> None:
    one, two = _word("One"), _word("Two")
    package, outer = _zip(One__docx=one, Notes__txt=b"Notes"), _zip(Inner__zip=_zip(Two__docx=two))
    sam, store, conn = _stored(sync, monkeypatch, {
        A: (3, [("Package.zip/One.docx", _old_text("One"), "ok", 2, "Package.zip", package, one)]),
        B: (4, [("Inner.zip/Two.docx", _old_text("Two"), "ok", None, "Outer.zip", outer, two)])})  # stored without the outer zip's name
    status = _runs(sync, conn)
    assert sam.downloads == ["Package.zip", "Outer.zip"] and status["reread"]["distinct_done"] == 2 and status["reread"]["not_downloadable"] == 0
    assert [f["filename"] for f in _bundle(store, A)["files"]] == ["Package.zip/One.docx"] and _texts(store, A) == [_new_text("One")]
    assert _texts(store, B) == [_new_text("Two")]


def test_a_dropped_notice_and_one_with_another_file_to_read(sync, monkeypatch) -> None:
    sam, store, conn = _stored(sync, monkeypatch, {
        A: (3, [_file("SOW.docx", _word("A"), _old_text("A"))]),
        B: (4, [_file("SOW.docx", _word("B"), _old_text("B")), _file("Slides.pptx", b"PK broken", "", status="pptx_error:BadZipFile", version=None)])})
    conn.execute("UPDATE blobs SET checked=NULL, text_rev=NULL WHERE filename='Slides.pptx'")
    conn.execute("INSERT INTO requeue (notice_id, reason, state, version) VALUES (?, 'inactive', 'dropped', 2)", (A,))
    sam.notices[A]["archived"] = sam.notices[B]["archived"] = True
    status = _runs(sync, conn, 2)
    # Archived notices' Word files are read all the same; for other files such a notice is dropped as before.
    assert sorted(sam.downloads) == ["SOW.docx", "SOW.docx"] and status["reread"]["distinct_done"] == 2
    assert _texts(store, A) == [_new_text("A")] and _texts(store, B) == [_new_text("B"), ""]
    assert conn.execute("SELECT notice_id, reason, state FROM requeue").fetchall() == [(B, "inactive", "dropped")]


def test_the_search_does_not_download_for_it(sync, monkeypatch) -> None:
    # A notice with a new link: the old Word file comes from the cache, and is read again by the queue later.
    sam, store, conn = _stored(sync, monkeypatch, {A: (1, [_file("SOW.docx", _word("A"), _old_text("A"))])}, links={A})
    sam.files[_rid(50)] = ("More.txt", b"More")
    sam.notices[A]["rids"].append(_rid(50))
    opp = {"noticeId": A, "resourceLinks": [sync.public_download_url(_rid(1)), sync.public_download_url(_rid(50))], "postedDate": _days_ago(1)}
    _setup_run(sync, monkeypatch, sam, search=[opp], r2=store)
    _runs(sync, conn)
    assert sam.downloads == ["More.txt"] and _texts(store, A) == [_old_text("A"), "More"]
    _setup_run(sync, monkeypatch, sam, r2=store)
    _runs(sync, conn)
    assert sam.downloads == ["More.txt", "SOW.docx"] and _texts(store, A) == [_new_text("A"), "More"]


def test_which_reader_reads_a_new_file(sync, monkeypatch) -> None:
    pytest.importorskip("olefile")
    pytest.importorskip("xlrd")
    seen = []
    real = sync.attachment_reader().read
    monkeypatch.setattr(sync.attachment_reader(), "read", lambda data, name, source, **k: (seen.append((name, source)), real(data, name, source, **k))[1])
    pdf = _pdf("A plain page. ")
    rtf = rb"{\rtf1 The new date}"
    for name, data, version, words in (("a.docx", _word("Words"), 3, _new_text("Words")), ("b.xlsx", _book(), 3, "Navy Yard"), ("c.xls", PRICING_XLS, 3, "Janitorial"), ("d.doc", SOW_DOC, 3, "STATEMENT OF WORK"),
                                       ("e.rtf", rtf, 3, "The new date"), ("really rtf.doc", rtf, 3, "The new date"), ("f.pdf", pdf, 3, "A plain page."), ("really a pdf.docx", pdf, 3, "A plain page."),
                                       ("g.txt", b"Text", 2, "Text"), ("h.html", b"<p>Text</p>", 2, "<p>")):
        text, _pages, _scanned, status, reader = sync.read_file(data, name)
        assert (status, reader) == ("ok", version) and words in text, name
        assert seen == ([(name, "SAM.gov")] if version == 3 else []), name
        seen.clear()
    assert sync.attachment_reader().SOURCES["SAM.gov"].strikes is False


def test_pdfs_with_a_word_name_are_not_asked_for_again_and_again(sync, monkeypatch) -> None:
    pdf, broken = _pdf("A plain page. "), b"%PDF-1.4 broken"
    opp = {"noticeId": NEW, "resourceLinks": [sync.public_download_url(_rid(n)) for n in (1, 2)], "postedDate": _days_ago(0)}
    sam, store, conn = _stored(sync, monkeypatch, {}, search=[opp])
    sam.files |= {_rid(1): ("Page.docx", pdf), _rid(2): ("Broken.docx", broken)}
    status = _runs(sync, conn, 3)
    assert sorted(sam.downloads) == ["Broken.docx", "Page.docx"] and status["reread"] == NOTHING and status["files_to_reextract"] == 0
    assert [f["extractor_version"] for f in _bundle(store, NEW)["files"]] == [3, 3]


def test_a_workbook_too_long_is_stored_with_its_note(sync, monkeypatch) -> None:
    module = sync.attachment_reader()
    real = module.read
    monkeypatch.setattr(module, "read", lambda data, name, source, **k: real(data, name, source, limits=module.Limits(workbook_chars=48), **k))
    _sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("Prices.xlsx", _book(), "CLIN")])})
    assert _runs(sync, conn)["reread"]["kept_old"] == 0
    entry, = _bundle(store, A)["files"]
    assert entry["status"] == "ok_cut" and entry["text"].endswith("[This file is too long to be read whole. Left out: 1 row of the sheet Sheet. Open the original on SAM.gov.]")


def test_it_can_be_undone(sync, monkeypatch) -> None:
    words = {n: _word(n) for n in "abc"}
    sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("a.docx", words["a"], _old_text("a"), version=None), _file("b.docx", words["b"], _old_text("b"))]),
                                                   B: (4, [_file("a.docx", words["a"], _old_text("a"), version=None)]), C: (5, [_file("c.docx", words["c"], _old_text("c"))])})
    before = {nid: _bundle(store, nid) for nid in (A, B, C)}
    sam.answers = {_rid(4): 500}
    _runs(sync, conn)
    assert _texts(store, A) == [_new_text("a"), _new_text("b")] and _texts(store, B) == [_new_text("a")]
    asked = len(sam.requests)
    monkeypatch.setattr(sync, "REREAD_MODE", "undo")
    monkeypatch.setattr(sync, "READERS", {})
    monkeypatch.setattr(sync, "PDF_READER", 2)
    monkeypatch.setattr(sync, "NEWEST_READER", 2)
    status = _runs(sync, conn, 2)
    assert {nid: _bundle(store, nid) for nid in (A, B, C)} == before and len(sam.requests) == asked
    assert status["reread"] == NOTHING and status["queue_pending"] == 0 and status["retouch"]["bundles_done"] == status["retouch"]["bundles_total"]
    # The mode as the unit would set it.
    monkeypatch.setenv("SAM_ATTACHMENTS_REREAD", "undo")
    spec = importlib.util.spec_from_file_location("sam_attachments_sync_undo", SYNC)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert (module.READERS, module.PDF_READER, module.NEWEST_READER, module.reader_of("a.docx"), module.reader_of("a.pdf")) == ({}, 2, 2, 2, 2)
    assert module.init_db().execute(f"SELECT DISTINCT {module._reader_sql()} FROM blobs").fetchall() == [(2,)]


def test_undoing_the_corrections_leaves_text_read_again(sync, monkeypatch) -> None:
    _sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("a.docx", _word("The of\ufb01ce"), "The of\ufb01ce", version=None)])})
    conn.execute("UPDATE blobs SET text_rev=NULL")
    assert sync.retouch_blob(conn, conn.execute("SELECT sha256 FROM blobs").fetchone()[0])[2] == ["joined_letters"]
    _runs(sync, conn)
    assert _texts(store, A) == [_new_text("The office")]
    monkeypatch.setattr(sync, "RETOUCH_MODE", "undo")
    _runs(sync, conn)
    assert _texts(store, A) == [_new_text("The office")]


@pytest.mark.parametrize("corrected_first", [True, False])
def test_corrected_and_read_again_and_both_undone(sync, monkeypatch, corrected_first) -> None:
    raw, fixed = _old_text("The of\ufb01ce"), _old_text("The office")
    sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("a.docx", _word("The of\ufb01ce"), raw)])})
    conn.execute("UPDATE blobs SET text_rev=NULL")
    conn.commit()
    if corrected_first:  # a run that corrects the text but has no time to read it again
        with monkeypatch.context() as m:
            m.setattr(sync, "QUEUE_BUDGET_SECONDS", -1.0)
            _runs(sync, conn)
        assert _texts(store, A) == [fixed] and _bundle(store, A)["files"][0]["extractor_version"] == 2
    _runs(sync, conn)
    entry, = _bundle(store, A)["files"]
    assert (entry["text"], entry["extractor_version"]) == (_new_text("The office"), 3)
    assert _saved_texts(conn) == ([raw, fixed] if corrected_first else [raw])
    monkeypatch.setattr(sync, "REREAD_MODE", "undo")
    monkeypatch.setattr(sync, "READERS", {})
    monkeypatch.setattr(sync, "PDF_READER", 2)
    monkeypatch.setattr(sync, "NEWEST_READER", 2)
    # Only the new reading: the corrected text of the older reader. Both: the text as it was first read.
    _runs(sync, conn, 2)
    entry, = _bundle(store, A)["files"]
    assert (entry["text"], entry["extractor_version"]) == (fixed, 2)
    monkeypatch.setattr(sync, "RETOUCH_MODE", "undo")
    _runs(sync, conn, 2)
    assert _texts(store, A) == [raw] and len(sam.downloads) == 1


def test_both_undone_at_once(sync, monkeypatch) -> None:
    raw = _old_text("The of\ufb01ce")
    _sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("a.docx", _word("The of\ufb01ce"), raw)])})
    conn.execute("UPDATE blobs SET text_rev=NULL")
    assert sync.retouch_blob(conn, conn.execute("SELECT sha256 FROM blobs").fetchone()[0])[2] == ["joined_letters"]
    _runs(sync, conn)
    assert _texts(store, A) == [_new_text("The office")]
    for name, value in {"REREAD_MODE": "undo", "READERS": {}, "PDF_READER": 2, "NEWEST_READER": 2, "RETOUCH_MODE": "undo"}.items():
        monkeypatch.setattr(sync, name, value)
    _runs(sync, conn)
    assert _texts(store, A) == [raw]


def test_the_queue_and_the_corrections_leave_each_other_their_time(sync, monkeypatch) -> None:
    order, now = [], [1_000_000.0]
    monkeypatch.setattr(sync.time, "time", lambda: now[0])
    _sam, _store, conn = _stored(sync, monkeypatch, {A: (3, [_file("a.docx", _word("One"), _old_text("One"))])}, search=[])
    search = sync.fetch_window_notices
    monkeypatch.setattr(sync, "fetch_window_notices", lambda *a: (order.append("new"), search(*a))[1])
    monkeypatch.setattr(sync, "run_queue", lambda _ctx, budget: (order.append(("queue", budget)), now.__setitem__(0, now[0] + budget)))
    monkeypatch.setattr(sync, "retouch_stored", lambda _ctx, deadline: order.append(("text", deadline - now[0])))
    _runs(sync, conn)
    # The queue used its whole hour; the corrections still have their quarter of one.
    assert order == ["new", ("queue", 3600.0), ("text", 900)]


def test_a_run_without_the_reader_changes_nothing(sync, monkeypatch, tmp_path: Path) -> None:
    alone = tmp_path / "alone" / "sync.py"
    alone.parent.mkdir()
    alone.write_text(SYNC.read_text())
    spec = importlib.util.spec_from_file_location("sam_attachments_sync_alone", alone)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with pytest.raises(SystemExit, match="attachment_reader.py: not found"):
        module.run_sync(7)
    assert not (tmp_path / "state.sqlite").exists()
    # The Grants.gov job loads this file and never needs it.
    assert re.search(r"\n    if NEWEST_READER > EXTRACTOR_VERSION:\n        attachment_reader\(\)", SYNC.read_text())


# --- When the older text stays, and the repair of what was read before ------------


def _sheets(**sheets) -> bytes:
    book = openpyxl.Workbook()
    book.remove(book.active)
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(row)
    return _saved(book)


def _marked(stays: str, struck: str) -> bytes:
    doc = docx.Document()
    doc.add_paragraph(stays).add_run(struck).font.strike = True
    return _saved(doc)


def _limited(sync, monkeypatch, chars: int) -> None:
    module = sync.attachment_reader()
    real = module.read
    monkeypatch.setattr(module, "read", lambda data, name, source, **k: real(data, name, source, limits=module.Limits(workbook_chars=chars), **k))


def test_what_counts_as_lost_wording(sync) -> None:
    lost = sync.lost_wording
    many = " ".join(f"word{chr(97 + i % 26)}{chr(97 + i // 26)}" for i in range(100))
    assert lost(many, many) is None and lost(f"{many} {many}", many) is None  # a merged cell that came more than once
    assert lost(many, many.rsplit(" ", 2)[0]) is None  # two in a hundred
    assert lost(many, many.rsplit(" ", 3)[0]) == "3 of 100 words"
    assert lost("The of\ufb01ce is data driven", "the office is data-driven") is None
    assert lost("fourteen days", "four-\nteen days") is None
    assert lost("Due\n=== Text boxes, content controls and nested tables ===\nMay", "Due\nMay") is None
    assert lost("=== Sheet: A ===\nPump | 0.25\n... [truncated >1,000 rows]", "=== Sheet: A ===\nPump | 25%") is None
    assert lost("=== Sheet: A ===\nPump\n\n=== Sheet: B ===\nPump", "=== Sheet: A ===\nPump") == "1 sheet"
    assert lost("Rate 14", "Rate") == "1 of 2 words"


def test_a_reading_that_lacks_wording_does_not_replace_the_older_text(sync, monkeypatch) -> None:
    data, old = _word("Work"), _old_text("Work") + "\nand some wording this reading has lost"
    _sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("SOW.docx", data, old)])})
    assert _runs(sync, conn, 2)["reread"]["kept_old"] == 1
    assert _texts(store, A) == [old] and _saved_texts(conn) == []


def test_struck_wording_is_not_lost_wording(sync, monkeypatch) -> None:
    marked = _marked("Offers are due July 3", " or on some much earlier day")
    old = "Offers are due July 3 or on some much earlier day"
    _sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("a.docx", marked, old), _file("b.docx", _marked("Bids are due", " today"), "Bids are due today and signed by an officer")])})
    assert _runs(sync, conn)["reread"]["kept_old"] == 1
    assert _texts(store, A) == [f"{sync.attachment_reader().STRUCK_FILE}\nOffers are due July 3", "Bids are due today and signed by an officer"]


def test_a_file_without_text_before_and_after_gets_its_true_status(sync, monkeypatch) -> None:
    _sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("Map.docx", _word_without_text(), "", status="ok", version=None)])})
    assert _runs(sync, conn)["reread"]["kept_old"] == 0
    assert _bundle(store, A)["files"][0]["status"] == "no_text_extracted"


def _word_without_text() -> bytes:
    return _saved(docx.Document())


def _read_before(sync, monkeypatch, tmp_path: Path, files: dict[str, tuple[bytes, str, str, str]], *, kept=None):
    """A state in which the new reader read files before the repair existed: {name: (its bytes, older text, the text it
    has now, status)}, all in notice A. kept: the names whose originals are kept (all)."""
    folder = tmp_path / "originals"
    folder.mkdir()
    monkeypatch.setattr(sync, "ORIGINALS_DIR", str(folder))
    monkeypatch.setattr(sync, "ORIGINALS_CAP_BYTES", 10**9)
    monkeypatch.setattr(sync, "_root_device", lambda: -1)
    sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file(name, data, now, status=status, version=3) for name, (data, _old, now, status) in files.items()])})
    for name, (data, old, _now, _status) in files.items():
        if old is not None:
            conn.execute("INSERT INTO blobs_prev (saved_at, sha256, filename, ext, text_chars, status, text_gz, extractor_version) VALUES (?,?,?,?,?,'ok',?,2)",
                         (sync._now_iso(), _sha(data), name, Path(name).suffix, len(old), gzip.compress(old.encode())))
        if kept is None or name in kept:
            (folder / _sha(data)).write_bytes(data)
    conn.execute("UPDATE blobs SET tried=3, reread='done'")
    conn.commit()
    return sam, store, conn


LONG = {"Items": [[f"Item {i}", i] for i in range(300)], "Units": [["Each"], ["Box"]]}
LONG_OLD = "=== Sheet: Items ===\nItem 0 | 0\n\n=== Sheet: Units ===\nEach\nBox"
LONG_NOW = "=== Sheet: Items ===\nItem 0 | 0\nItem 1 | 1\n\n[This file is too long to be read whole. Left out: 298 rows of the sheet Items; 2 rows of the sheet Units. Open the original on SAM.gov.]"


def test_the_repair_reads_kept_originals_and_downloads_nothing(sync, monkeypatch, tmp_path: Path, capsys) -> None:
    good = _word("Good")
    sam, store, conn = _read_before(sync, monkeypatch, tmp_path, {
        "Prices.xlsx": (_sheets(**LONG), LONG_OLD, LONG_NOW, "ok_cut"), "good.docx": (good, _old_text("Good"), _new_text("Good"), "ok"),
        "lost.docx": (_word("Lost"), _old_text("Lost"), "", "no_text_extracted"), "new.docx": (_word("New"), None, _new_text("New"), "ok")})
    _limited(sync, monkeypatch, 1000)
    status = _runs(sync, conn)
    assert status["repair"] == {"left": 0, "read_again": 2, "put_back": 0, "same": 0, "no_original": 0, "word_strikes": "leave_out"}
    assert sam.downloads == [] and "looked at 4 of 4 files: read again from the kept originals 2" in capsys.readouterr().out
    prices, *rest = _texts(store, A)
    assert "=== Sheet: Units ===\nEach\nBox" in prices and "Item 20 |" in prices and re.search(r"Left out: \d+ rows of the sheet Items\. Open", prices)
    assert rest == [_new_text("Good"), _new_text("Lost"), _new_text("New")]
    assert _saved_texts(conn)[-2:] == [LONG_NOW, ""]
    # Once more changes nothing and says nothing.
    held, before = list(conn.iterdump()), dict(store)
    again = _runs(sync, conn)
    assert again["repair"] == status["repair"] and "[REPAIR]" not in capsys.readouterr().out
    assert [line for line in conn.iterdump()] == held and {k: v for k, v in store.items() if "notices/" in k} == {k: v for k, v in before.items() if "notices/" in k}


def test_without_its_original_the_older_text_is_put_back(sync, monkeypatch, tmp_path: Path) -> None:
    sam, store, conn = _read_before(sync, monkeypatch, tmp_path, {
        "Prices.xlsx": (_sheets(**LONG), LONG_OLD, LONG_NOW, "ok_cut"), "One.xlsx": (_sheets(Items=[["a"]]), "=== Sheet: Items ===\na", "=== Sheet: Items ===\na | b", "ok_cut")}, kept=())
    status = _runs(sync, conn, 2)
    assert status["repair"] == {"left": 0, "read_again": 0, "put_back": 1, "same": 0, "no_original": 1, "word_strikes": "leave_out"}
    assert _texts(store, A) == [LONG_OLD, "=== Sheet: Items ===\na | b"] and sam.downloads == []  # the second lacks nothing of its older text
    entry = _bundle(store, A)["files"][0]
    assert (entry["extractor_version"], entry["reread_tried"], status["reread"]["kept_old"], status["files_to_reextract"]) == (2, 3, 1, 0)


def test_a_repair_that_reads_no_better_puts_the_older_text_back(sync, monkeypatch, tmp_path: Path) -> None:
    _sam, store, conn = _read_before(sync, monkeypatch, tmp_path, {"lost.docx": (_word("Lost"), _old_text("Lost"), "", "no_text_extracted"),
                                                                   "cut.xlsx": (_book(), "=== Sheet: Sheet ===\nCLIN", "=== Sheet: Sheet ===\nCLIN | Site", "ok_cut")})
    monkeypatch.setattr(sync.attachment_reader(), "read", lambda *_a, **_k: ("", 0, 0, "parse_timeout", 3))
    status = _runs(sync, conn, 2)
    assert (status["repair"]["put_back"], status["repair"]["same"]) == (1, 1)
    assert _texts(store, A) == [_old_text("Lost"), "=== Sheet: Sheet ===\nCLIN | Site"]


def test_the_repair_waits_for_its_folder_its_time_and_the_quiet_hours(sync, monkeypatch, tmp_path: Path) -> None:
    _sam, store, conn = _read_before(sync, monkeypatch, tmp_path, {"Prices.xlsx": (_sheets(**LONG), LONG_OLD, LONG_NOW, "ok_cut")})
    _limited(sync, monkeypatch, 1000)
    for name, value in {"ORIGINALS_DIR": str(tmp_path / "not mounted"), "RETOUCH_BUDGET_SECONDS": -1, "QUEUE_QUIET_UTC": "00:00-24:00"}.items():
        with monkeypatch.context() as m:
            m.setattr(sync, name, value)
            assert _runs(sync, conn)["repair"]["left"] == 1, name
        assert _texts(store, A) == [LONG_NOW]
    assert _runs(sync, conn)["repair"]["read_again"] == 1


@pytest.mark.parametrize("setting", ["leave_out", "keep"])
def test_struck_wording_as_set(sync, monkeypatch, tmp_path: Path, setting) -> None:
    note = sync.attachment_reader().STRUCK_FILE
    marked, whole = _marked("Due July 3", " not May 1"), "Due July 3 not May 1"
    monkeypatch.setattr(sync, "WORD_STRIKES", setting)
    monkeypatch.setattr(sync, "READING", f"{sync.REPAIR_REV}:{setting}")
    _sam, store, conn = _read_before(sync, monkeypatch, tmp_path, {"a.docx": (marked, whole, f"{note}\nDue July 3", "ok")})
    status = _runs(sync, conn, 2)
    assert status["repair"]["read_again"] == (setting == "keep") and status["repair"]["left"] == 0
    assert _texts(store, A) == [whole if setting == "keep" else f"{note}\nDue July 3"]
    assert sync.read_file(marked, "a.docx")[0] == _texts(store, A)[0]


def test_the_setting_in_the_unit(sync, monkeypatch) -> None:
    unit = (SYNC.parents[1] / "sam-attachments-sync.service").read_text()
    assert "\nEnvironment=SAM_ATTACHMENTS_WORD_STRIKES=leave_out\n" in unit and sync.WORD_STRIKES == "leave_out"
    monkeypatch.setattr(sync, "WORD_STRIKES", "off")
    with pytest.raises(SystemExit, match="leave_out or keep"):
        sync.run_sync(7)


# --- PDFs ---------------------------------------------------------------------------

ADOBE_8 = "--- Page 1 ---\nThis form requires Adobe Reader 8 or higher."


def _drawn(*pages: str, struck: bool = False) -> bytes:
    """A PDF with one paragraph a page; struck: with a line through the first words of each."""
    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        page.insert_text((50, 100), text)
        if struck:
            page.draw_line((50, 97), (50 + pymupdf.get_text_length("December 4, 2026"), 97))
    return doc.tobytes()


def _form() -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((50, 60), "Offeror name and the terms of this amendment, to be filled in by the offeror")
    page.insert_text((80, 160), "Offers are extended")
    for name, kind, rect, value in (("name", pymupdf.PDF_WIDGET_TYPE_TEXT, (50, 80, 300, 100), "Acme Pumps"), ("ext", pymupdf.PDF_WIDGET_TYPE_CHECKBOX, (50, 148, 64, 162), True)):
        widget = pymupdf.Widget()
        widget.field_name, widget.field_type, widget.rect, widget.field_value = name, kind, pymupdf.Rect(rect), value
        page.add_widget(widget)
    return doc.tobytes()


def _page(text: str) -> str:
    return f"--- Page 1 ---\n{text}"


TERMS = "The offeror shall deliver every pump named in this amendment to the depot by the date below"


def test_which_pdfs_are_read_again(sync) -> None:
    def reason(name: str, text: str = _page(TERMS), version: int | None = 2, *, status: str = "ok", pages: int = 1, scanned: int = 0, tried: int | None = None, attempts: int = 1):
        return sync.blob_requeue_reason(name, status, len(text), pages, scanned, text, version, attempts, tried)

    for name in ("Amendment 0002.pdf", "Sol_140FF027Q0093_Amd_0001.pdf", "AMD 1.pdf", "A0001 Drawings.PDF", "SF30 Mod 3.pdf", "PWS revised.pdf", "PWS_redline.pdf", "Specs.zip/Amended/01.pdf", "Amendment.docx"):
        assert [reason(name, version=v) for v in (None, 2, 3)] == [sync.PDF_REREAD] * 2 + [None], name
        assert reason(name, tried=3) is None, name
    for name in ("PWS.pdf", "Damde.pdf", "Model 5.pdf"):
        assert reason(name) is reason(name, version=None) is None, name
    # A gap in the text that the new reader closes, whatever the name.
    for text in (ADOBE_8, _page(sync.UNREADABLE_PAGE_TEXT), f"{_page(TERMS)}\n\n--- [Unreadable text (a font with no character map) on page 2 was not recovered \u2014 open original on SAM.gov] ---"):
        assert reason("a.pdf", text) == reason("a.pdf", text, None) == sync.PDF_REREAD and reason("a.pdf", text, 3) is None, text
    assert reason("a.pdf", "", None) == reason("a.pdf", _page("Two"), None, pages=9) == sync.PDF_REREAD
    assert reason("a.pdf", status="needs_ocr") == sync.PDF_REREAD and reason("a.pdf", status="needs_ocr", attempts=3) is None
    assert reason("a.pdf", version=3, status="ok_ocr_partial") == "retry:ok_ocr_partial"  # as before, a few times


def test_pdfs_wait_for_word_and_excel(sync, monkeypatch, capsys) -> None:
    sam, store, conn = _stored(sync, monkeypatch, {
        A: (3, [_file("SOW.docx", _word("One"), _old_text("One"))]),
        B: (9, [_file("Amendment 1.pdf", _drawn(TERMS + " one"), _page(TERMS + " one"))]),
        C: (4, [_file("Amendment 2.pdf", _drawn(TERMS + " two"), _page(TERMS + " two"), version=None), _file("PWS.pdf", _drawn(TERMS), _page(TERMS))])})
    conn.execute("UPDATE blobs SET checked=NULL")
    status = _runs(sync, conn)
    # The run that ends the first kind starts nothing of the second, and says what comes next.
    assert sam.downloads == ["SOW.docx"]
    assert status["reread"] == {"kind": "pdf_amendments", "distinct_total": 2, "distinct_done": 0, "kept_old": 0, "not_downloadable": 0, "paused_until": None}
    assert "[REREAD] word_excel: read again 1, kept the older text of 0, no longer downloadable 0 | all: 1/1 distinct files" in capsys.readouterr().out
    status = _runs(sync, conn)
    assert sam.downloads == ["SOW.docx", "Amendment 2.pdf", "Amendment 1.pdf"]  # newest posted first, and only the amendments
    assert status["reread"] == {**NOTHING, "kind": "pdf_amendments", "distinct_total": 2, "distinct_done": 2}
    assert "[REREAD] pdf_amendments: read again 2, kept the older text of 0, no longer downloadable 0 | all: 2/2 distinct files" in capsys.readouterr().out
    assert [f["extractor_version"] for f in _bundle(store, C)["files"]] == [3, 2] and _bundle(store, B)["files"][0]["extractor_version"] == 3
    assert _runs(sync, conn, 2)["reread"]["distinct_done"] == 2 and len(sam.downloads) == 3


def test_a_word_file_that_cannot_be_asked_for_does_not_hold_up_pdfs(sync, monkeypatch) -> None:
    sam, _store, conn = _stored(sync, monkeypatch, {A: (3, [_file("SOW.docx", _word("One"), _old_text("One"))]), B: (9, [_file("Amendment 1.pdf", _drawn(TERMS), _page(TERMS))])})
    conn.execute("UPDATE blobs SET checked=NULL")
    conn.execute("DELETE FROM notices WHERE notice_id=?", (A,))
    _runs(sync, conn, 1)
    assert sam.downloads == ["Amendment 1.pdf"]


def test_a_pdf_with_the_new_reader(sync) -> None:
    text, pages, scanned, status, reader = sync.read_file(_form(), "SF30.pdf")
    assert (pages, scanned, status, reader) == (1, 0, "ok", 3) and "Acme Pumps" in text and "\u2612 Offers are extended" in text
    # Struck-out wording stays, and nothing is said of it.
    struck = _drawn("December 4, 2026 January 8, 2027 is the date offers are due under this amendment", struck=True)
    text = sync.read_file(struck, "Amendment 1.pdf")[0]
    assert "December 4, 2026 January 8, 2027" in text and not re.search("struck|crossed|marked-up", text, re.I)
    module = sync.attachment_reader()
    assert module.STRUCK_FILE in module.read(struck, "a.pdf", "Grants.gov").text  # that mark is one the reader knows


def test_gaps_are_closed_also_in_archived_notices(sync, monkeypatch) -> None:
    sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("GSA 1364.pdf", _form(), ADOBE_8)]), B: (4, [_file("Plan.pdf", _drawn(TERMS), "", version=None)])})
    conn.execute("UPDATE blobs SET checked=NULL")
    conn.execute("INSERT INTO requeue (notice_id, reason, state, version) VALUES (?, 'inactive', 'dropped', 2)", (B,))
    sam.notices[B]["archived"] = True
    status = _runs(sync, conn)
    assert "Acme Pumps" in _texts(store, A)[0] and TERMS in _texts(store, B)[0] and status["reread"]["distinct_done"] == 2
    assert _saved_texts(conn) == [ADOBE_8, ""]


@pytest.mark.parametrize("text, status, kept", [
    ("", "parse_timeout", True), (_page("The offeror shall"), "parse_timeout_partial", True), ("", "worker_error:out_of_memory", True), ("", "needs_ocr", True),
    ("", "pdf_error:FileDataError", True), (_page("The offeror shall deliver every pump"), "ok", True), (_page(TERMS), "ok", False), (_page(TERMS), "ok_ocr_partial", False)])
def test_when_a_pdf_keeps_its_older_text(sync, monkeypatch, text, status, kept) -> None:
    old = _page(TERMS.replace("offeror", "off-\neror"))
    _sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("Amendment 1.pdf", _drawn(TERMS), old)])})
    conn.execute("UPDATE blobs SET checked=NULL")
    monkeypatch.setattr(sync, "read_file", lambda _data, _name, **_k: (text, 1, 0, status, 3))
    counts = _runs(sync, conn)["reread"]
    assert _texts(store, A) == [old if kept else text] and counts["kept_old"] == kept and counts["distinct_done"] == 1
    assert _saved_texts(conn) == ([] if kept else [old])


def test_what_counts_as_lost_wording_in_a_pdf(sync) -> None:
    lost = lambda old, new: sync.lost_wording(old, new, True)  # noqa: E731
    label, two = sync.IMAGE_PAGE_TEXT, f"{_page(TERMS)}\n\n--- Page 2 ---\n"
    assert lost(_page("The speci\ufb01c of-\nfice"), _page("The specific office")) is None
    assert lost(two + "See the drawings on sheet nine", _page(TERMS)) and lost(_page("Due 14 May 2027"), _page("Due May 2027"))
    # What is to be replaced: the message, letter codes and notes. Codes on part of a page only once its image was read.
    assert lost(two + "This form requires Adobe Reader 8 or higher.", _page(TERMS)) is None
    assert lost(f"{two}{sync.UNREADABLE_PAGE_TEXT}\n\n--- [OCR did not finish on page 7 \u2014 open original on SAM.gov] ---", _page(TERMS)) is None
    coded = f"{two}{TERMS}, and see the drawings for all other items\n5HPRYH DQG VDOYDJH WKH KHDGJDWHV IRU WKH"
    assert lost(coded, f"{two}{label}\n{TERMS} Remove and salvage the headgates") is None and lost(coded, two + sync.UNREADABLE_PAGE_TEXT)


def test_a_partial_reading_tried_again(sync, monkeypatch) -> None:
    _sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("Amendment 1.pdf", _drawn(TERMS), _page(TERMS))])})
    conn.execute("UPDATE blobs SET checked=NULL")
    answers = iter([(_page(TERMS + " and more"), 1, 1, "ok_ocr_partial", 3), (_page("The"), 1, 1, "ok_ocr_partial", 3), ("", 0, 0, "parse_timeout", 3)])
    monkeypatch.setattr(sync, "read_file", lambda *_a, **_k: next(answers))
    # Read in part, then tried twice more: a worse reading replaces nothing, and the file still counts as read again.
    status = _runs(sync, conn, 5)
    assert next(answers, None) is None and _texts(store, A) == [_page(TERMS + " and more")]
    assert status["reread"]["distinct_done"] == status["reread"]["distinct_total"] == 1 and status["queue_pending"] == status["files_to_reextract"] == 0


def test_a_long_zip_stops_at_the_deadline_and_goes_on(sync, monkeypatch) -> None:
    members = {f"Amendment {n}__pdf": _drawn(f"{TERMS} {n}") for n in range(4)}
    package = _zip(**members)
    sam, store, conn = _stored(sync, monkeypatch, {A: (3, [(f"Package.zip/{name.replace('__', '.')}", _page(f"{TERMS} {n}"), "ok", 2, "Package.zip", package, data)
                                                          for n, (name, data) in enumerate(members.items())])})
    sam.files = {_rid(1): ("Package.zip", package)}
    sam.notices[A]["rids"] = [_rid(1)]
    conn.execute("UPDATE blobs SET checked=NULL")
    now, real = [1_000_000.0], sync.read_file
    monkeypatch.setattr(sync.time, "time", lambda: now[0])
    monkeypatch.setattr(sync, "read_file", lambda *a, **k: (now.__setitem__(0, now[0] + 2000), real(*a, **k))[1])  # each takes over half an hour
    assert _runs(sync, conn)["reread"]["distinct_done"] == 2
    status = _runs(sync, conn)
    assert status["reread"]["distinct_done"] == 4 and status["reread"]["not_downloadable"] == 0
    assert [f["extractor_version"] for f in _bundle(store, A)["files"]] == [3] * 4 and sam.downloads == ["Package.zip"] * 2


def test_a_kept_original_is_not_downloaded(sync, monkeypatch, tmp_path: Path) -> None:
    data = _drawn(TERMS)
    folder = tmp_path / "originals"
    folder.mkdir()
    (folder / _sha(data)).write_bytes(data)
    monkeypatch.setattr(sync, "ORIGINALS_DIR", str(folder))
    monkeypatch.setattr(sync, "ORIGINALS_CAP_BYTES", 10**9)
    monkeypatch.setattr(sync, "_root_device", lambda: -1)
    sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("Amendment 1.pdf", data, _page(TERMS))])})
    conn.execute("UPDATE blobs SET checked=NULL")
    assert _runs(sync, conn)["reread"]["distinct_done"] == 1 and not sam.requests
    assert _bundle(store, A)["files"][0]["extractor_version"] == 3


def test_pdfs_alone_can_be_undone(sync, monkeypatch, tmp_path: Path) -> None:
    old = _page(TERMS.replace("this amendment", "this amend-\nment"))
    sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file("SOW.docx", _word("One"), _old_text("One")), _file("Amendment 1.pdf", _drawn(TERMS), old)])})
    conn.execute("UPDATE blobs SET checked=NULL")
    _runs(sync, conn, 2)
    assert _texts(store, A) == [_new_text("One"), _page(TERMS)]
    asked = len(sam.requests)
    monkeypatch.setattr(sync, "PDF_REREAD_MODE", "undo")
    monkeypatch.setattr(sync, "PDF_READER", 2)
    status = _runs(sync, conn, 2)
    assert _texts(store, A) == [_new_text("One"), old] and len(sam.requests) == asked and status["queue_pending"] == 0
    assert status["reread"] == {**NOTHING, "kind": "word_excel", "distinct_total": 1, "distinct_done": 1}
    monkeypatch.setenv("SAM_ATTACHMENTS_PDF_REREAD", "undo")
    spec = importlib.util.spec_from_file_location("sam_attachments_sync_undo_pdf", SYNC)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert (module.PDF_READER, module.NEWEST_READER, module.reader_of("a.pdf"), module.reader_of("a.docx")) == (2, 3, 2, 3)
    assert module.read_file(_drawn(TERMS), "a.pdf")[4] == 2


def test_the_repair_for_pdfs(sync, monkeypatch, tmp_path: Path) -> None:
    data = _drawn(TERMS)
    # One that lost wording is read again from its original; without the original the older text comes back; a whole one stays.
    conn, store, sam = _pdfs_read_before(sync, monkeypatch, tmp_path, {
        "Amendment 1.pdf": (data, _page(TERMS), _page("The offeror shall"), True), "Amendment 2.pdf": (_drawn(TERMS + " two"), _page(TERMS + " two"), _page("The"), False),
        "Amendment 3.pdf": (_drawn(TERMS + " three"), _page(TERMS + " three"), _page(TERMS + " three"), True)})
    status = _runs(sync, conn)
    assert status["repair"] == {"left": 0, "read_again": 1, "put_back": 1, "same": 0, "no_original": 0, "word_strikes": "leave_out"} and not sam.requests
    assert _texts(store, A) == [_page(TERMS), _page(TERMS + " two"), _page(TERMS + " three")]
    assert [f["extractor_version"] for f in _bundle(store, A)["files"]] == [3, 2, 3]
    assert _runs(sync, conn)["repair"]["left"] == 0 and not sam.requests


def _pdfs_read_before(sync, monkeypatch, tmp_path: Path, files: dict[str, tuple[bytes, str, str, bool]]):
    """PDFs the new reader read under an earlier READING: {name: (the file, older text, text held, whether its original is kept)}."""
    folder = tmp_path / "originals"
    folder.mkdir()
    monkeypatch.setattr(sync, "ORIGINALS_DIR", str(folder))
    monkeypatch.setattr(sync, "ORIGINALS_CAP_BYTES", 10**9)
    monkeypatch.setattr(sync, "_root_device", lambda: -1)
    sam, store, conn = _stored(sync, monkeypatch, {A: (3, [_file(name, data, old) for name, (data, old, _new, _kept) in files.items()])})
    for _name, (data, _old, new, kept) in files.items():
        if kept:
            (folder / _sha(data)).write_bytes(data)
        sync.save_previous(conn, _sha(data))
        conn.execute("UPDATE blobs SET text_gz=?, text_chars=?, extractor_version=3, tried=3, checked=3, reread='done', reading='0' WHERE sha256=?",
                     (gzip.compress(new.encode()), len(new), _sha(data)))
        sync.queue_rebundle(conn, _sha(data))
    conn.commit()
    return conn, store, sam


RTF_FILE = (rb"{\rtf1\ansi\ansicpg1252{\fonttbl{\f0 Arial;}}{\stylesheet{\s1 heading one;}{\s2 heading two;}}\pard Is this requirem}{\rtlch\fcs1 "
            rb"ent current?\par}").replace(b"requirem}", b"{requirem}")


def test_rtf_stored_as_its_codes_is_read_from_them(sync, monkeypatch) -> None:
    codes = RTF_FILE.decode()
    cut = _file("Cut.rtf", RTF_FILE + b" ", codes, version=None)  # its text is not the whole file
    sam, store, conn = _stored(sync, monkeypatch, {A: (30, [_file("Q and A.rtf", RTF_FILE, codes, version=None)]), B: (40, [cut])})
    sam.answers = {_rid(1): 404, _rid(2): 404}
    monkeypatch.setattr(sync, "QUEUE_BUDGET_SECONDS", 0)  # the queue does not come to them
    _runs(sync, conn)
    assert _texts(store, A) == ["Is this requirement current?"] and _texts(store, B) == [codes]
    assert not [url for url in sam.requests if _rid(1) in url or _rid(2) in url]
    entry = _bundle(store, A)["files"][0]
    assert entry["extractor_version"] == 3 and entry["status"] == "ok" and "reread_tried" not in entry
    assert _saved_texts(conn) == [codes]  # for going back
    _runs(sync, conn, 2)
    assert _saved_texts(conn) == [codes]
    monkeypatch.setattr(sync, "REREAD_MODE", "undo")
    monkeypatch.setattr(sync, "READERS", {})
    _runs(sync, conn, 2)
    assert _texts(store, A) == [codes]


def test_rtf_codes_are_read_from_also_when_an_earlier_run_kept_them(sync, monkeypatch) -> None:
    codes = RTF_FILE.decode()
    _sam, store, conn = _stored(sync, monkeypatch, {A: (30, [_file("Q and A.rtf", RTF_FILE, codes, version=None)])})
    conn.execute("UPDATE blobs SET tried=3, reread='kept_old', checked=3")
    _runs(sync, conn)
    assert _texts(store, A) == ["Is this requirement current?"]


def test_rtf_codes_that_read_as_nothing_stay_and_are_tried_once(sync, monkeypatch) -> None:
    empty = rb"{\rtf1\ansi{\info{\title No wording}}}"
    _sam, store, conn = _stored(sync, monkeypatch, {A: (30, [_file("Empty.rtf", empty, empty.decode(), version=None)])})
    _runs(sync, conn)
    assert _texts(store, A) == [empty.decode()] and _bundle(store, A)["files"][0]["reread_tried"] == 3
    monkeypatch.setattr(sync, "read_file", lambda *_a, **_k: pytest.fail("read again"))
    _runs(sync, conn)


def test_a_downloaded_rtf_file_replaces_its_codes(sync, monkeypatch) -> None:
    codes = RTF_FILE.decode()
    monkeypatch.setattr(sync, "reread_rtf_codes", lambda *_a: None)
    _sam, store, conn = _stored(sync, monkeypatch, {A: (30, [_file("Q and A.rtf", RTF_FILE, codes, version=None)])})
    _runs(sync, conn, 2)
    assert _texts(store, A) == ["Is this requirement current?"]
    assert sync.why_older_stays(codes, "", "no_text_extracted", RTF_FILE, "a.rtf") == "no_text_extracted"
