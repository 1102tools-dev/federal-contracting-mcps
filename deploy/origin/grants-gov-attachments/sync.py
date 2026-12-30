#!/usr/bin/env python3
"""Fetch the text of Grants.gov attachments for the hosted Grants.gov server.

Runs after the daily load (grants-gov-attachments-sync.timer), never when someone asks a question. For every
open (posted) and forecasted opportunity in the server's copy of Grants.gov's daily file it lists the
attachments through Grants.gov's public API, reads the new or changed ones, and builds one SQLite file with
their text and a whole-word index. The file is built beside the live one and renamed into place, so readers
only ever see a complete one. Then each opportunity's bundle goes to R2, the second copy.

    sync.py --db DIR/grants-gov.sqlite     one run
    ... --dry-run          say what would be listed and removed; no requests, nothing written
    ... --check            compare the served file and R2 with what this job holds; exit 1 when they differ
    ... --full             list every open and forecasted opportunity again (done by itself once a week)
    ... --limit N          list at most N opportunities, then publish what is held
    ... --ids 1,2,3        list only these
    ... --create-bucket    make the R2 bucket if it is not there, and check it can be read
    ... --r2-dir DIR       write the bundles to this folder instead of R2
    ... --allow-large      one run without the guards against losing much at once

What is listed: opportunities that are new, whose last-updated date in the daily file moved, that were last
listed on the very day they were updated (a file can be added after the listing), that have a file to try
again, or that have no row although their link is one to follow. Of what is listed, only attachments with a new id, size or date are downloaded. A download is held in
memory and dropped once its text is out. The same bytes in several opportunities are stored once.

Text goes when its attachment goes, and everything of an opportunity goes when Grants.gov archives it or it
leaves the daily file. A closed one keeps its text until then, and is not asked about again.

Pointers: NIH's small redirect files are followed to the NIH Guide page. An opportunity without files is
followed to the NIH Guide page it links to, or, for the National Science Foundation's, to the nsf.gov page. Both sites' robots.txt is respected. A page that
cannot be read stays a pointer with its link. No other link is followed.

At most one request a second. MAX_429 answers of 429 in a row from Grants.gov, or MAX_FAILURES failures in a
row, stop the run; from another site they end only what is asked of that site. A stopped run changes nothing
that is served, and the next one goes on from where it stopped. No requests during the daily load (QUIET).

Text extraction, OCR and their limits are the SAM.gov attachments job's, imported from it. The index's
tokenizer comes from the Grants.gov loader. State, in <copy>/attachments/: state.sqlite, status.json (read by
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
import json
import os
import re
import shutil
import signal
import sqlite3
import sys
import time
from collections import Counter
from html.parser import HTMLParser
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
# Files that were not fully read are read again once when this changes.
VERSION = f"{sam.EXTRACTOR_VERSION}.1"

SCHEMA_VERSION = "1"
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
# What this job keeps besides: the link a pointer names, whether to try again, and which extractor read it when.
PRIVATE = ("link", "pending", "version", "read_at")
STATE_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS files (file_id TEXT PRIMARY KEY, chars INTEGER NOT NULL, text_gz BLOB NOT NULL);
{ATTACHMENTS_TABLE.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS").replace(
    "  PRIMARY KEY", "  link TEXT, pending INTEGER NOT NULL DEFAULT 0, version TEXT, read_at TEXT," + chr(10) + "  PRIMARY KEY")}
CREATE TABLE IF NOT EXISTS opportunities (
  id INTEGER PRIMARY KEY, last_updated TEXT, link TEXT, listed_at TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, next_try_at TEXT);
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
        elif tag == "main":
            self.in_main += 1
        elif tag == "pre":
            self.in_pre += 1
        elif tag in self.CELLS:
            self.add("\x1f")
        if tag in self.BLOCKS:
            self.add("\n")

    def handle_startendtag(self, tag, attrs):
        if tag not in self.drop:  # <script/> has no end to wait for
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in self.dropping:
            while self.dropping.pop() != tag:
                pass
        elif tag == "main":
            self.in_main = max(0, self.in_main - 1)
        elif tag == "pre":
            self.in_pre = max(0, self.in_pre - 1)
        if tag in self.BLOCKS:
            self.add("\n")

    def handle_data(self, data):
        if self.dropping == ["title"]:
            self.title.append(data)
        self.add(re.sub(r"[^\S\n]+" if self.in_pre else r"\s+", " ", data))


def _tidy(parts: list[str]) -> str:
    lines = []
    for raw in "".join(parts).replace("\xa0", " ").split("\n"):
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


def clean_text(text: str) -> str:
    text = sam.strip_nul(text).encode("utf-8", "replace").decode("utf-8")
    return text.replace("open original on SAM.gov", "open the original on Grants.gov").replace(
        "Open the original on SAM.gov", "Open the original on Grants.gov").strip()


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
    return "no_text", "fillable_form" if status == "fillable_form" else "no_text_found", False


def read_one(data: bytes, name: str) -> tuple[str, str]:
    """(text, the extractor's status) of one document."""
    if is_html(data, sam.plausible_ext(name)):
        return clean_text(read_html(data)[0]), "ok"
    text, _pages, _scanned, status = sam.extract_text_from_bytes(data, name)
    # A file without text can still carry the extractor's note about it, which is not its text. Nor is the
    # message a fillable form (SF-424B among them) shows a reader that cannot open it.
    if len(text or "") < 600 and "requires Adobe Reader" in (text or ""):
        return "", "fillable_form"
    # "needs_ocr" also marks a file whose few words are all it has; page markers and notes are not words.
    if status == sam.NO_TEXT_STATUS or (status == "needs_ocr" and not re.sub(r"(?m)^--- .* ---$", "", text or "").strip()):
        return "", status
    return clean_text(text or ""), status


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
            found.append(((rank, int(folder.get("id") or 0), number), {
                "attachment_id": str(number), "source": "grants_gov", "folder": kind,
                "name": loader.line(item.get("fileName")) or f"Attachment {number}",
                "description": loader.line(item.get("fileDescription")),
                "mime": (item.get("mimeType") or "").split(";")[0].strip().lower() or None,
                "size_bytes": size if isinstance(size, int) else None,
                "created": listed_date(item.get("createdDate")), "url": DOWNLOAD_URL.format(number)}))
    return [row for _, row in sorted(found, key=lambda pair: pair[0])]


class Run:
    def __init__(self, state: sqlite3.Connection, web: Web, now=now_utc):
        self.state, self.web, self.now = state, web, now
        self.pages: dict[str, dict] = {}  # by link: what this run read
        self.stats: Counter = Counter()

    # Text already held for these bytes; stored on first sight.
    def keep_text(self, file_id: str, text: str) -> int:
        self.state.execute("INSERT OR IGNORE INTO files VALUES (?, ?, ?)",
                           (file_id, len(text), gzip.compress(text.encode(), mtime=0)))
        return self.state.execute("SELECT chars FROM files WHERE file_id = ?", (file_id,)).fetchone()[0]

    def text_of(self, file_id: str | None) -> str | None:
        row = self.state.execute("SELECT text_gz FROM files WHERE file_id = ?", (file_id,)).fetchone()
        return gzip.decompress(row[0]).decode() if row else None

    def outcome(self, read: dict, file_id: str | None = None) -> dict:
        """The columns a reading fills in."""
        row = {"status": read["status"], "reason": read.get("reason"), "file_id": None, "chars": None,
               "link": read.get("link"), "pending": int(bool(read.get("again"))), "version": VERSION, "read_at": iso(self.now())}
        if read["status"] == "text":
            row |= {"file_id": file_id, "chars": self.keep_text(file_id, read["text"]), "reason": None}
        return row

    def read_attachment(self, row: dict, prior: dict | None, last_try: bool) -> dict:
        """row with its outcome: the prior one while nothing changed, else from a download."""
        same = prior and (prior["size_bytes"], prior["created"]) == (row["size_bytes"], row["created"])
        if same and not prior["pending"] and (prior["status"] in ("text", "pointer") or prior["version"] == VERSION) \
                and prior["reason"] != "download_failed":
            return row | {key: prior[key] for key in ("status", "reason", "file_id", "chars", "url", *PRIVATE)}
        ext = sam.plausible_ext(row["name"])
        if ext in sam.SKIP_EXTS:
            return row | self.outcome({"status": "skipped", "reason": without_text(f"unsupported_ext:{ext}", b"")[1]})
        if (row["size_bytes"] or 0) > sam.MAX_FILE_BYTES:
            return row | self.outcome({"status": "skipped", "reason": "too_large"})
        answer = self.web.request("GET", DOWNLOAD_URL.format(row["attachment_id"]))
        data = answer[2] if answer and answer[0] == 200 else None
        if data is not None and len(data) > sam.MAX_FILE_BYTES:
            return row | self.outcome({"status": "skipped", "reason": "too_large"})
        if data is None or (row["size_bytes"] is not None and len(data) != row["size_bytes"]):
            self.stats["downloads_failed"] += 1
            log(f"attachment {row['attachment_id']}: not downloaded ("
                + (f"HTTP {answer[0]}, {len(answer[2]):,} of {row['size_bytes']} bytes" if answer else "no answer") + ")")
            if prior and prior["status"] == "text" and not last_try:
                return {key: prior[key] for key in (*COLUMNS, *PRIVATE)} | {"pending": 1}
            return row | self.outcome({"status": "failed", "reason": "download_failed", "again": not last_try})
        self.stats["downloads"] += 1
        self.stats["bytes"] += len(data)
        file_id = hashlib.sha256(data).hexdigest()
        if (held := self.text_of(file_id)) is not None:
            self.stats["texts_reused"] += 1
            return row | self.outcome({"status": "text", "text": held}, file_id)
        read = read_file(data, row["name"])
        if last_try:
            read["again"] = False
        done = row | self.outcome(read, file_id)
        if done["status"] == "pointer":
            done["link"] = urljoin(row["url"], done["link"])
            if not self.site_of(done["link"], "nih_guide"):
                done["url"] = done["link"]  # not followed: the link itself is what a reader can open
        return done

    @staticmethod
    def site_of(link: str, source: str) -> bool:
        hosts, path = SITES[source]
        parts = urlsplit(link)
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
            if len(text) < MIN_PAGE_CHARS or re.search(r"page not found|access denied", title, re.I):
                return {"reason": "page_not_read"}
            return {"url": url, "title": title.split(" | NSF")[0], "text": clean_text(text), "size": len(data),
                    "file_id": hashlib.sha256(data).hexdigest()}
        return {"reason": "page_not_read"}

    def read_page(self, link: str, source: str, number: str, prior: dict | None, last_try: bool) -> dict:
        """The row of a followed page. Text read before stays while the page cannot be read for now."""
        kept = {key: prior[key] for key in (*COLUMNS, *PRIVATE)} if prior and prior["link"] == link and prior["status"] == "text" else None
        if kept and not kept["pending"] and parse_iso(kept["read_at"]) > self.now() - dt.timedelta(hours=PAGE_FRESH_HOURS):
            return kept
        page = self.pages.get(link)
        if page is None:
            page = self.pages[link] = self.fetch_page(link, source)
            self.stats["pages_read" if "text" in page else "pages_not_read"] += 1
        row = {"attachment_id": link, "source": source, "folder": None, "description": None, "mime": "text/html", "size_bytes": None,
               "created": None, "url": link, "name": f"{'NIH Guide' if source == 'nih_guide' else 'NSF'} page for {number}"}
        if "text" not in page:
            if kept and page.get("again") and not last_try:
                return kept | {"pending": 1}
            return row | self.outcome({"status": "pointer", "reason": page["reason"], "again": page.get("again") and not last_try}) | {"link": link}
        file_id = page["file_id"]
        if kept and self.text_of(kept["file_id"]) == page["text"]:
            file_id = kept["file_id"]  # only the page's own markup moved
        return row | {"attachment_id": page["url"], "url": page["url"], "name": page["title"] or row["name"], "size_bytes": page["size"]} \
            | self.outcome({"status": "text", "text": page["text"]}, file_id) | {"link": link}

    def opportunity(self, wanted: dict) -> bool:
        """List one opportunity and store its rows. False when Grants.gov gave no proper listing."""
        number = wanted["id"]
        answer = self.web.request("POST", LISTING_URL, body={"opportunityId": number})
        try:
            if answer is None or answer[0] != 200:
                raise ValueError(f"HTTP {answer[0]}" if answer else "no answer")
            files = listed_files(number, json.loads(answer[2]))
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            self.stats["listings_failed"] += 1
            log(f"opportunity {number}: not listed ({type(error).__name__}: {error})")
            with self.state:  # one that is not held yet stays new, so it is due anyway
                self.state.execute("UPDATE opportunities SET next_try_at = ? WHERE id = ?", (iso(self.now()), number))
            return False
        self.stats["listed"] += 1
        cursor = self.state.cursor()
        cursor.row_factory = sqlite3.Row
        held = cursor.execute("SELECT attempts FROM opportunities WHERE id = ?", (number,)).fetchone()
        prior = {(row["source"], row["attachment_id"] if row["source"] == "grants_gov" else row["link"]): dict(row)
                 for row in cursor.execute("SELECT * FROM attachments WHERE opportunity_id = ?", (number,))}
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
        again = any(row["pending"] for row in rows)
        attempts = attempts + 1 if again else 0
        next_try = iso(self.now() + dt.timedelta(hours=RETRY_HOURS * attempts)) if again else None
        keys = (*COLUMNS, *PRIVATE)
        self.state.execute("DELETE FROM attachments WHERE opportunity_id = ?", (number,))
        self.state.executemany(f"INSERT INTO attachments ({', '.join(keys)}) VALUES ({', '.join('?' * len(keys))})",
                               [tuple((row | {"opportunity_id": number, "position": i})[key] for key in keys) for i, row in enumerate(rows)])
        self.state.execute("INSERT OR REPLACE INTO opportunities VALUES (?, ?, ?, ?, ?, ?)",
                           (number, wanted["last_updated"], link, iso(self.now()), attempts, next_try))
        self.state.commit()
        return True


# --- What to do -------------------------------------------------------------------


def open_state(folder: Path) -> sqlite3.Connection:
    state = sqlite3.connect(folder / "state.sqlite", timeout=30)
    state.executescript(STATE_SCHEMA)
    return state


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
    todo = []
    for number, one in wanted.items():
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
            elif full_since and listed_at < full_since:
                why = "full"
            elif updated and updated >= parse_iso(listed_at).astimezone(EASTERN).date().isoformat():
                why = "recheck"
            else:
                continue
        todo.append(one | {"why": why})
    order = ("changed", "new", "retry", "link", "recheck", "full")
    return sorted(todo, key=lambda one: order.index(one["why"])), sorted(set(held) - kept)


def remove(state: sqlite3.Connection, gone: list[int]) -> None:
    with state:
        for table, column in (("attachments", "opportunity_id"), ("opportunities", "id")):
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


def sync(args, folder: Path, served: Path, web: Web, store, now=now_utc) -> int:
    """A run: list, read, publish, copy to R2. store() opens the bucket."""
    started, clock = now(), time.monotonic()
    before = read_status(folder)
    status = {key: before.get(key) for key in ("last_ok_at", "daily_file_date", "opportunities", "opportunities_with_text", "files_with_text")}
    status |= {"ok": False, "partial": False, "last_run_at": iso(started), "problems": []}
    stats: Counter = Counter()
    state = open_state(folder)
    try:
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
        held = state.execute("SELECT count(*) FROM opportunities").fetchone()[0]
        if len(gone) > max(MIN_GUARD, held * MAX_REMOVED) and not args.allow_large:
            raise Refused(f"{len(gone):,} of {held:,} opportunities would be removed; if that is right, run once with --allow-large")
        remove(state, gone)
        if not (args.limit or args.ids):
            set_meta(state, "full_since", full_since)  # a run that is stopped goes on with the same one
        run = Run(state, web, now)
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
        failed = run.stats["listings_failed"]
        if failed > max(10, len(cut) * MAX_LISTINGS_FAILED) or failed == len(cut) >= 5:
            raise Refused(f"{failed:,} of {len(cut):,} listings did not come back")
        if not partial and full_since:
            set_meta(state, "last_full_listing_at", full_since)
            set_meta(state, "full_since", None)
        with state:
            state.execute("DELETE FROM files WHERE file_id NOT IN (SELECT file_id FROM attachments WHERE file_id IS NOT NULL)")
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
    except (Stop, Refused, OSError, sqlite3.Error, httpx.HTTPError, ValueError, KeyError) as error:
        log(f"FAILED: {type(error).__name__}: {error}")
        status["problems"].append(f"{type(error).__name__}: {error}")
    finally:
        state.close()
    status["ok"] = not status["problems"]
    if status["ok"]:
        status["last_ok_at"] = iso(now())
    status["stats"] = dict(stats)
    status["seconds"] = round(time.monotonic() - clock)
    try:
        public = {"last_run_at": status["last_run_at"], "last_run_ok": status["ok"], "opportunities": status["opportunities"],
                  "files_with_text": status["files_with_text"], "daily_file_date": status["daily_file_date"]}
        if not store().put("_status.json", json.dumps(public).encode(), "application/json"):
            raise OSError("not written")
    except (Refused, OSError, httpx.HTTPError) as error:
        status["ok"] = False
        status["problems"].append(f"R2 _status.json: {error}")
    write_status(folder, status)
    log(f"{'done' if status['ok'] else 'NOT OK'}: {json.dumps(status['stats'])}, {status['seconds']} s")
    return 0 if status["ok"] else EXIT_UNHEALTHY


def check(args, folder: Path, served: Path, store) -> int:
    """--check: the served file and the bucket against the state."""
    if not (folder / "state.sqlite").exists() or not served.exists():
        log("no run has finished yet")
        return 1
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
