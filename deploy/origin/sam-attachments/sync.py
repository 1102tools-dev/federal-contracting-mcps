#!/usr/bin/env python3
"""
SAM.gov Active Attachments -> Cloudflare R2 Extractor (Origin server).
Streams active SAM.gov attachments into RAM (/tmp), extracts text (PDF/DOCX/DOC/XLSX/XLS/PPTX/RTF/TXT/ZIP),
gzips one JSON bundle per notice directly to Cloudflare R2. The files themselves are kept as long as their text
when the unit names a folder for them (Originals), else dropped once read.
After the newly posted notices, a retry queue re-reads stale files and finishes time-limited notices
(see README.md, "Retry queue"). PDF, Word, Excel and RTF files are read by attachment_reader.py, beside this file.

Run by sam-attachments-sync.timer (every 4 hours) as sam-attachments-sync.service; see README.md.
Data (state.sqlite, .env, status.json, sync.lock) lives in $SAM_ATTACHMENTS_DIR
(default /var/lib/sam-attachments, a link to the folder on the USB disk).

status.json (also uploaded to R2 as _status.json, read by /api/explorer/attachments-status and the
hosted health check) says ok:false, and the run exits 3, when:
  - the run hit the 429 circuit breaker or an R2 upload failed (as before);
  - the run processed changed notices (new or changed attachment links) but uploaded none of them:
    every link failed in a way counted as transient, as when S3 started refusing HEAD (2026-12-17);
  - the newest posted_date among extracted notices is more than MAX_POSTED_LAG_DAYS behind, not
    counting weekends and federal holidays: no newly posted notice has been extracted, for any reason (SAM search
    stopped returning resourceLinks, ...).
A crash also writes ok:false and exits non-zero. Either way the unit fails and origin-copy-check alerts.
"""
import argparse
import fcntl
import functools
import gzip
import hashlib
import importlib.util
import io
import json
import multiprocessing
import os
import random
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
import unicodedata
import zipfile
import zlib
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote

import pymupdf
import httpx
from docx import Document
import openpyxl

BASE_DIR = Path(os.environ.get("SAM_ATTACHMENTS_DIR", "/var/lib/sam-attachments"))
DB_PATH = BASE_DIR / "state.sqlite"
LOCK_PATH = BASE_DIR / "sync.lock"
SCRATCH_ROOT = Path("/tmp/sam-attachments-scratch")

MAX_FILE_BYTES = 100 * 1024 * 1024  # 100 MB safety ceiling per file
MAX_ZIP_DEPTH = 3
MAX_ZIP_UNCOMPRESSED = 300 * 1024 * 1024  # 300 MB zip-bomb guard
MAX_OCR_PAGES_PER_PDF = 200   # cap OCR per giant scanned PDF so blueprints don't stall
MAX_PARSE_SECONDS = 60       # hard per-file parser timeout for the text layer / non-PDF parsers
OCR_BUDGET_SECONDS = 90      # separate per-PDF OCR budget (runs AFTER text layer is captured)
OCR_PAGE_TIMEOUT = 20        # per-page tesseract deadline
TRANSIENT_STATUS_PREFIXES = ("parse_timeout", "worker_error")  # never cached in blobs
MAX_NOTICE_SECONDS = 180     # hard per-notice cap (3 min) so mega-RFPs never stall the queue
OCR_WORKERS = 8              # parallelize Tesseract across the Origin's 8 small cores (AllowedCPUs in its unit)
OCR_AVAILABLE = shutil.which("tesseract") is not None
MIN_REQUEST_INTERVAL = 0.33  # polite default ~2.3 req/sec + jitter for ongoing cron runs
MIN_API_QUOTA_RESERVE = 50   # stop cleanly if SAM_API_KEY remaining < 50
MAX_CONSECUTIVE_429 = 3      # circuit breaker to prevent 24h IP blocks
# A posted date D counts through the end of D (UTC): with 1, notices posted on the 16th must be
# followed by an extracted notice posted on the 17th before the 19th 00:00 UTC. Weekends and holidays don't count.
MAX_POSTED_LAG_DAYS = float(os.environ.get("SAM_ATTACHMENTS_MAX_POSTED_LAG_DAYS", "1"))
EXIT_UNHEALTHY = 3

# Stored on every extracted file (blobs.extractor_version and each bundle file's "extractor_version"). Files
# from an older extractor whose status says they were not fully read (empty, unreadable, partly read,
# placeholder-only, needs OCR, a type or real format the extractor now reads) go back on the retry queue
# once per version: raising this number re-queues them automatically. Clean "ok" files are not re-read.
#   1 (not stored): everything before 2026-12-21.
#   2: .doc/.xls/.pptx/.rtf, real-type detection of renamed files, OCR noise and progress labels, zip and
#      portfolio members listed when skipped, retry queue and resume after the per-notice time limit.
EXTRACTOR_VERSION = 2
# Word, Excel and RTF files are read by attachment_reader.py instead, which has its own number; a file of these kinds
# that an older reader read is read again once ("reader3" on the retry queue, reread_notice). "undo" puts back the text
# from before (from blobs_prev, so within PREVIOUS_DAYS), has the bundles rebuilt from it, and reads these kinds as
# before; it asks SAM.gov nothing.
REREAD_MODE = os.environ.get("SAM_ATTACHMENTS_REREAD", "on")
READERS = {} if REREAD_MODE == "undo" else dict.fromkeys((".docx", ".xlsx", ".xlsm", ".xls", ".rtf", ".doc"), 3)
REREAD = "reader3"  # why such a file is on the queue (blobs.requeue)
# PDFs, too, are read by attachment_reader.py. Struck-out wording stays in their text, with no note (Source.strikes there):
# on drawings that reader takes other lines for strikes. Of the PDFs an older reader read, only these are read again:
# the ones named as an amendment, a revision or a marked-up copy, and the ones whose text has a gap that it closes
# (blob_requeue_reason). They wait until no Word or Excel file is left to read again (reread_kind). "undo" does for PDFs
# what it does in REREAD_MODE for all kinds.
PDF_REREAD_MODE = os.environ.get("SAM_ATTACHMENTS_PDF_REREAD", "on")
PDF_READER = EXTRACTOR_VERSION if "undo" in (REREAD_MODE, PDF_REREAD_MODE) else 3
PDF_REREAD = "reader3_pdf"
REREADS = {REREAD: "word_excel", PDF_REREAD: "pdf_amendments"}  # in the order they are worked, never two at once
AMENDED_NAME = re.compile(r"amend|\bamd|_amd|\ba0{2,}\d|mod(ification)?[ _-]?\d|revis|red-?_? ?line|track(ed)?[ _-]*changes|mark(ed)?[ _-]?up|strike", re.I)
NEWEST_READER = max([EXTRACTOR_VERSION, PDF_READER, *READERS.values()])
WHOLE = {"ok", "ok_cut", "ok_ocr", "ok_ocr_noisy"}  # statuses of a file that was read; ok_cut says in its text what was left out
# What that reader does with struck-out and deleted wording in Word and RTF files: "leave_out" (a note at the top of the
# text says so) or "keep" (as any other wording, and no note). With "keep" the files whose text has the note are read again
# from the kept originals (repair_reread); going back changes only what is read from then on.
WORD_STRIKES = os.environ.get("SAM_ATTACHMENTS_WORD_STRIKES", "leave_out")
# Files read by that reader are looked at once more, without a download, when this number or WORD_STRIKES changes
# (repair_reread; blobs.reading holds both as they were for a file). 1: long workbooks that lost sheets, 2026-12-30.
REPAIR_REV = 1
READING = f"{REPAIR_REV}:{WORD_STRIKES}"
MAX_LOST_WORDS = 0.02  # of the older text's distinct words; a new reading that lacks more does not replace it (lost_wording)
MAX_LOST_PDF_WORDS = 0.02  # the same for PDFs
RETENTION_DAYS = 90
# The retry queue (notices with files to re-read, or links not read yet) runs after the newly posted
# notices, inside its own time budget, and asks SAM.gov's public pages (never the API key) at most about
# once a second (order: run_queue).
QUEUE_BUDGET_SECONDS = float(os.environ.get("SAM_ATTACHMENTS_QUEUE_BUDGET_SECONDS", "3600"))
QUEUE_REQUEST_INTERVAL = 1.0
QUEUE_RETRY_HOURS = 4          # a queued notice that made no progress waits this long times its attempts
MAX_QUEUE_IDLE_ATTEMPTS = 6    # runs in a row without progress before a notice leaves the queue
MAX_BLOB_ATTEMPTS = 3          # needs_ocr / ok_ocr_partial files are retried this often per extractor version
# One-time index of bundles extracted before the queue existed (which file is in which notice), read from
# R2 (Cloudflare, not SAM.gov), so their stale files can be queued; budgeted per run.
INDEX_BUDGET_SECONDS = float(os.environ.get("SAM_ATTACHMENTS_INDEX_BUDGET_SECONDS", "900"))
INDEX_REQUEST_INTERVAL = 0.3
FLAG_BUDGET_SECONDS = 300
SAM_PUBLIC_OPPS = "https://sam.gov/api/prod/opps"
QUEUE_QUIET_UTC = os.environ.get("SAM_ATTACHMENTS_QUEUE_QUIET_UTC", "")  # "10:15-11:30": the queue starts no notice then
RUN_HOURS = 4                  # between two runs (sam-attachments-sync.timer)
REREAD_PAUSE_RUNS = 3          # runs without re-reading after SAM.gov throttled it
# Queued to be read or bundled again although it was finished; everything else queued is unfinished.
REREAD_SQL = "(COALESCE(reason, '') LIKE 'file:%' OR COALESCE(reason, '') = 'rebundle')"
PREVIOUS_DAYS = 30             # how long replaced text is kept in blobs_prev
# Corrections to text already stored (retouch): no download, and the text keeps its extractor_version. Each has its own
# switch. TEXT_REV is stored on every file whose text has been through them (blobs.text_rev and each bundle file's
# "text_rev"); raise it after adding or switching on a correction, and every file goes through them again.
TEXT_REV = 1
RETOUCH = {
    "coded_pages": True,     # a page of letter codes becomes the note the hosted server shows for it
    "joined_letters": True,  # the one character some fonts have for fi, ff and the like becomes its letters
    "symbols": True,         # bullets and boxes of symbol fonts
    "split_words": True,     # words a PDF splits at the end of a line
    "cut_marks": True,       # "truncated" on a sheet with few rows
    "hyphen_copies": True,   # a paragraph listed again only because its copy lacks a non-breaking hyphen
    "image_labels": True,    # a label on each page of a fully scanned file
}
# "undo" puts back the text from before the corrections (from blobs_prev, so within PREVIOUS_DAYS) and rebuilds the
# bundles, a part in each run; "on" starts the corrections again.
RETOUCH_MODE = os.environ.get("SAM_ATTACHMENTS_TEXT_FIXES", "on")
RETOUCH_BUDGET_SECONDS = 900   # of one run, correcting text and rebuilding bundles together
RETOUCH_LATEST_SECONDS = 9000  # after a run's start: a long run leaves this for the next one
REBUNDLE_INTERVAL = 0.3        # between uploads of rebuilt bundles
# Original files (class Originals). Both attachments jobs use these; each unit names its own folder and limit.
ORIGINALS_DIR = os.environ.get("ATTACHMENT_ORIGINALS_DIR", "")
ORIGINALS_CAP_BYTES = int(float(os.environ.get("ATTACHMENT_ORIGINALS_CAP_GB") or 0) * 1e9)
ORIGINALS_MIN_FREE = 0.20      # of the volume; below it none are added (the disk warning is at 15%)
ORIGINALS_GRACE_DAYS = 7       # one whose notice is not recorded yet (a failed upload) is not pruned before this
# A SAM search that ends this many notices short of its own total is an error, not a quiet success.
SEARCH_SHORTFALL_LIMIT = 25

SKIP_EXTS = {
    ".dwg", ".dxf", ".cad", ".tif", ".tiff", ".bmp", ".jpg", ".jpeg", ".png",
    ".gif", ".webp", ".mp4", ".mov", ".avi", ".mp3", ".wav", ".exe", ".dll",
    ".bin", ".iso", ".shp", ".kmz", ".kml", ".step", ".stp", ".iges", ".igs",
}
# A DOCX, XLSX or text file with no text (only images, or empty) is never "ok"; the hosted tool shows the same status.
NO_TEXT_STATUS = "no_text_extracted"
TEXT_EXTS = {".txt", ".csv", ".tsv", ".xml", ".json", ".md", ".htm", ".html", ".rtf"}
PRIORITY_RE = re.compile(r"(pws|sow|rfp|rfq|solicitation|amend|q&a|qa|pricing|sf1449|statement|section|att)", re.I)


def load_env():
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS blobs (
            sha256 TEXT PRIMARY KEY,
            filename TEXT,
            ext TEXT,
            raw_bytes INTEGER,
            text_chars INTEGER,
            pdf_pages INTEGER,
            scanned_pages INTEGER,
            status TEXT,
            text_gz BLOB
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS notices (
            notice_id TEXT PRIMARY KEY,
            solicitation_number TEXT,
            notice_type TEXT,
            naics TEXT,
            posted_date TEXT,
            links_hash TEXT,
            link_count INTEGER,
            files_extracted INTEGER,
            gz_bytes INTEGER,
            r2_key TEXT,
            updated_at TEXT
        )
    """)
    migrate_db(conn)
    conn.commit()
    return conn


def _add_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    have = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for name, decl in columns.items():
        if name not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def migrate_db(conn: sqlite3.Connection) -> None:
    """Columns and tables the retry queue needs, added in place (2026-12-21). Rows extracted before then have
    no extractor_version (version 1), are complete (complete=1) and are not indexed yet (indexed=0)."""
    # blobs: the extractor version and attempts at it; requeue = why the file should be read again (NULL: it
    # should not), worked out once per extractor version (checked).
    _add_columns(conn, "blobs", {"extractor_version": "INTEGER", "attempts": "INTEGER DEFAULT 0",
                                 "requeue": "TEXT", "checked": "INTEGER", "text_rev": "INTEGER"})
    # tried: the newest reader that was tried on the file, also when its text stayed that of an older one. reread: how
    # reading it again ended (done, kept_old, not_downloadable).
    _add_columns(conn, "blobs", {"tried": "INTEGER", "reread": "TEXT"})
    # reading: how attachment_reader.py read the text (READING). repair: what repair_reread did with the file.
    _add_columns(conn, "blobs", {"reading": "TEXT", "repair": "TEXT"})
    conn.execute("CREATE INDEX IF NOT EXISTS blobs_reading ON blobs(extractor_version, reading)")
    conn.execute("CREATE INDEX IF NOT EXISTS blobs_repair ON blobs(repair) WHERE repair IS NOT NULL")
    conn.execute("CREATE INDEX IF NOT EXISTS blobs_reread ON blobs(reread) WHERE reread IS NOT NULL")
    # notices: complete=0 while links are still unread (time limit, temporary errors); such notices are kept
    # (and pruned at 90 days) instead of having no row. indexed=1 once notice_files lists its files.
    _add_columns(conn, "notices", {"complete": "INTEGER DEFAULT 1", "indexed": "INTEGER DEFAULT 0"})
    conn.execute("""
        CREATE TABLE IF NOT EXISTS notice_links (
            notice_id TEXT, link_key TEXT, items_json TEXT, skipped_json TEXT, done INTEGER,
            PRIMARY KEY (notice_id, link_key)
        )
    """)
    conn.execute("CREATE TABLE IF NOT EXISTS notice_files (notice_id TEXT, filename TEXT, sha256 TEXT)")
    _add_columns(conn, "notice_files", {"gone": "INTEGER"})  # 1: this notice no longer gives the file (reread_notice)
    conn.execute("CREATE INDEX IF NOT EXISTS notice_files_notice ON notice_files(notice_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS notice_files_sha ON notice_files(sha256)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS requeue (
            notice_id TEXT PRIMARY KEY, reason TEXT, queued_at TEXT, posted_date TEXT,
            attempts INTEGER DEFAULT 0, next_try_at TEXT, state TEXT DEFAULT 'pending', version INTEGER
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS blobs_requeue ON blobs(requeue) WHERE requeue IS NOT NULL")
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    # What a cached file's row was before it was replaced (save_previous).
    conn.execute("""
        CREATE TABLE IF NOT EXISTS blobs_prev (
            id INTEGER PRIMARY KEY, saved_at TEXT NOT NULL, sha256 TEXT NOT NULL, filename TEXT, ext TEXT, raw_bytes INTEGER,
            text_chars INTEGER, pdf_pages INTEGER, scanned_pages INTEGER, status TEXT, text_gz BLOB,
            extractor_version INTEGER, attempts INTEGER
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS blobs_prev_saved ON blobs_prev(saved_at)")
    _add_columns(conn, "blobs_prev", {"text_rev": "INTEGER"})
    # text_rev is behind the text in a row, so without these every look at it would read every text.
    conn.execute("CREATE INDEX IF NOT EXISTS blobs_text_rev ON blobs(text_rev)")
    conn.execute("CREATE INDEX IF NOT EXISTS blobs_prev_sha ON blobs_prev(sha256, text_rev)")
    # Notices whose bundle is to be rebuilt from the cache because a file's text was changed there (rebundle_local).
    conn.execute("CREATE TABLE IF NOT EXISTS rebundles (notice_id TEXT PRIMARY KEY, done INTEGER NOT NULL DEFAULT 0)")


_PREV_COLUMNS = ("sha256, filename, ext, raw_bytes, text_chars, pdf_pages, scanned_pages, status, text_gz, "
                 "extractor_version, attempts, text_rev")


def save_previous(conn: sqlite3.Connection, sha: str) -> None:
    """Keeps a cached file's text, status and reader version. Call before replacing them, in the same transaction."""
    conn.execute(f"INSERT INTO blobs_prev (saved_at, {_PREV_COLUMNS}) SELECT ?, {_PREV_COLUMNS} FROM blobs WHERE sha256=?",
                 (_now_iso(), sha))


def restore_previous(conn: sqlite3.Connection, since: str) -> list[str]:
    """Puts back every cached file replaced at or after `since` (ISO, UTC) as it was then, and returns their hashes.
    The next runs rebuild their bundles (rebundle_local). What is replaced here is saved too, and doing it twice changes
    nothing more. Only the corrections are undone with RETOUCH_MODE."""
    rows = conn.execute("SELECT MIN(id), sha256 FROM blobs_prev WHERE saved_at >= ? GROUP BY sha256", (since,)).fetchall()
    for prev_id, sha in rows:
        _put_back(conn, prev_id, sha)
    conn.commit()
    return [sha for _id, sha in rows]


def _put_back(conn: sqlite3.Connection, prev_id: int, sha: str) -> None:
    save_previous(conn, sha)
    conn.execute(f"INSERT OR REPLACE INTO blobs ({_PREV_COLUMNS}) SELECT {_PREV_COLUMNS} FROM blobs_prev WHERE id=?", (prev_id,))
    queue_rebundle(conn, sha)


_IS_PDF = "(COALESCE(pdf_pages, 0) > 0 OR COALESCE(ext, '') = '.pdf')"  # for a row of blobs


def undo_reread(ctx: "RunContext", deadline: float) -> None:
    """Puts back every file attachment_reader.py read again as it was right before (REREAD_MODE "undo"), or only the PDFs
    (PDF_REREAD_MODE)."""
    conn, stats = ctx.conn, ctx.stats
    which = "" if REREAD_MODE == "undo" else f" AND b.sha256 IN (SELECT sha256 FROM blobs WHERE {_IS_PDF})"
    due = conn.execute("SELECT MAX(p.id), b.sha256 FROM blobs b JOIN blobs_prev p ON p.sha256 = b.sha256 "
                       f"AND COALESCE(p.extractor_version, 1) <= ? WHERE b.extractor_version > ?{which} GROUP BY b.sha256",
                       (EXTRACTOR_VERSION, EXTRACTOR_VERSION)).fetchall()
    for prev_id, sha in due:
        if time.time() > deadline or queue_is_quiet():
            break
        _put_back(conn, prev_id, sha)
        stats["reread_undone"] += 1
        if stats["reread_undone"] % 100 == 0:
            conn.commit()
    conn.commit()
    if due:
        print(f"  [REREAD] put back {stats['reread_undone']} of {len(due)} files", flush=True)


def repair_reread(ctx: "RunContext", deadline: float) -> None:
    """Looks once at every file attachment_reader.py read before REPAIR_REV or under another WORD_STRIKES, and reads again,
    from the kept originals alone, the ones that this changes: workbooks cut for length, text that lacks wording of the
    older text (why_older_stays), and with "keep" text with the note on struck-out wording. The older text is put back when
    the new reading is no better, or when the original is not kept (without an older text the file stays as it is)."""
    conn, stats = ctx.conn, ctx.stats
    due = conn.execute("SELECT sha256 FROM blobs WHERE extractor_version > ? AND reading IS NOT ?", (EXTRACTOR_VERSION, READING)).fetchall()
    if not due:
        return
    if ctx.originals.folder is None:
        print(f"  [REPAIR] {len(due)} files to look at, but the folder of kept originals cannot be read", flush=True)
        return
    note = attachment_reader().STRUCK_FILE
    for sha, in due:
        if time.time() > deadline or queue_is_quiet():
            break
        row = _blob_row(conn, sha)
        name, text, status = row[9], _blob_text(row), row[3]
        prev = conn.execute("SELECT id, text_gz FROM blobs_prev WHERE sha256=? AND COALESCE(extractor_version, 1) <= ? ORDER BY id DESC LIMIT 1",
                            (sha, EXTRACTOR_VERSION)).fetchone()
        old = strip_nul(gzip.decompress(prev[1]).decode("utf-8", "replace")) if prev and prev[1] else ""
        noted = WORD_STRIKES == "keep" and note in text
        lost = is_worse(old, text, status, bool(row[1])) is not None
        outcome = None
        if status == "ok_cut" or noted or lost:
            try:
                data = ctx.originals.get(sha)
            except OSError as e:
                stats["repair_failed"] += 1
                print(f"  [WARN] the original of {sha[:12]} could not be read: {type(e).__name__}: {e}", flush=True)
                continue
            if data is None:
                outcome = "put_back" if old and (noted or lost) else "no_original"
            else:
                new, pages, scanned, st, version = read_file(data, name)
                new = strip_nul(new)
                if why_older_stays(old, new, st, data, name):
                    outcome = "put_back" if noted or lost else "same"  # else the text held is a good one
                elif (st not in WHOLE and not lost) or version <= EXTRACTOR_VERSION or (new, st) == (text, status):
                    outcome = "same"
                else:
                    outcome = "read_again"
                    save_previous(conn, sha)
                    conn.execute("UPDATE blobs SET text_gz=?, text_chars=?, pdf_pages=?, scanned_pages=?, status=?, extractor_version=? WHERE sha256=?",
                                 (gzip.compress(new.encode("utf-8")), len(new), pages, scanned, st, version, sha))
                    queue_rebundle(conn, sha)
        if outcome == "put_back":
            _put_back(conn, prev[0], sha)
            settle_reread(conn, sha, NEWEST_READER, "kept_old")
            retouch_blob(conn, sha)
        conn.execute("UPDATE blobs SET reading=?, repair=COALESCE(?, repair) WHERE sha256=?", (READING, outcome, sha))
        stats["repair_looked_at"] += 1
        if outcome:
            stats[f"repair_{outcome}"] += 1
            print(f"  [REPAIR] {sha[:12]} ({status}, {len(text):,} characters): {outcome.replace('_', ' ')}", flush=True)
        if outcome or stats["repair_looked_at"] % 100 == 0:
            conn.commit()
    conn.commit()
    st = repair_status(conn)
    print(f"  [REPAIR] looked at {stats['repair_looked_at']} of {len(due)} files: read again from the kept originals {stats['repair_read_again']}, older "
          f"text put back {stats['repair_put_back']}, unchanged {stats['repair_same']}, no original {stats['repair_no_original']} | all: left to look at {st['left']}, "
          f"read again {st['read_again']}, put back {st['put_back']}", flush=True)


def reread_rtf_codes(ctx: "RunContext", deadline: float) -> None:
    """Reads again the RTF files whose stored text is the file itself (RTF_CODES), from that text: its hash says it is the
    whole file, so nothing is downloaded. All else is as for any file read again: the older text is kept (save_previous),
    the bundles are rebuilt. One whose older text stays is not tried again."""
    conn = ctx.conn
    for sha, name in conn.execute("SELECT sha256, filename FROM blobs WHERE ext = '.rtf' AND COALESCE(extractor_version, 1) < ? "
                                  "AND repair IS NULL", (READERS[".rtf"],)).fetchall():
        if time.time() > deadline or queue_is_quiet():
            break
        text = _blob_text(_blob_row(conn, sha))
        if not text.startswith(RTF_CODES):
            continue
        data = next((data for data in (text.encode(code, "ignore") for code in ("utf-8", "cp1252", "latin-1"))
                     if hashlib.sha256(data).hexdigest() == sha), None)
        if data is None:
            continue  # it waits for its download (reread_notice)
        conn.execute("UPDATE blobs SET tried=NULL, reread=NULL WHERE sha256=?", (sha,))
        extract_items(ctx, [(name, data)], [])
        conn.execute("UPDATE blobs SET repair='same' WHERE sha256=? AND reread='kept_old'", (sha,))
        conn.commit()
        row = _blob_row(conn, sha)
        print(f"  [REREAD] {sha[:12]} was stored as RTF codes ({len(text):,} characters): now {row[0] or 0:,} characters, {row[3]}", flush=True)


def repair_status(conn: sqlite3.Connection) -> dict:
    """What repair_reread has done, in distinct files, and how many it has still to look at."""
    ended = dict(conn.execute("SELECT repair, COUNT(*) FROM blobs WHERE repair IS NOT NULL GROUP BY repair"))
    left = 0 if REREAD_MODE == "undo" else conn.execute("SELECT COUNT(*) FROM blobs WHERE extractor_version > ? AND reading IS NOT ?",
                                                        (EXTRACTOR_VERSION, READING)).fetchone()[0]
    return {"left": left, **{how: ended.get(how, 0) for how in ("read_again", "put_back", "same", "no_original")}, "word_strikes": WORD_STRIKES}


def queue_rebundle(conn: sqlite3.Connection, sha: str) -> None:
    """Has the bundles that hold a file rebuilt from the cache (rebundle_local)."""
    conn.execute("INSERT INTO rebundles (notice_id, done) SELECT DISTINCT notice_id, 0 FROM notice_files WHERE sha256=? "
                 "ON CONFLICT(notice_id) DO UPDATE SET done=0", (sha,))


def prune_previous(conn: sqlite3.Connection) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=PREVIOUS_DAYS)).isoformat()
    conn.execute("DELETE FROM blobs_prev WHERE saved_at < ?", (cutoff,))
    conn.commit()


def _root_device() -> int:
    return os.stat("/").st_dev


class Originals:
    """Downloaded files as they came, one per content hash, in a folder on the data volume that only the job's user
    can read. Off without a folder. Nothing here ends a run: when a file cannot be added (the limit, too little free
    space, a write error, or the folder is missing or on the system disk) the rest of the run adds none, the journal
    says why, and status() says keeping: false."""

    def __init__(self, folder: str | None = None, cap_bytes: int | None = None) -> None:
        folder = ORIGINALS_DIR if folder is None else folder
        self.cap_bytes = ORIGINALS_CAP_BYTES if cap_bytes is None else cap_bytes
        self.folder = None
        self.keeping = False
        self.kept = self.bytes = 0
        if not folder:
            return
        try:
            if os.stat(folder).st_dev == _root_device():
                raise OSError("the folder is on the system disk")
            for entry in os.scandir(folder):
                if not entry.name.startswith("."):
                    self.kept += 1
                    self.bytes += entry.stat().st_size
            self.folder, self.keeping = Path(folder), True
        except OSError as e:
            self._stop(str(e))

    def _stop(self, why: str) -> None:
        self.keeping = False
        print(f"  [ORIGINALS] none are added in this run: {why}", flush=True)

    def keep(self, data: bytes, sha: str) -> None:
        if not self.keeping:
            return
        path, new = self.folder / sha, self.folder / f".{sha}.new"
        try:
            if path.exists():
                os.utime(path)
                return
            if self.bytes + len(data) > self.cap_bytes:
                return self._stop(f"the limit of {self.cap_bytes / 1e9:.0f} GB is reached")
            disk = shutil.disk_usage(self.folder)
            if disk.free - len(data) < ORIGINALS_MIN_FREE * disk.total:
                return self._stop(f"under {ORIGINALS_MIN_FREE:.0%} of the volume is free")
            with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(new, path)
            self.kept += 1
            self.bytes += len(data)
        except OSError as e:
            self._stop(f"{type(e).__name__}: {e}")

    def get(self, sha: str) -> bytes | None:
        """A kept file, or None when it is not here or not whole."""
        try:
            data = (self.folder / sha).read_bytes()
        except FileNotFoundError:
            return None
        return data if hashlib.sha256(data).hexdigest() == sha else None

    def prune(self, held: set[str]) -> None:
        """Removes files whose text is no longer held (held: the hashes that are), and half-written ones."""
        if self.folder is None:
            return
        cutoff = time.time() - ORIGINALS_GRACE_DAYS * 86400
        try:
            for entry in list(os.scandir(self.folder)):
                if entry.name.startswith("."):
                    os.unlink(entry.path)
                elif entry.name not in held and (info := entry.stat()).st_mtime < cutoff:
                    os.unlink(entry.path)
                    self.kept -= 1
                    self.bytes -= info.st_size
        except OSError as e:
            print(f"  [ORIGINALS] not pruned: {type(e).__name__}: {e}", flush=True)

    def status(self) -> dict:
        return {"kept": self.kept, "bytes": self.bytes, "cap_bytes": self.cap_bytes, "keeping": self.keeping}


def extract_filename(headers: httpx.Headers, fallback: str) -> str:
    cd = headers.get("content-disposition", "")
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd, re.I)
    if m:
        return unquote(m.group(1)).strip()
    return fallback


def is_transient_status(st: str | None) -> bool:
    return bool(st) and str(st).startswith(TRANSIENT_STATUS_PREFIXES)


def is_stale_empty_pdf_blob(ext: str | None, status: str | None, text_chars: int | None) -> bool:
    """A PDF cached as "ok" with no text: extracted before image-less pages went to OCR. Re-extract it."""
    return (ext or "").lower() == ".pdf" and status == "ok" and not text_chars


# Characters a text layer uses to pad forms and draw lines; left out when judging whether text is readable.
_FILL_CHARS = set("_.-\u2013\u2014=*|\u2022\u00b7")
_PAGE_MARKER_RE = re.compile(r"^--- Page \d+ ---$", re.M)
# Control and private-use characters: readable text (and OCR output) has none or a few.
_SUSPECT_RE = re.compile("[\x00-\x08\x0e-\x1f\x7f-\x9f\ue000-\uf8ff\ufffd]")


def fix_symbol_font_text(text: str) -> str:
    """Text set in a symbol-encoded font comes out as U+F020-U+F07E (U+F000 + ASCII): "SEE ADDENDUM" as
    U+F053 U+F045 ... When most of a page is in that range, shift it back to ASCII."""
    if not text:
        return text
    chars = [ch for ch in text if not ch.isspace()]
    sym = sum(1 for ch in chars if 0xF020 <= ord(ch) <= 0xF07E)
    if not chars or sym / len(chars) < 0.5:
        return text
    return "".join(chr(ord(ch) - 0xF000) if 0xF020 <= ord(ch) <= 0xF07E else ch for ch in text)


def is_unreadable_text(text: str, codes_only: bool = False) -> bool:
    """True when a text layer is glyph codes, not words: fonts with no character map come out as control
    characters (December 2026: 509 wage determinations and forms served as status "ok" with ~45,000
    characters of \\x01\\x02\\x03...). Readable pages have letters and digits in 85%+ of their characters
    (a stray \\x03 used as a space stays under 3%); the unreadable ones fall well past these limits.
    codes_only judges by control and private-use characters alone, for text that may include OCR output
    (OCR of a drawing can be mostly symbols, but never control characters)."""
    chars = [ch for ch in text if not ch.isspace() and ch not in _FILL_CHARS and not 0x2500 <= ord(ch) <= 0x257F]
    if len(chars) < 20:
        return False
    n = len(chars)
    ctrl = sum(1 for ch in chars if ch == "\ufffd" or unicodedata.category(ch) in ("Cc", "Cn"))
    pua = sum(1 for ch in chars if unicodedata.category(ch) == "Co")
    alnum = sum(1 for ch in chars if unicodedata.category(ch)[0] in "LN")
    return ctrl / n >= 0.04 or pua / n >= 0.3 or (not codes_only and alnum / n < 0.5)


def unreadable_page_count(text: str | None) -> int:
    """Pages (or the whole text, when it has no page markers) of cached text that are glyph codes."""
    if not text or not _SUSPECT_RE.search(text):
        return 0
    segments = _PAGE_MARKER_RE.split(text)
    if len(segments) > 1:
        segments = segments[1:]
    return sum(1 for seg in segments if is_unreadable_text(fix_symbol_font_text(seg), codes_only=True))


def pages_never_read(pdf_pages: int | None, scanned_pages: int | None, text: str | None) -> int:
    """Pages with no text that OCR never tried. Every page with (almost) no text goes to OCR and counts in
    scanned_pages, so a blank page is always among them. Before December 21, 2026 only pages listing an
    image went to OCR and the rest were dropped (a 110-page solicitation kept 2 pages, status "ok")."""
    if not pdf_pages or not text:
        return 0
    markers = len(_PAGE_MARKER_RE.findall(text))
    if not markers:
        return 0
    return max(0, int(pdf_pages) - markers - int(scanned_pages or 0))


def is_stale_unreadable_blob(ext: str | None, status: str | None, text: str | None) -> bool:
    """A PDF cached as "ok"/"ok_ocr" with pages of glyph codes: extracted before such pages went to OCR.
    Re-extraction never stores glyph codes, so this cannot loop."""
    return (ext or "").lower() == ".pdf" and (status or "").startswith("ok") and unreadable_page_count(text) > 0


# What a viewer that cannot open a dynamic (XFA) form or a PDF portfolio shows on the page; the content is
# elsewhere in the file (December 2026: 197 XFA forms such as DD 254s, CDRLs and Q&As, and ~110 portfolios
# holding RFQs, CDRLs and drawings were cached as "ok" with only this message as their text).
_VIEWER_PLACEHOLDER_RE = re.compile(
    r"If\s+this\s+message\s+is\s+not\s+eventually\s+replaced\s+by\s+the\s+proper\s+contents\s+of\s+the\s+document"
    r"|open\s+this\s+PDF\s+portfolio\s+in"
    r"|To\s+view\s+the\s+full\s+contents\s+of\s+this\s+document,\s+you\s+need\s+a\s+later\s+version\s+of\s+the\s+PDF\s+viewer",
    re.I,
)
XFA_PAGE_TEXT = "[Dynamic (XFA) form: this page only tells viewers to open it in Adobe Reader; the form's text is under \"Form content\" below.]"
PLACEHOLDER_PAGE_TEXT = ("[This page only tells viewers to open the file in Adobe Reader (a dynamic form or PDF portfolio); "
                         "its content did not extract. Open the original on SAM.gov.]")


def is_viewer_placeholder(text: str | None) -> bool:
    """True when a page's text is only the "open this in Adobe Reader" message of an XFA form or PDF portfolio."""
    return bool(text) and len(text) < 2000 and bool(_VIEWER_PLACEHOLDER_RE.search(text))


def is_stale_placeholder_blob(ext: str | None, status: str | None, text: str | None) -> bool:
    """A PDF cached as "ok" whose text is (on some page) the viewer placeholder: extracted before XFA forms
    and portfolios were read. Re-extraction never stores the placeholder, so this cannot loop."""
    if (ext or "").lower() != ".pdf" or not (status or "").startswith("ok") or not text:
        return False
    segments = _PAGE_MARKER_RE.split(text)
    return any(is_viewer_placeholder(seg.strip()) for seg in (segments[1:] if len(segments) > 1 else segments))


def ocr_pages_missing(pdf_pages: int | None, text: str | None) -> bool:
    """An older OCR extraction with a large share of pages that have no text (5+ pages and 25%+): before
    December 2026 pages whose OCR ran out of time were dropped without a note (the hosted check flags them)."""
    if not pdf_pages or not text:
        return False
    without = int(pdf_pages) - len(_PAGE_MARKER_RE.findall(text))
    return without >= 5 and without / int(pdf_pages) >= 0.25


# Statuses that say a file was not fully read; with an older extractor they are read again.
_RETRY_STATUSES = {"needs_ocr", NO_TEXT_STATUS, "partly_unreadable", "ok_ocr_partial", "parse_timeout_partial"}
_RETRY_PREFIXES = ("legacy_office_skipped:", "docx_error:", "xlsx_error:", "pdf_error:", "text_error:", "doc_error:",
                   "xls_error:", "pptx_error:", "rtf_error:")
# OCR that came back empty or ran out of time can succeed on a later run with the same extractor.
_SAME_VERSION_RETRY = {"needs_ocr", "ok_ocr_partial"}
# Types the extractor reads since version 2 (they were cached as unsupported_ext:... or skipped).
_NEWLY_READ_EXTS = {".doc", ".xls", ".pptx", ".rtf", ".xlsm"}


def reader_of(filename: str | None, pdf_pages: int | None = None) -> int:
    """The number of the reader for a file of this name. One with PDF pages is a PDF, whatever its name."""
    ext = Path(filename or "").suffix.lower()
    return PDF_READER if pdf_pages or ext == ".pdf" else READERS.get(ext, EXTRACTOR_VERSION)


def _reader_sql() -> str:
    """reader_of for a row of blobs."""
    whens = " ".join(f"WHEN ext = '{ext}' THEN {number}" for ext, number in READERS.items())
    return f"(CASE WHEN {_IS_PDF} THEN {PDF_READER} {whens} ELSE {EXTRACTOR_VERSION} END)"


def _older_pdf_gap(st: str, text_chars: int | None, pdf_pages: int | None, scanned_pages: int | None, text: str | None,
                   version: int | None, attempts: int | None) -> str | None:
    """What the text an older reader gave a PDF lacks that reading it again can give, or None."""
    if text and (UNREADABLE_PAGE_TEXT in text or "[Unreadable text (a font with no character map)" in text):
        return "unreadable"
    if text and any(is_viewer_message(page) for page in _pages(text)):
        return "placeholder"
    if (version or 1) >= EXTRACTOR_VERSION:
        return f"retry:{st}" if st in _SAME_VERSION_RETRY and (attempts or 0) < MAX_BLOB_ATTEMPTS else None
    if st == "ok" and not text_chars:
        return "empty"
    if st.startswith("ok") and text is not None:
        if is_stale_unreadable_blob(".pdf", st, text):
            return "unreadable"
        if pages_never_read(pdf_pages, scanned_pages, text):
            return "pages_never_read"
        if st == "ok_ocr" and ocr_pages_missing(pdf_pages, text):
            return "ocr_pages_missing"
    return f"status:{st}" if st in _RETRY_STATUSES or st.startswith(_RETRY_PREFIXES) else None


def _pages(text: str) -> list[str]:
    """The text of each page of a PDF's text, or the whole when it has no page markers."""
    pages = _PAGE_MARKER_RE.split(text)
    return [page.strip() for page in (pages[1:] if len(pages) > 1 else pages)]


def is_viewer_message(page: str) -> bool:
    """is_viewer_placeholder, also for the message of forms made with an older Adobe Reader ("requires Adobe Reader 8")."""
    return is_viewer_placeholder(page) or (len(page) < 2000 and bool(re.search(r"requires\s+Adobe\s+Reader\s+\d", page, re.I)))


def blob_requeue_reason(filename: str | None, status: str | None, text_chars: int | None, pdf_pages: int | None,
                        scanned_pages: int | None, text: str | None, version: int | None,
                        attempts: int | None, tried: int | None = None) -> str | None:
    """Why a cached file should be extracted again, or None. Files from an older extractor (version < EXTRACTOR_VERSION)
    come back when their status says they were not fully read, or when their text shows an older extractor's
    gap; the current extractor's files only for OCR that may succeed later, MAX_BLOB_ATTEMPTS times. What the
    current extractor stores never matches again, so this cannot loop. `text` None skips the text checks.
    "reader3" (READERS) and "reader3_pdf" (PDF_READER): text an older reader made, to be read again once; `tried` says that
    was done."""
    st = status or ""
    ext = Path(filename or "").suffix.lower()
    if is_transient_status(st):
        return "transient"
    if (pdf_pages or ext == ".pdf") and PDF_READER > EXTRACTOR_VERSION and (version or 1) < PDF_READER:
        if (tried or 1) >= PDF_READER:
            return None  # the older text stayed
        gap = _older_pdf_gap(st, text_chars, pdf_pages, scanned_pages, text, version, attempts)
        return PDF_REREAD if gap or AMENDED_NAME.search(filename or "") else None
    want = EXTRACTOR_VERSION if pdf_pages else READERS.get(ext, EXTRACTOR_VERSION)
    newer = REREAD if want > EXTRACTOR_VERSION else None
    if newer:
        if max(version or 1, tried or 1) >= want:
            return None
        if text_chars or (version or 1) >= EXTRACTOR_VERSION:
            return newer
    if (version or 1) >= EXTRACTOR_VERSION:
        if st in _SAME_VERSION_RETRY and (attempts or 0) < MAX_BLOB_ATTEMPTS:
            return f"retry:{st}"
        return None
    if is_stale_empty_pdf_blob(ext, st, text_chars):
        return "empty"
    if ext == ".pdf" and st.startswith("ok") and text is not None:
        if is_stale_unreadable_blob(ext, st, text) or UNREADABLE_PAGE_TEXT in text:
            return "unreadable"
        if is_stale_placeholder_blob(ext, st, text):
            return "placeholder"
        if pages_never_read(pdf_pages, scanned_pages, text):
            return "pages_never_read"
        if st == "ok_ocr" and ocr_pages_missing(pdf_pages, text):
            return "ocr_pages_missing"
    if st in _RETRY_STATUSES or st.startswith(_RETRY_PREFIXES):
        return f"status:{st}"
    if st.startswith("unsupported_ext:"):
        cached_ext = st.split(":", 1)[1]
        if cached_ext in _NEWLY_READ_EXTS or cached_ext == "none" or not _PLAUSIBLE_EXT_RE.match(cached_ext):
            return f"status:{st}"
    if ext == ".rtf" and st == "ok":
        return "rtf_codes"  # stored as raw RTF codes before version 2
    return newer


def noisy_ocr_pages(text: str | None) -> list[int]:
    """Pages (1-based, by marker) of stored text whose OCR reads as drawing or image noise."""
    if not text:
        return []
    parts = re.split(r"^--- Page (\d+) ---$", text, flags=re.M)
    return [int(parts[i]) for i in range(1, len(parts) - 1, 2) if ocr_text_is_noise(parts[i + 1].replace(IMAGE_PAGE_TEXT, ""))]


_XFA_SKIP = {
    "script", "toolTip", "speak", "items", "bind", "calculate", "validate", "message", "picture", "format",
    "event", "variables", "desc", "extras", "proto", "assist", "traversal", "keep", "occur", "font", "para",
    "margin", "border", "edge", "fill", "corner", "color", "ui", "setProperty", "connect", "pageSet",
}


def _xml_local(tag) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def xfa_text_from_packets(template_xml: bytes | None, datasets_xml: bytes | None) -> str:
    """Text of a dynamic (XFA) form: the template's fixed text (headings, labels, instructions) and the
    values filled in (datasets), e.g. a CDRL's data item and authority or a DD 254's answers."""
    lines: list[str] = []
    if template_xml:
        try:
            root = ET.fromstring(template_xml)
        except ET.ParseError:
            root = None

        def walk(el) -> None:
            tag = _xml_local(el.tag)
            if tag in _XFA_SKIP:
                return
            if tag == "exData":
                t = " ".join(x.strip() for x in el.itertext() if x.strip())
                if t:
                    lines.append(t)
                return
            if tag == "text" and el.text and el.text.strip():
                lines.append(el.text.strip())
            for child in el:
                walk(child)

        if root is not None:
            walk(root)
    values: list[str] = []
    if datasets_xml:
        try:
            root = ET.fromstring(datasets_xml)
            data = next((el for el in root.iter() if _xml_local(el.tag) == "data"), root)
            for el in data.iter():
                if len(el) == 0 and el.text and el.text.strip():
                    values.append(f"{_xml_local(el.tag)}: {el.text.strip()}")
        except ET.ParseError:
            pass
    text = "\n".join(dict.fromkeys(lines))
    if values:
        text += ("\n\n" if text else "") + "=== Filled-in values ===\n" + "\n".join(values)
    return text.strip()


def xfa_form_text(doc) -> str:
    """Reads the template and datasets packets of a PDF's XFA form; "" when it has none."""
    try:
        kind, val = doc.xref_get_key(doc.pdf_catalog(), "AcroForm/XFA")
        if kind == "xref":  # the whole XDP in one stream
            xml = doc.xref_stream(int(val.split()[0])) or b""
            m_t = re.search(rb"<template[\s>].*?</template>", xml, re.S)
            m_d = re.search(rb"<xfa:datasets[\s>].*?</xfa:datasets>", xml, re.S)
            return xfa_text_from_packets(m_t.group(0) if m_t else None, m_d.group(0) if m_d else None)
        if kind != "array":
            return ""
        packets = dict(zip(re.findall(r"\(([^)]*)\)", val), (int(x) for x in re.findall(r"(\d+) 0 R", val))))
        template = doc.xref_stream(packets["template"]) if "template" in packets else None
        datasets = doc.xref_stream(packets["datasets"]) if "datasets" in packets else None
        return xfa_text_from_packets(template, datasets)
    except Exception:
        return ""


def pdf_portfolio_members(data: bytes) -> list[tuple[str, bytes]] | None:
    """The files inside a PDF portfolio (a PDF whose own page only says to open it in Adobe Reader), or
    None when the PDF is not a portfolio."""
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:
        return None
    try:
        if doc.xref_get_key(doc.pdf_catalog(), "Collection")[0] in ("null", "") or not doc.embfile_count():
            return None
        members = []
        for i in range(doc.embfile_count()):
            info = doc.embfile_info(i) or {}
            name = Path(str(info.get("ufilename") or info.get("filename") or f"file_{i}").replace("\\", "/")).name or f"file_{i}"
            members.append((name, doc.embfile_get(i)))
        return members
    except Exception:
        return None
    finally:
        try:
            doc.close()
        except Exception:
            pass


def strip_nul(text: str) -> str:
    return text.replace("\x00", "") if text else (text or "")


def decode_text_bytes(data: bytes) -> str:
    """UTF-8 (with/without BOM) -> UTF-16 (on BOM) -> cp1252 -> latin-1; never mangles to U+FFFD wholesale."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    try:
        return data.decode("cp1252")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def sniff_ext(data: bytes) -> str:
    """Guess a file extension from magic bytes when no filename/Content-Disposition is available."""
    head = data[:8]
    if head.startswith(b"%PDF"):
        return ".pdf"
    if head.startswith(b"PK\x03\x04") or head.startswith(b"PK\x05\x06"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                names = zf.namelist()
            if any(n.startswith("word/") for n in names):
                return ".docx"
            if any(n.startswith("xl/") for n in names):
                return ".xlsm" if "xl/vbaProject.bin" in names else ".xlsx"
            if any(n.startswith("ppt/") for n in names):
                return ".pptx"
        except Exception:
            pass
        return ".zip"
    if head.startswith(_OLE_MAGIC):
        kind = ole_kind(data)
        return kind if kind in (".doc", ".xls", ".ppt") else ".doc"
    if head.startswith(b"\x89PNG"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if head.startswith((b"II*\x00", b"MM\x00*")):
        return ".tif"
    if head.startswith(b"{\\rtf"):
        return ".rtf"
    sample = data[:4096]
    if sample.lstrip().lower().startswith((b"<!doctype html", b"<html")):
        return ".html"
    if sample.lstrip().startswith(b"<?xml"):
        return ".xml"
    if sample[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return ".txt"
    if sample and b"\x00" not in sample:
        try:
            sample.decode("utf-8")
            return ".txt"
        except UnicodeDecodeError:
            pass
    return ".bin"


_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
# A suffix that looks like a file type; "Amendment No. 1" or "SOW v1.2" have a dot but no type, so the
# real type is detected from the bytes instead of storing them as unsupported_ext:. 1.
_PLAUSIBLE_EXT_RE = re.compile(r"^\.[A-Za-z][A-Za-z0-9]{0,5}$")


def plausible_ext(name: str | None) -> str:
    """The file's extension when it looks like one (lower case), else ""."""
    suffix = Path(name or "").suffix
    return suffix.lower() if _PLAUSIBLE_EXT_RE.match(suffix) else ""


def ole_kind(data: bytes) -> str | None:
    """What an old-format (OLE) Office file really is: ".doc", ".xls", ".ppt", "encrypted" (a password-protected
    Office file), or None when it cannot be told (olefile missing or not an Office file)."""
    if not data.startswith(_OLE_MAGIC):
        return None
    try:
        import olefile
        ole = olefile.OleFileIO(data)
        try:
            names = {"/".join(entry) for entry in ole.listdir()}
        finally:
            ole.close()
    except Exception:
        return None
    if "EncryptedPackage" in names:
        return "encrypted"
    if "WordDocument" in names:
        return ".doc"
    if "Workbook" in names or "Book" in names:
        return ".xls"
    if "PowerPoint Document" in names:
        return ".ppt"
    return None


_OFFICE_LIKE = {".doc", ".docx", ".xls", ".xlsx", ".xlsm", ".ppt", ".pptx", ".rtf", ".pdf"}


def real_ext(data: bytes, ext: str) -> str:
    """The type to extract a document as, from its bytes: a .docx/.xlsx that is really an old-format file (47 .docx
    and 25 .xlsx failed as BadZipFile in December 2026), a .doc that is really RTF or a .docx, and so on. Other
    extensions come back unchanged. "encrypted" for a password-protected Office file."""
    if ext not in _OFFICE_LIKE:
        return ext
    head = data[:8]
    if head.startswith(b"%PDF"):
        return ".pdf"
    if head.startswith(b"{\\rtf"):
        return ".rtf"
    if head.startswith(_OLE_MAGIC):
        kind = ole_kind(data)
        if kind:
            return kind
        return {".docx": ".doc", ".xlsx": ".xls", ".xlsm": ".xls", ".pptx": ".ppt"}.get(ext, ext)
    if head.startswith(b"PK\x03\x04"):
        kind = sniff_ext(data)
        return kind if kind in (".docx", ".xlsx", ".xlsm", ".pptx") else ext
    if ext in (".doc", ".xls") and data[:4096].lstrip()[:1] == b"<":
        return ".html"  # "Save as web page" output named .doc/.xls
    return ext


class OldWordFormat(Exception):
    """A Word 6/95 file: no piece table to read."""


def clean_word_text(text: str) -> str:
    """Word's binary text with its control characters: fields keep their result and drop their code,
    paragraph and cell marks become line breaks and separators."""
    out: list[str] = []
    stack: list[str] = []
    for ch in text:
        if ch == "\x13":
            stack.append("code")
        elif ch == "\x14":
            if stack:
                stack[-1] = "result"
        elif ch == "\x15":
            if stack:
                stack.pop()
        elif "code" not in stack:
            out.append(ch)
    t = "".join(out).replace("\x07\x07", "\n").replace("\x07", " | ")
    t = t.replace("\r", "\n").replace("\x0b", "\n").replace("\x0c", "\n").replace("\x1e", "-")
    t = re.sub(r"[\x00-\x08\x0e-\x1f]", "", t)
    t = re.sub(r"[ \t|]+\n", "\n", t)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def word97_text(word: bytes, table: bytes) -> str:
    """Text of a Word 97-2003 document from its WordDocument and table streams (the piece table in the Clx)."""
    if len(word) < 0x01AA or struct.unpack_from("<H", word, 2)[0] < 0x00C1:
        raise OldWordFormat()
    if struct.unpack_from("<H", word, 0x0A)[0] & 0x0100:
        raise PermissionError("encrypted")
    fc_clx, lcb_clx = struct.unpack_from("<II", word, 0x01A2)
    clx = table[fc_clx:fc_clx + lcb_clx]
    i = 0
    while i < len(clx) and clx[i] == 0x01:  # Prc entries (formatting) before the piece table
        i += 3 + struct.unpack_from("<H", clx, i + 1)[0]
    if i + 5 > len(clx) or clx[i] != 0x02:
        raise ValueError("no piece table")
    lcb = struct.unpack_from("<I", clx, i + 1)[0]
    plc = clx[i + 5:i + 5 + lcb]
    n = (len(plc) - 4) // 12
    if n <= 0:
        return ""
    cps = struct.unpack_from(f"<{n + 1}I", plc, 0)
    parts = []
    for k in range(n):
        fc = struct.unpack_from("<I", plc, 4 * (n + 1) + 8 * k + 2)[0]
        count = max(0, cps[k + 1] - cps[k])
        if fc & 0x40000000:
            start = (fc & 0x3FFFFFFF) // 2
            parts.append(word[start:start + count].decode("cp1252", "replace"))
        else:
            parts.append(word[fc:fc + 2 * count].decode("utf-16-le", "replace"))
    return clean_word_text("".join(parts))


def doc_text(data: bytes) -> str:
    import olefile
    ole = olefile.OleFileIO(data)
    try:
        word = ole.openstream("WordDocument").read()
        flags = struct.unpack_from("<H", word, 0x0A)[0] if len(word) >= 12 else 0
        name = "1Table" if flags & 0x0200 else "0Table"
        table = ole.openstream(name).read() if ole.exists(name) else b""
    finally:
        ole.close()
    return word97_text(word, table)


def _xls_cell(cell, datemode: int, xlrd) -> str:
    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
        return ""
    if cell.ctype == xlrd.XL_CELL_NUMBER:
        v = cell.value
        return str(int(v)) if float(v).is_integer() else str(v)
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate_as_datetime(cell.value, datemode).isoformat(sep=" ").removesuffix(" 00:00:00")
        except Exception:
            return str(cell.value)
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return "TRUE" if cell.value else "FALSE"
    return str(cell.value).strip()


def xls_text(data: bytes) -> str:
    import xlrd
    wb = xlrd.open_workbook(file_contents=data, on_demand=True)
    try:
        parts = []
        names = wb.sheet_names()
        for name in names[:30]:
            sh = wb.sheet_by_name(name)
            rows_out = []
            for r in range(sh.nrows):
                if r > 1000:
                    rows_out.append("... [truncated >1,000 rows]")
                    break
                vals = [v for v in (_xls_cell(sh.cell(r, c), wb.datemode, xlrd) for c in range(sh.ncols)) if v]
                if vals:
                    rows_out.append(" | ".join(vals))
            if rows_out:
                parts.append(f"=== Sheet: {name} ===\n" + "\n".join(rows_out))
            wb.unload_sheet(name)
        if len(names) > 30:
            parts.append(f"... [truncated: {len(names) - 30} additional sheets omitted — open original on SAM.gov]")
        return "\n\n".join(parts)
    finally:
        wb.release_resources()


_DML = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


def _dml_paragraphs(xml: bytes) -> list[str]:
    root = ET.fromstring(xml)
    out = []
    for p in root.iter(f"{_DML}p"):
        buf = []
        for el in p.iter():
            if el.tag == f"{_DML}t" and el.text:
                buf.append(el.text)
            elif el.tag == f"{_DML}br":
                buf.append("\n")
        t = "".join(buf).strip()
        if t:
            out.append(t)
    return out


def pptx_text(data: bytes) -> str:
    """Slide text (titles, text boxes, tables) and speaker notes of a PowerPoint (.pptx) file."""
    def num(name: str) -> int:
        m = re.search(r"(\d+)\.xml$", name)
        return int(m.group(1)) if m else 0

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        slides = sorted((n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)), key=num)
        notes = sorted((n for n in names if re.fullmatch(r"ppt/notesSlides/notesSlide\d+\.xml", n)), key=num)
        parts = []
        for n in slides:
            lines = _dml_paragraphs(zf.read(n))
            if lines:
                parts.append(f"=== Slide {num(n)} ===\n" + "\n".join(lines))
        for n in notes:
            # The notes page repeats the slide number as its only text when it has no notes.
            lines = [t for t in _dml_paragraphs(zf.read(n)) if not t.isdigit()]
            if lines:
                parts.append(f"=== Notes {num(n)} ===\n" + "\n".join(lines))
    return "\n\n".join(parts)


_RTF_TOKEN = re.compile(r"\\([a-zA-Z]+)(-?\d+)? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z])|([{}])|[\r\n]+|([^\\{}\r\n]+)")
# Groups that hold no document text (fonts, colors, styles, metadata, pictures, field codes, headers and footers).
_RTF_SKIP = {
    "fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "themedata", "colorschememapping", "latentstyles",
    "datastore", "xmlnstbl", "listtable", "listoverridetable", "rsidtbl", "generator", "fldinst", "filetbl",
    "revtbl", "header", "headerl", "headerr", "headerf", "footer", "footerl", "footerr", "footerf", "expandedcolortbl",
    "listtext", "pntext", "pntxta", "pntxtb", "bkmkstart", "bkmkend", "nonshppict", "shppict", "blipuid",
}
_RTF_CHARS = {
    "par": "\n", "line": "\n", "sect": "\n\n", "page": "\n\n", "tab": "\t", "cell": " | ", "row": "\n",
    "emdash": "\u2014", "endash": "\u2013", "bullet": "\u2022", "lquote": "\u2018", "rquote": "\u2019",
    "ldblquote": "\u201c", "rdblquote": "\u201d", "emspace": " ", "enspace": " ", "qmspace": " ",
}


def rtf_to_text(data: bytes) -> str:
    """Plain text of an RTF document (December 2026: .rtf files were stored as raw RTF codes marked "ok")."""
    s = data.decode("latin-1")
    out: list[str] = []
    stack: list[tuple[bool, int]] = []
    skip = False
    uc = 1          # characters of fallback text after each \uN
    fallback = 0    # fallback characters still to drop
    codepage = "cp1252"
    for m in _RTF_TOKEN.finditer(s):
        word, arg, hexc, sym, brace, plain = m.groups()
        if brace == "{":
            stack.append((skip, uc))
            fallback = 0
        elif brace == "}":
            skip, uc = stack.pop() if stack else (False, 1)
            fallback = 0
        elif sym is not None:
            if sym == "*":
                skip = True  # an ignorable destination: metadata this reader does not use
            elif skip:
                pass
            elif sym in "\\{}":
                out.append(sym)
            elif sym == "~":
                out.append("\u00a0")
            elif sym == "_":
                out.append("-")
            elif sym in "\r\n":
                out.append("\n")
        elif hexc is not None:
            if fallback:
                fallback -= 1
            elif not skip:
                out.append(bytes([int(hexc, 16)]).decode(codepage, "replace"))
        elif word is not None:
            if word in _RTF_SKIP:
                skip = True
            elif word == "ansicpg" and arg:
                codepage = f"cp{arg}"
                try:
                    b"a".decode(codepage)
                except LookupError:
                    codepage = "cp1252"
            elif word == "uc" and arg:
                uc = int(arg)
            elif word == "u" and arg:
                if not skip:
                    n = int(arg)
                    out.append(chr(n + 65536 if n < 0 else n))
                fallback = uc
            elif word == "bin" and arg:
                pass
            elif not skip and word in _RTF_CHARS:
                out.append(_RTF_CHARS[word])
        elif plain is not None:
            if fallback:
                drop = min(fallback, len(plain))
                plain = plain[drop:]
                fallback -= drop
            if not skip and plain:
                out.append(plain)
    text = "".join(out).replace("\r", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


_COMMON_SHORT_WORDS = {"a", "i", "an", "as", "at", "be", "by", "do", "if", "in", "is", "it", "no", "of", "on", "or",
                       "so", "to", "up", "us", "we"}
_NUMBER_TOKEN = re.compile(r"^[($#]?\d[\d,./:%x-]*\)?$", re.I)


def ocr_text_is_noise(text: str | None) -> bool | None:
    """True when an OCR page reads as drawing or image noise (few real words or numbers): engineering drawings OCR
    to strings like "| ae NR 18 2 Slo [Bly". None when there is too little text to judge."""
    tokens = (text or "").split()
    if len(tokens) < 30:
        return None
    words = numbers = 0
    for tok in tokens:
        t = tok.strip(".,;:()[]{}\"'!?")
        if _NUMBER_TOKEN.match(t):
            numbers += 1
            continue
        low = t.lower()
        if low in _COMMON_SHORT_WORDS or (len(t) >= 3 and t.isalpha() and re.search(r"[aeiouy]", low)
                                          and not re.search(r"[bcdfghjklmnpqrstvwxz]{5,}", low)):
            words += 1
    n = len(tokens)
    return words / n < 0.25 and (words + numbers) / n < 0.4


def noisy_ocr_note(pages: list[int]) -> str:
    shown = ", ".join(str(i) for i in pages[:20]) + (f" and {len(pages) - 20} more" if len(pages) > 20 else "")
    return (f"--- [OCR text on page{'s' if len(pages) > 1 else ''} {shown} looks like drawing or image noise (few real "
            f"words); it is unreliable — open original on SAM.gov] ---")


def ocr_png_bytes(png_bytes: bytes, timeout: float = OCR_PAGE_TIMEOUT) -> str | None:
    """OCR text of one page; "" when the page is blank, None when OCR did not finish (out of time or failed)."""
    if timeout <= 1:
        return None
    try:
        env = dict(os.environ, OMP_THREAD_LIMIT="1")
        res = subprocess.run(
            ["tesseract", "stdin", "stdout", "--psm", "6"],
            input=png_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            env=env,
        )
        if res.returncode == 0:
            return res.stdout.decode("utf-8", errors="replace").strip()
    except Exception:
        pass
    return None


def _extract_worker(data: bytes, filename: str, q):
    try:
        if real_ext(data, Path(filename).suffix.lower()) == ".pdf":
            _extract_pdf(data, q)
        else:
            q.put(("final", _extract_text_inner(data, filename)))
    except Exception as e:
        q.put(("final", ("", 0, 0, f"worker_error:{type(e).__name__}")))


def extract_text_from_bytes(data: bytes, filename: str) -> tuple[str, int, int, str]:
    """Run extraction in a forked child with hard wall-clock timeouts (reads Queue BEFORE join to avoid 64KB pipe deadlock).

    PDFs report the text layer first ("partial"), then OCR runs on its own budget. If the child hangs during
    OCR, the already-captured text layer is returned with a transient status instead of being discarded.
    """
    ctx = multiprocessing.get_context("fork")
    q = ctx.Queue(maxsize=2)
    p = ctx.Process(target=_extract_worker, args=(data, filename, q))
    p.start()
    partial = None
    try:
        kind, res = q.get(timeout=MAX_PARSE_SECONDS)
        if kind == "partial":
            partial = res
            # Safety net beyond the child's own OCR deadline.
            kind, res = q.get(timeout=OCR_BUDGET_SECONDS + OCR_PAGE_TIMEOUT + 15)
        p.join(5)
        if p.is_alive():
            p.kill()
            p.join(2)
        return res
    except Exception:
        if p.is_alive():
            p.kill()
            p.join(5)
        if partial is not None:
            text, pages, scanned, _st = partial
            return text, pages, scanned, "parse_timeout_partial"
        return "", 0, 0, "parse_timeout"


def _extract_pdf(data: bytes, q) -> None:
    """Text layer first (sent as 'partial'), then bounded OCR (per-page + total deadline), then 'final'."""
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as e:
        q.put(("final", ("", 0, 0, f"pdf_error:{type(e).__name__}")))
        return
    try:
        pages = len(doc)
        page_texts: dict[int, str] = {}
        scanned_idx: list[int] = []
        unreadable_idx: set[int] = set()
        placeholder_idx: set[int] = set()
        for i, page in enumerate(doc):
            t = fix_symbol_font_text((page.get_text("text") or "").strip())
            if is_viewer_placeholder(t):
                # "Open this in Adobe Reader" from a dynamic (XFA) form or a portfolio: not the content, and
                # OCR of the page reads the same message. The form's own text is read from its XFA below.
                placeholder_idx.add(i)
                continue
            if t and is_unreadable_text(t):
                # Glyph codes from a font with no character map: never kept as text; OCR reads the page.
                unreadable_idx.add(i)
                scanned_idx.append(i)
                continue
            # A page with (almost) no text layer goes to OCR whether or not it lists images: wage
            # determinations, conformed copies and scans placed inside form objects draw their text
            # as vector paths or nested images, so get_images() is empty and the page was kept as "ok"
            # with no text (December 2026: 534 PDFs, 3,702 pages, served as status "ok", 0 chars).
            if len(t) < 50:
                scanned_idx.append(i)
            if t:
                page_texts[i] = t
        scanned = len(scanned_idx)
        form_text = xfa_form_text(doc) if placeholder_idx else ""
        if placeholder_idx:
            # A marker per placeholder page keeps the page count right (pages_never_read) and says why it is empty.
            for i in placeholder_idx:
                page_texts[i] = XFA_PAGE_TEXT if form_text else PLACEHOLDER_PAGE_TEXT

        def has_content() -> bool:
            return bool(form_text) or any(i not in placeholder_idx for i in page_texts)

        def unrecovered_note(notes: list[str]) -> list[str]:
            lost = sorted(i + 1 for i in unreadable_idx if i not in page_texts)
            if lost:
                shown = ", ".join(str(n) for n in lost[:20]) + (f" and {len(lost) - 20} more" if len(lost) > 20 else "")
                notes.append(f"--- [Unreadable text (a font with no character map) on page{'s' if len(lost) > 1 else ''} {shown} "
                             f"was not recovered — open original on SAM.gov] ---")
            return notes

        def final_status(st: str) -> str:
            if pages > 0 and not has_content():
                # Nothing came out of the text layer or OCR: never report an empty file as "ok".
                return NO_TEXT_STATUS if placeholder_idx else "needs_ocr"
            if st == "needs_ocr" and form_text:
                st = "ok"
            if st in ("ok", "ok_ocr", "ok_ocr_noisy") and (any(i not in page_texts for i in unreadable_idx) or (placeholder_idx and not form_text)):
                return "partly_unreadable"
            return st

        def assemble(notes: list[str]) -> str:
            parts = [f"--- Page {i+1} ---\n{page_texts[i]}" for i in sorted(page_texts)]
            if form_text:
                parts.append(f"=== Form content (dynamic XFA form; layout not kept) ===\n{form_text}")
            parts.extend(notes)
            return "\n\n".join(parts)

        base_st = "needs_ocr" if (pages > 0 and (scanned >= pages or not has_content())) else "ok"
        if not (OCR_AVAILABLE and scanned_idx):
            q.put(("final", (assemble(unrecovered_note([])), pages, scanned, final_status(base_st))))
            return
        q.put(("partial", (assemble([]), pages, scanned, base_st)))

        deadline = time.monotonic() + OCR_BUDGET_SECONDS
        targets = scanned_idx[:MAX_OCR_PAGES_PER_PDF]
        ocr_used = 0
        ocr_attempted = 0
        budget_hit = False

        def run_ocr(job):
            idx, png = job
            remaining = deadline - time.monotonic()
            return idx, ocr_png_bytes(png, min(OCR_PAGE_TIMEOUT, remaining))

        futures = []
        unfinished: list[int] = []
        finished = 0
        noisy: list[int] = []
        with ThreadPoolExecutor(max_workers=min(OCR_WORKERS, len(targets))) as pool:
            for idx in targets:
                if time.monotonic() >= deadline:
                    budget_hit = True
                    break
                png = doc[idx].get_pixmap(dpi=200).tobytes("png")
                futures.append(pool.submit(run_ocr, (idx, png)))
                ocr_attempted += 1
            for fut in futures:
                try:
                    idx, ocr_t = fut.result()
                except Exception:
                    continue
                if ocr_t is None:
                    # Out of time or failed: not a blank page. Said so below instead of silently dropped
                    # (December 2026: a 30-page drawing set lost pages 1-5 to page timeouts, still "ok_ocr").
                    if idx not in page_texts:
                        unfinished.append(idx)
                    continue
                finished += 1
                if ocr_t:
                    page_texts[idx] = ocr_t
                    ocr_used += 1
                    if ocr_text_is_noise(ocr_t):
                        noisy.append(idx)
        if time.monotonic() >= deadline:
            budget_hit = True

        notes = []
        # Pages OCR never got to (budget) plus pages it started but did not finish: named, never counted as read.
        unread = sorted(set(unfinished) | {i for i in targets[ocr_attempted:] if i not in page_texts})
        shown = ", ".join(str(i + 1) for i in unread[:20]) + (f" and {len(unread) - 20} more" if len(unread) > 20 else "")
        if budget_hit:
            # December 2026: "after 34 of 34 scanned pages" when 11 of the 34 never finished. Count finished pages.
            notes.append(f"--- [OCR time budget reached: OCR finished {finished} of {len(targets)} scanned pages"
                         + (f"; page{'s' if len(unread) > 1 else ''} {shown} not read" if unread else "")
                         + " — open original on SAM.gov] ---")
        elif unread:
            notes.append(f"--- [OCR did not finish on page{'s' if len(unread) > 1 else ''} {shown} — open original on SAM.gov] ---")
        if scanned > MAX_OCR_PAGES_PER_PDF:
            notes.append(f"--- [OCR capped at {MAX_OCR_PAGES_PER_PDF} of {scanned} scanned pages — open original on SAM.gov] ---")
        if noisy:
            notes.append(noisy_ocr_note([i + 1 for i in sorted(noisy)]))
        incomplete = budget_hit or bool(unfinished)
        if ocr_used > 0:
            st = "ok_ocr_partial" if incomplete else "ok_ocr"
            # Engineering drawings OCR to symbol noise; most OCR pages noisy: say so in the status (December 2026).
            if st == "ok_ocr" and len(noisy) * 2 >= ocr_used:
                st = "ok_ocr_noisy"
        else:
            # Text-layer pages only, and OCR did not finish on the rest: partial, never a clean "ok".
            st = "partly_unreadable" if (incomplete and base_st == "ok") else base_st
        q.put(("final", (assemble(unrecovered_note(notes)), pages, scanned, final_status(st))))
    finally:
        try:
            doc.close()
        except Exception:
            pass


def _extract_text_inner(data: bytes, filename: str) -> tuple[str, int, int, str]:
    # By the bytes, not only the name: renamed old-format files, RTF named .doc, and so on.
    ext = real_ext(data, Path(filename).suffix.lower())
    if ext == "encrypted":
        return "", 0, 0, "encrypted_office_file"
    if ext == ".pdf":
        # Synchronous helper path (tests / direct calls); production goes through extract_text_from_bytes.
        import queue as _queue
        q = _queue.Queue()
        try:
            _extract_pdf(data, q)
        except Exception as e:
            return "", 0, 0, f"pdf_error:{type(e).__name__}"
        res = None
        while not q.empty():
            res = q.get()[1]
        return res or ("", 0, 0, "pdf_error:NoResult")
    elif ext == ".docx":
        try:
            doc = Document(io.BytesIO(data))
            parts = [p.text for p in doc.paragraphs if p.text.strip()]
            seen = {p.strip() for p in parts}
            for tbl in doc.tables:
                for row in tbl.rows:
                    cells = [c.text.strip() for c in row.cells if c.text.strip()]
                    if cells:
                        parts.append(" | ".join(cells))
                        seen.update(line.strip() for c in cells for line in c.split("\n"))
            extra = docx_uncovered_paragraphs(data, seen)
            if extra:
                parts.append("=== Text boxes, content controls and nested tables ===\n" + "\n".join(extra))
            text = "\n".join(parts)
            return text, 0, 0, ("ok" if text.strip() else NO_TEXT_STATUS)
        except Exception as e:
            return "", 0, 0, f"docx_error:{type(e).__name__}"
    elif ext in {".xlsx", ".xlsm"}:
        try:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            parts = []
            total_sheets = len(wb.sheetnames)
            for sheet in wb.sheetnames[:30]:
                ws = wb[sheet]
                rows_out = []
                for idx, row in enumerate(ws.iter_rows(values_only=True)):
                    if idx > 1000:
                        rows_out.append("... [truncated >1,000 rows]")
                        break
                    vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                    if vals:
                        rows_out.append(" | ".join(vals))
                if rows_out:
                    parts.append(f"=== Sheet: {sheet} ===\n" + "\n".join(rows_out))
            if total_sheets > 30:
                parts.append(f"... [truncated: {total_sheets - 30} additional sheets omitted — open original on SAM.gov]")
            wb.close()
            text = "\n\n".join(parts)
            return text, 0, 0, ("ok" if text.strip() else NO_TEXT_STATUS)
        except Exception as e:
            return "", 0, 0, f"xlsx_error:{type(e).__name__}"
    elif ext == ".rtf":
        try:
            text = rtf_to_text(data)
            return text, 0, 0, ("ok" if text.strip() else NO_TEXT_STATUS)
        except Exception as e:
            return "", 0, 0, f"rtf_error:{type(e).__name__}"
    elif ext in TEXT_EXTS:
        try:
            text = decode_text_bytes(data)
            return text, 0, 0, ("ok" if text.strip() else NO_TEXT_STATUS)
        except Exception as e:
            return "", 0, 0, f"text_error:{type(e).__name__}"
    elif ext in {".doc", ".xls", ".pptx"}:
        # Pure-Python readers (olefile for Word 97-2003, xlrd for Excel 97-2003, the .pptx XML itself). Without
        # the library the file is labeled as skipped, as before, never as read.
        reader = {".doc": doc_text, ".xls": xls_text, ".pptx": pptx_text}[ext]
        try:
            text = reader(data)
        except ImportError:
            return "", 0, 0, f"legacy_office_skipped:{ext}"
        except OldWordFormat:
            return "", 0, 0, "legacy_office_skipped:.doc (Word 6/95 format)"
        except PermissionError:
            return "", 0, 0, "encrypted_office_file"
        except Exception as e:
            return "", 0, 0, f"{ext[1:]}_error:{type(e).__name__}"
        return text, 0, 0, ("ok" if text.strip() else NO_TEXT_STATUS)
    elif ext == ".ppt":
        # PowerPoint 97-2003 has no safe pure-Python reader; labeled, never reported as read.
        return "", 0, 0, "legacy_office_skipped:.ppt"
    else:
        return "", 0, 0, f"unsupported_ext:{ext or 'none'}"


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"


def docx_uncovered_paragraphs(data: bytes, seen: set[str]) -> list[str]:
    """Paragraphs python-docx's paragraphs and tables leave out, in document order: text boxes (forms
    converted from PDF keep all their text there; December 2026: an SF-30 amendment served as "ok" with
    over half its words missing), content controls and nested tables. Skips each text box's legacy copy
    (mc:Fallback) and paragraphs already in `seen`."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            root = ET.fromstring(zf.read("word/document.xml"))
    except Exception:
        return []
    body = root.find(f"{_W}body")
    if body is None:
        return []
    out: list[str] = []
    emitted: set[str] = set()

    def own_text(p) -> str:
        # The paragraph's own runs; a text box anchored in it is its own paragraphs, read separately.
        buf: list[str] = []

        def walk(el) -> None:
            for child in el:
                if child.tag in (f"{_W}txbxContent", _MC_FALLBACK, f"{_W}p"):
                    continue
                if child.tag == f"{_W}t":
                    buf.append(child.text or "")
                elif child.tag == f"{_W}tab":
                    buf.append("\t")
                elif child.tag in (f"{_W}br", f"{_W}cr"):
                    buf.append("\n")
                walk(child)

        walk(p)
        return "".join(buf)

    def visit(el) -> None:
        for child in el:
            if child.tag == _MC_FALLBACK:
                continue
            if child.tag == f"{_W}p":
                t = own_text(child).strip()
                if t and t not in seen and t not in emitted:
                    emitted.add(t)
                    out.append(t)
            visit(child)

    visit(body)
    return out


def unpack_recursive(data: bytes, filename: str, depth: int = 0,
                     skipped: list | None = None) -> list[tuple[str, bytes]]:
    """Members of a zip or a PDF portfolio (recursively), or the file itself. Every member left out (a skipped
    type, oversized, empty, encrypted or unreadable; a zip too large or damaged) is added to `skipped` with
    its reason: before December 2026 they were dropped with no entry, so a whole zip could vanish."""
    if skipped is None:
        skipped = []
    ext = Path(filename).suffix.lower()
    if ext not in (".zip", ".pdf") or depth >= MAX_ZIP_DEPTH:
        return [(filename, data)]

    def keep(inner_name: str, inner_bytes: bytes) -> list[tuple[str, bytes]]:
        inner_ext = Path(inner_name).suffix.lower()
        if inner_ext in (".zip", ".pdf"):
            # Same name as before for an ordinary PDF; a nested archive's or portfolio's documents under it.
            return [(f"{filename}/{n}", b) for n, b in unpack_recursive(inner_bytes, inner_name, depth + 1, inner_skipped)]
        return [(f"{filename}/{inner_name}", inner_bytes)]

    inner_skipped: list = []
    results: list[tuple[str, bytes]] = []
    if ext == ".pdf":
        # A PDF portfolio's own page only says to open it in Adobe Reader; its documents are embedded files
        # (December 2026: DLA RFQs, CDRLs and drawing sets cached as "ok" with 131 characters of that message).
        members = pdf_portfolio_members(data)
        if not members:
            return [(filename, data)]
        if sum(len(b) for _n, b in members) > MAX_ZIP_UNCOMPRESSED:
            skipped.append({"filename": filename, "status": "portfolio_too_large"})
            return [(filename, data)]
        for inner_name, inner_bytes in members:
            inner_ext = Path(inner_name).suffix.lower()
            if inner_ext in SKIP_EXTS:
                skipped.append({"filename": f"{filename}/{inner_name}", "status": f"skipped_ext:{inner_ext}"})
            elif len(inner_bytes) > MAX_FILE_BYTES:
                skipped.append({"filename": f"{filename}/{inner_name}", "bytes": len(inner_bytes), "status": "skipped_oversized"})
            elif not inner_bytes:
                skipped.append({"filename": f"{filename}/{inner_name}", "status": "member_empty"})
            else:
                results.extend(keep(inner_name, inner_bytes))
        skipped.extend({**e, "filename": f"{filename}/{e['filename']}"} if e.get("filename") else e for e in inner_skipped)
        # Nothing extractable inside: keep the portfolio itself, which is labeled as having no text.
        return results or [(filename, data)]
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = [info for info in zf.infolist() if not info.is_dir()]
            if sum(info.file_size for info in infos) > MAX_ZIP_UNCOMPRESSED:
                skipped.append({"filename": filename, "status": "zip_too_large"})
                return []
            for info in infos:
                inner_name = Path(info.filename).name
                if not inner_name or inner_name.startswith("._"):
                    continue  # resource-fork copies ("._name"): not documents
                inner_ext = Path(inner_name).suffix.lower()
                label = f"{filename}/{inner_name}"
                if inner_ext in SKIP_EXTS:
                    skipped.append({"filename": label, "status": f"skipped_ext:{inner_ext}"})
                    continue
                if info.file_size > MAX_FILE_BYTES:
                    skipped.append({"filename": label, "bytes": info.file_size, "status": "skipped_oversized"})
                    continue
                if getattr(info, "flag_bits", 0) & 0x1:
                    skipped.append({"filename": label, "status": "zip_member_encrypted"})
                    continue
                try:
                    inner_bytes = zf.read(info)
                except Exception as e:
                    skipped.append({"filename": label, "status": f"zip_member_unreadable:{type(e).__name__}"})
                    continue
                if not inner_bytes:
                    skipped.append({"filename": label, "status": "member_empty"})
                    continue
                results.extend(keep(inner_name, inner_bytes))
    except Exception as e:
        skipped.append({"filename": filename, "status": f"zip_error:{type(e).__name__}"})
        return []
    skipped.extend({**e, "filename": f"{filename}/{e['filename']}"} if e.get("filename") else e for e in inner_skipped)
    if not results and not any(str(e.get("filename", "")).startswith(f"{filename}/") or e.get("filename") == filename for e in skipped):
        skipped.append({"filename": filename, "status": "zip_empty"})
    return results


@functools.cache
def attachment_reader():
    """attachment_reader.py: beside this file on the server, one folder up in the repo. Only this job's own runs load it."""
    here = Path(__file__).resolve().parent
    path = next((p for p in (here / "attachment_reader.py", here.parent / "attachment_reader.py") if p.is_file()), None)
    if path is None:
        raise SystemExit("attachment_reader.py: not found beside the job")
    spec = importlib.util.spec_from_file_location("attachment_reader", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses look themselves up there
    spec.loader.exec_module(module)
    return module


def read_file(data: bytes, name: str, *, keep_strikes: bool | None = None) -> tuple[str, int, int, str, int]:
    """(text, pages, scanned pages, status, the reader's number) of one downloaded file, by attachment_reader.py or
    else by this file's own reader (extract_text_from_bytes). keep_strikes: None is WORD_STRIKES."""
    kind = real_ext(data, Path(name).suffix.lower())
    if (PDF_READER if kind == ".pdf" else max(READERS.get(kind, 0), reader_of(name))) > EXTRACTOR_VERSION:
        keep = WORD_STRIKES == "keep" if keep_strikes is None else keep_strikes
        return tuple(attachment_reader().read(data, name, "SAM.gov", word_strikes=not keep))
    return *extract_text_from_bytes(data, name), EXTRACTOR_VERSION


_SHEET_HEAD = re.compile(r"(?m)^=== Sheet: (.*) ===$")
_PDF_NOTES = re.compile(r"(?m)^--- .* ---[ \t]*$|^\[(?:This page (?:was read from an image|only tells viewers)|Dynamic \(XFA\) form|Unreadable text removed)[^\n]*\]$")
PDF_PARTLY = {"ok_ocr_partial", "partly_unreadable"}  # read, but not every page; the text says which are missing
_OLD_NOTES = re.compile(r"(?m)^=== Text boxes, content controls and nested tables ===$|^\.\.\. \[truncated.*$|^=== Sheet: .* ===$")


def pdf_wording(text: str, new: str = "") -> str:
    """The older text of a PDF without what a new reading is there to replace: pages of letter codes, also ones that are so in
    part when `new` has read them from their image, the message to open the file in Adobe Reader, and the older reader's notes."""
    parts = _PAGE_SPLIT.split(hide_coded_pages(text))
    now = _PAGE_SPLIT.split(new)
    from_image = {mark for mark, page in zip(now[1::2], now[2::2]) if page.lstrip().startswith(IMAGE_PAGE_TEXT)}
    reader = attachment_reader()
    kept = [page for mark, page in zip(["", *parts[1::2]], parts[::2]) if not is_viewer_message(page.strip())
            and not (mark in from_image and reader.is_unreadable(page, reader.SOURCES["SAM.gov"]))]
    return _PDF_NOTES.sub("", "\n".join(kept))


def lost_wording(old: str, new: str, pdf: bool = False) -> str | None:
    """What a new reading of a file lacks of its older text, or None: a sheet, or more than MAX_LOST_WORDS of
    the distinct words. A word is there when its letters are, whatever stands around or within it. How often a word comes
    does not count (the older reader repeated merged cells), nor do its own notes, nor the numbers of a workbook, which the
    new reader shows by their format. A PDF is judged by its words and numbers without pdf_wording's exceptions, and by
    another share, as OCR does not read a page the same way every time."""
    share = MAX_LOST_PDF_WORDS if pdf else MAX_LOST_WORDS
    if pdf:
        old = pdf_wording(old, new)
    elif sheets := set(_SHEET_HEAD.findall(old)) - set(_SHEET_HEAD.findall(new)):
        return f"{len(sheets)} sheet{'s' if len(sheets) > 1 else ''}"
    word = r"[^\W\d_]{2,}" if _SHEET_HEAD.search(old) else r"[^\W_]{2,}"
    plain = unicodedata.normalize("NFKC", new).casefold()
    words = set(re.findall(word, unicodedata.normalize("NFKC", _OLD_NOTES.sub("", old)).casefold()))
    missing = words - set(re.findall(word, plain))
    if len(missing) > share * len(words):
        letters = re.sub(r"[\W_]+", "", plain)
        missing = {one for one in missing if one not in letters}
    return f"{len(missing)} of {len(words)} words" if len(missing) > share * len(words) else None


RTF_CODES = "{\\rtf"  # how a text starts that is the RTF file itself, as stored before EXTRACTOR_VERSION 2


def is_worse(old: str, new: str, status: str, pdf: bool) -> str | None:
    """Why a new reading (its text and status) is worse than the older text, or None: it failed, is empty or lacks wording."""
    if not old:
        return None
    if pdf and not status.startswith(_RETRY_PREFIXES) and not re.search(r"\w", pdf_wording(old)):
        return None  # there is nothing to lose
    if status not in WHOLE and not (pdf and status in PDF_PARTLY) or not new.strip():
        return status
    if old.startswith(RTF_CODES):
        return None  # codes of the format, not wording
    lost = lost_wording(old, new, pdf)
    return f"it lacks {lost}" if lost else None


def why_older_stays(old: str, new: str, status: str, data: bytes, name: str) -> str | None:
    """Why the text an older reader gave a file is kept instead of a new reading, or None. It is when there is some and the new
    reading failed or is empty, was cut and is shorter, or lacks wording (lost_wording). What the new one leaves out
    because it is struck out in the file is not lost: a marked-up file is judged by its text with that in it."""
    if is_transient_status(status) or (old and status == "ok_cut" and len(new) < len(old)):
        return status
    pdf = real_ext(data, Path(name).suffix.lower()) == ".pdf"
    worse = is_worse(old, new, status, pdf)
    if worse and not pdf and attachment_reader().STRUCK_FILE in new:
        text, _pages, _scanned, st, _version = read_file(data, name, keep_strikes=True)
        worse = is_worse(old, text, st, pdf) if st in WHOLE else worse
    return worse


# --- Corrections to stored text ------------------------------------------------------------------------------
# The Grants.gov attachments job loads this file and corrects its own text with its own functions; it uses none of these.

# The first two are the hosted server's words (deploy/sam-gov/src/attachments.ts), which knows such pages by them.
UNREADABLE_PAGE_TEXT = "[Unreadable text removed: this page's font has no character map, so its text did not extract. Open the original on SAM.gov.]"
IMAGE_PAGE_TEXT = "[This page was read from an image. Check figures against the original file.]"

_PAGE_SPLIT = re.compile(r"^(---\s*Page\s+\d+\s*---)[ \t]*$", re.M)
_JOB_NOTES = re.compile(r"^(?:--- \[|=== Form content \()", re.M)  # after the last page's text
# What \s is in the hosted server's rules; Python's also has some control characters, which these rules count.
_JS_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_NOT_COUNTED = re.compile(f"[{_JS_SPACE}_.\\-\u2013\u2014=*|\u2022\u00b7\u2500-\u257f]")
_NOT_SPACE = re.compile(f"[^{_JS_SPACE}]")
_LETTER_SHIFTS = (28, 29)
_COMMON_WORDS = frozenset((
    "the and for with that this from any not are will shall have been must which other all has may was "
    "were its their such under each page date name number contract contractor section type system price item description "
    "quantity unit total government project work office service services agency requirements required drawing notes").split())
_SHIFTED_WORDS = [{"".join(chr(ord(ch) - by) for ch in form): word for word in _COMMON_WORDS
                   for form in (word, word.capitalize(), word.upper())} for by in _LETTER_SHIFTS]
# "the", "and" or "for" shifted: most files have none of these and stop here.
_SHIFTED_HINTS = ("WKH", "DQG", "IRU", "7KH", "$QG", ")RU", "7+(", "$1'", ")25", "XLI", "ERH", "JSV", "8LI", "%RH", "*SV", "8,)", "%2(", "*36")
_CONTROL_RE = re.compile("[\x01-\x08\x0e-\x1f\x7f-\x9f]")
_NO_VOWEL = "B-DF-HJ-NP-TV-XZb-df-hj-np-tv-xz"
_NO_WORD = re.compile(f"[{_NO_VOWEL}]+\\Z|.*?[{_NO_VOWEL}]{{5}}")


@functools.lru_cache(maxsize=None)
def _is_suspect(ch: str) -> bool:
    """A control, private-use or unassigned character: a page without any is not judged by them."""
    return ch == "\ufffd" or (ch not in _JS_SPACE and unicodedata.category(ch) in ("Cc", "Cn", "Co"))


def _has_suspect(text: str) -> bool:
    return any(map(_is_suspect, set(text)))


def is_glyph_codes(text: str) -> bool:
    """The hosted server's isUnreadableText, character for character."""
    if not _has_suspect(text):
        return False
    counted = _NOT_COUNTED.sub("", text)
    n = len(counted) + sum(ch > "\uffff" for ch in counted)  # it counts UTF-16 units
    if n < 20:
        return False
    kinds = Counter("\ufffd" if ch == "\ufffd" else unicodedata.category(ch) for ch in counted)
    return (kinds["Cc"] + kinds["Cn"] + kinds["\ufffd"]) / n >= 0.04 or kinds["Co"] / n >= 0.3


def is_coded_letters(text: str) -> bool:
    """The hosted server's isCodedText: letters that stand for other letters. Drawings, part lists and equipment
    tables have few words either way, so they are not taken for it."""
    if any(hint in text for hint in _SHIFTED_HINTS):
        words = re.split(f"[{_JS_SPACE}\x01-\x1f]+", text)
        plain = sum(re.sub(r"[.,;:()]", "", word).lower() in _COMMON_WORDS for word in words)
        for shifted in _SHIFTED_WORDS:
            found = [shifted[word] for word in words if word in shifted]
            if len(found) > plain and len(set(found)) >= 3:
                return True
    control = len(_CONTROL_RE.findall(text))
    if not control or control < 0.01 * sum(1 + (ch > "\uffff") for ch in _NOT_SPACE.findall(text)):
        return False
    words = re.findall("[A-Za-z\u00c0-\u024f]{4,}", text)
    return len(words) >= 20 and sum(not _NO_WORD.match(word) for word in words) < 0.75 * len(words)


# The commonest pairs of letters in the words of 300 stored files: half of a word's pairs are among them, and few of a coded word's.
_COMMON_PAIRS = frozenset((
    "on er ti in nt re at te en io or co es ed al ra it de ct ce me st ac ic th ng an ro se tr le pr ar ri ta ve li ec is ns ma si em ll nc pe pa ca ha fi "
    "ur di na ne ss su el to he il la vi nd qu as ch om ni ea po ge rt wi hi fo ov et ts ie ci pl ai rm da ir ou un us ol lo ui ia ag id cl rs sh mi fe iv").split())


@functools.lru_cache(maxsize=65536)
def _is_ordinary(word: str) -> bool:
    if not word.isascii() or _NO_WORD.match(word):
        return False
    low = word.lower()
    return 2 * sum(low[i:i + 2] in _COMMON_PAIRS for i in range(len(low) - 1)) >= len(low) - 1


def is_mostly_words(text: str) -> bool:
    """The hosted server's isMostlyWords: a page that reads as words although it has many control characters, such as one
    with a code where each space should be, or a readable page with a coded footer."""
    counted = _NOT_SPACE.findall(text)
    n = sum(1 + (ch > "\uffff") for ch in counted)
    control = len(_CONTROL_RE.findall(text))
    if 2 * control > n or sum(unicodedata.category(ch) == "Co" for ch in counted) >= 0.3 * n:
        return False
    words = re.findall("[A-Za-z\u00c0-\u024f]{4,}", text)
    if len(words) < 8 or sum(word.isascii() and not _NO_WORD.match(word) for word in words) < 0.3 * len(words):
        return False
    pieces = re.split(f"[{_JS_SPACE}\x01-\x1f]+", text)
    if any(20 * sum(piece in shifted for piece in pieces) > len(words) for shifted in _SHIFTED_WORDS):
        return False
    return sum(len(word) for word in words if _is_ordinary(word)) >= 0.25 * (n - control)


def _spaced(page: str) -> str:
    """A page of words with a space for each control code that stands where one should be: between two pieces of text,
    next to an ordinary word at least as often as only among coded ones. Codes for something else, such as a full stop, stay."""
    for code in sorted(set(_CONTROL_RE.findall(page))):
        coded = words = 0
        for at in re.finditer(code, page):
            before = re.search(r"[^\s\x01-\x1f\x7f-\x9f]+\Z", page[max(0, at.start() - 40):at.start()])
            after = re.match(r"[^\s\x01-\x1f\x7f-\x9f]+", page[at.end():at.end() + 40])
            if before and after:
                pair = [re.sub(r"\A[^A-Za-z]+|[^A-Za-z]+\Z", "", piece[0]) for piece in (before, after)]
                if any(len(word) > 3 and _is_ordinary(word) or word.lower() in _COMMON_WORDS for word in pair):
                    words += 1
                elif re.search(r"[^\W\d_]{3}", f"{before[0]} {after[0]}"):
                    coded += 1
        if words >= 2 and words >= coded:
            page = page.replace(code, " ")
    return page


def _shift_symbol_page(page: str) -> str:
    return fix_symbol_font_text(page) if re.search("[\uf020-\uf07e]", page) else page


def hide_coded_pages(text: str) -> str:
    """The hosted server's note in place of every page it judges unreadable, and spaces in one of words with a code for
    each (_spaced). The job's own notes at the end stay."""
    if not (any(hint in text for hint in _SHIFTED_HINTS) or _has_suspect(text)):
        return text
    parts = _PAGE_SPLIT.split(text)
    for i in range(2 if len(parts) > 1 else 0, len(parts), 2):
        page = _shift_symbol_page(re.sub("[\uf0a7\uf0b7\uf076]", "\u2022", re.sub("\r\n?", "\n", parts[i].replace("\0", ""))))
        if not (is_glyph_codes(page) or is_coded_letters(page)):
            continue
        if is_mostly_words(page):
            parts[i] = _spaced(parts[i])
            continue
        notes = _JOB_NOTES.search(parts[i])
        rest = parts[i][notes.start():] if notes else ""
        parts[i] = ("\n" if i else "") + UNREADABLE_PAGE_TEXT + ("\n\n" if rest or i + 1 < len(parts) else "") + rest
    return "".join(parts)


_JOINED = str.maketrans({"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl", "\ufb05": "st", "\ufb06": "st"})
# Other alphabets' letters that a common font uses for ti, tt and ff: only read that way within a Latin word.
_FONT_JOINED = {"\u019f": "ti", "\u01a9": "tt", "\u01af": "ff"}


def plain_letters(text: str) -> str:
    if not any("\ufb00" <= ch <= "\ufb06" or ch in _FONT_JOINED for ch in set(text)):
        return text
    text = text.translate(_JOINED)
    if re.search("[\u1ea0-\u1ef9]", text):
        return text  # Vietnamese, which has one of the three as a letter
    return re.sub("(?<=[A-Za-z])[\u019f\u01a9\u01af]|[\u019f\u01a9\u01af](?=[A-Za-z])", lambda found: _FONT_JOINED[found[0]], text)


# Signs of symbol fonts at the start of a line. The same code is a bullet in one font and a Greek letter, a number sign or
# part of a formula in another ("\uf0b1 5 percent", "\uf0a3 0.7 cm"), so only these are read, and those of the second line only
# before words. What is left keeps its code.
_SIGNS = {"\uf0b7": "\u2022", "\uf0a7": "\u2022", "\uf0d8": "\u2022", "\uf06f": "\u2610", "\uf0a8": "\u2610", "\uf0fc": "\u2713", "\uf0fe": "\u2713", "\uf02d": "-"}
_SIGNS_BEFORE_WORDS = {"\uf076": "\u2022", "\uf06e": "\u2022", "\uf06c": "\u2022", "\uf09f": "\u2022", "\uf070": "\u2610", "\uf071": "\u2610", "\uf072": "\u2610",
                       "\uf0a0": "\u2610", "\uf0a3": "\u2610", "\uf0fd": "\u2612", "\uf078": "\u2612"}
_SIGN = re.compile("(?m)^([ \t]*)(?:([%s])(?=\\s*(?:[^\\s\ue000-\uf8ff]|[%s]|\\Z))|([%s])(?=\\s*(?:[^\\W\\d_]|\\d+[a-z]\\.|[\"'(\u2018\u201c]|[%s])))" % (
    "".join(_SIGNS), "".join(_SIGNS | _SIGNS_BEFORE_WORDS), "".join(_SIGNS_BEFORE_WORDS), "".join(_SIGNS | _SIGNS_BEFORE_WORDS)))

# Choices side by side ("\uf06fRFQ \uf0a8IFB \uf078RFP") are read together or not at all: half of them would mislead.
_BOX_CODES = "\uf06f\uf0a8\uf0fe\uf0fd\uf078"
_BOX_LINE = re.compile("(?m)^(?=(?:.*[%s\u2610\u2612\u2713]){2}).*[%s].*$" % (_BOX_CODES, _BOX_CODES))
_BOX_IN_LINE = re.compile("(?m)(?<![^\\s\u2610\u2612\u2713])[%s](?=[ \t]*(?:[^\\W\\d_]|[,.;]|$))" % _BOX_CODES)


def plain_symbols(text: str) -> str:
    """Bullets and boxes of symbol fonts, and pages set wholly in one (fix_symbol_font_text)."""
    if not any("\uf020" <= ch <= "\uf0ff" or ch in "\x98\u03bf" for ch in set(text)):
        return text
    if re.search("[\uf020-\uf07e]", text):
        text = "".join(_shift_symbol_page(part) for part in _PAGE_SPLIT.split(text))
        text = text.replace("\uf020", " ")
    text = _SIGN.sub(lambda found: found[1] + (_SIGNS | _SIGNS_BEFORE_WORDS)[found[2] or found[3]], text)
    if re.search("[%s]" % _BOX_CODES, text):
        text = _BOX_LINE.sub(lambda line: _BOX_IN_LINE.sub(lambda box: (_SIGNS | _SIGNS_BEFORE_WORDS)[box[0]], line[0]), text)
    text = re.sub("(?m)^([ \t]*)[\x98\u03bf](?=[ \t]+\\S)", "\\1\u2022", text)
    # Within a line too. F06F is also the o of a word in such a font, so there it must stand alone.
    text = re.sub("(?<![\uf021-\uf07e])\uf06f(?![\uf021-\uf07e])", "\u2610", text)
    return text.translate({0xF02D: "-", 0xF0B7: "\u2022"})


# First parts of real compounds, which keep their hyphen, and last parts that are never words of their own.
_PREFIXES = frozenset("all anti by co counter cross de ex extra full half high in inter intra long low macro mid micro mini multi near non "
                      "off on one out over part post pre pro re self semi short single sub super two three four five un under up well year".split())
_SUFFIXES = frozenset("able al ally ance ate ated ation ations ed ence ences er ers es ible ing ings ity ive ization ly ment mental ments "
                      "ness sion sions sive tion tional tions tive ture tures ty".split())
_SPLIT_WORD = re.compile(r"(?<![\w@./:=-])([A-Za-z]{2,})[-\u00ad\u2010] ?\n([a-z]{2,})(?![\w@/-]|\.\w)([.,;:)]*)[ \t]*")


def join_split_words(text: str) -> str:
    """Rejoins words a PDF splits at the end of a line, when the whole is clearly one word: it stands elsewhere in the
    file, or its second part is only ever an ending. A compound written with its hyphen elsewhere keeps it."""
    while True:
        rest = _SPLIT_WORD.sub("\n", text)
        if rest == text:
            return text
        words = {word.lower() for word in re.findall(r"(?<![\w-])[A-Za-z]{2,}(?![\w-])", rest)}
        compounds = {word.lower() for word in re.findall(r"(?<![\w-])[A-Za-z]{2,}-[A-Za-z]{2,}", rest)}

        def one(found: re.Match) -> str:
            first, last = found[1].lower(), found[2]
            whole = first + last in words or (first not in _PREFIXES and last not in words and last in _SUFFIXES)
            return f"{found[1]}{found[2]}{found[3]}\n" if whole and f"{first}-{last}" not in compounds else found[0]

        joined = _SPLIT_WORD.sub(one, text)
        if joined == text:
            return text
        text = joined  # a word joined here can show that another is one word


def drop_false_cut_marks(text: str) -> str:
    """Without "... [truncated >1,000 rows]" (or >500) on a sheet with under a tenth of that many lines: the sheet's other
    rows were formatted but empty. The hosted server takes a sheet for cut from nine tenths on; between the two the mark stays."""
    if "\n... [truncated >" not in text:
        return text
    parts = re.split(r"(?m)^(=== Sheet: .* ===)$", text)
    for i in range(2, len(parts), 2):
        mark = re.search(r"(?m)^\.\.\. \[truncated >([\d,]+) rows\]$", parts[i])
        if mark and sum(bool(line.strip()) for line in parts[i][:mark.start()].split("\n")) < 0.1 * int(mark[1].replace(",", "")):
            parts[i] = parts[i][:mark.start()].removesuffix("\n") + parts[i][mark.end():]
    return "".join(parts)


_EXTRA_HEAD = "=== Text boxes, content controls and nested tables ===\n"


def _lacks_only_hyphens(short: str, full: str) -> bool:
    """Whether `short` is `full` without one or more of its hyphens."""
    if len(short) >= len(full):
        return False
    at = 0
    for ch in full:
        if at < len(short) and short[at] == ch:
            at += 1
        elif ch != "-":
            return False
    return at == len(short)


def drop_hyphen_copies(text: str) -> str:
    """Without the paragraphs in a Word file's last section that are there already, but for a non-breaking hyphen that one
    of the two ways of reading them leaves out."""
    body, head, extra = text.partition(_EXTRA_HEAD)
    if not head:
        return text
    full: dict[str, list[str]] = {}
    lines = {line.strip() for line in body.split("\n")}
    for line in lines:
        if "-" in line:
            full.setdefault(line.replace("-", ""), []).append(line)
    kept = [line for line in extra.split("\n") if line.strip() in lines or not any(
        _lacks_only_hyphens(line.strip(), one) for one in full.get(line.strip().replace("-", ""), ()))]
    if len(kept) == extra.count("\n") + 1:
        return text
    return body + head + "\n".join(kept) if any(line.strip() for line in kept) else body.removesuffix("\n")


def label_image_pages(text: str) -> str:
    """IMAGE_PAGE_TEXT at the head of every page that has words or figures (for a fully scanned file)."""
    parts = _PAGE_SPLIT.split(text)
    for i in range(2, len(parts), 2):
        page = parts[i].lstrip()
        if re.search(r"\w", page) and not page.startswith((IMAGE_PAGE_TEXT, UNREADABLE_PAGE_TEXT, PLACEHOLDER_PAGE_TEXT, XFA_PAGE_TEXT, "--- [")):
            parts[i] = f"\n{IMAGE_PAGE_TEXT}\n{page}"
    return "".join(parts)


def retouch(text: str, kind: str, status: str | None, pages: int | None, scanned: int | None) -> tuple[str, list[str]]:
    """Stored text with what can be corrected without the file (RETOUCH), and the names of the corrections that changed
    it. kind: the file's extension; pages: set for PDFs, whatever their name. Doing it twice changes nothing more."""
    pdf = bool(pages) or kind == ".pdf"
    steps = [("coded_pages", hide_coded_pages, pdf), ("joined_letters", plain_letters, True), ("symbols", plain_symbols, True),
             ("split_words", join_split_words, pdf), ("cut_marks", drop_false_cut_marks, not pdf),
             ("hyphen_copies", drop_hyphen_copies, not pdf),
             # As in refresh_blob_flags: every page went to OCR, and OCR gave the text.
             ("image_labels", label_image_pages, bool(pages) and (scanned or 0) >= pages and (status or "").startswith("ok_ocr"))]
    changed = []
    for name, correct, applies in steps:
        if RETOUCH[name] and applies and (new := correct(text)) != text:
            text = new
            changed.append(name)
    return text, changed


# The copy this server answers from (sam-notices-copy.py repairs it). R2 is its backup, used while the server is off.
SERVING_DB = Path(os.environ.get("SAM_ATTACHMENTS_SERVING_DB", "/var/lib/sam-history/db/sam-attachments.sqlite"))
WAITING_FOR_R2 = "waiting for R2"  # updated_at of a bundle R2 does not have yet; the repair job leaves it alone


def save_for_serving(key: str, payload: bytes, updated_at: str) -> bool:
    """Puts a bundle (or _status.json) where the query server reads it. False when there is no copy here yet."""
    if not SERVING_DB.exists():
        return False
    # No answer can be read while a change is written, and none can start while the writer waits for one that is being
    # read. So: one bundle at a time, held in memory until it is committed (cache_size; past it SQLite would lock
    # answers out early), and a wait of at most a quarter of a second before letting the readers go first.
    deadline = time.monotonic() + 30.0
    while True:
        con = None
        try:
            con = sqlite3.connect(SERVING_DB, timeout=0.25, isolation_level=None)
            con.execute(f"PRAGMA cache_size = -{65536 + 4 * len(payload) // 1024}")
            con.execute("BEGIN IMMEDIATE")
            con.execute("INSERT OR REPLACE INTO objects (key, updated_at, body) VALUES (?, ?, ?)", (key, updated_at, payload))
            con.execute("COMMIT")
            return True
        except sqlite3.Error as e:
            if "locked" not in str(e) or time.monotonic() > deadline:
                print(f"  [WARN] could not save {key} to the serving copy: {e}", flush=True)
                return False
        finally:
            if con is not None:
                con.close()
        time.sleep(0.5)


def upload_to_r2(client: httpx.Client, account_id: str, bucket: str, token: str, key: str, payload: bytes, content_type: str = "application/gzip") -> bool:
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/r2/buckets/{bucket}/objects/{key}"
    for attempt in range(3):
        try:
            r = client.put(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": content_type,
                },
                content=payload,
                timeout=30.0,
            )
            if r.status_code in (200, 201):
                return True
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            print(f"  [R2 ERR] {key}: HTTP {r.status_code} {r.text[:150]}", flush=True)
            return False
        except Exception as e:
            time.sleep(2 ** attempt)
            if attempt == 2:
                print(f"  [R2 EXC] {key}: {e}", flush=True)
    return False


def fetch_window_notices(client: httpx.Client, api_key: str, d_from: date, d_to: date, stats: Counter | None = None):
    """Yield active notices in [d_from, d_to] in batches of 500 (SAM v2 offset is 0-based page index).
    A search that ends on an empty or short page before its own total is counted in stats
    (search_shortfall), so the run's status fails instead of reporting success on part of the window."""
    page = 0
    total = None
    seen = 0
    page_size = 500
    pf = d_from.strftime("%m/%d/%Y")
    pt = d_to.strftime("%m/%d/%Y")
    while total is None or page * page_size < total:
        r = None
        for attempt in range(5):
            try:
                r = client.get(
                    "https://api.sam.gov/opportunities/v2/search",
                    params={
                        "api_key": api_key,
                        "postedFrom": pf,
                        "postedTo": pt,
                        "limit": page_size,
                        "offset": page,
                    },
                    timeout=90.0,
                )
                if r.status_code == 429:
                    print(f"  [SAM 429] search page={page}, sleeping {10 * (attempt + 1)}s...", flush=True)
                    time.sleep(10.0 * (attempt + 1))
                    continue
                if r.status_code >= 500:
                    print(f"  [SAM {r.status_code}] search page={page}, retry {attempt + 1}/5...", flush=True)
                    time.sleep(5.0 * (2 ** attempt))
                    continue
                r.raise_for_status()
                break
            except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.RemoteProtocolError, httpx.ConnectError) as e:
                wait = 5.0 * (2 ** attempt)
                print(f"  [SAM NET ERR] {type(e).__name__} page={page}, retry {attempt + 1}/5 in {wait:.0f}s...", flush=True)
                time.sleep(wait)
                r = None
        if r is None or r.status_code != 200:
            st_code = r.status_code if r is not None else "network_error"
            print(f"  [SAM SEARCH ABORT] page={page} failed after 5 retries (status={st_code}).", flush=True)
            raise RuntimeError(f"sam_search_aborted: page={page} status={st_code}")
        data = r.json()
        rem = r.headers.get("X-RateLimit-Remaining") or r.headers.get("x-ratelimit-remaining")
        if rem is not None:
            print(f"  [SAM QUOTA] X-RateLimit-Remaining={rem}", flush=True)
            if int(rem) < MIN_API_QUOTA_RESERVE:
                print(f"  [CIRCUIT BREAKER] Remaining API quota ({rem}) < {MIN_API_QUOTA_RESERVE}; stopping cleanly.", flush=True)
                raise RuntimeError(f"api_quota_reserve_reached: remaining={rem}")
        total = int(data.get("totalRecords", 0))
        batch = data.get("opportunitiesData") or []
        if batch:
            print(f"  [SEARCH {pf}..{pt}] page={page} ({page * page_size}/{total}) got={len(batch)}", flush=True)
        for opp in batch:
            yield opp
        seen += len(batch)
        page += 1
        if not batch or len(batch) < page_size:
            short = total - seen
            if short > 0 and stats is not None:
                print(f"  [SEARCH SHORT] {pf}..{pt}: page {page - 1} returned {len(batch)}; got {seen} of {total}", flush=True)
                stats["search_shortfall"] += short
            break
        time.sleep(0.5)





def delete_from_r2(client: httpx.Client, account_id: str, bucket: str, token: str, key: str) -> bool:
    url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/r2/buckets/{bucket}/objects/{key}"
    for attempt in range(3):
        try:
            r = client.delete(url, headers={"Authorization": f"Bearer {token}"}, timeout=30.0)
            if r.status_code in (200, 204, 404):
                return True
        except Exception:
            pass
        time.sleep(1.0 * (attempt + 1))
    return False


def prune_old_attachments(client: httpx.Client, account_id: str, bucket: str, token: str, conn: sqlite3.Connection, retention_days: int = 90, max_per_run: int = 500) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).strftime("%Y-%m-%d")
    rows = conn.execute(
        "SELECT notice_id, r2_key FROM notices WHERE posted_date IS NOT NULL AND posted_date != '' AND posted_date < ? ORDER BY posted_date ASC LIMIT ?",
        (cutoff, max_per_run),
    ).fetchall()
    pruned = 0
    for notice_id, r2_key in rows:
        key = r2_key or f"notices/{notice_id}.json.gz"
        if delete_from_r2(client, account_id, bucket, token, key):
            forget_notice(conn, notice_id)
            pruned += 1
    if pruned:
        conn.commit()
        print(f"  [PRUNE] removed {pruned} notices older than {cutoff} ({retention_days}d retention)", flush=True)
    return pruned


def forget_notice(conn: sqlite3.Connection, notice_id: str) -> None:
    """Drops a notice from every table (its blobs stay: other notices may share them)."""
    for table in ("notices", "notice_links", "notice_files", "requeue", "rebundles"):
        conn.execute(f"DELETE FROM {table} WHERE notice_id = ?", (notice_id,))


def newest_posted_date(conn: sqlite3.Connection) -> str | None:
    """The newest posted date (YYYY-MM-DD) among notices whose attachments were extracted."""
    row = conn.execute(
        "SELECT MAX(substr(posted_date, 1, 10)) FROM notices WHERE posted_date IS NOT NULL AND posted_date != ''"
    ).fetchone()
    return row[0] if row and row[0] else None


def federal_holidays(year: int) -> set[date]:
    """The year's federal holidays, plus the weekday observed when one falls on a weekend."""
    def nth(month: int, weekday: int, n: int) -> date:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last_may = date(year, 5, 31)
    days = {nth(1, 0, 3), nth(2, 0, 3), last_may - timedelta(days=last_may.weekday()),
            nth(9, 0, 1), nth(10, 0, 2), nth(11, 3, 4)}
    # New Year's Day of the next year too: on a Saturday it is observed on December 31 of this one.
    for d in (date(year, 1, 1), date(year, 6, 19), date(year, 7, 4), date(year, 11, 11), date(year, 12, 25),
              date(year + 1, 1, 1)):
        days |= {d, d + timedelta(days={5: -1, 6: 1}.get(d.weekday(), 0))}
    return {d for d in days if d.year == year}


def posted_lag_days(newest: str | None, now: datetime) -> float | None:
    """Days from the end of the newest posted date (UTC) to now, not counting weekends and federal
    holidays (little or nothing is posted on them); None when there is no usable date."""
    if not newest:
        return None
    try:
        d = date.fromisoformat(str(newest)[:10])
    except ValueError:
        return None
    end = datetime(d.year, d.month, d.day, tzinfo=timezone.utc) + timedelta(days=1)
    lag = now - end
    start = end
    while start < now:
        if start.weekday() >= 5 or start.date() in federal_holidays(start.year):
            lag -= min(now, start + timedelta(days=1)) - start
        start += timedelta(days=1)
    return round(lag.total_seconds() / 86400, 2)


# Per-link outcomes that leave a notice unuploaded and are retried next run (see run_sync).
_TRANSIENT_STAT_PREFIXES = ("head_http_", "s3_head_http_", "dl_http_", "err_", "transient_", "http_429")


def health_problems(stats: dict, newest: str | None, now: datetime, *, tripped: bool = False,
                    check_run: bool = True) -> list[str]:
    """Why this run's status is not ok; empty when it is."""
    problems = []
    if tripped:
        problems.append("circuit_breaker_tripped")
    if stats.get("r2_failed"):
        problems.append(f"r2_failed={stats['r2_failed']}")
    changed, uploaded = int(stats.get("notices_changed", 0)), int(stats.get("r2_uploaded", 0))
    if check_run and changed and not uploaded and not tripped:
        causes = sorted(((k, v) for k, v in stats.items() if k.startswith(_TRANSIENT_STAT_PREFIXES) and v),
                        key=lambda kv: -kv[1])[:3]
        why = ", ".join(f"{k}={v}" for k, v in causes) or "no per-link error counted"
        problems.append(f"processed {changed} changed notices but uploaded 0 ({why})")
    if check_run and int(stats.get("search_shortfall", 0)) > SEARCH_SHORTFALL_LIMIT:
        problems.append(f"SAM search ended early: {stats['search_shortfall']} notices of the window were never returned")
    if (check_run and int(stats.get("queue_due", 0)) and not int(stats.get("queue_tried", 0)) and not tripped
            and not stats.get("queue_quiet")):
        problems.append(f"retry queue has {stats['queue_due']} notices due but tried none")
    lag = posted_lag_days(newest, now)
    if lag is None:
        problems.append("no extracted notice has a posted date")
    elif lag > MAX_POSTED_LAG_DAYS:
        problems.append(f"newest extracted posted_date {newest} is {lag:.1f} days behind "
                        f"(limit {MAX_POSTED_LAG_DAYS:g})")
    return problems


def queue_coverage(conn: sqlite3.Connection, now: datetime) -> dict:
    """What the status reports about coverage: the oldest posted date kept, notices still incomplete, the retry
    queue, files waiting to be read again, and bundles from before the queue not yet indexed."""
    def one(sql: str, *args):
        try:
            row = conn.execute(sql, args).fetchone()
            return row[0] if row else None
        except sqlite3.Error:
            return None

    cutoff = (now - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")
    oldest_queued = one("SELECT MIN(queued_at) FROM requeue WHERE state='pending'")
    oldest_days = None
    if oldest_queued:
        try:
            oldest_days = round((now - datetime.fromisoformat(oldest_queued)).total_seconds() / 86400, 1)
        except ValueError:
            pass
    return {
        "coverage_from": one("SELECT MIN(substr(posted_date, 1, 10)) FROM notices WHERE posted_date >= ?", cutoff),
        "retention_days": RETENTION_DAYS,
        "incomplete_notices": int(one("SELECT COUNT(*) FROM notices WHERE complete = 0") or 0),
        "queue_pending": int(one("SELECT COUNT(*) FROM requeue WHERE state='pending'") or 0),
        "queue_oldest_days": oldest_days,
        "queue_dropped": int(one("SELECT COUNT(*) FROM requeue WHERE state='dropped'") or 0),
        "files_to_reextract": int(one("SELECT COUNT(*) FROM blobs b WHERE requeue IS NOT NULL AND EXISTS "
                                      "(SELECT 1 FROM notice_files nf WHERE nf.sha256 = b.sha256)") or 0),
        "files_unchecked": int(one(f"SELECT COUNT(*) FROM blobs WHERE checked IS NULL OR checked != {_reader_sql()}") or 0),
        "bundles_unindexed": int(one("SELECT COUNT(*) FROM notices WHERE indexed = 0 AND posted_date >= ?", cutoff) or 0),
    }


def reread_kind(conn: sqlite3.Connection) -> str | None:
    """Which files are read again now, as a key of REREADS: the first kind of which a file waits in a notice that can be queued."""
    return next((why for why in REREADS if conn.execute(
        "SELECT 1 FROM blobs b JOIN notice_files nf ON nf.sha256 = b.sha256 JOIN notices n ON n.notice_id = nf.notice_id "
        "WHERE b.requeue=? AND nf.gone IS NULL AND n.indexed = 1 AND n.posted_date >= ? LIMIT 1", (why, _retention_cutoff())).fetchone()), None)


def reread_status(conn: sqlite3.Connection, now: datetime, why: str | None = None) -> dict:
    """How far reading files again has come for one kind (REREADS; without `why` the one at work, else the last one that was),
    in distinct files that a notice still holds or held.
    distinct_done counts every one that is settled; kept_old and not_downloadable are the ones among them whose text
    stayed that of the older reader, because the new reading failed or gave less, or SAM.gov no longer gives the file."""
    counts: dict[str, dict[str, int]] = {}
    for pdf, how, count in conn.execute(f"SELECT {_IS_PDF}, reread, COUNT(*) FROM blobs WHERE reread IS NOT NULL GROUP BY 1, 2"):
        counts.setdefault(PDF_REREAD if pdf else REREAD, {})[how] = count
    why = why or reread_kind(conn) or (PDF_REREAD if PDF_REREAD in counts else REREAD)
    ended = counts.get(why, {})
    done = sum(ended.values())
    left = conn.execute("SELECT COUNT(DISTINCT b.sha256) FROM blobs b JOIN notice_files nf ON nf.sha256 = b.sha256 "
                        "WHERE b.requeue = ?", (why,)).fetchone()[0]
    return {"kind": REREADS[why] if done + left else None, "distinct_total": done + left, "distinct_done": done,
            "kept_old": ended.get("kept_old", 0), "not_downloadable": ended.get("not_downloadable", 0),
            "paused_until": reread_paused_until(conn, now)}


def retouch_status(conn: sqlite3.Connection) -> dict:
    """How far the corrections to stored text have come: cached files, and the bundles that hold a corrected one. While
    they are being undone text_rev is 0 and the counts are of files put back."""
    rev = 0 if RETOUCH_MODE == "undo" else TEXT_REV
    total, done = conn.execute("SELECT COUNT(*), COALESCE(SUM(COALESCE(text_rev, 0) = ?), 0) FROM blobs", (rev,)).fetchone()
    bundles, rebuilt = conn.execute("SELECT COUNT(*), COALESCE(SUM(done), 0) FROM rebundles").fetchone()
    return {"total": total, "done": done, "bundles_total": bundles, "bundles_done": rebuilt, "text_rev": rev}


def write_sync_status(
    r2_client: httpx.Client,
    cf_account: str,
    r2_bucket: str,
    cf_token: str,
    conn: sqlite3.Connection,
    *,
    days_window: int,
    stats: dict | None = None,
    tripped: bool = False,
    last_error: str | None = None,
    check_run: bool = True,
    originals: Originals | None = None,
) -> dict:
    """Write status.json (and R2 _status.json, which is public: without LOCAL_STATUS). ok is False when health_problems finds anything or
    last_error is set; last_error then lists every problem. check_run=False skips the per-run test
    (for --write-status-only and crashed runs, which have no run counters)."""
    row_n = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(files_extracted), 0), COALESCE(SUM(gz_bytes), 0) FROM notices"
    ).fetchone()
    row_ocr = conn.execute("SELECT COUNT(*) FROM blobs WHERE status='ok_ocr'").fetchone()
    st = stats or {}
    now = datetime.now(timezone.utc)
    coverage = queue_coverage(conn, now)
    # When a run last uploaded new or re-extracted text: the hosted get_opportunity answer cache keys on it.
    changed_at = now.isoformat() if any(int(st.get(k, 0)) for k in ("r2_uploaded", "saved_for_serving", "rebundled")) else None
    if changed_at is None:
        try:
            changed_at = json.loads((BASE_DIR / "status.json").read_text()).get("changed_at")
        except Exception:
            changed_at = None
    newest = newest_posted_date(conn)
    problems = health_problems(st, newest, now, tripped=tripped, check_run=check_run and stats is not None)
    if last_error:
        problems.insert(0, str(last_error))
    key_exp = os.environ.get("SAM_API_KEY_EXPIRES", "").strip() or None
    key_days_left = None
    if key_exp:
        try:
            exp_dt = datetime.strptime(key_exp, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            key_days_left = (exp_dt.date() - datetime.now(timezone.utc).date()).days
        except Exception:
            pass
    payload = {
        "last_run_at": now.isoformat(),
        "ok": not problems,
        "key_expires": key_exp,
        "key_days_left": key_days_left,
        "days_window": int(days_window),
        "notices_total": int(row_n[0] or 0),
        "files_total": int(row_n[1] or 0),
        "ocr_total": int(row_ocr[0] or 0),
        "r2_mb": round((row_n[2] or 0) / 1e6, 2),
        "last_run_uploaded": int(st.get("r2_uploaded", 0)),
        "last_run_unchanged": int(st.get("notices_unchanged", 0)),
        "last_run_429s": int(st.get("http_429", 0)),
        "last_run_r2_failed": int(st.get("r2_failed", 0)),
        "last_run_seen": int(st.get("notices_seen", 0)),
        "last_run_changed": int(st.get("notices_changed", 0)),
        "last_run_no_links": int(st.get("notices_no_links", 0)),
        "last_run_s3_head_refused": int(st.get("s3_head_refused", 0)),
        "newest_posted_date": newest,
        "posted_lag_days": posted_lag_days(newest, now),
        "max_posted_lag_days": MAX_POSTED_LAG_DAYS,
        "last_error": ("; ".join(problems)[:300] if problems else None),
        "changed_at": changed_at,
        "extractor_version": EXTRACTOR_VERSION,
        **coverage,
        "last_run_queue_tried": int(st.get("queue_tried", 0)),
        "last_run_queue_completed": int(st.get("queue_completed", 0)),
        "last_run_reextracted": int(st.get("blobs_reextracted", 0)),
        "last_run_indexed": int(st.get("bundles_indexed", 0)),
        "reread": reread_status(conn, now),
        "repair": repair_status(conn),
        "retouch": retouch_status(conn),
        "originals": (originals or Originals()).status(),
        "index": search_index_status(),
    }
    try:
        (BASE_DIR / "status.json").write_bytes(json.dumps(payload, indent=2).encode("utf-8"))
    except Exception:
        pass
    raw = json.dumps({k: v for k, v in payload.items() if k not in LOCAL_STATUS}, indent=2).encode("utf-8")
    save_for_serving("_status.json", raw, "")
    if not upload_to_r2(r2_client, cf_account, r2_bucket, cf_token, "_status.json", raw, content_type="application/json"):
        print("  [WARN] could not upload _status.json to R2", flush=True)
    return payload


LOCAL_STATUS = ("reread", "repair", "retouch", "originals", "index")  # in status.json only

_RESOURCE_ID_RE = re.compile(r"/files/([0-9a-fA-F]{32})(?:/|$|\?)")


def link_key(url: str) -> str:
    """A stable key for an attachment link: its SAM.gov resource id, else the URL without its query string."""
    m = _RESOURCE_ID_RE.search(url or "")
    return m.group(1).lower() if m else (url or "").split("?", 1)[0]


def public_download_url(resource_id: str) -> str:
    """SAM.gov's public download link for an attachment (no API key; redirects to the file)."""
    return f"{SAM_PUBLIC_OPPS}/v3/opportunities/resources/files/{resource_id}/download"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _retention_cutoff() -> str:
    return (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")


class RunContext:
    """What one run shares across notices: clients, the database, counters, SAM.gov pacing and the 429 breaker."""

    def __init__(self, conn, sam_client, r2_client, cf_account: str, r2_bucket: str, cf_token: str) -> None:
        self.conn, self.sam_client, self.r2_client = conn, sam_client, r2_client
        self.cf_account, self.r2_bucket, self.cf_token = cf_account, r2_bucket, cf_token
        self.stats: Counter = Counter()
        self.last_req = 0.0
        self.consec_429 = 0
        self.tripped = False
        self.total_raw_bytes = 0
        self.total_gz_bytes = 0
        self.processed: set[str] = set()
        self.originals = Originals()
        self.reread_until: float | None = None  # while files are read again (reread_notice): no further one is started then
        self.t0 = time.time()

    def pace(self, interval: float) -> None:
        wait = (interval + random.uniform(0.05, 0.15)) - (time.time() - self.last_req)
        if wait > 0:
            time.sleep(wait)
        self.last_req = time.time()

    def throttled(self, code: int) -> None:
        """A 429/503 from SAM.gov: back off, and stop the run after MAX_CONSECUTIVE_429 in a row."""
        self.stats["http_429"] += 1
        self.consec_429 += 1
        backoff = 10 * (2 ** (self.consec_429 - 1))
        print(f"  [THROTTLE {code}] consecutive={self.consec_429}, sleeping {backoff}s...", flush=True)
        if self.consec_429 >= MAX_CONSECUTIVE_429:
            print("  [CIRCUIT BREAKER] 3 consecutive throttles — stopping cleanly to protect IP.", flush=True)
            self.tripped = True
            return
        time.sleep(backoff)


def _blob_row(conn: sqlite3.Connection, sha: str):
    return conn.execute(
        "SELECT text_chars, pdf_pages, scanned_pages, status, text_gz, extractor_version, attempts, text_rev, requeue, filename, tried "
        "FROM blobs WHERE sha256=?",
        (sha,),
    ).fetchone()


def _blob_text(row) -> str:
    return strip_nul(gzip.decompress(row[4]).decode("utf-8", "replace")) if row and row[4] else ""


def _file_entry(item_name: str, sha: str, status: str, chars: int, pages, scanned, text: str, version, text_rev=None) -> dict:
    entry = {"filename": item_name, "sha256": sha, "status": status, "chars": chars,
             "pdf_pages": pages, "scanned_pages": scanned, "text": text}
    if version:
        entry["extractor_version"] = version
    if text_rev:
        entry["text_rev"] = text_rev
    return entry


def _cached_entry(item_name: str, sha: str, row) -> dict:
    """The bundle entry of a cached file (row: _blob_row). reread_tried: a newer reader was tried on it and its text stayed,
    so it is not waiting to be read again."""
    entry = _file_entry(item_name, sha, row[3], row[0], row[1], row[2], _blob_text(row), row[5], row[7])
    if (row[10] or 1) > max(row[5] or 1, EXTRACTOR_VERSION):
        entry["reread_tried"] = row[10]
    return entry


def reusable_blob(conn: sqlite3.Connection, sha: str, item_name: str, stats: Counter | None = None, *, older: bool = False) -> dict | None:
    """The bundle entry for a cached file, or None when it is not cached or should be extracted again. older: text that
    only waits for the newer reader will do, for a file that would have to be downloaded for it (reread_notice does)."""
    row = _blob_row(conn, sha)
    if not row:
        return None
    text = _blob_text(row)
    if row[7] and (row[5] or 1) < EXTRACTOR_VERSION and reader_of(item_name, row[1]) == EXTRACTOR_VERSION:
        reason = row[8]  # judged before its text was corrected, which hides what is judged
    else:
        reason = blob_requeue_reason(item_name, row[3], row[0], row[1], row[2], text, row[5], row[6], row[10])
        if reason is None and row[8] == PDF_REREAD and PDF_READER > max(row[5] or 1, row[10] or 1):
            reason = PDF_REREAD  # for its name in another notice
    if reason and not (older and reason in REREADS):
        if stats is not None:
            stats[f"blob_reextract_{reason.split(':')[0]}"] += 1
        return None
    return _cached_entry(item_name, sha, row)


def retouch_blob(conn: sqlite3.Connection, sha: str) -> tuple[str, int | None, list[str]]:
    """Corrects a cached file's text in place and marks it; its row is saved first when that changes the text. Returns the
    text, its text_rev and what was corrected."""
    row = _blob_row(conn, sha)
    text = _blob_text(row)
    if RETOUCH_MODE == "undo":
        return text, row[7], []
    # attachment_reader.py leaves nothing to correct.
    new, fixes = (text, []) if (row[5] or 1) > EXTRACTOR_VERSION else retouch(text, Path(row[9] or "").suffix.lower(), row[3], row[1], row[2])
    if fixes:
        save_previous(conn, sha)
        conn.execute("UPDATE blobs SET text_gz=?, text_chars=? WHERE sha256=?", (gzip.compress(new.encode("utf-8")), len(new), sha))
    conn.execute("UPDATE blobs SET text_rev=? WHERE sha256=?", (TEXT_REV, sha))
    return new, TEXT_REV, fixes


def extract_items(ctx: RunContext, unpacked: list[tuple[str, bytes]], skipped: list) -> tuple[list[dict], list[dict], bool]:
    """Extracts (or takes from the cache) each file of one link. Returns bundle entries, their (name, sha) for
    notice_links, and whether any extraction failed for a temporary reason."""
    conn, stats = ctx.conn, ctx.stats
    files, items, transient = [], [], False
    read_any = False
    for item_name, item_bytes in unpacked:
        if not item_bytes:
            stats["zip_skipped"] += 1
            skipped.append({"filename": item_name, "status": "zip_skipped"})
            continue
        sha = hashlib.sha256(item_bytes).hexdigest()
        ctx.originals.keep(item_bytes, sha)
        cached = reusable_blob(conn, sha, item_name, stats)
        if cached:
            stats["dedupe_hits"] += 1
            files.append(cached)
            items.append({"filename": item_name, "sha256": sha})
            continue
        old = _blob_row(conn, sha)
        if old and read_any and ctx.reread_until is not None and time.time() > ctx.reread_until:
            continue  # it goes on waiting; a zip can hold hundreds
        read_any = True
        text, pages, scanned, st, version = read_file(item_bytes, item_name)
        text = strip_nul(text)
        stats["unique_extracted"] += 1
        want = reader_of(item_name, pages or (old[1] if old else None))
        rereading = old is not None and want > EXTRACTOR_VERSION and (old[5] or 1) < want
        # Else it is a PDF this reader read in part, tried again.
        judged = rereading or (old is not None and version > EXTRACTOR_VERSION)
        if judged and (why := why_older_stays(_blob_text(old), text, st, item_bytes, item_name)):
            if rereading:
                settle_reread(conn, sha, want, "kept_old")
                stats["reread_kept_old"] += 1
            else:
                conn.execute("UPDATE blobs SET attempts=COALESCE(attempts, 0) + 1, requeue=NULL, checked=NULL WHERE sha256=?", (sha,))
            print(f"  [REREAD] kept the older text of {sha[:12]} ({old[0] or 0:,} characters): {why}; {len(text):,} characters", flush=True)
            files.append(_cached_entry(item_name, sha, _blob_row(conn, sha)))
            items.append({"filename": item_name, "sha256": sha})
            continue
        if old:
            stats["blobs_reextracted"] += 1
        if is_transient_status(st):
            # Never cache transient failures; keep any partial text in this bundle and retry on a later run.
            transient = True
            stats[f"transient_{st.split(':')[0]}"] += 1
            files.append(_file_entry(item_name, sha, st, len(text), pages, scanned, text, version))
            continue
        attempts = (int(old[6] or 0) + 1) if old and (old[5] or 1) == version else 1
        t_gz = gzip.compress(text.encode("utf-8")) if text else b""
        ended = "done" if rereading else None
        if old:
            save_previous(conn, sha)
            ended = ended or conn.execute("SELECT reread FROM blobs WHERE sha256=?", (sha,)).fetchone()[0]
        conn.execute(
            "INSERT OR REPLACE INTO blobs (sha256, filename, ext, raw_bytes, text_chars, pdf_pages, scanned_pages, status, "
            "text_gz, extractor_version, attempts, requeue, checked, tried, reread, reading) VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,?,?,?)",
            (sha, item_name, Path(item_name).suffix.lower(), len(item_bytes), len(text), pages, scanned, st, t_gz,
             version, attempts, want, ended, READING if version > EXTRACTOR_VERSION else None),
        )
        if rereading:
            stats["reread_done"] += 1
        if old:
            queue_rebundle(conn, sha)  # for the other notices that hold it
        retouch_blob(conn, sha)
        files.append(_cached_entry(item_name, sha, _blob_row(conn, sha)))
        items.append({"filename": item_name, "sha256": sha})
    return files, items, transient


def fetch_link(ctx: RunContext, url: str, link_i: int, interval: float) -> tuple[list[dict], list[dict], list[dict], bool]:
    """Downloads one attachment link and extracts it. Returns (bundle entries, items for notice_links, skipped
    entries, transient). transient=True means a temporary failure: the link is read again on a later run."""
    stats, sam_client = ctx.stats, ctx.sam_client
    skipped: list[dict] = []
    ctx.pace(interval)
    try:
        head_r = sam_client.head(url)
        if head_r.status_code in (401, 403):
            ctx.consec_429 = 0
            stats["restricted_auth"] += 1
            return [], [], [{"url_idx": link_i, "status": "restricted_login_required"}], False
        if head_r.status_code in (404, 410):
            ctx.consec_429 = 0
            stats[f"http_{head_r.status_code}"] += 1
            return [], [], [{"url_idx": link_i, "status": f"head_http_{head_r.status_code}"}], False
        if head_r.status_code in (429, 503):
            ctx.throttled(head_r.status_code)
            return [], [], [{"url_idx": link_i, "status": f"transient_head_http_{head_r.status_code}"}], True
        ctx.consec_429 = 0
        if not (200 <= head_r.status_code < 400):
            # Unknown/odd HEAD failure (405/5xx/...): transient, retry next run rather than
            # guessing file_{i}.bin and permanently skipping it via SKIP_EXTS.
            stats[f"head_http_{head_r.status_code}"] += 1
            return [], [], [{"url_idx": link_i, "status": f"transient_head_http_{head_r.status_code}"}], True

        fname = extract_filename(head_r.headers, "")
        s3_url = head_r.headers.get("location")
        s3_head = None
        if s3_url:
            s3_head = sam_client.head(s3_url)
            if s3_head.status_code in (403, 405):
                # Since 2026-12-17 the presigned S3 URL is signed for GET only: HEAD gets 403
                # while GET works. Skip the HEAD; size and type are checked after download.
                stats["s3_head_refused"] += 1
                s3_head = None
            elif not (200 <= s3_head.status_code < 400):
                stats[f"s3_head_http_{s3_head.status_code}"] += 1
                return [], [], [{"url_idx": link_i, "filename": fname or None,
                                 "status": f"transient_s3_head_http_{s3_head.status_code}"}], True
            if not fname and s3_head is not None:
                fname = extract_filename(s3_head.headers, "")
        ext = plausible_ext(fname)
        if ext in SKIP_EXTS:
            stats["skipped_junk_ext"] += 1
            return [], [], [{"filename": fname, "status": f"skipped_ext:{ext}"}], False

        if s3_url and s3_head is None:
            dl_r = sam_client.get(s3_url)
        elif s3_head is not None:
            cl = int(s3_head.headers.get("content-length", "0") or 0)
            if cl > MAX_FILE_BYTES:
                stats["skipped_oversized"] += 1
                return [], [], [{"filename": fname or f"file_{link_i}", "bytes": cl, "status": "skipped_oversized"}], False
            dl_r = sam_client.get(s3_url)
        else:
            dl_r = sam_client.get(url, follow_redirects=True)

        if dl_r.status_code != 200:
            stats[f"dl_http_{dl_r.status_code}"] += 1
            if dl_r.status_code in (401, 403, 404, 410) or (
                400 <= dl_r.status_code < 500 and dl_r.status_code not in (408, 425, 429)
            ):
                # Permanent dead link: record it, don't force a full notice re-download every run.
                return [], [], [{"url_idx": link_i, "filename": fname or None, "status": f"dl_http_{dl_r.status_code}"}], False
            return [], [], [{"url_idx": link_i, "filename": fname or None,
                             "status": f"transient_dl_http_{dl_r.status_code}"}], True

        raw = dl_r.content
        if not fname:
            fname = extract_filename(dl_r.headers, "")
        if not fname or not plausible_ext(fname):
            # No name, or a dot with no real type after it ("Amendment No. 1"): type from the bytes.
            sniffed = sniff_ext(raw)
            stats["ext_sniffed"] += 1
            fname = (fname or f"file_{link_i}") + sniffed
        ext = Path(fname).suffix.lower()
        if ext in SKIP_EXTS:
            stats["skipped_junk_ext"] += 1
            return [], [], [{"filename": fname, "status": f"skipped_ext:{ext}"}], False
        if len(raw) > MAX_FILE_BYTES:
            stats["skipped_oversized"] += 1
            return [], [], [{"filename": fname, "status": "skipped_oversized"}], False

        ctx.total_raw_bytes += len(raw)
        stats["files_downloaded"] += 1
        if ext == ".zip":
            stats["zips_unpacked"] += 1
            unpacked = unpack_recursive(raw, fname, skipped=skipped)
        elif ext == ".pdf":
            unpacked = unpack_recursive(raw, fname, skipped=skipped)
            if unpacked and unpacked[0][0] != fname:
                stats["portfolios_unpacked"] += 1
        else:
            unpacked = [(fname, raw)]
        files, items, transient = extract_items(ctx, unpacked, skipped)
        return files, items, skipped, transient
    except Exception as e:
        stats[f"err_{type(e).__name__}"] += 1
        return [], [], skipped + [{"url_idx": link_i, "status": f"transient_error:{type(e).__name__}"}], True


def _reuse_link(ctx: RunContext, prior, legacy: list[tuple[str, str]] | None, name: str | None,
                used_legacy: set[str]) -> tuple[list[dict], list[dict], list[dict]] | None:
    """A link already read: its bundle entries rebuilt from the cache with no download, or None when it must be
    read (not read yet, a temporary failure last time, or one of its files should be extracted again).
    `prior` is its notice_links row; `legacy` lists (filename, sha) of a bundle from before the queue, matched to
    the link by the attachment's name (the bundle's file name, or name/member for a zip or portfolio)."""
    conn, stats = ctx.conn, ctx.stats
    if prior is not None:
        items_json, skipped_json, done = prior
        if not done:
            return None
        items = json.loads(items_json or "[]")
        files = []
        for it in items:
            entry = reusable_blob(conn, it["sha256"], it["filename"], stats, older=True)
            if entry is None:
                return None
            files.append(entry)
        return files, items, json.loads(skipped_json or "[]")
    if legacy is None or not name or name in used_legacy or name.lower().endswith(".zip"):
        # A zip is read again: before 2026-12-21 a zip inside a zip was stored without the outer zip's name,
        # so its members cannot be matched to the link.
        return None
    matched = [(fn, sha) for fn, sha in legacy if fn == name or fn.startswith(name + "/")]
    if not matched or sum(1 for fn, _sha in matched if fn == name) > 1:
        return None  # nothing to match, or two attachments with the same name: read them again
    files = []
    for fn, sha in matched:
        entry = reusable_blob(conn, sha, fn, stats, older=True)
        if entry is None:
            return None
        files.append(entry)
    used_legacy.add(name)
    return files, [{"filename": fn, "sha256": sha} for fn, sha in matched], []


def enqueue(conn: sqlite3.Connection, notice_id: str, reason: str, posted_date: str | None) -> None:
    """Puts a notice on the retry queue (keeps its place and attempts when it is already there)."""
    conn.execute(
        "INSERT INTO requeue (notice_id, reason, queued_at, posted_date, attempts, state, version) "
        "VALUES (?, ?, ?, ?, 0, 'pending', ?) ON CONFLICT(notice_id) DO UPDATE SET reason = excluded.reason "
        "WHERE requeue.state = 'pending'",
        (notice_id, reason, _now_iso(), posted_date, NEWEST_READER),
    )


def process_notice(ctx: RunContext, nid: str, meta: dict, links: list[dict], *, interval: float,
                   links_hash: str | None = None) -> dict:
    """Reads one notice's attachment links and uploads its bundle. Links read before (notice_links, or a bundle
    from before the queue matched by attachment name) are rebuilt from the cache without downloading, so a
    notice stopped by the MAX_NOTICE_SECONDS limit resumes at its first unread link on the next run instead of
    starting again at link 0 (December 2026: a 205-link notice stopped near link 148 every run). At least one
    unread link is read per call, so every attempt makes progress. Returns complete / progressed / uploaded."""
    conn, stats = ctx.conn, ctx.stats
    prior = {row[0]: row[1:] for row in conn.execute(
        "SELECT link_key, items_json, skipped_json, done FROM notice_links WHERE notice_id=?", (nid,))}
    legacy = None
    if not prior:
        legacy = [(fn, sha) for fn, sha in conn.execute(
            "SELECT filename, sha256 FROM notice_files WHERE notice_id=? AND sha256 IS NOT NULL", (nid,))] or None
    used_legacy: set[str] = set()
    files: list[dict] = []
    skipped: list[dict] = []
    states: dict[str, tuple[list, list, bool]] = {}
    transient = False
    capped_remaining = 0
    read_now = 0
    progressed = False
    notice_t0 = time.time()
    scratch_dir = SCRATCH_ROOT / nid
    scratch_dir.mkdir(parents=True, exist_ok=True)
    try:
        for link_i, link in enumerate(links):
            if ctx.tripped:
                break
            key = link_key(link["url"])
            reused = _reuse_link(ctx, prior.get(key), legacy, link.get("name"), used_legacy)
            if reused is not None:
                r_files, r_items, r_skipped = reused
                stats["links_reused"] += 1
                files.extend(r_files)
                skipped.extend(r_skipped)
                states[key] = (r_items, r_skipped, True)
                continue
            if read_now and time.time() - notice_t0 > MAX_NOTICE_SECONDS:
                # Later links already read are still added from the cache above; only unread ones wait.
                capped_remaining += 1
                continue
            l_files, l_items, l_skipped, l_transient = fetch_link(ctx, link["url"], link_i, interval)
            read_now += 1
            files.extend(l_files)
            skipped.extend(l_skipped)
            states[key] = (l_items, l_skipped, not l_transient)
            if l_transient:
                transient = True
            else:
                progressed = True
        if capped_remaining:
            stats["notices_time_capped"] += 1
            skipped.append({"status": "notice_time_capped", "remaining_links": capped_remaining})
        complete = not transient and not capped_remaining and not ctx.tripped
        result = {"complete": complete, "progressed": progressed, "uploaded": False, "read": read_now}
        # Link states and the blob cache are kept even when the upload fails: the next run rebuilds from them.
        conn.execute("DELETE FROM notice_links WHERE notice_id=?", (nid,))
        conn.executemany(
            "INSERT INTO notice_links (notice_id, link_key, items_json, skipped_json, done) VALUES (?,?,?,?,?)",
            [(nid, k, json.dumps(it), json.dumps(sk), int(done)) for k, (it, sk, done) in states.items()],
        )
        conn.commit()
        if ctx.tripped or not (files or skipped):
            return result
        r2_key = f"notices/{nid}.json.gz"
        blob_obj = {
            "notice_id": nid,
            "solicitation_number": meta.get("sol", ""),
            "notice_type": meta.get("type", ""),
            "naics": meta.get("naics", ""),
            "posted_date": meta.get("posted", ""),
            "extracted_at": _now_iso(),
            "extractor_version": EXTRACTOR_VERSION,
            "total_links": len(links),
            "files": files,
            "skipped": skipped,
        }
        gz_bytes = gzip.compress(json.dumps(blob_obj).encode("utf-8"))
        if save_for_serving(r2_key, gz_bytes, WAITING_FOR_R2):
            stats["saved_for_serving"] += 1
        if not upload_to_r2(ctx.r2_client, ctx.cf_account, ctx.r2_bucket, ctx.cf_token, r2_key, gz_bytes):
            stats["r2_failed"] += 1
            enqueue(conn, nid, "r2_failed", meta.get("posted"))
            conn.commit()
            return result
        ctx.total_gz_bytes += len(gz_bytes)
        stats["r2_uploaded"] += 1
        result["uploaded"] = True
        old = conn.execute("SELECT links_hash FROM notices WHERE notice_id=?", (nid,)).fetchone()
        # An incomplete notice keeps a row (so it is pruned at 90 days like the rest; December 2026: bundles of
        # notices with temporary errors were never pruned) with no links hash, so the search reads it again.
        updated_at = _now_iso()
        stored_hash = (links_hash if links_hash is not None else (old[0] if old else None)) if complete else None
        conn.execute(
            "INSERT OR REPLACE INTO notices (notice_id, solicitation_number, notice_type, naics, posted_date, links_hash, "
            "link_count, files_extracted, gz_bytes, r2_key, updated_at, complete, indexed) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1)",
            (nid, meta.get("sol", ""), meta.get("type", ""), meta.get("naics", ""), meta.get("posted", ""), stored_hash,
             len(links), len(files), len(gz_bytes), r2_key, updated_at, int(complete)),
        )
        conn.execute("DELETE FROM notice_files WHERE notice_id=?", (nid,))
        conn.executemany("INSERT INTO notice_files (notice_id, filename, sha256) VALUES (?,?,?)",
                         [(nid, f["filename"], f["sha256"]) for f in files if f.get("sha256")])
        if complete:
            conn.execute("DELETE FROM requeue WHERE notice_id=? AND state='pending'", (nid,))
        else:
            enqueue(conn, nid, "time_capped" if capped_remaining else "transient", meta.get("posted"))
        conn.execute("UPDATE rebundles SET done=1 WHERE notice_id=?", (nid,))
        conn.commit()
        save_for_serving(r2_key, gz_bytes, updated_at)
        return result
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)


def fetch_public_notice(ctx: RunContext, nid: str) -> dict | None:
    """Whether a notice is still active and its public attachment links, from SAM.gov's public pages (no API key).
    None on a temporary failure."""
    base = f"{SAM_PUBLIC_OPPS}/v2/opportunities/{nid}"
    ctx.pace(QUEUE_REQUEST_INTERVAL)
    r = ctx.sam_client.get(base, timeout=30.0)
    if r.status_code in (404, 410):
        ctx.consec_429 = 0
        return {"active": False, "why": f"http_{r.status_code}"}
    if r.status_code in (429, 503):
        ctx.throttled(r.status_code)
        return None
    if r.status_code != 200:
        return None
    ctx.consec_429 = 0
    d = r.json()
    if d.get("archived") or d.get("deleted"):
        return {"active": False, "why": "archived" if d.get("archived") else "deleted"}
    links = fetch_public_links(ctx, nid)
    if links is None:
        return None
    data2 = d.get("data2") or {}
    return {"active": True, "links": links, "sol": data2.get("solicitationNumber") or "",
            "type": data2.get("type") or "", "posted": (d.get("postedDate") or "")[:10]}


def fetch_public_links(ctx: RunContext, nid: str) -> list[dict] | None:
    """A notice's public attachment links ({url, name}), from SAM.gov's public pages. None on a temporary failure."""
    ctx.pace(QUEUE_REQUEST_INTERVAL)
    r = ctx.sam_client.get(f"{SAM_PUBLIC_OPPS}/v3/opportunities/{nid}/resources", timeout=30.0)
    if r.status_code in (429, 503):
        ctx.throttled(r.status_code)
        return None
    if r.status_code == 404:
        attachments = []
    elif r.status_code != 200:
        return None
    else:
        attachments = [a for g in ((r.json().get("_embedded") or {}).get("opportunityAttachmentList") or [])
                       for a in (g.get("attachments") or [])]
    return [{"url": public_download_url(a["resourceId"]), "name": a.get("name")} for a in attachments
            if a.get("resourceId") and a.get("type", "file") == "file" and a.get("accessLevel", "public") == "public"
            and str(a.get("deletedFlag", "0")) != "1"]


def queue_is_quiet(now: datetime | None = None) -> bool:
    """Whether it is the time of day (QUEUE_QUIET_UTC) in which the queue starts no notice."""
    start, _, end = QUEUE_QUIET_UTC.partition("-")
    return start <= f"{now or datetime.now(timezone.utc):%H:%M}" < end


def reread_paused_until(conn: sqlite3.Connection, now: datetime) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key='reread_paused_until'").fetchone()
    return row[0] if row and row[0] > now.isoformat() else None


def settle_reread(conn: sqlite3.Connection, sha: str, reader: int, how: str) -> None:
    """A file keeps the text it has and is not read again; its bundles are rebuilt to say so."""
    conn.execute("UPDATE blobs SET tried=?, reread=?, requeue=NULL WHERE sha256=?", (reader, how, sha))
    queue_rebundle(conn, sha)


def waiting_files(conn: sqlite3.Connection, nid: str, why: str | None) -> dict[str, str]:
    """The notice's files of the kind now read again (reread_kind) that wait for the newer reader: {sha256: name}."""
    return dict(conn.execute("SELECT nf.sha256, nf.filename FROM notice_files nf JOIN blobs b ON b.sha256 = nf.sha256 "
                             "WHERE nf.notice_id=? AND b.requeue=? AND nf.gone IS NULL ORDER BY nf.rowid DESC", (nid, why)))


def reread_notice(ctx: RunContext, nid: str, deadline: float, why: str) -> str:
    """Downloads and reads again the files of a finished notice that wait for the newer reader, and only those; each
    distinct file once, whatever number of notices hold it. Changes the cache alone: rebundle_local puts the text in
    every bundle that holds the file, and all else in a bundle stays. A kept original is read without a download; for the
    other files each link that gave a file before is asked first, then the notice's list of attachments; a file neither
    gives any more is marked gone. Returns "done", "stopped" (time, quiet hours, throttled) or "failed" (a temporary
    failure: the rest is tried again in a later run). Whether SAM.gov
    has archived the notice is not asked: its files can still be there, and its bundle is still served."""
    conn, stats = ctx.conn, ctx.stats
    asked, failed = set(), False

    def stopped() -> bool:
        return ctx.tripped or time.time() > deadline or queue_is_quiet()

    def read(url: str) -> None:
        nonlocal failed
        asked.add(url)
        _files, _items, skipped, transient = fetch_link(ctx, url, len(asked) - 1, QUEUE_REQUEST_INTERVAL)
        # 400 is what SAM.gov answers for a file it no longer has.
        failed |= transient and not any(e.get("status") == "transient_head_http_400" for e in skipped)
        conn.commit()

    ctx.reread_until = deadline
    if ctx.originals.folder is not None:
        for sha, name in waiting_files(conn, nid, why).items():
            if stopped():
                return "stopped"
            try:
                data = ctx.originals.get(sha)
            except OSError:
                data = None
            if data is not None:
                extract_items(ctx, [(name, data)], [])
                conn.commit()
    waiting = waiting_files(conn, nid, why)
    for key, items in conn.execute("SELECT link_key, items_json FROM notice_links WHERE notice_id=? AND done=1 ORDER BY rowid", (nid,)).fetchall():
        held = {item["sha256"] for item in json.loads(items or "[]")}
        if "/" in key or not held & waiting.keys():  # a key with a slash is an address, not a resource id
            continue
        if stopped():
            return "stopped"
        read(public_download_url(key))
        waiting = waiting_files(conn, nid, why)
    if waiting and not failed:
        if stopped():
            return "stopped"
        try:
            listed = fetch_public_links(ctx, nid)
        except Exception as e:
            stats[f"queue_err_{type(e).__name__}"] += 1
            listed = None
        if listed is None:
            return "stopped" if ctx.tripped else "failed"
        for sha, name in waiting.items():
            # By name, as in _reuse_link; a file of a zip inside a zip may be stored without the outer one's name.
            links = [link["url"] for link in listed if link["name"] and (name == link["name"] or name.startswith(link["name"] + "/"))]
            if not links and "/" in name:
                links = [link["url"] for link in listed if (link["name"] or "").lower().endswith(".zip")]
            for url in links:
                if url in asked or sha not in waiting_files(conn, nid, why):
                    continue
                if stopped():
                    return "stopped"
                read(url)
        waiting = waiting_files(conn, nid, why)
    if ctx.tripped or (waiting and stopped()):  # the time can end within a zip
        return "stopped"
    if waiting and failed:
        return "failed"
    mark_gone(conn, nid, waiting)
    return "done"


def mark_gone(conn: sqlite3.Connection, nid: str, shas) -> None:
    conn.executemany("UPDATE notice_files SET gone=1 WHERE notice_id=? AND sha256=?", [(nid, sha) for sha in shas])


def settle_gone(ctx: RunContext) -> None:
    """Files that wait for the newer reader and that none of their notices gives any more keep their text for good."""
    conn = ctx.conn
    for sha, in conn.execute("SELECT b.sha256 FROM blobs b JOIN notice_files nf ON nf.sha256 = b.sha256 WHERE b.requeue IN (?, ?) "
                             "GROUP BY b.sha256 HAVING COUNT(*) = COUNT(nf.gone)", tuple(REREADS)).fetchall():
        settle_reread(conn, sha, NEWEST_READER, "not_downloadable")
        ctx.stats["reread_not_downloadable"] += 1
    conn.commit()


def run_queue(ctx: RunContext, budget_s: float) -> None:
    """Works the retry queue within budget_s, at most about one SAM.gov request a second: unfinished notices first,
    oldest queued first, then finished ones to read again, newest posted first (REREAD_SQL). Three throttles in a row
    while reading again pause that for the next REREAD_PAUSE_RUNS runs and are not a failed run; on unfinished
    notices they trip the breaker as in the search. Starts no notice while queue_is_quiet().
    Files that wait for the newer reader (one kind at a time, reread_kind) come before anything else of their notice (reread_notice).
    A notice leaves the queue when it is complete, archived or deleted on SAM.gov, past the 90-day window, or
    after MAX_QUEUE_IDLE_ATTEMPTS runs in a row with no progress. Each attempt reads at least one new link."""
    conn, stats = ctx.conn, ctx.stats
    deadline = time.time() + budget_s
    now = _now_iso()
    cutoff = _retention_cutoff()
    due = conn.execute(
        f"SELECT notice_id, posted_date, attempts, {REREAD_SQL} AS reread, reason FROM requeue "
        "WHERE state='pending' AND (next_try_at IS NULL OR next_try_at <= ?) "
        "ORDER BY reread, CASE WHEN reread THEN posted_date END DESC, queued_at, rowid", (now,)).fetchall()
    due = [row for row in due if row[0] not in ctx.processed]  # already read by the search this run
    if paused := reread_paused_until(conn, datetime.now(timezone.utc)):
        print(f"  [QUEUE] reading again is paused until {paused[:16]}Z", flush=True)
        due = [row for row in due if not row[3]]
    stats["queue_due"] = len(due)

    def drop(nid: str, why: str) -> None:
        conn.execute("UPDATE requeue SET state='dropped', reason=?, version=? WHERE notice_id=?", (why, NEWEST_READER, nid))
        stats[f"queue_dropped_{why}"] += 1

    rereading = False
    why = reread_kind(conn)
    for nid, posted, attempts, reread, reason in due:
        if ctx.tripped or time.time() > deadline:
            break
        if queue_is_quiet():
            stats["queue_quiet"] = 1
            print(f"  [QUEUE] stopped for the quiet hours ({QUEUE_QUIET_UTC} UTC)", flush=True)
            break
        rereading = bool(reread)
        stats["queue_tried"] += 1
        if posted and str(posted)[:10] < cutoff:
            drop(nid, "expired")
            conn.commit()
            continue
        if reread and conn.execute("SELECT 1 FROM notices WHERE notice_id=?", (nid,)).fetchone():
            before = len(waiting_files(conn, nid, why))
            outcome = reread_notice(ctx, nid, deadline, why) if before else "done"  # none: read with another notice
            ctx.reread_until = None
            if outcome == "stopped":
                conn.commit()
                continue  # nothing else can start either
            if outcome == "failed":
                left = waiting_files(conn, nid, why)
                attempts = 0 if len(left) < before else attempts + 1
                if attempts < MAX_QUEUE_IDLE_ATTEMPTS:
                    nxt = (datetime.now(timezone.utc) + timedelta(hours=QUEUE_RETRY_HOURS * attempts)).isoformat() if attempts else None
                    conn.execute("UPDATE requeue SET attempts=?, next_try_at=? WHERE notice_id=?", (attempts, nxt, nid))
                    conn.commit()
                    continue
                mark_gone(conn, nid, left)
            if (reason or "").removeprefix("file:") in REREADS:  # else it is here for another file, too
                conn.execute("DELETE FROM requeue WHERE notice_id=?", (nid,))
                stats["queue_completed"] += 1
                conn.commit()
                continue
        try:
            info = fetch_public_notice(ctx, nid)
        except Exception as e:
            stats[f"queue_err_{type(e).__name__}"] += 1
            info = None
        if info is None:
            attempts += 1
            if attempts >= MAX_QUEUE_IDLE_ATTEMPTS:
                drop(nid, "idle")
            else:
                conn.execute("UPDATE requeue SET attempts=?, next_try_at=? WHERE notice_id=?",
                             (attempts, (datetime.now(timezone.utc) + timedelta(hours=QUEUE_RETRY_HOURS * attempts)).isoformat(), nid))
            conn.commit()
            continue
        if not info["active"]:
            drop(nid, "inactive")
            conn.commit()
            continue
        if not info["links"]:
            drop(nid, "no_links")
            conn.commit()
            continue
        row = conn.execute("SELECT solicitation_number, notice_type, naics, posted_date FROM notices WHERE notice_id=?", (nid,)).fetchone()
        meta = {"sol": (row[0] if row else None) or info["sol"], "type": (row[1] if row else None) or info["type"],
                "naics": (row[2] if row else None) or "", "posted": (row[3] if row else None) or posted or info["posted"]}
        result = process_notice(ctx, nid, meta, info["links"], interval=QUEUE_REQUEST_INTERVAL)
        ctx.processed.add(nid)
        if result["complete"]:
            stats["queue_completed"] += 1
        elif conn.execute("SELECT 1 FROM requeue WHERE notice_id=? AND state='pending'", (nid,)).fetchone():
            attempts = 0 if result["progressed"] else attempts + 1
            if attempts >= MAX_QUEUE_IDLE_ATTEMPTS:
                drop(nid, "idle")
            else:
                # Progress: due again next run. None: wait longer each time.
                nxt = None if result["progressed"] else (datetime.now(timezone.utc) + timedelta(hours=QUEUE_RETRY_HOURS * attempts)).isoformat()
                conn.execute("UPDATE requeue SET attempts=?, next_try_at=? WHERE notice_id=?", (attempts, nxt, nid))
        conn.commit()

    if ctx.tripped and rereading:
        # Half an interval more than the runs to skip, so that the one after them is not held up by a few seconds.
        until = datetime.fromtimestamp(ctx.t0, timezone.utc) + timedelta(hours=RUN_HOURS * (REREAD_PAUSE_RUNS + 0.5))
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('reread_paused_until', ?)", (until.isoformat(),))
        conn.commit()
        print(f"  [QUEUE] throttled while reading again; paused until {until:%Y-%m-%d %H:%M}Z", flush=True)
        ctx.tripped, ctx.consec_429 = False, 0
    settle_gone(ctx)
    if stats["reread_done"] or stats["reread_kept_old"] or stats["reread_not_downloadable"]:
        st = reread_status(conn, datetime.now(timezone.utc), why)
        print(f"  [REREAD] {st['kind']}: read again {stats['reread_done']}, kept the older text of {stats['reread_kept_old']}, no longer "
              f"downloadable {stats['reread_not_downloadable']} | all: {st['distinct_done']}/{st['distinct_total']} distinct files", flush=True)


def refresh_blob_flags(ctx: RunContext, budget_s: float = FLAG_BUDGET_SECONDS) -> None:
    """Works out, once per reader number, which cached files should be read again (blobs.requeue), and
    labels older OCR of drawings that reads as noise in place. Notices holding a relabeled file are queued so
    their bundles are rebuilt (from the cache, no download)."""
    conn, stats = ctx.conn, ctx.stats
    deadline = time.time() + budget_s
    due = [row[0] for row in conn.execute(f"SELECT sha256 FROM blobs WHERE checked IS NULL OR checked != {_reader_sql()}")]
    for start in range(0, len(due), 500):
        if time.time() >= deadline:
            break
        for sha in due[start:start + 500]:
            fn, st, chars, pages, scanned, t_gz, version, attempts, tried, flagged, reader = conn.execute(
                "SELECT filename, status, text_chars, pdf_pages, scanned_pages, text_gz, extractor_version, attempts, tried, requeue, "
                f"{_reader_sql()} FROM blobs WHERE sha256=?", (sha,)).fetchone()
            pdf = bool(pages) or (fn or "").lower().endswith(".pdf")
            needs_text = pdf and (version or 1) < max(EXTRACTOR_VERSION, PDF_READER) and (st or "").startswith(("ok", "partly"))
            text = strip_nul(gzip.decompress(t_gz).decode("utf-8", "replace")) if (needs_text and t_gz) else None
            if pdf:  # its name in another notice counts, too
                fn = next((name for name, in conn.execute("SELECT filename FROM notice_files WHERE sha256=?", (sha,)) if AMENDED_NAME.search(name or "")), fn)
            reason = blob_requeue_reason(fn, st, chars, pages, scanned, text, version, attempts, tried)
            if reason is None and pdf and flagged and max(version or 1, tried or 1) < PDF_READER > EXTRACTOR_VERSION:
                reason = PDF_REREAD  # judged before its text was corrected, which can hide the gap
            if reason is None and st == "ok_ocr" and (version or 1) < EXTRACTOR_VERSION and text and pages and (scanned or 0) >= pages:
                noisy = noisy_ocr_pages(text)
                if noisy and len(noisy) * 2 >= len(_PAGE_MARKER_RE.findall(text)):
                    new_text = text + "\n\n" + noisy_ocr_note(noisy)
                    save_previous(conn, sha)
                    conn.execute("UPDATE blobs SET status='ok_ocr_noisy', text_gz=?, text_chars=? WHERE sha256=?",
                                 (gzip.compress(new_text.encode("utf-8")), len(new_text), sha))
                    stats["blobs_relabeled_noisy"] += 1
                    for (nid, posted) in conn.execute(
                            "SELECT n.notice_id, n.posted_date FROM notice_files nf JOIN notices n ON n.notice_id = nf.notice_id "
                            "WHERE nf.sha256 = ? AND n.indexed = 1", (sha,)).fetchall():
                        enqueue(conn, nid, "rebundle", posted)
            conn.execute("UPDATE blobs SET requeue=?, checked=? WHERE sha256=?", (reason, reader, sha))
            if reason:
                stats["blobs_flagged"] += 1
        conn.commit()


def r2_object_url(ctx: RunContext, key: str) -> str:
    return f"https://api.cloudflare.com/client/v4/accounts/{ctx.cf_account}/r2/buckets/{ctx.r2_bucket}/objects/{key}"


def r2_get_object(ctx: RunContext, key: str) -> bytes | None | bool:
    """An R2 object's bytes; None when it does not exist; False on any other failure."""
    try:
        r = ctx.r2_client.get(r2_object_url(ctx, key), headers={"Authorization": f"Bearer {ctx.cf_token}"}, timeout=60.0)
    except Exception:
        return False
    if r.status_code == 404:
        return None
    return r.content if r.status_code == 200 else False


def r2_list_keys(ctx: RunContext, prefix: str) -> list[str] | None:
    """Every key under prefix (Cloudflare's R2 list API, 1,000 a page); None on failure."""
    keys, cursor = [], None
    url = f"https://api.cloudflare.com/client/v4/accounts/{ctx.cf_account}/r2/buckets/{ctx.r2_bucket}/objects"
    for _page in range(1000):
        params = {"prefix": prefix, "per_page": "1000", **({"cursor": cursor} if cursor else {})}
        try:
            r = ctx.r2_client.get(url, params=params, headers={"Authorization": f"Bearer {ctx.cf_token}"}, timeout=60.0)
            data = r.json() if r.status_code == 200 else None
        except Exception:
            return None
        if not data or not data.get("success"):
            return None
        keys.extend(o["key"] for o in data.get("result") or [] if o.get("key"))
        info = data.get("result_info") or {}
        cursor = info.get("cursor")
        if not info.get("is_truncated") or not cursor:
            return keys
    return keys


def _read_bundle(ctx: RunContext, key: str) -> dict | None | bool:
    obj = r2_get_object(ctx, key)
    if obj is None or obj is False:
        return obj
    try:
        return json.loads(gzip.decompress(obj))
    except Exception:
        return False


def adopt_orphan_bundles(ctx: RunContext) -> None:
    """Once: bundles in R2 with no notices row (uploaded for notices that had a temporary error, which got no row
    before 2026-12-21, so they were never pruned or retried) get an incomplete row (indexed=0, queued by the
    index) or, past the 90-day window, are deleted."""
    conn = ctx.conn
    if conn.execute("SELECT 1 FROM meta WHERE key='orphans_adopted'").fetchone():
        return
    keys = r2_list_keys(ctx, "notices/")
    if keys is None:
        print("  [WARN] could not list R2 bundles; orphan check retried next run", flush=True)
        return
    known = {row[0] for row in conn.execute("SELECT notice_id FROM notices")}
    cutoff = _retention_cutoff()
    for key in keys:
        nid = key[len("notices/"):].removesuffix(".json.gz")
        if not nid or nid in known:
            continue
        bundle = _read_bundle(ctx, key)
        if not isinstance(bundle, dict):
            continue
        posted = str(bundle.get("posted_date") or "")
        if posted and posted[:10] < cutoff:
            if delete_from_r2(ctx.r2_client, ctx.cf_account, ctx.r2_bucket, ctx.cf_token, key):
                ctx.stats["orphans_pruned"] += 1
            continue
        conn.execute(
            "INSERT OR IGNORE INTO notices (notice_id, solicitation_number, notice_type, naics, posted_date, links_hash, link_count, "
            "files_extracted, gz_bytes, r2_key, updated_at, complete, indexed) VALUES (?,?,?,?,?,NULL,?,?,0,?,?,0,0)",
            (nid, bundle.get("solicitation_number") or "", bundle.get("notice_type") or "", bundle.get("naics") or "", posted,
             int(bundle.get("total_links") or 0), len(bundle.get("files") or []), key, _now_iso()))
        ctx.stats["orphans_adopted"] += 1
    conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('orphans_adopted', ?)", (_now_iso(),))
    conn.commit()


def index_legacy_bundles(ctx: RunContext, budget_s: float) -> None:
    """Reads bundles uploaded before the queue existed (R2, oldest posted first, within budget_s) to record which
    files each notice holds (notice_files), and queues the notice when a file should be read again, the bundle
    disagrees with the cache (a relabeled file), or the bundle is incomplete (links never read, temporary errors).
    This is the one-time re-extract of the ~2,200 stale files cached before December 21, 2026."""
    conn, stats = ctx.conn, ctx.stats
    deadline = time.time() + budget_s
    last = 0.0
    rows = conn.execute(
        "SELECT notice_id, r2_key, posted_date, complete FROM notices WHERE indexed = 0 AND posted_date >= ? "
        "ORDER BY posted_date, notice_id LIMIT 20000", (_retention_cutoff(),)).fetchall()
    for n, (nid, key, posted, complete) in enumerate(rows):
        if time.time() > deadline:
            break
        wait = INDEX_REQUEST_INTERVAL - (time.time() - last)
        if wait > 0:
            time.sleep(wait)
        last = time.time()
        bundle = _read_bundle(ctx, key or f"notices/{nid}.json.gz")
        if bundle is False:
            stats["index_errors"] += 1
            continue
        reason = None
        if bundle is None:
            reason = "missing_bundle"
        else:
            files = [f for f in bundle.get("files") or [] if isinstance(f, dict)]
            conn.execute("DELETE FROM notice_files WHERE notice_id=?", (nid,))
            conn.executemany("INSERT INTO notice_files (notice_id, filename, sha256) VALUES (?,?,?)",
                             [(nid, f.get("filename") or "", f.get("sha256")) for f in files])
            for f in files:
                row = conn.execute("SELECT status, requeue, checked, filename, pdf_pages FROM blobs WHERE sha256=?", (f.get("sha256"),)).fetchone()
                if row is None:
                    reason = "file_not_cached"  # a temporary extraction failure: never cached
                elif row[2] == reader_of(row[3], row[4]) and row[1]:
                    reason = f"file:{row[1]}"
                elif row[2] != reader_of(row[3], row[4]):
                    entry = _blob_row(conn, f["sha256"])
                    flag = blob_requeue_reason(f.get("filename"), entry[3], entry[0], entry[1], entry[2],
                                               _blob_text(entry), entry[5], entry[6], entry[10])
                    if flag:
                        reason = f"file:{flag}"
                elif row[0] != f.get("status"):
                    reason = "rebundle"
                if reason:
                    break
            if not reason:
                for sk in bundle.get("skipped") or []:
                    st = str((sk or {}).get("status", "")) if isinstance(sk, dict) else ""
                    if st == "notice_time_capped" or st.startswith("transient"):
                        reason = "incomplete"
                        break
            if not reason and not complete:
                reason = "incomplete"
        if reason:
            enqueue(conn, nid, reason, posted)
            stats["index_queued"] += 1
        conn.execute("UPDATE notices SET indexed = 1 WHERE notice_id=?", (nid,))
        stats["bundles_indexed"] += 1
        if n % 50 == 49:
            conn.commit()
    conn.commit()


def enqueue_flagged(ctx: RunContext) -> None:
    """Queues indexed notices holding a file flagged for re-extraction (blobs.requeue), e.g. after an extractor
    upgrade. Notices dropped from the queue for lack of progress get one more chance per extractor version."""
    conn, why = ctx.conn, reread_kind(ctx.conn)
    conn.execute("DELETE FROM requeue WHERE state='dropped' AND reason='idle' AND COALESCE(version, 0) < ?", (EXTRACTOR_VERSION,))
    # Why a notice was dropped does not matter to a newer reader: its files may still be there (reread_notice).
    conn.execute("DELETE FROM requeue WHERE state='dropped' AND notice_id IN (SELECT nf.notice_id FROM blobs b "
                 "JOIN notice_files nf ON nf.sha256 = b.sha256 WHERE b.requeue=? AND nf.gone IS NULL)", (why,))
    # Of the files to read again only the kind whose turn it is.
    cur = conn.execute(
        "INSERT OR IGNORE INTO requeue (notice_id, reason, queued_at, posted_date, attempts, state, version) "
        f"SELECT nf.notice_id, 'file:' || COALESCE(MIN(CASE WHEN b.requeue NOT IN {tuple(REREADS)} THEN b.requeue END), MIN(b.requeue)), ?, n.posted_date, 0, 'pending', ? FROM notice_files nf "
        "JOIN blobs b ON b.sha256 = nf.sha256 JOIN notices n ON n.notice_id = nf.notice_id "
        f"WHERE (b.requeue NOT IN {tuple(REREADS)} OR (b.requeue = ? AND nf.gone IS NULL)) AND n.indexed = 1 AND n.posted_date >= ? GROUP BY nf.notice_id",
        (_now_iso(), NEWEST_READER, why, _retention_cutoff()))
    ctx.stats["queue_added_flagged"] += max(0, cur.rowcount or 0)
    conn.commit()


def retouch_stored(ctx: RunContext, deadline: float) -> None:
    """Corrects the text of every cached file that has not been through the current corrections (retouch), once the file
    was checked for a re-read (refresh_blob_flags judges the text as it was read)."""
    conn, stats = ctx.conn, ctx.stats
    due = [row[0] for row in conn.execute("SELECT sha256 FROM blobs WHERE text_rev IS NULL OR text_rev < ?", (TEXT_REV,))]
    for n, sha in enumerate(due, 1):
        if time.time() > deadline or queue_is_quiet():
            break
        try:
            if (conn.execute("SELECT checked FROM blobs WHERE sha256=?", (sha,)).fetchone()[0] or 0) < EXTRACTOR_VERSION:
                continue
            fixes = retouch_blob(conn, sha)[2]
        except (OSError, EOFError, ValueError, zlib.error) as e:
            stats["retouch_failed"] += 1
            print(f"  [WARN] stored text of {sha[:12]} not corrected: {type(e).__name__}: {e}", flush=True)
            continue
        stats["retouched"] += 1
        if fixes:
            stats["retouch_changed"] += 1
            for name in fixes:
                stats[f"retouch_{name}"] += 1
            queue_rebundle(conn, sha)
        if n % 100 == 0:
            conn.commit()
    conn.commit()


def undo_retouch(ctx: RunContext, deadline: float) -> None:
    """Puts back every corrected file's row as it was right before the corrections. One corrected longer than
    PREVIOUS_DAYS ago has no such copy and stays as it is, and so does one a newer reader has read since."""
    conn, stats = ctx.conn, ctx.stats
    due = [row[0] for row in conn.execute("SELECT sha256 FROM blobs WHERE text_rev IS NOT NULL")]
    for n, sha in enumerate(due, 1):
        if time.time() > deadline or queue_is_quiet():
            break
        prev = conn.execute("SELECT MAX(p.id) FROM blobs_prev p JOIN blobs b ON b.sha256 = p.sha256 WHERE p.sha256=? AND p.text_rev IS NULL "
                            "AND COALESCE(p.extractor_version, 1) = COALESCE(b.extractor_version, 1)", (sha,)).fetchone()[0]
        if prev is not None:  # else nothing in it was corrected
            save_previous(conn, sha)
            conn.execute("UPDATE blobs SET (status, text_gz, text_chars) = (SELECT status, text_gz, text_chars FROM blobs_prev "
                         "WHERE id=?) WHERE sha256=?", (prev, sha))
            queue_rebundle(conn, sha)
            stats["retouch_changed"] += 1
        conn.execute("UPDATE blobs SET text_rev=NULL WHERE sha256=?", (sha,))
        stats["retouched"] += 1
        if n % 100 == 0:
            conn.commit()
    conn.commit()


def _served_bundle(ctx: RunContext, key: str) -> tuple[dict | None | bool, bool]:
    """A bundle as this server holds it (from R2 when it holds none; None: neither does; False: unreadable), and whether R2
    is still waiting for it."""
    row = None
    if SERVING_DB.exists():
        con = sqlite3.connect(f"file:{SERVING_DB}?mode=ro", uri=True, timeout=30.0)
        try:
            row = con.execute("SELECT body, updated_at FROM objects WHERE key=?", (key,)).fetchone()
        finally:
            con.close()
    if row is None or row[0] is None:
        return _read_bundle(ctx, key), False
    try:
        return json.loads(gzip.decompress(row[0])), row[1] == WAITING_FOR_R2
    except (OSError, EOFError, ValueError, zlib.error):
        return False, False


def rebundle_local(ctx: RunContext, deadline: float) -> None:
    """Rebuilds the bundles in `rebundles` from the one served and the cached text, newest posted first, without asking
    SAM.gov: only the entries of cached files change. R2 gets a bundle first and this server's copy last, in one write, so
    a run that stops anywhere leaves a whole bundle on both, and the notice is done again."""
    conn, stats = ctx.conn, ctx.stats
    due = conn.execute("SELECT r.notice_id, COALESCE(n.r2_key, 'notices/' || r.notice_id || '.json.gz') FROM rebundles r "
                       "JOIN notices n ON n.notice_id = r.notice_id WHERE r.done = 0 ORDER BY n.posted_date DESC, r.notice_id").fetchall()
    last, failures = 0.0, 0
    for nid, key in due:
        if time.time() > deadline or queue_is_quiet():
            break
        bundle, waiting = _served_bundle(ctx, key)
        if waiting:
            continue  # its upload failed; the retry queue uploads it, with the corrected text
        if bundle is False:
            stats["rebundle_failed"] += 1
            print(f"  [WARN] {key} could not be read, so it was not rebuilt", flush=True)
            continue
        changed = False
        for i, entry in enumerate((bundle or {}).get("files") or []):
            row = _blob_row(conn, entry.get("sha256"))
            if row is None:
                continue  # a temporary failure, never cached
            new = _cached_entry(entry.get("filename"), entry["sha256"], row)
            if new != entry:
                bundle["files"][i], changed = new, True
        if changed:
            payload = gzip.compress(json.dumps(bundle).encode("utf-8"))
            wait = REBUNDLE_INTERVAL - (time.time() - last)
            if wait > 0:
                time.sleep(wait)
            last = time.time()
            if not upload_to_r2(ctx.r2_client, ctx.cf_account, ctx.r2_bucket, ctx.cf_token, key, payload):
                stats["rebundle_failed"] += 1
                failures += 1
                if failures >= 3:
                    print("  [WARN] three bundles in a row could not be uploaded; the rest waits for the next run", flush=True)
                    break
                continue
            failures = 0
            updated_at = _now_iso()
            conn.execute("UPDATE notices SET gz_bytes=?, updated_at=? WHERE notice_id=?", (len(payload), updated_at, nid))
            stats["rebundled"] += 1
        conn.execute("UPDATE rebundles SET done=1 WHERE notice_id=?", (nid,))
        conn.commit()
        if changed:
            save_for_serving(key, payload, updated_at)


def fix_stored_text(ctx: RunContext) -> None:
    """Repairs what attachment_reader.py read wrong (repair_reread), corrects stored text (or undoes that, RETOUCH_MODE), then rebuilds the bundles it is in; what does not fit in
    RETOUCH_BUDGET_SECONDS goes on in the next run. Comes last in a run, asks SAM.gov nothing and keeps the quiet hours."""
    conn, stats = ctx.conn, ctx.stats
    deadline = min(time.time() + RETOUCH_BUDGET_SECONDS, ctx.t0 + RETOUCH_LATEST_SECONDS)
    if "undo" in (REREAD_MODE, PDF_REREAD_MODE):
        undo_reread(ctx, deadline)
    if REREAD_MODE != "undo":
        maintenance_step("repair", repair_reread, ctx, deadline)
        maintenance_step("RTF codes", reread_rtf_codes, ctx, deadline)
    (undo_retouch if RETOUCH_MODE == "undo" else retouch_stored)(ctx, deadline)
    # Not while files are left to correct: a bundle would be rebuilt once for each.
    if time.time() <= deadline:
        rebundle_local(ctx, deadline)
    st = retouch_status(conn)
    if stats["retouched"] or stats["rebundled"] or stats["rebundle_failed"] or st["bundles_done"] < st["bundles_total"]:
        fixes = ", ".join(f"{name}={stats[f'retouch_{name}']}" for name in RETOUCH if stats[f"retouch_{name}"])
        print(f"  [TEXT] {'put back' if RETOUCH_MODE == 'undo' else 'corrected'} {stats['retouch_changed']} of {stats['retouched']} files looked at"
              f"{f' ({fixes})' if fixes else ''}, rebuilt {stats['rebundled']} bundles, failed {stats['retouch_failed'] + stats['rebundle_failed']} | "
              f"all: files {st['done']}/{st['total']}, bundles {st['bundles_done']}/{st['bundles_total']}", flush=True)


def retouch_dry_run(db: Path) -> dict:
    """What the corrections would change, from a state database opened read-only: for each, the attachments, distinct
    files and notices."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    held: dict[str, list[str]] = {}
    for sha, nid in conn.execute("SELECT sha256, notice_id FROM notice_files"):
        held.setdefault(sha, []).append(nid)
    counts = {name: [0, 0, set()] for name in (*RETOUCH, "any")}
    for sha, name, status, pages, scanned, text_gz in conn.execute("SELECT sha256, filename, status, pdf_pages, scanned_pages, text_gz FROM blobs "
                                                                  "WHERE COALESCE(extractor_version, 1) <= ?", (EXTRACTOR_VERSION,)):
        text = strip_nul(gzip.decompress(text_gz).decode("utf-8", "replace")) if text_gz else ""
        fixes = retouch(text, Path(name or "").suffix.lower(), status, pages, scanned)[1]
        for fix in (*fixes, "any") if fixes else ():
            at = held.get(sha, [])
            counts[fix][0] += len(at)
            counts[fix][1] += 1
            counts[fix][2].update(at)
    conn.close()
    return {name: {"attachments": a, "distinct_files": d, "bundles": len(n)} for name, (a, d, n) in counts.items()}


# The search index over the served text (sam_attachments_index.py). off: left as it is; remove: deleted.
SEARCH_INDEX_MODE = os.environ.get("SAM_ATTACHMENTS_SEARCH_INDEX", "on")
SEARCH_INDEX_BUDGET_SECONDS = float(os.environ.get("SAM_ATTACHMENTS_SEARCH_INDEX_BUDGET_SECONDS", "900"))
SEARCH_INDEX_LATEST_SECONDS = 10800  # after a run's start: a long run leaves the rest for the next one


@functools.cache
def search_index():
    """sam_attachments_index.py: beside this file on the server, one folder up in the repo."""
    here = Path(__file__).resolve().parent
    path = next(p for p in (here / "sam_attachments_index.py", here.parent / "sam_attachments_index.py") if p.is_file())
    spec = importlib.util.spec_from_file_location("sam_attachments_index", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def update_search_index(t0: float) -> None:
    if SEARCH_INDEX_MODE == "remove":
        search_index().remove(SERVING_DB)
    elif SEARCH_INDEX_MODE == "on":
        line = search_index().update(SERVING_DB, budget_s=SEARCH_INDEX_BUDGET_SECONDS,
                                     stop=lambda: queue_is_quiet() or time.time() > t0 + SEARCH_INDEX_LATEST_SECONDS)
        print(f"  [SEARCH INDEX] {line}", flush=True)


def search_index_status() -> dict:
    try:
        return {"mode": SEARCH_INDEX_MODE, **search_index().status(SERVING_DB)}
    except Exception as e:
        return {"mode": SEARCH_INDEX_MODE, "error": f"{type(e).__name__}: {e}"[:200]}


def maintenance_step(name: str, fn, *args) -> None:
    """Runs one queue upkeep step; a failure is logged and retried next run, never ends the run."""
    try:
        fn(*args)
    except Exception as e:
        print(f"  [WARN] {name} failed: {type(e).__name__}: {e}", flush=True)


def run_sync(days: int):
    load_env()
    if WORD_STRIKES not in ("leave_out", "keep"):
        raise SystemExit(f"SAM_ATTACHMENTS_WORD_STRIKES is {WORD_STRIKES!r}; it can be leave_out or keep")
    if NEWEST_READER > EXTRACTOR_VERSION:
        attachment_reader()  # a run without it would fail on every file
    api_key = os.environ["SAM_API_KEY"].strip()
    cf_token = os.environ["CLOUDFLARE_API_TOKEN"].strip()
    cf_account = os.environ["CLOUDFLARE_ACCOUNT_ID"].strip()
    r2_bucket = os.environ.get("R2_BUCKET", "1102tools-sam-attachments").strip()

    BASE_DIR.mkdir(parents=True, exist_ok=True)
    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)

    # Single-instance lock so cron delta never collides with backfill
    lock_fd = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Another sync.py instance is already running; exiting cleanly.", flush=True)
        return None

    conn = init_db()
    today = date.today()

    # Slice into newest-first windows so freshest active bids land in R2 first
    if days <= 30:
        windows = [(today - timedelta(days=days), today)]
    else:
        windows = [
            (today - timedelta(days=30), today),
            (today - timedelta(days=min(90, days)), today - timedelta(days=31)),
        ]
        if days > 90:
            windows.append((today - timedelta(days=min(364, days)), today - timedelta(days=91)))

    print(f"=== Starting SAM attachments sync (days={days}, windows={len(windows)}, bucket={r2_bucket}) ===", flush=True)

    with httpx.Client(timeout=30.0, follow_redirects=False) as sam_client, httpx.Client(timeout=30.0) as r2_client:
        ctx = RunContext(conn, sam_client, r2_client, cf_account, r2_bucket, cf_token)
        stats = ctx.stats
        # 1. Newly posted and changed notices first, so the retry queue never delays them.
        for d_from, d_to in windows:
            for opp in fetch_window_notices(sam_client, api_key, d_from, d_to, stats):
                stats["notices_seen"] += 1
                nid = opp.get("noticeId", "")
                links = opp.get("resourceLinks") or []
                if not nid or not links:
                    stats["notices_no_links"] += 1
                    continue

                links_hash = hashlib.sha256("\n".join(sorted(links)).encode()).hexdigest()[:16]
                existing = conn.execute("SELECT links_hash, complete FROM notices WHERE notice_id=?", (nid,)).fetchone()
                if existing and existing[0] == links_hash and existing[1] != 0:
                    stats["notices_unchanged"] += 1
                    continue
                stats["notices_changed"] += 1
                meta = {"sol": opp.get("solicitationNumber", ""), "type": opp.get("type", ""),
                        "naics": opp.get("naicsCode", ""), "posted": opp.get("postedDate", "")}
                result = process_notice(ctx, nid, meta, [{"url": u, "name": None} for u in links],
                                        interval=MIN_REQUEST_INTERVAL, links_hash=links_hash)
                ctx.processed.add(nid)
                if ctx.tripped:
                    break
                if result["uploaded"] and stats["r2_uploaded"] % 50 == 0:
                    elapsed = time.time() - ctx.t0
                    print(
                        f"  [PROGRESS] {elapsed/60:.1f}m | seen={stats['notices_seen']} uploaded={stats['r2_uploaded']} "
                        f"unchanged={stats['notices_unchanged']} dl={stats['files_downloaded']} dedupe={stats['dedupe_hits']} "
                        f"raw={ctx.total_raw_bytes/1e6:.1f}MB -> R2={ctx.total_gz_bytes/1e6:.2f}MB",
                        flush=True,
                    )
            if ctx.tripped:
                break

        # 2. Find what to read again, then 3. work the retry queue in its own budget.
        if not ctx.tripped:
            maintenance_step("blob flags", refresh_blob_flags, ctx)
            maintenance_step("orphan bundles", adopt_orphan_bundles, ctx)
            maintenance_step("bundle index", index_legacy_bundles, ctx, INDEX_BUDGET_SECONDS)
            maintenance_step("flagged files", enqueue_flagged, ctx)
            maintenance_step("retry queue", run_queue, ctx, QUEUE_BUDGET_SECONDS)
        # 4. Correct stored text in the time that is left.
        maintenance_step("text corrections", fix_stored_text, ctx)

    elapsed = time.time() - ctx.t0
    print(
        f"=== Sync complete in {elapsed/60:.1f}m | uploaded={stats['r2_uploaded']} unchanged={stats['notices_unchanged']} "
        f"raw={ctx.total_raw_bytes/1e6:.1f}MB -> R2={ctx.total_gz_bytes/1e6:.2f}MB | 429s={stats['http_429']} r2_fail={stats['r2_failed']} "
        f"changed={stats['notices_changed']} s3_head_refused={stats['s3_head_refused']} | queue tried={stats['queue_tried']} "
        f"completed={stats['queue_completed']} reextracted={stats['blobs_reextracted']} indexed={stats['bundles_indexed']} ===",
        flush=True,
    )
    with httpx.Client(http2=False) as status_r2:
        try:
            prune_old_attachments(status_r2, cf_account, r2_bucket, cf_token, conn, retention_days=RETENTION_DAYS)
        except Exception as pe:
            print(f"  [WARN] prune failed: {pe}", flush=True)
        maintenance_step("undo copies", prune_previous, conn)
        maintenance_step("originals", lambda: ctx.originals.prune(
            {row[0] for row in conn.execute("SELECT sha256 FROM notice_files WHERE sha256 IS NOT NULL")}))
        maintenance_step("search index", update_search_index, ctx.t0)
        # A failure here propagates: the crash handler writes ok:false and the unit fails.
        payload = write_sync_status(
            status_r2, cf_account, r2_bucket, cf_token, conn,
            days_window=days,
            stats=stats,
            tripped=ctx.tripped,
            originals=ctx.originals,
        )
    if not payload["ok"]:
        print(f"=== UNHEALTHY: {payload['last_error']} ===", flush=True)
    return payload


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=int, default=364, help="Lookback days (default 364 for full active backfill; 7 for delta)")
    p.add_argument("--write-status-only", action="store_true", help="Write _status.json to R2 from current state.sqlite without calling SAM.gov")
    p.add_argument("--retouch-dry-run", metavar="STATE_DB", type=Path, help="Print what the corrections to stored text would change; writes nothing")
    args = p.parse_args()
    if args.retouch_dry_run:
        print(json.dumps(retouch_dry_run(args.retouch_dry_run), indent=2))
    elif args.write_status_only:
        load_env()
        conn = init_db()
        with httpx.Client(http2=False) as status_r2:
            res = write_sync_status(
                status_r2,
                os.environ["CLOUDFLARE_ACCOUNT_ID"].strip(),
                os.environ.get("R2_BUCKET", "1102tools-sam-attachments").strip(),
                os.environ["CLOUDFLARE_API_TOKEN"].strip(),
                conn,
                days_window=args.days,
                check_run=False,
            )
        print(json.dumps(res, indent=2), flush=True)
        sys.exit(0 if res["ok"] else EXIT_UNHEALTHY)
    else:
        try:
            result = run_sync(args.days)
        except Exception as exc:
            try:
                load_env()
                conn = init_db()
                with httpx.Client(http2=False) as status_r2:
                    write_sync_status(
                        status_r2,
                        os.environ["CLOUDFLARE_ACCOUNT_ID"].strip(),
                        os.environ.get("R2_BUCKET", "1102tools-sam-attachments").strip(),
                        os.environ["CLOUDFLARE_API_TOKEN"].strip(),
                        conn,
                        days_window=args.days,
                        last_error=f"{type(exc).__name__}: {exc}",
                        check_run=False,
                    )
            except Exception:
                pass
            raise
        if result is not None and not result["ok"]:
            sys.exit(EXIT_UNHEALTHY)
