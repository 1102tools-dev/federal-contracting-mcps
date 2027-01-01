"""The Grants.gov attachments job (deploy/origin/grants-gov-attachments/sync.py), against a made-up Grants.gov.

Needs the libraries its unit installs (pymupdf, python-docx, openpyxl, olefile, xlrd, httpx). No network.
"""
from __future__ import annotations

import argparse
import datetime as dt
import functools
import gzip
import importlib.util
import io
import json
import re
import shutil
import sqlite3
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import pytest

for library in ("pymupdf", "docx", "openpyxl", "httpx"):
    pytest.importorskip(library)
import docx
import httpx
import openpyxl
import pymupdf

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("gg_attachments", ROOT / "deploy/origin/grants-gov-attachments/sync.py")
job = importlib.util.module_from_spec(spec)
spec.loader.exec_module(job)
reader = job.attachment_reader

DAY1 = dt.datetime(2026, 12, 29, 11, 0, tzinfo=dt.timezone.utc)
WORDS = "Applicants must describe the hatchery plan. " * 20
NIH_LINK = "http://grants.nih.gov/grants/guide/pa-files/PAR-1.html"
NIH_POINTER = (f"<html><head><meta http-equiv=\"refresh\" content=\"0; URL='{NIH_LINK}'\" /><title>PAR-1</title></head>"
               "<body></body></html>").encode()
NSF_LINK = "http://www.nsf.gov/publications/pub_summ.jsp?ods_key=nsf1"
NSF_PAGE = "/funding/opportunities/abc/nsf1/solicitation"


def clean_text(text: str) -> str:
    return reader.clean_text(text, job.SOURCE)


def is_unreadable(text: str) -> bool:
    return reader.is_unreadable(text, job.SOURCE)


def pdf(text: str) -> bytes:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox((50, 50, 550, 750), text)
    return doc.tobytes()


def word(text: str) -> bytes:
    doc, out = docx.Document(), io.BytesIO()
    doc.add_paragraph(text)
    doc.save(out)
    return out.getvalue()


def sheet(*cells: str) -> bytes:
    book, out = openpyxl.Workbook(), io.BytesIO()
    book.active.append(cells)
    book.save(out)
    return out.getvalue()


def zipped(**files: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in files.items():
            archive.writestr(name.replace("__", "."), data)
    return out.getvalue()


class Site:
    """Grants.gov, the NIH Guide and nsf.gov."""

    def __init__(self):
        self.files: dict[int, tuple[bytes, dict]] = {}
        self.folders: dict[int, dict[str, list[int]]] = {}
        self.pages: dict[str, httpx.Response | tuple] = {}
        self.robots = {"grants.nih.gov": "User-agent: *\nDisallow: /search/\n", "www.nsf.gov": "User-agent: *\nDisallow: /pubs/*\n"}
        self.asked: list[str] = []
        self.broken: dict[str, int] = {}  # part of a URL: the status to answer with

    def add(self, opportunity: int, number: int, name: str, data: bytes, folder: str = "Full Announcement", folder_name: str = "", **more) -> None:
        folder += f"|{folder_name}" if folder_name else ""
        self.files[number] = (data, {"id": number, "opportunityId": opportunity, "fileName": name, "fileDescription": f"About {name}",
                                     "mimeType": "application/octet-stream", "fileLobSize": len(data),
                                     "createdDate": "Dec 01, 2026 10:00:00 AM EST", **more})
        self.folders.setdefault(opportunity, {}).setdefault(folder, []).append(number)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.asked.append(url)
        assert request.headers["user-agent"] == job.USER_AGENT
        for part, status in self.broken.items():
            if part in url or part in request.content.decode("latin-1"):
                return httpx.Response(status)
        if url == job.LISTING_URL:
            number = json.loads(request.content)["opportunityId"]
            folders = [{"id": i, "folderType": kind.split("|")[0], "folderName": kind.partition("|")[2] or kind,
                        "synopsisAttachments": [self.files[n][1] for n in numbers]}
                       for i, (kind, numbers) in enumerate(self.folders.get(number, {}).items())]
            return httpx.Response(200, json={"errorcode": 0, "data": {"id": number, "synopsisAttachmentFolders": folders}})
        if found := re.fullmatch(re.escape(job.DOWNLOAD_URL).replace(r"\{\}", r"(\d+)"), url):
            return httpx.Response(200, content=self.files[int(found[1])][0])
        parts = urlsplit(url)
        assert parts.scheme == "https"
        if parts.path == "/robots.txt":
            return httpx.Response(200, text=self.robots[parts.netloc])
        page = self.pages.get(parts.netloc + parts.path)
        if page is None:
            return httpx.Response(404)
        return httpx.Response(302, headers={"location": page[1]}) if page[0] == 302 else httpx.Response(200, html=page[1])

    def count(self, part: str) -> int:
        return sum(part in url for url in self.asked)


class Setup:
    def __init__(self, tmp_path: Path):
        self.site, self.now = Site(), DAY1
        self.db = tmp_path / "db" / "grants-gov.sqlite"
        self.folder, self.r2 = tmp_path / "attachments", tmp_path / "r2"
        self.db.parent.mkdir()
        self.folder.mkdir()
        self.served = self.db.with_name(job.SERVED_NAME)
        self.slept: list[float] = []
        db = sqlite3.connect(self.db)
        db.executescript(job.loader.SCHEMA)
        db.executemany("INSERT INTO meta VALUES (?, ?)", [("current", "1"), ("file_date", "2026-12-29")])
        db.commit()
        db.close()

    def grant(self, number: int, **values) -> None:
        row = {"id": number, "number": f"OPP-{number}", "title": "T", "record_type": "synopsis", "last_updated": "2026-12-01"} | values
        self.sql(f"INSERT OR REPLACE INTO grants ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", *row.values())

    def sql(self, statement: str, *values) -> None:
        with sqlite3.connect(self.db) as db:
            db.execute(statement, values)

    def next_day(self, days: int = 1) -> None:
        self.now += dt.timedelta(days=days)
        self.sql("UPDATE meta SET value = ? WHERE key = 'file_date'", self.now.date().isoformat())

    def run(self, **options) -> int:
        self.site.asked.clear()
        args = argparse.Namespace(**{"db": self.db, "limit": None, "ids": None, "full": False, "allow_large": False, "dry_run": False} | options)
        with httpx.Client(transport=httpx.MockTransport(self.site), headers={"User-Agent": job.USER_AGENT}) as client:
            web = job.Web(client, sleep=self.slept.append, clock=lambda: 0.0, now=lambda: self.now)
            with job.only_run(self.folder):
                return job.sync(args, self.folder, self.served, web, lambda: job.Folder(self.r2), lambda: self.now)

    def check(self, d1=None) -> int:
        return job.check(None, self.folder, self.served, lambda: job.Folder(self.r2), lambda: self.now, (lambda: d1) if d1 else None)

    def state(self, statement: str, *values) -> list[tuple]:
        with sqlite3.connect(self.folder / "state.sqlite") as db:
            return db.execute(statement, values).fetchall()

    def text(self, attachment: int) -> str:
        return self.read("SELECT text FROM files JOIN attachments USING (file_id) WHERE attachment_id = ?", str(attachment))[0][0]

    def read(self, statement: str, *values) -> list[tuple]:
        db = sqlite3.connect(f"{self.served.as_uri()}?mode=ro", uri=True)
        try:
            return db.execute(statement, values).fetchall()
        finally:
            db.close()

    def rows(self, number: int) -> list[tuple]:
        return self.read("SELECT attachment_id, source, status, reason FROM attachments WHERE opportunity_id = ? ORDER BY position", number)

    def bundle(self, number: int) -> dict:
        return json.loads(gzip.decompress((self.r2 / f"opportunities/{number}.json.gz").read_bytes()))

    def status(self) -> dict:
        return json.loads((self.folder / "status.json").read_text())


@pytest.fixture
def setup(tmp_path):
    return Setup(tmp_path)


# --- Reading files ----------------------------------------------------------------


def test_each_type_gives_its_text() -> None:
    for name, data in (("a.pdf", pdf("salmon hatchery")), ("a.docx", word("salmon hatchery")), ("a.xlsx", sheet("salmon hatchery", "5")),
                       ("a.txt", b"salmon hatchery"), ("a.rtf", rb"{\rtf1\ansi salmon hatchery}"),
                       ("a.html", b"<html><body><p>salmon <b>hatchery</b></p></body></html>"), ("no extension", pdf("salmon hatchery"))):
        read = job.read_file(data, name)
        assert read["status"] == "text" and "salmon hatchery" in read["text"], name


def test_a_scanned_page_is_read_with_ocr() -> None:
    if not shutil.which("tesseract"):
        pytest.skip("tesseract is not installed")
    source = pymupdf.open(stream=pdf("Salmon hatchery grants for the coast. " * 8), filetype="pdf")
    picture = source[0].get_pixmap(dpi=200).tobytes("png")
    doc = pymupdf.open()
    doc.new_page().insert_image((0, 0, 595, 842), stream=picture)
    assert "hatchery" in job.read_file(doc.tobytes(), "scan.pdf")["text"]


@pytest.mark.parametrize("ocr", ["missing", "finds nothing"])
def test_a_short_line_of_text_stays_when_ocr_adds_nothing(monkeypatch, ocr) -> None:
    monkeypatch.setattr(reader, "OCR_AVAILABLE", ocr != "missing")
    monkeypatch.setattr(reader, "ocr_png_bytes", lambda *_: "")
    read = job.read_file(pdf("Amendment 1: due date moved."), "a.pdf")
    assert read["status"] == "text" and "due date moved" in read["text"]
    assert job.read_file(pdf(""), "blank.pdf")["reason"] == "no_text_found"
    monkeypatch.setattr(reader, "ocr_png_bytes", lambda *_: None)  # OCR did not finish: only its note is left
    assert job.read_file(pdf(""), "blank.pdf")["reason"] == "no_text_found"


def test_html_loses_tags_scripts_and_styles_and_keeps_lines_and_cells() -> None:
    text, title, refresh = reader.read_html(
        b"<html><head><title>My &amp; page</title><style>p {x}</style></head><body><script>var a = '<p>no</p>';</script>"
        b"<h1>One</h1><p>Two&nbsp;words <a href='x'>here</a></p><table><tr><td>A</td><td>B</td></tr></table><pre>x\ny</pre></body></html>")
    assert (title, refresh) == ("My & page", None)
    assert [line for line in text.split("\n") if line] == ["One", "Two words here", "A | B", "x", "y"]


def test_a_web_page_gives_its_main_part_and_an_unclosed_tag_does_not_swallow_a_file() -> None:
    page = f"<body><nav>menu</nav><div>banner</div><main><p>{WORDS}</p></main><footer>foot</footer></body>".encode()
    assert reader.read_html(page, page=True)[0] == WORDS.strip()
    assert "hatchery" in reader.read_html(f"<body><svg><p>{WORDS * 8}</p></body>".encode())[0]


def test_a_zip_is_one_text_with_each_document_named_and_what_was_left_out_said() -> None:
    read = job.read_file(zipped(plan__docx=word("salmon"), budget__xlsx=sheet("cost"), photo__jpg=b"\xff\xd8\xff"), "all.zip")
    assert read["status"] == "text"
    for part in ("=== File: plan.docx ===\nsalmon", "=== File: budget.xlsx ===", "cost", "=== File: photo.jpg ===\n[not read: image]"):
        assert part in read["text"]


@pytest.mark.parametrize("name, data, expected", [
    ("a.zip", zipped(photo__jpg=b"\xff\xd8\xff"), ("no_text", "no_text_found")),
    ("a.zip", b"PK\x03\x04 broken", ("failed", "unreadable")),
    ("a.pdf", b"%PDF-1.4 broken /Encrypt", ("skipped", "password_protected")),
    ("a.docx", word(""), ("no_text", "no_text_found")),
    ("a.xyz", b"\x00\x01", ("skipped", "unsupported_type")),
    ("a.pdf", b"", ("no_text", "empty")),
    ("form.pdf", pdf("The document you are trying to load requires Adobe Reader 8 or higher."), ("no_text", "empty_form")),
])
def test_a_file_without_text_says_why(name, data, expected) -> None:
    read = job.read_file(data, name)
    assert (read["status"], read["reason"]) == expected


def test_notes_from_the_shared_extractor_name_grants_gov() -> None:
    assert clean_text("--- [OCR did not finish on page 2 \u2014 open original on SAM.gov] ---\x00") == \
        "--- [OCR did not finish on page 2 \u2014 open the original on Grants.gov] ---"


# --- The listing ------------------------------------------------------------------


def test_only_a_proper_answer_can_say_there_are_no_attachments() -> None:
    good = {"errorcode": 0, "data": {"id": 1, "synopsisAttachmentFolders": []}}
    assert job.listed_files(1, good) == []
    for bad in ({}, {"errorcode": 1, "data": {"id": 1}}, good | {"data": {}}, good | {"data": {"id": 2, "synopsisAttachmentFolders": []}},
                good | {"data": {"id": 1}}, good | {"data": None}):
        with pytest.raises(ValueError):
            job.listed_files(1, bad)


def test_listing_order_is_by_folder_then_id_and_dates_are_iso(setup) -> None:
    setup.grant(1)
    setup.site.add(1, 30, "c.txt", b"c", "Other Supporting Documents")
    setup.site.add(1, 21, "b.txt", b"b", "Revised Full Announcement")
    setup.site.add(1, 12, "a2.txt", b"a2", mimeType="text/html;charset=UTF-8")
    setup.site.add(1, 11, "a1.txt", b"a1")
    assert setup.run() == 0
    assert setup.read("SELECT position, attachment_id, folder, created, mime, chars FROM attachments") == [
        (0, "11", "Full Announcement", "2026-12-01", "text/plain", 2), (1, "12", "Full Announcement", "2026-12-01", "text/html", 2),
        (2, "21", "Revised Full Announcement", "2026-12-01", "text/plain", 1),
        (3, "30", "Other Supporting Documents", "2026-12-01", "text/plain", 1)]


def test_open_and_forecasted_only(setup) -> None:
    setup.grant(1)
    setup.grant(2, record_type="forecast", close_date="2026-01-01")
    setup.grant(3, close_date="2026-12-28")
    setup.grant(4, archive_date="2026-12-28")
    setup.grant(5, close_date="2026-12-29", archive_date="2026-12-29")
    for number in range(1, 6):
        setup.site.add(number, number, "a.txt", b"text %d" % number)
    assert setup.run() == 0
    assert [row[0] for row in setup.read("SELECT opportunity_id FROM attachments")] == [1, 2, 5]
    assert setup.site.count(job.LISTING_URL) == 3


def test_a_second_run_downloads_only_what_is_new_and_drops_what_is_gone(setup) -> None:
    for number in (1, 2):
        setup.grant(number)
        setup.site.add(number, number * 10, "a.txt", b"first text %d" % number)
    setup.site.add(1, 11, "b.txt", b"second text")
    assert setup.run() == 0
    assert setup.status()["stats"]["downloads"] == 3
    # The same daily file: nothing to do, not one request, and the job counts as well.
    setup.now += dt.timedelta(hours=6)
    assert setup.run() == 0 and setup.site.asked == []
    assert setup.status()["last_ok_at"] == "2026-12-29T17:00:00Z" and setup.status()["stats"]["downloads"] == 3
    # Next day nothing changed: no requests, and the served file says the new date.
    setup.next_day()
    assert setup.run() == 0 and setup.site.asked == []
    assert setup.read("SELECT value FROM meta WHERE key = 'daily_file_date'") == [("2026-12-30",)]
    # Opportunity 1: one file gone, one new, one replaced under its own id.
    setup.next_day()
    setup.grant(1, last_updated="2026-12-30")
    setup.site.folders[1] = {}
    setup.site.add(1, 11, "b.txt", b"second text, longer")
    setup.site.add(1, 12, "c.txt", b"third text")
    assert setup.run() == 0
    assert setup.site.count(job.LISTING_URL) == 1 and setup.site.count("/download/") == 2
    assert [row[0] for row in setup.rows(1)] == ["11", "12"]
    assert sorted(row[0] for row in setup.read("SELECT text FROM files")) == ["first text 2", "second text, longer", "third text"]
    state = sqlite3.connect(setup.folder / "state.sqlite")
    assert state.execute("SELECT count(*) FROM files").fetchone() == (3,)  # the old texts are gone here too
    assert [one["text"] for one in setup.bundle(1)["attachments"]] == ["second text, longer", "third text"]
    assert setup.check() == 0


def test_listed_again_when_last_listed_on_the_day_it_was_updated(setup) -> None:
    setup.grant(1, last_updated="2026-12-29")
    assert setup.run() == 0
    setup.site.add(1, 10, "late.txt", b"added that afternoon")
    setup.next_day()
    assert setup.run() == 0
    assert setup.rows(1) == [("10", "grants_gov", "text", None)]
    setup.next_day()
    assert setup.run() == 0 and setup.site.asked == []


def test_every_opportunity_is_listed_again_each_week(setup) -> None:
    for number in (1, 2):
        setup.grant(number)
        setup.site.add(number, number, "a.txt", b"text")
    setup.run()
    setup.next_day(6)
    setup.run()
    assert setup.site.asked == []
    del setup.site.folders[2]
    setup.next_day()
    assert setup.run() == 0
    assert setup.site.count(job.LISTING_URL) == 2 and setup.site.count("/download/") == 0
    assert setup.rows(2) != []  # believed when the next run hears the same
    setup.now += dt.timedelta(hours=6)
    assert setup.run() == 0
    assert setup.site.count(job.LISTING_URL) == 1
    assert setup.rows(2) == [] and not (setup.r2 / "opportunities/2.json.gz").exists()


def test_the_same_bytes_are_one_text(setup) -> None:
    for number in (1, 2):
        setup.grant(number)
        setup.site.add(number, number, f"form{number}.txt", b"standard form")
    setup.run()
    assert setup.read("SELECT count(*), count(DISTINCT file_id) FROM attachments") == [(2, 1)]
    assert setup.read("SELECT count(*) FROM files") == [(1,)]


def test_archived_or_gone_opportunities_are_deleted_and_closed_ones_kept(setup) -> None:
    for number in (1, 2, 3, 4):
        setup.grant(number)
        setup.site.add(number, number, "a.txt", b"text %d" % number)
    setup.run()
    setup.next_day()
    setup.grant(1, archive_date="2026-12-29")
    setup.sql("DELETE FROM grants WHERE id = 2")
    setup.grant(3, close_date="2026-12-29", last_updated="2026-12-29")  # closed: kept, and not asked about
    assert setup.run() == 0 and setup.site.asked == []
    assert [row[0] for row in setup.read("SELECT opportunity_id FROM attachments")] == [3, 4]
    assert sorted(path.name for path in (setup.r2 / "opportunities").iterdir()) == ["3.json.gz", "4.json.gz"]
    assert setup.read("SELECT count(*) FROM files") == [(2,)]
    assert setup.check() == 0


# --- Pointers ---------------------------------------------------------------------


def page(text: str, title: str) -> str:
    return f"<html><head><title>{title}</title></head><body><nav>menu</nav><main><p>{text}</p></main></body></html>"


def test_an_nih_pointer_is_followed_and_both_rows_are_kept(setup) -> None:
    setup.grant(1)
    setup.site.add(1, 10, "PAR-1.html", NIH_POINTER)
    setup.site.add(1, 11, "after.txt", b"after", "Other Supporting Documents")
    url = NIH_LINK.replace("http:", "https:")
    setup.site.pages["grants.nih.gov/grants/guide/pa-files/PAR-1.html"] = (200, page(WORDS, "PAR-1: Hatcheries"))
    assert setup.run() == 0
    assert setup.rows(1) == [("10", "grants_gov", "pointer", "points_to_other_site"), (url, "nih_guide", "text", None), ("11", "grants_gov", "text", None)]
    assert setup.read("SELECT name, url, folder, mime FROM attachments WHERE source = 'nih_guide'") == [("PAR-1: Hatcheries", url, None, "text/html")]
    # The weekly listing reads the page again; the same words under other markup are no change.
    before = setup.read("SELECT file_id FROM files ORDER BY 1")
    setup.next_day(7)
    setup.site.pages["grants.nih.gov/grants/guide/pa-files/PAR-1.html"] = (200, page(WORDS, "PAR-1: Hatcheries") + "<!-- 2 -->")
    assert setup.run() == 0
    assert setup.site.count("PAR-1.html") == 1 and setup.site.count("/download/") == 0
    assert setup.read("SELECT file_id FROM files ORDER BY 1") == before


def test_a_pointer_elsewhere_is_shown_and_not_followed(setup) -> None:
    setup.grant(1)
    setup.site.add(1, 10, "x.html", NIH_POINTER.replace(b"grants.nih.gov", b"example.org"))
    assert setup.run() == 0
    assert setup.rows(1) == [("10", "grants_gov", "pointer", "points_to_other_site")]
    assert setup.read("SELECT url FROM attachments") == [(NIH_LINK.replace("grants.nih.gov", "example.org"),)]
    assert setup.site.count("example.org") == 0


def nsf(setup, link=NSF_LINK) -> None:
    setup.grant(1, top_agency_code="NSF", more_info_url=link)
    setup.site.pages["www.nsf.gov/publications/pub_summ.jsp"] = (302, NSF_PAGE)
    setup.site.pages[f"www.nsf.gov{NSF_PAGE}"] = (200, page(WORDS, "NSF 1: Hatcheries | NSF - U.S. National Science Foundation"))


def test_an_nsf_opportunity_without_files_gets_its_page(setup) -> None:
    nsf(setup)
    setup.grant(2, top_agency_code="DOC", more_info_url=NSF_LINK)
    assert setup.run() == 0
    assert setup.rows(1) == [(f"https://www.nsf.gov{NSF_PAGE}", "nsf", "text", None)] and setup.rows(2) == []
    assert setup.read("SELECT name FROM attachments") == [("NSF 1: Hatcheries",)]


@pytest.mark.parametrize("change, reason", [
    (lambda site: site.pages.update({"www.nsf.gov/publications/pub_summ.jsp": (302, "/pubs/2026/nsf1.htm")}), "blocked_by_site_rules"),
    (lambda site: site.pages.update({"www.nsf.gov/publications/pub_summ.jsp": (302, "https://example.org/x")}), "points_to_other_site"),
    (lambda site: site.pages.update({"www.nsf.gov/publications/pub_summ.jsp": (302, "/funding/opportunities")}), "page_not_read"),
    (lambda site: site.pages.update({f"www.nsf.gov{NSF_PAGE}": (200, "<p>short</p>")}), "page_not_read"),
    (lambda site: site.pages.clear(), "page_not_read"),
    (lambda site: site.broken.update({"solicitation": 503}), "page_not_read"),
    (lambda site: site.broken.update({"www.nsf.gov/robots": 503}), "page_not_read"),
])
def test_a_page_that_cannot_be_read_stays_a_pointer_with_its_link(setup, change, reason) -> None:
    nsf(setup)
    change(setup.site)
    assert setup.run() == 0
    assert setup.rows(1) == [(NSF_LINK, "nsf", "pointer", reason)]
    assert setup.read("SELECT url FROM attachments") == [(NSF_LINK,)]
    assert setup.site.count("/pubs/") == 0 and setup.site.count("example.org") == 0


GUIDE = "grants.nih.gov/grants/guide/pa-files/PAR-1.html"


@pytest.mark.parametrize("agency", ["HHS-NIH11", "HHS-FDA"])  # the Guide carries FDA's announcements too
def test_an_opportunity_without_files_that_links_to_the_nih_guide_gets_its_page(setup, agency) -> None:
    setup.grant(1, top_agency_code="HHS", agency_code=agency, more_info_url=NIH_LINK)
    setup.site.pages[GUIDE] = (200, page(WORDS, "PAR-1: Hatcheries"))
    assert setup.run() == 0
    assert setup.rows(1) == [(f"https://{GUIDE}", "nih_guide", "text", None)]
    assert setup.read("SELECT position, name, url, folder FROM attachments") == [(0, "PAR-1: Hatcheries", f"https://{GUIDE}", None)]
    assert setup.bundle(1)["attachments"][0]["text"] == WORDS.strip()
    assert setup.site.count("robots.txt") == 1
    setup.next_day()
    assert setup.run() == 0 and setup.site.asked == []


@pytest.mark.parametrize("change, reason", [
    (lambda site: site.robots.update({"grants.nih.gov": "User-agent: *\nDisallow: /grants/guide/\n"}), "blocked_by_site_rules"),
    (lambda site: site.pages.update({GUIDE: (302, "https://example.org/x")}), "points_to_other_site"),
    (lambda site: site.pages.update({GUIDE: (302, "/funding")}), "page_not_read"),
    (lambda site: site.pages.clear(), "page_not_read"),
    (lambda site: site.broken.update({"PAR-1": 503}), "page_not_read"),
])
def test_an_nih_link_that_cannot_be_read_stays_a_pointer_with_its_link(setup, change, reason) -> None:
    setup.grant(1, top_agency_code="HHS", more_info_url=NIH_LINK)
    setup.site.pages[GUIDE] = (200, page(WORDS, "PAR-1: Hatcheries"))
    change(setup.site)
    assert setup.run() == 0
    assert setup.rows(1) == [(NIH_LINK, "nih_guide", "pointer", reason)]
    assert setup.read("SELECT url FROM attachments") == [(NIH_LINK,)] and setup.site.count("example.org") == 0


def test_an_nih_link_is_not_followed_beside_files_or_outside_the_guide(setup) -> None:
    setup.grant(1, top_agency_code="HHS", more_info_url=NIH_LINK)
    setup.site.add(1, 10, "a.txt", b"the announcement itself")
    setup.grant(2, top_agency_code="HHS", more_info_url="https://grants.nih.gov/funding/index.htm")
    assert setup.run() == 0
    assert setup.rows(1) == [("10", "grants_gov", "text", None)] and setup.rows(2) == []
    assert setup.site.count("nih.gov") == 0


def test_links_are_followed_at_the_next_run_for_opportunities_already_listed(setup, monkeypatch) -> None:
    for number in (1, 2):
        setup.grant(number, top_agency_code="HHS", more_info_url=NIH_LINK if number == 1 else None)
    setup.site.pages[GUIDE] = (200, page(WORDS, "PAR-1: Hatcheries"))
    with monkeypatch.context() as before:
        before.setattr(job.Run, "link_source", classmethod(lambda cls, wanted: None))
        assert setup.run() == 0 and setup.rows(1) == []
    setup.now += dt.timedelta(hours=6)  # even with the same daily file
    assert setup.run() == 0
    assert setup.site.count(job.LISTING_URL) == 1 and setup.rows(1)[0][1:3] == ("nih_guide", "text")
    setup.next_day()
    assert setup.run() == 0 and setup.site.asked == []


def test_text_of_a_page_stays_while_its_site_is_down(setup) -> None:
    nsf(setup)
    setup.run()
    setup.site.broken["www.nsf.gov"] = 503
    setup.next_day(7)
    assert setup.run() == 0
    assert setup.rows(1)[0][2] == "text"
    setup.site.broken.clear()
    setup.next_day()
    assert setup.run() == 0 and setup.site.count("solicitation") == 1  # from the retry queue


def test_robots_rules() -> None:
    rules = job.Robots("User-agent: other\nDisallow: /\n\nUser-agent: *\nDisallow: /pubs/*\nDisallow: /events?*\nDisallow: /a/\n"
                       "Allow: /a/ok\nDisallow: /*.pdf$ # files\nDisallow:\n")
    for path, allowed in (("/pubs/2026/x.htm", False), ("/funding/pubs/x", True), ("/events?page=1", False), ("/events", True),
                          ("/a/x", False), ("/a/ok.html", True), ("/x/y.pdf", False), ("/x/y.pdf?z", True), ("/", True)):
        assert rules.allows(f"https://www.nsf.gov{path}") is allowed, path
    assert not job.Robots(f"User-agent: {job.USER_AGENT.split('/')[0]}\nDisallow: /\n\nUser-agent: *\nAllow: /").allows("https://x/y")


# --- Trouble ----------------------------------------------------------------------


def test_a_failed_download_is_tried_again_with_growing_waits_then_left(setup) -> None:
    setup.grant(1)
    setup.site.add(1, 10, "a.txt", b"text")
    setup.site.broken["/download/10"] = 404
    assert setup.run() == 0
    assert setup.rows(1) == [("10", "grants_gov", "failed", "download_failed")]
    tried = 1
    for _ in range(9):  # a third of a day apart: every try comes later than the one before
        setup.now += dt.timedelta(hours=8)
        setup.run()
        tried += setup.site.count("/download/")
    assert 3 <= tried <= job.MAX_ATTEMPTS
    setup.site.broken.clear()
    setup.next_day(7)
    assert setup.run() == 0 and setup.rows(1)[0][2] == "text"


def test_a_cut_off_download_is_not_taken_for_the_file(setup) -> None:
    setup.grant(1)
    setup.site.add(1, 10, "a.txt", b"text", fileLobSize=400)
    assert setup.run() == 0
    assert setup.rows(1) == [("10", "grants_gov", "failed", "download_failed")]


def test_repeated_429s_stop_the_run_and_the_served_file_stays_then_the_next_run_goes_on(setup) -> None:
    for number in range(1, 5):
        setup.grant(number)
        setup.site.add(number, number, "a.txt", b"text %d" % number)
    setup.run()
    before = setup.served.read_bytes()
    setup.next_day()
    for number in range(1, 5):
        setup.grant(number, last_updated="2026-12-29")
        setup.site.add(number, number + 10, "b.txt", b"more %d" % number)
    setup.site.broken['"opportunityId":3'] = 429
    assert setup.run() == job.EXIT_UNHEALTHY
    assert setup.site.count(job.LISTING_URL) == 2 + job.MAX_429
    assert setup.served.read_bytes() == before
    assert not setup.status()["ok"] and "429" in setup.status()["problems"][0]
    assert json.loads((setup.r2 / "_status.json").read_text())["last_run_ok"] is False
    setup.site.broken.clear()
    setup.now += dt.timedelta(hours=6)
    assert setup.run() == 0
    assert setup.site.count(job.LISTING_URL) == 2  # 3 and 4 only
    assert setup.read("SELECT count(*) FROM attachments") == [(8,)]


def test_requests_are_a_second_apart_and_none_go_out_during_the_daily_load(setup) -> None:
    setup.grant(1)
    setup.site.add(1, 10, "a.txt", b"text")
    setup.run()
    assert setup.slept == [job.REQUEST_SECONDS]  # two requests, on a clock that stands still
    setup.slept.clear()
    setup.now = DAY1.replace(hour=10, minute=30)
    setup.run(full=True)
    assert 20 * 60 in setup.slept


def test_a_run_that_would_lose_much_is_refused(setup) -> None:
    for number in range(1, 41):
        setup.grant(number)
        setup.site.add(number, number, "a.txt", b"text %d" % number)
    setup.run()
    before = setup.served.read_bytes()
    setup.next_day()
    setup.sql("DELETE FROM grants WHERE id > 10")
    assert setup.run() == job.EXIT_UNHEALTHY and "would be removed" in setup.status()["problems"][0]
    assert setup.served.read_bytes() == before
    for number in range(11, 41):
        setup.grant(number)
    setup.site.folders.clear()  # Grants.gov suddenly lists nothing for anyone
    assert setup.run(full=True) == 0 and len(setup.read("SELECT 1 FROM attachments")) == 40  # held until heard again
    before = setup.served.read_bytes()
    setup.now += dt.timedelta(hours=6)
    assert setup.run(full=True) == job.EXIT_UNHEALTHY and "would lose their text" in setup.status()["problems"][0]
    assert setup.served.read_bytes() == before
    assert setup.run(full=True, allow_large=True) == 0 and setup.read("SELECT count(*) FROM attachments") == [(0,)]


def test_dry_run_asks_and_writes_nothing(setup) -> None:
    setup.grant(1)
    assert setup.run(dry_run=True) == 0
    assert setup.site.asked == [] and not setup.served.exists() and not (setup.folder / "status.json").exists()


def test_a_limited_run_is_partial_and_the_next_one_finishes(setup) -> None:
    for number in (1, 2, 3):
        setup.grant(number)
        setup.site.add(number, number, "a.txt", b"text %d" % number)
    assert setup.run(limit=1) == 0 and setup.status()["partial"]
    assert setup.run() == 0
    assert not setup.status()["partial"] and setup.read("SELECT count(*) FROM attachments") == [(3,)]


# --- What is served ---------------------------------------------------------------


def test_the_served_file_is_swapped_in_whole(setup) -> None:
    setup.grant(1)
    setup.site.add(1, 10, "a.txt", b"old words")
    setup.run()
    reader = sqlite3.connect(f"{setup.served.as_uri()}?mode=ro", uri=True)
    assert reader.execute("SELECT text FROM files").fetchall() == [("old words",)]
    inode = setup.served.stat().st_ino
    setup.next_day()
    setup.grant(1, last_updated="2026-12-29")
    setup.site.add(1, 11, "b.txt", b"new words")
    setup.run()
    assert setup.served.stat().st_ino != inode
    assert reader.execute("SELECT text FROM files").fetchall() == [("old words",)]  # a reader keeps the file it opened
    reader.close()
    assert sorted(setup.read("SELECT text FROM files")) == [("new words",), ("old words",)]
    assert sorted(path.name for path in setup.db.parent.iterdir()) == sorted([setup.db.name, setup.served.name])


def test_the_served_file_has_the_agreed_schema_and_answers_searches(setup) -> None:
    setup.grant(1)
    setup.site.add(1, 10, "a.pdf", pdf("The caf\u00e9 hatcheries need cost sharing."))
    setup.site.add(1, 11, "photo.jpg", b"\xff\xd8\xff")
    setup.run()
    assert setup.site.count("/download/11") == 0
    columns = {table: [(name, kind, bool(required), key) for _, name, kind, required, _, key in setup.read(f"PRAGMA table_info({table})")]
               for table in ("files", "attachments", "meta")}
    text = "TEXT"
    assert columns["files"] == [("file_id", text, False, 1), ("chars", "INTEGER", True, 0), ("text", text, True, 0)]
    assert columns["attachments"] == [
        ("opportunity_id", "INTEGER", True, 1), ("position", "INTEGER", True, 2), ("attachment_id", text, True, 0), ("source", text, True, 0),
        ("folder", text, False, 0), ("name", text, True, 0), ("description", text, False, 0), ("mime", text, False, 0),
        ("size_bytes", "INTEGER", False, 0), ("created", text, False, 0), ("url", text, False, 0), ("status", text, True, 0),
        ("reason", text, False, 0), ("file_id", text, False, 0), ("chars", "INTEGER", False, 0),
        ("folder_name", text, False, 0), ("created_at", text, False, 0), ("amendment", "INTEGER", False, 0),
        ("marked_up", "INTEGER", True, 0), ("announcement_rank", "INTEGER", False, 0), ("page_state", text, False, 0),
        ("page_state_note", text, False, 0), ("replaced_by", text, False, 0), ("replaced_by_url", text, False, 0),
        ("updated", text, False, 0), ("updated_at", text, False, 0), ("ocr_pages", "INTEGER", False, 0)]
    assert columns["meta"] == [("key", text, False, 1), ("value", text, True, 0)]
    assert setup.read("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'attachments_file'") == [(1,)]
    index = setup.read("SELECT sql FROM sqlite_master WHERE name = 'files_fts'")[0][0]
    assert "content='files'" in index and "content_rowid='rowid'" in index and job.loader.splits_words_as_now(index)
    assert dict(setup.read("SELECT key, value FROM meta")) == {
        "schema_version": "3", "last_run_at": "2026-12-29T11:00:00Z", "last_run_ok": "1", "last_full_listing_at": "2026-12-29T11:00:00Z",
        "opportunities_with_text": "1", "files_with_text": "1", "daily_file_date": "2026-12-29"}
    assert setup.rows(1) == [("10", "grants_gov", "text", None), ("11", "grants_gov", "skipped", "image")]
    find = ("SELECT a.position, snippet(files_fts, 0, '[', ']', '', 8) FROM files_fts JOIN files f ON f.rowid = files_fts.rowid "
            "JOIN attachments a USING (file_id) WHERE files_fts MATCH ?")
    assert "[cost sharing]" in setup.read(find, '"cost sharing"')[0][1]
    assert setup.read(find, "cafe") and not setup.read(find, "hatchery")  # accents folded; whole words, no stems


def test_the_bundle_has_every_column_but_the_file_id_and_the_text(setup) -> None:
    setup.grant(1)
    setup.grant(2)
    setup.site.add(1, 10, "a.txt", b"some text")
    setup.site.add(1, 11, "b.jpg", b"\xff\xd8\xff")
    setup.run()
    bundle = setup.bundle(1)
    assert set(bundle) == {"opportunity_id", "updated_at", "attachments"} and bundle["opportunity_id"] == 1
    for one in bundle["attachments"]:
        assert set(one) == set(job.COLUMNS) - {"file_id"} | {"text"}
    assert [(one["position"], one["status"], one["text"]) for one in bundle["attachments"]] == [(0, "text", "some text"), (1, "skipped", None)]
    assert not (setup.r2 / "opportunities/2.json.gz").exists()  # no attachments, no bundle
    assert json.loads((setup.r2 / "_status.json").read_text()) == {
        "opportunity_ids": [1], "schema_version": "3", "last_run_at": "2026-12-29T11:00:00Z", "last_run_ok": True, "opportunities": 1, "files_with_text": 1, "daily_file_date": "2026-12-29"}


def test_a_bundle_that_was_not_written_fails_the_run_after_the_swap_and_is_written_next_time(setup, monkeypatch) -> None:
    setup.grant(1)
    setup.site.add(1, 10, "a.txt", b"text")
    put = job.Folder.put
    monkeypatch.setattr(job.Folder, "put", lambda self, key, *rest: key == "_status.json" and put(self, key, *rest))
    assert setup.run() == job.EXIT_UNHEALTHY
    assert setup.rows(1) and "R2" in setup.status()["problems"][0]
    assert setup.check() == 1
    monkeypatch.setattr(job.Folder, "put", put)
    assert setup.run() == 0 and setup.bundle(1)["attachments"][0]["text"] == "text"
    assert setup.check() == 0


def test_a_full_run_writes_missing_bundles_and_removes_strays(setup) -> None:
    setup.grant(1)
    setup.site.add(1, 10, "a.txt", b"text")
    setup.run()
    (setup.r2 / "opportunities/1.json.gz").rename(setup.r2 / "opportunities/99.json.gz")
    assert setup.check() == 1
    assert setup.run(full=True) == 0
    assert [path.name for path in (setup.r2 / "opportunities").iterdir()] == ["1.json.gz"]


def test_only_the_cloudflare_values_are_taken_from_the_shared_file(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("SAM_API_KEY=x\nR2_BUCKET=another\nCLOUDFLARE_API_TOKEN='t'\nCLOUDFLARE_ACCOUNT_ID=a\n")
    bucket = job.Bucket(env, None)
    assert (bucket.account, bucket.token) == ("a", "t")
    env.write_text("CLOUDFLARE_API_TOKEN=t\n")
    with pytest.raises(job.Refused, match="CLOUDFLARE_ACCOUNT_ID not set"):
        job.Bucket(env, None)


def test_create_bucket_makes_it_once(tmp_path) -> None:
    env, made = tmp_path / ".env", []
    env.write_text("CLOUDFLARE_API_TOKEN=t\nCLOUDFLARE_ACCOUNT_ID=a\n")

    def cloud(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            made.append(json.loads(request.content)["name"])
            return httpx.Response(200, json={"success": True})
        if request.url.path.endswith("/objects"):
            return httpx.Response(200, json={"success": True, "result": [], "result_info": {}})
        return httpx.Response(200 if made else 404, json={})

    with httpx.Client(transport=httpx.MockTransport(cloud)) as client:
        assert job.Bucket(env, client).create() and job.Bucket(env, client).create()
    assert made == ["1102tools-grants-gov-attachments"]


# --- Round 3: how files are read --------------------------------------------------


def lined(*words: tuple[str, float], at: float = 0.3, size: float = 12, overrun: float = 0) -> bytes:
    """A PDF line of the given pieces, each (text, 1 to strike it out); at: the line's height in sizes above the base."""
    doc = pymupdf.open()
    sheet_, x = doc.new_page(), 50.0
    for text, struck in words:
        sheet_.insert_text((x, 100), text, fontsize=size)
        end = x + pymupdf.get_text_length(text, fontsize=size)
        if struck:
            sheet_.draw_line((x, 100 - at * size), (end + overrun, 100 - at * size), width=0.6)
        x = end
    sheet_.insert_text((50, 200), "The rest of the page has enough words that it is not taken for a scan.")
    return doc.tobytes()


def test_struck_out_wording_in_a_pdf_is_left_out_and_said() -> None:
    text = job.read_file(lined(("Closing Date: ", 0), ("December 17, 2026", 1), ("January 19, 2027", 0)), "redline.pdf")["text"]
    assert "Closing Date: " in text and "January 19, 2027" in text and "December" not in text
    assert text.startswith(reader.STRUCK_FILE) and reader.STRUCK_PAGE in text
    # Old wording between two words does not run them together.
    text = job.read_file(lined(("within", 0), (" thirty ", 1), ("sixty days", 0)), "redline.pdf")["text"]
    assert re.search(r"within\s+sixty days", text) and "thirty" not in text
    # The changed ending of a number, and a capital put in place of a small letter.
    assert "110 days. Please" in job.read_file(lined(("110", 0), ("8", 1), (" days. P", 0), ("p", 1), ("lease", 0)), "a.pdf")["text"]


@pytest.mark.parametrize("data", [
    lined(("Closing Date: ", 0), ("December 17, 2026", 1), at=-0.12),  # underlined
    lined(("Problem Statement", 1), overrun=300),  # a table's rule drawn through it
    lined(("prepa", 0), ("r", 1), ("ation of the plan", 0)),  # a stray mark within a word
])
def test_other_lines_do_not_strike_wording_out(data) -> None:
    text = job.read_file(data, "a.pdf")["text"]
    assert "Struck-out" not in text and any(words in text for words in ("December 17, 2026", "Problem Statement", "preparation of the plan"))


def test_a_highlight_box_and_a_strikeout_comment() -> None:
    doc = pymupdf.open()
    sheet_ = doc.new_page()
    sheet_.insert_text((50, 100), "Applications are due on March 3, 2027 at the latest, by electronic mail.", fontsize=12)
    where = sheet_.search_for("March 3, 2027")[0]
    sheet_.draw_line((where.x0, 97.5), (where.x1, 97.5))
    sheet_.draw_line((where.x0, 95), (where.x1, 95))
    assert "March 3, 2027" in job.read_file(doc.tobytes(), "a.pdf")["text"]
    doc = pymupdf.open()
    sheet_ = doc.new_page()
    sheet_.insert_text((50, 100), "Applications are due on March 3, 2027 May 9, 2027 at the latest, by electronic mail.", fontsize=12)
    sheet_.add_strikeout_annot(sheet_.search_for("March 3, 2027")[0])
    text = job.read_file(doc.tobytes(), "a.pdf")["text"]
    assert "May 9, 2027" in text and "March" not in text


def test_word_tables_and_text_boxes_stay_where_they_stand() -> None:
    doc, out = docx.Document(), io.BytesIO()
    doc.add_paragraph("Overview")
    table = doc.add_table(rows=2, cols=3)
    table.cell(0, 0).merge(table.cell(0, 2)).text = "Deadlines"
    for i, value in enumerate(("First round", "September 30", "2027")):
        table.cell(1, i).text = value
    table.cell(1, 2).add_table(rows=1, cols=1).cell(0, 0).text = "nested value"
    boxed = doc.add_paragraph("Beside the box")
    box = ('<w:r xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
           'xmlns:v="urn:schemas-microsoft-com:vml"><mc:AlternateContent><mc:Choice Requires="wps"><w:txbxContent><w:p><w:r><w:t>In the box</w:t></w:r></w:p>'
           '</w:txbxContent></mc:Choice><mc:Fallback><w:pict><v:textbox><w:txbxContent><w:p><w:r><w:t>In the box</w:t></w:r></w:p></w:txbxContent>'
           '</v:textbox></w:pict></mc:Fallback></mc:AlternateContent></w:r>')
    boxed._p.append(docx.oxml.parse_xml(box))
    doc.add_paragraph("Afterwards")
    doc.save(out)
    lines = job.read_file(out.getvalue(), "a.docx")["text"].split("\n")
    assert lines == ["Overview", "Deadlines", "First round | September 30 | 2027", "nested value", "Beside the box", "In the box", "Afterwards"]


def test_deleted_and_struck_wording_in_word_is_left_out_and_inserted_wording_is_in() -> None:
    doc, out = docx.Document(), io.BytesIO()
    line = doc.add_paragraph("Due ")
    line.add_run("May 1").font.strike = True
    line._p.append(docx.oxml.parse_xml('<w:del xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:r><w:delText>June 2</w:delText></w:r></w:del>'))
    line._p.append(docx.oxml.parse_xml('<w:ins xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:r><w:t>July 3</w:t></w:r></w:ins>'))
    doc.save(out)
    text = job.read_file(out.getvalue(), "a.docx")["text"]
    assert re.fullmatch(re.escape(reader.STRUCK_FILE) + r"\nDue\s+July 3", text)
    doc, out = docx.Document(), io.BytesIO()
    line = doc.add_paragraph("the name ")
    line.add_run("a").font.strike = True
    line.add_run("nd position")
    doc.save(out)
    assert job.read_file(out.getvalue(), "a.docx")["text"] == "the name and position"


def test_joined_letters_are_letters() -> None:
    joined = "nonpro\ufb01t o\ufb03ce sta\ufb00 applica\u019fon submi\u01a9ed o\u01afer"
    assert clean_text(joined) == "nonprofit office staff application submitted offer"
    assert clean_text("\u01afu ti\u00ean, \u01a9 = 3") == "ffu ti\u00ean, \u01a9 = 3"  # only beside a Latin letter
    assert "nonprofit" in job.read_file(b"nonpro\xef\xac\x81t", "a.txt")["text"]


def test_a_long_sheet_is_read_whole_and_blank_rows_do_not_count(monkeypatch) -> None:
    book, out = openpyxl.Workbook(), io.BytesIO()
    for i in range(2456):
        book.active.append([f"County {i}", "urban"])
    other = book.create_sheet("Far")
    other["A1"], other["A3000"] = "first", "last"
    book.save(out)
    text = job.read_file(out.getvalue(), "a.xlsx")["text"]
    assert "County 2455 | urban" in text and text.endswith("=== Sheet: Far ===\nfirst\nlast") and "truncated" not in text
    monkeypatch.setattr(reader, "read", functools.partial(reader.read, limits=reader.Limits(workbook_chars=1000)))
    text = job.read_file(out.getvalue(), "a.xlsx")["text"]
    kept = text.count("County")
    assert len(text) < 1300 and f"Left out: {2456 - kept:,} rows of the sheet Sheet; 2 rows of the sheet Far." in text


def form(template: str) -> bytes:
    """A fillable form as Grants.gov's are: a page with a message, the wording in its XFA template."""
    doc = pymupdf.open(stream=pdf("The document you are trying to load requires Adobe Reader 8 or higher. You may not have it installed."))
    packet = doc.get_new_xref()
    doc.update_object(packet, "<<>>")
    doc.update_stream(packet, template.encode())
    acro = doc.get_new_xref()
    doc.update_object(acro, f"<</Fields [] /XFA [(template) {packet} 0 R]>>")
    doc.xref_set_key(doc.pdf_catalog(), "AcroForm", f"{acro} 0 R")
    return doc.tobytes()


def test_a_fillable_form_gives_its_wording() -> None:
    text = "<template><subform><draw><value><text>Estimated Funding</text></value></draw><draw><value><text>" + "A1b2" * 200 + "</text></value></draw></subform></template>"
    read = job.read_file(form(text), "SF424.pdf")
    assert read["status"] == "text" and "Estimated Funding" in read["text"] and "A1b2A1b2" not in read["text"]
    assert job.read_file(form("<template><subform/></template>"), "SF424.pdf") == {"status": "no_text", "reason": "empty_form", "again": False}


def test_hidden_email_addresses_are_shown() -> None:
    def hide(address: str, key: int = 0x5A) -> str:
        return bytes([key, *(key ^ byte for byte in address.encode())]).hex()

    source = (f'<p>Letters of intent to <a href="/cdn-cgi/l/email-protection" class="__cf_email__" data-cfemail="{hide("LOI@nih.gov")}">[email&#160;protected]</a>, '
              f'or <a href="/x"><span class="__cf_email__" data-cfemail="{hide("b.c@nih.gov", 7)}">[email&#160;protected]</span></a>. '
              '<span data-cfemail="zz">[email&#160;protected]</span></p>')
    assert reader.read_html(source.encode())[0] == "Letters of intent to LOI@nih.gov, or b.c@nih.gov. [email protected]"


# --- Round 3: what is kept of a listing or a page ---------------------------------


def words(topic: str, count: int = 200) -> str:
    """Wording of its own for each topic, long enough to be told from another."""
    return " ".join(f"{topic}{i % 7} item{i} of" for i in range(count))


NOFO = words("salmon")


def ranks(setup, *files: tuple, number: int = 1) -> list[int | None]:
    """The announcement_rank of files given as (name, text, day of December 2026, {more of the listing})."""
    setup.grant(number)
    for i, (name, text, day, *more) in enumerate(files):
        setup.site.add(number, 100 + i, name, text.encode(), **({"createdDate": f"Dec {day:02d}, 2026 10:00:00 AM EST", "fileDescription": ""} | (more[0] if more else {})))
    assert setup.run() == 0
    return [row[0] for row in setup.read("SELECT announcement_rank FROM attachments ORDER BY CAST(attachment_id AS INTEGER)")]


def test_folder_amendment_and_which_version_is_newest(setup) -> None:
    setup.grant(1)
    add = setup.site.add
    add(1, 10, "NOFO Final.txt", f"{NOFO} one".encode(), createdDate="Nov 17, 2026 01:02:53 PM EST", fileDescription="NOFO", folder_name="NOFO FY 26")
    add(1, 11, "Application Template.docx", word("two"), createdDate="Nov 17, 2026 01:03:52 PM EST", folder_name="NOFO FY 26")
    add(1, 12, "NOFO-Amended 12.8.2026.txt", f"{NOFO} three".encode(), "Revised Full Announcement", createdDate="Dec 09, 2026 06:43:48 AM EST", folder_name="Amended_12.8.26")
    add(1, 13, "NOFO- Amendment 2 12.11.2026.txt", f"{NOFO} four".encode(), createdDate="Dec 11, 2026 02:17:40 PM EST", folder_name="Relief AMENDMENT 2")
    add(1, 14, "NOFO- Amendment 2 Redline.txt", f"{NOFO} five".encode(), createdDate="Dec 11, 2026 02:19:57 PM EST", folder_name="Relief AMENDMENT 2")
    add(1, 15, "PROGRAM FAQ.pdf", pdf("six"), createdDate="Dec 29, 2026 01:41:20 PM EST", folder_name="FAQ")
    assert setup.run() == 0
    rows = {row[0]: row[1:] for row in setup.read(
        "SELECT attachment_id, folder_name, created_at, amendment, marked_up, announcement_rank FROM attachments")}
    assert rows["13"] == ("Relief AMENDMENT 2", "2026-12-11T19:17:40Z", 2, 0, 1) and rows["14"][2:] == (2, 1, 1)
    assert rows["12"][2:] == (None, 0, 2) and rows["10"][2:] == (None, 0, 3)
    assert rows["11"][4] is None and rows["15"][4] is None  # not the announcement itself
    assert {one["attachment_id"]: one["announcement_rank"] for one in setup.bundle(1)["attachments"]}["13"] == 1


@pytest.mark.parametrize("name, folder, amendment, marked", [
    ("FundOpp_DE-FOA-0003339_Amd_000008.pdf", "DE-FOA-0003339 (000008)", 8, 0),
    ("Final.pdf", "DE-FOA-0003339 (000008)", 8, 0),
    ("1. RDK-RAD-FOA-2024_AMEND4.pdf", None, 4, 0),
    ("RFI - DE-SOL-0008246 MOD 04 .pdf", None, 4, 0),
    ("Swift Current_NOFO_Amendment_4-22-2026.pdf", None, None, 0),
    ("AMD 1 NO TRACK CHANGES 11.17.2026.pdf", None, 1, 0),
    ("AMD 1 11.17.26 with TRACK CHANGES 1.pdf", None, 1, 1),
    ("Amendment 0005 (Redlined).pdf", None, 5, 1),
    ("model.pdf", None, None, 0)])
def test_amendment_numbers_and_marked_up_copies(name, folder, amendment, marked) -> None:
    row = {"name": name, "description": None, "folder": "Full Announcement", "folder_name": folder, "created_at": "2026-12-01T00:00:00Z"}
    job.label([row])
    assert (row["amendment"], row["marked_up"]) == (amendment, marked)


NIH_EXPIRED = ('<div class="noticeBar">This notice has expired. Check the <a href="/x">NIH Guide</a> for active notices.</div><p>EXPIRED</p>'
               '<li>This PAR has been reissued as <a href="https://grants.nih.gov/grants/guide/pa-files/PAR-2.html">PAR-2</a>.</li>')
NSF_REPLACED = '<li><span class="l">Replaced by: </span><a href="/funding/opportunities/abc/nsf26-525/solicitation">NSF 26-525</a></li>'


def test_a_page_that_says_it_is_no_longer_current_is_flagged(setup) -> None:
    pages = {1: NIH_EXPIRED, 2: "<p>Replaces: PAR-0</p>"}
    for number, notice in pages.items():
        link = f"https://grants.nih.gov/grants/guide/pa-files/PAR-{number}.html"
        setup.grant(number, more_info_url=link)
        setup.site.pages[link.removeprefix("https://")] = (200, f"<title>PAR-{number}</title>{notice}<p>{WORDS}</p>")
    for number, notice in {3: NSF_REPLACED, 4: "<h2> Program status: Archived </h2>"}.items():
        link = f"/funding/opportunities/abc/nsf{number}/solicitation"
        setup.grant(number, more_info_url=f"https://www.nsf.gov{link}", top_agency_code="NSF")
        setup.site.pages[f"www.nsf.gov{link}"] = (200, f"<title>NSF {number}</title><main>{notice}<p>{WORDS}</p></main>")
    assert setup.run() == 0
    told = {row[0]: row[1:] for row in setup.read("SELECT opportunity_id, page_state, page_state_note, replaced_by, replaced_by_url FROM attachments")}
    assert told[1] == ("expired", "This notice has expired. Check the NIH Guide for active notices.", "PAR-2",
                       "https://grants.nih.gov/grants/guide/pa-files/PAR-2.html")
    assert told[2] == (None, None, None, None)
    assert told[3] == ("replaced", "Replaced by: NSF 26-525", "NSF 26-525", "https://www.nsf.gov/funding/opportunities/abc/nsf26-525/solicitation")
    assert told[4] == ("archived", "Program status: Archived", None, None)


def test_a_replacement_link_to_another_site_is_not_passed_on() -> None:
    told = job.page_state('Replaced by: <a href="https://example.com/x">NSF 1</a>', WORDS, "https://www.nsf.gov/a/b/c")
    assert (told["page_state"], told["replaced_by"], told["replaced_by_url"]) == ("replaced", "NSF 1", None)


# --- Round 3: reading again once --------------------------------------------------


def as_before(setup) -> None:
    """Make the state what the version before left: no new columns, everything read by the first readers."""
    with sqlite3.connect(setup.folder / "state.sqlite") as db:
        for table, columns in (("attachments", job.LABEL_COLUMNS), ("files", ["reader"]), ("opportunities", ["labels", "emptied_at"])):
            for column in columns:
                db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        db.execute("DROP TABLE failures")
        db.execute("UPDATE attachments SET version = '2.1'")
        blob = gzip.compress(b"as read before", mtime=0)
        db.execute("UPDATE files SET text_gz = ?, chars = 14", (blob,))
        db.execute("UPDATE attachments SET chars = 14 WHERE file_id IS NOT NULL")


def test_files_an_older_reader_read_are_read_again_once(setup) -> None:
    same = pdf("shared words")
    for number in (1, 2):
        setup.grant(number)
        setup.site.add(number, number * 10, "a.pdf", same)
    setup.site.add(1, 11, "b.txt", b"plain")
    setup.grant(3)
    setup.run()
    as_before(setup)
    assert setup.run() == 0  # the same daily file: started because of what is to be read again
    assert setup.site.count(job.LISTING_URL) == 2  # the one without files is not listed
    assert setup.site.count("/download/") == 1  # the text file is as it was; the shared PDF is asked for once
    assert "shared words" in setup.text(10) and "shared words" in setup.text(20) and setup.text(11) == "as read before"
    assert setup.read("SELECT count(*) FROM attachments a JOIN files f USING (file_id) WHERE a.chars <> f.chars") == [(0,)]
    assert setup.read("SELECT count(*) FROM attachments WHERE created_at IS NULL") == [(0,)]
    assert setup.check() == 0 and "shared words" in setup.bundle(2)["attachments"][0]["text"]
    assert setup.run() == 0 and setup.site.asked == []


def test_a_stopped_reading_again_goes_on_and_the_served_file_waits(setup, monkeypatch) -> None:
    for number in range(1, 5):
        setup.grant(number)
        setup.site.add(number, number, "a.pdf", pdf(f"words {number}"))
    setup.run()
    as_before(setup)
    before, read = setup.served.read_bytes(), job.read_file
    monkeypatch.setattr(job, "read_file", lambda data, name: read(data, name) if setup.site.count("/download/") < 3 else (_ for _ in ()).throw(SystemExit(143)))
    with pytest.raises(SystemExit):
        setup.run()
    assert setup.served.read_bytes() == before
    monkeypatch.setattr(job, "read_file", read)
    assert setup.run() == 0 and setup.site.count("/download/") == 2
    assert all(f"words {number}" in setup.text(number) for number in range(1, 5))


def test_text_stays_when_reading_an_unchanged_file_again_fails(setup, monkeypatch) -> None:
    setup.grant(1)
    setup.site.add(1, 10, "a.pdf", pdf("words"))
    setup.run()
    as_before(setup)
    monkeypatch.setattr(job, "read_file", lambda data, name: {"status": "failed", "reason": "took_too_long", "again": True})
    for tries in range(job.MAX_ATTEMPTS):
        assert setup.run() == 0
        assert setup.site.count("/download/") == 1 and setup.text(10) == "as read before"
        setup.now += dt.timedelta(hours=job.RETRY_HOURS * (tries + 1))
    assert setup.run() == 0 and setup.site.asked == []  # given up: what is held stays


def test_a_page_read_again_shows_the_addresses_although_it_was_read_today(setup) -> None:
    link = "https://grants.nih.gov/grants/guide/pa-files/PAR-1.html"
    setup.grant(1, more_info_url=link)
    setup.site.pages[link.removeprefix("https://")] = (200, f'<p>{WORDS}</p><a data-cfemail="5a3b1a34">[email&#160;protected]</a>')
    setup.run()
    as_before(setup)
    assert setup.run() == 0 and "a@n" in setup.read("SELECT text FROM files")[0][0]


# --- Round 4: which files are versions of the announcement -------------------------


@pytest.mark.parametrize("files, expected", [
    # Two versions in one folder: only the date tells them apart.
    ([("Foa_Content_A_2.txt", f"{NOFO} new", 20), ("Foa_Content_A.txt", f"{NOFO} old", 1)], [1, 2]),
    # Words that name a side document elsewhere do not hide a new version, nor does a number that looks like a form's.
    ([("Planning NOFO_FINAL.txt", f"{NOFO} old", 1), ("Planning NOFO - Updates.txt", f"{NOFO} new", 20, {"fileDescription": "NOFO with EDGE application instructions"})], [2, 1]),
    ([("MURI N0001426SF002.txt", NOFO, 1), ("MURI N0001426SF002_Amendment1.txt", f"{NOFO} new", 20)], [2, 1]),
    # A short first notice, then the announcement under the same name.
    ([("Signed BUILD NOFO-11.30.2026.txt", words("salmon", 30), 1), ("BUILD NOFO.txt", NOFO, 20, {"fileDescription": "BUILD NOFO - UPDATED"})], [2, 1]),
    # Not versions: a notice under it, a topic list, an addendum, forms, a short amendment, sources sought.
    ([("BAA.txt", NOFO, 1), ("BAA Special Notice Announcement.txt", words("trout"), 20), ("All Topics Document for BAA.txt", words("cod"), 21),
      ("BAA Addendum M.txt", words("eel"), 22), ("ED_900.txt", words("form"), 23), ("BAA Amendment 0007.txt", "The due date is moved.", 24),
      ("BAA Sources Sought Notice.txt", words("crab"), 25)], [1, None, None, None, None, None, None]),
    # Part 2 is no older version of Part 1, and a part with one version has nothing to say.
    ([("NOFO_Part 2.txt", words("trout"), 1), ("NOFO.txt", NOFO, 1), ("NOFO_Part 1_Modification 000001.txt", f"{NOFO} new", 20)], [None, 2, 1]),
    # Each part has its versions.
    ([("NOFO Part 1.txt", NOFO, 1), ("NOFO Part 2.txt", words("trout"), 1), ("NOFO Part 1 Amendment 1.txt", f"{NOFO} new", 20),
      ("NOFO Part 2 Amendment 1.txt", f"{words('trout')} new", 20)], [2, 2, 1, 1]),
    # The same announcement as Word and PDF is one version.
    ([("NOFO.txt", NOFO, 1), ("NOFO.html", NOFO, 1)], [1, 1]),
    # Replaced in place: the later date counts.
    ([("NOFO a.txt", f"{NOFO} a", 1, {"lastUpdatedDate": "Dec 20, 2026 10:00:00 AM EST"}), ("NOFO b.txt", f"{NOFO} b", 10)], [1, 2]),
    # Numbers and dates at odds: nothing is said.
    ([("NOFO Amendment 2.txt", f"{NOFO} a", 1), ("NOFO Amendment 1.txt", f"{NOFO} b", 10)], [None, None]),
    # No file is called an announcement.
    ([("Safety Guidance.txt", words("a"), 1), ("Schematics.txt", words("b"), 20)], [None, None]),
    # The only file is it, whatever its name.
    ([("Application instructions.txt", NOFO, 1)], [1]),
])
def test_only_versions_of_the_announcement_are_ranked(setup, files, expected) -> None:
    assert ranks(setup, *files) == expected


def test_a_file_replaced_in_place_is_read_again_and_says_when(setup) -> None:
    setup.grant(1)
    setup.site.add(1, 10, "a.txt", b"due May 1")
    setup.site.add(1, 11, "b.txt", b"untouched", lastUpdatedDate="Dec 01, 2026 10:05:00 AM EST")
    setup.run()
    assert setup.read("SELECT updated, updated_at FROM attachments ORDER BY attachment_id") == [(None, None), (None, "2026-12-01T15:05:00Z")]
    setup.site.files[10] = (b"due May 2", setup.site.files[10][1] | {"lastUpdatedDate": "Dec 29, 2026 09:00:00 AM EST"})  # the same size
    setup.next_day()
    setup.grant(1, last_updated="2026-12-30")
    assert setup.run() == 0 and setup.site.count("/download/") == 1 and setup.text(10) == "due May 2"
    assert setup.read("SELECT created, updated, updated_at FROM attachments WHERE attachment_id = '10'") == [("2026-12-01", "2026-12-29", "2026-12-29T14:00:00Z")]
    assert setup.bundle(1)["attachments"][0]["updated"] == "2026-12-29"


def test_the_same_bytes_under_two_names_have_one_length(setup, monkeypatch) -> None:
    data = pdf("The same announcement under two names, long enough to be read as text.")
    setup.grant(1)
    setup.site.add(1, 10, "a", data)
    setup.site.add(1, 11, "a.pdf", data)
    monkeypatch.setitem(job.READERS, "", 1)
    read, lengths = job.read_file, iter((5, 9))
    monkeypatch.setattr(job, "read_file", lambda *file: read(*file) | {"text": "x" * next(lengths)})
    assert setup.run() == 0
    assert setup.read("SELECT chars FROM attachments") == [(9,), (9,)]


def test_a_listed_type_that_says_nothing_is_taken_from_the_name() -> None:
    assert job.file_type("application/octet-stream", "a.PDF") == "application/pdf" and job.file_type(None, "a.docx").endswith("wordprocessingml.document")
    assert job.file_type("Application/PDF; x", "a.docx") == "application/pdf"
    assert job.file_type("application/octet-stream", "a.bin") == "application/octet-stream"


# --- Round 4: text ----------------------------------------------------------------


def saved(doc) -> bytes:
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def test_a_page_read_from_an_image_says_so_and_is_counted(setup, monkeypatch) -> None:
    if not shutil.which("tesseract"):
        pytest.skip("tesseract is not installed")
    monkeypatch.setattr(reader, "ocr_png_bytes", lambda png, *more: "Awards are $500,000 for each of the projects in this scanned announcement.")
    doc = pymupdf.open(stream=pdf("An ordinary page with enough words that nobody takes it for a scan of anything. " * 3))
    picture = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 300, 300))
    picture.clear_with(90)
    scan = doc.new_page()
    scan.insert_image(scan.rect, pixmap=picture)
    setup.grant(1)
    setup.site.add(1, 10, "a.pdf", doc.tobytes())
    setup.site.add(1, 11, "b.txt", b"plain")
    assert setup.run() == 0
    first, _, second = setup.text(10).partition("--- Page 2 ---")
    assert reader.OCR_PAGE not in first and second.strip().startswith(f"{reader.OCR_PAGE}\nAwards are $500,000")
    assert setup.read("SELECT ocr_pages FROM attachments ORDER BY attachment_id") == [(1,), (0,)]


def test_a_page_whose_letters_stand_for_others_is_unreadable() -> None:
    page_ = "Register in the system before you submit and keep the registration active for the whole period of award. " * 6
    coded = page_.translate(str.maketrans("abcdefghijklmnopqrstuvwxyz", "cdefghijklmnopqrstuvwxyzab"))
    assert is_unreadable(coded) and not is_unreadable(page_)
    assert not is_unreadable("Las solicitudes deben presentarse antes del cierre de la convocatoria para organizaciones. " * 6)


def test_footnotes_equations_and_diagrams_in_word() -> None:
    w, m = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"', 'xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"'
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part
    doc, office = docx.Document(), "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

    def part(name: str, kind: str, xml: str) -> str:
        return doc.part.relate_to(Part(PackURI(name), "application/xml", xml.encode(), doc.part.package), f"{office}/{kind}")

    part("/word/footnotes.xml", "footnotes", f'<w:footnotes {w}><w:footnote w:type="separator" w:id="0"><w:p/></w:footnote>'
         '<w:footnote w:id="1"><w:p><w:r><w:t>Within 45 business days.</w:t></w:r></w:p></w:footnote></w:footnotes>')
    diagram = part("/word/diagrams/data1.xml", "diagramData", '<d:dataModel xmlns:d="http://schemas.openxmlformats.org/drawingml/2006/diagram" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                   '<d:ptLst><d:pt type="doc"/><d:pt><d:t><a:p><a:r><a:t>Phase 1: apply</a:t></a:r></a:p></d:t></d:pt><d:pt type="pres"/></d:ptLst></d:dataModel>')
    line = doc.add_paragraph("An emergency application")
    line._p.append(docx.oxml.parse_xml(f'<w:r {w}><w:footnoteReference w:id="1"/></w:r>'))
    line.add_run(" may be sent.")
    doc.add_paragraph("Stability ")._p.append(docx.oxml.parse_xml(
        f'<m:oMath {m}><m:r><m:t>3\u00d7</m:t></m:r><m:sSup><m:e><m:r><m:t>10</m:t></m:r></m:e><m:sup><m:r><m:t>-10</m:t></m:r></m:sup></m:sSup>'
        '<m:r><m:t>/</m:t></m:r><m:rad><m:deg/><m:e><m:r><m:t>t</m:t></m:r></m:e></m:rad></m:oMath>'))
    doc.add_paragraph("Rate ")._p.append(docx.oxml.parse_xml(
        f'<w:r {w}><w:object><o:OLEObject xmlns:o="urn:schemas-microsoft-com:office:office" ProgID="Equation.DSMT4"/></w:object></w:r>'))
    doc.add_paragraph("Steps")._p.append(docx.oxml.parse_xml(
        f'<w:r {w}><w:drawing><d:relIds xmlns:d="http://schemas.openxmlformats.org/drawingml/2006/diagram" xmlns:r="{office}" r:dm="{diagram}"/></w:drawing></w:r>'))
    assert job.read_file(saved(doc), "a.docx")["text"].split("\n") == [
        "An emergency application[footnote 1] may be sent.", "[Footnote 1: Within 45 business days.]", "Stability 3\u00d710^(-10)/sqrt(t)",
        f"Rate {reader.EQUATION}", "Steps", "Phase 1: apply"]


def test_a_sheet_keeps_its_columns_formats_and_says_what_is_hidden(monkeypatch) -> None:
    book = openpyxl.Workbook()
    for row in (["Topic", None, "Open", "Share", "Due", "Cost"], [], ["One", None, None, 0.25, dt.datetime(2026, 12, 31), 1234.5], ["Two", None, "yes", None, None, None]):
        book.active.append(row)
    book.active["D3"].number_format, book.active["E3"].number_format, book.active["F3"].number_format = "0%", "m/d/yyyy", '"$"#,##0.00'
    hidden = book.create_sheet("Lists")
    hidden["A1"], hidden.sheet_state = "choice", "hidden"
    text = job.read_file(saved(book), "a.xlsx")["text"]
    assert text == ("=== Sheet: Sheet ===\nTopic | Open | Share | Due | Cost\nOne | | 25% | 2026-12-31 | $1,234.50\nTwo | yes\n\n"
                    f"=== Sheet: Lists ===\n{reader.HIDDEN_SHEET}\nchoice")
    monkeypatch.setattr(reader, "read", functools.partial(reader.read, limits=reader.Limits(workbook_chars=300)))  # blanks are not what fills a text
    book = openpyxl.Workbook()
    for i in range(1, 30):
        book.active.cell(i, i, "x")
    assert "Blank cells of this sheet are left out" in job.read_file(saved(book), "a.xlsx")["text"]


@pytest.mark.parametrize("value, code, expected", [
    (0.155, "0%", "15.5%"), (0.5, "0.00%", "50.00%"), (1500, "#,##0", "1,500"), (-20, '"$"#,##0_);("$"#,##0)', "-$20"), (3.0, "General", "3"),
    (0.1 + 0.2, None, "0.3"), (2026, "0", "2026"), (dt.datetime(2026, 5, 1, 17, 0), "m/d/yy h:mm", "2026-05-01 17:00"), (True, None, "TRUE"), ("00123", "@", "00123")])
def test_a_cell_is_shown_by_its_format(value, code, expected) -> None:
    assert reader.shown(value, code) == expected


def test_wording_put_over_struck_wording_stands_in_its_place() -> None:
    doc = pymupdf.open(stream=lined(("until 5:00PM Eastern Time, ", 0), ("4", 1), (" July 2027.", 0)))
    x = 50 + pymupdf.get_text_length("until 5:00PM Eastern Time, ", fontsize=12)
    doc[0].insert_text((x - 3, 92), "12", fontsize=10)
    text = job.read_file(doc.tobytes(), "redline.pdf")["text"]
    assert "Eastern Time, 12 July 2027." in text and text.count("12") == 1 and "prefer that one" in text.split("\n")[0]


def test_letters_struck_within_a_word_go_when_the_line_fits_them() -> None:
    assert re.search(r"www\.nre\.navy", job.read_file(lined(("www.", 0), ("onr", 1), ("nre.navy", 0)), "a.pdf")["text"])


def test_split_words_are_joined_and_compounds_are_not() -> None:
    text = "An organiza-\ntion and a long-\nterm plan. Regula-\ntion. A cost-\nshare. Sub-\nrecipients pay subrecipients. Visit a-b.gov/long-\nterm. non-\nfederal pre-\naward"
    assert reader.join_split_words(text) == ("An organization\nand a long-\nterm plan. Regulation.\nA cost-\nshare. Subrecipients\npay subrecipients. "
                                          "Visit a-b.gov/long-\nterm. non-\nfederal pre-\naward")


def test_signs_of_symbol_fonts_are_plain() -> None:
    assert clean_text("\uf0b7 one\n \uf0a7\ttwo\n\uf02d three\n\uf0fc four\n\uf06f five\n\u03bf six\n\x98 seven\n\u25aa eight") == (
        "\u2022 one\n \u2022\ttwo\n- three\n\u2713 four\n\u2610 five\n\u2022 six\n\u2022 seven\n\u25aa eight")
    assert clean_text("Tab 1 \uf02d Forms") == "Tab 1 - Forms"
    assert clean_text("the angle \u03bf is") == "the angle \u03bf is"


def test_a_menu_beside_every_page_is_kept_once() -> None:
    menu = "1. Review\n2. Get Ready\n3. Prepare\n4. Learn\n5. Submit"
    head = "HRSA-27-1\nHealth Program\nFiscal Year 2027\nDraft"
    text = "".join(f"--- Page {i} ---\n{head}\nPage {i} has its own words\n{menu}\n" for i in range(1, 8))
    done = reader.drop_menus(text)
    assert done.count("2. Get Ready") == 1 and done.index("2. Get Ready") < done.index("--- Page 2") and done.count(head) == 7
    assert all(f"Page {i} has its own words" in done for i in range(1, 8))
    steps = "".join(f"--- Page {i} ---\nWords {i}\n" + (menu if i == 3 else "") + "\n" for i in range(1, 8))
    assert reader.drop_menus(steps) == steps


def test_table_rows_with_paragraphs_in_their_cells_stay_whole() -> None:
    table = ("<table><tr><th><p>New</p></th><th><p>Renewal /<br>Resubmission</p></th><th><p>Start</p></th></tr>"
             "<tr><td><p>February 5, 2026</p></td><td><p>March 5, 2026 *</p></td><td><p>July 2026</p></td></tr></table>")
    assert [line for line in reader.read_html(table.encode())[0].split("\n") if line] == ["New | Renewal / Resubmission | Start", "February 5, 2026 | March 5, 2026 * | July 2026"]
    long = "Words of a page laid out with a table. " * 20
    assert reader.read_html(f"<table><tr><td>menu</td><td><p>{long}</p><p>Next</p></td></tr></table>".encode())[0].split("\n")[-1] == "Next"


def test_the_ends_of_followed_pages_are_left_out() -> None:
    nih = "The wording.\nWeekly TOC for this Announcement\nNIH Funding Opportunities and Notices\nDepartment of Health"
    assert job.without_page_ends(nih) == "The wording."
    assert job.without_page_ends("The wording.\nShare\nShare on FacebookShare on X (formerly known as Twitter)Share on LinkedInEmail") == "The wording."
    assert job.without_page_ends("Share on Facebook what you learn.") == "Share on Facebook what you learn."


# --- Round 3: guard rails ---------------------------------------------------------


@pytest.mark.parametrize("broken", ["link", "pointer", "file", "listing"])
def test_one_bad_item_does_not_stop_the_others(setup, monkeypatch, broken) -> None:
    for number in (1, 2, 3):
        setup.grant(number)
        setup.site.add(number, number * 10, "a.txt", b"text %d" % number)
    if broken == "link":
        setup.grant(1, more_info_url="http://[bad/grants/guide/x.html")
    elif broken == "pointer":
        setup.site.add(1, 11, "p.html", b"<meta http-equiv='refresh' content='0; URL=http://[bad'><body></body>")
    elif broken == "file":
        read = job.read_file
        monkeypatch.setattr(job, "read_file", lambda data, name: read(data, name) if data != b"text 1" else (_ for _ in ()).throw(MemoryError()))
    else:
        setup.site.files[10][1]["fileName"] = {"not": "a name"}
    assert setup.run() == 0
    assert {row[0] for row in setup.read("SELECT opportunity_id FROM attachments WHERE status = 'text'")} >= {2, 3}


def test_an_opportunity_that_keeps_failing_is_kept_noted_tried_again_and_cleared(setup, monkeypatch) -> None:
    for number in (1, 2):
        setup.grant(number)
        setup.site.add(number, number * 10, "a.txt", b"text %d" % number)
    setup.run()
    keep = job.Run.read_attachment
    monkeypatch.setattr(job.Run, "read_attachment", lambda self, row, *rest: keep(self, row, *rest) if row["attachment_id"] != "10" else 1 / 0)
    for runs in (1, 2, 3):
        setup.next_day()
        setup.grant(1, last_updated=setup.now.date().isoformat())
        setup.grant(2, last_updated=setup.now.date().isoformat())
        assert setup.run() == 0 and setup.text(10) == "text 1"
        assert [(one["opportunity"], one["runs"]) for one in setup.status()["failing"]] == [(1, runs)]
        assert "ZeroDivisionError" in setup.status()["failing"][0]["error"]
        assert setup.site.count(job.LISTING_URL) == 2
    monkeypatch.setattr(job.Run, "read_attachment", keep)
    setup.now += dt.timedelta(hours=6)
    assert setup.run() == 0 and setup.status()["failing"] == []


def test_an_opportunity_that_ends_the_run_goes_last_and_is_then_left_out(setup, monkeypatch) -> None:
    for number in (1, 2):
        setup.grant(number)
        setup.site.add(number, number * 10, "a.txt", b"text %d" % number)
    read = job.read_file
    monkeypatch.setattr(job, "read_file", lambda data, name: read(data, name) if data != b"text 1" else (_ for _ in ()).throw(SystemExit(137)))
    for _ in range(job.MAX_KILLED):
        with pytest.raises(SystemExit):
            setup.run()
    assert setup.run() == 0 and setup.text(20) == "text 2"
    assert setup.status()["failing"][0] | {"since": ""} == {"opportunity": 1, "runs": 2, "error": "the run ended while reading it", "since": ""}
    monkeypatch.setattr(job, "read_file", read)
    setup.next_day()
    assert setup.run() == 0 and setup.site.asked == []
    setup.grant(1, last_updated="2026-12-20")
    with sqlite3.connect(setup.folder / "state.sqlite") as db:  # held from before, and changed since
        db.execute("INSERT INTO opportunities (id, last_updated, listed_at) VALUES (1, '2026-12-01', '2026-12-02T00:00:00Z')")
    assert setup.run() == 0 and setup.text(10) == "text 1" and setup.status()["failing"] == []


def test_a_run_killed_during_the_uploads_is_not_taken_for_done(setup, monkeypatch) -> None:
    for number in (1, 2):
        setup.grant(number)
        setup.site.add(number, number, "a.txt", b"text")
    setup.run()
    setup.now += dt.timedelta(hours=6)
    setup.site.add(1, 11, "b.txt", b"more")
    setup.grant(1, last_updated="2026-12-28")
    put = job.Folder.put
    monkeypatch.setattr(job.Folder, "put", lambda *_: (_ for _ in ()).throw(SystemExit(143)))
    with pytest.raises(SystemExit):
        setup.run()
    status = setup.status()
    assert status["ok"] is False and status["problems"] == ["the run did not finish"] and status["running_since"] == "2026-12-29T17:00:00Z"
    assert setup.check() == 1
    monkeypatch.setattr(job.Folder, "put", put)
    assert setup.run() == 0 and len(setup.bundle(1)["attachments"]) == 2
    assert setup.status()["ok"] and "running_since" not in setup.status() and setup.check() == 0


def test_both_copies_give_one_time(setup) -> None:
    def times() -> tuple[str, str]:
        return setup.read("SELECT value FROM meta WHERE key = 'last_run_at'")[0][0], json.loads((setup.r2 / "_status.json").read_text())["last_run_at"]

    setup.grant(1)
    setup.site.add(1, 1, "a.txt", b"text")
    setup.run()
    assert times() == ("2026-12-29T11:00:00Z",) * 2
    setup.next_day()
    setup.grant(1, last_updated="2026-12-30")
    setup.site.broken["fetchOpportunity"] = 429
    assert setup.run() == job.EXIT_UNHEALTHY
    assert times() == ("2026-12-29T11:00:00Z",) * 2  # when the texts were read, not when it failed
    assert json.loads((setup.r2 / "_status.json").read_text())["opportunity_ids"] == [1]
    assert json.loads((setup.r2 / "_status.json").read_text())["last_run_ok"] is False


def test_files_that_vanish_for_an_hour_are_not_dropped(setup) -> None:
    for number in range(1, 41):
        setup.grant(number)
        setup.site.add(number, number, "a.txt", b"text %d" % number)
    setup.run()
    folders = dict(setup.site.folders)
    setup.site.folders.clear()
    setup.next_day()
    for number in range(1, 41):
        setup.grant(number, last_updated="2026-12-30")
    assert setup.run() == 0 and setup.read("SELECT count(*) FROM attachments") == [(40,)]
    setup.now += dt.timedelta(hours=6)
    assert setup.run() == job.EXIT_UNHEALTHY  # still nothing: too much to believe
    setup.site.folders.update(folders)
    setup.now += dt.timedelta(hours=18)
    assert setup.run() == 0 and setup.read("SELECT count(*) FROM attachments") == [(40,)]  # by itself, at the next run
    assert setup.check() == 0


def test_the_check_opens_bundles_and_waits_for_no_run(setup) -> None:
    for number in (1, 2):
        setup.grant(number)
        setup.site.add(number, number, "a.txt", b"text")
    setup.run()
    assert setup.check() == 0
    path = setup.r2 / "opportunities/2.json.gz"
    whole = path.read_bytes()
    path.write_bytes(whole[:-9])  # there by name, but cut off
    assert setup.check() == 1
    path.write_bytes(whole)
    status = (setup.r2 / "_status.json").read_text()
    (setup.r2 / "_status.json").write_text(status.replace("2026-12-29T11", "2026-12-28T11"))
    assert setup.check() == 1
    with job.only_run(setup.folder):
        assert setup.check() == 0  # a run is going: nothing is compared
    with sqlite3.connect(setup.served) as db:
        db.execute("UPDATE meta SET value = '1' WHERE key = 'schema_version'")
    assert setup.check() == 0  # the file of the version before: the next run builds a new one


# --- The D1 copy ------------------------------------------------------------------


class FakeD1:
    """The D1 HTTP API over SQLite, as tests/test_grants_gov_loader.py has it, with D1's foreign keys on and its limit on a row."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.requests: list[list[dict]] = []
        self.fail_at = None  # the request that gets no answer
        self.commit_first = False  # ... although it was carried out
        self.seen: list[bool] = []  # after each request, whether the Worker would search

    def post(self, body: bytes) -> dict:
        batch = json.loads(body)["batch"]
        self.requests.append(batch)
        lost = self.fail_at is not None and len(self.requests) >= self.fail_at
        if lost and not self.commit_first:
            raise job.loader.D1Error("no answer")
        results = []
        self.db.execute("BEGIN")
        try:
            for statement in batch:
                assert len(statement["sql"].encode()) <= 100_000 and len(statement["params"]) <= 100
                assert all(isinstance(p, str) and len(p.encode()) <= 2_000_000 for p in statement["params"])
                before = self.db.total_changes
                found = [dict(row) for row in self.db.execute(statement["sql"], statement["params"])]
                results.append({"results": found, "meta": {"rows_written": self.db.total_changes - before}})
        except sqlite3.Error as error:
            self.db.execute("ROLLBACK")
            return {"success": False, "errors": [str(error)]}
        self.db.execute("COMMIT")
        self.seen.append(self.searchable())
        if lost:
            raise job.loader.D1Error("no answer")
        return {"success": True, "result": results}

    def searchable(self) -> bool:
        try:
            return self.db.execute("SELECT count(*) FROM meta WHERE key = 'last_run_at'").fetchone()[0] == 1
        except sqlite3.OperationalError:
            return False

    def client(self):
        return job.loader.D1(post=self.post)

    def texts_sent(self, since: int = 0) -> list[str]:
        return [statement["params"][0] for batch in self.requests[since:] for statement in batch if statement["sql"] == job.PUT_FILE]

    def rows_sent(self, since: int = 0) -> list[int]:
        return sorted({row[0] for batch in self.requests[since:] for statement in batch if statement["sql"] == job.PUT_ROWS for row in json.loads(statement["params"][0])})

    def load(self, setup, **how) -> str:
        return job.sync_copy(setup.served, self.client(), **how)


LOOKED_FOR = ("hatchery", '"hatchery plan"', "text OR more", "plan NOT seven", "applicants")


def held(db: sqlite3.Connection) -> dict:
    """Every row the Worker reads, and what the index answers: texts, scores and the words around a match."""
    out = {table: sorted(map(repr, (tuple(row) for row in db.execute(f"SELECT {columns} FROM {table}"))))
           for table, columns in (("files", "file_id, chars, text"), ("attachments", ", ".join(job.COLUMNS)), ("meta", "key, value"))}
    for words in LOOKED_FOR:
        out[words] = sorted((row[0], round(row[1], 9), row[2], row[3]) for row in db.execute(
            "SELECT f.file_id, bm25(files_fts), snippet(files_fts, 0, '[', ']', '...', 8), highlight(files_fts, 0, '[', ']') "
            "FROM files_fts JOIN files f ON f.rowid = files_fts.rowid WHERE files_fts MATCH ?", (words,)))
    out["indexed"] = db.execute("SELECT count(*) FROM files_fts_docsize").fetchone()[0]
    return out


def same(d1: FakeD1, setup) -> None:
    with sqlite3.connect(f"{setup.served.as_uri()}?mode=ro", uri=True) as served:
        assert held(d1.db) == held(served)
    d1.db.execute("INSERT INTO files_fts (files_fts, rank) VALUES ('integrity-check', 1)")  # raises when index and texts differ


@pytest.fixture
def filled(setup):
    """Eight opportunities with a file each, one of them with two, and a D1 copy that matches."""
    for number in range(1, 9):
        setup.grant(number)
        setup.site.add(number, number, f"{number}.txt", f"Plan {number}. {WORDS} {'seven' * (number == 7)}".encode())
    setup.site.add(1, 11, "logo.png", b"\x89PNG")
    assert setup.run() == 0
    d1 = FakeD1()
    assert d1.load(setup, first=True) == "2026-12-29T11:00:00Z"
    return setup, d1


def next_day(setup) -> None:
    """One text new, one changed, one gone with its opportunity, and one attachment only renamed."""
    setup.next_day()
    setup.grant(9)
    setup.site.add(9, 9, "9.txt", b"A new hatchery text")
    setup.site.files[2] = (b"More text instead", setup.site.files[2][1] | {"fileLobSize": 17, "lastUpdatedDate": "Dec 29, 2026 10:00:00 AM EST"})
    setup.grant(2, last_updated="2026-12-30")
    setup.grant(3, archive_date="2026-12-01")
    setup.site.files[4][1]["fileDescription"] = "Renamed"
    setup.grant(4, last_updated="2026-12-30")
    assert setup.run() == 0


def test_the_schema_is_the_servers_and_the_id_is_the_workers() -> None:
    folder = ROOT / "deploy" / "grants-gov"
    assert job.statements_of((folder / "attachments-schema.sql").read_text()) == job.statements_of(job.SERVED_SCHEMA + job.SYNC_TABLES)
    config = (folder / "wrangler.jsonc").read_text()
    assert len(re.findall(r'"binding": "ATTACHMENTS_INDEX",\s*"database_name": "grants-gov-attachments",\s*"database_id": "' + job.D1_ID + '"', config)) == 2


def test_the_first_load_gives_the_same_rows_and_search_answers(filled) -> None:
    setup, d1 = filled
    same(d1, setup)
    client = d1.client()
    assert job.sync_copy(setup.served, client) == "2026-12-29T11:00:00Z" and client.written == 0  # nothing changed: nothing written
    assert job.copy_state(client) == "ok"


def test_only_what_changed_is_written_and_the_index_stays_in_step(filled, capsys) -> None:
    setup, d1 = filled
    next_day(setup)
    before, asked = len(d1.requests), len(d1.seen)
    assert d1.load(setup) == "2026-12-30T11:00:00Z"
    ids = {row[0]: row[1] for row in setup.read("SELECT opportunity_id, file_id FROM attachments WHERE file_id IS NOT NULL")}
    assert sorted(d1.texts_sent(before)) == sorted([ids[2], ids[9]]) and d1.rows_sent(before) == [2, 4, 9]
    assert "2 texts to add, 0 to change, 2 to remove" in capsys.readouterr().out  # another file is another text
    assert all(d1.seen[asked:])  # one transaction: searched all the while
    same(d1, setup)
    assert not d1.db.execute("SELECT 1 FROM attachments WHERE opportunity_id = 3").fetchone()


def test_the_same_file_read_otherwise_keeps_its_row_and_changes_the_index(filled) -> None:
    """A newer reader's text of unchanged bytes: the attachments name it all the while."""
    setup, d1 = filled
    with sqlite3.connect(setup.folder / "state.sqlite") as state:
        file_id = state.execute("SELECT file_id FROM attachments WHERE opportunity_id = 7").fetchone()[0]
        text = "Another reading, without the word"
        state.execute("UPDATE files SET text_gz = ?, chars = ? WHERE file_id = ?", (gzip.compress(text.encode()), len(text), file_id))
        state.execute("UPDATE attachments SET chars = ? WHERE file_id = ?", (len(text), file_id))
    rowid = d1.db.execute("SELECT rowid FROM files WHERE file_id = ?", (file_id,)).fetchone()[0]
    setup.next_day()
    setup.grant(8, last_updated="2026-12-30")
    assert setup.run() == 0
    before = len(d1.requests)
    d1.load(setup)
    assert d1.texts_sent(before) == [file_id] and d1.db.execute("SELECT rowid FROM files WHERE file_id = ?", (file_id,)).fetchone()[0] == rowid
    same(d1, setup)
    assert not d1.db.execute("SELECT 1 FROM files_fts WHERE files_fts MATCH 'seven'").fetchone()


@pytest.mark.parametrize("commit_first", [False, True])
def test_a_first_load_that_is_cut_off_is_not_searched_and_goes_on(filled, monkeypatch, commit_first) -> None:
    setup, _ = filled
    monkeypatch.setattr(job, "D1_STATEMENTS", 8)  # two texts
    fake = FakeD1()
    fake.commit_first = commit_first
    with pytest.raises(job.Refused, match="--d1-load"):
        fake.load(setup)  # an empty database is filled only when asked to
    assert not fake.db.execute("SELECT 1 FROM sqlite_master").fetchone()
    fake.fail_at = len(fake.requests) + 7
    with pytest.raises(job.loader.D1Error):
        fake.load(setup, first=True)
    there = {row[0] for row in fake.db.execute("SELECT file_id FROM file_sync")}
    assert 0 < len(there) < 8 and not any(fake.seen)
    fake.fail_at = None
    with pytest.raises(job.Refused, match="--d1-load"):
        fake.load(setup)
    before = len(fake.requests)
    fake.load(setup, first=True)
    assert set(fake.texts_sent(before)) == {row[0] for row in setup.read("SELECT file_id FROM files")} - there
    same(fake, setup)


@pytest.mark.parametrize("commit_first", [False, True])
@pytest.mark.parametrize("request_number", range(1, 13))
def test_a_days_changes_that_are_cut_off_are_finished_by_the_next_run(filled, monkeypatch, request_number, commit_first) -> None:
    setup, d1 = filled
    next_day(setup)
    monkeypatch.setattr(job, "D1_STATEMENTS", 1)  # every step a transaction of its own
    d1.fail_at, d1.commit_first, since = len(d1.requests) + request_number, commit_first, len(d1.seen)
    with pytest.raises(job.loader.D1Error):
        d1.load(setup)
    texts = {row[0] for row in d1.db.execute("SELECT file_id FROM files")}
    if d1.searchable():  # then it is wholly the day before's or wholly today's
        with sqlite3.connect(setup.served) as served:
            assert d1.db.execute("SELECT value FROM meta WHERE key = 'last_run_at'").fetchone()[0].startswith("2026-12-29") or texts == {
                row[0] for row in served.execute("SELECT file_id FROM files")}
    d1.fail_at = None
    d1.load(setup)
    same(d1, setup)
    assert since < len(d1.seen)


def test_a_sync_of_several_transactions_is_not_searched_until_the_last(filled, monkeypatch) -> None:
    setup, d1 = filled
    next_day(setup)
    monkeypatch.setattr(job, "D1_STATEMENTS", 1)
    d1.seen.clear()
    d1.load(setup)
    changes = [seen for seen, batch in zip(d1.seen, d1.requests[-len(d1.seen):]) if not batch[0]["sql"].startswith("SELECT") and batch[0]["sql"] != "ANALYZE"]
    assert len(changes) >= 5 and changes == [False] * (len(changes) - 1) + [True]


def test_a_request_sent_twice_gives_the_same_rows(filled) -> None:
    setup, d1 = filled
    next_day(setup)
    client = d1.client()
    client.post = lambda body: (d1.post(body), d1.post(body))[1]
    job.sync_copy(setup.served, client)
    same(d1, setup)


def test_a_large_change_is_refused_with_nothing_written(filled, monkeypatch) -> None:
    setup, d1 = filled
    next_day(setup)
    client, before = d1.client(), held(d1.db)
    monkeypatch.setattr(job, "D1_MAX_FILES", 3)
    for first in (False, True):  # --d1-load lifts no ceiling on a finished copy
        with pytest.raises(job.Refused, match="4 texts would change.*--allow-large"):
            job.sync_copy(setup.served, client, first=first)
    monkeypatch.setattr(job, "D1_MAX_FILES", 300)
    monkeypatch.setattr(job, "D1_MAX_ROWS", 10)
    with pytest.raises(job.Refused, match="rows would be written"):
        job.sync_copy(setup.served, client)
    assert client.written == 0 and held(d1.db) == before and d1.searchable()
    job.sync_copy(setup.served, client, large=True)
    same(d1, setup)


def test_a_run_that_writes_more_than_it_planned_is_stopped(filled, monkeypatch) -> None:
    setup, d1 = filled
    next_day(setup)
    monkeypatch.setattr(job, "D1_STATEMENTS", 1)
    client = d1.client()
    real = client.post

    def costly(body):
        answer = real(body)
        for result in answer["result"]:
            result["meta"]["rows_written"] *= 100_000
        return answer

    client.post = costly
    with pytest.raises(job.Refused, match="stopped"):
        job.sync_copy(setup.served, client)
    assert not d1.searchable()
    d1.load(setup)
    same(d1, setup)


def test_a_text_too_large_for_d1_is_refused_before_anything_is_written(filled, monkeypatch) -> None:
    setup, d1 = filled
    next_day(setup)
    monkeypatch.setattr(job.loader, "VALUE_BYTES", 18)
    client = d1.client()
    with pytest.raises(job.Refused, match="too large for D1"):
        job.sync_copy(setup.served, client)
    assert client.written == 0


def test_long_texts_go_up_in_batches_by_size(filled, monkeypatch) -> None:
    setup, _ = filled
    monkeypatch.setattr(job.loader, "BATCH_BYTES", 2_000)
    fake = FakeD1()
    fake.load(setup, first=True)
    sizes = [sum(len(s["params"][2]) for s in batch if s["sql"] == job.PUT_FILE) for batch in fake.requests]
    assert max(sizes) <= 2_000 and sum(size > 0 for size in sizes) >= 4
    same(fake, setup)


@pytest.mark.parametrize("damage, said", [
    (["DELETE FROM attachments WHERE opportunity_id = 5"], "1 opportunities' attachments missing"),
    (["UPDATE attachments SET description = 'x' WHERE opportunity_id = 5"], "1 opportunities' attachments different"),
    (["INSERT INTO attachments (opportunity_id, position, attachment_id, source, name, status) VALUES (77, 0, '1', 'grants_gov', 'n', 'skipped')"], "1 opportunities' attachments extra"),
    (["INSERT INTO files VALUES ('zz', 1, 'z')"], "1 texts extra"),
    (["UPDATE files SET text = text || 'x' WHERE rowid = 1"], "1 texts different"),
    (["UPDATE files SET chars = 1 WHERE rowid = 1"], "1 texts different"),
    (["UPDATE attachments SET file_id = NULL", "DELETE FROM files WHERE rowid = 1"], "1 texts missing"),
    (["UPDATE file_sync SET hash = 'x' WHERE file_id = (SELECT min(file_id) FROM files)"], "1 texts by hash different"),
    (["INSERT INTO files_fts (files_fts, rowid, text) SELECT 'delete', rowid, text FROM files WHERE rowid = 1"], "7 texts in the search index, the served file 8"),
    (["INSERT INTO files_fts (files_fts, rowid, text) SELECT 'delete', rowid, text FROM files WHERE rowid = 1",
      "INSERT INTO files_fts (rowid, text) VALUES (1, 'other words')"], "a search for applicants finds 7 texts, in the served file 8"),
    (["INSERT INTO files_fts (files_fts, rowid, text) SELECT 'delete', rowid, text FROM files WHERE rowid = 1",
      "INSERT INTO files_fts (rowid, text) SELECT rowid, text || ' applicants' FROM files WHERE rowid = 1"], "a search for applicants ranks its texts otherwise"),
    (["UPDATE meta SET value = '2026-12-28T11:00:00Z' WHERE key = 'last_run_at'"], "meta: 1 rows differ"),
    (["DELETE FROM meta WHERE key = 'last_run_at'"], "meta: 1 rows differ"),
    (["DELETE FROM meta"], "no finished load"),
    (["ALTER TABLE attachments ADD COLUMN later TEXT"], "laid out by another release"),
    (["DROP TABLE attachments", "DROP TABLE files_fts", "DROP TABLE files", "DROP TABLE meta", "DROP TABLE file_sync", "DROP TABLE opportunity_sync"], "no finished load"),
])
def test_the_check_finds_each_kind_of_difference_and_writes_nothing(filled, capsys, damage, said) -> None:
    setup, d1 = filled
    client = d1.client()
    assert setup.check(client) == 0
    assert "D1 matches: read 2026-12-29T11:00:00Z, 8 texts, 9 attachments of 8 opportunities" in capsys.readouterr().out
    for statement in damage:
        d1.db.execute(statement)
    assert setup.check(client) == 1
    assert "DIFFERS: D1: " in (out := capsys.readouterr().out) and said in out and "D1 matches" not in out
    assert client.written == 0
    assert setup.check() == 0  # the other copies are as they were


def test_the_check_fails_when_d1_does_not_answer(filled, capsys) -> None:
    setup, d1 = filled
    d1.fail_at = len(d1.requests) + 1
    assert setup.check(d1.client()) == 1 and "DIFFERS: D1: no answer" in capsys.readouterr().out


def test_another_releases_layout_or_a_wrong_copy_is_filled_again_only_when_asked(filled) -> None:
    setup, d1 = filled
    d1.db.execute("ALTER TABLE attachments ADD COLUMN later TEXT")
    client = d1.client()
    with pytest.raises(job.Refused, match="another release.*--d1-load"):
        job.sync_copy(setup.served, client)
    assert client.written == 0
    d1.load(setup, first=True)
    same(d1, setup)
    d1.db.execute("UPDATE files SET text = 'wrong' WHERE rowid = 2")  # its hash says it is right
    with pytest.raises(job.loader.D1Error, match="1 texts different"):
        d1.load(setup)
    d1.load(setup, first=True, again=True)
    same(d1, setup)


def main(setup, monkeypatch, d1: FakeD1, *options: str) -> int:
    """The script as its units run it, with Grants.gov, the bucket and D1 made up."""
    client, now, sync, check, cloud = httpx.Client, lambda: setup.now, job.sync, job.check, d1.client()
    monkeypatch.setattr(job.httpx, "Client", lambda **how: client(transport=httpx.MockTransport(setup.site), **how))
    monkeypatch.setattr(job, "Web", functools.partial(job.Web, sleep=setup.slept.append, clock=lambda: 0.0, now=now))
    monkeypatch.setattr(job, "sync", lambda *args: sync(*args, now))
    monkeypatch.setattr(job, "check", lambda *args, **how: check(*args, now, **how))
    monkeypatch.setattr(job.loader, "D1", lambda database: cloud if database == job.D1_ID else None)
    monkeypatch.setattr(job.signal, "signal", lambda *_: None)
    setup.site.asked.clear()
    try:
        return job.main(["--db", str(setup.db), "--r2-dir", str(setup.r2), *options])
    finally:
        monkeypatch.undo()


def test_d1_failing_leaves_the_file_and_the_bundles_and_the_next_run_catches_up(filled, monkeypatch, capsys) -> None:
    setup, d1 = filled
    status = setup.folder / "d1-status.json"
    assert main(setup, monkeypatch, d1, "--d1") == 0  # nothing to list: D1 is compared all the same
    assert json.loads(status.read_text())["last_run_at"] == "2026-12-29T11:00:00Z"
    setup.next_day()
    setup.grant(9)
    setup.site.add(9, 9, "9.txt", b"A new hatchery text")
    d1.fail_at = len(d1.requests) + 1
    assert main(setup, monkeypatch, d1, "--d1") == job.EXIT_D1
    assert "D1 FAILED, the live database is not affected: D1Error: no answer" in capsys.readouterr().out
    assert setup.status()["ok"] and setup.rows(9) and setup.bundle(9)["attachments"][0]["text"] == "A new hatchery text"
    assert json.loads((setup.r2 / "_status.json").read_text())["last_run_at"] == "2026-12-30T11:00:00Z"
    note = json.loads(status.read_text())
    assert (note["ok"], note["last_run_at"]) == (False, "2026-12-29T11:00:00Z") and "no answer" in note["why"]
    assert setup.check() == 0
    d1.fail_at = None
    setup.now += dt.timedelta(hours=6)
    assert main(setup, monkeypatch, d1, "--d1") == 0 and not setup.site.asked  # the second run of the day lists nothing and brings D1 up to date
    assert json.loads(status.read_text())["last_run_at"] == "2026-12-30T11:00:00Z"
    same(d1, setup)
    assert main(setup, monkeypatch, d1, "--check", "--d1") == 0


def test_a_run_that_fails_says_so_and_still_brings_d1_to_the_file_that_is_served(filled, monkeypatch) -> None:
    setup, d1 = filled
    setup.next_day()
    setup.grant(1, last_updated="2026-12-30")
    setup.site.broken["fetchOpportunity"] = 429
    d1.db.execute("DELETE FROM meta WHERE key = 'last_run_at'")
    assert main(setup, monkeypatch, d1, "--d1") == job.EXIT_UNHEALTHY
    assert d1.searchable()
    same(d1, setup)


def test_without_the_option_or_the_credentials(filled, monkeypatch, capsys) -> None:
    setup, d1 = filled
    asked = len(d1.requests)
    assert main(setup, monkeypatch, d1) == 0 and main(setup, monkeypatch, d1, "--dry-run", "--d1") == 0
    assert len(d1.requests) == asked and not (setup.folder / "d1-status.json").exists()
    monkeypatch.delenv("CLOUDFLARE_D1_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    assert job.d1_step(setup.served, setup.folder, lambda: job.loader.D1(job.D1_ID)) == job.EXIT_D1
    assert "CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_D1_TOKEN are not set" in capsys.readouterr().out


def test_the_first_load_by_itself_lists_nothing(filled, monkeypatch) -> None:
    setup, _ = filled
    fake = FakeD1()
    assert main(setup, monkeypatch, fake, "--d1") == job.EXIT_D1 and not fake.searchable()
    assert main(setup, monkeypatch, fake, "--d1-load") == 0 and not setup.site.asked
    same(fake, setup)
    assert json.loads((setup.folder / "d1-status.json").read_text())["ok"]


# --- On the server ----------------------------------------------------------------


def test_the_units_and_the_updater_agree_on_the_paths() -> None:
    origin = ROOT / "deploy" / "origin"
    unit = (origin / "grants-gov-attachments-sync.service").read_text()
    assert "/opt/mcp-origin/sync/grants-gov-attachments-sync.py --db /var/lib/grants-gov-copy/db/grants-gov.sqlite --credentials %d/cloudflare --d1\n" in unit
    check = (origin / "grants-gov-attachments-copy-check.service").read_text()
    assert "/opt/mcp-origin/sync/grants-gov-attachments-sync.py --check --db /var/lib/grants-gov-copy/db/grants-gov.sqlite --credentials %d/cloudflare --d1\n" in check
    for one in (unit, check):  # it opens other people's files: only its own folders, and Cloudflare's credentials
        for line in ("ProtectSystem=strict", "ProtectHome=true", "NoNewPrivileges=true", "CapabilityBoundingSet=", "OnFailure=origin-copy-check.service",
                     "TemporaryFileSystem=/var/lib:ro /mnt:ro /srv:ro /opt:ro", "LoadCredential=cloudflare:/var/lib/sam-attachments/.env",
                     "EnvironmentFile=-/etc/sam-history/d1.env"):
            assert f"\n{line}\n" in one
        assert "--credentials %d/cloudflare" in one and "-/run/docker.sock" in one and "ReadWritePaths" not in one
    assert "\nBindPaths=/var/lib/grants-gov-copy/attachments /var/lib/grants-gov-copy/db\n" in unit and "\nBindPaths=" not in check
    assert "OnCalendar=*-*-* 12:30:00 UTC" in (origin / "grants-gov-attachments-copy-check.timer").read_text()
    assert "User=origin" in unit and "OnFailure=origin-copy-check.service" in unit
    assert re.search(r"^After=.*grants-gov-sync\.service", unit, re.M)
    updater = (origin / "update.sh").read_text()
    for pair in ("deploy/origin/grants-gov-attachments/sync.py:grants-gov-attachments-sync.py", "deploy/origin/attachment_reader.py:attachment_reader.py",
                 "deploy/origin/sam-attachments/sync.py:sam-attachments-sync.py", "scripts/load_grants_gov.py:load_grants_gov.py"):
        assert f'"{pair}"' in updater
    assert f"/var/lib/grants-gov-copy/db/{job.SERVED_NAME}" in (origin / "ram-pin.py").read_text()
    starts = re.findall(r"OnCalendar=\*-\*-\* (\d\d:\d\d)", (origin / "grants-gov-attachments-sync.timer").read_text())
    loads = re.findall(r"OnCalendar=\*-\*-\* (\d\d:\d\d)", (origin / "grants-gov-sync.timer").read_text())
    assert starts == ["11:00", "17:00"] and loads == ["10:30", "16:30"]


def test_the_scripts_are_found_side_by_side_as_the_server_has_them(tmp_path) -> None:
    for source, name in (("deploy/origin/grants-gov-attachments/sync.py", "grants-gov-attachments-sync.py"),
                         ("deploy/origin/attachment_reader.py", "attachment_reader.py"),
                         ("deploy/origin/sam-attachments/sync.py", "sam-attachments-sync.py"), ("scripts/load_grants_gov.py", "load_grants_gov.py")):
        shutil.copy(ROOT / source, tmp_path / name)
    found = importlib.util.spec_from_file_location("installed", tmp_path / "grants-gov-attachments-sync.py")
    module = importlib.util.module_from_spec(found)
    found.loader.exec_module(module)
    assert {Path(one.__file__).parent for one in (module.attachment_reader, module.sam, module.loader)} == {tmp_path}


def test_originals_are_kept_with_their_text(setup, monkeypatch, tmp_path) -> None:
    folder = tmp_path / "originals"
    folder.mkdir()
    monkeypatch.setattr(job.sam, "ORIGINALS_DIR", str(folder))
    monkeypatch.setattr(job.sam, "ORIGINALS_CAP_BYTES", 10**9)
    monkeypatch.setattr(job.sam, "_root_device", lambda: -1)
    monkeypatch.setattr(job.sam, "ORIGINALS_MIN_FREE", 0.0)
    for number in (1, 2):
        setup.grant(number)
    setup.site.add(1, 11, "a.pdf", pdf(WORDS))
    setup.site.add(1, 12, "b.zip", zipped(x__txt=WORDS.encode()))
    setup.site.add(1, 13, "logo.dat", b"\x00" * 50)  # no text: not kept
    setup.site.add(2, 21, "a.pdf", setup.site.files[11][0])
    assert setup.run() == 0
    assert sorted(p.name for p in folder.iterdir()) == sorted(row[0] for row in setup.state("SELECT file_id FROM files"))
    assert {p.read_bytes() for p in folder.iterdir()} == {setup.site.files[11][0], setup.site.files[12][0]}
    size = sum(p.stat().st_size for p in folder.iterdir())
    assert setup.status()["originals"] == {"kept": 2, "bytes": size, "cap_bytes": 10**9, "keeping": True}
    # Gone from Grants.gov: the original goes with the text, a week after it was kept at the earliest.
    setup.site.folders[1]["Full Announcement"].remove(12)
    for p in folder.iterdir():
        job.os.utime(p, (0, 0))
    setup.next_day()
    setup.grant(1, last_updated="2026-12-30")
    assert setup.run() == 0
    assert [p.read_bytes() for p in folder.iterdir()] == [setup.site.files[11][0]] and setup.status()["originals"]["kept"] == 1
    # Not to be written: the run is fine all the same.
    monkeypatch.setattr(job.sam, "ORIGINALS_DIR", str(tmp_path / "missing"))
    setup.site.add(2, 22, "c.pdf", pdf(WORDS * 2))
    setup.next_day()
    setup.grant(2, last_updated="2026-12-31")
    assert setup.run() == 0 and setup.status()["originals"]["keeping"] is False
