#!/usr/bin/env python3
"""
SAM.gov Active Attachments -> Cloudflare R2 Extractor (Origin server).
Streams active SAM.gov attachments into RAM (/tmp), extracts text (PDF/DOCX/XLSX/TXT/ZIP),
gzips one JSON bundle per notice directly to Cloudflare R2, and deletes raw binaries immediately.

Run by sam-attachments-sync.timer (every 4 hours) as sam-attachments-sync.service; see README.md.
Data (state.sqlite, .env, status.json, sync.lock) lives in $SAM_ATTACHMENTS_DIR
(default /var/lib/sam-attachments, a link to the folder on the USB disk).

status.json (also uploaded to R2 as _status.json, read by /api/explorer/attachments-status and the
hosted health check) says ok:false, and the run exits 3, when:
  - the run hit the 429 circuit breaker or an R2 upload failed (as before);
  - the run processed changed notices (new or changed attachment links) but uploaded none of them:
    every link failed in a way counted as transient, as when S3 started refusing HEAD (2026-12-17);
  - the newest posted_date among extracted notices is more than MAX_POSTED_LAG_DAYS behind: no newly
    posted notice has been extracted, for any reason (SAM search stopped returning resourceLinks, ...).
A crash also writes ok:false and exits non-zero. Either way the unit fails and origin-copy-check alerts.
"""
import argparse
import fcntl
import gzip
import hashlib
import io
import json
import multiprocessing
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
import zipfile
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
OCR_WORKERS = 5              # parallelize Tesseract across 5 of the Origin's 6 CPU cores
OCR_AVAILABLE = shutil.which("tesseract") is not None
MIN_REQUEST_INTERVAL = 0.33  # polite default ~2.3 req/sec + jitter for ongoing cron runs
MIN_API_QUOTA_RESERVE = 50   # stop cleanly if SAM_API_KEY remaining < 50
MAX_CONSECUTIVE_429 = 3      # circuit breaker to prevent 24h IP blocks
# A posted date D counts through the end of D (UTC): with 1, notices posted on the 16th must be
# followed by an extracted notice posted on the 17th before the 19th 00:00 UTC.
MAX_POSTED_LAG_DAYS = float(os.environ.get("SAM_ATTACHMENTS_MAX_POSTED_LAG_DAYS", "1"))
EXIT_UNHEALTHY = 3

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
    conn.commit()
    return conn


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
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return ".doc"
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
        if Path(filename).suffix.lower() == ".pdf":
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
            if st in ("ok", "ok_ocr") and (any(i not in page_texts for i in unreadable_idx) or (placeholder_idx and not form_text)):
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
                if ocr_t:
                    page_texts[idx] = ocr_t
                    ocr_used += 1
        if time.monotonic() >= deadline:
            budget_hit = True

        notes = []
        if unfinished and not budget_hit:
            shown = ", ".join(str(i + 1) for i in sorted(unfinished)[:20]) + (f" and {len(unfinished) - 20} more" if len(unfinished) > 20 else "")
            notes.append(f"--- [OCR did not finish on page{'s' if len(unfinished) > 1 else ''} {shown} — open original on SAM.gov] ---")
        if scanned > MAX_OCR_PAGES_PER_PDF:
            notes.append(f"--- [OCR capped at {MAX_OCR_PAGES_PER_PDF} of {scanned} scanned pages — open original on SAM.gov] ---")
        if budget_hit:
            notes.append(f"--- [OCR time budget reached after {ocr_attempted} of {len(targets)} scanned pages — open original on SAM.gov] ---")
        incomplete = budget_hit or bool(unfinished)
        if ocr_used > 0:
            st = "ok_ocr_partial" if incomplete else "ok_ocr"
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
    ext = Path(filename).suffix.lower()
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
    elif ext in TEXT_EXTS:
        try:
            text = decode_text_bytes(data)
            return text, 0, 0, ("ok" if text.strip() else NO_TEXT_STATUS)
        except Exception as e:
            return "", 0, 0, f"text_error:{type(e).__name__}"
    elif ext in {".doc", ".xls", ".ppt"}:
        return "", 0, 0, f"legacy_office_skipped:{ext}"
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


def unpack_recursive(data: bytes, filename: str, depth: int = 0) -> list[tuple[str, bytes]]:
    """Members of a zip or a PDF portfolio (recursively), or the file itself."""
    ext = Path(filename).suffix.lower()
    if ext not in (".zip", ".pdf") or depth >= MAX_ZIP_DEPTH:
        return [(filename, data)]
    if ext == ".pdf":
        # A PDF portfolio's own page only says to open it in Adobe Reader; its documents are embedded files
        # (December 2026: DLA RFQs, CDRLs and drawing sets cached as "ok" with 131 characters of that message).
        members = pdf_portfolio_members(data)
        if not members or sum(len(b) for _n, b in members) > MAX_ZIP_UNCOMPRESSED:
            return [(filename, data)]
        results = []
        for inner_name, inner_bytes in members:
            inner_ext = Path(inner_name).suffix.lower()
            if inner_ext in SKIP_EXTS or len(inner_bytes) > MAX_FILE_BYTES or not inner_bytes:
                continue
            if inner_ext in (".zip", ".pdf"):
                results.extend((f"{filename}/{n}", b) for n, b in unpack_recursive(inner_bytes, inner_name, depth + 1))
            else:
                results.append((f"{filename}/{inner_name}", inner_bytes))
        # Nothing extractable inside: keep the portfolio itself, which is labeled as having no text.
        return results or [(filename, data)]
    results = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            total_uncomp = sum(info.file_size for info in zf.infolist() if not info.is_dir())
            if total_uncomp > MAX_ZIP_UNCOMPRESSED:
                return [(filename, b"")]
            for info in zf.infolist():
                if info.is_dir():
                    continue
                inner_name = Path(info.filename).name
                if not inner_name or inner_name.startswith("._"):
                    continue
                inner_ext = Path(inner_name).suffix.lower()
                if inner_ext in SKIP_EXTS or info.file_size > MAX_FILE_BYTES:
                    continue
                try:
                    inner_bytes = zf.read(info)
                except Exception:
                    continue
                if inner_ext == ".zip":
                    results.extend(unpack_recursive(inner_bytes, inner_name, depth + 1))
                elif inner_ext == ".pdf":
                    # Same name as before for an ordinary PDF; a portfolio's documents under it.
                    results.extend((f"{filename}/{n}", b) for n, b in unpack_recursive(inner_bytes, inner_name, depth + 1))
                else:
                    results.append((f"{filename}/{inner_name}", inner_bytes))
    except Exception:
        return [(filename, b"")]
    return results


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


def fetch_window_notices(client: httpx.Client, api_key: str, d_from: date, d_to: date):
    """Yield active notices in [d_from, d_to] in batches of 500 (SAM v2 offset is 0-based page index)."""
    page = 0
    total = None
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
        if not batch:
            break
        print(f"  [SEARCH {pf}..{pt}] page={page} ({page * page_size}/{total}) got={len(batch)}", flush=True)
        for opp in batch:
            yield opp
        page += 1
        if len(batch) < page_size:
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
            conn.execute("DELETE FROM notices WHERE notice_id = ?", (notice_id,))
            pruned += 1
    if pruned:
        conn.commit()
        print(f"  [PRUNE] removed {pruned} notices older than {cutoff} ({retention_days}d retention)", flush=True)
    return pruned


def newest_posted_date(conn: sqlite3.Connection) -> str | None:
    """The newest posted date (YYYY-MM-DD) among notices whose attachments were extracted."""
    row = conn.execute(
        "SELECT MAX(substr(posted_date, 1, 10)) FROM notices WHERE posted_date IS NOT NULL AND posted_date != ''"
    ).fetchone()
    return row[0] if row and row[0] else None


def posted_lag_days(newest: str | None, now: datetime) -> float | None:
    """Days from the end of the newest posted date (UTC) to now; None when there is no usable date."""
    if not newest:
        return None
    try:
        d = date.fromisoformat(str(newest)[:10])
    except ValueError:
        return None
    end = datetime(d.year, d.month, d.day, tzinfo=timezone.utc) + timedelta(days=1)
    return round((now - end).total_seconds() / 86400, 2)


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
    lag = posted_lag_days(newest, now)
    if lag is None:
        problems.append("no extracted notice has a posted date")
    elif lag > MAX_POSTED_LAG_DAYS:
        problems.append(f"newest extracted posted_date {newest} is {lag:.1f} days behind "
                        f"(limit {MAX_POSTED_LAG_DAYS:g})")
    return problems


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
) -> dict:
    """Write status.json (and R2 _status.json). ok is False when health_problems finds anything or
    last_error is set; last_error then lists every problem. check_run=False skips the per-run test
    (for --write-status-only and crashed runs, which have no run counters)."""
    row_n = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(files_extracted), 0), COALESCE(SUM(gz_bytes), 0) FROM notices"
    ).fetchone()
    row_ocr = conn.execute("SELECT COUNT(*) FROM blobs WHERE status='ok_ocr'").fetchone()
    st = stats or {}
    now = datetime.now(timezone.utc)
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
    }
    raw = json.dumps(payload, indent=2).encode("utf-8")
    try:
        (BASE_DIR / "status.json").write_bytes(raw)
    except Exception:
        pass
    if not upload_to_r2(r2_client, cf_account, r2_bucket, cf_token, "_status.json", raw, content_type="application/json"):
        print("  [WARN] could not upload _status.json to R2", flush=True)
    return payload


def run_sync(days: int):
    load_env()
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

    stats = Counter()
    total_raw_bytes = 0
    total_gz_bytes = 0
    last_req = 0.0
    consec_429 = 0
    tripped = False
    t0 = time.time()

    print(f"=== Starting SAM attachments sync (days={days}, windows={len(windows)}, bucket={r2_bucket}) ===", flush=True)

    with httpx.Client(timeout=30.0, follow_redirects=False) as sam_client, httpx.Client(timeout=30.0) as r2_client:
        for d_from, d_to in windows:
            for opp in fetch_window_notices(sam_client, api_key, d_from, d_to):
                stats["notices_seen"] += 1
                nid = opp.get("noticeId", "")
                links = opp.get("resourceLinks") or []
                if not nid or not links:
                    stats["notices_no_links"] += 1
                    continue

                links_hash = hashlib.sha256("\n".join(sorted(links)).encode()).hexdigest()[:16]
                existing = conn.execute("SELECT links_hash FROM notices WHERE notice_id=?", (nid,)).fetchone()
                if existing and existing[0] == links_hash:
                    stats["notices_unchanged"] += 1
                    continue
                stats["notices_changed"] += 1

                sol = opp.get("solicitationNumber", "")
                ntype = opp.get("type", "")
                naics = opp.get("naicsCode", "")
                posted = opp.get("postedDate", "")

                notice_files = []
                skipped_meta = []
                notice_had_transient_err = False
                scratch_dir = SCRATCH_ROOT / nid
                scratch_dir.mkdir(parents=True, exist_ok=True)
                notice_t0 = time.time()
                try:
                    for link_i, url in enumerate(links):
                        if tripped:
                            break
                        if time.time() - notice_t0 > MAX_NOTICE_SECONDS:
                            stats["notices_time_capped"] += 1
                            # Transient: re-process next run (dedupe makes already-extracted files cheap) instead of
                            # freezing mega-RFPs half-extracted forever behind an unchanged links_hash.
                            notice_had_transient_err = True
                            skipped_meta.append({"status": "notice_time_capped", "remaining_links": len(links) - link_i})
                            break
                        wait = (MIN_REQUEST_INTERVAL + random.uniform(0.05, 0.15)) - (time.time() - last_req)
                        if wait > 0:
                            time.sleep(wait)
                        last_req = time.time()

                        try:
                            head_r = sam_client.head(url)
                            if head_r.status_code in (401, 403):
                                consec_429 = 0
                                stats["restricted_auth"] += 1
                                skipped_meta.append({"url_idx": link_i, "status": "restricted_login_required"})
                                continue
                            if head_r.status_code == 404 or head_r.status_code == 410:
                                consec_429 = 0
                                stats[f"http_{head_r.status_code}"] += 1
                                skipped_meta.append({"url_idx": link_i, "status": f"head_http_{head_r.status_code}"})
                                continue
                            if head_r.status_code in (429, 503):
                                notice_had_transient_err = True
                                stats["http_429"] += 1
                                skipped_meta.append({"url_idx": link_i, "status": f"transient_head_http_{head_r.status_code}"})
                                consec_429 += 1
                                backoff = 10 * (2 ** (consec_429 - 1))
                                print(f"  [THROTTLE {head_r.status_code}] consecutive={consec_429}, sleeping {backoff}s...", flush=True)
                                if consec_429 >= MAX_CONSECUTIVE_429:
                                    print("  [CIRCUIT BREAKER] 3 consecutive throttles — stopping cleanly to protect IP.", flush=True)
                                    tripped = True
                                    break
                                time.sleep(backoff)
                                continue
                            consec_429 = 0
                            if not (200 <= head_r.status_code < 400):
                                # Unknown/odd HEAD failure (405/5xx/...): transient, retry next run rather than
                                # guessing file_{i}.bin and permanently skipping it via SKIP_EXTS.
                                notice_had_transient_err = True
                                stats[f"head_http_{head_r.status_code}"] += 1
                                skipped_meta.append({"url_idx": link_i, "status": f"transient_head_http_{head_r.status_code}"})
                                continue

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
                                    notice_had_transient_err = True
                                    stats[f"s3_head_http_{s3_head.status_code}"] += 1
                                    skipped_meta.append({"url_idx": link_i, "filename": fname or None,
                                                         "status": f"transient_s3_head_http_{s3_head.status_code}"})
                                    continue
                                if not fname and s3_head is not None:
                                    fname = extract_filename(s3_head.headers, "")
                            ext = Path(fname).suffix.lower() if fname else ""
                            if ext in SKIP_EXTS:
                                stats["skipped_junk_ext"] += 1
                                skipped_meta.append({"filename": fname, "status": f"skipped_ext:{ext}"})
                                continue

                            if s3_url and s3_head is None:
                                dl_r = sam_client.get(s3_url)
                            elif s3_head is not None:
                                cl = int(s3_head.headers.get("content-length", "0") or 0)
                                if cl > MAX_FILE_BYTES:
                                    stats["skipped_oversized"] += 1
                                    skipped_meta.append({"filename": fname or f"file_{link_i}", "bytes": cl, "status": "skipped_oversized"})
                                    continue
                                dl_r = sam_client.get(s3_url)
                            else:
                                dl_r = sam_client.get(url, follow_redirects=True)

                            if dl_r.status_code != 200:
                                stats[f"dl_http_{dl_r.status_code}"] += 1
                                if dl_r.status_code in (401, 403, 404, 410) or (
                                    400 <= dl_r.status_code < 500 and dl_r.status_code not in (408, 425, 429)
                                ):
                                    # Permanent dead link: record it, don't force a full notice re-download every run.
                                    skipped_meta.append({"url_idx": link_i, "filename": fname or None, "status": f"dl_http_{dl_r.status_code}"})
                                else:
                                    notice_had_transient_err = True
                                    skipped_meta.append({"url_idx": link_i, "filename": fname or None,
                                                         "status": f"transient_dl_http_{dl_r.status_code}"})
                                continue

                            raw = dl_r.content
                            if not fname:
                                fname = extract_filename(dl_r.headers, "")
                            if not fname or not Path(fname).suffix:
                                sniffed = sniff_ext(raw)
                                stats["ext_sniffed"] += 1
                                fname = (fname or f"file_{link_i}") + sniffed
                            ext = Path(fname).suffix.lower()
                            if ext in SKIP_EXTS:
                                stats["skipped_junk_ext"] += 1
                                skipped_meta.append({"filename": fname, "status": f"skipped_ext:{ext}"})
                                continue
                            if len(raw) > MAX_FILE_BYTES:
                                stats["skipped_oversized"] += 1
                                skipped_meta.append({"filename": fname, "status": "skipped_oversized"})
                                continue

                            total_raw_bytes += len(raw)
                            stats["files_downloaded"] += 1

                            if ext == ".zip":
                                stats["zips_unpacked"] += 1
                                unpacked = unpack_recursive(raw, fname)
                            elif ext == ".pdf":
                                unpacked = unpack_recursive(raw, fname)
                                if unpacked[0][0] != fname:
                                    stats["portfolios_unpacked"] += 1
                            else:
                                unpacked = [(fname, raw)]

                            for item_name, item_bytes in unpacked:
                                if not item_bytes:
                                    stats["zip_skipped"] += 1
                                    skipped_meta.append({"filename": item_name, "status": "zip_skipped"})
                                    continue
                                sha = hashlib.sha256(item_bytes).hexdigest()
                                row = conn.execute(
                                    "SELECT text_chars, pdf_pages, scanned_pages, status, text_gz FROM blobs WHERE sha256=?",
                                    (sha,),
                                ).fetchone()
                                if row and is_transient_status(row[3]):
                                    # Legacy cached transient status: drop it and re-extract.
                                    conn.execute("DELETE FROM blobs WHERE sha256=?", (sha,))
                                    stats["transient_blob_evicted"] += 1
                                    row = None
                                if row and is_stale_empty_pdf_blob(Path(item_name).suffix, row[3], row[0]):
                                    conn.execute("DELETE FROM blobs WHERE sha256=?", (sha,))
                                    stats["empty_pdf_blob_evicted"] += 1
                                    row = None
                                if row and row[4] and Path(item_name).suffix.lower() == ".pdf" and (row[3] or "").startswith("ok"):
                                    cached_text = gzip.decompress(row[4]).decode("utf-8", "replace")
                                    if is_stale_unreadable_blob(".pdf", row[3], cached_text):
                                        stats["unreadable_pdf_blob_evicted"] += 1
                                        row = None
                                    elif is_stale_placeholder_blob(".pdf", row[3], cached_text):
                                        stats["placeholder_pdf_blob_evicted"] += 1
                                        row = None
                                    elif pages_never_read(row[1], row[2], cached_text):
                                        stats["unread_pages_pdf_blob_evicted"] += 1
                                        row = None
                                    if row is None:
                                        conn.execute("DELETE FROM blobs WHERE sha256=?", (sha,))
                                if row:
                                    stats["dedupe_hits"] += 1
                                    text = strip_nul(gzip.decompress(row[4]).decode("utf-8")) if row[4] else ""
                                    notice_files.append({
                                        "filename": item_name,
                                        "sha256": sha,
                                        "status": row[3],
                                        "chars": row[0],
                                        "pdf_pages": row[1],
                                        "scanned_pages": row[2],
                                        "text": text,
                                    })
                                    continue

                                text, pages, scanned, st = extract_text_from_bytes(item_bytes, item_name)
                                text = strip_nul(text)
                                stats["unique_extracted"] += 1
                                if is_transient_status(st):
                                    # Never cache transient failures; keep any partial text in this bundle and retry next run.
                                    notice_had_transient_err = True
                                    stats[f"transient_{st.split(':')[0]}"] += 1
                                else:
                                    t_gz = gzip.compress(text.encode("utf-8")) if text else b""
                                    conn.execute(
                                        "INSERT OR IGNORE INTO blobs VALUES (?,?,?,?,?,?,?,?,?)",
                                        (sha, item_name, Path(item_name).suffix.lower(), len(item_bytes), len(text), pages, scanned, st, t_gz),
                                    )
                                notice_files.append({
                                    "filename": item_name,
                                    "sha256": sha,
                                    "status": st,
                                    "chars": len(text),
                                    "pdf_pages": pages,
                                    "scanned_pages": scanned,
                                    "text": text,
                                })
                        except Exception as e:
                            notice_had_transient_err = True
                            stats[f"err_{type(e).__name__}"] += 1
                            skipped_meta.append({"url_idx": link_i, "status": f"transient_error:{type(e).__name__}"})

                    if not tripped and (notice_files or skipped_meta):
                        r2_key = f"notices/{nid}.json.gz"
                        blob_obj = {
                            "notice_id": nid,
                            "solicitation_number": sol,
                            "notice_type": ntype,
                            "naics": naics,
                            "posted_date": posted,
                            "extracted_at": datetime.now(timezone.utc).isoformat(),
                            "total_links": len(links),
                            "files": notice_files,
                            "skipped": skipped_meta,
                        }
                        gz_bytes = gzip.compress(json.dumps(blob_obj).encode("utf-8"))
                        if upload_to_r2(r2_client, cf_account, r2_bucket, cf_token, r2_key, gz_bytes):
                            total_gz_bytes += len(gz_bytes)
                            stats["r2_uploaded"] += 1
                            if not notice_had_transient_err:
                                conn.execute(
                                    "INSERT OR REPLACE INTO notices VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                                    (nid, sol, ntype, naics, posted, links_hash, len(links), len(notice_files), len(gz_bytes), r2_key, datetime.now(timezone.utc).isoformat()),
                                )
                                conn.commit()
                        else:
                            stats["r2_failed"] += 1
                    # Persist blob cache (and transient evictions) even when the notice row is withheld for retry.
                    conn.commit()
                finally:
                    shutil.rmtree(scratch_dir, ignore_errors=True)
                if tripped:
                    break
            if tripped:
                break

                if stats["r2_uploaded"] % 50 == 0 and stats["r2_uploaded"] > 0:
                    elapsed = time.time() - t0
                    print(
                        f"  [PROGRESS] {elapsed/60:.1f}m | seen={stats['notices_seen']} uploaded={stats['r2_uploaded']} "
                        f"unchanged={stats['notices_unchanged']} dl={stats['files_downloaded']} dedupe={stats['dedupe_hits']} "
                        f"raw={total_raw_bytes/1e6:.1f}MB -> R2={total_gz_bytes/1e6:.2f}MB",
                        flush=True,
                    )

    elapsed = time.time() - t0
    print(
        f"=== Sync complete in {elapsed/60:.1f}m | uploaded={stats['r2_uploaded']} unchanged={stats['notices_unchanged']} "
        f"raw={total_raw_bytes/1e6:.1f}MB -> R2={total_gz_bytes/1e6:.2f}MB | 429s={stats['http_429']} r2_fail={stats['r2_failed']} "
        f"changed={stats['notices_changed']} s3_head_refused={stats['s3_head_refused']} ===",
        flush=True,
    )
    with httpx.Client(http2=False) as status_r2:
        try:
            prune_old_attachments(status_r2, cf_account, r2_bucket, cf_token, conn, retention_days=90)
        except Exception as pe:
            print(f"  [WARN] prune failed: {pe}", flush=True)
        # A failure here propagates: the crash handler writes ok:false and the unit fails.
        payload = write_sync_status(
            status_r2, cf_account, r2_bucket, cf_token, conn,
            days_window=days,
            stats=stats,
            tripped=tripped,
        )
    if not payload["ok"]:
        print(f"=== UNHEALTHY: {payload['last_error']} ===", flush=True)
    return payload


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=int, default=364, help="Lookback days (default 364 for full active backfill; 7 for delta)")
    p.add_argument("--write-status-only", action="store_true", help="Write _status.json to R2 from current state.sqlite without calling SAM.gov")
    args = p.parse_args()
    if args.write_status_only:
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
