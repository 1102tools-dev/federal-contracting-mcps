#!/usr/bin/env python3
"""Fetch the text of Grants.gov attachments for the hosted Grants.gov server.

Runs after the daily load (grants-gov-attachments-sync.timer), never when someone asks a question. For every
open (posted) and forecasted opportunity in the server's copy of Grants.gov's daily file it lists the
attachments through Grants.gov's public API, reads the new or changed ones, and builds one SQLite file with
their text and a whole-word index. The file is built beside the live one and renamed into place, so readers
only ever see a complete one. Then each opportunity's bundle goes to R2, the second copy.

    sync.py --db DIR/grants-gov.sqlite     one run
    ... --dry-run          say what would be listed and removed; no requests, nothing written
    ... --check            compare the served file and R2 with what this job holds, and open a few bundles; exit 1
                           when they differ (grants-gov-attachments-copy-check.timer, daily)
    ... --full             list every open and forecasted opportunity again (done by itself once a week)
    ... --limit N          list at most N opportunities, then publish what is held
    ... --ids 1,2,3        list only these
    ... --create-bucket    make the R2 bucket if it is not there, and check it can be read
    ... --r2-dir DIR       write the bundles to this folder instead of R2
    ... --allow-large      one run without the guards against losing much at once

What is listed: opportunities that are new, whose last-updated date in the daily file moved, that were last
listed on the very day they were updated (a file can be added after the listing), that have a file to try
again, or that have no row although their link is one to follow. Of what is listed, only attachments with a new
id, size, date or update time are downloaded. A download is held in memory while it is read; one whose text is held
is also kept as it came, when the unit names a folder for that (sam.Originals), and goes when its text goes. The
same bytes in several opportunities are stored once.

Read again although nothing changed: files and pages an older reader read (READERS), and everything listed before
LABELS. The first run after such a change does it, at the usual pace, and one that is stopped goes on from there.

One bad file, page or opportunity is set aside, not the run: it is logged, kept in status.json ("failing") and
tried again next time; copy-health.py reports it once it has failed several runs in a row.

Text goes when its attachment goes, and everything of an opportunity goes when Grants.gov archives it or it
leaves the daily file. A closed one keeps its text until then, and is not asked about again.

Pointers: NIH's small redirect files are followed to the NIH Guide page. An opportunity without files is
followed to the NIH Guide page it links to, or, for the National Science Foundation's, to the nsf.gov page. Both sites' robots.txt is respected. A page that
cannot be read stays a pointer with its link. No other link is followed.

At most one request a second. MAX_429 answers of 429 in a row from Grants.gov, or MAX_FAILURES failures in a
row, stop the run; from another site they end only what is asked of that site. A stopped run changes nothing
that is served, and the next one goes on from where it stopped. No requests during the daily load (QUIET).

Text extraction, OCR and their limits are the SAM.gov attachments job's, imported from it. PDF text without what is struck out, Word
and Excel files, and Grants.gov's own forms are read here ("Readers"). The index's tokenizer comes from the Grants.gov loader. State, in <copy>/attachments/: state.sqlite, status.json (read by
copy-health.py), sync.lock. Exit 0: fine; 3: status.json says ok:false; 1: --check found differences.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import gzip
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx

HERE = Path(__file__).resolve().parent


def _beside(name: str, *places: Path):
    """A script this one shares code with: beside it on the server, elsewhere in the repo."""
    path = next((p for p in places if p.is_file()), None)
    if path is None:
        raise SystemExit(f"{name}: not found in {', '.join(str(p) for p in places)}")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sam = _beside("sam_attachments_sync", HERE / "sam-attachments-sync.py", HERE.parent / "sam-attachments" / "sync.py")
loader = _beside("load_grants_gov", HERE / "load_grants_gov.py", HERE.parents[min(2, len(HERE.parents) - 1)] / "scripts" / "load_grants_gov.py")
log, Refused = loader.log, loader.Refused

USER_AGENT = "grants-gov-attachments-loader/1.0"
LISTING_URL = "https://api.grants.gov/v1/api/fetchOpportunity"
DOWNLOAD_URL = "https://apply07.grants.gov/grantsws/rest/opportunity/att/download/{}"
SERVED_NAME = "grants-gov-attachments.sqlite"
BUCKET = "1102tools-grants-gov-attachments"
R2_API = "https://api.cloudflare.com/client/v4/accounts/{}/r2/buckets"
# The file the SAM.gov attachments job keeps its Cloudflare token in; only these two values are read from it.
CREDENTIALS = Path("/var/lib/sam-attachments/.env")
CREDENTIAL_KEYS = ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_API_TOKEN")

REQUEST_SECONDS = 1.0
UPLOAD_SECONDS = 0.3  # Cloudflare's API allows 1,200 requests in five minutes
MAX_429 = 3
MAX_FAILURES = 8
TRIES = 3
FULL_DAYS = 6.5  # with one run a day, every seventh
RETRY_HOURS = 4  # times the attempts so far
MAX_ATTEMPTS = 6
PAGE_FRESH_HOURS = 12  # a followed page read this recently is not read again (a stopped run going on)
MAX_LISTINGS_FAILED = 0.05
MIN_GUARD = 25
MAX_REMOVED = 0.20  # of the opportunities held, in one run
MAX_TEXT_LOST = 0.10  # of the opportunities with text, in one run
QUIET = (dt.time(10, 20), dt.time(10, 50))  # UTC; the daily load starts at 10:30
EXIT_UNHEALTHY = 3
EASTERN = ZoneInfo("America/New_York")
# How each kind of file is read, by extension; the others are at 1. A raised number has every file of that kind
# read again once, by the next runs, although nothing about it changed at Grants.gov.
READERS = {".pdf": 3, ".docx": 3, ".doc": 3, ".xlsx": 3, ".xlsm": 3, ".xls": 3, ".zip": 3, "": 3,
           ".htm": 2, ".html": 2, ".xhtml": 2}
PAGE_READER = 3  # the followed NIH and NSF pages
LABELS = 3  # what is kept of a listing besides the files; raised, every opportunity with files is listed again once

# Only add columns, and let the data side go first: the tools read a file of the version before, too.
SCHEMA_VERSION = "3"
TOKENIZER = re.search(r"tokenize\s*=\s*'([^']*)'", loader.SCHEMA)[1]
ATTACHMENTS_TABLE = """
CREATE TABLE attachments (
  opportunity_id  INTEGER NOT NULL,
  position        INTEGER NOT NULL,
  attachment_id   TEXT NOT NULL,
  source          TEXT NOT NULL,
  folder          TEXT,
  name            TEXT NOT NULL,
  description     TEXT,
  mime            TEXT,
  size_bytes      INTEGER,
  created         TEXT,
  url             TEXT,
  status          TEXT NOT NULL,
  reason          TEXT,
  file_id         TEXT REFERENCES files(file_id),
  chars           INTEGER,
  folder_name       TEXT,     -- Grants.gov's own name for the folder
  created_at        TEXT,     -- created, to the second, UTC
  amendment         INTEGER,  -- the number the description, file name or folder gives
  marked_up         INTEGER NOT NULL DEFAULT 0,  -- 1: named a redline or track changes copy
  announcement_rank INTEGER,  -- 1: the newest posted version of the announcement; NULL: not one, or not certain
  page_state        TEXT,     -- followed pages: expired, archived or replaced, as the page says
  page_state_note   TEXT,
  replaced_by       TEXT,
  replaced_by_url   TEXT,
  updated           TEXT,     -- the day it was last replaced or edited at Grants.gov, when later than created
  updated_at        TEXT,     -- the same, to the second, UTC, whenever Grants.gov gives it
  ocr_pages         INTEGER,  -- pages read from an image; NULL: no text, or a followed page
  PRIMARY KEY (opportunity_id, position)
);"""
SERVED_SCHEMA = f"""
CREATE TABLE files (
  file_id   TEXT PRIMARY KEY,
  chars     INTEGER NOT NULL,
  text      TEXT NOT NULL
);
{ATTACHMENTS_TABLE}
CREATE INDEX attachments_file ON attachments(file_id);
CREATE VIRTUAL TABLE files_fts USING fts5(text, content='files', content_rowid='rowid', tokenize='{TOKENIZER}');
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
COLUMNS = ("opportunity_id", "position", "attachment_id", "source", "folder", "name", "description", "mime",
           "size_bytes", "created", "url", "status", "reason", "file_id", "chars")
LABEL_COLUMNS = {"folder_name": "TEXT", "created_at": "TEXT", "amendment": "INTEGER", "marked_up": "INTEGER NOT NULL DEFAULT 0",
                 "announcement_rank": "INTEGER", "page_state": "TEXT", "page_state_note": "TEXT", "replaced_by": "TEXT",
                 "replaced_by_url": "TEXT", "updated": "TEXT", "updated_at": "TEXT", "ocr_pages": "INTEGER"}
COLUMNS += tuple(LABEL_COLUMNS)
# What this job keeps besides: the link a pointer names, whether to try again, and which extractor read it when.
PRIVATE = ("link", "pending", "version", "read_at")
OUTCOME = ("status", "reason", "file_id", "chars", "ocr_pages", "url", *PRIVATE)  # what reading a file fills in
STATE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS files (file_id TEXT PRIMARY KEY, chars INTEGER NOT NULL, text_gz BLOB NOT NULL,
  reader INTEGER NOT NULL DEFAULT 1);
{ATTACHMENTS_TABLE.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS").replace(
    "  PRIMARY KEY", "  link TEXT, pending INTEGER NOT NULL DEFAULT 0, version TEXT, read_at TEXT," + chr(10) + "  PRIMARY KEY")}
CREATE TABLE IF NOT EXISTS opportunities (
  id INTEGER PRIMARY KEY, last_updated TEXT, link TEXT, listed_at TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, next_try_at TEXT, labels INTEGER NOT NULL DEFAULT 1, emptied_at TEXT);
CREATE TABLE IF NOT EXISTS failures (
  opportunity_id INTEGER PRIMARY KEY, runs INTEGER NOT NULL, killed INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL,
  first_at TEXT NOT NULL, last_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bundles (opportunity_id INTEGER PRIMARY KEY, hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

FOLDERS = ("Full Announcement", "Revised Full Announcement", "Other Supporting Documents")
IMAGES = {".tif", ".tiff", ".bmp", ".jpg", ".jpeg", ".png", ".gif", ".webp"}
MEDIA = {".mp4", ".mov", ".avi", ".mp3", ".wav"}
HTML = {".htm", ".html", ".xhtml"}
SITES = {"nih_guide": ({"grants.nih.gov"}, re.compile(r"/grants/guide/.+", re.I)),
         # A retired program's link ends on a general page; those have fewer path parts.
         "nsf": ({"www.nsf.gov", "nsf.gov"}, re.compile(r"/[^/]+/[^/]+/[^/]+"))}
MIN_PAGE_CHARS = 500
SAMPLE = 5  # bundles --check opens
MAX_WORKBOOK_CHARS = 2_000_000  # of one Excel file; what is left out after that is counted in the text
MAX_KILLED = 2  # an opportunity that was being read when this many runs died is left out until it changes
EMPTIED_HOURS = 3  # files that are suddenly all gone are believed when they still are this much later


class Stop(Exception):
    """Grants.gov is refusing or failing requests: end the run."""


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(when: dt.datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value: str) -> dt.datetime:
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


# --- Requests ---------------------------------------------------------------------


class Robots:
    """robots.txt as RFC 9309 reads it: the longest matching rule wins, and Allow wins a tie."""

    def __init__(self, text: str, agent: str = USER_AGENT):
        name = agent.split("/")[0].lower()
        groups: dict[str, list[tuple[bool, str]]] = {}
        agents: list[str] = []
        in_rules = False
        for raw in text.splitlines():
            key, sep, value = raw.split("#", 1)[0].partition(":")
            key, value = key.strip().lower(), value.strip()
            if not sep:
                continue
            if key == "user-agent":
                if in_rules:
                    agents, in_rules = [], False
                agents.append(value.lower())
                groups.setdefault(value.lower(), [])
            elif key in ("allow", "disallow"):
                in_rules = True
                if value:
                    for agent_name in agents:
                        groups[agent_name].append((key == "allow", value))
        self.rules = groups.get(name, groups.get("*", []))

    def allows(self, url: str) -> bool:
        parts = urlsplit(url)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        best = (-1, True)
        for allow, rule in self.rules:
            end = rule.endswith("$")
            pattern = ".*".join(re.escape(piece) for piece in rule.removesuffix("$").split("*")) + ("$" if end else "")
            if re.match(pattern, path):
                best = max(best, (len(rule), allow))
        return best[1]


class Web:
    """Every request to a site goes through here: paced, counted, and stopped when a site objects."""

    def __init__(self, client: httpx.Client, *, sleep=time.sleep, clock=time.monotonic, now=now_utc):
        self.client, self.sleep, self.clock, self.now = client, sleep, clock, now
        self.last = -1e9
        self.refused: Counter = Counter()  # 429s in a row, by site
        self.failed: Counter = Counter()  # failures in a row, by site
        self.closed: set[str] = set()  # sites not asked again in this run
        self.robots: dict[str, Robots | None] = {}
        self.stats: Counter = Counter()

    def pause_for_daily_load(self) -> None:
        now = self.now()
        if QUIET[0] <= now.time() < QUIET[1]:
            until = now.replace(hour=QUIET[1].hour, minute=QUIET[1].minute, second=0, microsecond=0)
            log(f"waiting for the daily load until {until:%H:%M} UTC")
            self.sleep((until - now).total_seconds())

    def _trouble(self, site: str, kind: Counter, most: int, why: str) -> None:
        kind[site] += 1
        if kind[site] >= most:
            if site.endswith("grants.gov"):
                raise Stop(f"{site}: {why}, {kind[site]} times in a row")
            log(f"{site}: {why}, {kind[site]} times in a row; not asked again in this run")
            self.closed.add(site)

    def request(self, method: str, url: str, *, body: dict | None = None) -> tuple[int, httpx.Headers, bytes] | None:
        """(status, headers, bytes), or None when the site did not answer properly. Redirects are not followed."""
        site = urlsplit(url).netloc
        for attempt in range(TRIES):
            if site in self.closed:
                return None
            self.pause_for_daily_load()
            if (wait := self.last + REQUEST_SECONDS - self.clock()) > 0:
                self.sleep(wait)
            self.last = self.clock()
            self.stats["requests"] += 1
            delay = 10.0 * 2 ** attempt
            try:
                with self.client.stream(method, url, json=body) as response:
                    if response.status_code != 429 and response.status_code < 500:
                        data = bytearray()
                        for chunk in response.iter_bytes(1 << 20):
                            data += chunk
                            if len(data) > sam.MAX_FILE_BYTES:
                                break  # over the limit by one chunk: the caller sees it is too large
                        self.refused[site] = self.failed[site] = 0
                        return response.status_code, response.headers, bytes(data)
                    status, after = response.status_code, response.headers.get("retry-after", "")
            except (httpx.HTTPError, OSError) as error:
                self.stats["request_failures"] += 1
                self._trouble(site, self.failed, MAX_FAILURES, type(error).__name__)
            else:
                self.stats[f"http_{status}"] += 1
                if status == 429:
                    delay = max(delay * 2, min(float(after), 300.0) if after.isdigit() else 0.0)
                    self._trouble(site, self.refused, MAX_429, "HTTP 429")
                else:
                    self._trouble(site, self.failed, MAX_FAILURES, f"HTTP {status}")
            if attempt < TRIES - 1 and site not in self.closed:
                self.sleep(delay)
        return None

    def allowed(self, url: str) -> bool | None:
        """Whether the site's robots.txt lets this job read url; None when that cannot be told now."""
        site = urlsplit(url).netloc
        if self.robots.get(site) is None:
            answer = self.request("GET", f"https://{site}/robots.txt")
            for _ in range(3):
                if answer is None or answer[0] not in (301, 302, 303, 307, 308):
                    break
                answer = self.request("GET", urljoin(f"https://{site}/robots.txt", answer[1].get("location", "")))
            if answer is None or 300 <= answer[0] < 400:
                return None
            self.robots[site] = Robots(answer[2].decode("utf-8", "replace") if answer[0] == 200 else "")
        return self.robots[site].allows(url)


# --- Readers ----------------------------------------------------------------------
#
# How PDF, Word and Excel files are read here where that differs from the SAM.gov job. They are put into this
# script's own copy of its module (see the end of this part); the SAM.gov job itself is as it was.

STRUCK_PAGE = "[Struck-out wording on this page was left out of this text.]"
STRUCK_FILE = "[This file is a marked-up copy. Struck-out (deleted) wording was left out of this text. If a clean copy is posted too, prefer that one.]"
OCR_PAGE = "[This page was read from an image. Check figures against the original file.]"
EQUATION = "[An equation here was not read.]"
HIDDEN_SHEET = "[This sheet is hidden in the file.]"
FORM_MESSAGE = re.compile(r"requires\s+Adobe\s+Reader\s+\d", re.I)


def _strike_lines(page) -> list[tuple[float, float, float]]:
    """(left, right, height) of the thin level lines drawn on a page, and of its strikeout comments."""
    lines = []
    for drawing in page.get_cdrawings():
        for item in drawing["items"]:
            if item[0] == "l":
                (x0, y0), (x1, y1) = item[1], item[2]
            elif item[0] == "re":
                x0, y0, x1, y1 = item[1]
            else:
                continue
            if abs(y1 - y0) < 2 and abs(x1 - x0) > 1:
                lines.append((min(x0, x1), max(x0, x1), (y0 + y1) / 2))
    for note in page.annots() or []:
        if note.type[1] == "StrikeOut":
            points = note.vertices or []
            for i in range(0, len(points) - 3, 4):
                xs, ys = zip(*points[i:i + 4])
                lines.append((min(xs), max(xs), min(ys) + (max(ys) - min(ys)) * 0.6))
    return lines


def _struck(line: dict, strikes: list[tuple[float, float, float]]) -> set[int]:
    """Which characters of a line of text are struck out. Not taken for that: underlines and table rules (at
    another height, or running on past the wording), boxes and highlights (two lines, one over the other), and
    a stray mark on a letter or two within a word. A line that ends exactly where the letters do is no stray one."""
    chars = [(char, span["size"]) for span in line["spans"] for char in span["chars"]]
    found: set[int] = set()
    exact: set[tuple[int, int]] = set()
    if abs(line["dir"][0]) < 0.99:
        return found
    hits: dict[tuple, list[int]] = {}
    for left, right, height in strikes:
        for i, (char, size) in enumerate(chars):
            x0, _, x1, _ = char["bbox"]
            base = char["origin"][1]
            if x1 > x0 and 0.12 * size < base - height < 0.5 * size and min(x1, right) - max(x0, left) >= 0.5 * (x1 - x0):
                hits.setdefault((left, right, height), []).append(i)
    for (left, right, height), which in hits.items():
        first, last = chars[which[0]], chars[which[-1]]
        room = 0.8 * first[1]
        if left < first[0]["bbox"][0] - room or right > last[0]["bbox"][2] + room:
            continue
        if any(abs(a - left) < 1 and abs(b - right) < 1 and abs(c - height) > 0.1 * first[1] for a, b, c in hits):
            continue
        found.update(which)
        if max(abs(left - first[0]["bbox"][0]), abs(right - last[0]["bbox"][2])) < 0.03 * first[1]:
            exact.add((which[0], which[-1]))
    text = "".join(char["c"] for char, _ in chars)
    for run in _runs(found):
        piece, before, after = text[run[0]:run[-1] + 1], text[:run[0]][-1:], text[run[-1] + 1:][:1]
        inside = len(piece) <= 3 and piece.isalpha() and piece[-1].islower() and (
            after.islower() or (piece.islower() and before.islower()))
        if (run[0], run[-1]) in exact and piece.isalpha() and (len(piece) > 1 or not after.isalpha()):
            continue
        if not any(char.isalnum() for char in piece) or (inside and before != piece[0].upper()):
            found.difference_update(run)
    return found


def _runs(numbers: set[int]) -> list[list[int]]:
    runs: list[list[int]] = []
    for number in sorted(numbers):
        if runs and runs[-1][-1] == number - 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    return runs


def page_text(page) -> str:
    """A PDF page's text without what is struck out on it, and with joined letters (fi, ff) as letters."""
    flags = sam_pdf.TEXTFLAGS_TEXT & ~sam_pdf.TEXT_PRESERVE_LIGATURES
    plain = page.get_text("text", flags=flags) or ""
    if not plain.strip() or sam.is_unreadable_text(plain) or not (strikes := _strike_lines(page)):
        return plain
    lines = [line for block in page.get_text("rawdict", flags=flags)["blocks"] for line in block.get("lines", [])]
    texts = ["".join(char["c"] for span in line["spans"] for char in span["chars"]) for line in lines]
    struck = [_runs(_struck(line, strikes)) for line in lines]
    if not any(struck):
        return plain
    added = _written_above(lines, texts, struck)
    out = []
    for number, text in enumerate(texts):
        if number in added.values():
            continue
        for at in range(len(struck[number]) - 1, -1, -1):
            start, end = struck[number][at][0], struck[number][at][-1] + 1
            gap = " " if any(char.isspace() for char in text[start:end]) else ""
            if (number, at) in added:
                new = texts[added[number, at]].strip()
                gap = f"{' ' if text[:start][-1:].isalnum() else ''}{new}{' ' if gap or text[end:][:1].isalnum() else ''}"
            text = text[:start] + gap + text[end:]
        out.append(text + "\n")
    return "".join(out) + STRUCK_PAGE


def _written_above(lines: list[dict], texts: list[str], struck: list[list[list[int]]]) -> dict[tuple[int, int], int]:
    """{(line, its struck run): the line that replaces it}. A reviewer's short note lies over the line it changes,
    right above what is struck out there, and comes last in the file; lines of ordinary text never overlap like that."""
    found: dict[tuple[int, int], int] = {}
    for number, line in enumerate(lines):
        text, (x0, y0, x1, y1) = texts[number].strip(), line["bbox"]
        if not text or len(text) > 20 or struck[number]:
            continue
        near = []
        for other, runs in enumerate(struck):
            top, bottom = lines[other]["bbox"][1], lines[other]["bbox"][3]
            if other == number or not runs or not top - (y1 - y0) < y0 < top or min(y1, bottom) - top < 0.3 * (bottom - top):
                continue
            chars = [char for span in lines[other]["spans"] for char in span["chars"]]
            for at, run in enumerate(runs):
                left, right = chars[run[0]]["bbox"][0], chars[run[-1]]["bbox"][2]
                room = bottom - top
                if left - room < (x0 + x1) / 2 < right + room:
                    near.append((other, at))
        if len(near) == 1 and near[0] not in found:
            found[near[0]] = number
    return found


class _Page:
    def __init__(self, page):
        self._page = page

    def __getattr__(self, name):
        return getattr(self._page, name)

    def get_text(self, *_args) -> str:
        return page_text(self._page)


class _Pdf:
    """A PDF as the SAM.gov job's reader uses it, with the pages' text from page_text."""

    def __init__(self, **source):
        self._doc = sam_pdf.open(**source)

    def __getattr__(self, name):
        return getattr(self._doc, name)

    def __len__(self) -> int:
        return len(self._doc)

    def __getitem__(self, number: int):
        return self._doc[number]

    def __iter__(self) -> Iterator[_Page]:
        return (_Page(page) for page in self._doc)


def word_text(data: bytes) -> str:
    """A Word file's text in the order of the document: tables, text boxes, diagrams and content controls where they
    stand, footnotes and endnotes after the paragraph they belong to. Deleted and struck-out wording is left out,
    inserted wording is in."""
    w, fallback = sam._W, sam._MC_FALLBACK
    document = sam.Document(io.BytesIO(data))
    notes = _word_notes(document)
    numbers = {"footnote": 0, "endnote": 0}
    left_out = {f"{w}del", f"{w}moveFrom", fallback}
    dropped = False

    def is_on(run, name: str) -> bool:
        mark = run.find(f"{w}rPr/{w}{name}")
        return mark is not None and mark.get(f"{w}val", "1") not in ("0", "false", "off")

    def paragraph(element) -> tuple[str, list]:
        """(its own words, the text boxes anchored in it)"""
        nonlocal dropped
        words, boxes, struck = [], [], []
        below: list[str] = []

        def walk(parent) -> None:
            nonlocal dropped
            for child in parent:
                if child.tag in left_out:
                    dropped = dropped or child.tag == f"{w}del" and any(e.text for e in child.iter(f"{w}delText"))
                elif child.tag == f"{w}txbxContent":
                    boxes.append(child)
                elif child.tag == f"{w}r" and (is_on(child, "strike") or is_on(child, "dstrike")):
                    struck.append((len(words), "".join(e.text or "" for e in child.iter(f"{w}t"))))
                    words.append("")
                elif child.tag == f"{w}t":
                    words.append(child.text or "")
                elif child.tag == f"{w}tab":
                    words.append("\t")
                elif child.tag in (f"{w}br", f"{w}cr"):
                    words.append("\n")
                elif child.tag == f"{w}noBreakHyphen":
                    words.append("-")
                elif child.tag in (f"{w}footnoteReference", f"{w}endnoteReference"):
                    kind = child.tag.removeprefix(w).removesuffix("Reference")
                    note = notes.pop((kind, child.get(f"{w}id")), None)
                    if note is not None and (lines := blocks(note)):
                        numbers[kind] += 1
                        words.append(f"[{kind} {numbers[kind]}]")
                        below.append(f"[{kind.capitalize()} {numbers[kind]}: {chr(10).join(lines)}]")
                elif child.tag == f"{MATH}oMath":
                    words.append(equation(child).strip() or EQUATION)
                elif child.tag == f"{w}object" and re.match(r"Equation|MathType", _ole_program(child), re.I):
                    words.append(EQUATION)
                elif child.tag == f"{DIAGRAM}relIds":
                    below.extend(_diagram_text(document, child))
                elif child.tag not in (f"{w}pPr", f"{w}rPr"):
                    walk(child)

        walk(element)
        for at, text in struck:
            if re.fullmatch(r"[a-z]{1,3}", text) and re.match(r"[a-z]", "".join(words[at + 1:])):
                words[at] = text  # the first letters of a word that stands: a slip, not a deletion
                continue
            dropped = dropped or bool(text.strip())
            words[at] = " " if any(map(str.isspace, text)) else ""
        return "\n".join([line for line in ("".join(words).strip(), *below) if line]), boxes

    def blocks(parent) -> list[str]:
        lines = []
        for child in parent:
            if child.tag == f"{w}p":
                words, boxes = paragraph(child)
                if words:
                    lines.append(words)
                for box in boxes:
                    lines += blocks(box)
            elif child.tag == f"{w}tbl":
                lines += rows(child)
            elif child.tag not in left_out:
                lines += blocks(child)  # content controls, and wrappers of inserted blocks
        return lines

    def rows(table) -> list[str]:
        lines = []
        for row in _within(table, f"{w}tr", left_out):
            if row.find(f"{w}trPr/{w}del") is not None:
                continue
            cells = ["\n".join(blocks(cell)) for cell in _within(row, f"{w}tc", left_out)]
            if line := " | ".join(cell for cell in cells if cell):
                lines.append(line)
        return lines

    text = "\n".join(blocks(document.element.body))
    return f"{STRUCK_FILE}\n{text}" if dropped and text else text


MATH = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
DIAGRAM = "{http://schemas.openxmlformats.org/drawingml/2006/diagram}"
RELATION = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"


def _word_notes(document) -> dict[tuple[str, str], object]:
    """The footnotes and endnotes of a Word file, by kind and id."""
    notes = {}
    for relation in document.part.rels.values():
        kind = relation.reltype.rsplit("/", 1)[-1].removesuffix("s")
        if kind in ("footnote", "endnote") and not relation.is_external:
            for note in sam.ET.fromstring(relation.target_part.blob):
                if note.get(f"{sam._W}type", "normal") == "normal":
                    notes[kind, note.get(f"{sam._W}id")] = note
    return notes


def _diagram_text(document, ids) -> list[str]:
    """The wording of a diagram (SmartArt), which a Word file keeps in a part of its own."""
    part = document.part.related_parts.get(ids.get(f"{RELATION}dm"))
    if part is None:
        return []
    points = sam.ET.fromstring(part.blob).iter(f"{DIAGRAM}pt")
    return [line for point in points if point.get("type", "node") == "node"
            for line in sam._dml_paragraphs(sam.ET.tostring(point))]


def _ole_program(element) -> str:
    return next((value for child in element.iter() for key, value in child.attrib.items() if key == "ProgID"), "")


def equation(element) -> str:
    """An equation on one line: a/b, x^2, x_1, sqrt(x)."""
    def part(name: str) -> str:
        return "".join(equation(child) for child in element.findall(f"{MATH}{name}")).strip()

    def group(text: str) -> str:
        return text if re.fullmatch(r"[\w.]*", text) else f"({text})"

    kind = element.tag.removeprefix(MATH) if isinstance(element.tag, str) else ""
    if kind == "t":
        return element.text or ""
    if kind == "f":
        return f"{group(part('num'))}/{group(part('den'))}"
    if kind in ("sSup", "sSub", "sSubSup"):
        return part("e") + "".join(f"{mark}{group(text)}" for mark, name in (("_", "sub"), ("^", "sup")) if (text := part(name)))
    if kind == "rad":
        return f"{'root' + group(part('deg')) if part('deg') else 'sqrt'}({part('e')})"
    if kind == "d":
        return f"({', '.join(equation(child).strip() for child in element.findall(f'{MATH}e'))})"
    if kind == "nary":
        mark = element.find(f"{MATH}naryPr/{MATH}chr")
        limits = "".join(f"{sign}{group(text)}" for sign, name in (("_", "sub"), ("^", "sup")) if (text := part(name)))
        return f"{mark.get(f'{MATH}val') if mark is not None else chr(0x222B)}{limits} {part('e')}"
    return "".join(equation(child) for child in element)


def _within(parent, tag: str, left_out: set[str]) -> Iterator:
    """The rows of a table or cells of a row, also those inside a content control."""
    for child in parent:
        if child.tag == tag:
            yield child
        elif child.tag not in left_out and child.tag != f"{sam._W}tbl":
            yield from _within(child, tag, left_out)


def workbook_text(sheets: Iterable[tuple[str, bool, Iterable[list[str]]]]) -> str:
    """Every (name, whether hidden, rows) of a workbook, up to MAX_WORKBOOK_CHARS; what is left out after that is
    counted. A blank cell keeps its place, so that a value stays under its heading; a column that is blank in the
    whole sheet, a blank row, and the blank end of a row are left out."""
    parts, size, unread = [], 0, []
    for name, hidden, rows in sheets:
        kept, more, used = [], 0, set()
        for cells in rows:
            filled = [i for i, cell in enumerate(cells) if cell]
            if not filled:
                continue
            length = sum(len(cells[i]) + 3 for i in filled)
            if size + length > MAX_WORKBOOK_CHARS:
                more += 1
                size = MAX_WORKBOOK_CHARS  # from here on nothing is added: a later short row would look like the next one
                continue
            size += length
            used.update(filled)
            kept.append(cells[:filled[-1] + 1])
        columns = sorted(used)
        blanks = sum(sum(1 for i in columns if i < len(cells) and not cells[i]) for cells in kept)
        if size + 2 * blanks > MAX_WORKBOOK_CHARS:  # so sparse that the blanks alone would fill the text
            lines = [" | ".join(cell for cell in cells if cell) for cells in kept]
            lines.insert(0, "[Blank cells of this sheet are left out, so a value may not stand under its heading.]")
        else:
            size += 2 * blanks
            lines = [re.sub(r" {2,}", " ", " | ".join(cells[i] for i in columns if i < len(cells))).strip() for cells in kept]
        if kept:
            parts.append(f"=== Sheet: {name} ===\n" + (f"{HIDDEN_SHEET}\n" if hidden else "") + "\n".join(lines))
        if more:
            unread.append(f"{more:,} row{'s' if more > 1 else ''} of the sheet {name}")
    if unread:
        parts.append(f"[This file is too long to be read whole. Left out: {'; '.join(unread)}. Open the original on Grants.gov.]")
    return "\n\n".join(parts)


def shown(value, code: str | None) -> str:
    """A cell's value as its number format shows it: percent, dates and times, thousands and currency. A number is
    never rounded to fewer than two decimals, so that nothing is hidden that the format hides."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, dt.datetime):
        timed = re.search(r"h|s", re.sub(r'\[[^\]]*\]|"[^"]*"', "", code or ""), re.I)
        return value.date().isoformat() if value.time() == dt.time(0) and not timed else value.isoformat(sep=" ", timespec="minutes" if not value.second else "seconds")
    if not isinstance(value, (int, float)):
        return str(value).strip()
    if isinstance(value, float) and (value != value or abs(value) == float("inf")):
        return str(value)
    first = re.sub(r'\\(.)|"([^"]*)"|_.|\*.', lambda found: found[1] or found[2] or "", re.sub(
        r"\[\$([^\]-]*)[^\]]*\]|\[[^\]]*\]", lambda found: found[1] or "", (code or "").split(";")[0])).strip()
    found = re.fullmatch(r"([$\u20ac\u00a3]?)\s*(#,##0|#,###|0|#)(?:\.([0#?]+))?\s*(%?)", first)
    if not found or not (found[1] or found[4] or "," in found[2] or found[3]):
        return str(int(value)) if float(value).is_integer() and abs(value) < 1e15 else f"{value:.15g}"
    currency, digits, decimals, percent = found[1], found[2], len(found[3] or ""), found[4]
    number = round(abs(value) * (100 if percent else 1), max(decimals, 2))
    text = f"{number:{',' if ',' in digits else ''}.{max(decimals, 2)}f}"
    while len(text.partition(".")[2]) > decimals and text[-1] in "0.":
        text = text[:-1]
    text = text.removesuffix(".")
    return f"{'-' if value < 0 and number else ''}{currency}{text}{percent}"


def xlsx_text(data: bytes) -> str:
    book = sam.openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        return workbook_text((sheet.title, sheet.sheet_state != "visible",
                              ([shown(cell.value, getattr(cell, "number_format", None)) for cell in row] for row in sheet.iter_rows()))
                             for sheet in book.worksheets)
    finally:
        book.close()


def xls_text(data: bytes) -> str:
    import xlrd
    try:
        book = xlrd.open_workbook(file_contents=data, on_demand=True, formatting_info=True)
    except Exception:  # noqa: BLE001 - formats some writers get wrong; the values can still be read
        book = xlrd.open_workbook(file_contents=data, on_demand=True)

    def cell_text(cell) -> str:
        code = book.format_map[book.xf_list[cell.xf_index].format_key].format_str if cell.xf_index is not None else None
        if cell.ctype == xlrd.XL_CELL_NUMBER:
            return shown(cell.value, code)
        if cell.ctype == xlrd.XL_CELL_DATE:
            try:
                return shown(xlrd.xldate_as_datetime(cell.value, book.datemode), code)
            except Exception:  # noqa: BLE001 - not a date after all
                return str(cell.value)
        return sam._xls_cell(cell, book.datemode, xlrd)

    try:
        return workbook_text((sheet.name, sheet.visibility != 0, ([cell_text(cell) for cell in sheet.row(i)] for i in range(sheet.nrows)))
                             for sheet in map(book.sheet_by_name, book.sheet_names()))
    finally:
        book.release_resources()


def form_text(doc) -> str:
    """The wording of a fillable (XFA) form, without the pictures some carry as one long run of letters."""
    return "\n".join(line for line in shared_form_text(doc).split("\n") if max(map(len, line.split()), default=0) <= 300)


def extract(data: bytes, filename: str) -> tuple[str, int, int, str]:
    """The SAM.gov job's reader, with this one's for Word and Excel. Runs in its forked child, on its clock."""
    kind = sam.real_ext(data, Path(filename).suffix.lower())
    reader = {".docx": word_text, ".xlsx": xlsx_text, ".xlsm": xlsx_text, ".xls": xls_text}.get(kind)
    if reader is None:
        return shared_extract(data, filename)
    try:
        text = reader(data)
    except ImportError:
        return "", 0, 0, f"legacy_office_skipped:{kind}"
    except Exception as error:
        return "", 0, 0, f"{kind[1:]}_error:{type(error).__name__}"
    return text, 0, 0, "ok" if text.strip() else sam.NO_TEXT_STATUS


# `sam` is this script's own instance of the module: nothing here reaches the SAM.gov job.
sam_pdf, shared_extract, shared_form_text = sam.pymupdf, sam._extract_text_inner, sam.xfa_form_text
sam.pymupdf = SimpleNamespace(open=_Pdf)
sam._extract_text_inner = extract
sam.xfa_form_text = form_text



def read_image(png: bytes, *more) -> str | None:
    """A page's text from OCR, which says so: digits are where it goes wrong."""
    text = shared_ocr(png, *more)
    return f"{OCR_PAGE}\n{text}" if text else text


def is_unreadable(text: str, codes_only: bool = False) -> bool:
    """The SAM.gov job's test, and one for a font that stands one letter for another: such a page is all letters,
    but they make no words. On ordinary pages, in any language in Latin letters, 80% and more of the longer words have a
    vowel and no run of five consonants."""
    if shared_unreadable(text, codes_only):
        return True
    words = [] if codes_only else [word.lower() for word in re.findall(r"[A-Za-z\u00c0-\u024f]{4,}", text)]
    good = sum(1 for word in words if not re.fullmatch(r"[bcdfghjklmnpqrstvwxz]+", word) and not re.search(r"[bcdfghjklmnpqrstvwxz]{5}", word))
    return len(words) >= 40 and good < 0.7 * len(words)


shared_ocr, shared_unreadable, shared_noise = sam.ocr_png_bytes, sam.is_unreadable_text, sam.ocr_text_is_noise
sam.ocr_png_bytes, sam.is_unreadable_text = read_image, is_unreadable
sam.ocr_text_is_noise = lambda text: shared_noise((text or "").removeprefix(OCR_PAGE))
# Grants.gov's own forms (SF-424 and the like) show another message than the ones the SAM.gov job knows.
sam._VIEWER_PLACEHOLDER_RE = re.compile(f"{sam._VIEWER_PLACEHOLDER_RE.pattern}|{FORM_MESSAGE.pattern}", re.I)


# --- Text -------------------------------------------------------------------------


class _Html(HTMLParser):
    """Readable text of an HTML page: a line per block, cells of a table row side by side."""
    DROP = {"script", "style", "noscript", "template", "svg", "title"}
    PAGE_DROP = {"nav"}
    CELLS = {"td", "th"}
    BLOCKS = {"address", "article", "aside", "blockquote", "br", "caption", "dd", "div", "dl", "dt", "fieldset", "figure", "footer",
              "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "nav", "ol", "option", "p", "pre", "section",
              "table", "tbody", "tfoot", "thead", "tr", "ul"}

    def __init__(self, page: bool):
        super().__init__(convert_charrefs=True)
        self.drop = self.DROP | (self.PAGE_DROP if page else set())
        self.dropping: list[str] = []
        self.out: list[str] = []
        self.main: list[str] = []
        self.in_main = self.in_pre = 0
        self.title: list[str] = []
        self.address: str | None = None  # the tag of a hidden address: its own text only says there is one
        self.refresh: str | None = None

    def add(self, text: str) -> None:
        if not self.dropping:
            self.out.append(text)
            if self.in_main:
                self.main.append(text)

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            given = {k: v or "" for k, v in attrs}
            if given.get("http-equiv", "").lower() == "refresh" and self.refresh is None:
                if found := re.search(r"url\s*=\s*['\"]?([^'\"]+)", given.get("content", ""), re.I):
                    self.refresh = found[1].strip()
        elif tag in self.drop:
            self.dropping.append(tag)
        elif self.address is None and (address := hidden_address(dict(attrs).get("data-cfemail"))):
            self.add(address)
            self.address = tag
        elif tag == "main":
            self.in_main += 1
        elif tag == "pre":
            self.in_pre += 1
        elif tag in self.CELLS:
            self.add("\x1f")
        if tag in self.BLOCKS:
            self.add("\n")
        if tag == "tr":
            self.add(ROW)

    def handle_startendtag(self, tag, attrs):
        if tag not in self.drop:  # <script/> has no end to wait for
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in self.dropping:
            while self.dropping.pop() != tag:
                pass
        elif tag == self.address:
            self.address = None
        elif tag == "main":
            self.in_main = max(0, self.in_main - 1)
        elif tag == "pre":
            self.in_pre = max(0, self.in_pre - 1)
        if tag == "tr":
            self.add(ROW_END)
        if tag in self.BLOCKS:
            self.add("\n")

    def handle_data(self, data):
        if self.dropping == ["title"]:
            self.title.append(data)
        if self.address is not None and MASKED.fullmatch(" ".join(data.split())):
            return
        self.add(re.sub(r"[^\S\n]+" if self.in_pre else r"\s+", " ", data))


MASKED = re.compile(r"\[?email\s*protected\]?|\[email|protected\]", re.I)


def hidden_address(code: str | None) -> str | None:
    """An email address Cloudflare hid from page readers without scripts: hex bytes, each XORed with the first."""
    try:
        key, *rest = bytes.fromhex(code or "")
        address = bytes(key ^ byte for byte in rest).decode()
    except ValueError:
        return None
    return address if re.fullmatch(r"[^\s@<>]+@[^\s@<>]+", address) else None


ROW, ROW_END, ROW_DONE = "\x1d", "\x1c", "\x1b"
MAX_CELL = 400  # a longer cell holds paragraphs of its own (a page laid out with a table), not a value


def _whole_rows(text: str) -> str:
    """Rows of a table as one line, also when their cells hold paragraphs."""
    def row(found: re.Match) -> str:
        cells = found[1].split("\x1f")
        plain = len(cells) > 2 and ROW_DONE not in found[1] and max(map(len, cells)) <= MAX_CELL
        return ROW_DONE + (re.sub(r"[ \t]*\n[ \t\n]*", " ", found[1]) if plain else found[1])

    count = 1
    while count:  # from the innermost table outwards
        text, count = re.subn(f"{ROW}([^{ROW}{ROW_END}]*){ROW_END}", row, text)
    return re.sub(f"[{ROW}{ROW_END}{ROW_DONE}]", "", text)


def _tidy(parts: list[str]) -> str:
    lines = []
    for raw in _whole_rows("".join(parts).replace("\xa0", " ")).split("\n"):
        cells = [re.sub(r" {2,}", " ", cell).strip() for cell in raw.split("\x1f")]
        line = " | ".join(cell for cell in cells if cell)
        if line or (lines and lines[-1]):
            lines.append(line)
    return "\n".join(lines).strip()


def read_html(data: bytes, page: bool = False) -> tuple[str, str, str | None]:
    """(text, title, where a refresh tag sends the reader). A web page gives its main part only."""
    source = sam.decode_text_bytes(data)
    parser = _Html(page)
    parser.feed(source)
    parser.close()
    text = _tidy(parser.out)
    if page and len(main := _tidy(parser.main)) >= MIN_PAGE_CHARS:
        text = main
    elif len(text) < 200 and parser.dropping and len(source) > 5000:
        # A tag that is never closed took the rest of the document with it.
        text = _tidy([re.sub(r"<[^>]*>", "\n", re.sub(r"(?is)<(script|style)\b.*?</\1\s*>", " ", source))])
    return text, " ".join("".join(parser.title).split()), parser.refresh


# Joined letters some PDFs keep as one character. The last three are other alphabets' letters that a common font
# uses for ti, tt and ff, so they are only read that way within a Latin word.
JOINED = str.maketrans({"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl", "\ufb05": "st", "\ufb06": "st"})
FONT_JOINED = {"\u019f": "ti", "\u01a9": "tt", "\u01af": "ff"}


def plain_letters(text: str) -> str:
    return re.sub("(?<=[A-Za-z])[\u019f\u01a9\u01af]|[\u019f\u01a9\u01af](?=[A-Za-z])", lambda found: FONT_JOINED[found[0]], text.translate(JOINED))


# Signs of symbol fonts, which other fonts do not have: bullets and boxes at the start of a line.
BOXES = str.maketrans(dict.fromkeys("\uf06f\uf071\uf072\uf0a0\uf0a3\uf0a8", "\u2610") | dict.fromkeys("\uf0fc\uf0fe", "\u2713")
                      | dict.fromkeys("\uf02d\uf0be", "-"))


def plain_signs(text: str) -> str:
    text = re.sub("(?m)^([ \t]*)([\uf021-\uf0ff])(?=\\s|\\w|$)", lambda found: found[1] + (
        sign if (sign := found[2].translate(BOXES)) != found[2] else "\u2022"), text)
    text = re.sub("(?m)^([ \t]*)[\x98\u03bf](?=[ \t]+\\S)", "\\1\u2022", text)
    return text.translate({0xF06F: "\u2610", 0xF020: " ", 0xF02D: "-", 0xF0B7: "\u2022"})  # these also within a line


def clean_text(text: str) -> str:
    text = plain_signs(plain_letters(sam.strip_nul(text)).encode("utf-8", "replace").decode("utf-8"))
    return text.replace("open original on SAM.gov", "open the original on Grants.gov").replace(
        "Open the original on SAM.gov", "Open the original on Grants.gov").strip()


# First parts of real compounds, which keep their hyphen, and last parts that are never words of their own.
PREFIXES = set("all anti by co counter cross de ex extra full half high in inter intra long low macro mid micro mini multi near non off on one "
               "out over part post pre pro re self semi short single sub super two three four five un under up well year".split())
SUFFIXES = set("able al ally ance ate ated ation ations ed ence ences er ers es ible ing ings ity ive ization ly ment mental ments ness sion sions "
               "sive tion tional tions tive ture tures ty".split())
SPLIT = re.compile(r"(?<![\w@./:=-])([A-Za-z]{2,})[-\u00ad\u2010] ?\n([a-z]{2,})(?![\w@/-]|\.\w)([.,;:)]*)[ \t]*")


def join_split_words(text: str) -> str:
    """Rejoin words a PDF splits at the end of a line, when the whole is clearly one word: it stands elsewhere in the
    document, or its second part is only ever an ending. A compound that is written with its hyphen elsewhere keeps it."""
    rest = SPLIT.sub("\n", text)
    words = {word.lower() for word in re.findall(r"(?<![\w-])[A-Za-z]{2,}(?![\w-])", rest)}
    compounds = {word.lower() for word in re.findall(r"(?<![\w-])[A-Za-z]{2,}-[A-Za-z]{2,}", rest)}

    def one(found: re.Match) -> str:
        first, last = found[1].lower(), found[2]
        whole = first + last in words or (first not in PREFIXES and last not in words and last in SUFFIXES)
        return f"{found[1]}{found[2]}{found[3]}\n" if whole and f"{first}-{last}" not in compounds else found[0]

    return SPLIT.sub(one, text)


def drop_menus(text: str) -> str:
    """Without the numbered menu some announcements have at the side of every page ("1. Review 2. Get Ready ..."),
    but on the first. Only lines that are the same on at least half of the pages go, and only as part of a menu."""
    pieces = re.split(r"(?m)^(--- Page \d+ ---)$", text)
    pages = [piece.split("\n") for piece in pieces[2::2]]
    if len(pages) < 5:
        return text
    numbers = [[i for i, line in enumerate(page) if line.strip()] for page in pages]
    groups = [[tuple(page[i].strip() for i in at[k:k + 4]) for k in range(len(at) - 3)] for page, at in zip(pages, numbers)]
    seen = Counter(group for of_page in groups for group in set(of_page))
    first = True
    for page, at, of_page in zip(pages, numbers, groups):
        same = {k + j for k, group in enumerate(of_page) if seen[group] * 2 >= len(pages) for j in range(4)}
        for run in reversed(_runs(same)):
            lines = [page[at[k]].strip() for k in run]
            if sum(bool(re.match(r"(?:\d{1,2}|[IVX]+)\.\s+\S", line)) for line in lines) < 4 or max(map(len, lines)) > 40:
                continue
            if first:
                first = False
                break
            del page[at[run[0]]:at[run[-1]] + 1]
    pieces[2::2] = ["\n".join(page) for page in pages]
    return "".join(pieces)


def without_page_ends(text: str) -> str:
    """A followed page without the site's own footer and share buttons."""
    text = re.sub(r"\s*\nWeekly TOC for this Announcement\s.{0,400}\Z", "", text, flags=re.S)
    return re.sub(r"\n+Share\nShare on Facebook\s*Share on X \(formerly known as Twitter\)\s*Share on LinkedIn\s*Email(?=\s|\Z)", "", text).strip()


def is_html(data: bytes, ext: str) -> bool:
    return sam.real_ext(data, ext) in HTML or (ext in ("", ".txt", ".xml") and sam.sniff_ext(data) == ".html")


def named(name: str, data: bytes) -> str:
    """The file's name with an extension the extractors know it by."""
    return name if sam.plausible_ext(name) else f"{name}{sam.sniff_ext(data)}"


# How the extractor's status reads here, when there is no text: (status, reason, whether another try may help).
def without_text(status: str, data: bytes) -> tuple[str, str, bool]:
    if status == "encrypted_office_file" or (status.startswith("pdf_error") and b"/Encrypt" in data):
        return "skipped", "password_protected", False
    if status.startswith(("legacy_office_skipped", "unsupported_ext", "skipped_ext")):
        kind = status.rpartition(":")[2]
        return "skipped", "image" if kind in IMAGES else "media" if kind in MEDIA else "unsupported_type", False
    if status.startswith("parse_timeout"):
        return "failed", "took_too_long", True
    if status.startswith("worker_error"):
        return "failed", "unreadable", True
    if "_error" in status:
        return "failed", "unreadable", False
    return "no_text", "empty_form" if status == "empty_form" else "no_text_found", False


def read_one(data: bytes, name: str) -> tuple[str, str]:
    """(text, the extractor's status) of one document."""
    if is_html(data, sam.plausible_ext(name)):
        return clean_text(read_html(data)[0]), "ok"
    text, _pages, _scanned, status = sam.extract_text_from_bytes(data, name)
    # A file without text can still carry the extractor's note about it, which is not its text. Nor is the
    # message a fillable form shows a reader that cannot open it, when the form holds no wording either.
    if status == sam.NO_TEXT_STATUS and sam.PLACEHOLDER_PAGE_TEXT in (text or ""):
        return "", "empty_form"
    # "needs_ocr" also marks a file whose few words are all it has; page markers and notes are not words.
    if status == sam.NO_TEXT_STATUS or (status == "needs_ocr" and not re.sub(r"(?m)^--- .* ---$", "", text or "").strip()):
        return "", status
    if sam.real_ext(data, Path(name).suffix.lower()) == ".pdf":
        text = drop_menus(join_split_words(text))
    if STRUCK_PAGE in text:
        text = f"{STRUCK_FILE}\n\n{text}"
    return clean_text(text), status


def left_out(status: str) -> str:
    """Why a document inside a zip or portfolio was not read, from the unpacker's status."""
    for part, reason in (("too_large", "too_large"), ("oversized", "too_large"), ("encrypted", "password_protected"), ("empty", "empty")):
        if part in status:
            return reason
    return without_text(status, b"")[1] if status.startswith("skipped_ext") else "unreadable"


def read_file(data: bytes, name: str) -> dict:
    """What a downloaded attachment holds: {status, reason, text, link, again}."""
    if not data:
        return {"status": "no_text", "reason": "empty"}
    name = named(name, data)
    ext = Path(name).suffix.lower()
    if is_html(data, ext) and len(data) < 5000:
        text, _title, refresh = read_html(data)
        if refresh and len(text) < 200:
            return {"status": "pointer", "reason": "points_to_other_site", "link": refresh}
    skipped: list[dict] = []
    members = sam.unpack_recursive(data, name, skipped=skipped)
    if len(members) == 1 and members[0][0] == name:
        text, status = read_one(data, name)
        if text:
            return {"status": "text", "text": text}
        kind, reason, again = without_text(status, data)
        return {"status": kind, "reason": reason, "again": again}
    # A zip or PDF portfolio: one text, each document under its name, and what was not read said.
    parts, found = [], False
    for member, content in members:
        text, status = read_one(content, named(member, content))
        label = member.removeprefix(f"{name}/")
        found = found or bool(text)
        parts.append(f"=== File: {label} ===\n{text or f'[not read: {without_text(status, content)[1]}]'}")
    for entry in skipped:
        parts.append(f"=== File: {str(entry.get('filename') or name).removeprefix(f'{name}/')} ===\n[not read: {left_out(str(entry.get('status')))}]")
    if found:
        return {"status": "text", "text": "\n\n".join(parts)}
    reasons = {left_out(str(entry.get("status"))) for entry in skipped}
    for reason, kind in (("too_large", "skipped"), ("password_protected", "skipped"), ("unreadable", "failed")):
        if reason in reasons:
            return {"status": kind, "reason": reason}
    return {"status": "no_text", "reason": "no_text_found"}


# --- One opportunity --------------------------------------------------------------


def listed_date(value: str | None) -> str | None:
    """'Nov 06, 2024 11:39:21 AM EST' as 2024-11-06."""
    try:
        return dt.datetime.strptime(" ".join((value or "").split()[:3]), "%b %d, %Y").date().isoformat()
    except ValueError:
        return None


def listed_time(value: str | None) -> str | None:
    """'Dec 11, 2026 02:17:40 PM EST' as 2026-12-11T19:17:40Z."""
    stamp, _, zone = " ".join((value or "").split()).rpartition(" ")
    try:
        when = dt.datetime.strptime(stamp, "%b %d, %Y %I:%M:%S %p")
        return iso(when + dt.timedelta(hours={"EST": 5, "EDT": 4}[zone]))
    except (ValueError, KeyError):
        return None


AMENDMENT = re.compile(r"(?<![a-z])(?:amendment|amend|amdt?|modification|mod)[\s_.#:-]*(?:no\.?\s*)?0*(\d{1,3})(?![\d]|[-./]\d)", re.I)
MARKED_UP = re.compile(r"red[\s_-]?lined?\b|(?<!no )(?<!no_)(?<!without )track(?:ed)?[\s_-]*changes?|mark(?:ed)?[\s_-]?up\b", re.I)
# What an announcement is called, and what comes with one. They only help to tell which of the files is the
# announcement; whether two files are versions of the same one is told by their texts.
ANNOUNCEMENT = re.compile(r"nofo|(?<![a-z])(?:nofa|nfo|foa|baa|maa|aps|rfa|rfi|rsoi)(?![a-z])|notice of (?:funding|intent)|funding opportunit|broad agency|"
                          r"annual program statement|announcement|solicitation|application notice|foa content|(?<!sought )(?<!special )\bnotice\b", re.I)
BESIDES = re.compile(r"template|(?<![a-z])(?:faqs?|qas?|ssn)(?![a-z])|frequently|q\s*&\s*a|questions?\b|inquir|answers?\b|budget|\bforms?\b|"
                     r"(?<![a-z0-9])(?:sf[- ]?(?:\d{3}|lll)|ed[- ]?900|cd[- ]?511)|appendix|attachment|\batch\b|instructions?|terms and|certif|"
                     r"checklist|webinar|presentation|participant|privacy|sample|example|\bmodel\b|provisions|\baddend|fact sheet|special notice|"
                     r"sources sought|tracker|white papers?|topics\b(?=.*(?:document|\bfor\b))|current topics|guide\b|\bsow\b|drawing|summary", re.I)
PART = re.compile(r"(?<![a-z])(?:part|volume)\s*(\d)(?!\d)", re.I)
VERSION_WORD = re.compile(r"(?<![a-z])(?:amend(?:ed|ment)?|modif(?:ied|ication)|revis(?:ed|ion)|updated?s?|reissued?|corrected|extended|extension)(?![a-z])", re.I)
SAME_POSTING = dt.timedelta(days=2)  # one version's files (clean and marked up, Part 1 and 2) are put up together


def amendment_of(row: dict) -> int | None:
    """The amendment a file says it is: in its description, else its name, else its folder's name."""
    for text in (row["description"], row["name"], row["folder_name"]):
        if found := AMENDMENT.search((text or "").replace("_", " ")):
            return int(found[1])
    found = re.search(r"\(0{3,}(\d{1,3})\)\s*$", row["folder_name"] or "")
    return int(found[1]) if found else None


def words_of(row: dict, *keys: str) -> str:
    return " | ".join(row[key] or "" for key in keys).replace("_", " ")


def label(rows: list[dict]) -> None:
    """Fill in amendment and marked_up of one opportunity's files (in place)."""
    for row in rows:
        row["amendment"] = amendment_of(row)
        row["marked_up"] = int(bool(MARKED_UP.search(words_of(row, "description", "name")) or MARKED_UP.search(words_of(row, "folder_name"))))
        row["announcement_rank"] = None


def shingles(text: str) -> set[int]:
    words = re.findall(r"[^\W_]+", re.sub(r"(?m)^(?:--- Page \d+ ---|\[.*\])$", "", text).lower())  # without this job's own lines
    return {hash(tuple(words[i:i + 4])) for i in range(len(words) - 3)}


def plain_title(text: str | None) -> str:
    """A name without what tells versions apart: dates, version words, the extension."""
    text = re.sub(r"\.[a-z]{2,5}$", "", (text or "").lower()).replace("_", " ")
    text = VERSION_WORD.sub(" ", re.sub(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\b(?:signed|final|clean|draft|copy|v\.?\s?\d+)\b", " ", text))
    return " ".join(re.findall(r"[a-z0-9]+", text))


def are_versions(a: dict, b: dict) -> bool:
    """Whether two files (as rank_versions holds them) are versions of one document. Their texts must say so: a companion
    part, special notice, topic list or short amendment shares some wording with the announcement, a version most of it."""
    (one, two) = sorted((a["words"], b["words"]), key=len)
    if not one:
        return False
    shared = len(one & two)
    alike, within = shared / len(one | two), shared / len(one)
    if alike >= 0.5:
        return True
    rows = (a["row"], b["row"])
    if alike >= 0.2 and len(one) * 2 >= len(two) and any(row["amendment"] for row in rows):
        return True
    titles = [{plain_title(row["name"]), plain_title(row["description"])} - {""} for row in rows]
    # A short first notice that the full announcement of the same name follows.
    return within >= 0.6 and bool(titles[0] & titles[1]) and not any(BESIDES.search(words_of(row, "name")) for row in rows)


def in_order(files: list[dict]) -> list[list[dict]] | None:
    """The versions of one document, the newest first, each with its files; None when the evidence is at odds. The later of
    a file's two dates counts (one replaced in place keeps its first one), and amendment numbers must agree."""
    for dates in ("last", "first"):
        versions: list[list[dict]] = []
        for file in sorted(files, key=lambda file: file[dates]):
            number = file["row"]["amendment"]
            for version in versions:
                near = file[dates] - version[-1][dates]
                same_text = any(file["text"] == other["text"] for other in version)
                if (number == version[-1]["row"]["amendment"] or same_text and not number) and (same_text or near <= SAME_POSTING):
                    version.append(file)
                    break
            else:
                versions.append([file])
        versions.sort(key=lambda version: max(file[dates] for file in version))
        numbers = [max((file["row"]["amendment"] or 0) for file in version) for version in versions]
        given = [number for number in numbers if number]
        # A file without a number after a numbered one is a newer version only when it says so or was put up later.
        if given == sorted(given) and (dates == "first" or not given or 0 not in numbers[numbers.index(given[0]):]
                                       or all(file["first"] == file["last"] for file in files)):
            return versions[::-1]
    return None


def rank_versions(rows: list[dict], text_of, number: str = "") -> None:
    """Fill in announcement_rank (in place): 1 for the newest version of the announcement, 2 for the one before it, and so on.
    text_of gives a text by its file_id; number is the opportunity's, which announcements are often named by.
    What is not certain to be a version of it has none, so that nothing is called older without a newer one of the same."""
    files = []
    for i, row in enumerate(rows):
        row["announcement_rank"] = None
        if row["folder"] not in FOLDERS[:2] or not row["created_at"]:
            continue
        followed = rows[i + 1] if row["status"] == "pointer" and i + 1 < len(rows) and rows[i + 1]["source"] != "grants_gov" else None
        text = text_of((followed or row)["file_id"]) or ""
        first = parse_iso(row["created_at"])
        part = PART.search(words_of(row, "name")) or PART.search(words_of(row, "description"))
        files.append({"row": row, "followed": followed, "text": text or row["attachment_id"], "words": set(), "size": len(text), "first": first,
                      "last": max(first, parse_iso(row["updated_at"])) if row["updated_at"] else first, "part": int(part[1]) if part else 0})
    if len(files) > 1:
        for file in files:
            file["words"] = shingles(file["text"])
    groups: list[list[dict]] = []
    for file in files:
        own = [group for group in groups if any(are_versions(file, other) for other in group)]
        groups = [group for group in groups if group not in own] + [[file for group in own for file in group] + [file]]

    def bare(text: str) -> str:
        return re.sub(r"[\W_]+", "", text.lower())

    def likely(group: list[dict]) -> tuple:
        """How likely this is the announcement: called one and not what comes with one, the lower part, the longest."""
        named = []
        for file in group:
            words = words_of(file["row"], "name", "description")
            named.append((bool(ANNOUNCEMENT.search(words) or (number and bare(number) in bare(words))), not BESIDES.search(words_of(file["row"], "name"))))
        part = min((file["part"] for file in group if file["part"]), default=1)
        return max(map(all, named)), max(one[0] for one in named), max(one[1] for one in named), -part, max(file["size"] for file in group)

    groups = [group for group in groups if likely(group)[1] or (len(group) > 1 and likely(group)[2]) or len(files) == 1]
    if not groups:
        return
    main = max(groups, key=likely)
    # A companion part has versions of its own; with only one there is nothing to say.
    ranked = [main, *(group for group in groups if group is not main and likely(group)[0] and any(file["part"] for file in group) and len(in_order(group) or []) > 1)]
    for group in ranked:
        for rank, version in enumerate(in_order(group) or [], 1):
            for file in version:
                file["row"]["announcement_rank"] = rank
                if file["followed"]:
                    file["followed"]["announcement_rank"] = rank


# Types by extension, for the files Grants.gov lists without one ("application/octet-stream").
OFFICE = "application/vnd.openxmlformats-officedocument."
TYPES = {".pdf": "application/pdf", ".doc": "application/msword", ".xls": "application/vnd.ms-excel", ".ppt": "application/vnd.ms-powerpoint",
         ".docx": f"{OFFICE}wordprocessingml.document", ".xlsx": f"{OFFICE}spreadsheetml.sheet", ".pptx": f"{OFFICE}presentationml.presentation",
         ".zip": "application/zip", ".rtf": "application/rtf", ".txt": "text/plain", ".csv": "text/csv", ".htm": "text/html", ".html": "text/html"}


def file_type(listed: str | None, name: str) -> str | None:
    kind = (listed or "").split(";")[0].strip().lower()
    return TYPES.get(sam.plausible_ext(name), kind or None) if kind in ("", "application/octet-stream") else kind


def listed_files(opportunity_id: int, answer: dict) -> list[dict]:
    """The attachments in an API answer, in display order. Raises ValueError when it is not a proper answer:
    an empty list must mean Grants.gov said so."""
    data = answer.get("data")
    if answer.get("errorcode") != 0 or not isinstance(data, dict) or data.get("id") != opportunity_id:
        raise ValueError(f"errorcode {answer.get('errorcode')}")
    folders = data.get("synopsisAttachmentFolders")
    if not isinstance(folders, list):
        raise ValueError("no attachment folders in the answer")
    found = []
    for folder in folders:
        kind = folder.get("folderType")
        rank = FOLDERS.index(kind) if kind in FOLDERS else len(FOLDERS)
        for item in folder["synopsisAttachments"]:
            number = int(item["id"])
            size = item.get("fileLobSize")
            created, updated = listed_date(item.get("createdDate")), listed_date(item.get("lastUpdatedDate"))
            found.append(((rank, int(folder.get("id") or 0), number), {
                "attachment_id": str(number), "source": "grants_gov", "folder": kind,
                "name": loader.line(item.get("fileName")) or f"Attachment {number}",
                "description": loader.line(item.get("fileDescription")),
                "mime": file_type(item.get("mimeType"), item.get("fileName") or ""),
                "size_bytes": size if isinstance(size, int) else None,
                "created": created, "url": DOWNLOAD_URL.format(number),
                "folder_name": loader.line(folder.get("folderName")), "created_at": listed_time(item.get("createdDate")),
                "updated": updated if updated and updated > (created or "") else None, "updated_at": listed_time(item.get("lastUpdatedDate")),
                "ocr_pages": None, "page_state": None, "page_state_note": None, "replaced_by": None, "replaced_by_url": None}))
    rows = [row for _, row in sorted(found, key=lambda pair: pair[0])]
    label(rows)
    return rows


def page_state(source: str, text: str, url: str) -> dict:
    """What a followed page says about itself: expired, archived or replaced, and by what."""
    link = r"\s*(?:</span>)?\s*<a\b[^>]*?href=[\"']([^\"']+)[\"'][^>]*>([^<]+)</a>"
    after = re.search(r"Replaced\s+by:" + link, source) or re.search(
        r"This\s+[^<.]{1,60}\s+has\s+been\s+(?:reissued\s+as|replaced\s+by|superseded\s+by)" + link, source, re.I)
    by = target = None
    if after:
        by = " ".join(after[2].replace("&nbsp;", " ").split())[:80] or None
        with contextlib.suppress(ValueError):
            address = urlsplit(urljoin(url, after[1]))
            if address.scheme in ("http", "https") and address.netloc.lower() in set().union(*(hosts for hosts, _ in SITES.values())):
                target = address._replace(scheme="https", netloc=address.netloc.lower()).geturl()
    state = note = None
    if found := re.match(r"\s*(This (?:notice|announcement|funding opportunity) has (?:expired|been rescinded)\b[^\n]*)", text, re.I):
        state, note = "expired", found[1]
    elif found := re.search(r"Program\s+status:\s*Archived", source, re.I):
        state, note = "archived", "Program status: Archived"
    elif after:
        state, note = "replaced", " ".join(re.sub(r"<[^>]*>", " ", after[0]).replace("&nbsp;", " ").split())
    return {"page_state": state, "page_state_note": note[:300] if note else None, "replaced_by": by, "replaced_by_url": target}


def reader_of(name: str) -> int:
    return READERS.get(sam.plausible_ext(name), 1)


class Run:
    def __init__(self, state: sqlite3.Connection, web: Web, now=now_utc, originals=None):
        self.state, self.web, self.now = state, web, now
        self.originals = originals or sam.Originals()
        self.pages: dict[str, dict] = {}  # by link: what this run read
        self.stats: Counter = Counter()

    # Stored on first sight; a newer reader's text takes the place of an older one's, for every opportunity with it.
    def keep_text(self, file_id: str, text: str, reader: int) -> int:
        held = self.state.execute("SELECT chars, reader FROM files WHERE file_id = ?", (file_id,)).fetchone()
        if held and held[1] >= reader:
            return held[0]
        self.state.execute("INSERT OR REPLACE INTO files (file_id, chars, text_gz, reader) VALUES (?, ?, ?, ?)",
                           (file_id, len(text), gzip.compress(text.encode(), mtime=0), reader))
        self.state.execute("UPDATE attachments SET chars = ?, ocr_pages = CASE WHEN source = 'grants_gov' THEN ? END WHERE file_id = ?",
                           (len(text), text.count(OCR_PAGE), file_id))
        return len(text)

    def text_of(self, file_id: str | None, reader: int = 0) -> str | None:
        """The text held for these bytes, when this reader or a newer one made it."""
        row = self.state.execute("SELECT text_gz FROM files WHERE file_id = ? AND reader >= ?", (file_id, reader)).fetchone()
        return gzip.decompress(row[0]).decode() if row else None

    def is_current(self, row: dict, reader: int) -> bool:
        """Whether what is held of a file or page would not come out differently now."""
        if row["status"] == "text":
            return self.state.execute("SELECT 1 FROM files WHERE file_id = ? AND reader >= ?", (row["file_id"], reader)).fetchone() is not None
        return row["status"] == "pointer" or row["version"] == f"{sam.EXTRACTOR_VERSION}.{reader}"

    def outcome(self, read: dict, reader: int, file_id: str | None = None) -> dict:
        """The columns a reading fills in."""
        row = {"status": read["status"], "reason": read.get("reason"), "file_id": None, "chars": None, "ocr_pages": None, "link": read.get("link"),
               "pending": int(bool(read.get("again"))), "version": f"{sam.EXTRACTOR_VERSION}.{reader}", "read_at": iso(self.now())}
        if read["status"] == "text":
            row |= {"file_id": file_id, "chars": self.keep_text(file_id, read["text"], reader), "reason": None}
            row["ocr_pages"] = read["text"].count(OCR_PAGE)
        return row

    def keep_prior(self, prior: dict, reader: int, last_try: bool) -> dict:
        """The outcome held before, when a new reading of an unchanged file failed. After the last try the text
        stays as an older reader made it and is not asked for again."""
        if last_try:
            self.state.execute("UPDATE files SET reader = ? WHERE file_id = ?", (reader, prior["file_id"]))
        return {key: prior[key] for key in OUTCOME} | {"pending": int(not last_try)}

    def read_attachment(self, row: dict, prior: dict | None, last_try: bool) -> dict:
        """row with its outcome: the prior one while nothing changed, else from a download."""
        reader = reader_of(row["name"])
        same = prior and all(prior[key] == row[key] for key in ("size_bytes", "created", "updated_at"))
        if same and not prior["pending"] and self.is_current(prior, reader) and prior["reason"] != "download_failed":
            return row | {key: prior[key] for key in OUTCOME}
        ext = sam.plausible_ext(row["name"])
        if ext in sam.SKIP_EXTS:
            return row | self.outcome({"status": "skipped", "reason": without_text(f"unsupported_ext:{ext}", b"")[1]}, reader)
        if (row["size_bytes"] or 0) > sam.MAX_FILE_BYTES:
            return row | self.outcome({"status": "skipped", "reason": "too_large"}, reader)
        answer = self.web.request("GET", DOWNLOAD_URL.format(row["attachment_id"]))
        data = answer[2] if answer and answer[0] == 200 else None
        if data is not None and len(data) > sam.MAX_FILE_BYTES:
            return row | self.outcome({"status": "skipped", "reason": "too_large"}, reader)
        if data is None or (row["size_bytes"] is not None and len(data) != row["size_bytes"]):
            self.stats["downloads_failed"] += 1
            log(f"attachment {row['attachment_id']}: not downloaded ("
                + (f"HTTP {answer[0]}, {len(answer[2]):,} of {row['size_bytes']} bytes" if answer else "no answer") + ")")
            if same and prior["status"] == "text":
                return row | self.keep_prior(prior, reader, last_try)
            if prior and prior["status"] == "text" and not last_try:
                return {key: prior[key] for key in (*COLUMNS, *PRIVATE)} | {"pending": 1}
            return row | self.outcome({"status": "failed", "reason": "download_failed", "again": not last_try}, reader)
        self.stats["downloads"] += 1
        self.stats["bytes"] += len(data)
        file_id = hashlib.sha256(data).hexdigest()
        if (held := self.text_of(file_id, reader)) is not None:
            self.stats["texts_reused"] += 1
            self.originals.keep(data, file_id)
            return row | self.outcome({"status": "text", "text": held}, reader, file_id)
        try:
            read = read_file(data, row["name"])
        except Exception as error:  # noqa: BLE001 - one bad file is that file's outcome, not the run's
            log(f"attachment {row['attachment_id']}: not read ({type(error).__name__}: {error})")
            read = {"status": "failed", "reason": "unreadable", "again": True}
        if read["status"] == "failed" and same and prior["status"] == "text":
            return row | self.keep_prior(prior, reader, last_try)
        if last_try:
            read["again"] = False
        done = row | self.outcome(read, reader, file_id)
        if done["file_id"]:
            self.originals.keep(data, file_id)
        if done["status"] == "pointer":
            with contextlib.suppress(ValueError):
                done["link"] = urljoin(row["url"], done["link"])
            if not self.site_of(done["link"], "nih_guide"):
                done["url"] = done["link"]  # not followed: the link itself is what a reader can open
        return done

    @staticmethod
    def site_of(link: str, source: str) -> bool:
        hosts, path = SITES[source]
        try:
            parts = urlsplit(link)
        except ValueError:  # not an address
            return False
        return parts.scheme in ("http", "https") and parts.netloc.lower() in hosts and bool(source == "nsf" or path.match(parts.path))

    @classmethod
    def link_source(cls, wanted: dict) -> str | None:
        """The site whose page stands in for an opportunity's files when it has none; None: its link is not followed.
        The Guide also carries announcements of other agencies (FDA), so there the link decides, not the agency."""
        link = wanted["link"]
        if link and cls.site_of(link, "nih_guide"):
            return "nih_guide"
        return "nsf" if link and wanted["agency"] == "NSF" and cls.site_of(link, "nsf") else None

    def fetch_page(self, link: str, source: str) -> dict:
        """The page a pointer names: {url, title, data} or {reason, again}."""
        hosts, path = SITES[source]
        url = link
        for _hop in range(6):
            parts = urlsplit(url)
            if parts.netloc.lower() not in hosts or parts.scheme not in ("http", "https"):
                return {"reason": "points_to_other_site"}
            url = parts._replace(scheme="https", netloc=parts.netloc.lower(), fragment="").geturl()
            allowed = self.web.allowed(url)
            if not allowed:
                return {"reason": "page_not_read", "again": True} if allowed is None else {"reason": "blocked_by_site_rules"}
            answer = self.web.request("GET", url)
            if answer is None:
                return {"reason": "page_not_read", "again": True}
            status, headers, data = answer
            if status in (301, 302, 303, 307, 308) and headers.get("location"):
                url = urljoin(url, headers["location"])
                continue
            if status != 200 or "html" not in headers.get("content-type", "") or not path.match(urlsplit(url).path):
                return {"reason": "page_not_read"}
            text, title, _refresh = read_html(data, page=True)
            text = without_page_ends(clean_text(text))
            if len(text) < MIN_PAGE_CHARS or re.search(r"page not found|access denied", title, re.I):
                return {"reason": "page_not_read"}
            return {"url": url, "title": title.split(" | NSF")[0], "text": text, "size": len(data),
                    "file_id": hashlib.sha256(data).hexdigest(), "state": page_state(sam.decode_text_bytes(data), text, url)}
        return {"reason": "page_not_read"}

    def read_page(self, link: str, source: str, number: str, prior: dict | None, last_try: bool) -> dict:
        """The row of a followed page. Text read before stays while the page cannot be read for now."""
        kept = {key: prior[key] for key in (*COLUMNS, *PRIVATE)} if prior and prior["link"] == link and prior["status"] == "text" else None
        if kept and not kept["pending"] and self.is_current(kept, PAGE_READER) and parse_iso(kept["read_at"]) > self.now() - dt.timedelta(hours=PAGE_FRESH_HOURS):
            return kept
        page = self.pages.get(link)
        if page is None:
            try:
                page = self.fetch_page(link, source)
            except Exception as error:  # noqa: BLE001 - one bad page or address is that page's outcome, not the run's
                log(f"{link}: not read ({type(error).__name__}: {error})")
                page = {"reason": "page_not_read", "again": True}
            self.pages[link] = page
            self.stats["pages_read" if "text" in page else "pages_not_read"] += 1
        row = {"attachment_id": link, "source": source, "folder": None, "description": None, "mime": "text/html", "size_bytes": None,
               "created": None, "url": link, "name": f"{'NIH Guide' if source == 'nih_guide' else 'NSF'} page for {number}", **dict.fromkeys(LABEL_COLUMNS), "marked_up": 0}
        if "text" not in page:
            if kept and page.get("again") and not last_try:
                return kept | {"pending": 1}
            return row | self.outcome({"status": "pointer", "reason": page["reason"], "again": page.get("again") and not last_try}, PAGE_READER) | {"link": link}
        file_id = page["file_id"]
        if kept and self.text_of(kept["file_id"]) == page["text"]:
            file_id = kept["file_id"]  # only the page's own markup moved
        return row | {"attachment_id": page["url"], "url": page["url"], "name": page["title"] or row["name"], "size_bytes": page["size"]} \
            | page["state"] | self.outcome({"status": "text", "text": page["text"]}, PAGE_READER, file_id) | {"link": link, "ocr_pages": None}

    def failed(self, number: int, error: str) -> None:
        """Remember what went wrong with an opportunity and have the next run try it again. The same one failing
        run after run is reported (copy-health.py reads "failing" in status.json); one failure is not."""
        log(f"opportunity {number}: {error}")
        now = iso(self.now())
        with self.state:  # one that is not held yet stays new, so it is due anyway
            self.state.execute("INSERT INTO failures VALUES (?, 1, 0, ?, ?, ?) ON CONFLICT (opportunity_id) DO UPDATE SET "
                               "runs = runs + 1, error = excluded.error, last_at = excluded.last_at", (number, error[:200], now, now))
            self.state.execute("UPDATE opportunities SET next_try_at = ? WHERE id = ?", (now, number))

    def opportunity(self, wanted: dict) -> bool:
        """List one opportunity and store its rows. False, with what was held as it was, when that failed."""
        number = wanted["id"]
        set_meta(self.state, "reading", str(number))  # still there at the next start: the run died on it
        try:
            done = self.list_and_read(wanted)
        except (Stop, sqlite3.Error, OSError):  # not about this one: the run ends
            self.state.rollback()
            set_meta(self.state, "reading", None)
            raise
        except Exception as error:  # noqa: BLE001 - whatever is wrong with this one, the others go on
            self.state.rollback()
            self.stats["opportunities_failed"] += 1
            self.failed(number, f"{type(error).__name__}: {error}")
            done = False
        if done:
            self.state.execute("DELETE FROM failures WHERE opportunity_id = ?", (number,))
        set_meta(self.state, "reading", None)
        return done

    def list_and_read(self, wanted: dict) -> bool:
        number = wanted["id"]
        answer = self.web.request("POST", LISTING_URL, body={"opportunityId": number})
        try:
            if answer is None or answer[0] != 200:
                raise ValueError(f"HTTP {answer[0]}" if answer else "no answer")
            files = listed_files(number, json.loads(answer[2]))
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            self.stats["listings_failed"] += 1
            self.failed(number, f"not listed ({type(error).__name__}: {error})")
            return False
        self.stats["listed"] += 1
        cursor = self.state.cursor()
        cursor.row_factory = sqlite3.Row
        held = cursor.execute("SELECT attempts, emptied_at FROM opportunities WHERE id = ?", (number,)).fetchone()
        prior = {(row["source"], row["attachment_id"] if row["source"] == "grants_gov" else row["link"]): dict(row)
                 for row in cursor.execute("SELECT * FROM attachments WHERE opportunity_id = ?", (number,))}
        if not files and any(source == "grants_gov" for source, _ in prior):
            # Files do go, but Grants.gov may also be having a bad hour: what is held stays until a later run hears the same.
            if not held["emptied_at"] or parse_iso(held["emptied_at"]) > self.now() - dt.timedelta(hours=EMPTIED_HOURS):
                self.stats["emptied"] += 1
                log(f"opportunity {number}: listed without the files it had; asked again at the next run")
                self.state.execute("UPDATE opportunities SET emptied_at = coalesce(emptied_at, ?), next_try_at = ? WHERE id = ?",
                                   (iso(self.now()), iso(self.now()), number))
                self.state.commit()
                return True
        attempts = held["attempts"] if held and wanted["why"] == "retry" else 0
        last_try = attempts + 1 >= MAX_ATTEMPTS
        rows = []
        for item in files:
            row = self.read_attachment(item, prior.get(("grants_gov", item["attachment_id"])), last_try)
            rows.append(row)
            if row["status"] == "pointer" and self.site_of(row["link"], "nih_guide"):
                rows.append(self.read_page(row["link"], "nih_guide", wanted["number"], prior.get(("nih_guide", row["link"])), last_try))
        link = wanted["link"]
        if not rows and (source := self.link_source(wanted)):
            rows.append(self.read_page(link, source, wanted["number"], prior.get((source, link)), last_try))
        rank_versions(rows, self.text_of, wanted["number"])
        again = any(row["pending"] for row in rows)
        attempts = attempts + 1 if again else 0
        next_try = iso(self.now() + dt.timedelta(hours=RETRY_HOURS * attempts)) if again else None
        keys = (*COLUMNS, *PRIVATE)
        self.state.execute("DELETE FROM attachments WHERE opportunity_id = ?", (number,))
        self.state.executemany(f"INSERT INTO attachments ({', '.join(keys)}) VALUES ({', '.join('?' * len(keys))})",
                               [tuple((row | {"opportunity_id": number, "position": i})[key] for key in keys) for i, row in enumerate(rows)])
        # The same bytes under two names can have been read again after the first of the rows was made.
        self.state.execute("UPDATE attachments SET chars = (SELECT chars FROM files WHERE files.file_id = attachments.file_id) "
                           "WHERE opportunity_id = ? AND file_id IS NOT NULL", (number,))
        self.state.execute("INSERT OR REPLACE INTO opportunities (id, last_updated, link, listed_at, attempts, next_try_at, labels) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?)", (number, wanted["last_updated"], link, iso(self.now()), attempts, next_try, LABELS))
        self.state.commit()
        return True


# --- What to do -------------------------------------------------------------------


def open_state(folder: Path) -> sqlite3.Connection:
    state = sqlite3.connect(folder / "state.sqlite", timeout=30)
    state.executescript(STATE_SCHEMA)
    for table, columns in (("attachments", LABEL_COLUMNS), ("files", {"reader": "INTEGER NOT NULL DEFAULT 1"}),
                           ("opportunities", {"labels": "INTEGER NOT NULL DEFAULT 1", "emptied_at": "TEXT"})):
        there = {row[1] for row in state.execute(f"PRAGMA table_info({table})")}
        for name in columns.keys() - there:  # a state from before the column
            state.execute(f"ALTER TABLE {table} ADD COLUMN {name} {columns[name]}")
    state.commit()
    return state


def to_read_again(state: sqlite3.Connection) -> set[int]:
    """Opportunities with something an older reader read, or listed before today's labels were kept."""
    found = {row[0] for row in state.execute("SELECT id FROM opportunities WHERE labels < ? AND id IN (SELECT opportunity_id FROM attachments)",
                                             (LABELS,))}
    for number, source, name, status, version, reader in state.execute(
            "SELECT opportunity_id, source, name, status, version, reader FROM attachments LEFT JOIN files USING (file_id) WHERE status <> 'pointer'"):
        now = reader_of(name) if source == "grants_gov" else PAGE_READER
        if reader < now if status == "text" else version != f"{sam.EXTRACTOR_VERSION}.{now}":
            found.add(number)
    return found


def get_meta(db: sqlite3.Connection, key: str) -> str | None:
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(db: sqlite3.Connection, key: str, value: str | None) -> None:
    if value is None:
        db.execute("DELETE FROM meta WHERE key = ?", (key,))
    else:
        db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))
    db.commit()


def read_daily(path: Path, today: str) -> tuple[str, dict[int, dict], set[int]]:
    """(the daily file's date, open and forecasted opportunities, every opportunity not archived)."""
    with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as db:
        meta = dict(db.execute("SELECT key, value FROM meta"))
        if meta.get("current") != "1":
            raise Refused("the Grants.gov copy is not complete")
        rows = db.execute("SELECT id, number, last_updated, more_info_url, top_agency_code, "
                          "record_type <> 'forecast' AND close_date IS NOT NULL AND close_date < ? "
                          "FROM grants WHERE archive_date IS NULL OR archive_date >= ? ORDER BY id", (today, today)).fetchall()
    wanted = {row[0]: {"id": row[0], "number": row[1], "last_updated": row[2], "link": row[3], "agency": row[4]} for row in rows if not row[5]}
    return meta["file_date"], wanted, {row[0] for row in rows}


def plan(state: sqlite3.Connection, wanted: dict[int, dict], kept: set[int], now: dt.datetime, full_since: str | None) -> tuple[list[dict], list[int]]:
    """(opportunities to list, each with why; held ones to remove)."""
    held = {row[0]: row[1:] for row in state.execute("SELECT id, last_updated, link, listed_at, next_try_at FROM opportunities")}
    with_rows = {row[0] for row in state.execute("SELECT DISTINCT opportunity_id FROM attachments")}
    old = to_read_again(state)
    stuck = {row[0] for row in state.execute("SELECT opportunity_id FROM failures WHERE killed >= ?", (MAX_KILLED,))}
    todo = []
    for number, one in wanted.items():
        if number in stuck and (number not in held or held[number][:2] == (one["last_updated"], one["link"])):
            continue  # reading it ended more than one run; left out until it changes, and reported
        if number not in held:
            why = "new"
        else:
            updated, link, listed_at, next_try = held[number]
            if (updated, link) != (one["last_updated"], one["link"]):
                why = "changed"
            elif next_try and next_try <= iso(now):
                why = "retry"
            elif number not in with_rows and Run.link_source(one):
                why = "link"  # listed before links like this one were followed: following always leaves a row
            elif number in old and not next_try:
                why = "reread"
            elif full_since and listed_at < full_since:
                why = "full"
            elif updated and updated >= parse_iso(listed_at).astimezone(EASTERN).date().isoformat():
                why = "recheck"
            else:
                continue
        todo.append(one | {"why": why})
    order = ("changed", "new", "retry", "link", "recheck", "reread", "full")
    troubled = {row[0] for row in state.execute("SELECT opportunity_id FROM failures")}  # last, so that they stop nothing else
    return sorted(todo, key=lambda one: (one["id"] in troubled, order.index(one["why"]))), sorted(set(held) - kept)


def remove(state: sqlite3.Connection, gone: list[int]) -> None:
    with state:
        for table, column in (("attachments", "opportunity_id"), ("opportunities", "id"), ("failures", "opportunity_id")):
            state.executemany(f"DELETE FROM {table} WHERE {column} = ?", [(number,) for number in gone])


# --- The served file --------------------------------------------------------------


def with_text(path: Path) -> set[int]:
    """The opportunities a served file has text for; none when there is no file."""
    if not path.exists():
        return set()
    with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as db:
        return {row[0] for row in db.execute("SELECT DISTINCT opportunity_id FROM attachments WHERE status = 'text'")}


def build(state: sqlite3.Connection, target: Path, facts: dict[str, str]) -> dict:
    """Write a complete served file at target from the state. Returns its counts."""
    db = sqlite3.connect(target, isolation_level=None)
    try:
        db.execute("PRAGMA page_size = 8192")
        db.execute("PRAGMA journal_mode = OFF")
        db.execute("PRAGMA synchronous = OFF")
        db.executescript(SERVED_SCHEMA)
        db.execute("BEGIN")
        texts = state.execute("SELECT file_id, chars, text_gz FROM files WHERE file_id IN (SELECT file_id FROM attachments) ORDER BY file_id")
        db.executemany("INSERT INTO files (file_id, chars, text) VALUES (?, ?, ?)",
                       ((file_id, chars, gzip.decompress(blob).decode()) for file_id, chars, blob in texts))
        db.executemany(f"INSERT INTO attachments ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})",
                       state.execute(f"SELECT {', '.join(COLUMNS)} FROM attachments ORDER BY opportunity_id, position"))
        db.execute("INSERT INTO files_fts (files_fts) VALUES ('rebuild')")
        db.execute("INSERT INTO files_fts (files_fts) VALUES ('optimize')")
        counts = dict(zip(("opportunities", "opportunities_with_text", "attachments", "files_with_text", "chars"), db.execute(
            "SELECT count(DISTINCT opportunity_id), count(DISTINCT CASE WHEN status = 'text' THEN opportunity_id END), count(*), "
            "(SELECT count(*) FROM files), (SELECT coalesce(sum(chars), 0) FROM files) FROM attachments").fetchone()))
        facts = facts | {"schema_version": SCHEMA_VERSION} | {key: str(counts[key]) for key in ("opportunities_with_text", "files_with_text")}
        db.executemany("INSERT INTO meta VALUES (?, ?)", facts.items())
        db.execute("COMMIT")
        db.execute("ANALYZE")
    finally:
        db.close()
    return counts


def check_served(path: Path, state: sqlite3.Connection) -> list[str]:
    """What is wrong with a served file, or differs from the state."""
    problems = []
    with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as db:
        if (result := db.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            problems.append(f"integrity check failed: {result}")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            problems.append("an attachment names a text that is not there")
        if db.execute("SELECT count(*) FROM attachments WHERE (status = 'text') <> (file_id IS NOT NULL)").fetchone()[0]:
            problems.append("a row's status and text disagree")
        files, indexed = (db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in ("files", "files_fts_docsize"))
        if files != indexed:
            problems.append(f"{files:,} texts, {indexed:,} in the search index")
        rows = f"SELECT {', '.join(COLUMNS)} FROM attachments ORDER BY opportunity_id, position"
        if db.execute(rows).fetchall() != state.execute(rows).fetchall():
            problems.append("the served rows are not the ones this job holds")
    return problems


def publish(state: sqlite3.Connection, served: Path, facts: dict[str, str], kept: set[int], allow_large: bool) -> dict:
    """Build beside the live file, check, rename into place."""
    work = served.with_name(f"{served.name}.work")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    try:
        new = work / served.name
        counts = build(state, new, facts)
        if problems := check_served(new, state):
            raise Refused("; ".join(problems))
        had = with_text(served) & kept
        lost = had - with_text(new)
        if len(lost) > max(MIN_GUARD, len(had) * MAX_TEXT_LOST) and not allow_large:
            with state:  # asked again at the next run, not only at the next full listing
                state.executemany("UPDATE opportunities SET next_try_at = ? WHERE id = ?", [(facts["last_run_at"], number) for number in lost])
            raise Refused(f"{len(lost):,} of {len(had):,} opportunities would lose their text; if that is right, run once with --allow-large")
        loader.swap_in(new, served)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return counts


# --- The R2 copy ------------------------------------------------------------------


class Folder:
    """--r2-dir: the bucket as a local folder."""

    def __init__(self, path: Path):
        self.path = path

    def put(self, key: str, payload: bytes, kind: str) -> bool:
        target = self.path / key
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return True

    def get(self, key: str) -> bytes | None:
        path = self.path / key
        return path.read_bytes() if path.is_file() else None

    def delete(self, key: str) -> bool:
        (self.path / key).unlink(missing_ok=True)
        return True

    def keys(self) -> list[str] | None:
        return sorted(f"opportunities/{path.name}" for path in (self.path / "opportunities").glob("*.json.gz"))


class Bucket:
    """The R2 bucket, through Cloudflare's API, with the SAM.gov attachments job's calls."""

    def __init__(self, credentials: Path, client: httpx.Client):
        found = {}
        for raw in credentials.read_text().splitlines():
            key, sep, value = raw.strip().partition("=")
            if sep and key in CREDENTIAL_KEYS:
                found[key] = value.strip().strip("'\"")
        if missing := [key for key in CREDENTIAL_KEYS if not found.get(key)]:
            raise Refused(f"R2: {' and '.join(missing)} not set")
        self.account, self.token = (found[key] for key in CREDENTIAL_KEYS)
        self.client = client

    def put(self, key: str, payload: bytes, kind: str) -> bool:
        time.sleep(UPLOAD_SECONDS)
        return sam.upload_to_r2(self.client, self.account, BUCKET, self.token, key, payload, kind)

    def get(self, key: str) -> bytes | None:
        time.sleep(UPLOAD_SECONDS)
        context = argparse.Namespace(r2_client=self.client, cf_token=self.token, cf_account=self.account, r2_bucket=BUCKET)
        return sam.r2_get_object(context, key) or None

    def delete(self, key: str) -> bool:
        time.sleep(UPLOAD_SECONDS)
        return sam.delete_from_r2(self.client, self.account, BUCKET, self.token, key)

    def keys(self) -> list[str] | None:
        context = argparse.Namespace(r2_client=self.client, cf_token=self.token, cf_account=self.account, r2_bucket=BUCKET)
        return sam.r2_list_keys(context, "opportunities/")

    def create(self) -> bool:
        url, headers = R2_API.format(self.account), {"Authorization": f"Bearer {self.token}"}
        there = self.client.get(f"{url}/{BUCKET}", headers=headers)
        if there.status_code == 404:
            made = self.client.post(url, headers=headers, json={"name": BUCKET})
            log(f"creating {BUCKET}: HTTP {made.status_code}")
            there = self.client.get(f"{url}/{BUCKET}", headers=headers)
        keys = self.keys() if there.status_code == 200 else None
        log(f"{BUCKET}: HTTP {there.status_code}" + (f", {len(keys):,} bundles" if keys is not None else ", could not be read"))
        return keys is not None


def bundle_key(number: int) -> str:
    return f"opportunities/{number}.json.gz"


def bundles(state: sqlite3.Connection):
    """(opportunity, its attachments as the bundle holds them) for every opportunity with a row."""
    columns = [name for name in COLUMNS if name != "file_id"]
    for (number,) in state.execute("SELECT DISTINCT opportunity_id FROM attachments ORDER BY 1").fetchall():
        rows = state.execute(f"SELECT {', '.join(f'a.{name}' for name in columns)}, f.text_gz FROM attachments a "
                             "LEFT JOIN files f USING (file_id) WHERE opportunity_id = ? ORDER BY position", (number,)).fetchall()
        yield number, [dict(zip(columns, row)) | {"text": gzip.decompress(row[-1]).decode() if row[-1] else None} for row in rows]


def digest(attachments: list[dict]) -> str:
    return hashlib.sha256(json.dumps(attachments, sort_keys=True).encode()).hexdigest()


def sync_bundles(state: sqlite3.Connection, store, now: dt.datetime, everything: bool) -> tuple[Counter, list[str]]:
    """Bring the bundles to what the state holds. everything: compare with the bucket's own list first."""
    stats, failed = Counter(), 0
    there = dict(state.execute("SELECT opportunity_id, hash FROM bundles").fetchall())
    strays: list[str] = []
    if everything:
        if (keys := store.keys()) is None:
            return stats, ["R2: the bundles could not be listed"]
        numbers = {int(found[1]) for key in keys if (found := re.fullmatch(r"opportunities/(\d+)\.json\.gz", key))}
        strays = [bundle_key(number) for number in sorted(numbers - set(there))]
        there = {number: value for number, value in there.items() if number in numbers}
    wanted = set()
    for number, attachments in bundles(state):
        wanted.add(number)
        value = digest(attachments)
        if there.get(number) == value:
            continue
        body = {"opportunity_id": number, "updated_at": iso(now), "attachments": attachments}
        if store.put(bundle_key(number), gzip.compress(json.dumps(body, ensure_ascii=False).encode(), mtime=0), "application/gzip"):
            with state:
                state.execute("INSERT OR REPLACE INTO bundles VALUES (?, ?)", (number, value))
            stats["bundles_written"] += 1
        else:
            failed += 1
        if failed >= 5:
            return stats, ["R2: uploads keep failing; stopped"]
    strays = [key for key in strays if int(re.search(r"\d+", key)[0]) not in wanted]
    listed = {number for number, in state.execute("SELECT opportunity_id FROM bundles")}
    for key in [*strays, *(bundle_key(number) for number in sorted(listed - wanted))]:
        if store.delete(key):
            with state:
                state.execute("DELETE FROM bundles WHERE opportunity_id = ?", (int(re.search(r"\d+", key)[0]),))
            stats["bundles_deleted"] += 1
        else:
            failed += 1
    return stats, [f"R2: {failed} bundles not written or deleted"] if failed else []


# --- One run ----------------------------------------------------------------------


@contextlib.contextmanager
def only_run(folder: Path):
    with open(folder / "sync.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another run is going; skipped")
            raise SystemExit(0) from None
        yield


def write_status(folder: Path, status: dict) -> None:
    new = folder / "status.json.new"
    new.write_text(json.dumps(status, indent=1) + "\n")
    os.replace(new, folder / "status.json")


def read_status(folder: Path) -> dict:
    try:
        return json.loads((folder / "status.json").read_text())
    except (OSError, ValueError):
        return {}


def served_meta(served: Path) -> dict[str, str]:
    """The facts in the served file; none when there is no readable one."""
    try:
        with contextlib.closing(sqlite3.connect(f"{served.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as db:
            return dict(db.execute("SELECT key, value FROM meta"))
    except sqlite3.Error:
        return {}


def served_opportunities(served: Path) -> list[int]:
    """Who has a bundle. The fallback tells "no attachments" from "bundle missing" by it."""
    try:
        with contextlib.closing(sqlite3.connect(f"{served.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as db:
            return [row[0] for row in db.execute("SELECT DISTINCT opportunity_id FROM attachments ORDER BY 1")]
    except sqlite3.Error:
        return []


def note_killed(state: sqlite3.Connection, now: dt.datetime) -> None:
    """Count the run that died while it was reading an opportunity against that opportunity."""
    if number := get_meta(state, "reading"):
        log(f"opportunity {number}: the run before ended while reading it")
        state.execute("INSERT INTO failures VALUES (?, 1, 1, 'the run ended while reading it', ?, ?) ON CONFLICT (opportunity_id) DO UPDATE SET "
                      "runs = runs + 1, killed = killed + 1, error = excluded.error, last_at = excluded.last_at", (int(number), iso(now), iso(now)))
        set_meta(state, "reading", None)


def failing(state: sqlite3.Connection) -> list[dict]:
    """What keeps failing, the longest first."""
    rows = state.execute("SELECT opportunity_id, runs, error, first_at FROM failures ORDER BY runs DESC, opportunity_id LIMIT 20")
    return [dict(zip(("opportunity", "runs", "error", "since"), row)) for row in rows]


def sync(args, folder: Path, served: Path, web: Web, store, now=now_utc) -> int:
    """A run: list, read, publish, copy to R2. store() opens the bucket."""
    started, clock = now(), time.monotonic()
    before = read_status(folder)
    status = {key: before.get(key) for key in ("last_ok_at", "daily_file_date", "opportunities", "opportunities_with_text", "files_with_text")}
    status |= {"ok": False, "partial": False, "last_run_at": iso(started), "problems": []}
    stats: Counter = Counter()
    originals = sam.Originals()
    state = open_state(folder)
    try:
        if not args.dry_run:
            note_killed(state, started)
        web.pause_for_daily_load()
        file_date, wanted, kept = read_daily(args.db, started.astimezone(EASTERN).date().isoformat())
        last_full, full_since = get_meta(state, "last_full_listing_at"), get_meta(state, "full_since")
        if not full_since and (args.full or not last_full or started - parse_iso(last_full) >= dt.timedelta(days=FULL_DAYS)):
            full_since = iso(started)
        todo, gone = plan(state, wanted, kept, started, full_since)
        if args.ids:
            todo = [wanted[number] | {"why": "changed"} for number in args.ids if number in wanted]
        why = Counter(one["why"] for one in todo)
        log(f"daily file {file_date}: {len(wanted):,} open and forecasted opportunities; to list: {len(todo):,} "
            f"({', '.join(f'{n:,} {name}' for name, n in why.items()) or 'none'}); to remove: {len(gone):,}")
        if args.dry_run:
            return 0
        if (before.get("ok") and not before.get("partial") and before.get("daily_file_date") == file_date and served.exists()
                and not set(why) - {"recheck"} and not gone and not args.full and not args.ids):
            log("nothing to do: this file's run is done")
            write_status(folder, before | {"last_ok_at": iso(started)})  # a late daily file is the daily load's problem, not this job's
            return 0
        # A run that is killed from here on leaves this behind, so the next one cannot take the work for done.
        # copy-health.py waits for running_since to get old before it reports it.
        write_status(folder, status | {"problems": ["the run did not finish"], "running_since": iso(started)})
        held = state.execute("SELECT count(*) FROM opportunities").fetchone()[0]
        if len(gone) > max(MIN_GUARD, held * MAX_REMOVED) and not args.allow_large:
            raise Refused(f"{len(gone):,} of {held:,} opportunities would be removed; if that is right, run once with --allow-large")
        remove(state, gone)
        if not (args.limit or args.ids):
            set_meta(state, "full_since", full_since)  # a run that is stopped goes on with the same one
        run = Run(state, web, now, originals)
        stats["removed"] = len(gone)
        cut = todo[:args.limit] if args.limit else todo
        partial = len(cut) < len(todo) or bool(args.ids)
        try:
            for i, one in enumerate(cut, 1):
                run.opportunity(one)
                if i % 50 == 0:
                    log(f"listed {i:,} of {len(cut):,}; {run.stats['downloads']:,} files, {run.stats['pages_read']:,} pages, "
                        f"{web.stats['requests']:,} requests, {time.monotonic() - clock:.0f} s")
        finally:
            stats += run.stats + web.stats
        failed = run.stats["listings_failed"] + run.stats["opportunities_failed"]
        if failed > max(10, len(cut) * MAX_LISTINGS_FAILED) or failed == len(cut) >= 5:
            raise Refused(f"{failed:,} of {len(cut):,} opportunities could not be listed or read")
        if not partial and full_since:
            set_meta(state, "last_full_listing_at", full_since)
            set_meta(state, "full_since", None)
        with state:
            state.execute("DELETE FROM files WHERE file_id NOT IN (SELECT file_id FROM attachments WHERE file_id IS NOT NULL)")
        originals.prune({row[0] for row in state.execute("SELECT file_id FROM files")})
        web.pause_for_daily_load()
        counts = publish(state, served, {"last_run_at": iso(now()), "last_run_ok": "1", "daily_file_date": file_date,
                                         "last_full_listing_at": get_meta(state, "last_full_listing_at") or ""}, kept, args.allow_large)
        log(f"served file: {counts['attachments']:,} attachments of {counts['opportunities']:,} opportunities, "
            f"{counts['files_with_text']:,} texts, {counts['chars']:,} characters, {served.stat().st_size:,} bytes")
        status |= {key: counts[key] for key in ("opportunities", "opportunities_with_text", "files_with_text")}
        status |= {"daily_file_date": file_date, "partial": partial}
        bucket = store()
        # The bucket's own list costs a request or two, so it is compared on full runs.
        copied, problems = sync_bundles(state, bucket, now(), everything=bool(full_since) or not before.get("last_ok_at"))
        stats += copied
        status["problems"] += problems
    except Exception as error:  # noqa: BLE001 - status.json says what ended the run, whatever it was
        log(f"FAILED: {type(error).__name__}: {error}")
        status["problems"].append(f"{type(error).__name__}: {error}")
    finally:
        with contextlib.suppress(sqlite3.Error):
            status["failing"] = failing(state)
        state.close()
    status["ok"] = not status["problems"]
    if status["ok"]:
        status["last_ok_at"] = iso(now())
    status["stats"] = dict(stats)
    status["seconds"] = round(time.monotonic() - clock)
    status["originals"] = originals.status()
    try:
        # One "last read" time for both copies: when the served texts were published, also after a run that failed.
        meta = served_meta(served)
        public = {"schema_version": meta.get("schema_version"), "last_run_at": meta.get("last_run_at"), "last_run_ok": status["ok"],
                  "opportunities": status["opportunities"], "files_with_text": status["files_with_text"],
                  "daily_file_date": status["daily_file_date"], "opportunity_ids": served_opportunities(served)}
        if not store().put("_status.json", json.dumps(public).encode(), "application/json"):
            raise OSError("not written")
    except Exception as error:  # noqa: BLE001 - as above
        status["ok"] = False
        status["problems"].append(f"R2 _status.json: {error}")
    write_status(folder, status)
    log(f"{'done' if status['ok'] else 'NOT OK'}: {json.dumps(status['stats'])}, {status['seconds']} s")
    return 0 if status["ok"] else EXIT_UNHEALTHY


def read_back(state: sqlite3.Connection, store, served: Path, day: int, most: int = SAMPLE) -> list[str]:
    """Open a few bundles of the bucket, others each day, and its _status.json, as the fallback would."""
    problems = []
    held = [row[0] for row in state.execute("SELECT opportunity_id FROM bundles ORDER BY 1")]
    step = max(1, len(held) // most)
    picked = held[day % step::step][:most]
    expected = {number: rows for number, rows in bundles(state) if number in picked}
    for number in picked:
        try:
            body = json.loads(gzip.decompress(store.get(bundle_key(number)) or b""))
            same = body["opportunity_id"] == number and digest(body["attachments"]) == digest(expected.get(number, []))
        except (OSError, EOFError, ValueError, KeyError, TypeError):
            same = False
        if not same:
            problems.append(f"R2: the bundle of opportunity {number} could not be read back as it was written")
    try:
        told, meta = json.loads(store.get("_status.json") or b""), served_meta(served)
        if (told.get("last_run_at"), told.get("daily_file_date")) != (meta.get("last_run_at"), meta.get("daily_file_date")):
            problems.append(f"R2: _status.json says last read {told.get('last_run_at')}, the served file {meta.get('last_run_at')}")
    except (ValueError, AttributeError):
        problems.append("R2: _status.json could not be read")
    log(f"R2: {len(picked)} bundles and _status.json read back")
    return problems


def check(args, folder: Path, served: Path, store, now=now_utc) -> int:
    """--check: the served file and the bucket against the state. Writes nothing."""
    if not (folder / "state.sqlite").exists() or not served.exists():
        log("no run has finished yet")
        return 1
    with open(folder / "sync.lock") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("a run is going; nothing compared")
            return 0
        if served_meta(served).get("schema_version") != SCHEMA_VERSION:
            log("the served file is from the version before; the next run builds a new one, nothing compared")
            return 0
        return compare(folder, served, store, now())


def compare(folder: Path, served: Path, store, now: dt.datetime) -> int:
    state = sqlite3.connect(f"{(folder / 'state.sqlite').resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    problems = check_served(served, state)
    with contextlib.closing(sqlite3.connect(f"{served.resolve().as_uri()}?mode=ro", uri=True)) as db:
        log(f"served file: {json.dumps(dict(db.execute('SELECT key, value FROM meta')))}, {served.stat().st_size:,} bytes")
        for source, state_of, reason, n in db.execute("SELECT source, status, reason, count(*) FROM attachments GROUP BY 1, 2, 3 ORDER BY 1, 4 DESC"):
            log(f"  {source}: {n:,} {state_of}" + (f" ({reason})" if reason else ""))
    keys = store().keys()
    if keys is None:
        problems.append("R2: the bundles could not be listed")
    else:
        wanted = {bundle_key(row[0]) for row in state.execute("SELECT DISTINCT opportunity_id FROM attachments")}
        log(f"R2: {len(keys):,} bundles, {len(wanted):,} expected")
        if set(keys) != wanted:
            problems.append(f"R2: {len(wanted - set(keys)):,} bundles missing, {len(set(keys) - wanted):,} left over")
        old = {row[0]: row[1] for row in state.execute("SELECT opportunity_id, hash FROM bundles")}
        if behind := sum(old.get(number) != digest(rows) for number, rows in bundles(state)):
            problems.append(f"R2: {behind:,} bundles older than the served file")
        problems += read_back(state, store(), served, now.toordinal())
    state.close()
    for problem in problems:
        log(f"DIFFERS: {problem}")
    log("differences found" if problems else "all in step")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch the text of Grants.gov attachments for the hosted Grants.gov server.")
    parser.add_argument("--db", type=Path, required=True, help="the server's Grants.gov database; the attachments file goes beside it")
    parser.add_argument("--state", type=Path, help="this job's folder (default: attachments/ beside the database's folder)")
    parser.add_argument("--credentials", type=Path, default=CREDENTIALS, help="env file with the Cloudflare account and token")
    parser.add_argument("--r2-dir", type=Path, help="write bundles to this folder instead of R2")
    parser.add_argument("--limit", type=int, help="list at most this many opportunities")
    parser.add_argument("--ids", type=lambda value: [int(one) for one in value.split(",")], help="list only these opportunities")
    parser.add_argument("--full", action="store_true", help="list every opportunity again")
    parser.add_argument("--allow-large", action="store_true", help="accept losing much at once")
    only = parser.add_mutually_exclusive_group()
    only.add_argument("--dry-run", action="store_true", help="say what would be done, without requests")
    only.add_argument("--check", action="store_true", help="only compare the served file and R2 with the state")
    only.add_argument("--create-bucket", action="store_true", help="only make the R2 bucket")
    args = parser.parse_args(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    args.db = args.db.absolute()
    folder = args.state or args.db.parent.parent / "attachments"
    served = args.db.with_name(SERVED_NAME)
    with httpx.Client(timeout=60.0) as cloud, httpx.Client(timeout=60.0, headers={"User-Agent": USER_AGENT}) as client:
        def store():
            return Folder(args.r2_dir) if args.r2_dir else Bucket(args.credentials, cloud)

        if args.create_bucket:
            return 0 if Bucket(args.credentials, cloud).create() else 1
        if args.check:
            return check(args, folder, served, store)
        folder.mkdir(exist_ok=True)
        with only_run(folder):
            return sync(args, folder, served, Web(client), store)


if __name__ == "__main__":
    sys.exit(main())
