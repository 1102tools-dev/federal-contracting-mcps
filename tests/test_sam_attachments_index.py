"""sam_attachments_index.py builds the search index over attachment text and keeps it in step; the query server answers from it."""
import asyncio
import fcntl
import gzip
import importlib.util
import json
import os
import re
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
            db.execute("INSERT INTO passages_fts (passages_fts) VALUES ('integrity-check')")
            old = {number for number, in db.execute("SELECT text FROM words_left")}
            marked = int(db.execute("SELECT value FROM meta WHERE key = 'marks_from'").fetchone()[0])
            db.execute(f"CREATE VIRTUAL TABLE temp.again USING fts5(text, content='', tokenize='{index.TOKENIZER}')")
            for number, words in db.execute("SELECT id, text FROM passages_text").fetchall():
                db.execute("INSERT INTO again (rowid, text) VALUES (?, ?)", (number, words if number >> 16 in old else index._with_marks(words) if number >> 16 >= marked else index.indexed_words(words)))
            held = []
            for name, schema in (("passages_fts", "main"), ("again", "temp")):
                db.execute(f"CREATE VIRTUAL TABLE temp.{name}_words USING fts5vocab({schema}, {name}, instance)")
                held.append(db.execute(f"SELECT term, doc, offset FROM {name}_words ORDER BY 1, 2, 3").fetchall())
            assert held[0] == held[1]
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


OCR_NOTE = "[This page was read from an image. Check figures against the original file.]"
SCANNED = "\n\n".join(f"--- Page {page} ---\n{OCR_NOTE}\n{words}" for page, words in enumerate(
    ("Solicitation 36C24E-26-AP-0462 \U0001f600 for boiler repair.", "The boiler is inspected.", "Delivery is in ten days."), 1))


def test_what_the_reader_says_is_not_in_the_index(served):
    served.put(A, ("scan.pdf", SCANNED))
    served.update()
    for words in ('"check figures against the original file"', "image", "figures", '"read from an image"', "file"):
        assert served.find(words) == [], words
    assert served.find("boiler") == [(A, 0)] and served.find("boiler NOT image") == [(A, 0)]
    # The rest keeps its page and its place in the text get_opportunity shows.
    utf16 = SCANNED.encode("utf-16-le")
    found = list(index.passages_of(index.served_text(SCANNED)))
    assert [(page, words.split()[0]) for page, _at, _own, words in found] == [(1, "Solicitation"), (2, "The"), (3, "Delivery")]
    for _page, at, own, words in found:
        assert utf16[2 * at:2 * (at + own)].decode("utf-16-le") == words.partition(index.PAGE_END)[0]
    served.check()


def constants(path):
    """The notes named in a reader's source, joined as Python joins them."""
    source = path.read_text()
    names = ("STRUCK_PAGE|STRUCK_FILE|OCR_PAGE|EQUATION|HIDDEN_SHEET|CHECKBOXES|OLD_WORD|UNREADABLE_PAGE|BLANKS_LEFT_OUT|XFA_PAGE_TEXT|PLACEHOLDER_PAGE_TEXT"
             "|UNREADABLE_PAGE_TEXT|IMAGE_PAGE_TEXT")
    return {match[1]: eval(match[2]) for match in re.finditer(rf'(?m)^({names}) = (\(?"[^\n]*(?:\n +"[^\n]*)*)$', source)}  # noqa: S307


def test_every_note_a_reader_writes_is_left_out_and_no_offset_moves():
    notes = constants(ROOT / "deploy/origin/attachment_reader.py")
    assert len(notes) == 11
    # A new note in the reader has to be added to the index's list too.
    written = set(re.findall(r'(?m)^([A-Z_]+) = \(?"\[[A-Z]', (ROOT / "deploy/origin/attachment_reader.py").read_text()))
    assert written == set(notes)
    said = [*notes.values(), *constants(ROOT / "deploy/origin/sam-attachments/sync.py").values(),
            "[This file is too long to be read whole. Left out: rows after 1,000 on sheet Rates [old] \U0001f600. Open the original on SAM.gov.]",
            "... [truncated >1,000 rows]", "... [truncated: 4 additional sheets omitted \u2014 open original on SAM.gov]",
            "=== Slide 4 ===", "=== Notes 4 ===", "=== Filled-in values ===", "=== Text boxes, content controls and nested tables ==="]
    for note in said:
        text = f"before\n{note}\nafter \U0001f600 end"
        (_page, at, own, words), = index.passages_of(text)
        assert words.split() == ["before", "after", "\U0001f600", "end"], note
        assert (at, own, index.units(words)) == (0, index.units(text), index.units(text)), note
        # At the end nothing is left of it, and a passage of nothing else is none.
        assert [words for *_, words in index.passages_of(f"before\n{note}")] == ["before"], note
        assert not list(index.passages_of(f"--- Page 1 ---\n{note}\n\n--- Page 2 ---\n{note}")), note
    after = ["--- [OCR did not finish on page 3 \u2014 open original on SAM.gov] ---", "--- [OCR time budget reached: OCR finished 1 of 4 scanned pages \u2014 open original on SAM.gov] ---",
             "--- [OCR capped at 200 of 300 scanned pages \u2014 open original on SAM.gov] ---",
             "--- [OCR text on pages 1, 2 looks like drawing or image noise (few real words); it is unreliable \u2014 open original on SAM.gov] ---",
             "--- [Unreadable text (a font with no character map) on page 2 was not recovered \u2014 open original on SAM.gov] ---"]
    text = "--- Page 1 ---\none\n\n=== Form content (dynamic XFA form; layout not kept) ===\nName: Ada\n\n" + "\n\n".join(after)
    assert [(page, words.strip()) for page, _at, _own, words in index.passages_of(text)] == [(1, "one"), (None, "Name: Ada")]
    assert not list(index.passages_of("\n\n".join(after)))  # a file none of whose pages gave text
    # A sheet's name is the file's; the numbers of footnotes are the reader's, their words are not.
    text = "=== Sheet: Option rates ===\n[This sheet is hidden in the file.]\nshall comply[footnote 1] with\n[Footnote 1: See 52.212-4.]"
    (_page, at, own, words), = index.passages_of(text)
    assert words.split() == ["Option", "rates", "shall", "comply", "with", "See", "52.212-4.]"]
    assert at == 11 and words == index.without_notes(text)[11:]
    # Wording of a file that only resembles a note stays.
    for text in ("This page was read from an image.", "[This page is blank]", "[Note 1: see below]", "--- [Notes] ---\nEnd.", "Slide 4", "[ ] file"):
        assert index.without_notes(text) == text


def before_the_fix(served, monkeypatch):
    """An index as it was made while the notes were still indexed."""
    with monkeypatch.context() as then:
        never = re.compile(r"(?!)")
        for notes in ("_READER_NOTES", "_SHEET", "_NOTES_AFTER"):
            then.setattr(index, notes, never)
        served.update()
    db = index.connect(served.live, write=True)
    db.execute("DELETE FROM meta WHERE key LIKE 'notes_%'")
    db.close()


def test_texts_indexed_with_the_notes_are_done_again_and_no_others(served, monkeypatch):
    monkeypatch.setattr(index, "REINDEX_PIECE", 1)
    monkeypatch.setattr(index, "REINDEX_PAUSE_SECONDS", 0)
    served.put(A, ("plain.txt", "alpha bravo"), ("scan.pdf", SCANNED))
    served.put(B, ("scan.pdf", SCANNED), ("rates.xlsx", "=== Sheet: Rates ===\n[This sheet is hidden in the file.]\nLabor | 10"))
    served.put(C, ("old.pdf", f"--- Page 1 ---\n{OCR_NOTE}\nboiler room"))
    before_the_fix(served, monkeypatch)
    assert served.find("figures") == [(A, 1), (B, 0), (C, 0)] and len(index.notes_left(served.live)) == 4

    # An ordinary run does not change them: their text is the same. What it adds is without the notes.
    served.put(C, ("old.pdf", "boiler room, read again"))
    served.put(D, ("new.pdf", f"--- Page 1 ---\n{OCR_NOTE}\nboiler house"))
    served.update()
    assert served.find("figures") == [(A, 1), (B, 0)] and len(index.notes_left(served.live)) == 3

    held = dict(index.connect(served.live).execute("SELECT id, passages FROM texts"))
    before = served.live.read_bytes()
    asked = []
    line, left = index.reindex_notes(served.path, budget_s=60, stop=lambda: asked.append(1) or len(asked) > 1)
    assert (left, len(index.notes_left(served.live))) == (2, 2) and "2 left to look at" in line and served.live.read_bytes() != before
    served.building.write_bytes(b"half a copy")  # one that was killed
    line, left = index.reindex_notes(served.path, budget_s=60)
    assert left == 0 and index.reindex_notes(served.path, budget_s=60) == ("no text is left to look at", 0)
    assert served.find("figures") == served.find("sheet") == [] and served.find("boiler") == [(A, 1), (B, 0), (C, 0), (D, 0)]
    after = dict(index.connect(served.live).execute("SELECT id, passages FROM texts"))
    assert len(after) == len(held) and len(held.keys() - after) == 2  # the scan and the sheet, under new numbers
    served.check()
    assert not served.building.exists() and served.update().startswith("in step")

    # As a new index would have it.
    rows = ("SELECT nf.notice_id, nf.file, t.hash, t.chars, t.passages, p.page, p.at, p.own, p.packed FROM notice_files nf JOIN texts t ON t.id = nf.text_id "
            "JOIN passages p ON p.id >> 16 = t.id ORDER BY 1, 2, p.id")
    done = index.connect(served.live).execute(rows).fetchall()
    index.remove(served.path)
    served.update()
    assert done == index.connect(served.live).execute(rows).fetchall() and index.notes_left(served.live) == []


def test_a_text_that_changed_since_is_left_to_the_next_update(served, monkeypatch):
    served.put(A, ("scan.pdf", SCANNED))
    before_the_fix(served, monkeypatch)
    served.put(A, ("scan.pdf", SCANNED.replace("ten", "nine")))
    assert "0 indexed again without the reader's notes, 1 left for the next update" in index.reindex_notes(served.path, budget_s=60)[0]
    served.update()
    assert served.find("figures") == [] and served.find("nine") == [(A, 0)]
    served.check()


def test_the_command_does_not_run_beside_a_load(served, tmp_path, monkeypatch, capsys):
    paths = [str(served.path), str(tmp_path / "sync.lock")]
    pinned = []
    monkeypatch.setattr(index.os, "sched_setaffinity", lambda pid, cores: pinned.append(list(cores)), raising=False)
    monkeypatch.setattr(index.os, "nice", lambda _by: 10)
    monkeypatch.setattr(index.signal, "signal", lambda *_: None)
    unit = (ROOT / "deploy/origin/sam-attachments-sync.service").read_text()
    served.put(A, ("scan.pdf", SCANNED))
    before_the_fix(served, monkeypatch)
    before = served.live.read_bytes()
    with pytest.raises(SystemExit):  # without the lock there is no telling whether the job runs
        index.main(["--reindex-notes", *paths])
    (tmp_path / "sync.lock").touch()
    monkeypatch.setattr(index, "_loads_running", lambda: ["sam-history-sync.service"])
    assert index.main(["--reindex-notes", *paths]) == 3 and "sam-history-sync.service running" in capsys.readouterr().out
    monkeypatch.setattr(index, "_loads_running", lambda: [])
    with open(tmp_path / "sync.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert index.main(["--reindex-notes", *paths]) == 3 and "the attachments job is running" in capsys.readouterr().out
    assert served.live.read_bytes() == before and index.main(["--check", paths[0]]) == 3
    assert index.main(["--reindex-notes", *paths]) == 0 and index.main(["--check", paths[0]]) == 0
    assert "0 texts left to look at" in capsys.readouterr().out and served.find("figures") == []
    assert f"AllowedCPUs={pinned[0][0]}-{pinned[0][-1]}\n" in unit


def symbols(served):
    """(word, text's hash, page) of every row, with what each index numbers its own way left out."""
    db = index.connect(served.live)
    try:
        return sorted(db.execute("SELECT word, hash, passage & 65535 FROM symbol_words LEFT JOIN texts ON id = passage >> 16").fetchall(), key=str)
    finally:
        db.close()


def before_the_table(served):
    """The index as code from before symbol_words made it."""
    db = index.connect(served.live, write=True)
    db.executescript("DROP TABLE symbol_words; DROP TABLE symbols_left; DELETE FROM meta WHERE key = 'symbols_next'")
    db.close()


def test_the_words_with_symbols_of_a_text():
    words = index.symbol_words
    assert words("C++, c# and .NET; ASP.NET, example.net...x C ++") == {"c++", "c#", ".net"}
    assert words("50% 0.50% $5 $5,000 $5.00 100%%") == {"50%", "50% ", "$5", "$5 ", "100%%"}
    assert words("R&D, A & E; (OASIS+) @navy a@b #1") == {"r&", "&d", "a&", "&e", "oasis+", "@navy", "a@", "@b", "#1"}
    assert words("CAF\u00c9+ \u0130# plain words, 52.212-4 __ ++ &") == {"cafe+", "i#"}
    assert words("x" * 50 + "+" * 50) == {"x" * index.SYMBOL_WORD_CHARS + "+" * index.SYMBOL_RUN}


def test_the_query_server_reads_the_table_as_it_was_written():
    pytest.importorskip("starlette")
    srv = load("sam_history_server_keys_test", ROOT / "deploy/origin/sam-history/server.py")
    assert (srv.SYMBOL_WORD_CHARS, srv.SYMBOL_RUN, srv.PART_OF_NUMBER) == (index.SYMBOL_WORD_CHARS, index.SYMBOL_RUN, index.PART_OF_NUMBER)
    every = [chr(code) for code in range(0x20, 0x3000) if not 0xD800 <= code < 0xE000]
    assert [srv._fold(one) for one in every] == [index.fold(one) for one in every] and all(len(index.fold(one)) == 1 for one in every)

    texts = ["C++ c", "C+", "C+++", "/C++/", "C ++", "C#", ".NET", "ASP.NET", "..NET", ".network", "50%", "0.50%", "1,50%", "50%%", "150%", "50 %", "$5", "$5,000", "$5.00", "$5,00", "$$5", "$50",
             "R&D", "R & D", "R&DX", "R D", "R&&D", "#contracts", "#contract", "c" * 45 + "+", "c" * 40 + "+", "C++ developer", "C++.developer", "\u00c9+ e+", "+C++#", "a_c++"]
    how = lambda words, *gaps, star=False: {"words": [word.split("|") for word in words.split()], "gaps": list(gaps), "star": star}
    terms = [how("C", "", "++"), how("C", "", "+"), how("C", "", "#"), how("NET", ".", ""), how("50", "", "%"), how("0 50", "", ".", "%"), how("5", "$", ""), how("5 000", "$", " ", ""), how("5", "$", "", star=True),
             how("R D", "", "&", ""), how("contract", "#", "", star=True), how("contract", "#", ""), how("c" * 45, "", "+"), how("c" * 40, "", "+"), how("C developer|developers", "", "++ ", ""), how("e", "", "+"), how("C", "+", "++#")]
    for term in terms:
        ranges = json.loads(srv._symbol_keys(json.dumps([term]), "[]"))
        for text in texts:
            listed = [whole for first, last, bit, whole in ranges for word in index.symbol_words(text) if first <= word <= last]
            has = bool(srv._exact_words(index.pack(text), json.dumps([term]), "[]"))
            assert (has and listed) or (not has and not any(listed)), (term, text)
    assert json.loads(srv._symbol_keys(json.dumps(terms[:2]), json.dumps(terms[2:3]))) == [["c#", "c#", 1, 1], ["c++", "c++", 2, 1], ["c+", "c+", 4, 1]]
    assert srv._symbol_keys(json.dumps([terms[0], how("C|D", "", "+")]), "[]") is None  # not covered: the pages are read


def test_an_update_adds_the_symbol_words_of_new_texts_and_drops_those_of_removed_ones(served):
    served.put(A, ("a.txt", "C++ here"), ("b.txt", "50% there"))
    served.update()
    assert [word for word, _, _ in symbols(served)] == ["50%", "c++"] and index.symbols_filled(served.live)
    served.put(A, ("a.txt", "C++ here"))
    served.put(B, ("c.txt", "R&D, and C++ too"))
    served.update()
    assert [word for word, _, _ in symbols(served)] == ["&d", "c++", "c++", "r&"] and index.symbols_filled(served.live)
    served.drop(B)
    served.update()
    assert [word for word, _, _ in symbols(served)] == ["c++"] and index.symbols_left(served.live) == []
    served.check()


def test_texts_from_before_the_table_are_filled_in_and_the_rest_of_the_index_stays(served, monkeypatch):
    monkeypatch.setattr(index, "FILL_PIECE", 1)
    monkeypatch.setattr(index, "REINDEX_PAUSE_SECONDS", 0)
    for notice, text in ((A, "C++ here"), (B, "50% there"), (C, "none")):
        served.put(notice, ("a.txt", text))
    served.update()
    whole = symbols(served)
    before_the_table(served)
    assert len(index.symbols_left(served.live)) == 3 and not index.symbols_filled(served.live)

    # An ordinary run makes the table, for what it adds; the others wait.
    served.put(D, ("d.txt", "OASIS+"))
    served.update()
    assert [word for word, _, _ in symbols(served)] == ["oasis+"] and len(index.symbols_left(served.live)) == 3 and not index.symbols_filled(served.live)
    rows = "SELECT * FROM passages ORDER BY id"
    held = index.connect(served.live).execute(rows).fetchall()

    asked = []
    line, left = index.fill_symbols(served.path, budget_s=60, stop=lambda: asked.append(1) or len(asked) > 1)
    assert left == 2 and "2 texts left" in line and len(index.symbols_left(served.live)) == 2 and not index.symbols_filled(served.live)
    served.building.write_bytes(b"half a copy")  # one that was killed
    assert index.fill_symbols(served.path, budget_s=60)[1] == 0 and index.symbols_filled(served.live) and not served.building.exists()
    assert index.fill_symbols(served.path, budget_s=60) == ("no text is left to fill", 0)
    assert [row for row in symbols(served) if row[0] != "oasis+"] == whole
    assert index.connect(served.live).execute(rows).fetchall() == held and served.update().startswith("in step")
    served.check()

    # Code from before the table, put back for a while: it adds one text and removes another without a word to the table.
    db = index.connect(served.live, write=True)
    last, = db.execute("SELECT max(id) FROM texts").fetchone()
    db.execute("DELETE FROM symbol_words WHERE passage >> 16 = ?", (last,))
    db.execute("INSERT INTO symbol_words VALUES ('gone+', ?)", ((last + 9) << 16,))
    db.execute("UPDATE meta SET value = ? WHERE key = 'symbols_next'", (str(last),))
    db.close()
    assert index.symbols_left(served.live) == [last] and not index.symbols_filled(served.live)
    served.put(E, ("e.txt", "C# too"))
    served.update()
    assert index.symbols_left(served.live) == [last] and not index.symbols_filled(served.live)
    assert index.fill_symbols(served.path, budget_s=60)[1] == 0 and index.symbols_filled(served.live)
    assert [word for word, _, _ in symbols(served)] == ["50%", "c#", "c++", "oasis+"]


def test_the_fill_command_does_not_run_beside_a_load(served, tmp_path, monkeypatch, capsys):
    paths = [str(served.path), str(tmp_path / "sync.lock")]
    monkeypatch.setattr(index.os, "sched_setaffinity", lambda pid, cores: None, raising=False)
    monkeypatch.setattr(index.os, "nice", lambda _by: 10)
    monkeypatch.setattr(index.signal, "signal", lambda *_: None)
    served.put(A, ("a.txt", "C++ here"))
    served.update()
    before_the_table(served)
    before = served.live.read_bytes()
    with pytest.raises(SystemExit):
        index.main(["--fill-symbols", *paths])
    assert "--fill-symbols needs the job's sync.lock" in capsys.readouterr().err
    (tmp_path / "sync.lock").touch()
    monkeypatch.setattr(index, "_loads_running", lambda: ["sam-history-sync.service"])
    assert index.main(["--fill-symbols", *paths]) == 3 and "sam-history-sync.service running" in capsys.readouterr().out
    monkeypatch.setattr(index, "_loads_running", lambda: [])
    with open(tmp_path / "sync.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert index.main(["--fill-symbols", *paths]) == 3 and "the attachments job is running" in capsys.readouterr().out
    assert served.live.read_bytes() == before and index.main(["--check-symbols", paths[0]]) == 3
    assert "1 texts left to fill; searches do not use the table" in capsys.readouterr().out
    assert index.main(["--fill-symbols", *paths]) == 0 and index.main(["--check-symbols", paths[0]]) == 0
    assert "0 texts left to fill; searches use the table" in capsys.readouterr().out


def test_the_worker_tests_search_an_index_made_by_this_code(served):
    """UPDATE_FIXTURE=1 makes it again."""
    for notice, bundle in json.loads((FIXTURE / "bundles.json").read_text()).items():
        served.put(notice, body=gzip.compress(json.dumps(bundle).encode()))
    served.update()
    older(served)  # what those tests have in place of the query server does not know indexed_words; test_sam_across_notices_origin.py has the server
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
                "SELECT * FROM notice_files ORDER BY 1, 2", "SELECT * FROM symbol_words ORDER BY 1, 2", "SELECT * FROM symbols_left", "SELECT notice_id FROM notices ORDER BY 1", "SELECT value FROM meta WHERE key = 'schema_version'")]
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


def test_a_word_with_its_symbols():
    pytest.importorskip("starlette")
    srv = load("sam_history_server_symbols_test", ROOT / "deploy/origin/sam-history/server.py")
    how = lambda words, *gaps, star=False: {"words": [word.split("|") for word in words.split()], "gaps": list(gaps), "star": star}

    def found(text, *hows):
        """What of the text is found, each function in agreement."""
        packed, asked = index.pack(text), json.dumps(hows)
        utf16 = text.encode("utf-16-le")
        places = json.loads(srv._exact_spans(packed, asked, 10**6))
        spans = [utf16[2 * a:2 * b].decode("utf-16-le") for a, b in zip(places[::2], places[1::2])]
        assert bool(spans) == bool(srv._exact_words(packed, asked, "[]")) == bool(srv._exact_words(packed, "[]", asked)) == bool(srv._exact_rank(packed, asked, 20))
        assert bool(spans) == bool(srv._exact_text(text, asked)) or len(hows) > 1
        return spans

    cpp, net, half, cap = how("C", "", "++"), how("NET", ".", ""), how("50", "", "%"), how("5 000", "$", " ", "")
    assert found("C/C++, c++17 and (C++)", cpp) == ["C++", "c++", "C++"]
    assert found("\U0001f600 C++ \u2022 caf\u00e9", cpp) == ["C++"]
    for other in ("C, c. (c)(1) C+ C+++ ABC++ C ++ C#", "", "++"):
        assert found(other, cpp) == [], other
    assert found("a .NET app, Mono/.net 8", net) == [".NET", ".net"]
    for other in ("Cargo Net", "example.net", "ASP.NET", "...net", ".network"):
        assert found(other, net) == [], other
    assert found("50%, (50%) 35-50%", half) == ["50%"] * 3
    for other in ("Page 25 of 50", "52.222-50", "0.50%", "150%", "50 %", "50 percent"):
        assert found(other, half) == [], other
    assert found("$5,000 or $5,000.00", cap) == ["$5,000"] * 2 and found("5,000 $5,000,000 $15,000", cap) == []
    assert found("R&D, R & D, r&d", how("R D", "", "&", "")) == ["R&D", "R & D", "r&d"] and found("R D R. D. R&DX", how("R D", "", "&", "")) == []
    # Between the words of a phrase anything but letters and digits, and any of the spellings of the last.
    assert found("C++ developer; C++-developers; C developer", how("C developer|developers", "", "++ ", "")) == ["C++ developer", "C++-developers"]
    assert found("#contracts #contract", how("contract", "#", "", star=True)) == ["#contracts", "#contract"]
    # Without case or accents, as in the index.
    assert found("CAF\u00c9+ cafe+ caf\u00e9", how("caf\u00e9", "", "+")) == ["CAF\u00c9+", "cafe+"]
    assert found("\u0130 cafe+", how("cafe", "", "+")) == ["cafe+"]

    both = json.dumps([cpp, half])
    pack = index.pack
    assert [srv._exact_words(pack(text), both, json.dumps([net])) for text in ("C++", "50%", "C++ 50% .NET", ".NET", "c")] == [2, 4, 7, 1, 0]
    assert json.loads(srv._exact_spans(pack("C++ and C++"), json.dumps([cpp]), 8)) == [0, 3]  # the second is the next passage's
    near, far, once = (json.loads(srv._exact_rank(pack(text), both, 20)) for text in ("C++ word 50%", f"C++ {'word ' * 21}50%", "C++"))
    assert near[1] == 1 and far[1] == 0 and once[1] == 0 and near[0] > once[0] > 0
    assert json.loads(srv._exact_rank(pack("C++ C++ word"), json.dumps([cpp]), 20))[0] > json.loads(srv._exact_rank(pack("C++ c c c c"), json.dumps([cpp]), 20))[0]

    snippet = lambda text, hows, most=6: srv._exact_snippet(pack(text), hows, "<", ">", "~", most)
    assert snippet("a c b c C++ d e", json.dumps([cpp]), 20) == "a c b c <C++> d e"
    assert snippet("one two three four five C++ six seven eight nine", json.dumps([cpp]), 5) == "~four five <C++> six seven~"
    assert snippet(f"C++ {'x ' * 50}50% y C++ z", both) == "~x x <50%> y <C++> z"  # where both are
    assert snippet(f"{'x ' * 50}.NET", json.dumps([net]), 1) == "~<.NET>" and snippet(f"C++ {'x ' * 50}", json.dumps([cpp]), 1) == "<C++>~"
    assert snippet("none", both) == ""

    # Lines of thousands of signs, as forms have, are read quickly.
    began = time.monotonic()
    for long in ("+ " * 4000, "_" * 8000, "50" * 4000, "5 " * 4000, "C " * 4000, "C++ " * 2000, "%" * 8000):
        for asked in (both, json.dumps([how("C developer", "", "++ ", "")]), json.dumps([cap]), json.dumps([how("5 5 5", "", " ", " ", "%")])):
            srv._exact_words(pack(long), asked, asked), srv._exact_rank(pack(long), asked, 20), srv._exact_snippet(pack(long), asked, "<", ">", "", 64)
    assert time.monotonic() - began < 3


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


# ---------- matching: single characters, page ends, broken words, short codes, numbers ----------

BREAK = "--- Page 1 ---\nAn active 800-171 assessment score posted in SPRS\n\n--- Page 2 ---\nat the time of award evaluation. R&D here.\n--- Page 3 ---\n\U0001f600 Last"


def test_single_characters_are_indexed_as_the_letters_and_digits_they_stand_for():
    plain = index.plain_characters
    assert plain("speci\ufb01cations a\ufb00ect o\ufb03ce ba\ufb04e \ufb02ow") == "specifications affect office baffle flow"
    assert plain("CO\u2082 C\u2082H\u2086 ft\u00b2 m\u00b3/h 5\u1d57\u02b0 \uff21\uff11 \U0001d400b") == "CO2 C2H6 ft2 m3/h 5th A1 Ab"
    # A raised digit after a number is a power or a footnote; a fraction is two numbers, and the query server looks for both.
    for same in ("10\u00b3 10\u00b2\u00b3 2019\u00b9", "\u00bd 3\u00bd", "45\u00ba 1\u00aa", "r\u00e9sum\u00e9 \u2462 \u2122 plain"):
        assert plain(same) == same


def test_a_page_ends_with_the_first_words_of_the_next():
    text = index.served_text(BREAK)
    utf16 = text.encode("utf-16-le")
    first, second, third = index.passages_of(text)
    for _page, at, own, words in (first, second, third):
        mine, _, more = words.partition(index.PAGE_END)
        assert utf16[2 * at:2 * (at + own)].decode("utf-16-le") == mine
        if more:  # as far away as in the text
            following = at + index.units(words) - index.units(more.lstrip())
            assert utf16[2 * following:].decode("utf-16-le").startswith(more.lstrip())
    assert first[3].endswith("at the time of award evaluation. R&D here") and second[3].endswith("Last") and index.PAGE_END not in third[3]
    assert index.indexed_words(first[3]).split()[-3:] == ["\ue000evaluation.", "\ue000R&\ue000D", "\ue000here"]
    # At most so many words, whole ones; none of what comes after the last page or before the first; no character of the file's own is taken for the end.
    pages = "\n".join(f"--- Page {page} ---\n{words}" for page, words in ((1, "one\x1dtwo"), (2, " ".join(f"w{i}" for i in range(90))), (3, "x" * 500), (4, "end")))
    found = [words.partition(index.PAGE_END) for *_, words in index.passages_of(f"Cover\n{pages}\n--- [Notes] ---\nEnd.")]
    assert [more.split() for _, _, more in found] == [[], [f"w{i}" for i in range(index.NEXT_WORDS)], [], ["end"], [], []]
    assert found[1][0].split() == ["one", "two"]


def test_a_word_broken_at_a_line_end_is_joined_only_when_the_text_shows_it_is_one():
    joined = lambda text: index._join_broken(text).replace(index.JOINED, "|")
    assert joined("Performance: perfor-\nmance standards") == "Performance: perfor|mance standards"
    for same in ("perfor-\nmance standards",  # nothing says it is one word
                 "onsite, on time, a site; on-\nsite", "costplus cost-plus cost-\nplus", "low-cost-\nplus costplus", "ab1-\ncd ab1cd", "nonfederal non-\nfederal"):
        assert joined(same) == same
    text = "Performance. perfor-\nmance"
    assert index.units(index._join_broken(text)) == index.units(text)


def older(served):
    """The index as code from before indexed_words made it: its words are those of the text."""
    db = index.connect(served.live, write=True)
    db.create_function("own", 1, lambda packed: index.pack(index.unpack(packed).partition(index.PAGE_END)[0].replace(index.JOINED, "-\n")))
    db.executescript("INSERT INTO passages_fts (passages_fts) VALUES ('delete-all'); UPDATE passages SET packed = own(packed);"
                     "INSERT INTO passages_fts (rowid, text) SELECT id, text FROM passages_text; DROP TABLE words_left; DELETE FROM meta WHERE key = 'words_next'; DELETE FROM symbol_words")
    db.executemany("INSERT INTO symbol_words VALUES (?, ?)", [(word, number) for number, words in db.execute("SELECT id, text FROM passages_text").fetchall()
                                                              for word in sorted(index.symbol_words(words))])
    db.close()


FI = "The speci\ufb01cations of CO\u2082."


def test_an_index_from_older_code_is_kept_in_step_and_then_built_anew(served, monkeypatch):
    monkeypatch.setattr(index, "COMMIT_NOTICES", 1)
    monkeypatch.setattr(index, "REINDEX_PAUSE_SECONDS", 0)
    for notice, text in ((A, FI), (B, BREAK), (C, "C++ and plain"), (D, FI + " Two")):
        served.put(notice, ("a.txt", text))
    served.update()
    assert index.words_left(served.live) == 0 and index.renew(served.path, budget_s=60)[1] == 0 and len(served.find("specifications")) == 2
    older(served)
    assert index.words_left(served.live) == 4 and served.find("specifications") == []

    # An ordinary run takes an old text out by the words it was indexed with, and adds new ones as they should be.
    served.drop(D)
    served.put(E, ("e.txt", FI + " Three"))
    served.update()
    assert served.find("specifications") == [(E, 0)] and index.words_left(served.live) == 3
    served.check()

    renewing = served.live.with_suffix(".renewing")
    before, asked = served.live.read_bytes(), []
    line, left = index.renew(served.path, budget_s=60, stop=lambda: asked.append(1) or len(asked) > 2)
    assert left == 2 and "the old index is still served" in line and served.live.read_bytes() == before and renewing.exists()
    # The job goes on meanwhile; what it changed is in the new index too.
    served.put(A, ("a.txt", "Changed"))
    served.put(E, ("e.txt", FI + " Four"))
    served.update()
    assert renewing.exists()
    numbers = {number for number, in index.connect(served.live).execute("SELECT id FROM texts")}
    line, left = index.renew(served.path, budget_s=60)
    assert left == 0 and "the new index is served" in line and not renewing.exists() and index.words_left(served.live) == 0
    assert served.find("specifications") == [(E, 0)] and served.find("changed") == [(A, 0)] and served.find("four") == [(E, 0)] and served.find("two") == []
    after = {number for number, in index.connect(served.live).execute("SELECT id FROM texts")}
    assert min(after) > max(numbers)  # no number names another text
    assert index.symbols_filled(served.live) and index.notes_left(served.live) == [] and served.update().startswith("in step")
    served.check()
    index.remove(served.path)
    assert not served.live.exists()


def test_what_a_page_has_only_as_part_of_longer_numbers():
    marks = lambda text: {mark.replace(index.NUMBER_MARK, "|") for mark in index.number_marks(text)}
    assert marks("Up to $1,250,000 per year") == {"|1", "|250", "|000", "to|1|", "|000|per"}
    assert marks("1,250 gallons") == {"|1", "|250", "|250|gallons"} and marks("1,250 gallons and 250 drums") == {"|1", "|250|gallons"}
    assert marks("1,250 gallons or 250 gallons") == {"|1"} and marks("675,008.12 in") == {"|675", "|008", "|12"}
    for none in ("250 gallons", "250, 300 and 400", "2026,250,300", "52.219,252", "1,2500", "no number, no mark", f"none{index.PAGE_END}1,250 gallons"):
        assert marks(none) == set(), none
    assert marks("\uff11,250 Caf\u00e9") == {"|1", "|250", "|250|cafe"}


def unmarked(served):
    """The index as code from before number_marks made it."""
    db = index.connect(served.live, write=True)
    db.create_function("words", 1, index.indexed_words)
    db.executescript("INSERT INTO passages_fts (passages_fts) VALUES ('delete-all'); INSERT INTO passages_fts (rowid, text) SELECT id, words(text) FROM passages_text;"
                     "DELETE FROM meta WHERE key IN ('marks_from', 'marks_next')")
    db.close()


def test_an_index_from_before_the_number_marks_is_kept_in_step_and_then_built_anew(served, server, monkeypatch):
    monkeypatch.setattr(index, "REINDEX_PAUSE_SECONDS", 0)
    for notice, text in ((A, "The ceiling is 250,000 dollars. " + FI), (B, "It holds 250 gallons."), (C, "Tanks of 1,250 gallons.")):
        served.put(notice, ("a.txt", text))
    served.update()

    def found(words):
        [answer] = server._run_index_sync([("SELECT DISTINCT nf.notice_id AS n FROM passages_fts JOIN notice_files nf ON nf.text_id = passages_fts.rowid >> 16 WHERE passages_fts MATCH ? ORDER BY 1", [words])], False)
        return "".join(row["n"][0] for row in answer["results"])

    asked = ['"250"', '"250 000"', '"ceiling is 250 000 dollars"', '"250 gallons"', '"is 250"', '"000"', '"gallons" AND ("250")', '"specifications"', '"250"*']
    new, before = ["b", "a", "a", "b", "", "", "b", "a", "abc"], ["abc", "a", "a", "bc", "a", "a", "bc", "a", "abc"]
    assert [found(words) for words in asked] == new and index.words_left(served.live) == 0
    conn = server._index_connection()
    try:  # of pages found before, a number is not asked again
        asks = lambda *queries: [query for _, [query] in server._widened(conn, [(" MATCH ", [query]) for query in queries])[0]]
        assert asks('"250"', '"250" ', '("250" OR "gallons") ') == ['("250" NOT "\ue001250")', '"250" ', '("250" OR "gallons") ']
        assert asks('"holds 250"', '"dollars"', 'NEAR("250" "is", 20)') == ['"holds 250"', '"dollars"', 'NEAR("250" "is", 20)']
    finally:
        conn.close()
    # The query of a server from before the marks finds the same with them as without.
    plain = [[notice[0] for notice, _ in served.find(words)] for words in asked]
    assert plain == [list(one) for one in before]
    unmarked(served)
    assert [found(words) for words in asked] == before and index.words_left(served.live) == 3

    # An ordinary run marks what it adds, and takes the others out by the words they were indexed with.
    served.drop(C)
    served.put(D, ("d.txt", "Pay 7,250 dollars."))
    served.update()
    assert index.words_left(served.live) == 2 and found('"250"') == "ab" and found('"7 250"') == "d"
    served.check()
    assert index.renew(served.path, budget_s=60)[1] == 0 and index.words_left(served.live) == 0 and found('"250"') == "b"
    served.check()

    # Code from before the marks adds one to such an index: all is to be built anew.
    db = index.connect(served.live, write=True)
    db.execute("UPDATE meta SET value = value - 1 WHERE key = 'marks_next'")
    db.close()
    assert index.words_left(served.live) == 1
    served.drop(D)
    served.update()
    assert index.words_left(served.live) == 2 and found('"250"') == "b"
    assert index.renew(served.path, budget_s=60)[1] == 0 and index.words_left(served.live) == 0


def test_a_text_that_older_code_added_to_a_new_index_is_known(served):
    served.put(A, ("a.txt", FI))
    served.update()
    db = index.connect(served.live, write=True)
    db.execute("UPDATE meta SET value = (SELECT max(id) FROM texts) WHERE key = 'words_next'")
    db.close()
    assert index.words_left(served.live) == 1
    served.put(B, ("b.txt", "other"))
    served.update()
    assert index.words_left(served.live) == 1


def test_a_bundle_that_cannot_be_read_does_not_keep_the_new_index_back(served, capsys):
    served.put(A, ("a.txt", FI))
    served.update()
    older(served)
    served.put(B, body=b"not a bundle")
    line, left = index.renew(served.path, budget_s=60)
    assert left == 0 and "1 failed" in line and served.find("specifications") == [(A, 0)] and "was not indexed" in capsys.readouterr().out


def test_the_renew_command_does_not_run_beside_a_load(served, tmp_path, monkeypatch, capsys):
    paths = [str(served.path), str(tmp_path / "sync.lock")]
    monkeypatch.setattr(index.os, "sched_setaffinity", lambda pid, cores: None, raising=False)
    monkeypatch.setattr(index.os, "nice", lambda _by: 10)
    monkeypatch.setattr(index.signal, "signal", lambda *_: None)
    served.put(A, ("a.txt", FI))
    served.update()
    older(served)
    before = served.live.read_bytes()
    with pytest.raises(SystemExit):
        index.main(["--renew", *paths])
    assert "--renew needs the job's sync.lock" in capsys.readouterr().err
    (tmp_path / "sync.lock").touch()
    monkeypatch.setattr(index, "_loads_running", lambda: ["sam-history-sync.service"])
    assert index.main(["--renew", *paths]) == 3 and "sam-history-sync.service running" in capsys.readouterr().out
    monkeypatch.setattr(index, "_loads_running", lambda: [])
    assert served.live.read_bytes() == before and index.main(["--check-words", paths[0]]) == 3
    assert index.main(["--renew", *paths]) == 0 and index.main(["--check-words", paths[0]]) == 0
    assert "0 texts indexed by older code" in capsys.readouterr().out and served.find("specifications") == [(A, 0)]


@pytest.fixture
def server(served, monkeypatch):
    pytest.importorskip("starlette")
    srv = load("sam_history_server_words_test", ROOT / "deploy/origin/sam-history/server.py")
    monkeypatch.setattr(srv, "INDEX_DB_PATH", str(served.live))
    notices = served.live.with_name("notices.sqlite")
    sqlite3.connect(notices).close()
    monkeypatch.setattr(srv, "NOTICES_DB_PATH", str(notices))
    monkeypatch.setattr(srv, "DB_PATH", str(served.live.with_name("none.sqlite")))
    return srv


SPANS = "SELECT p.page, p.at, match_spans(highlight(passages_fts, 0, '[1102tools:<]', '[1102tools:>]'), p.own) AS spans FROM passages_fts CROSS JOIN passages p ON p.id = passages_fts.rowid WHERE passages_fts MATCH ? ORDER BY 1, 2"


def test_the_server_knows_what_the_index_does_to_words(server):
    assert (server.PAGE_END, server.NEXT_PAGE, server.JOINED, server.NEXT_WORDS, server.NUMBER_MARK, server._GROUPED) == (index.PAGE_END, index.NEXT_PAGE, index.JOINED, index.NEXT_WORDS, index.NUMBER_MARK, index._GROUPED)
    every = [chr(code) for code in range(0x20, 0x1E000) if not 0xD800 <= code < 0xE000]
    assert [server._plain_characters("a" + one) for one in every] == [index.plain_characters("a" + one) for one in every]


@pytest.mark.parametrize("old", [False, True])
def test_a_phrase_is_found_over_a_page_end_and_in_its_other_spellings(served, server, old):
    served.put(A, ("a.pdf", BREAK), ("b.txt", FI + " 3\u00bd inch, \u00bd inch plywood, 1/4 inch"), ("c.txt", "Performance. perfor-\nmance standards are met"))
    served.update()
    if old:
        older(served)

    def places(match):
        """The text at each match, by page."""
        texts = [index.served_text(text).encode("utf-16-le") for text in (BREAK, FI + " 3\u00bd inch, \u00bd inch plywood, 1/4 inch", "Performance. perfor-\nmance standards are met")]
        out = []
        for row in server._run_index_sync([(SPANS, [match])], False)[0]["results"]:
            spans = json.loads(row["spans"])
            for start, end in zip(spans[::2], spans[1::2]):
                shown = [text[2 * (row["at"] + start):2 * (row["at"] + end)].decode("utf-16-le", "replace") for text in texts]
                out.append((row["page"], shown))
        return out

    said = lambda match, words, page=None: any(at == page and words in shown for at, shown in places(match))
    # Over the end of page 1, and named by it.
    over = "score posted in SPRS\n\n--- Page 2 ---\nat the time of award evaluation"
    assert said('"score posted in SPRS at the time of award evaluation"', over, 1) == (not old)
    assert len(places('"score posted in SPRS at the time of award evaluation"')) == (0 if old else 1)
    # The next page's words alone are on that page only, and so is a phrase of them.
    for match in ('"award"', '"time of award"', '"evaluation"*'):
        assert [page for page, _ in places(match)] == [2], match
    assert said('"specifications"', "speci\ufb01cations") == (not old) and said('"speci\ufb01cations"', "speci\ufb01cations")
    assert said('"CO2"', "CO\u2082") == (not old) and said('"CO\u2082"', "CO\u2082") and said('"specif"*', "speci\ufb01cations") == (not old)
    assert said('"1 2 inch plywood"', "\u00bd inch plywood") and said('"3 1 2 inch"', "3\u00bd inch") and said('"\u00bc inch"', "1/4 inch")
    assert said('"performance standards are met"', "perfor-\nmance standards are met") == (not old)
    # What the index has as typed is asked for as typed.
    conn = server._index_connection()
    try:
        asked = [(SPANS, ['"posted in SPRS"']), ("SELECT 1 FROM notices WHERE notice_id = ?", ['"posted in SPRS at"'])]
        assert server._widened(conn, asked) == (asked, False)
        listed = json.dumps(['"posted"', '"time of award"'])
        assert server._widened(conn, [(" MATCH ", [listed])]) == ([(" MATCH ", [listed])], False)
        over = json.dumps(["(\"SPRS at\" OR \"SPRS \ue000at\")", '"award"']) if not old else json.dumps(['"SPRS at"', '"award"'])
        assert server._widened(conn, [(" MATCH ", [json.dumps(['"SPRS at"', '"award"'])])]) == ([(" MATCH ", [over])], not old)
        near = 'NEAR("1 2 inch" "SPRS at", 20)'
        assert server._widened(conn, [(" MATCH ", [near])]) == ([(" MATCH ", [near])], False)
    finally:
        conn.close()


def test_what_leaves_the_server_is_as_written(served, server):
    text = "Performance. perfor-\nmance standards are met"
    served.put(A, ("c.txt", text))
    served.update()
    rows = server._run_index_sync([("SELECT unpack(packed) AS text, snippet(passages_fts, 0, '', '', '', 20) AS snip FROM passages_fts CROSS JOIN passages p ON p.id = passages_fts.rowid WHERE passages_fts MATCH ?", ['"standards"'])], False)[0]["results"]
    assert rows == [{"text": text, "snip": text}]
    # The wording around a match does not reach into the next page.
    mark = f"one {server.MATCH_OPEN}two{server.MATCH_CLOSE} three"
    assert server._wording(mark) == server._wording(f"{mark}\n{server.PAGE_END}   four five")


def test_short_codes_and_whole_numbers(served, server):
    how = lambda words, gaps, **more: json.dumps([{"words": [[word] for word in words.split()], "gaps": gaps, "star": False, **more}])
    has = lambda how, text: bool(server._exact_words(index.pack(text), how, "[]"))
    eight, warthog = how("8 a", ["", " ", ""], joins=["", "(", ")"]), how("A 10", ["", " ", ""], joins=["", "-", ""])
    for text in ("an 8(a) firm", "8(A)", "8 (a)", "8( a )", "SECTION 8(a)."):
        assert has(eight, text), text
    for text in ("7 7 8 8 A A B B", "8 a", "8. A", "18(a)", "1.8(a)", "8(ab)", "8) a)", "8(b)(a)"):
        assert not has(eight, text), text
    for text in ("the A-10 aircraft", "a-10", "A\u201310", "A\u201110", "A\u00ad10", "A-\n10", "A -10"):
        assert has(warthog, text), text
    for text in ("a 10% phase imbalance", "a. 10", "Group A - 10 units", "A-100", "A-10,000", "BA-10", "A(10)"):
        assert not has(warthog, text), text
    amount, area = how("675 008 12", ["", " ", " ", ""], number=True), how("250 000", ["", " ", ""], number=True)
    assert has(amount, "$675,008.12") and has(amount, "is 675,008.12.") and not has(amount, "$2,675,008.12")
    assert has(area, "$250,000.00") and has(area, "250,000, 300") and not has(area, "1,250,000") and not has(area, "250,000,000")
    # The codes are in the index's table, once every text is indexed by this code; numbers are not. Without the two keys all is as before.
    for text in ("an 8(a) firm", "8 (A)", "8( a )", "7 7 8 8 A A B B", "18(a)", "1.8(a)", "8(ab)", "the A-10", "A\u201310", "A-\n10", "A -10", "Group A - 10", "A-100", "A-10,000", "BA-10", "A(10)", "8-A"):
        for term, key in ((eight, "8(a)"), (warthog, "a-10")):
            assert json.loads(server._symbol_keys(term, "[]")) == [[key, key, 2, 1]] and has(term, text) == (key in index.short_codes(text)), (key, text)
    assert server._symbol_keys(eight, "[]", False) is None and server._symbol_keys(area, "[]") is None
    assert has(how("8 a", ["", " ", ""]), "8 8 A A") and has(how("250 000", ["", " ", ""]), "1,250,000")
    # A term with a symbol: over a page's end, not in the next page alone, and with a joined character.
    served.put(A, ("a.pdf", BREAK))
    served.update()
    packed = [row[0] for row in index.connect(served.live).execute("SELECT packed FROM passages ORDER BY id")]
    rd, evaluation = how("R D", ["", "&", ""]), how("SPRS at the time of award evaluation R D here", ["", *[" "] * 7, "&", " ", ""])
    assert [server._exact_words(one, rd, "[]") for one in packed] == [0, 2, 0] and [server._exact_words(one, evaluation, "[]") for one in packed] == [2, 0, 0]
    [[first, last, _, whole]] = [key for key in json.loads(server._symbol_keys(evaluation, "[]")) if key[0].endswith(" ")]
    assert not whole and index.connect(served.live).execute("SELECT passage & 65535 FROM symbol_words WHERE word BETWEEN ? AND ?", (first, last)).fetchall() == [(0,)]
    assert has(how("R D specifications", ["", "&", " ", ""]), "R&D speci\ufb01cations") and has(how("office R D", ["", " ", "&", ""]), "o\ufb03ce R&D")


def test_a_phrase_on_very_many_pages_is_not_looked_for_over_page_ends_across_notices(served, server, monkeypatch):
    served.put(A, ("a.pdf", BREAK), ("b.txt", "posted in SPRS at once"))
    served.update()
    monkeypatch.setattr(server, "COMMON_PAGES", 1)
    conn = server._index_connection()
    try:
        many, few = '"SPRS at"', '"SPRS at the"'
        for ranks in ("SELECT bm25(f) FROM f WHERE f MATCH ?", "SELECT exact_rank(x) FROM f WHERE f MATCH ?"):
            assert server._widened(conn, [(ranks, [many])]) == ([(ranks, [many])], False)
            assert server._widened(conn, [(ranks, [few])])[1]
        assert server._widened(conn, [(SPANS, [many])])[1]  # in one notice each place counts
        conn.set_authorizer(None)  # as when the connection is opened
        assert server._words_filled(conn)
    finally:
        conn.close()
    older(served)
    conn = server._index_connection()
    try:
        code = json.dumps([{"words": [["8"], ["a"]], "gaps": ["", " ", ""], "joins": ["", "(", ")"], "star": False}])
        conn.set_authorizer(None)
        assert not server._words_filled(conn) and conn.execute("SELECT symbol_keys(?, '[]')", (code,)).fetchone() == (None,)
    finally:
        conn.close()


def test_pages_get_opportunity_does_not_show_are_not_indexed(served):
    codes = "".join(chr(14 + i % 18) for i in range(300))
    shifted = "WKH DQG IRU ZLWK WKDW WKLV VKDOO " * 5
    viewer = "To view the full contents of this document, you need a later version of the PDF viewer."
    text = f"--- Page 1 ---\nalpha\n\n--- Page 2 ---\n{codes}\n\n--- Page 3 ---\n{shifted}\n\n--- Page 4 ---\n{viewer}\n\n--- Page 5 ---\nbravo"
    shown, hidden = index.shown_text(text)
    assert hidden == 3 and shown == (f"--- Page 1 ---\nalpha\n\n--- Page 2 ---\n{index.UNREADABLE_PAGE}\n\n--- Page 3 ---\n{index.UNREADABLE_PAGE}\n\n"
                                     f"--- Page 4 ---\n{index.VIEWER_PAGE}\n\n--- Page 5 ---\nbravo")
    assert [(page, at, words.split()[0]) for page, at, _own, words in index.passages_of(shown)] == [(1, 15, "alpha"), (5, shown.index("bravo"), "bravo")]
    assert index.shown_text(f"--- Page 1 ---\n{codes}") == index.shown_text(codes) == ("", 1) and index.shown_text(viewer) == ("", 1)
    assert index.shown_text("\uf053\uf045\uf045 \uf041\uf044\uf044") == ("SEE ADD", 0)
    status = lambda text="--- Page 1 ---\nx", hidden=0, **file: index.shown_status({"status": "ok", **file}, text, hidden)
    assert (status(), status(hidden=1), status(status="ok_ocr", hidden=1), status(status="partial", hidden=1), status(text="", hidden=1)) == (
        "ok", "partly_unreadable", "partly_unreadable", "partial", "ok")
    assert (status(pdf_pages=3, scanned_pages=2), status(pdf_pages=3, scanned_pages=1), status(pdf_pages=9, scanned_pages=8),
            status(pdf_pages=9, scanned_pages=8, extractor_version=2)) == ("ok", "partly_unreadable", "partly_unreadable", "ok")
    served.put(A, ("a.pdf", text))
    served.update()
    assert served.find("WKH") == [] and index.connect(served.live).execute("SELECT status, chars FROM notice_files").fetchall() == [("partly_unreadable", len(shown))]


def test_the_page_checks_are_those_of_the_job():
    begin, end = "# What \\s is in the hosted server's rules;", "def _spaced("
    source, mine = ((ROOT / "deploy/origin" / name).read_text() for name in ("sam-attachments/sync.py", "sam_attachments_index.py"))
    rules = source[source.index(begin):source.index(end)].rstrip().replace("Counter(", "collections.Counter(")
    assert rules in mine
