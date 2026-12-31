"""Reads the text of an attachment: PDF, Word, Excel, PowerPoint, RTF, HTML and plain text.

For the two attachment jobs (SAM.gov and Grants.gov). The SAM.gov job reads PDF, Word, Excel and RTF files with it; the
Grants.gov job reads every file with it. It makes no network requests, writes no files and knows nothing of the jobs.

    read(data, name, "SAM.gov")   -> Read(text, pages, scanned, status, reader)
    unpack(data, name, skipped)   -> the documents inside a zip or PDF portfolio, or the file itself

For "Grants.gov" the text is, to the byte, what that job's own reader gave; `corrected` in SOURCES marks
what it did not do. Its stored text is not read again when this file changes (READERS in that job). For "SAM.gov" it
closes the faults of that job's reader (extractor version 2).

read() works in a child process with a limit on time and memory. What goes wrong is said by the status, never by
an exception:

    ok                      the text layer or the document was read whole
    ok_ocr                  as ok, and pages were read from images; each says so (OCR_PAGE)
    ok_ocr_noisy            most of those pages look like drawings
    ok_ocr_partial, partly_unreadable, parse_timeout_partial
                            some pages are missing; the text says which
    ok_cut                  longer than the limits allow; the text ends with what was left out (SAM.gov only, where every
                            sheet of a long workbook has its share)
    needs_ocr, no_text_extracted, empty_form
                            nothing to read; the text is empty or only says why
    parse_timeout, worker_error:..., pdf_error:... and the like
                            reading failed; the text is empty
    encrypted_office_file, legacy_office_skipped:..., unsupported_ext:...
                            not a kind this can read
"""
from __future__ import annotations

import codecs
import datetime as dt
import io
import multiprocessing
import os
import queue
import re
import shutil
import struct
import subprocess
import time
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import NamedTuple

import openpyxl
import pymupdf
from docx import Document

READER_VERSION = 3


@dataclass(frozen=True)
class Source:
    name: str        # as the notes in the text call it
    strikes: bool    # leave out what is struck out in a PDF
    menus: bool      # keep a menu that stands beside every page of a PDF once
    html: bool       # give a web page's text; False keeps its source as it is
    corrected: bool  # with what the Grants.gov job's own reader did not do; False keeps its text as it is
    word_strikes: bool = True  # leave out what is struck out or deleted in a Word or RTF file


SOURCES = {
    "SAM.gov": Source("SAM.gov", strikes=False, menus=False, html=False, corrected=True),
    "Grants.gov": Source("Grants.gov", strikes=True, menus=True, html=True, corrected=False),
}


@dataclass(frozen=True)
class Limits:
    parse_seconds: float = 60       # for everything but OCR
    ocr_seconds: float = 90         # for the OCR of one PDF, after its text layer
    ocr_page_seconds: float = 20
    ocr_pages: int = 200
    memory_bytes: int = 2_500_000_000  # of the reading process
    text_chars: int = 20_000_000
    workbook_chars: int = 2_000_000


class Read(NamedTuple):
    text: str
    pages: int    # of a PDF, else 0
    scanned: int  # pages without a usable text layer, which OCR was to read
    status: str
    reader: int = READER_VERSION


OCR_WORKERS = 8
OCR_POINTS = 200_000_000  # of the pictures in OCR at one time, over 3 GB; a drawing of 36 by 48 inches has 69 million
SPARE_SECONDS = 15  # past its own OCR deadline, before a reading process is stopped
OCR_AVAILABLE = shutil.which("tesseract") is not None
MAX_FILE_BYTES = 100 * 1024 * 1024  # of a file in a zip or portfolio
MAX_ZIP_DEPTH = 3
MAX_ZIP_UNCOMPRESSED = 300 * 1024 * 1024
MIN_PAGE_CHARS = 500  # of a web page's main part
SKIP_EXTS = {
    ".dwg", ".dxf", ".cad", ".tif", ".tiff", ".bmp", ".jpg", ".jpeg", ".png",
    ".gif", ".webp", ".mp4", ".mov", ".avi", ".mp3", ".wav", ".exe", ".dll",
    ".bin", ".iso", ".shp", ".kmz", ".kml", ".step", ".stp", ".iges", ".igs",
}
# A DOCX, XLSX or text file with no text (only images, or empty) is never "ok"; the hosted tool shows the same status.
NO_TEXT_STATUS = "no_text_extracted"
TEXT_EXTS = {".txt", ".csv", ".tsv", ".xml", ".json", ".md", ".htm", ".html", ".rtf"}
HTML = {".htm", ".html", ".xhtml"}

# The notes this reader puts in a text. Their wording is agreed on; other programs look for some of them.
STRUCK_PAGE = "[Struck-out wording on this page was left out of this text.]"
STRUCK_FILE = "[This file is a marked-up copy. Struck-out (deleted) wording was left out of this text. If a clean copy is posted too, prefer that one.]"
OCR_PAGE = "[This page was read from an image. Check figures against the original file.]"
EQUATION = "[An equation here was not read.]"
HIDDEN_SHEET = "[This sheet is hidden in the file.]"
CHECKBOXES = "[This form has checkboxes. This text lists every option and does not show which boxes are checked. Open the original file to see the selections.]"
OLD_WORD = "[Old Word format (.doc): struck-out or deleted wording cannot be told apart from current wording in this text.]"
UNREADABLE_PAGE = "[Unreadable text removed: this page's font has no character map, so its text did not extract. Open the original on SAM.gov.]"
BLANKS_LEFT_OUT = "[Blank cells of this sheet are left out, so a value may not stand under its heading.]"


def too_long(left_out: str, source: Source) -> str:
    return f"[This file is too long to be read whole. Left out: {left_out}. Open the original on {source.name}.]"


# --- What a file is ---------------------------------------------------------------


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


def is_html(data: bytes, ext: str) -> bool:
    return real_ext(data, ext) in HTML or (ext in ("", ".txt", ".xml") and sniff_ext(data) == ".html")


def named(name: str, data: bytes) -> str:
    """The file's name with an extension the extractors know it by."""
    return name if plausible_ext(name) else f"{name}{sniff_ext(data)}"


# --- Text -------------------------------------------------------------------------


def strip_nul(text: str) -> str:
    return text.replace("\x00", "") if text else (text or "")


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


def clean_text(text: str, source: Source) -> str:
    text = plain_signs(plain_letters(strip_nul(text)).encode("utf-8", "replace").decode("utf-8"))
    if source.name != "SAM.gov":
        text = text.replace("open original on SAM.gov", f"open the original on {source.name}").replace(
            "Open the original on SAM.gov", f"Open the original on {source.name}")
    return text.strip()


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


def _runs(numbers: set[int]) -> list[list[int]]:
    runs: list[list[int]] = []
    for number in sorted(numbers):
        if runs and runs[-1][-1] == number - 1:
            runs[-1].append(number)
        else:
            runs.append([number])
    return runs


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


# --- Pages that cannot be read ----------------------------------------------------


# Characters a text layer uses to pad forms and draw lines; left out when judging whether text is readable.
_FILL_CHARS = set("_.-\u2013\u2014=*|\u2022\u00b7")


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


# Common words as a font writes them whose codes are all moved by the same number ("WKH" is "the", moved by 29).
COMMON_WORDS = ("the and for shall with that this are not from will all any may must been have has which such each when than other their "
                "under within contract contractor government date page work services section part number name required item order "
                "following provide state use used").split()
SHIFTED: dict[str, list[tuple[int, str]]] = {}
for _by in range(-94, 95):
    for _word in COMMON_WORDS if abs(_by) not in (0, 32) else ():  # 32 is the step from small letters to capitals
        for _form in (_word, _word.capitalize(), _word.upper()):
            if all(32 < ord(_char) - _by < 256 for _char in _form):
                SHIFTED.setdefault("".join(chr(ord(_char) - _by) for _char in _form), []).append((_by, _word))


def is_shifted(text: str) -> bool:
    """Whether part of a page is in such codes: moved back by one and the same number, its words are common ones.
    Two short words can be chance (an acronym moved by one is another acronym), so they need eight letters
    together. Drawings, part lists and OCR noise make no common words, however they are moved."""
    found: dict[int, set[str]] = {}
    for word in set(re.split(r"[\s\x00-\x20]+", text)):
        for by, meant in SHIFTED.get(word, ()):
            found.setdefault(by, set()).add(meant)
    return any(len(words) > 1 and sum(map(len, words)) >= 8 for words in found.values())


def is_lettered(text: str) -> bool:
    """The Grants.gov job's test for a font that stands one letter for another: such a page is all letters, but they
    make no words. On ordinary pages, in any language in Latin letters, 80% and more of the longer words have a vowel
    and no run of five consonants. SAM.gov's drawings and equipment lists do not, so it is not used there."""
    words = [word.lower() for word in re.findall(r"[A-Za-z\u00c0-\u024f]{4,}", text)]
    good = sum(1 for word in words if not re.fullmatch(r"[bcdfghjklmnpqrstvwxz]+", word) and not re.search(r"[bcdfghjklmnpqrstvwxz]{5}", word))
    return len(words) >= 40 and good < 0.7 * len(words)


def is_unreadable(text: str, source: Source) -> bool:
    return is_unreadable_text(text) or (is_shifted(text) if source.corrected else is_lettered(text))


# What a viewer that cannot open a dynamic (XFA) form or a PDF portfolio shows on the page instead of its content.
VIEWER_MESSAGE = re.compile(
    r"If\s+this\s+message\s+is\s+not\s+eventually\s+replaced\s+by\s+the\s+proper\s+contents\s+of\s+the\s+document"
    r"|open\s+this\s+PDF\s+portfolio\s+in"
    r"|To\s+view\s+the\s+full\s+contents\s+of\s+this\s+document,\s+you\s+need\s+a\s+later\s+version\s+of\s+the\s+PDF\s+viewer"
    r"|requires\s+Adobe\s+Reader\s+\d",
    re.I,
)
XFA_PAGE_TEXT = "[Dynamic (XFA) form: this page only tells viewers to open it in Adobe Reader; the form's text is under \"Form content\" below.]"
PLACEHOLDER_PAGE_TEXT = ("[This page only tells viewers to open the file in Adobe Reader (a dynamic form or PDF portfolio); "
                         "its content did not extract. Open the original on SAM.gov.]")


def is_viewer_placeholder(text: str | None) -> bool:
    """Whether a page's text is only that message."""
    return bool(text) and len(text) < 2000 and bool(VIEWER_MESSAGE.search(text))


# --- PDF forms --------------------------------------------------------------------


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


def form_text(doc) -> str:
    """The wording of a fillable (XFA) form, without the pictures some carry as one long run of letters."""
    return "\n".join(line for line in xfa_form_text(doc).split("\n") if max(map(len, line.split()), default=0) <= 300)


# The forms whose checkboxes matter most, by wording that only their own first page has: SF 30, SF 1449, DD 254.
CHECKBOX_FORMS = [tuple(re.compile(part, re.I) for part in parts) for parts in (
    (r"AMENDMENT\s+OF\s+SOLICITATION\s*/\s*MODIFICATION\s+OF\s+CONTRACT", r"ITEM\s+ONLY\s+APPLIES\s+TO\s+AMENDMENTS|REQUISITION\s*/\s*PURCHASE\s+REQ"),
    (r"SOLICITATION\s*/\s*CONTRACT\s*/\s*ORDER\s+FOR\s+COMMERCIAL", r"OFFEROR\s+TO\s+COMPLETE|SET[\s-]*ASIDE|METHOD\s+OF\s+SOLICITATION"),
    (r"CONTRACT\s+SECURITY\s+CLASSIFICATION\s+SPECIFICATION", r"WHEN\s+FILLED\s+IN|EDITION\s+IS\s+OBSOLETE|OMB\s+NO"),
)]
# A mark kept beside its option ("[X] is extended"): that text does show what is checked.
SHOWN_MARK = re.compile(r"(?:[\u2611\u2612\u2713\u2714\u2718]|\[ ?x ?\]|(?<![\w(])_*x_*)[ \t]*(?:is\s+(?:not\s+)?extended|is\s+not\s*,|"
                        r"is\s+required\s+to\s+sign|the\s+above\s+number|unrestricted|set\s+aside|see\s+addendum)", re.I)


def is_checkbox_form(text: str) -> bool:
    """Whether a page is one of these forms and its text does not show which boxes are checked."""
    return any(all(part.search(text) for part in parts) for parts in CHECKBOX_FORMS) and not SHOWN_MARK.search(text)


def _checkboxes(page) -> list[tuple[pymupdf.Rect, bool, str]]:
    """(place, whether it is checked, its name) of a page's live checkboxes and radio buttons."""
    boxes = []
    for widget in page.widgets() or []:
        if widget.field_type not in (pymupdf.PDF_WIDGET_TYPE_CHECKBOX, pymupdf.PDF_WIDGET_TYPE_RADIOBUTTON):
            continue
        kind, state = page.parent.xref_get_key(widget.xref, "AS")
        if kind != "name":
            state = f"/{widget.field_value}" if widget.field_value in (widget.on_state(), True) else "/Off"
        boxes.append((widget.rect, state not in ("/Off", "/"), widget.field_label or widget.field_name or ""))
    return boxes


def _box_marks(lines: list[dict], boxes: list[tuple[pymupdf.Rect, bool, str]]) -> tuple[dict[int, list[tuple[int, int, str]]], list[str]]:
    """Where in the lines of a page the boxes go, as edits (from, to, new text): before the wording right of a box, else
    after the wording left of it; and lines for the boxes that stand by themselves. The sign a viewer draws in a checked box
    comes out as a stray digit, and goes."""
    edits: dict[int, list[tuple[int, int, str]]] = {}
    alone = []
    chars = [(number, at, char["c"], char["bbox"], span["font"]) for number, line in enumerate(lines)
             for at, (span, char) in enumerate((span, char) for span in line["spans"] for char in span["chars"])]
    for number, at, _, (x0, y0, x1, y1), font in chars:
        if "Dingbats" in font and any(rect.contains(((x0 + x1) / 2, (y0 + y1) / 2)) for rect, _, _ in boxes):
            edits.setdefault(number, []).append((at, at + 1, ""))
    for rect, checked, name in boxes:
        sign, middle, best = "\u2612" if checked else "\u2610", (rect.y0 + rect.y1) / 2, None
        for number, at, char, (x0, y0, x1, y1), font in chars:
            if char.isspace() or "Dingbats" in font or not y0 - 2 < middle < y1 + 2:
                continue
            if -2 < x0 - rect.x1 < 40:
                best = min(best or (2,), (0, x0 - rect.x1, number, at))
            elif -2 < rect.x0 - x1 < 40:
                best = min(best or (2,), (1, rect.x0 - x1, number, at + 1))
        if best is None:
            alone.append(f"{sign} {name}".strip())
        else:
            side, _, number, at = best
            edits.setdefault(number, []).append((at, at, f" {sign}" if side else f"{sign} "))
    return edits, alone


# --- PDF pages --------------------------------------------------------------------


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


def page_text(page, source: Source, strikes: bool) -> str:
    """A PDF page's text with joined letters (fi, ff) as letters, without what is struck out on it when `strikes`, and
    with its live checkboxes in their places."""
    flags = pymupdf.TEXTFLAGS_TEXT & ~pymupdf.TEXT_PRESERVE_LIGATURES
    plain = page.get_text("text", flags=flags) or ""
    if not plain.strip() or is_unreadable(plain, source):
        return plain
    drawn = _strike_lines(page) if strikes else []
    boxes = _checkboxes(page) if source.corrected else []
    if not drawn and not boxes:
        return plain
    lines = [line for block in page.get_text("rawdict", flags=flags)["blocks"] for line in block.get("lines", [])]
    texts = ["".join(char["c"] for span in line["spans"] for char in span["chars"]) for line in lines]
    struck = [_runs(_struck(line, drawn)) for line in lines]
    if not any(struck) and not boxes:
        return plain
    added = _written_above(lines, texts, struck)
    edits, alone = _box_marks(lines, boxes)
    out = []
    for number, text in enumerate(texts):
        if number in added.values():
            continue
        changes = []
        for at, run in enumerate(struck[number]):
            start, end = run[0], run[-1] + 1
            gap = " " if any(char.isspace() for char in text[start:end]) else ""
            if (number, at) in added:
                new = texts[added[number, at]].strip()
                gap = f"{' ' if text[:start][-1:].isalnum() else ''}{new}{' ' if gap or text[end:][:1].isalnum() else ''}"
            changes.append((start, end, gap))
        for start, end, new in edits.get(number, ()):
            inside = next((change for change in changes if change[0] < start < change[1]), None)
            if inside is None or new:
                changes.append((inside[0], inside[0], new) if inside else (start, end, new))
        for start, end, new in sorted(changes, reverse=True):
            text = text[:start] + new + text[end:]
        if text.strip() or not edits.get(number):
            out.append(text + "\n")
    return "".join([*out, *(f"{line}\n" for line in alone)]) + (STRUCK_PAGE if any(struck) else "")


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


# --- OCR --------------------------------------------------------------------------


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


def ocr_png_bytes(png_bytes: bytes, timeout: float) -> str | None:
    """OCR text of one page; "" when the page is blank, None when OCR did not finish (out of time or failed)."""
    if timeout <= 1:
        return None
    try:
        done = subprocess.run(["tesseract", "stdin", "stdout", "--psm", "6"], input=png_bytes, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=timeout, env=dict(os.environ, OMP_THREAD_LIMIT="1"))
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.decode("utf-8", errors="replace").strip() if done.returncode == 0 else None


# --- PDF files --------------------------------------------------------------------


def _numbers(pages: Iterable[int]) -> str:
    """Pages (counted from 0) as a note names them."""
    pages = sorted(pages)
    return f"page{'s' if len(pages) > 1 else ''} {', '.join(str(i + 1) for i in pages[:20])}" + (f" and {len(pages) - 20} more" if len(pages) > 20 else "")


def _letters(text: str) -> int:
    return sum(char.isalnum() for char in text)


def pdf_text(data: bytes, source: Source, strikes: bool, limits: Limits, partial: Callable[[str, int, int, str], None]) -> tuple[str, int, int, str]:
    """(text, pages, scanned pages, status). The text layer comes first and goes to `partial`; then OCR reads the
    pages without one, on a clock of its own."""
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception as error:  # noqa: BLE001
        return "", 0, 0, f"pdf_error:{type(error).__name__}"
    with doc:
        pages = len(doc)
        texts: dict[int, str] = {}
        to_ocr: list[int] = []
        unreadable: set[int] = set()
        messages: set[int] = set()
        size, cut = 0, None
        for i, page in enumerate(doc):
            if size > limits.text_chars:
                cut = i
                break
            text = fix_symbol_font_text(page_text(page, source, strikes).strip())
            if is_viewer_placeholder(text):
                messages.add(i)  # OCR would read the same message; the form's own wording is read below
                continue
            if text and is_unreadable(text, source):
                unreadable.add(i)
                to_ocr.append(i)
                continue
            if len(text) < 50:  # whether or not the page lists an image: scans can sit inside form objects
                to_ocr.append(i)
            if text:
                if source.corrected and is_checkbox_form(text) and not _checkboxes(page):
                    text = f"{CHECKBOXES}\n{text}"
                texts[i] = text
                size += len(text)
        scanned = len(to_ocr)
        form = form_text(doc) if messages else ""
        for i in messages:
            texts[i] = XFA_PAGE_TEXT if form else PLACEHOLDER_PAGE_TEXT

        def has_content() -> bool:
            return bool(form) or any(i not in messages for i in texts)

        def whole(notes: list[str]) -> str:
            lost = {i for i in unreadable if i not in texts}
            shown = texts | dict.fromkeys(lost, UNREADABLE_PAGE) if source.corrected else texts
            parts = [f"--- Page {i + 1} ---\n{shown[i]}" for i in sorted(shown)]
            if form:
                parts.append(f"=== Form content (dynamic XFA form; layout not kept) ===\n{form}")
            parts += notes
            if lost and not source.corrected:
                parts.append(f"--- [Unreadable text (a font with no character map) on {_numbers(lost)} was not recovered \u2014 open original on SAM.gov] ---")
            if cut is not None:
                parts.append(too_long(f"pages {cut + 1:,} to {pages:,}", source))
            return "\n\n".join(parts)

        def final(status: str) -> str:
            if pages and not has_content():
                return NO_TEXT_STATUS if messages else "needs_ocr"
            if status == "needs_ocr" and form:
                status = "ok"
            if status in ("ok", "ok_ocr", "ok_ocr_noisy") and (any(i not in texts for i in unreadable) or (messages and not form)):
                return "partly_unreadable"
            return "ok_cut" if cut is not None and source.corrected and status.startswith("ok") else status

        status = "needs_ocr" if pages and (scanned >= pages or not has_content()) else "ok"
        if not (OCR_AVAILABLE and to_ocr):
            return whole([]), pages, scanned, final(status)
        waiting = [f"--- [OCR did not finish on {_numbers(to_ocr)} \u2014 open original on SAM.gov] ---"] if source.corrected else []
        partial(whole(waiting), pages, scanned, status)

        deadline = time.monotonic() + limits.ocr_seconds
        targets = to_ocr[:limits.ocr_pages]
        jobs, sizes, unfinished, noisy = [], [], [], []
        finished = used = 0
        with ThreadPoolExecutor(max_workers=min(OCR_WORKERS, len(targets))) as pool:
            for i in targets:
                # A few pages at a time, and fewer of large drawings: OCR takes some 16 bytes for each point of a picture.
                points = doc[i].rect.width * doc[i].rect.height * (200 / 72) ** 2
                while (busy := [size for size, job in sizes if not job.done()]) and time.monotonic() < deadline and (
                        len(busy) >= 2 * OCR_WORKERS or sum(busy) + points > OCR_POINTS):
                    time.sleep(0.02)
                if time.monotonic() >= deadline:
                    break
                picture = doc[i].get_pixmap(dpi=200).tobytes("png")
                jobs.append((i, pool.submit(lambda png: ocr_png_bytes(png, min(limits.ocr_page_seconds, deadline - time.monotonic())), picture)))
                sizes.append((points, jobs[-1][1]))
            for i, job in jobs:
                text = job.result()
                if text is None:
                    if i not in texts:
                        unfinished.append(i)
                    continue
                finished += 1
                if source.corrected and i in texts and _letters(text) <= _letters(texts[i]) + 20:
                    continue  # the picture says no more than the page's own few words, which have no reading mistakes
                if text:
                    note = f"{CHECKBOXES}\n" if source.corrected and is_checkbox_form(text) else ""
                    texts[i] = f"{OCR_PAGE}\n{note}{text}"
                    used += 1
                    if ocr_text_is_noise(text):
                        noisy.append(i)
        late = time.monotonic() >= deadline
        notes = []
        unread = sorted({*unfinished, *(i for i in targets[len(jobs):] if i not in texts)})
        if late:
            notes.append(f"--- [OCR time budget reached: OCR finished {finished} of {len(targets)} scanned pages"
                         + (f"; {_numbers(unread)} not read" if unread else "") + " \u2014 open original on SAM.gov] ---")
        elif unread:
            notes.append(f"--- [OCR did not finish on {_numbers(unread)} \u2014 open original on SAM.gov] ---")
        if scanned > limits.ocr_pages:
            notes.append(f"--- [OCR capped at {limits.ocr_pages} of {scanned} scanned pages \u2014 open original on SAM.gov] ---")
        if noisy:
            notes.append(noisy_ocr_note([i + 1 for i in sorted(noisy)]))
        incomplete = late or bool(unfinished)
        if used:
            status = "ok_ocr_partial" if incomplete else "ok_ocr"
            if status == "ok_ocr" and len(noisy) * 2 >= used:
                status = "ok_ocr_noisy"
        elif incomplete and status == "ok":
            status = "partly_unreadable"
        return whole(notes), pages, scanned, final(status)


# --- Word -------------------------------------------------------------------------


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_MC_FALLBACK = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"
MATH = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
DIAGRAM = "{http://schemas.openxmlformats.org/drawingml/2006/diagram}"
RELATION = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
# Characters of Word's symbol fonts that say whether something is checked, by code.
WINGDINGS = (dict.fromkeys((0x6F, 0x71, 0x72, 0xA8), "\u2610") | dict.fromkeys((0x78, 0xFD, 0xFE), "\u2612") | {0xFC: "\u2713", 0xB7: "\u2022"})
WINGDINGS_2 = dict.fromkeys((0x51, 0x52, 0x53, 0x54), "\u2612") | {0x50: "\u2713", 0xA3: "\u2610"}


def _word_symbol(element) -> str:
    try:
        code = int(element.get(f"{_W}char", ""), 16) & 0xFF
    except ValueError:
        return ""
    return {"wingdings": WINGDINGS, "wingdings 2": WINGDINGS_2, "symbol": {0xB7: "\u2022"}}.get(element.get(f"{_W}font", "").lower(), {}).get(code, "")


def _word_field(element) -> str:
    """What an old-style form field shows that is not in the text: a checkbox's state, a list's choice."""
    def on(mark) -> bool:
        return mark is not None and mark.get(f"{_W}val", "1") not in ("0", "false", "off")

    box, choices = element.find(f"{_W}ffData/{_W}checkBox"), element.find(f"{_W}ffData/{_W}ddList")
    if box is not None:
        checked = box.find(f"{_W}checked")
        return "\u2612" if on(checked if checked is not None else box.find(f"{_W}default")) else "\u2610"
    if choices is not None:
        entries = [entry.get(f"{_W}val", "") for entry in choices.findall(f"{_W}listEntry")]
        chosen = next((mark.get(f"{_W}val", "") for name in ("result", "default") if (mark := choices.find(f"{_W}{name}")) is not None), "0")
        return entries[int(chosen)] if chosen.isdigit() and int(chosen) < len(entries) else ""
    return ""


def word_text(data: bytes, source: Source) -> str:
    """A Word file's text in the order of the document: tables, text boxes, diagrams and content controls where they
    stand, footnotes and endnotes after the paragraph they belong to. Deleted and struck-out wording is left out (or, without
    `source.word_strikes`, in as any other), inserted wording is in. `source.corrected` also reads checkbox and list fields, and signs of symbol fonts."""
    w, fallback = _W, _MC_FALLBACK
    document = Document(io.BytesIO(data))
    notes = _word_notes(document)
    numbers = {"footnote": 0, "endnote": 0}
    left_out = {f"{w}moveFrom", fallback} | ({f"{w}del"} if source.word_strikes else set())  # what was moved stands where it went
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
                elif source.word_strikes and child.tag == f"{w}r" and (is_on(child, "strike") or is_on(child, "dstrike")):
                    struck.append((len(words), "".join(e.text or "" for e in child.iter(f"{w}t"))))
                    words.append("")
                elif child.tag in (f"{w}t", f"{w}delText"):  # the second only within a deletion
                    words.append(child.text or "")
                elif child.tag == f"{w}tab":
                    words.append("\t")
                elif child.tag in (f"{w}br", f"{w}cr"):
                    words.append("\n")
                elif source.corrected and child.tag == f"{w}sym":
                    words.append(_word_symbol(child))
                elif source.corrected and child.tag == f"{w}fldChar":
                    words.append(_word_field(child))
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
            if source.word_strikes and row.find(f"{w}trPr/{w}del") is not None:
                continue
            cells = ["\n".join(blocks(cell)) for cell in _within(row, f"{w}tc", left_out)]
            if line := " | ".join(cell for cell in cells if cell):
                lines.append(line)
        return lines

    text = "\n".join(blocks(document.element.body))
    return f"{STRUCK_FILE}\n{text}" if dropped and text else text


def _word_notes(document) -> dict[tuple[str, str], object]:
    """The footnotes and endnotes of a Word file, by kind and id."""
    notes = {}
    for relation in document.part.rels.values():
        kind = relation.reltype.rsplit("/", 1)[-1].removesuffix("s")
        if kind in ("footnote", "endnote") and not relation.is_external:
            for note in ET.fromstring(relation.target_part.blob):
                if note.get(f"{_W}type", "normal") == "normal":
                    notes[kind, note.get(f"{_W}id")] = note
    return notes


def _diagram_text(document, ids) -> list[str]:
    """The wording of a diagram (SmartArt), which a Word file keeps in a part of its own."""
    part = document.part.related_parts.get(ids.get(f"{RELATION}dm"))
    if part is None:
        return []
    points = ET.fromstring(part.blob).iter(f"{DIAGRAM}pt")
    return [line for point in points if point.get("type", "node") == "node"
            for line in _dml_paragraphs(ET.tostring(point))]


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
        elif child.tag not in left_out and child.tag != f"{_W}tbl":
            yield from _within(child, tag, left_out)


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


# --- Excel ------------------------------------------------------------------------


def workbook_text(sheets: Iterable[tuple[str, bool, Iterable[list[str]]]], source: Source, most: int) -> str:
    """Every (name, whether hidden, rows) of a workbook, up to `most` characters; what is left out after that is
    counted. A blank cell keeps its place, so that a value stays under its heading; a column that is blank in the
    whole sheet, a blank row, and the blank end of a row are left out."""
    if source.corrected:
        return shared_workbook_text(sheets, source, most)
    parts, size, unread = [], 0, []
    for name, hidden, rows in sheets:
        kept, more = [], 0
        for cells in rows:
            filled = _filled(cells)
            if not filled:
                continue
            length = sum(len(cells[i]) + 3 for i in filled)
            if size + length > most:
                more += 1
                size = most  # from here on nothing is added: a later short row would look like the next one
                continue
            size += length
            kept.append(cells[:filled[-1] + 1])
        blanks = _blanks(kept)
        aligned = size + 2 * blanks <= most  # else so sparse that the blanks alone would fill the text
        size += 2 * blanks if aligned else 0
        if kept:
            parts.append(_sheet_text(name, hidden, kept, aligned))
        if more:
            unread.append(_rows_left_out(name, more))
    if unread:
        parts.append(too_long('; '.join(unread), source))
    return "\n\n".join(parts)


def _filled(cells: list[str]) -> list[int]:
    return [i for i, cell in enumerate(cells) if cell]


def _blanks(rows: list[list[str]]) -> int:
    """The blank cells that stand between values once the columns blank in the whole sheet are gone."""
    columns = {i for cells in rows for i in _filled(cells)}
    return sum(sum(1 for i in columns if i < len(cells) and not cells[i]) for cells in rows)


def _sheet_text(name: str, hidden: bool, rows: list[list[str]], aligned: bool) -> str:
    if aligned:
        columns = sorted({i for cells in rows for i in _filled(cells)})
        lines = [re.sub(r" {2,}", " ", " | ".join(cells[i] for i in columns if i < len(cells))).strip() for cells in rows]
    else:
        lines = [BLANKS_LEFT_OUT, *(" | ".join(cell for cell in cells if cell) for cells in rows)]
    return f"=== Sheet: {name} ===\n" + (f"{HIDDEN_SHEET}\n" if hidden else "") + "\n".join(lines)


def _rows_left_out(name: str, count: int) -> str:
    return f"{count:,} row{'s' if count > 1 else ''} of the sheet {name}"


@dataclass
class _Sheet:
    name: str
    hidden: bool
    rows: list[list[str]]
    lengths: list[int]  # of each row, without its blanks
    more: int = 0       # rows left out

    def cut(self, most: int) -> None:
        """Keeps the rows from the top that fit in `most` characters, and the first one always."""
        size = 0
        for n, length in enumerate(self.lengths):
            size += length
            if n and size > most:
                self.more += len(self.rows) - n
                del self.rows[n:], self.lengths[n:]
                return


def _fair_share(lengths: list[int], most: int) -> int:
    """The most characters one sheet may have so that all fit in `most`: a shorter sheet is whole, and the longer ones
    share what it leaves."""
    for n, length in enumerate(sorted(lengths)):
        share = most // (len(lengths) - n)
        if length > share:
            return share
        most -= length
    return max(lengths, default=0)


def shared_workbook_text(sheets: Iterable[tuple[str, bool, Iterable[list[str]]]], source: Source, most: int) -> str:
    """workbook_text with `most` shared by the sheets (_fair_share), so that a long one takes no other's place and every
    sheet with content is there."""
    held: list[_Sheet] = []
    for name, hidden, rows in sheets:
        sheet, size = _Sheet(name, hidden, [], []), 0
        for cells in rows:
            filled = _filled(cells)
            if not filled:
                continue
            length = sum(len(cells[i]) + 3 for i in filled)
            if sheet.rows and size + length > most:
                sheet.more += 1
                size = most  # a later short row would look like the next one
                continue
            size += length
            sheet.rows.append(cells[:filled[-1] + 1])
            sheet.lengths.append(length)
        if sheet.rows:
            held.append(sheet)
            # At once, so that no more than twice `most` is ever held: a share only gets smaller with more sheets.
            share = _fair_share([sum(one.lengths) for one in held], most)
            for one in held:
                one.cut(share)
    sizes = [sum(sheet.lengths) for sheet in held]
    blanks = [2 * _blanks(sheet.rows) for sheet in held]
    aligned = [not blank for blank in blanks]
    if any(sheet.more for sheet in held):
        # A sheet that fits its share with its blanks keeps them; the longer ones give up rows for that.
        def taken(share: int) -> int:
            return sum(size + blank if not sheet.more and size + blank <= share else min(size, share)
                       for sheet, size, blank in zip(held, sizes, blanks))

        low, high = 0, most
        while low < high:
            middle = (low + high + 1) // 2
            low, high = (middle, high) if taken(middle) <= most else (low, middle - 1)
        aligned = [not blank or (not sheet.more and size + blank <= low) for sheet, size, blank in zip(held, sizes, blanks)]
        for sheet in held:
            sheet.cut(low)
    else:
        spare = most - sum(sizes)
        for n in sorted(range(len(held)), key=blanks.__getitem__):  # else so sparse that the blanks alone would fill the text
            if blanks[n] <= spare:
                aligned[n] = True
                spare -= blanks[n]
    parts = [_sheet_text(sheet.name, sheet.hidden, sheet.rows, whole) for sheet, whole in zip(held, aligned)]
    if unread := [_rows_left_out(sheet.name, sheet.more) for sheet in held if sheet.more]:
        parts.append(too_long("; ".join(unread), source))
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


def xlsx_text(data: bytes, source: Source, limits: Limits) -> str:
    def code(cell) -> str | None:
        try:
            return getattr(cell, "number_format", None)
        except (TypeError, IndexError):  # some writers give a cell an empty or unknown style; its value can still be read
            if source.corrected:
                return None
            raise

    book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        if source.corrected:
            for sheet in book.worksheets:
                sheet.reset_dimensions()  # a sheet's own word on its size is wrong in some files, and cells past it would be lost
        return workbook_text(((sheet.title, sheet.sheet_state != "visible",
                               ([shown(cell.value, code(cell)) for cell in row] for row in sheet.iter_rows()))
                              for sheet in book.worksheets), source, limits.workbook_chars)
    finally:
        book.close()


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


def xls_text(data: bytes, source: Source, limits: Limits) -> str:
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
        return _xls_cell(cell, book.datemode, xlrd)

    try:
        return workbook_text(((sheet.name, sheet.visibility != 0, ([cell_text(cell) for cell in sheet.row(i)] for i in range(sheet.nrows)))
                              for sheet in map(book.sheet_by_name, book.sheet_names())), source, limits.workbook_chars)
    finally:
        book.release_resources()


# --- PowerPoint and RTF -----------------------------------------------------------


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
RTF_STRUCK = {"strike", "striked", "deleted"}
RTF_BREAKS = {"par", "sect", "page", "row"}  # where the wording of a text box is put in


def rtf_to_text(data: bytes, source: Source) -> str:
    """Plain text of an RTF document; for `source.corrected` without what is struck out or deleted in it, unless
    `source.word_strikes` is off, and with its text boxes, each after the paragraph or table row it is in."""
    s = data.decode("latin-1")
    out: list[str] = []
    stack: list[tuple[int, int, frozenset[str]]] = []
    skip = 0        # 1: a group a reader may ignore, which can hold a text box; 2: one without document text
    boxes: list[str] = []  # read, not put in yet
    around: list[tuple[int, list[str]]] = []  # per open text box, how deep it is and the text it stands in
    marks: frozenset[str] = frozenset()  # which of RTF_STRUCK are on
    struck: list[str] = []  # the wording left out since the last that stays
    uc = 1          # characters of fallback text after each \uN
    fallback = 0    # fallback characters still to drop
    decoder = codecs.getincrementaldecoder("cp1252")("replace")  # keeps the first byte of a two-byte character
    dropped = False

    def add(text: str, always: bool = False) -> None:
        """Wording, unless it is struck out; `always` for breaks, which stay."""
        nonlocal dropped
        if marks and not always:
            struck.append(text)
            return
        if struck:
            gone = "".join(struck)
            struck.clear()
            dropped = dropped or bool(gone.strip())
            if any(map(str.isspace, gone)):
                out.append(" ")
        out.append(text)

    def close_box() -> None:
        nonlocal out
        add("", always=True)
        boxes.append("".join(out).strip())
        out = around.pop()[1]

    def put_in_boxes() -> None:
        out.extend(f"{box}\n" for box in boxes if box)
        boxes.clear()

    at = 0
    while m := _RTF_TOKEN.search(s, at):
        at = m.end()
        word, arg, hexc, sym, brace, plain = m.groups()
        if brace == "{":
            stack.append((skip, uc, marks))
            fallback = 0
        elif brace == "}":
            if around and around[-1][0] == len(stack):
                close_box()
            skip, uc, marks = stack.pop() if stack else (0, 1, frozenset())
            fallback = 0
        elif sym is not None:
            if sym == "*":
                skip = max(skip, 1)  # an ignorable destination: metadata this reader does not use
            elif skip:
                pass
            elif sym in "\\{}":
                add(sym)
            elif sym == "~":
                add("\u00a0")
            elif sym == "_":
                add("-")
            elif sym in "\r\n":
                add("\n")
        elif hexc is not None:
            if fallback:
                fallback -= 1
            elif not skip:
                add(decoder.decode(bytes([int(hexc, 16)])))
        elif word is not None:
            if word in _RTF_SKIP:
                skip = 2
            elif word == "shptxt" and source.corrected and skip < 2:
                around.append((len(stack), out))
                out, skip = [], 0
            elif word == "shprslt" and source.corrected:
                skip = 2  # the shape once more, for older readers
            elif word == "ansicpg" and arg:
                try:
                    decoder = codecs.getincrementaldecoder(f"cp{arg}")("replace")
                except LookupError:
                    pass
            elif word == "uc" and arg:
                uc = int(arg)
            elif word == "u" and arg:
                if not skip:
                    n = int(arg)
                    add(chr(n + 65536 if n < 0 else n))
                fallback = uc
            elif word == "bin" and arg:
                at += max(0, int(arg))  # that many bytes of data, not RTF
            elif not skip and word in _RTF_CHARS:
                add(_RTF_CHARS[word], always=True)
                if word in RTF_BREAKS and not around:
                    put_in_boxes()
            elif source.corrected and source.word_strikes and word in RTF_STRUCK:
                marks = marks - {word} if arg == "0" else marks | {word}
            elif word == "plain":
                marks = frozenset()
        elif plain is not None:
            if fallback:
                drop = min(fallback, len(plain))
                plain = plain[drop:]
                fallback -= drop
            if not skip and plain:
                if decoder.getstate()[0]:  # the second byte of a character, written as itself
                    add(decoder.decode(plain[:1].encode("latin-1")))
                    plain = plain[1:]
                add(plain)
    while around:  # the file ends within a text box
        close_box()
    add("", always=True)
    if boxes:
        out.append("\n")
        put_in_boxes()
    text = "".join(out).replace("\r", "")
    # A character past U+FFFF is written as two halves.
    text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return f"{STRUCK_FILE}\n{text}" if dropped and text else text


# --- HTML -------------------------------------------------------------------------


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
    source = decode_text_bytes(data)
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


# --- Zips and portfolios ----------------------------------------------------------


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


def unpack(data: bytes, filename: str, depth: int = 0, skipped: list | None = None) -> list[tuple[str, bytes]]:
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
            return [(f"{filename}/{n}", b) for n, b in unpack(inner_bytes, inner_name, depth + 1, inner_skipped)]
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


# --- One document -----------------------------------------------------------------


def _document(data: bytes, kind: str, source: Source, limits: Limits) -> tuple[str, int, int, str]:
    """As pdf_text, for every other kind of file."""
    readers: dict[str, Callable[[], str]] = {
        ".docx": lambda: word_text(data, source), ".doc": lambda: doc_text(data), ".rtf": lambda: rtf_to_text(data, source),
        ".xlsx": lambda: xlsx_text(data, source, limits), ".xlsm": lambda: xlsx_text(data, source, limits),
        ".xls": lambda: xls_text(data, source, limits), ".pptx": lambda: pptx_text(data)}
    if kind == "encrypted":
        return "", 0, 0, "encrypted_office_file"
    if kind == ".ppt":  # there is no reader for PowerPoint 97-2003 without PowerPoint
        return "", 0, 0, "legacy_office_skipped:.ppt"
    if kind not in readers and kind not in TEXT_EXTS:
        return "", 0, 0, f"unsupported_ext:{kind or 'none'}"
    try:
        text = readers[kind]() if kind in readers else decode_text_bytes(data)
    except ImportError:
        return "", 0, 0, f"legacy_office_skipped:{kind}"
    except OldWordFormat:
        return "", 0, 0, "legacy_office_skipped:.doc (Word 6/95 format)"
    except Exception as error:  # noqa: BLE001
        if kind == ".doc" and isinstance(error, PermissionError):
            return "", 0, 0, "encrypted_office_file"
        return "", 0, 0, f"{kind[1:] if kind in readers else 'text'}_error:{type(error).__name__}"
    if not text.strip():
        return "", 0, 0, NO_TEXT_STATUS
    status = "ok"
    if source.corrected:
        if kind == ".doc":
            text = f"{OLD_WORD}\n{text}"
        elif kind == ".docx" and is_checkbox_form(text[:6000]) and not re.search("[\u2610-\u2612]", text):
            text = f"{CHECKBOXES}\n{text}"
    if len(text) > limits.text_chars:
        text = f"{text[:limits.text_chars]}\n\n{too_long(f'everything after the first {limits.text_chars:,} characters', source)}"
        status = "ok_cut" if source.corrected else status
    elif source.corrected and kind in (".xlsx", ".xlsm", ".xls") and text.rpartition("\n\n")[2].startswith(too_long("", source)[:40]):
        status = "ok_cut"
    return text, 0, 0, status


def _finished(text: str, status: str, kind: str, source: Source) -> tuple[str, str]:
    """(the text as it is kept, the status)"""
    words = re.sub(r"(?m)^--- .* ---$", "", text).strip()
    if status == NO_TEXT_STATUS or (status == "needs_ocr" and not words):
        if source.corrected:
            return clean_text(text, source), status
        return "", "empty_form" if status == NO_TEXT_STATUS and PLACEHOLDER_PAGE_TEXT in text else status
    if kind == ".pdf":
        text = join_split_words(text)
        if source.menus:
            text = drop_menus(text)
    if STRUCK_PAGE in text:
        text = f"{STRUCK_FILE}\n\n{text}"
    return clean_text(text, source), status


def _work(data: bytes, name: str, source: Source, strikes: bool, limits: Limits, answers) -> None:
    try:
        if source.html and is_html(data, plausible_ext(name)):
            answers.put(("final", (clean_text(read_html(data)[0], source), 0, 0, "ok")))
            return
        kind = real_ext(data, Path(name).suffix.lower())
        if kind == ".pdf":
            def partial(text: str, pages: int, scanned: int, status: str) -> None:
                answers.put(("partial", (_finished(text, "partial", kind, source)[0], pages, scanned, status)))

            text, pages, scanned, status = pdf_text(data, source, strikes, limits, partial)
        else:
            text, pages, scanned, status = _document(data, kind, source, limits)
        text, status = _finished(text, status, kind, source)
        answers.put(("final", (text, pages, scanned, status)))
    except MemoryError:
        answers.put(("final", ("", 0, 0, "worker_error:out_of_memory")))
    except Exception as error:  # noqa: BLE001
        answers.put(("final", ("", 0, 0, f"worker_error:{type(error).__name__}")))


def _memory(pid: int) -> int:
    """Bytes a process has in memory; 0 when that cannot be told."""
    try:
        if os.path.exists("/proc/self/statm"):
            return int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        return int(subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout.strip() or 0) * 1024
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return 0


def read(data: bytes, name: str, source: str, *, strikes: bool | None = None, word_strikes: bool | None = None, limits: Limits = Limits()) -> Read:
    """The text of one document. `strikes` turns the leaving out of struck-out wording in PDFs on or off, `word_strikes`
    that in Word and RTF files; None is the source's own setting. A PDF whose OCR hangs still gives its text layer, as parse_timeout_partial."""
    rules = SOURCES[source]
    if word_strikes is not None:
        rules = replace(rules, word_strikes=word_strikes)
    context = multiprocessing.get_context("fork")
    answers = context.Queue(maxsize=2)
    child = context.Process(target=_work, args=(data, named(name, data), rules, rules.strikes if strikes is None else strikes, limits, answers))
    child.start()
    held: Read | None = None
    problem, looked = "", 0.0
    deadline = time.monotonic() + limits.parse_seconds
    while not problem:
        try:
            kind, answer = answers.get(timeout=0.2)
        except queue.Empty:
            now = time.monotonic()
            if now >= deadline:
                problem = "parse_timeout"
            elif not child.is_alive() and answers.empty():
                problem = "worker_error:ended_early"
            elif now - looked >= 1:
                looked = now
                if _memory(child.pid) > limits.memory_bytes:
                    problem = "worker_error:out_of_memory"
            continue
        if kind == "final":
            child.join(5)
            if child.is_alive():
                child.kill()
                child.join(2)
            return Read(*answer)
        held = Read(*answer)
        deadline = time.monotonic() + limits.ocr_seconds + limits.ocr_page_seconds + SPARE_SECONDS
    child.kill()
    child.join(5)
    if held is not None:
        return held._replace(status="parse_timeout_partial")
    return Read("", 0, 0, problem)
