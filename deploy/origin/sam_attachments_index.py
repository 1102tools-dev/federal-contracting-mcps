"""The search index over the text of SAM.gov attachments. sam-attachments-sync updates it at the end of every run (update)
and sam-history/server.py answers from it, read-only (/attachments-index/query; deploy/sam-gov/src/attachment-search.ts).

It is a file of its own beside the served bundles (sam-attachments.sqlite) and is made only from them, so it can be deleted
at any time: the next runs build it again. Nothing of it goes to Cloudflare.

  texts         every different text once: many notices attach the same file
  passages      a page of a text, or up to PASSAGE_CHARS of one without pages; id = text * 65536 + its number, so one text's
                passages are a range of ids. The text is compressed; the view passages_text reads it (unpack). That of a page also
                has the first words of the next one, after PAGE_END
  passages_fts  the words of every passage as written (whole words, no stems), as in the Grants.gov attachments index, but for
                those indexed_words writes otherwise: as many words, in the same order, so highlight() and snippet() stay right. After them
                come number_marks: which numbers a passage has only as part of longer ones
  notice_files  every attachment of every notice, numbered as get_opportunity numbers them, with its text, if any
  notices       what each notice's bundle was when it was indexed (stamp)
  symbol_words  the words with a symbol that touches them (C++, .NET, 50%), which passages_fts has without it (symbol_words), and codes such
                as 8(a) and A-10 (short_codes)
  symbols_left  the texts whose symbol words are not in there yet; until there are none, searches do without the table
  words_left    the texts indexed by code from before indexed_words

What decides whether a text is indexed again is the text itself (its hash), so a file that is read again, corrected or put
back is followed by itself. The words are those get_opportunity shows (served_text), so offsets are the same. What the
reader itself says in a text (without_notes) is not indexed: spaces stand in its place.

Readers never wait for the writer: a new file is prepared beside the served one and put in its place by a rename. The first
build takes several runs, goes on where it stopped, and is served only once every notice is in it.

By hand, as the account the job runs as: --check BUNDLES says how many texts were indexed before the reader's notes were left out
and are still to be looked at, and --reindex-notes BUNDLES SYNC_LOCK does that (reindex_notes). --check-symbols BUNDLES and
--fill-symbols BUNDLES SYNC_LOCK do the same for the texts whose symbol words are still to be added (fill_symbols). --check-words BUNDLES
says how many texts were indexed before indexed_words or number_marks, and --renew BUNDLES SYNC_LOCK builds the whole index anew beside the served one
(renew), which does what the other two do as well.
"""
import argparse
import collections
import contextlib
import fcntl
import functools
import gzip
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import unicodedata
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

SCHEMA_VERSION = "1"  # raised when what is stored changes: the index is then built anew while the old one is served
NAME = "sam-attachments-index"
PASSAGE_CHARS = 8000
OVERLAP_CHARS = 300  # of the next passage, after a cut that is not the end of a page, so no phrase is lost at it
PER_TEXT = 1 << 16
TOKENIZER = "unicode61 remove_diacritics 2"
MIN_FREE_BYTES = 20 * 10**9
COMMIT_NOTICES = 50
COPY_BYTES = 32 * 1024 * 1024

# Beside the layout, which stays as it is: code from before these tables reads and updates an index that has them, and one without them
# gets them the first time it is updated.
SYMBOLS_SCHEMA = """
CREATE TABLE IF NOT EXISTS symbol_words (word TEXT NOT NULL, passage INTEGER NOT NULL, PRIMARY KEY (word, passage)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS symbols_left (text INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS words_left (text INTEGER PRIMARY KEY);
"""
SCHEMA = f"""
-- AUTOINCREMENT: the number of a text that is gone never names another one.
CREATE TABLE texts (id INTEGER PRIMARY KEY AUTOINCREMENT, hash BLOB NOT NULL UNIQUE, chars INTEGER NOT NULL, passages INTEGER NOT NULL);
CREATE TABLE passages (
  id INTEGER PRIMARY KEY,
  page INTEGER,            -- the page it is on, for a file with page numbers
  at INTEGER NOT NULL,     -- where it starts in the attachment's text, as attachment_offset counts
  own INTEGER NOT NULL,    -- its length without what it repeats of the next one
  packed BLOB NOT NULL
);
CREATE VIEW passages_text AS SELECT id, unpack(packed) AS text FROM passages;
CREATE VIRTUAL TABLE passages_fts USING fts5(text, content='passages_text', content_rowid='id', tokenize='{TOKENIZER}');
CREATE TABLE notice_files (
  notice_id TEXT NOT NULL, file INTEGER NOT NULL, filename TEXT, status TEXT, chars INTEGER NOT NULL, text_id INTEGER,
  PRIMARY KEY (notice_id, file)
) WITHOUT ROWID;
CREATE INDEX notice_files_text ON notice_files(text_id);
CREATE TABLE notices (notice_id TEXT PRIMARY KEY, stamp TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
"""


def pack(text: str) -> bytes:
    return zlib.compress(text.encode("utf-8"), 6)


def unpack(packed: bytes) -> str:
    return zlib.decompress(packed).decode("utf-8")


def connect(path: Path, *, write: bool = False) -> sqlite3.Connection:
    db = sqlite3.connect(path if write else f"{path.resolve().as_uri()}?mode=ro", uri=not write, isolation_level=None, timeout=30)
    db.create_function("unpack", 1, unpack, deterministic=True)
    return db


# ---------- text ----------

# What JavaScript's trim() removes.
_SPACE = " \t\n\v\f\r\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_PAGE = re.compile(r"^---\s*Page\s+(\d+)\s*---[ \t]*$", re.M)
_NOTES = re.compile(r"^(?:--- \[|=== Form content \()", re.M)  # the job's own, after the last page
_WORD = re.compile(r"[^\W_]")
_PAGE_SPLIT = re.compile(r"^(---\s*Page\s+\d+\s*---)[ \t]*$", re.M)
# What get_opportunity shows in place of a page it does not show (deploy/sam-gov/src/attachments.ts).
UNREADABLE_PAGE = "[Unreadable text removed: this page's font has no character map, so its text did not extract. Open the original on SAM.gov.]"
VIEWER_PAGE = ("[This page only tells viewers to open the file in Adobe Reader (a dynamic form or PDF portfolio), so its content did not extract. "
               "Open the original on SAM.gov.]")
_VIEWER = re.compile(
    r"If\s+this\s+message\s+is\s+not\s+eventually\s+replaced\s+by\s+the\s+proper\s+contents\s+of\s+the\s+document|open\s+this\s+PDF\s+portfolio\s+in"
    r"|To\s+view\s+the\s+full\s+contents\s+of\s+this\s+document,\s+you\s+need\s+a\s+later\s+version\s+of\s+the\s+PDF\s+viewer", re.I)

# From here to is_mostly_words as in sam-attachments/sync.py, which needs more than this file has.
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
    kinds = collections.Counter("\ufffd" if ch == "\ufffd" else unicodedata.category(ch) for ch in counted)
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


def _shown_page(page: str) -> tuple[str, bool]:
    """A page as get_opportunity shows it, and whether that is a note in its place."""
    signs = sum("\uf020" <= char <= "\uf07e" for char in page)
    if signs and signs >= 0.5 * sum(1 + (char > "\uffff") for char in _NOT_SPACE.findall(page)):
        page = re.sub("[\uf020-\uf07e]", lambda sign: chr(ord(sign[0]) - 0xF000), page)
    if is_glyph_codes(page) or is_coded_letters(page):
        if not is_mostly_words(page):
            return f"\n{UNREADABLE_PAGE}\n\n", True
        page = _CONTROL_RE.sub(" ", page)
    if page.lstrip(_SPACE).startswith(UNREADABLE_PAGE):
        return page, True
    alone = page.strip(_SPACE)
    if alone and units(alone) < 2000 and _VIEWER.search(alone):
        return f"\n{VIEWER_PAGE}\n\n", True
    return page, False


def shown_text(text: str | None) -> tuple[str, int]:
    """A stored text as get_opportunity shows it, and how many of its pages are not shown (cleanAttachmentTextDetailed in
    deploy/sam-gov/src/attachments.ts)."""
    text = re.sub("\r\n?", "\n", (text or "").replace("\0", ""))
    text = re.sub("[\uf0a7\uf0b7\uf076]", "\u2022", text)
    hidden = 0
    if _has_suspect(text) or any(hint in text for hint in _SHIFTED_HINTS) or _VIEWER.search(text) or UNREADABLE_PAGE in text:
        parts = _PAGE_SPLIT.split(text)
        shown = False
        for i in range(2 if len(parts) > 1 else 0, len(parts), 2):
            parts[i], hides = _shown_page(parts[i])
            hidden += hides
            shown = shown or (not hides and bool(parts[i].strip(_SPACE)))
        if hidden and not shown and (len(parts) == 1 or not parts[0].strip(_SPACE)):
            return "", hidden
        text = "".join(parts)
    text = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", text)).strip(_SPACE)
    # A lone half of a character pair cannot be stored.
    return text.encode("utf-8", "replace").decode("utf-8"), hidden


def served_text(text: str | None) -> str:
    return shown_text(text)[0]


def shown_status(file: dict, text: str, hidden: int) -> str | None:
    """A file's status as get_opportunity gives it, for a file with text (attachmentDisplayStatus and pagesNeverRead there)."""
    status = file.get("status")
    if not text or status not in ("ok", "ok_ocr"):
        return status
    number = lambda name: file[name] if isinstance(file.get(name), (int, float)) else 0
    pages, markers = number("pdf_pages"), len(_PAGE.findall(text))
    without = pages - markers if pages and markers else 0
    never_read = without > number("scanned_pages") or (number("extractor_version") < 2 and without >= 5 and without / pages >= 0.25)
    return "partly_unreadable" if hidden or never_read else status


def units(text: str) -> int:
    """The length JavaScript gives a text."""
    return len(text) if text.isascii() else len(text.encode("utf-16-le")) // 2


# What the reader itself writes in a text (attachment_reader.py, and the older readers in sam-attachments/sync.py). Besides
# these there are only the page markers, which no passage includes.
_READER_NOTES = re.compile(
    r"\[(?:This page was read from an image\.|Struck-out wording on this page was left out|This file is a marked-up copy\. Struck-out"
    r"|An equation here was not read|This sheet is hidden in the file|This form has checkboxes\. This text lists"
    r"|Old Word format \(\.doc\):|Unreadable text removed: this page's font|Blank cells of this sheet are left out"
    r"|Dynamic \(XFA\) form: this page only tells|This page only tells viewers to open)[^\]\n]*\]"
    r"|^\[This file is too long to be read whole\. Left out: [^\n]*"
    r"|^\.\.\. \[truncated(?: >[\d,]+ rows|: \d+ additional sheets omitted[^\]\n]*)\]$"
    r"|\[(?:foot|end)note \d+\]|\[(?:Foot|End)note \d+: "
    r"|^=== (?:Slide \d+|Notes \d+|Filled-in values|Text boxes, content controls and nested tables) ===$", re.M)
_SHEET = re.compile(r"^=== Sheet: (.*) ===$", re.M)  # its name is the file's own
# Those that come after the last page, where _NOTES finds them.
_NOTES_AFTER = re.compile(r"^--- \[(?:OCR|Unreadable text) [^\n]*\] ---$|^=== Form content \([^\n]*\) ===$", re.M)


def _blank(note: re.Match) -> str:
    return " " * units(note[0])


def without_notes(text: str) -> str:
    """A text with spaces for the reader's notes and headings, but for those after the last page. Offsets stay the same."""
    return _SHEET.sub(lambda head: f"{'':11}{head[1]}{'':4}", _READER_NOTES.sub(_blank, text))


def _has_notes(words: str) -> bool:
    return any(notes.search(words) for notes in (_READER_NOTES, _SHEET, _NOTES_AFTER))


# ---------- words with symbols ----------

_WORD_RUN = re.compile(r"[^\W_]+")
_SYMBOLS = re.compile(r"([+#%$@])\1*|&|(?<![^\W_])(?<!\.)\.(?=[^\W_])")  # of the dots, that of .NET and not that of example.net
SYMBOL_WORD_CHARS, SYMBOL_RUN = 40, 8  # of a longer word or run of one symbol, its beginning
PART_OF_NUMBER = " "  # after a word that is only part of a number: the 50% of 0.50%, the $5 of $5,000
_DECIMALS, _THOUSANDS = re.compile(r"\d[.,]"), re.compile(r",\d{3}")
_ACCENTED = re.compile("[\u00aa\u00ba\u00c0-\u02af\u0386-\u04ff\u1e00-\u1fff]")


@functools.lru_cache(maxsize=None)
def _plain(letter: str) -> str:
    plain = unicodedata.normalize("NFD", letter)[0].lower()
    return plain if len(plain) == 1 else letter


def fold(text: str) -> str:
    """_fold in sam-history/server.py: without case or accents."""
    if text.isascii():
        return text.lower()
    return _ACCENTED.sub(lambda found: _plain(found[0]), text).lower()


def symbol_words(text: str) -> set[str]:
    """Each word of a passage that a symbol touches, with that symbol as often as it is there: "c++", ".net", "50%", "$5 " for $5,000
    (PART_OF_NUMBER), "r&" and "&d" for R&D and R & D. For a search for one such word these say which passages have it; for a longer term, which to read
    (_Term in sam-history/server.py, whose `key` is one of these)."""
    text, found = fold(text), set()
    for run in _SYMBOLS.finditer(text):
        signs, end, start = run[0][:SYMBOL_RUN], run.start(), run.end()
        if signs == "&":
            while end and text[end - 1].isspace():
                end -= 1
            while start < len(text) and text[start].isspace():
                start += 1
        if signs != ".":
            begin = end
            while begin and text[begin - 1].isalnum():
                begin -= 1
            if begin < end:
                part = begin > 1 and text[begin].isdigit() and _DECIMALS.match(text, begin - 2)
                found.add(text[begin:min(end, begin + SYMBOL_WORD_CHARS)] + signs + (PART_OF_NUMBER if part else ""))
        if word := _WORD_RUN.match(text, start):
            part = word[0][-1].isdigit() and _THOUSANDS.match(text, word.end())
            found.add(signs + word[0][:SYMBOL_WORD_CHARS] + (PART_OF_NUMBER if part else ""))
    return found


# ---------- what is indexed otherwise than written ----------

# Between a page's text and the first words of the next page, which a phrase that starts on the page may need.
PAGE_END = "\x1d"
# In the index such a word begins with this, so that only a phrase over the page's end finds it (_over_page_ends in sam-history/server.py).
NEXT_PAGE = "\ue000"
NEXT_WORDS, NEXT_CHARS = 16, 240
# For the hyphen and line end inside a broken word: marks the index reads as part of a word and leaves out. As long as what they stand for,
# which the query server puts back (_as_written).
JOINED = "\u0331\u0330"
_BROKEN = re.compile(r"(?<![\w-])([^\W\d_]{2,})-\n([^\W\d_]{2,})(?![\w-])")
_LETTERS = re.compile(r"[^\W\d_]+")
_OFTEN_HYPHENED = frozenset("anti cross hand high low multi non off on self semi well".split())  # before a hyphen that is one


@functools.lru_cache(maxsize=None)
def _single_characters() -> tuple[re.Pattern, dict[str, str]]:
    """Single characters that stand for plain letters or digits (\ufb01, \u00b2, \u2082, \uff21), with those. Raised and lowered digits count only
    after a letter: ft\u00b2 is ft2, but 10\u00b3 is not 103."""
    plain, digits = {}, {}
    for code in (*range(0xA0, 0x3400), *range(0xF900, 0x10000), *range(0x1D400, 0x1D800)):
        char = chr(code)
        kind, to = unicodedata.decomposition(char).partition(" ")[0], unicodedata.normalize("NFKC", char)
        if not kind.startswith("<") or not char.isalnum() or not to.isalnum() or char in "\u00aa\u00ba":
            continue
        if not to.isdigit():
            plain[char] = to
        elif kind in ("<super>", "<sub>"):
            digits[char] = to
        elif unicodedata.category(char) == "Nd":
            plain[char] = to
    small = "".join(digits)
    return re.compile(f"[{''.join(plain)}]|(?<=[^\\W\\d_{small}])[{small}]+"), {**plain, **digits}


def plain_characters(text: str) -> str:
    """A text with the letters and digits its single characters stand for. The number of words stays the same."""
    if text.isascii():
        return text
    find, plain = _single_characters()
    return find.sub(lambda found: "".join(plain[char] for char in found[0]), text)


def indexed_words(words: str) -> str:
    """The words passages_fts is given for a passage's text."""
    own, end, more = plain_characters(words).partition(PAGE_END)
    return own + end + _WORD_RUN.sub(lambda word: NEXT_PAGE + word[0], more)


# In the words that number_marks adds; nothing else has it.
NUMBER_MARK = "\ue001"
# A number with commas, and its decimals. Not the end of a list such as 2026,250,300 or 52.219,252. As in sam-history/server.py.
_GROUPED = re.compile(r"(?<![0-9])(?<![0-9][.,])([0-9]{1,3}(?:,[0-9]{3})+)(?![0-9])(?:\.[0-9]+)?")
_FEW_DIGITS = re.compile("[0-9]{1,3}")


def number_marks(words: str) -> set[str]:
    """What tells a search that a passage has a number only as part of longer ones with commas (_number_marks in sam-history/server.py), so that
    250 is not found in 250,000: with "|" for NUMBER_MARK, "|250"; and for the start and the end of a phrase, "|250|gallons" when each
    "250 gallons" is the end of one such as 1,250 gallons, and "exceed|250|" when each "exceed 250" is the start of one. Not next to another number: tables have too many."""
    own = words.partition(PAGE_END)[0]
    if "," not in own or not (own := fold(plain_characters(own))) or not (grouped := [(found.start(), found.end(1), found.end()) for found in _GROUPED.finditer(own)]):
        return set()
    cut: set[str] = set()
    whole: set[str] = set()
    before, begins_inside, at = "", False, 0  # the word before, whether it begins inside a number, and the first number that may have the next word
    for found in _WORD_RUN.finditer(own):
        word, (start, end) = found[0], found.span()
        while at < len(grouped) and grouped[at][2] <= start:
            at += 1
        first, last, stop = grouped[at] if at < len(grouped) else (end, end, end)
        inside, ends_inside = first < start < stop, first < end < last
        few = _FEW_DIGITS.fullmatch(word)
        if few:
            (cut if inside or ends_inside else whole).add(NUMBER_MARK + word)
            if before and not before.isdigit():
                (cut if ends_inside else whole).add(f"{before}{NUMBER_MARK}{word}{NUMBER_MARK}")
        elif len(before) == 3 and before.isdigit() and not word.isdigit():
            (cut if begins_inside else whole).add(f"{NUMBER_MARK}{before}{NUMBER_MARK}{word}")
        before, begins_inside = word, inside
    return cut - whole


def _with_marks(words: str) -> str:
    """All that passages_fts is given for a passage's text. A search from before the marks finds the same with them as without."""
    marks = number_marks(words)
    return f"{indexed_words(words)} {' '.join(sorted(marks))}" if marks else indexed_words(words)


_HYPHEN = "[-\u00ad\u2010-\u2015\u2212]"
_NUMBER_CODE = re.compile(r"(?<![^\W_])(?<!\d[.,])(\d{1,2})\s*\(\s*([^\W\d_])\s*\)")
_LETTER_CODE = re.compile(rf"(?<![^\W_])([^\W\d_])(?:{_HYPHEN}\s?|\s{_HYPHEN})(\d{{1,4}}[^\W\d_]?)(?![^\W_])(?!,\d{{3}})")


def short_codes(text: str) -> set[str]:
    """The codes of a letter and a number in a text, 8(a) and A-10, which the words alone do not tell from an 8 before an a (_Term in
    sam-history/server.py, `joins`)."""
    text = fold(text)
    return {f"{number}({letter})" for number, letter in _NUMBER_CODE.findall(text)} | {f"{letter}-{number}" for letter, number in _LETTER_CODE.findall(text)}


def _symbol_rows(words: str) -> set[str]:
    """What symbol_words has of a passage's text: its symbol words and short codes. The symbol words of the next page's
    first words are written as parts of something longer (PART_OF_NUMBER), so that only a search for a longer term reads the passage for them."""
    own, _, more = words.partition(PAGE_END)
    return symbol_words(own) | short_codes(own) | {word.removesuffix(PART_OF_NUMBER) + PART_OF_NUMBER for word in symbol_words(more)}


def _join_broken(text: str) -> str:
    """A text with JOINED in words broken at a line's end ("perfor-" and "mance"). Only where the text itself shows that it is one word: it
    has the whole word elsewhere, never has it with a hyphen inside a line, and has one of the halves nowhere else."""
    broken = [(one[1].lower(), one[2].lower()) for one in _BROKEN.finditer(text)]
    if not broken:
        return text
    lower = text.lower()
    words = collections.Counter(_LETTERS.findall(lower))
    left, right = collections.Counter(half for half, _ in broken), collections.Counter(half for _, half in broken)
    one_word = {(a, b) for a, b in set(broken) if a not in _OFTEN_HYPHENED and words[a + b] and (words[a] == left[a] or words[b] == right[b]) and f"{a}-{b}" not in lower}
    return _BROKEN.sub(lambda one: f"{one[1]}{JOINED}{one[2]}" if (one[1].lower(), one[2].lower()) in one_word else one[0], text) if one_word else text


def _first_words(text: str, start: int, end: int) -> str:
    """The first words of a page, whole ones."""
    if start + NEXT_CHARS < end and _WORD.match(text[start + NEXT_CHARS]):
        first = re.sub(r"[^\W_]+\Z", "", text[start:start + NEXT_CHARS])
    else:
        first = text[start:min(end, start + NEXT_CHARS)]
    last = 0
    for _, word in zip(range(NEXT_WORDS), _WORD_RUN.finditer(first)):
        last = word.end()
    return first[:last]


def _cut(text: str, start: int, end: int) -> int:
    """Where to end a passage that starts at start: at a blank line, a line's end or a space, late in it."""
    limit = start + PASSAGE_CHARS
    if limit >= end:
        return end
    for mark in ("\n\n", "\n", " "):
        at = text.rfind(mark, start + PASSAGE_CHARS * 3 // 5, limit)
        if at >= 0:
            return at + len(mark)
    return limit


def passages_of(text: str) -> Iterator[tuple[int | None, int, int, str]]:
    """(page, at, own, text) of every passage with a letter or digit in it, without the reader's notes. After what is a page's own, the text
    of its last passage has the first words of the next page, as far from it as they are."""
    text = _join_broken(without_notes(text).replace(PAGE_END, " "))
    marks = list(_PAGE.finditer(text))
    notes = _NOTES.search(text, marks[-1].end()) if marks else None
    last = notes.start() if notes else len(text)
    parts = [(None, 0, marks[0].start() if marks else len(text))]
    parts += [(int(mark[1]), mark.end(), marks[i + 1].start() if i + 1 < len(marks) else last) for i, mark in enumerate(marks)]
    if notes:
        parts.append((None, last, len(text)))
    text = _NOTES_AFTER.sub(_blank, text)
    ascii_only = text.isascii()
    counted = at = 0
    for number, (page, start, end) in enumerate(parts):
        while start < end and text[start] in _SPACE:
            start += 1
        # Of the space at its end, line ends stay; a space there stands for a note.
        words_end = start + len(text[start:end].rstrip(_SPACE))
        if " " in text[words_end:end]:
            end = words_end
        while start < end:
            stop = _cut(text, start, end)
            own = text[start:stop]
            more = ""
            if stop < end:
                more = text[stop:min(end, stop + OVERLAP_CHARS)]
                # Not half a word: it would be found as one.
                if stop + OVERLAP_CHARS < end and _WORD.match(text[stop + OVERLAP_CHARS]):
                    more = re.sub(r"[^\W_]+\Z", "", more)
            elif page is not None and number + 1 < len(parts) and parts[number + 1][0] is not None:
                _, following, its_end = parts[number + 1]
                if first := _first_words(text, following, its_end):
                    more = PAGE_END + " " * (units(text[stop:following]) - 1) + first
            if ascii_only:
                at = start
            else:
                at, counted = at + units(text[counted:start]), start
            if _WORD.search(own):
                yield page, at, units(own), own + more
            start = stop


# ---------- building ----------

def _is_current(path: Path) -> bool:
    """Whether path is a whole index of this version."""
    if not path.exists():
        return False
    try:
        with contextlib.closing(connect(path)) as db:
            return dict(db.execute("SELECT key, value FROM meta")).get("schema_version") == SCHEMA_VERSION
    except sqlite3.Error:
        return False


def _discard(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def _copy(source: Path, target: Path) -> None:
    """In pieces with a pause after each, so that the disk stays free for others."""
    with open(source, "rb") as read, open(target, "wb") as write:
        while piece := read.read(COPY_BYTES):
            write.write(piece)
            os.fsync(write.fileno())
            time.sleep(0.02)


def _create(path: Path, after: int = 0) -> None:
    """An empty index whose texts are numbered from after + 1."""
    with contextlib.closing(connect(path, write=True)) as db:
        db.execute("PRAGMA page_size = 8192")
        db.executescript(f"BEGIN;{SCHEMA}{SYMBOLS_SCHEMA}INSERT INTO meta VALUES ('schema_version', '{SCHEMA_VERSION}');"
                         f"INSERT INTO sqlite_sequence VALUES ('texts', {after});COMMIT;")


def _digest(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8")).digest()[:16]


class _Writer:
    def __init__(self, path: Path) -> None:
        self.db = connect(path, write=True)
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA synchronous = NORMAL")
        self.db.execute("PRAGMA cache_size = -262144")
        self.db.execute("INSERT INTO passages_fts (passages_fts, rank) VALUES ('hashsize', 67108864)")
        self.next_text = (self.db.execute("SELECT max(seq) FROM sqlite_sequence WHERE name = 'texts'").fetchone()[0] or 0) + 1
        self.texts_added = self.texts_removed = 0
        # Texts numbered below notes_until were indexed with the reader's notes; reindex_notes has seen those up to notes_seen.
        self.db.execute("INSERT OR IGNORE INTO meta VALUES ('notes_until', ?), ('notes_seen', '0')", (str(self.next_text),))
        # symbols_next is the first text not known to symbol_words. Texts from there on were added by code from before the table: all,
        # when it is new, or those of the runs in which such code was put back.
        self.db.executescript(f"BEGIN;{SYMBOLS_SCHEMA}COMMIT;")
        known = self.db.execute("SELECT value FROM meta WHERE key = 'symbols_next'").fetchone()
        self.db.execute("INSERT OR IGNORE INTO symbols_left SELECT id FROM texts WHERE id >= ?", (int(known[0]) if known else 0,))
        self.db.execute("DELETE FROM symbols_left WHERE text NOT IN (SELECT id FROM texts)")
        # The same for words_left and words_next, and indexed_words.
        known = self.db.execute("SELECT value FROM meta WHERE key = 'words_next'").fetchone()
        self.db.execute("INSERT OR IGNORE INTO words_left SELECT id FROM texts WHERE id >= ?", (int(known[0]) if known else 0,))
        self.db.execute("DELETE FROM words_left WHERE text NOT IN (SELECT id FROM texts)")
        # The texts from marks_from on have their number_marks. When code from before them has added some since, those start anew from here.
        known = dict(self.db.execute("SELECT key, value FROM meta WHERE key IN ('marks_from', 'marks_next')"))
        self.marks_from = int(known["marks_from"]) if known.get("marks_next") == str(self.next_text) else self.next_text
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('marks_from', ?)", (str(self.marks_from),))
        self._numbered()

    def _numbered(self) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('symbols_next', ?), ('words_next', ?), ('marks_next', ?)", (str(self.next_text),) * 3)

    def text_id(self, text: str) -> int:
        digest = _digest(text)
        row = self.db.execute("SELECT id FROM texts WHERE hash = ?", (digest,)).fetchone()
        if row:
            return row[0]
        number, self.next_text = self.next_text, self.next_text + 1
        count = 0
        for count, (page, at, own, words) in enumerate(passages_of(text), 1):
            if count > PER_TEXT:
                raise ValueError(f"a text of {len(text)} characters has too many passages")
            rowid = number * PER_TEXT + count - 1
            self.db.execute("INSERT INTO passages VALUES (?, ?, ?, ?, ?)", (rowid, page, at, own, pack(words)))
            self.db.execute("INSERT INTO passages_fts (rowid, text) VALUES (?, ?)", (rowid, _with_marks(words)))
            self._add_symbols(rowid, words)
        self.db.execute("INSERT INTO texts VALUES (?, ?, ?, ?)", (number, digest, units(text), count))
        self._numbered()
        self.texts_added += 1
        return number

    def _add_symbols(self, passage: int, words: str) -> None:
        self.db.executemany("INSERT OR IGNORE INTO symbol_words VALUES (?, ?)", [(word, passage) for word in sorted(_symbol_rows(words))])

    def add_symbols(self, number: int) -> None:
        """The symbol words of a text indexed without them."""
        for passage, words in self.db.execute("SELECT id, text FROM passages_text WHERE id >= ? AND id < ?", (number * PER_TEXT, (number + 1) * PER_TEXT)):
            self._add_symbols(passage, words)
        self.db.execute("DELETE FROM symbols_left WHERE text = ?", (number,))

    def drop_unused(self, texts: set[int]) -> None:
        for number in texts:
            if self.db.execute("SELECT 1 FROM notice_files WHERE text_id = ? LIMIT 1", (number,)).fetchone():
                continue
            self.drop(number)

    def drop(self, number: int) -> None:
        among = (number * PER_TEXT, (number + 1) * PER_TEXT)
        # The index has to be told the words it was given.
        given = ((lambda words: words) if self.db.execute("SELECT 1 FROM words_left WHERE text = ?", (number,)).fetchone()
                 else _with_marks if number >= self.marks_from else indexed_words)
        for passage, words in self.db.execute("SELECT id, text FROM passages_text WHERE id >= ? AND id < ?", among).fetchall():
            self.db.executemany("DELETE FROM symbol_words WHERE word = ? AND passage = ?",
                                [(word, passage) for word in _symbol_rows(words)])
            self.db.execute("INSERT INTO passages_fts (passages_fts, rowid, text) VALUES ('delete', ?, ?)", (passage, given(words)))
        self.db.execute("DELETE FROM symbols_left WHERE text = ?", (number,))
        self.db.execute("DELETE FROM words_left WHERE text = ?", (number,))
        self.db.execute("DELETE FROM passages WHERE id >= ? AND id < ?", among)
        self.db.execute("DELETE FROM texts WHERE id = ?", (number,))
        self.texts_removed += 1

    def has_notes(self, number: int) -> bool:
        return any(_has_notes(words) for words, in self.db.execute(
            "SELECT text FROM passages_text WHERE id >= ? AND id < ?", (number * PER_TEXT, (number + 1) * PER_TEXT)))

    def again(self, number: int, bundle: Callable[[str], list[dict]]) -> bool:
        """Indexes a text anew, under a new number: a search that began before finds the old one gone, not other words in
        its place. False when no bundle has the text now; the next update then takes it out."""
        digest, = self.db.execute("SELECT hash FROM texts WHERE id = ?", (number,)).fetchone()
        for notice, file in self.db.execute("SELECT notice_id, file FROM notice_files WHERE text_id = ?", (number,)).fetchall():
            files = bundle(notice)
            text = served_text(files[file].get("text")) if file < len(files) else ""
            if _digest(text) == digest:
                self.drop(number)
                self.db.execute("UPDATE notice_files SET text_id = ? WHERE text_id = ?", (self.text_id(text), number))
                return True
        return False

    def put(self, notice_id: str, stamp: str | None, files: list[dict]) -> None:
        """Replaces a notice (stamp None: takes it out)."""
        before = {row[0] for row in self.db.execute("SELECT DISTINCT text_id FROM notice_files WHERE notice_id = ? AND text_id IS NOT NULL", (notice_id,))}
        rows = []
        for number, file in enumerate(files):
            text, hidden = shown_text(file.get("text"))
            rows.append((notice_id, number, file.get("filename"), shown_status(file, text, hidden), units(text), self.text_id(text) if text else None))
        self.db.execute("DELETE FROM notice_files WHERE notice_id = ?", (notice_id,))
        self.db.executemany("INSERT INTO notice_files VALUES (?, ?, ?, ?, ?, ?)", rows)
        if stamp is None:
            self.db.execute("DELETE FROM notices WHERE notice_id = ?", (notice_id,))
        else:
            self.db.execute("INSERT OR REPLACE INTO notices VALUES (?, ?)", (notice_id, stamp))
        self.drop_unused(before - {row[5] for row in rows})

    def updated(self) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES ('updated_at', ?)", (datetime.now(timezone.utc).isoformat(timespec="seconds"),))

    def finish(self) -> None:
        """Leaves one file, with nothing beside it."""
        self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.db.execute("PRAGMA journal_mode = DELETE")


def _check_room(bundles: Path, size: int) -> None:
    if shutil.disk_usage(bundles.parent).free < MIN_FREE_BYTES + size:
        raise OSError(f"less than {MIN_FREE_BYTES / 1e9:.0f} GB free; the index was not updated")


def _serve(building: Path, live: Path) -> None:
    with open(building, "rb") as file:
        os.fsync(file.fileno())
    os.replace(building, live)


_KEY = re.compile(r"notices/([0-9a-f]{32})\.json\.gz")


def _served(bundles: Path) -> dict[str, tuple[str, str]]:
    """notice: (key, stamp) of every bundle served. The bodies are not read for it."""
    with contextlib.closing(sqlite3.connect(f"{bundles.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as db:
        return {match[1]: (key, f"{updated_at}:{size}") for key, updated_at, size in db.execute(
            "SELECT key, updated_at, length(body) FROM objects WHERE body IS NOT NULL") if (match := _KEY.fullmatch(key))}


def _due(path: Path, served: dict[str, tuple[str, str]]) -> tuple[list[str], list[str]]:
    """The notices to index, last changed first, and those to take out."""
    held: dict[str, str] = {}
    if path.exists():
        with contextlib.closing(connect(path)) as db:
            held = dict(db.execute("SELECT notice_id, stamp FROM notices"))
    # A stamp that is not a time ("waiting for R2") says nothing about what the bundle holds.
    changed = [notice for notice, (_key, stamp) in served.items() if held.get(notice) != stamp or not stamp.startswith("2")]
    changed.sort(key=lambda notice: served[notice][1], reverse=True)
    return changed, [notice for notice in held if notice not in served]


def _bundle(bundles: sqlite3.Connection, key: str) -> list[dict]:
    row = bundles.execute("SELECT body FROM objects WHERE key = ?", (key,)).fetchone()
    return (json.loads(gzip.decompress(row[0])).get("files") or []) if row and row[0] else []


def counts(path: Path) -> dict | None:
    """What an index holds; None when there is none to read."""
    if not path.exists():
        return None
    try:
        with contextlib.closing(connect(path)) as db:
            notices, files, with_text = db.execute(
                "SELECT (SELECT count(*) FROM notices), count(*), count(text_id) FROM notice_files").fetchone()
            updated = db.execute("SELECT value FROM meta WHERE key = 'updated_at'").fetchone()
            return {"notices": notices, "files": files, "files_with_text": with_text, "updated_at": updated and updated[0]}
    except sqlite3.Error:
        return None


def status(bundles: Path) -> dict:
    """The `index` block of status.json. total and left are notices; serving is false until the first build is whole."""
    live, building = bundles.with_name(f"{NAME}.sqlite"), bundles.with_name(f"{NAME}.building")
    serving = _is_current(live)
    held = counts(live if serving else building) or {"notices": 0, "files": 0, "files_with_text": 0, "updated_at": None}
    out = {"serving": serving, "notices_indexed": held["notices"], "files_indexed": held["files"], "files_with_text": held["files_with_text"],
           "notices_total": None, "notices_left": None, "last_updated": held["updated_at"], "mb": None}
    path = live if serving else building
    if path.exists():
        out["mb"] = round(path.stat().st_size / 1e6)
    if bundles.exists():
        served = _served(bundles)
        changed, gone = _due(path, served)
        out |= {"notices_total": len(served), "notices_left": len(changed) + len(gone)}
    return out


def remove(bundles: Path) -> None:
    live = bundles.with_name(f"{NAME}.sqlite")
    _discard(live)
    _discard(bundles.with_name(f"{NAME}.building"))
    _discard(bundles.with_name(f"{NAME}.renewing"))
    live.with_suffix(".checked").unlink(missing_ok=True)


def _index(writer: _Writer, bundles: Path, served: dict[str, tuple[str, str]], changed: list[str], gone: list[str], out_of_time: Callable[[], bool],
           pause_s: float = 0) -> tuple[int, int]:
    """Indexes the changed notices and takes out the gone ones, until out_of_time. How many are done, and how many failed."""
    done = failed = 0
    with contextlib.closing(sqlite3.connect(f"{bundles.resolve().as_uri()}?mode=ro", uri=True, timeout=30, isolation_level=None)) as source:
        writer.db.execute("BEGIN")
        for number, notice in enumerate([*gone, *changed], 1):
            if out_of_time():
                break
            writer.db.execute("SAVEPOINT notice")
            next_text = writer.next_text
            try:
                key, stamp = served.get(notice, (None, None))
                writer.put(notice, stamp, _bundle(source, key) if key else [])
                done += 1
            except (OSError, EOFError, ValueError, zlib.error, AttributeError) as error:  # the bundle, not the index
                writer.db.execute("ROLLBACK TO notice")
                writer.next_text = next_text
                failed += 1
                print(f"  [WARN] {notice} was not indexed: {type(error).__name__}: {error}", flush=True)
            writer.db.execute("RELEASE notice")
            if number % COMMIT_NOTICES == 0:
                writer.db.execute("COMMIT")
                time.sleep(pause_s)
                writer.db.execute("BEGIN")
        writer.updated()
        writer.db.execute("COMMIT")
    return done, failed


def update(bundles: Path, *, budget_s: float, stop: Callable[[], bool] = lambda: False) -> str:
    """Brings the index in step with the served bundles, for at most budget_s seconds or until stop() says so; the rest
    is for the next run. Returns the line for the journal."""
    began = time.monotonic()
    if not bundles.exists():
        return "no served bundles to index"
    live, building, checked = bundles.with_name(f"{NAME}.sqlite"), bundles.with_name(f"{NAME}.building"), bundles.with_name(f"{NAME}.checked")
    out_of_time = lambda: time.monotonic() - began > budget_s or stop()
    served = _served(bundles)
    serving = _is_current(live)
    if serving:
        changed, gone = _due(live, served)
        if not changed and not gone:
            _discard(building)
            checked.touch()
            return f"in step: {len(served)} notices"
    if out_of_time():
        return "not updated: no time left in this run"
    _check_room(bundles, live.stat().st_size if serving else 0)
    if serving:
        # One left by a run that was stopped is behind the served one, or no further.
        _discard(building)
        _copy(live, building)
    elif not _is_current(building):
        _discard(building)
        _create(building)
    changed, gone = _due(building, served)

    writer = _Writer(building)
    try:
        done, failed = _index(writer, bundles, served, changed, gone, out_of_time)
        left = len(changed) + len(gone) - done
        # Whole but for bundles that cannot be read. An update is served as far as it came: each notice in it is whole.
        ready = serving or left == failed
        if ready:
            writer.finish()
    finally:
        writer.db.close()
    if ready:
        _serve(building, live)
        checked.touch()
    return (f"{'updated' if serving else 'built' if ready else 'building'}: {done} notices ({writer.texts_added} texts in, {writer.texts_removed} out), "
            f"{failed} failed, {left} left of {len(served)}, {(live if ready else building).stat().st_size / 1e6:.0f} MB, {time.monotonic() - began:.0f} s")


# ---------- texts indexed with the reader's notes ----------

# Until the end of 2026 the reader's notes were indexed as if the files said them. An update does not index a text again that
# has not changed, so these are done once by hand.
REINDEX_BUDGET_SECONDS = 900  # then what is done is served
REINDEX_PIECE = 20            # texts done between two pauses
REINDEX_PAUSE_SECONDS = 0.25
SMALL_CORES = range(12, 20)   # AllowedCPUs in sam-attachments-sync.service
LOADS = ("*-sync.service", "*-sync@*.service", "sam-notices-copy.service", "sam-copy-match.service", "sam-history-recovery.service",
         "grants-gov-attachments-*.service", "usaspending-copy-*.service", "usaspending-ref-*.service")


def notes_left(path: Path) -> list[int]:
    """The texts still to be looked at, in order."""
    with contextlib.closing(connect(path)) as db:
        meta = dict(db.execute("SELECT key, value FROM meta"))
        return [number for number, in db.execute("SELECT id FROM texts WHERE id > ? AND id < ? ORDER BY id",
                                                 (int(meta.get("notes_seen", 0)), int(meta.get("notes_until", 1 << 47))))]


def reindex_notes(bundles: Path, *, budget_s: float, stop: Callable[[], bool] = lambda: False) -> tuple[str, int]:
    """Indexes again, without the reader's notes, the texts that were indexed with them; every other text is only looked at.
    As in update, the served index is replaced when the time is up or stop() says so, and the next call goes on from there.
    Not while the job runs. Returns a line for the journal and how many texts are left to look at."""
    began = time.monotonic()
    live, building = bundles.with_name(f"{NAME}.sqlite"), bundles.with_name(f"{NAME}.building")
    if not bundles.exists() or not _is_current(live):
        raise OSError("there is no served index")
    waiting = notes_left(live)
    if not waiting:
        return "no text is left to look at", 0
    _check_room(bundles, live.stat().st_size)
    _discard(building)
    _copy(live, building)
    writer = _Writer(building)
    seen = again = gone = 0
    try:
        with contextlib.closing(sqlite3.connect(f"{bundles.resolve().as_uri()}?mode=ro", uri=True, timeout=30, isolation_level=None)) as source:
            @functools.lru_cache(maxsize=4)  # a notice's texts come one after another
            def bundle(notice: str) -> list[dict]:
                try:
                    return _bundle(source, f"notices/{notice}.json.gz")
                except (OSError, EOFError, ValueError, zlib.error):  # one that cannot be read
                    return []

            while seen < len(waiting) and time.monotonic() - began < budget_s and not stop():
                writer.db.execute("BEGIN")
                piece = waiting[seen:seen + REINDEX_PIECE]
                busy = False
                for number in piece:
                    if writer.has_notes(number):
                        busy = True
                        if writer.again(number, bundle):
                            again += 1
                        else:
                            gone += 1
                writer.db.execute("INSERT OR REPLACE INTO meta VALUES ('notes_seen', ?)", (str(piece[-1]),))
                writer.db.execute("COMMIT")
                seen += len(piece)
                if busy:
                    time.sleep(REINDEX_PAUSE_SECONDS)
        writer.updated()
        writer.finish()
    finally:
        writer.db.close()
    _serve(building, live)
    left = len(waiting) - seen
    return (f"{seen} texts looked at, {again} indexed again without the reader's notes, {gone} left for the next update, "
            f"{left} left to look at, {time.monotonic() - began:.0f} s"), left


# ---------- symbol words of texts indexed before there was a table for them ----------

FILL_PIECE = 200  # texts done between two pauses; nothing but the new table is written


def symbols_left(path: Path) -> list[int]:
    """The texts whose symbol words are still to be added, in order."""
    with contextlib.closing(connect(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'symbols_left'").fetchone():
            return [number for number, in db.execute("SELECT id FROM texts ORDER BY id")]
        known = int(dict(db.execute("SELECT key, value FROM meta")).get("symbols_next", 0))
        return [number for number, in db.execute("SELECT id FROM texts WHERE id >= ? OR id IN (SELECT text FROM symbols_left) ORDER BY id", (known,))]


def fill_symbols(bundles: Path, *, budget_s: float, stop: Callable[[], bool] = lambda: False) -> tuple[str, int]:
    """Adds the symbol words of the texts that were indexed without them. Nothing else in the index changes. As reindex_notes otherwise:
    the served index is replaced when the time is up or stop() says so, and the next call goes on from there. Not while the job runs."""
    began = time.monotonic()
    live, building = bundles.with_name(f"{NAME}.sqlite"), bundles.with_name(f"{NAME}.building")
    if not _is_current(live):
        raise OSError("there is no served index")
    waiting = symbols_left(live)
    if symbols_filled(live):
        return "no text is left to fill", 0
    _check_room(bundles, live.stat().st_size)
    _discard(building)
    _copy(live, building)
    writer = _Writer(building)
    done = 0
    try:
        while done < len(waiting) and time.monotonic() - began < budget_s and not stop():
            writer.db.execute("BEGIN")
            piece = waiting[done:done + FILL_PIECE]
            for number in piece:
                writer.add_symbols(number)
            writer.db.execute("COMMIT")
            done += len(piece)
            time.sleep(REINDEX_PAUSE_SECONDS)
        # Of texts that code from before the table removed.
        writer.db.execute("DELETE FROM symbol_words WHERE passage >> 16 NOT IN (SELECT id FROM texts)")
        rows, = writer.db.execute("SELECT count(*) FROM symbol_words").fetchone()
        writer.finish()
    finally:
        writer.db.close()
    _serve(building, live)
    left = len(waiting) - done
    return f"symbol words of {done} texts added, {rows} in all, {left} texts left, {live.stat().st_size / 1e6:.0f} MB, {time.monotonic() - began:.0f} s", left


def symbols_filled(path: Path) -> bool:
    """Whether searches use the table: _symbols_filled in sam-history/server.py."""
    with contextlib.closing(connect(path)) as db:
        known = dict(db.execute("SELECT key, value FROM meta")).get("symbols_next")
        last = db.execute("SELECT max(seq) FROM sqlite_sequence WHERE name = 'texts'").fetchone()[0] or 0
        return known is not None and int(known) > last and not db.execute("SELECT 1 FROM symbols_left LIMIT 1").fetchone()


# ---------- the whole index anew ----------

RENEW_GAP = 1_000_000  # between the numbers of the served index's texts and the new one's: a search that began before finds its texts gone


def words_left(path: Path) -> int:
    """How many texts were indexed by code from before indexed_words or number_marks."""
    with contextlib.closing(connect(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'words_left'").fetchone():
            return db.execute("SELECT count(*) FROM texts").fetchone()[0]
        meta = dict(db.execute("SELECT key, value FROM meta"))
        first, known = int(meta.get("marks_from", 0)), min(int(meta.get(key, 0)) for key in ("words_next", "marks_next"))
        return db.execute("SELECT count(*) FROM texts WHERE id < ? OR id >= ? OR id IN (SELECT text FROM words_left)", (first, known)).fetchone()[0]


def renew(bundles: Path, *, budget_s: float, stop: Callable[[], bool] = lambda: False) -> tuple[str, int]:
    """Builds an index anew beside the served one, which stays as it is, and is kept in step by the job, until every notice is in the new one;
    that then takes its place. When the time is up or stop() says so, the next call goes on from there. Not while the job runs. Returns a line
    for the journal and how many notices are left."""
    began = time.monotonic()
    live, renewing = bundles.with_name(f"{NAME}.sqlite"), bundles.with_name(f"{NAME}.renewing")
    if not bundles.exists() or not _is_current(live):
        raise OSError("there is no served index")
    if not words_left(live):
        _discard(renewing)
        return "every text is indexed as it should be", 0
    if not _is_current(renewing):
        _check_room(bundles, live.stat().st_size)
        _discard(renewing)
        with contextlib.closing(connect(live)) as db:
            last = db.execute("SELECT max(seq) FROM sqlite_sequence WHERE name = 'texts'").fetchone()[0] or 0
        _create(renewing, last + RENEW_GAP)
    else:
        _check_room(bundles, 0)
    served = _served(bundles)
    changed, gone = _due(renewing, served)
    writer = _Writer(renewing)
    try:
        done, failed = _index(writer, bundles, served, changed, gone, lambda: time.monotonic() - began > budget_s or stop(), REINDEX_PAUSE_SECONDS)
        left = len(changed) + len(gone) - done
        ready = left == failed  # as for a first build
        if ready:
            writer.finish()
    finally:
        writer.db.close()
    if ready:
        _serve(renewing, live)
        bundles.with_name(f"{NAME}.checked").touch()
    return (f"{done} notices indexed anew, {failed} failed, {left} left of {len(served)}, {(live if ready else renewing).stat().st_size / 1e6:.0f} MB, "
            f"{'the new index is served' if ready else 'the old index is still served'}, {time.monotonic() - began:.0f} s"), 0 if ready else left


def _loads_running() -> list[str]:
    listed = subprocess.run(["systemctl", "list-units", "--no-legend", "--plain", "--no-pager", "--state=active,activating,deactivating,reloading", *LOADS],
                            capture_output=True, text=True, timeout=20, check=True)
    return [line.split()[0] for line in listed.stdout.splitlines() if line.strip()]


def _by_hand(work: Callable[..., tuple[str, int]], bundles: Path, lock_path: Path) -> int:
    """All of reindex_notes, fill_symbols or renew, in rounds of REINDEX_BUDGET_SECONDS. Refuses to begin while a load runs; one that begins meanwhile is waited for."""
    if hasattr(os, "sched_setaffinity"):
        os.sched_setaffinity(0, SMALL_CORES)
    os.nice(10)
    stopped: list[int] = []
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda number, _frame: stopped.append(number))
    looked = 0.0
    running = _loads_running()
    if running:
        print(f"not started: {', '.join(running)} running", flush=True)
        return 3

    def stop() -> bool:
        nonlocal looked, running
        if time.monotonic() - looked > 5:
            looked, running = time.monotonic(), _loads_running()
        return bool(stopped or running)

    while True:
        with open(lock_path, "a") as lock:  # the job's own (LOCK_PATH in sam-attachments/sync.py): a run that finds it held does nothing
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("not started: the attachments job is running", flush=True)
                return 3
            line, left = work(bundles, budget_s=REINDEX_BUDGET_SECONDS, stop=stop)
        print(line, flush=True)
        if stopped or not left:
            return 0 if not left else 3
        while stop() and not stopped:
            time.sleep(5)
        if stopped:
            return 3


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The search index over SAM.gov attachments: what texts indexed by older code still need.")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--check", action="store_true", help="say how many texts are still to be looked at; writes nothing. Exit 0: none, 3: some")
    what.add_argument("--reindex-notes", action="store_true", help="index those with notes again. Can be stopped and started again. Exit 0: all done, 3: not started or not finished")
    what.add_argument("--check-symbols", action="store_true", help="say how many texts' symbol words are still to be added; writes nothing. Exit 0: none, 3: some")
    what.add_argument("--fill-symbols", action="store_true", help="add them. Can be stopped and started again. Exit 0: all done, 3: not started or not finished")
    what.add_argument("--check-words", action="store_true", help="say how many texts were indexed by older code; writes nothing. Exit 0: none, 3: some")
    what.add_argument("--renew", action="store_true", help="build the whole index anew, for them and for the two above. Can be stopped and started again. Exit 0: done, 3: not started or not finished")
    parser.add_argument("bundles", type=Path, help="the served bundles, with the index beside them (SERVING_DB in sam-attachments/sync.py)")
    parser.add_argument("lock", type=Path, nargs="?", help="the attachments job's sync.lock; --reindex-notes, --fill-symbols and --renew need it")
    asked = parser.parse_args(args)
    live = asked.bundles.with_name(f"{NAME}.sqlite")
    if not asked.bundles.is_file() or not live.is_file():
        parser.error(f"no served index beside {asked.bundles}")
    if asked.check:
        left = len(notes_left(live))
        print(f"{left} texts left to look at")
        return 3 if left else 0
    if asked.check_symbols:
        filled = symbols_filled(live)
        print(f"{len(symbols_left(live))} texts left to fill; searches {'use' if filled else 'do not use'} the table")
        return 0 if filled else 3
    if asked.check_words:
        left = words_left(live)
        print(f"{left} texts indexed by older code")
        return 3 if left else 0
    name, work = ("--renew", renew) if asked.renew else ("--fill-symbols", fill_symbols) if asked.fill_symbols else ("--reindex-notes", reindex_notes)
    if asked.lock is None or not asked.lock.is_file():
        parser.error(f"{name} needs the job's sync.lock")
    return _by_hand(work, asked.bundles, asked.lock)


if __name__ == "__main__":
    sys.exit(main())
