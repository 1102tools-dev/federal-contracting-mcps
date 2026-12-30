"""Corrections to stored SAM.gov attachment text (retouch in deploy/origin/sam-attachments/sync.py): each one on its own, on
stored files, in the bundles, undone, and the same pages hidden here as by the hosted server."""
from __future__ import annotations

import datetime as dt
import gzip
import json
import shutil
import sqlite3
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from test_sam_attachments_queue import FakeSam, _bundle, _load, _rid, _setup_run

ROOT = Path(__file__).resolve().parents[1]
NID, OTHER = "a" * 32, "b" * 32
TODAY = dt.date.today().isoformat()


@pytest.fixture
def sync(monkeypatch, tmp_path: Path):
    return _load(monkeypatch, tmp_path)


def _twice(sync, text: str, kind: str = ".pdf", status: str = "ok", pages: int = 2, scanned: int = 0) -> tuple[str, list[str]]:
    new, fixes = sync.retouch(text, kind, status, pages, scanned)
    assert sync.retouch(new, kind, status, pages, scanned) == (new, [])
    return new, fixes


def _down(text: str, by: int) -> str:
    return "".join(chr(ord(ch) - by) if "!" <= ch <= "~" else ch for ch in text)


SENTENCE = "Remove and salvage headgates. The Contractor shall provide all work required for the project and submit the schedule with each page. "
SCRAMBLED = "LNEDNL jTSFGDL BCGVJW KLDCN BCDFGHK " * 12 + "\x01\x02\x03\x04\x05"
SPACELESS = "Appendix A\x03\nExisting\x03Site\x03Information,\x03Final\x03Report\x03(Part\x032)\nProposed\x03parking\x03layout\x03shown\x03in\x03blue"
FOOTER = "(S[RPSEHIH\x04F]\x04PMFVEV]\x04TEXVSR\x04SR\x04\x19\x041E]\x12\x04" * 2  # 28 down
ODD_LETTERS = "\u0189\u018c\u017d\u0169\u011e\u0110\u019a\x03\u0189\u018c\u017d\u0189\u017d\u0176\u011e\u0176\u019a\x03\u0190\u015a\u0102\u016f\u016f\x03" * 3
# Pages, and whether they are codes instead of words. The hosted server is asked about the same ones below.
JUDGED = [
    (_down(SENTENCE * 3, 29), True), (_down(SENTENCE * 3, 28), True), (SCRAMBLED, True), ("\x01\x02\x03\x04 \x05\x06" * 10, True),
    ("\ue001\ue002\ue003 " * 10 + "words here", True), ("\ufffd" * 3 + " 1234567890 1234567890", True), ("\x85\x1c" * 12, True), ("\u0378" * 3 + "abcdefghijklmnopqrstu", True),
    # Words with a code for each space, and words above a coded footer, are read; a coded page with some words is not.
    (SPACELESS, False), (f"{SENTENCE * 3}\n{FOOTER}", False), (f"{SENTENCE * 2}\n{ODD_LETTERS}", False),
    (f"{_down(SENTENCE * 3, 29)}\n{SENTENCE}", True), (f"{SCRAMBLED * 2}\nName and address of the contractor for this project", True),
    (f"{SENTENCE}\n" + "\x01\x02\x03" * 100, True),
    (SENTENCE * 3, False), ("\x01" * 5, False), ("\uf053\uf045\uf045 \uf041\uf044\uf044\uf045\uf04e\uf044\uf055\uf04d " * 3, False), ("\ufeff\u2028" * 20 + "Page", False),
    ("WSHP-101B WSHP-102B MTR-52211 VFD RSPH-MCC-P1 (3) 400 MCM #1/0 GRD FCU-124 4.3LPM 18CHWS 18CHWR " * 20, False),
    ("1280011826304EK DISPLAY,ELECTRONICS 848 SCMG 422 SCMS B001 BLDG 20286 RM 101A XEROX BGCRU0AGACA17J " * 20, False),
    ("EPP and IAW DQG are acronyms in this plan. The Contractor shall submit the EPP and the plan for each project. " * 5, False),
    (SENTENCE * 3 + _down("the Contractor shall and for with", 28), False), ("\u2022 \u2013 ____ .... \x07 A-101 SHEET INDEX", False),
]


def test_coded_pages_are_replaced_and_drawings_and_tables_stay(sync) -> None:
    for page, coded in JUDGED:
        new, _fixes = _twice(sync, f"--- Page 1 ---\nREADABLE FIRST PAGE\n\n--- Page 2 ---\n{page}\n\n--- Page 3 ---\nLast page")
        assert (new == f"--- Page 1 ---\nREADABLE FIRST PAGE\n\n--- Page 2 ---\n{sync.UNREADABLE_PAGE_TEXT}\n\n--- Page 3 ---\nLast page") == coded, page[:40]
        assert (sync.UNREADABLE_PAGE_TEXT in new) == coded
    # What the job itself says at the end stays, and a file without pages is one page. A workbook is not judged.
    note = "--- [OCR did not finish on page 3 \u2014 open original on SAM.gov] ---"
    assert _twice(sync, f"--- Page 1 ---\n{SCRAMBLED}\n\n{note}")[0] == f"--- Page 1 ---\n{sync.UNREADABLE_PAGE_TEXT}\n\n{note}"
    assert _twice(sync, SCRAMBLED)[0] == sync.UNREADABLE_PAGE_TEXT
    assert sync.retouch(SCRAMBLED, ".xlsx", "ok", 0, 0) == (SCRAMBLED, [])


def test_a_code_in_place_of_each_space_becomes_one(sync) -> None:
    def page(text: str) -> str:
        return f"--- Page 1 ---\nFirst page\n\n--- Page 2 ---\n{text}\n\n--- Page 3 ---\nLast page"
    assert _twice(sync, page(SPACELESS)) == (page(SPACELESS.replace("\x03", " ")), ["coded_pages"])
    # Where the codes stand for something else, or only among coded words, the page stays exactly as it is.
    for text in (f"{SENTENCE * 3}\n{FOOTER}", f"{SENTENCE * 2}\n{ODD_LETTERS}",
                 "RESULTANT LOADS REPRESENT THE TOTAL FORCES\x11\nANALYSIS OF THE CURRENT DATED \x15\x19 MAY\x0f THEREFORE\x11\nPLANT\x1d\nNUMBER\x1d"):
        assert _twice(sync, page(text)) == (page(text), [])


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_the_hosted_server_judges_the_same_pages_the_same_way(sync) -> None:
    script = """
      const A = await import(process.argv[1]);
      let input = ""; for await (const part of process.stdin) input += part;
      const pages = JSON.parse(input);
      console.log(JSON.stringify([A.UNREADABLE_PAGE_TEXT, A.IMAGE_PAGE_TEXT, ...pages.map(p => A.cleanAttachmentTextDetailed("--- Page 1 ---\\nFirst\\n--- Page 2 ---\\n" + p).unreadable_pages === 1)]));"""
    out = subprocess.run(["node", "--input-type=module", "--experimental-strip-types", "--no-warnings", "-e", script, (ROOT / "deploy/sam-gov/src/attachments.ts").as_uri()],
                         input=json.dumps([page for page, _coded in JUDGED]), capture_output=True, text=True, encoding="utf-8")
    if "bad option" in out.stderr or "ERR_UNKNOWN_FILE_EXTENSION" in out.stderr:
        pytest.skip("this Node.js does not read TypeScript")
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [sync.UNREADABLE_PAGE_TEXT, sync.IMAGE_PAGE_TEXT, *(coded for _page, coded in JUDGED)]


def test_joined_letters_and_symbols(sync) -> None:
    text = "--- Page 1 ---\nThe speci\ufb01cations of the o\ufb03ce, an o\u01afer and wri\u01a9en, Sec\u019fon 4"
    assert _twice(sync, text) == ("--- Page 1 ---\nThe specifications of the office, an offer and written, Section 4", ["joined_letters"])
    assert _twice(sync, "NG\u01af\u1edcI")[0] == "NG\u01af\u1edcI"  # a letter of its own in Vietnamese
    text = ("\uf0b7 One\n  \uf0a7\nTwo\n\uf0d8\uf020Three\n\uf06e Four\n\uf06f Yes \uf06f No\n\uf0fd Occurrence\n\uf0fe Set aside\n\u03bf Five")
    assert _twice(sync, text)[0] == ("\u2022 One\n  \u2022\nTwo\n\u2022 Three\n\u2022 Four\n\u2610 Yes \u2610 No\n\u2612 Occurrence\n\u2713 Set aside\n\u2022 Five")
    # Choices side by side are read together.
    assert _twice(sync, "\uf06fRFQ \uf0a8IFB \uf078RFP\n\uf078 27a. SOLICITATION INCORPORATES \uf078 ARE \uf06fARE NOT")[0] == (
        "\u2610RFQ \u2610IFB \u2612RFP\n\u2612 27a. SOLICITATION INCORPORATES \u2612 ARE \u2610ARE NOT")
    assert _twice(sync, "Yes \uf06f    No \uf0a8 \nit will \uf0a8, will not \uf06f provide")[0] == "Yes \u2610    No \u2610 \nit will \u2610, will not \u2610 provide"
    assert _twice(sync, "a width of 4 \uf078 b")[1] == []
    # The same codes as measures, tolerances and formulas are left alone.
    for text in ("\uf0b1 5 percent RH", "\uf0b0 F", "\uf0a3 0.7 cm", "\uf06e.252 - .000", "\uf071\n\uf062\n\uf066", "\uf0fc\n\uf0ef\uf0ee", "0.8\uf06d MCE", "\uf063\uf06f\uf06e"):
        assert _twice(sync, f"Value\n{text}\nend of the line of ordinary words")[1] == []
    # A page set wholly in such a font is shifted back, as the reader does.
    page = "".join(chr(0xF000 + ord(ch)) if ch != "\n" else ch for ch in "SEE ADDENDUM two\nof the services")
    assert _twice(sync, f"--- Page 1 ---\n{page}")[0] == "--- Page 1 ---\nSEE ADDENDUM two\nof the services"


def test_split_words_are_joined_in_pdfs_only(sync) -> None:
    text = "--- Page 1 ---\nThe require-\nments of a long-\nterm con-\ntract, and the contract. A cost-\neffective self-\ning plan"
    assert _twice(sync, text) == ("--- Page 1 ---\nThe requirements\nof a long-\nterm contract,\nand the contract. A cost-\neffective self-\ning plan", ["split_words"])
    assert sync.retouch(text, ".docx", "ok", 0, 0) == (text, [])


def test_the_cut_mark_goes_only_from_a_sheet_with_few_rows(sync) -> None:
    def sheet(name: str, rows: int, limit: str) -> str:
        return f"=== Sheet: {name} ===\n" + "Item | 5\n" * rows + f"... [truncated >{limit} rows]"
    few, half, full = sheet("Few", 6, "1,000"), sheet("Half", 313, "1,000"), sheet("Full", 1000, "1,000")
    new, fixes = _twice(sync, "\n\n".join([few, half, full, sheet("Old", 6, "500"), sheet("Old full", 480, "500")]), ".xlsx", pages=0)
    assert fixes == ["cut_marks"]
    assert new == "\n\n".join(["=== Sheet: Few ===\n" + "Item | 5\n" * 5 + "Item | 5", half, full, "=== Sheet: Old ===\n" + "Item | 5\n" * 5 + "Item | 5", sheet("Old full", 480, "500")])


def test_the_paragraph_without_its_hyphen_goes(sync) -> None:
    head = "=== Text boxes, content controls and nested tables ===\n"
    body = "Test the back-flow device on a year-to-year basis\nre-entry\nLast line\n"
    new, fixes = _twice(sync, f"{body}{head}Test the backflow device on a yearto-year basis\nTest the backflow devices\nIn a box", ".docx", pages=0)
    assert (new, fixes) == (f"{body}{head}Test the backflow devices\nIn a box", ["hyphen_copies"])
    assert _twice(sync, f"{body}{head}Test the backflow device on a year-to-year basis", ".docx", pages=0)[0] == body.rstrip("\n")
    # A copy with more hyphens than the text, or in another order, is something else.
    assert _twice(sync, f"{body}{head}Last-line\nreen-try", ".docx", pages=0)[1] == []


def test_every_page_of_a_fully_scanned_file_is_labeled(sync) -> None:
    text = f"--- Page 1 ---\nWage rates\n\n--- Page 2 ---\n{sync.PLACEHOLDER_PAGE_TEXT}\n\n--- Page 3 ---\n\x02\x02\x02\x02\n\n--- Page 4 ---\nMore\n\n--- [OCR time budget reached] ---"
    label = "[This page was read from an image. Check figures against the original file.]"
    want = text.replace("Wage", f"{label}\nWage").replace("More", f"{label}\nMore")
    for status in ("ok_ocr", "ok_ocr_noisy", "ok_ocr_partial"):
        assert _twice(sync, text, status=status, pages=4, scanned=4) == (want, ["image_labels"])
    for status, pages, scanned in (("ok_ocr", 3, 2), ("ok", 3, 3), ("ok_ocr", 0, 0)):  # some pages, no OCR text, no page count
        assert sync.retouch(text, ".pdf", status, pages, scanned) == (text, [])


def test_each_correction_has_its_switch(sync, monkeypatch) -> None:
    pdf = f"--- Page 1 ---\n\uf0b7 The speci\ufb01c require-\nments, requirements\n\n--- Page 2 ---\n{SCRAMBLED}"
    book = "=== Sheet: A ===\nItem\n... [truncated >500 rows]"
    word = "The back-flow test\n=== Text boxes, content controls and nested tables ===\nThe backflow test"
    seen = [*sync.retouch(pdf, ".pdf", "ok_ocr", 2, 2)[1], *sync.retouch(book, ".xlsx", "ok", 0, 0)[1], *sync.retouch(word, ".docx", "ok", 0, 0)[1]]
    assert sorted(seen) == sorted(sync.RETOUCH)
    for name in sync.RETOUCH:
        with monkeypatch.context() as m:
            m.setitem(sync.RETOUCH, name, False)
            now = [*sync.retouch(pdf, ".pdf", "ok_ocr", 2, 2)[1], *sync.retouch(book, ".xlsx", "ok", 0, 0)[1], *sync.retouch(word, ".docx", "ok", 0, 0)[1]]
        assert sorted(now) == sorted(set(sync.RETOUCH) - {name})


# --- On stored files and bundles ------------------------------------------------------------------------------

SCAN = "--- Page 1 ---\nWage rates\n\n--- Page 2 ---\nMore rates"
FILES = [("Scan.pdf", "ok_ocr", 2, SCAN, 2), ("SOW.docx", "ok", 0, "The speci\ufb01c work", 2), ("Plain.txt", "ok", 0, "Plain words", None),
         ("Coded.pdf", "ok", 2, f"--- Page 1 ---\nFirst page\n\n--- Page 2 ---\n{SCRAMBLED}", None)]


def _stored(sync, monkeypatch, tmp_path: Path):
    """Two notices sharing one file, as an earlier run left them: the cache, the served copy and R2 (a dict)."""
    serving = tmp_path / "served.sqlite"
    monkeypatch.setattr(sync, "SERVING_DB", serving)
    monkeypatch.setattr(sync, "REBUNDLE_INTERVAL", 0.0)
    conn, served, store = sync.init_db(), sqlite3.connect(serving, isolation_level=None), {}
    served.execute("CREATE TABLE objects (key TEXT PRIMARY KEY, updated_at TEXT NOT NULL, body BLOB)")
    for i, (name, status, pages, text, version) in enumerate(FILES):
        conn.execute("INSERT INTO blobs (sha256, filename, ext, raw_bytes, text_chars, pdf_pages, scanned_pages, status, text_gz, extractor_version, attempts, checked, requeue) "
                     "VALUES (?,?,?,10,?,?,?,?,?,?,1,?,?)", (f"sha{i}", name, Path(name).suffix, len(text), pages, pages if status == "ok_ocr" else 0, status,
                                                         gzip.compress(text.encode()), version, sync.EXTRACTOR_VERSION, "unreadable" if name == "Coded.pdf" else None))
    for nid, held in ((NID, (0, 1, 2)), (OTHER, (2, 3)), ("c" * 32, (2,))):
        files = [sync._file_entry(FILES[i][0], f"sha{i}", FILES[i][1], len(FILES[i][3]), FILES[i][2], FILES[i][2] if FILES[i][1] == "ok_ocr" else 0, FILES[i][3], FILES[i][4]) for i in held]
        files.append({"filename": "Slow.pdf", "sha256": "never cached", "status": "parse_timeout_partial", "text": "Half"})
        key = f"notices/{nid}.json.gz"
        store[key] = gzip.compress(json.dumps({"notice_id": nid, "extracted_at": "2026-12-01", "files": files, "skipped": [{"filename": "x.zip", "status": "zip_skipped"}]}).encode())
        served.execute("INSERT INTO objects VALUES (?, 'then', ?)", (key, store[key]))
        conn.execute("INSERT INTO notices (notice_id, posted_date, links_hash, files_extracted, gz_bytes, r2_key, updated_at, complete, indexed) VALUES (?,?,'h',?,1,?,'then',1,1)",
                     (nid, TODAY, len(files), key))
        conn.executemany("INSERT INTO notice_files (notice_id, filename, sha256) VALUES (?,?,?)", [(nid, FILES[i][0], f"sha{i}") for i in held])
    conn.commit()

    class NoSam:
        def __getattr__(self, name):
            raise AssertionError("SAM.gov was asked")
    monkeypatch.setattr(sync, "upload_to_r2", lambda _c, _a, _b, _t, key, payload, **_k: store.__setitem__(key, payload) or True)
    return conn, served, store, lambda: sync.RunContext(conn, NoSam(), None, "a", "b", "t")


def _blobs(conn) -> list[tuple]:
    return conn.execute("SELECT sha256, filename, status, text_chars, text_gz, extractor_version, attempts, checked, requeue, text_rev FROM blobs ORDER BY sha256").fetchall()


def _content(served) -> dict:
    return {key: json.loads(gzip.decompress(body)) for key, body in served.execute("SELECT key, body FROM objects")}


def test_stored_text_is_corrected_rebundled_and_undone(sync, monkeypatch, tmp_path: Path) -> None:
    conn, served, store, context = _stored(sync, monkeypatch, tmp_path)
    blobs, bundles, untouched = _blobs(conn), _content(served), store[f"notices/{'c' * 32}.json.gz"]
    ctx = context()
    sync.fix_stored_text(ctx)
    assert ctx.stats["retouch_changed"] == 3 and ctx.stats["rebundled"] == 2
    assert sync.retouch_status(conn) == {"total": 4, "done": 4, "bundles_total": 2, "bundles_done": 2, "text_rev": 1}
    # The text changes; its reader version, attempts and place in the queue do not.
    assert [row[5:9] for row in _blobs(conn)] == [row[5:9] for row in blobs]
    now = _content(served)
    scan, sow, plain, slow = now[f"notices/{NID}.json.gz"]["files"]
    assert scan["text"].count(sync.IMAGE_PAGE_TEXT) == 2 and scan["chars"] == len(scan["text"]) and scan["text_rev"] == 1 and scan["extractor_version"] == 2
    assert sow["text"] == "The specific work" and plain == {**bundles[f"notices/{NID}.json.gz"]["files"][2], "text_rev": 1}
    assert slow == bundles[f"notices/{NID}.json.gz"]["files"][3]
    assert {k: v for k, v in now[f"notices/{NID}.json.gz"].items() if k != "files"} == {k: v for k, v in bundles[f"notices/{NID}.json.gz"].items() if k != "files"}
    # R2, the served copy and the state agree on each version, so the repair job copies nothing.
    for key, stamp, body in served.execute("SELECT key, updated_at, body FROM objects"):
        assert store[key] == body
        assert conn.execute("SELECT updated_at FROM notices WHERE r2_key=?", (key,)).fetchone()[0] == stamp
    assert store[f"notices/{'c' * 32}.json.gz"] == untouched  # no corrected file: not rebuilt
    # A second run has nothing to do.
    ctx = context()
    sync.fix_stored_text(ctx)
    assert not ctx.stats["retouched"] and not ctx.stats["rebundled"]
    # A file that waits to be read again still does, although what is wrong with it is now hidden.
    assert sync.reusable_blob(conn, "sha3", "Coded.pdf") is None and sync.reusable_blob(conn, "sha0", "Scan.pdf")["text_rev"] == 1
    # Undone: every row and every bundle as before, with no download.
    monkeypatch.setattr(sync, "RETOUCH_MODE", "undo")
    ctx = context()
    sync.fix_stored_text(ctx)
    assert _blobs(conn) == blobs and _content(served) == bundles
    assert {key: json.loads(gzip.decompress(body)) for key, body in store.items()} == bundles
    assert sync.retouch_status(conn) == {"total": 4, "done": 4, "bundles_total": 2, "bundles_done": 2, "text_rev": 0}
    # And on again.
    monkeypatch.setattr(sync, "RETOUCH_MODE", "on")
    sync.fix_stored_text(context())
    assert _content(served) == now


def test_restore_previous_has_its_bundles_rebuilt(sync, monkeypatch, tmp_path: Path) -> None:
    conn, served, _store, context = _stored(sync, monkeypatch, tmp_path)
    blobs, bundles, since = _blobs(conn), _content(served), sync._now_iso()
    sync.fix_stored_text(context())
    assert sorted(sync.restore_previous(conn, since)) == ["sha0", "sha1", "sha3"]
    text = lambda rows: [row[:7] for row in rows]  # noqa: E731
    assert text(_blobs(conn)) == text(blobs)
    ctx = context()
    sync.rebundle_local(ctx, sync.time.time() + 60)
    assert ctx.stats["rebundled"] == 2
    now = {key: {**b, "files": [{k: v for k, v in f.items() if k != "text_rev"} for f in b["files"]]} for key, b in _content(served).items()}
    assert now == bundles


def test_the_work_stops_at_its_time_and_goes_on_in_the_next_run(sync, monkeypatch, tmp_path: Path) -> None:
    conn, served, _store, context = _stored(sync, monkeypatch, tmp_path)
    # Each file and each upload takes 400 of the run's 900 seconds.
    clock, correct, upload = [1000.0], sync.retouch_blob, sync.upload_to_r2

    def takes_time(work):
        return lambda *a, **k: clock.__setitem__(0, clock[0] + 400) or work(*a, **k)
    monkeypatch.setattr(sync.time, "time", lambda: clock[0])
    monkeypatch.setattr(sync, "retouch_blob", takes_time(correct))
    monkeypatch.setattr(sync, "upload_to_r2", takes_time(upload))
    seen = []
    for _run in range(40):
        ctx = context()
        sync.fix_stored_text(ctx)
        st = sync.retouch_status(conn)
        seen.append((st["done"], st["bundles_done"]))
        assert not (ctx.stats["rebundled"] and st["done"] < st["total"])  # no bundle before the last file
        if st["done"] == st["total"] and st["bundles_done"] == st["bundles_total"]:
            break
    assert seen == [(3, 0), (4, 2)]
    # A run that has gone on for long leaves it to the next one.
    monkeypatch.setattr(sync, "RETOUCH_MODE", "undo")
    ctx = context()
    ctx.t0 = clock[0] - sync.RETOUCH_LATEST_SECONDS - 1
    sync.fix_stored_text(ctx)
    assert not ctx.stats["retouched"]


def test_nothing_is_corrected_in_the_quiet_hours(sync, monkeypatch, tmp_path: Path) -> None:
    conn, _served, _store, context = _stored(sync, monkeypatch, tmp_path)
    monkeypatch.setattr(sync, "queue_is_quiet", lambda: True)
    sync.fix_stored_text(context())
    assert sync.retouch_status(conn)["done"] == 0
    monkeypatch.setattr(sync, "queue_is_quiet", lambda: False)
    sync.retouch_stored(context(), sync.time.time() + 60)
    monkeypatch.setattr(sync, "queue_is_quiet", lambda: True)
    sync.rebundle_local(context(), sync.time.time() + 60)
    assert sync.retouch_status(conn)["bundles_done"] == 0


def test_a_failed_upload_changes_nothing_served_and_is_tried_again(sync, monkeypatch, tmp_path: Path) -> None:
    conn, served, store, context = _stored(sync, monkeypatch, tmp_path)
    before = _content(served)
    with monkeypatch.context() as m:
        m.setattr(sync, "upload_to_r2", lambda *_a, **_k: False)
        ctx = context()
        sync.fix_stored_text(ctx)
    assert ctx.stats["rebundle_failed"] == 2 and _content(served) == before and sync.retouch_status(conn)["bundles_done"] == 0
    # One that R2 is still waiting for is left to the retry queue, one the server does not hold comes from R2.
    served.execute("UPDATE objects SET updated_at=? WHERE key=?", (sync.WAITING_FOR_R2, f"notices/{NID}.json.gz"))
    served.execute("DELETE FROM objects WHERE key=?", (f"notices/{OTHER}.json.gz",))
    monkeypatch.setattr(sync, "r2_get_object", lambda _ctx, key: store.get(key))
    sync.fix_stored_text(context())
    assert sync.retouch_status(conn)["bundles_done"] == 1 and sync.UNREADABLE_PAGE_TEXT in _bundle(store, OTHER)["files"][1]["text"]


def test_files_not_checked_for_a_reread_wait(sync, monkeypatch, tmp_path: Path) -> None:
    conn, _served, _store, context = _stored(sync, monkeypatch, tmp_path)
    conn.execute("UPDATE blobs SET checked=NULL WHERE sha256='sha3'")
    sync.retouch_stored(context(), sync.time.time() + 60)
    assert sync.retouch_status(conn)["done"] == 3


def test_a_whole_run_corrects_new_and_stored_text(sync, monkeypatch, tmp_path: Path) -> None:
    conn, served, store, _context = _stored(sync, monkeypatch, tmp_path)
    new = "d" * 32
    sam = FakeSam(sync, {_rid(0): ("New.txt", "The o\ufb03ce".encode())}, {new: {"rids": [_rid(0)]}})
    _setup_run(sync, monkeypatch, sam, search=[{"noticeId": new, "resourceLinks": [sync.public_download_url(_rid(0))], "postedDate": TODAY}], r2=store)
    monkeypatch.setattr(sync, "enqueue_flagged", lambda _ctx: None)
    status = sync.run_sync(7)
    assert status["ok"] and status["retouch"] == {"total": 5, "done": 5, "bundles_total": 2, "bundles_done": 2, "text_rev": 1}
    entry, = _bundle(store, new)["files"]
    assert entry["text"] == "The office" and entry["text_rev"] == 1 and entry["chars"] == 10
    assert conn.execute("SELECT COUNT(*) FROM blobs_prev WHERE text_rev IS NULL").fetchone()[0] == 4  # the new file's own words too
    public = json.loads(served.execute("SELECT body FROM objects WHERE key='_status.json'").fetchone()[0])
    assert "retouch" not in public and public["last_run_uploaded"] == 1
    # The hosted answers cached with the old text go when only bundles were rebuilt.
    monkeypatch.setattr(sync, "RETOUCH_MODE", "undo")
    _setup_run(sync, monkeypatch, sam, r2=store)
    again = sync.run_sync(7)
    assert again["changed_at"] > status["changed_at"] and _bundle(store, new)["files"][0]["text"] == "The o\ufb03ce"


def test_a_writer_lets_answers_go_first(sync, monkeypatch, tmp_path: Path) -> None:
    _conn, served, _store, _context = _stored(sync, monkeypatch, tmp_path)
    key = f"notices/{NID}.json.gz"
    reading = sqlite3.connect(f"file:{sync.SERVING_DB}?mode=ro", uri=True, isolation_level=None)
    rows = reading.execute("SELECT key FROM objects")
    rows.fetchone()  # an answer half read
    waits = []

    def asleep(_seconds: float) -> None:
        # Between its tries the writer holds nothing, so another answer can start.
        other = sqlite3.connect(f"file:{sync.SERVING_DB}?mode=ro", uri=True, timeout=0)
        waits.append(other.execute("SELECT COUNT(*) FROM objects").fetchone()[0])
        other.close()
        rows.fetchall()
    monkeypatch.setattr(sync.time, "sleep", asleep)
    assert sync.save_for_serving(key, b"x" * 3_000_000, "now") and waits == [3]
    assert served.execute("SELECT updated_at, length(body) FROM objects WHERE key=?", (key,)).fetchone() == ("now", 3_000_000)


def test_the_dry_run_counts_and_writes_nothing(sync, monkeypatch, tmp_path: Path) -> None:
    conn, _served, _store, _context = _stored(sync, monkeypatch, tmp_path)
    before = _blobs(conn)
    counts = sync.retouch_dry_run(sync.DB_PATH)
    assert counts["any"] == {"attachments": 3, "distinct_files": 3, "bundles": 2}
    assert Counter({k: v["distinct_files"] for k, v in counts.items() if v["distinct_files"]}) == {"any": 3, "image_labels": 1, "joined_letters": 1, "coded_pages": 1}
    assert _blobs(conn) == before
