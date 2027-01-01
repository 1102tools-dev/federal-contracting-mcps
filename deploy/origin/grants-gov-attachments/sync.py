#!/usr/bin/env python3
"""Fetch the text of Grants.gov attachments for the hosted Grants.gov server.

Runs after the daily load (grants-gov-attachments-sync.timer), never when someone asks a question. For every
open (posted) and forecasted opportunity in the server's copy of Grants.gov's daily file it lists the
attachments through Grants.gov's public API, reads the new or changed ones, and builds one SQLite file with
their text and a whole-word index. The file is built beside the live one and renamed into place, so readers
only ever see a complete one. Then each opportunity's bundle goes to R2, the second copy, and with --d1 what
changed in the file to D1, the copy the Worker searches while the origin server cannot answer.

    sync.py --db DIR/grants-gov.sqlite     one run
    ... --dry-run          say what would be listed and removed; no requests, nothing written
    ... --d1               then bring the D1 copy to the same rows
    ... --d1-load          only that, and into an empty database: makes the tables and fills them; run again to resume
    ... --d1-load --full   the same for one that is filled but wrong: empties it first
    ... --check            compare the served file and R2 with what this job holds, and open a few bundles; with --d1
                           also compare the D1 copy with the served file; exit 1 when they differ
                           (grants-gov-attachments-copy-check.timer, daily)
    ... --full             list every open and forecasted opportunity again (done by itself once a week)
    ... --limit N          list at most N opportunities, then publish what is held
    ... --ids 1,2,3        list only these
    ... --create-bucket    make the R2 bucket if it is not there, and check it can be read
    ... --r2-dir DIR       write the bundles to this folder instead of R2
    ... --allow-large      one run without the guards against losing much at once, or writing much to D1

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

The D1 copy has the served file's tables, so the same queries answer from either, and two of its own (SYNC_TABLES) with
a hash of each text and of each opportunity's rows: only what differs is written. Its index is the served file's too,
over the files table: a text leaves it by the 'delete' command with the text still stored, and enters it from the row
just stored, in one transaction, so the two cannot drift apart. rowids are D1's own. While a sync takes more than one
transaction, or one was cut off, meta has no last_run_at and the Worker does not search it; the next run finishes it. D1
failing costs the served file and the bundles nothing. It needs CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_D1_TOKEN.

Files are read by attachment_reader.py, under its "Grants.gov" settings; the R2 client and the kept originals are the SAM.gov
attachments job's, imported from it. The index's tokenizer comes from the Grants.gov loader. State, in <copy>/attachments/: state.sqlite, status.json (read by
copy-health.py), d1-status.json (the same), sync.lock. Exit 0: fine; 3: status.json says ok:false; 4: only the D1 copy
was not brought up to date; 1: --check found differences.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import gzip
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path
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
    sys.modules[name] = module  # dataclasses look themselves up there
    spec.loader.exec_module(module)
    return module


attachment_reader = _beside("attachment_reader", HERE / "attachment_reader.py", HERE.parent / "attachment_reader.py")
SOURCE = attachment_reader.SOURCES["Grants.gov"]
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
EXIT_D1 = 4
EASTERN = ZoneInfo("America/New_York")
# How each kind of file is read, by extension; the others are at 1. A raised number has every file of that kind
# read again once, by the next runs, although nothing about it changed at Grants.gov. A change to attachment_reader.py
# alone has none read again.
READERS = {".pdf": 3, ".docx": 3, ".doc": 3, ".xlsx": 3, ".xlsm": 3, ".xls": 3, ".zip": 3, "": 3,
           ".htm": 2, ".html": 2, ".xhtml": 2}
EXTRACTOR_VERSION = 2  # stands before the number above in "version"; raised, every file without text is read again once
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
# The D1 copy. The same id is in deploy/grants-gov/wrangler.jsonc, twice; the tables are in deploy/grants-gov/attachments-schema.sql.
D1_ID = "183b3bc5-eb08-428f-9f5c-fcd3e517b402"
SYNC_TABLES = """
CREATE TABLE file_sync (file_id TEXT PRIMARY KEY, hash TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE opportunity_sync (opportunity_id INTEGER PRIMARY KEY, hash TEXT NOT NULL);
"""
D1_MAX_FILES = 300  # texts added, changed or removed in one run: about a quarter of them
# Rows written in one run, as D1 bills them: about 4 for a text and 3 for an attachment, index entries included. Its local
# runtime does not count the search index's own pages; were they counted, a first load would be about 250,000 and 300 texts
# 150,000, which these allow.
D1_MAX_ROWS = 150_000
D1_FIRST_MAX_ROWS = 1_500_000
D1_OPPORTUNITIES = 100  # in one step
D1_STATEMENTS = 80  # in one transaction
UNINDEX = f"INSERT INTO files_fts (files_fts, rowid, text) SELECT 'delete', rowid, text FROM files WHERE file_id IN {loader.LISTED}"
# A changed text keeps its row, which attachments may name.
PUT_FILE = ("INSERT INTO files (file_id, chars, text) VALUES (?, CAST(? AS INTEGER), ?) "
            "ON CONFLICT (file_id) DO UPDATE SET chars = excluded.chars, text = excluded.text")
INDEX = "INSERT INTO files_fts (rowid, text) SELECT rowid, text FROM files WHERE file_id = ?"
NOT_WHOLE = ("DELETE FROM meta WHERE key = 'last_run_at'", [])
# Searches whose texts and scores a comparison looks at: the index is in step when they come out the same.
PROBE = "SELECT f.file_id, bm25(files_fts) AS score FROM files_fts JOIN files f ON f.rowid = files_fts.rowid WHERE files_fts MATCH ?"
PROBES = ("applicants", '"letter of intent"', "budget NOT research")
COLUMNS = ("opportunity_id", "position", "attachment_id", "source", "folder", "name", "description", "mime",
           "size_bytes", "created", "url", "status", "reason", "file_id", "chars")
LABEL_COLUMNS = {"folder_name": "TEXT", "created_at": "TEXT", "amendment": "INTEGER", "marked_up": "INTEGER NOT NULL DEFAULT 0",
                 "announcement_rank": "INTEGER", "page_state": "TEXT", "page_state_note": "TEXT", "replaced_by": "TEXT",
                 "replaced_by_url": "TEXT", "updated": "TEXT", "updated_at": "TEXT", "ocr_pages": "INTEGER"}
COLUMNS += tuple(LABEL_COLUMNS)
PUT_ROWS = f"INSERT INTO attachments ({', '.join(COLUMNS)}) SELECT {', '.join(f'value ->> {i}' for i in range(len(COLUMNS)))} FROM json_each(?)"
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
SITES = {"nih_guide": ({"grants.nih.gov"}, re.compile(r"/grants/guide/.+", re.I)),
         # A retired program's link ends on a general page; those have fewer path parts.
         "nsf": ({"www.nsf.gov", "nsf.gov"}, re.compile(r"/[^/]+/[^/]+/[^/]+"))}
MIN_PAGE_CHARS = 500
SAMPLE = 5  # bundles --check opens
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
                            if len(data) > attachment_reader.MAX_FILE_BYTES:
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


# --- Text -------------------------------------------------------------------------


def without_page_ends(text: str) -> str:
    """A followed page without the site's own footer and share buttons."""
    text = re.sub(r"\s*\nWeekly TOC for this Announcement\s.{0,400}\Z", "", text, flags=re.S)
    return re.sub(r"\n+Share\nShare on Facebook\s*Share on X \(formerly known as Twitter\)\s*Share on LinkedIn\s*Email(?=\s|\Z)", "", text).strip()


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
    """(text, the reader's status) of one document."""
    read = attachment_reader.read(data, name, SOURCE.name)
    return read.text, read.status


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
    name = attachment_reader.named(name, data)
    ext = Path(name).suffix.lower()
    if attachment_reader.is_html(data, ext) and len(data) < 5000:
        text, _title, refresh = attachment_reader.read_html(data)
        if refresh and len(text) < 200:
            return {"status": "pointer", "reason": "points_to_other_site", "link": refresh}
    skipped: list[dict] = []
    members = attachment_reader.unpack(data, name, skipped=skipped)
    if len(members) == 1 and members[0][0] == name:
        text, status = read_one(data, name)
        if text:
            return {"status": "text", "text": text}
        kind, reason, again = without_text(status, data)
        return {"status": kind, "reason": reason, "again": again}
    # A zip or PDF portfolio: one text, each document under its name, and what was not read said.
    parts, found = [], False
    for member, content in members:
        text, status = read_one(content, attachment_reader.named(member, content))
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
    return TYPES.get(attachment_reader.plausible_ext(name), kind or None) if kind in ("", "application/octet-stream") else kind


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
    return READERS.get(attachment_reader.plausible_ext(name), 1)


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
                           (len(text), text.count(attachment_reader.OCR_PAGE), file_id))
        return len(text)

    def text_of(self, file_id: str | None, reader: int = 0) -> str | None:
        """The text held for these bytes, when this reader or a newer one made it."""
        row = self.state.execute("SELECT text_gz FROM files WHERE file_id = ? AND reader >= ?", (file_id, reader)).fetchone()
        return gzip.decompress(row[0]).decode() if row else None

    def is_current(self, row: dict, reader: int) -> bool:
        """Whether what is held of a file or page would not come out differently now."""
        if row["status"] == "text":
            return self.state.execute("SELECT 1 FROM files WHERE file_id = ? AND reader >= ?", (row["file_id"], reader)).fetchone() is not None
        return row["status"] == "pointer" or row["version"] == f"{EXTRACTOR_VERSION}.{reader}"

    def outcome(self, read: dict, reader: int, file_id: str | None = None) -> dict:
        """The columns a reading fills in."""
        row = {"status": read["status"], "reason": read.get("reason"), "file_id": None, "chars": None, "ocr_pages": None, "link": read.get("link"),
               "pending": int(bool(read.get("again"))), "version": f"{EXTRACTOR_VERSION}.{reader}", "read_at": iso(self.now())}
        if read["status"] == "text":
            row |= {"file_id": file_id, "chars": self.keep_text(file_id, read["text"], reader), "reason": None}
            row["ocr_pages"] = read["text"].count(attachment_reader.OCR_PAGE)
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
        ext = attachment_reader.plausible_ext(row["name"])
        if ext in attachment_reader.SKIP_EXTS:
            return row | self.outcome({"status": "skipped", "reason": without_text(f"unsupported_ext:{ext}", b"")[1]}, reader)
        if (row["size_bytes"] or 0) > attachment_reader.MAX_FILE_BYTES:
            return row | self.outcome({"status": "skipped", "reason": "too_large"}, reader)
        answer = self.web.request("GET", DOWNLOAD_URL.format(row["attachment_id"]))
        data = answer[2] if answer and answer[0] == 200 else None
        if data is not None and len(data) > attachment_reader.MAX_FILE_BYTES:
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
            text, title, _refresh = attachment_reader.read_html(data, page=True)
            text = without_page_ends(attachment_reader.clean_text(text, SOURCE))
            if len(text) < MIN_PAGE_CHARS or re.search(r"page not found|access denied", title, re.I):
                return {"reason": "page_not_read"}
            return {"url": url, "title": title.split(" | NSF")[0], "text": text, "size": len(data),
                    "file_id": hashlib.sha256(data).hexdigest(), "state": page_state(attachment_reader.decode_text_bytes(data), text, url)}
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
        if reader < now if status == "text" else version != f"{EXTRACTOR_VERSION}.{now}":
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


# --- The D1 copy ------------------------------------------------------------------


class Served:
    """The served file as the D1 copy is to hold it: what is in it, by file and by opportunity, each with a hash."""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        meta = dict(db.execute("SELECT key, value FROM meta"))
        if meta.get("schema_version") != SCHEMA_VERSION or not meta.get("last_run_at"):
            raise Refused("the served file is not of this release; the next run builds a new one")
        self.read_at = meta["last_run_at"]
        self.files: dict[str, str] = {}
        self.bytes: dict[str, int] = {}
        for file_id, chars, text in db.execute("SELECT file_id, chars, text FROM files ORDER BY file_id"):
            self.files[file_id] = hashlib.sha256(f"{chars}\n{text}".encode()).hexdigest()[:32]
            self.bytes[file_id] = len(text.encode())
        self.rows: dict[int, list[tuple]] = {}
        for row in db.execute(f"SELECT {', '.join(COLUMNS)} FROM attachments ORDER BY opportunity_id, position"):
            self.rows.setdefault(row[0], []).append(row)
        self.opportunities = {number: hashlib.sha256(loader.compact([COLUMNS, rows]).encode()).hexdigest()[:32] for number, rows in self.rows.items()}


@contextlib.contextmanager
def served_copy(path: Path):
    """The served file as it is now, for the whole block."""
    if not path.exists():
        raise Refused("no run has finished yet")
    with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None, timeout=30)) as db:
        db.execute("BEGIN")
        yield Served(db)


def statements_of(schema: str) -> list[str]:
    return [" ".join(sql.split()) for sql in re.sub(r"--[^\n]*", "", schema).split(";") if sql.strip()]


def copy_state(d1) -> str:
    """"ok", "unfinished" (its first load is not done), "empty", or "other": laid out by another release."""
    wanted = {re.search(r"TABLE (\w+)", sql)[1]: sql for sql in statements_of(SERVED_SCHEMA + SYNC_TABLES) if "TABLE" in sql}
    there = {name: " ".join(sql.split()) for name, sql in loader.d1_tables(d1).items() if name in wanted}
    if there != wanted:
        return "other" if there else "empty"
    return "ok" if d1.query("SELECT key FROM meta LIMIT 1") else "unfinished"


def copy_steps(served: Served, files: list[str], opportunities: list[int], gone_files: list[str], gone: list[int]):
    """(bytes, statements) for each thing to write. A text goes in before the rows that name it and out after them, and each
    step gives the same rows when it is done twice."""
    for file_id in files:
        chars, text = served.db.execute("SELECT chars, text FROM files WHERE file_id = ?", (file_id,)).fetchone()
        yield served.bytes[file_id], [
            (UNINDEX, [loader.compact([file_id])]),
            (PUT_FILE, [file_id, str(chars), text]),
            (INDEX, [file_id]),
            ("INSERT OR REPLACE INTO file_sync (file_id, hash) VALUES (?, ?)", [file_id, served.files[file_id]])]
    for start in range(0, len(opportunities), D1_OPPORTUNITIES):
        some = opportunities[start:start + D1_OPPORTUNITIES]
        rows = loader.compact([row for number in some for row in served.rows[number]])
        yield len(rows.encode()), [
            (f"DELETE FROM attachments WHERE opportunity_id IN {loader.LISTED}", [loader.compact(some)]),
            (PUT_ROWS, [rows]),
            ("INSERT OR REPLACE INTO opportunity_sync (opportunity_id, hash) SELECT value ->> 0, value ->> 1 FROM json_each(?)",
             [loader.compact([(number, served.opportunities[number]) for number in some])])]
    for start in range(0, len(gone), D1_OPPORTUNITIES):
        ids = loader.compact(gone[start:start + D1_OPPORTUNITIES])
        yield len(ids), [(f"DELETE FROM {table} WHERE opportunity_id IN {loader.LISTED}", [ids]) for table in ("attachments", "opportunity_sync")]
    for file_id in gone_files:
        ids = loader.compact([file_id])
        yield len(ids), [(UNINDEX, [ids]), *((f"DELETE FROM {table} WHERE file_id IN {loader.LISTED}", [ids]) for table in ("files", "file_sync"))]


def sync_copy(path: Path, d1, *, first: bool = False, large: bool = False, again: bool = False) -> str:
    """Make the D1 copy match the served file, from nothing when `again`. Returns when the texts both then hold were read."""
    started = time.monotonic()
    with served_copy(path) as served:
        state = "other" if again else copy_state(d1)
        if state != "ok" and not first:
            raise Refused("D1 has no finished load; run once with --d1-load" if state != "other" else
                          "D1 is laid out by another release; run once with --d1-load, which fills it again")
        if state in ("empty", "other"):
            # The rows that name a text go before the texts.
            d1.run([(f"DROP TABLE IF EXISTS {table}", []) for table in ("attachments", "files_fts", "files", "meta", "file_sync", "opportunity_sync")]
                   + [(sql, []) for sql in statements_of(SERVED_SCHEMA + SYNC_TABLES)])
            log("D1: made the tables")
        held = {row["file_id"]: row["hash"] for row in d1.query("SELECT file_id, hash FROM file_sync")}
        held_rows = {row["opportunity_id"]: row["hash"] for row in d1.query("SELECT opportunity_id, hash FROM opportunity_sync")}
        files = [file_id for file_id, value in served.files.items() if held.get(file_id) != value]
        opportunities = [number for number, value in served.opportunities.items() if held_rows.get(number) != value]
        gone_files, gone = sorted(held.keys() - served.files.keys()), sorted(held_rows.keys() - served.opportunities.keys())
        changed = [file_id for file_id in files if file_id in held]
        if too_large := [file_id for file_id in files if served.bytes[file_id] > loader.VALUE_BYTES]:
            raise Refused(f"{len(too_large):,} texts are too large for D1 (such as {too_large[0]}); nothing written")
        # An opportunity's old rows are counted as as many as its new ones; of a removed one the number is not known here.
        rows = sum(len(served.rows[number]) * (2 if number in held_rows else 1) for number in opportunities)
        estimate = 4 * (len(files) + len(gone_files)) + 3 * rows + len(opportunities) + 10 * len(gone)
        log(f"D1: {len(files) - len(changed):,} texts to add, {len(changed):,} to change, {len(gone_files):,} to remove; the attachments of "
            f"{len(opportunities):,} opportunities to write, of {len(gone):,} to remove; about {estimate:,} rows to write")
        unusual = large or state != "ok"
        cap = D1_FIRST_MAX_ROWS if unusual else D1_MAX_ROWS
        if not unusual and len(files) + len(gone_files) > D1_MAX_FILES:
            raise Refused(f"{len(files) + len(gone_files):,} texts would change in D1, over the limit of {D1_MAX_FILES:,}; nothing written. "
                          "If that is right, run once with --allow-large")
        if estimate > cap:
            raise Refused(f"about {estimate:,} rows would be written to D1, over the limit of {cap:,}; nothing written. "
                          "If that is right, run once with --allow-large")
        before, batches, shown = d1.written, 0, time.monotonic()
        pending: list = []
        size = 0
        for length, statements in copy_steps(served, files, opportunities, gone_files, gone):
            if pending and (size + length > loader.BATCH_BYTES or len(pending) + len(statements) > D1_STATEMENTS):
                # More than one transaction: from the first to the last the copy says of itself that it cannot be searched.
                d1.run(pending if batches else [NOT_WHOLE, *pending])
                batches, pending, size = batches + 1, [], 0
                if d1.written - before > cap:
                    raise Refused(f"{d1.written - before:,} rows written to D1, over the limit of {cap:,}; stopped, what is written stays, "
                                  "and the next run goes on from there")
                if time.monotonic() - shown > 10:
                    shown = time.monotonic()
                    log(f"D1: {batches:,} batches, {d1.written - before:,} rows written")
            pending += statements
            size += length
        # Last, with the last rows: last_run_at is what makes the copy whole again.
        pending += loader.table_changes(d1, served.db, "meta", ("key", "value"), 1)
        if pending:
            d1.run(pending)
        if first:
            d1.query("ANALYZE")  # the query planner's statistics, which the served file has too
        if problems := copy_differences(d1, served):
            raise loader.D1Error("D1 does not match the served file: " + "; ".join(problems))
    log(f"{copy_line(served)}, {d1.written:,} rows written, {time.monotonic() - started:.0f} s")
    return served.read_at


def copy_line(served: Served) -> str:
    return f"D1 matches: read {served.read_at}, {len(served.files):,} texts, {sum(map(len, served.rows.values())):,} attachments of {len(served.rows):,} opportunities"


def copy_differences(d1, served: Served) -> list[str]:
    """What differs between D1 and the served file, from the rows themselves and not only from the hashes kept there; empty when they match."""
    if (state := copy_state(d1)) != "ok":
        return ["laid out by another release" if state == "other" else "no finished load"]
    out = []

    def compare(what: str, ours: dict, theirs: dict) -> None:
        for how, ids in (("missing", ours.keys() - theirs.keys()), ("extra", theirs.keys() - ours.keys()),
                         ("different", {one for one in ours.keys() & theirs.keys() if ours[one] != theirs[one]})):
            if ids:
                out.append(f"{len(ids):,} {what} {how} (such as {', '.join(map(str, sorted(ids)[:3]))})")

    def pages(sql: str, start: list[str], after):
        """Every row of a query that goes on from the last one it gave."""
        while rows := d1.query(sql, *start):
            yield from rows
            start = after(rows[-1])

    compare("texts by hash", served.files, {row["file_id"]: row["hash"] for row in d1.query("SELECT file_id, hash FROM file_sync")})
    lengths = "SELECT file_id, chars, length(text) AS length FROM files"
    compare("texts", {row[0]: row[1:] for row in served.db.execute(lengths)},
            {row["file_id"]: (row["chars"], row["length"]) for row in
             pages(f"{lengths} WHERE file_id > ? ORDER BY file_id LIMIT 300", [""], lambda row: [row["file_id"]])})
    theirs: dict[int, list[tuple]] = {}
    for row in pages(f"SELECT {', '.join(COLUMNS)} FROM attachments WHERE (opportunity_id, position) > (CAST(? AS INTEGER), CAST(? AS INTEGER)) "
                     "ORDER BY opportunity_id, position LIMIT 1000", ["-1", "-1"], lambda row: [str(row["opportunity_id"]), str(row["position"])]):
        theirs.setdefault(row["opportunity_id"], []).append(tuple(row[name] for name in COLUMNS))
    compare("opportunities' attachments", served.rows, theirs)
    indexed = d1.query("SELECT count(*) AS n FROM files_fts_docsize")[0]["n"]
    if indexed != len(served.files):
        out.append(f"{indexed:,} texts in the search index, the served file {len(served.files):,}")
    for words in PROBES:
        ours = dict(served.db.execute(PROBE, (words,)))
        found = {row["file_id"]: row["score"] for row in d1.query(PROBE, words)}
        if ours.keys() != found.keys() or not all(math.isclose(ours[one], found[one], rel_tol=1e-6) for one in ours):
            out.append(f"a search for {words} finds {len(found):,} texts, in the served file {len(ours):,}" if ours.keys() != found.keys()
                       else f"a search for {words} ranks its texts otherwise")
    if changes := loader.table_changes(d1, served.db, "meta", ("key", "value"), 1):
        out.append(f"meta: {len(changes)} rows differ")
    return out


def d1_step(path: Path, folder: Path, connect, **how) -> int:
    """sync_copy as the last step of a run, whatever became of the rest of it: the served file and the bundles are in place by
    then and stay so. copy-health.py reads d1-status.json."""
    return EXIT_D1 if loader.noted_step(folder / "d1-status.json", "last_run_at", lambda: sync_copy(path, connect(), **how)) else 0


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


def check(args, folder: Path, served: Path, store, now=now_utc, d1=None) -> int:
    """--check: the served file and the bucket against the state, and with d1() the D1 copy against the served file. Writes nothing."""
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
        return compare(folder, served, store, now(), d1)


def compare(folder: Path, served: Path, store, now: dt.datetime, d1=None) -> int:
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
    if d1:
        try:
            with served_copy(served) as held:
                found = copy_differences(d1(), held)
                problems += [f"D1: {problem}" for problem in found]
                if not found:
                    log(copy_line(held))
        except (Refused, loader.D1Error) as error:
            problems.append(f"D1: {error}")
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
    parser.add_argument("--allow-large", action="store_true", help="accept losing much at once, and writing much to D1")
    parser.add_argument("--d1", action="store_true", help="then write what changed to the D1 copy; with --check, compare it too")
    only = parser.add_mutually_exclusive_group()
    only.add_argument("--dry-run", action="store_true", help="say what would be done, without requests")
    only.add_argument("--check", action="store_true", help="only compare the served file and R2 with the state")
    only.add_argument("--d1-load", action="store_true", help="only fill an empty D1 database from the served file; resumes")
    only.add_argument("--create-bucket", action="store_true", help="only make the R2 bucket")
    args = parser.parse_args(argv)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    args.db = args.db.absolute()
    folder = args.state or args.db.parent.parent / "attachments"
    served = args.db.with_name(SERVED_NAME)
    with httpx.Client(timeout=60.0) as cloud, httpx.Client(timeout=60.0, headers={"User-Agent": USER_AGENT}) as client:
        def store():
            return Folder(args.r2_dir) if args.r2_dir else Bucket(args.credentials, cloud)

        def copy():
            return loader.D1(D1_ID)

        if args.create_bucket:
            return 0 if Bucket(args.credentials, cloud).create() else 1
        if args.check:
            return check(args, folder, served, store, d1=copy if args.d1 else None)
        folder.mkdir(exist_ok=True)
        with only_run(folder):
            if args.d1_load:
                return d1_step(served, folder, copy, first=True, large=args.allow_large, again=args.full)
            code = sync(args, folder, served, Web(client), store)
            # Also after a run that failed or had nothing to do: D1 may still be behind the served file.
            behind = d1_step(served, folder, copy, large=args.allow_large) if args.d1 and not args.dry_run else 0
            return code or behind


if __name__ == "__main__":
    sys.exit(main())
