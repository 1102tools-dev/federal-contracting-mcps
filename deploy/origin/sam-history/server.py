"""Hardened read-only SQLite HTTP query server for SAM.gov notices: the 6-year archive (/query), the
active notices (/notices/query), attachment text (/attachments/<key>) and the search index over that text
(/notices/query with the header X-Database: attachments-index; built by sam_attachments_index.py).

sam-history-sync loads the notices and the archive from the same SAM.gov file; sam-attachments-sync saves
the attachment text. A copy not confirmed within COPY_MAX_AGE_SECONDS (its jobs have been failing, or this
server was off) answers 503, and the Worker then asks Cloudflare.
"""
from __future__ import annotations

import asyncio
import bisect
import collections
import concurrent.futures
import contextlib
import ctypes
import errno
import functools
import hashlib
import itertools
import json
import mmap
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import zlib
from typing import Any, Iterator

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

DB_PATH = os.environ.get("SAM_HISTORY_DB", "/data/sam-history.sqlite")
NOTICES_DB_PATH = os.environ.get("SAM_NOTICES_DB", os.path.join(os.path.dirname(DB_PATH), "sam-notices.sqlite"))
ATTACHMENTS_DB_PATH = os.environ.get("SAM_ATTACHMENTS_DB", os.path.join(os.path.dirname(DB_PATH), "sam-attachments.sqlite"))
INDEX_DB_PATH = os.environ.get("SAM_ATTACHMENTS_INDEX_DB", os.path.join(os.path.dirname(DB_PATH), "sam-attachments-index.sqlite"))
COPY_MAX_AGE_SECONDS = float(os.environ.get("SAM_COPY_MAX_AGE_SECONDS", str(36 * 3600)))
RELEASE_SHA = os.environ.get("RELEASE_SHA", "development")
QUERY_TIMEOUT_SECONDS = float(os.environ.get("SAM_HISTORY_TIMEOUT_SECONDS", "10.0"))
MAX_CONCURRENT = int(os.environ.get("SAM_HISTORY_MAX_CONCURRENT", "8"))
FAST_MAX_CONCURRENT = int(os.environ.get("SAM_HISTORY_FAST_MAX_CONCURRENT", "8"))
# Attachment searches run one at a time, beside the slots of the archive and the notices: with one, notice searches keep
# their speed however many are asked for (measured: 95 in 100 within 2.4 ms, 2.1 without any; with four, 4.6).
INDEX_MAX_CONCURRENT = int(os.environ.get("SAM_INDEX_MAX_CONCURRENT", "1"))
INDEX_TIMEOUT_SECONDS = float(os.environ.get("SAM_INDEX_TIMEOUT_SECONDS", "4.0"))
MAX_BATCH_STMTS = 16
MAX_PARAMS = 500
MAX_ROWS_PER_STMT = 50_000
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_REQUEST_BYTES = 128 * 1024
CACHE_SIZE_KIB = -16384  # 16 MiB per worker thread; OS page cache holds the hot B-tree
MMAP_SIZE_BYTES = int(os.environ.get("SAM_HISTORY_MMAP_BYTES", str(4 * 1024 * 1024 * 1024)))  # 4 GiB zero-copy reads

# Sized by bytes: the 2,048-entry cap filled (2,048 of 2,048, 43% hits, December 2026) while most answers are a few
# KB. Each entry is charged its request key, its answer and ANSWER_CACHE_ENTRY_OVERHEAD for the bookkeeping; the
# entry cap only guards against a flood of tiny answers. 1 GiB for each of the two caches sits well inside the container's memory limit.
ANSWER_CACHE_ENTRIES = int(os.environ.get("SAM_HISTORY_ANSWER_CACHE_ENTRIES", "500000"))
ANSWER_CACHE_BYTES = int(os.environ.get("SAM_HISTORY_ANSWER_CACHE_BYTES", str(1024 * 1024 * 1024)))
ANSWER_CACHE_MAX_ENTRY_BYTES = 4 * 1024 * 1024
ANSWER_CACHE_ENTRY_OVERHEAD = 256
WARM_SECONDS = float(os.environ.get("SAM_HISTORY_WARM_SECONDS", "300"))
# B-trees every archived keyword search reads end to end; small enough to keep resident.
WARM_OBJECTS = tuple(
    n.strip() for n in os.environ.get(
        "SAM_HISTORY_WARM_OBJECTS",
        "archived_opportunities_fts_idx,archived_opportunities_fts_docsize,arch_rid_facets",
    ).split(",") if n.strip()
)

PIN_SECONDS = float(os.environ.get("SAM_HISTORY_PIN_SECONDS", "300"))
PIN_MAX_BYTES = int(os.environ.get("SAM_HISTORY_PIN_MAX_BYTES", str(1024 * 1024 * 1024)))
# Pinned in this order, so the small B-trees are always inside the cap.
PIN_OBJECTS = tuple(
    n.strip() for n in os.environ.get("SAM_HISTORY_PIN_OBJECTS", ",".join(WARM_OBJECTS)).split(",") if n.strip()
)
PIN_CHECK_SECONDS = 30.0  # how often the pinner looks for a committed sync

ALLOWED_TABLES = frozenset({
    "archived_opportunities",
    "archived_opportunities_fts",
    "archived_opportunities_fts_data",
    "archived_opportunities_fts_idx",
    "archived_opportunities_fts_docsize",
    "archived_opportunities_fts_config",
    "archived_opportunities_fts_content",
    "opportunity_changes",
    "opportunity_changes_fts",
    "opportunity_changes_fts_data",
    "opportunity_changes_fts_idx",
    "opportunity_changes_fts_docsize",
    "opportunity_changes_fts_config",
    "opportunity_changes_fts_content",
    "history_status",
})

NOTICES_ALLOWED_TABLES = frozenset({
    "opportunities",
    "opportunities_fts",
    "opportunities_fts_data",
    "opportunities_fts_idx",
    "opportunities_fts_docsize",
    "opportunities_fts_config",
    "opportunities_fts_content",
    "load_status",
})

# The index, and the notices beside it, whose columns the filters are about.
INDEX_ALLOWED_TABLES = NOTICES_ALLOWED_TABLES | {
    "archived_opportunities",
    "archived_opportunities_fts",
    "archived_opportunities_fts_data",
    "archived_opportunities_fts_idx",
    "archived_opportunities_fts_docsize",
    "archived_opportunities_fts_config",
    "texts",
    "passages",
    "passages_text",
    "passages_fts",
    "passages_fts_data",
    "passages_fts_idx",
    "passages_fts_docsize",
    "passages_fts_config",
    "symbol_words",
    "notice_files",
    "notices",
    "meta",
    "json_each",
}

BLOCKED_FUNCTIONS = frozenset({
    "load_extension",
    "fts3_tokenizer",
    "sqlite_compileoption_used",
    "sqlite_compileoption_get",
})

_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_CONCURRENT, thread_name_prefix="sqlite")
_FAST_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=FAST_MAX_CONCURRENT, thread_name_prefix="sqlite-fast")
_INDEX_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=INDEX_MAX_CONCURRENT, thread_name_prefix="sqlite-index")
_HEALTH_EXECUTOR = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="health")
_SEMAPHORE = asyncio.Semaphore(MAX_CONCURRENT)
_FAST_SEMAPHORE = asyncio.Semaphore(FAST_MAX_CONCURRENT)
_INDEX_SEMAPHORE = asyncio.Semaphore(INDEX_MAX_CONCURRENT)
_TLS = threading.local()

_HEAVY_SQL_RE = re.compile(
    r"\b(?:match|group\s+by|like|glob)\b"
    r"|archived_opportunities_fts|opportunity_changes_fts"
    r"|\bindexed\s+by\s+(?:arch_facets|arch_rid_facets|arch_dept_posted|arch_deadline_posted"
    r"|arch_type_posted|arch_naics_posted|arch_set_aside_posted|arch_state_posted"
    r"|arch_subtier_posted|arch_pop_state_posted|arch_psc_posted|arch_posted_facets"
    r"|chg_detected|chg_dept_detected|chg_subtier_detected|chg_fts_cover)\b",
    re.IGNORECASE,
)
_FAST_SQL_RE = re.compile(
    r"\b(?:notice_id\s*=\s*\?|solicitation_number\s*=\s*\?|from\s+(?:history|load)_status\b"
    r"|indexed\s+by\s+arch_latest_posted\b.*\blimit\s+1\b)",
    re.IGNORECASE | re.DOTALL,
)


def _is_fast_query(stmts: list[tuple[str, list[Any]]]) -> bool:
    """True when every statement in the request is a fast point-lookup or metadata query.

    Routes get_opportunity / /api/explorer/notice / /warm / history_status onto a
    dedicated concurrency lane so heavy FTS5 / LIKE / GROUP BY scans cannot starve them.
    """
    if not stmts:
        return False
    for sql, _params in stmts:
        if _HEAVY_SQL_RE.search(sql):
            return False
        if not _FAST_SQL_RE.search(sql):
            return False
    return True


class ClientQueryError(Exception):
    """Invalid, disallowed, or oversized client query (maps to HTTP 400)."""


class QueryTimeoutError(Exception):
    """Query exceeded QUERY_TIMEOUT_SECONDS (maps to HTTP 504)."""


def _authorizer(allowed: frozenset[str]) -> Any:
    """Lets a connection read these tables and nothing else."""
    def authorizer(action: int, arg1: str | None, arg2: str | None, _db: str | None, _trigger: str | None) -> int:
        if action == sqlite3.SQLITE_TRANSACTION:
            return sqlite3.SQLITE_OK if getattr(_TLS, "allow_tx", False) else sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_PRAGMA:
            # SQLite FTS5 internally checks read-only PRAGMA data_version when opening a cursor.
            return sqlite3.SQLITE_OK if (arg1 == "data_version" and arg2 is None) else sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            if arg1 in allowed:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION:
            if arg2 and arg2.lower() in BLOCKED_FUNCTIONS:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorizer


def _get_connection(notices: bool = False) -> sqlite3.Connection:
    """This thread's connection to the archive, or to the active notices copy."""
    path = NOTICES_DB_PATH if notices else DB_PATH
    allowed = NOTICES_ALLOWED_TABLES if notices else ALLOWED_TABLES
    conn_slot, inode_slot = ("notices_conn", "notices_inode") if notices else ("conn", "inode")
    cur_inode = os.stat(path).st_ino
    conn: sqlite3.Connection | None = getattr(_TLS, conn_slot, None)
    cached_inode: int | None = getattr(_TLS, inode_slot, None)
    if conn is not None:
        if cached_inode == cur_inode:
            return conn
        try:
            conn.close()
        except sqlite3.Error:
            pass
        setattr(_TLS, conn_slot, None)
        setattr(_TLS, inode_slot, None)
    uri = f"file:{path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, isolation_level=None, check_same_thread=True)
    conn.execute("PRAGMA query_only = ON")
    conn.execute("PRAGMA trusted_schema = OFF")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute(f"PRAGMA cache_size = {CACHE_SIZE_KIB}")
    if MMAP_SIZE_BYTES > 0:
        conn.execute(f"PRAGMA mmap_size = {MMAP_SIZE_BYTES}")

    conn.set_authorizer(_authorizer(allowed))
    setattr(_TLS, conn_slot, conn)
    setattr(_TLS, inode_slot, cur_inode)
    _TLS.allow_tx = False
    return conn


MATCH_OPEN, MATCH_CLOSE = "[1102tools:<]", "[1102tools:>]"  # MARKS in deploy/sam-gov/src/attachment-search.ts


PAGE_END, NEXT_PAGE, JOINED = "\x1d", "\ue000", "\u0331\u0330"  # as in sam_attachments_index.py


def _as_written(rows: list[dict[str, Any]], *, own: bool) -> None:
    """Puts back the hyphen and line end that JOINED stands for in the index's texts. With own, texts and snippets end where their page does:
    not when a phrase was looked for that may end on the next page."""
    for row in rows:
        for name, value in row.items():
            if isinstance(value, str):
                if own and PAGE_END in value:
                    value = row[name] = value.partition(PAGE_END)[0]
                if not value.isascii() and JOINED in value:
                    row[name] = value.replace(JOINED, "-\n")


def _unpack(packed: bytes) -> str:
    """A passage's text (pack in sam_attachments_index.py)."""
    return zlib.decompress(packed).decode("utf-8")


def _match_spans(marked: str, own: int) -> str:
    """Where a passage's matches are, as JSON [from, to, from, to, ...], from its text with highlight()'s marks. Counted as
    JavaScript counts. A match that starts at or after own belongs to the next passage."""
    head, *rest = marked.split(MATCH_OPEN)
    units = len if marked.isascii() else (lambda text: len(text.encode("utf-16-le")) // 2)
    at, spans = units(head), []
    for piece in rest:
        match, _, after = piece.partition(MATCH_CLOSE)
        if at >= own:
            break
        end = at + units(match)
        spans += (at, end)
        at = end + units(after)
    return json.dumps(spans, separators=(",", ":"))


_LETTERS = re.compile(r"[^\W\d_]+")
# A box that is not ticked, then at most a number and four words up to the match: "[ ] (2) Women-owned small business".
_UNTICKED = re.compile(r"(?:[\u2610\u25a1\u25fb\uf06f]|\[\s*\]|\(\s+\)|(?<!_)_{2,}+)[\s(]*(?:\(?\d+\)?[\s,.]*)?(?:[\w.,()/-]+\s+){0,4}\Z")
# How far back a box is looked for. Forms have lines of thousands of underscores and dots.
UNTICKED_CHARS = 200
# Inside a file path, a web address or an email address: C:\Drawings\..., agency.example.com, help@example.com.
_ADDRESS_BEFORE, _ADDRESS_AFTER = re.compile(r"(?:[\\@_]|\w\.)\Z"), re.compile(r"[\\@_]|\.\w")
WORDS_EACH_SIDE, WORDS_ONE_SIDE = 4, 8


def _wording(marked: str) -> str:
    """What tells whether two passages say the same around their first match, from a snippet() with MATCH_OPEN and MATCH_CLOSE.
    First "x" when the match is an option of a form whose box is not ticked, or part of a path or an address, else a space.
    Then one to three keys of 12 characters: of the 4 words on each side, the 8 before and the 8 after (left out where there
    are fewer). Words are letters only, without case, so numbers, dates and punctuation make no difference."""
    before, _, rest = marked.partition(MATCH_OPEN)
    after = rest.partition(MATCH_CLOSE)[2].replace(MATCH_OPEN, "").replace(MATCH_CLOSE, "")
    after = after.partition(PAGE_END)[0]  # not into the next page
    aside = _UNTICKED.search(before[-UNTICKED_CHARS:]) or _ADDRESS_BEFORE.search(before[-2:]) or _ADDRESS_AFTER.match(after)
    left, right = _LETTERS.findall(before.lower()), _LETTERS.findall(after.lower())
    runs = [["b", *left[-WORDS_EACH_SIDE:], "#", *right[:WORDS_EACH_SIDE]]]
    if len(left) >= WORDS_ONE_SIDE:
        runs.append(["l", *left[-WORDS_ONE_SIDE:]])
    if len(right) >= WORDS_ONE_SIDE:
        runs.append(["r", *right[:WORDS_ONE_SIDE]])
    keys = "".join(hashlib.blake2b(" ".join(run).encode("utf-8", "replace"), digest_size=6).hexdigest() for run in runs)
    return ("x" if aside else " ") + keys


# ---------- symbols ----------

# The index has words only: to it C++, C# and (c) are all "c". A search for a word with a symbol finds the passages with the bare
# word there, and these functions read which of them have it as typed. Each takes a list of terms (`how` in
# deploy/sam-gov/src/attachment-search.ts): their words, each with its other spellings, and what is between, before and after them,
# where a space stands for anything that is no letter or digit.
# Two more keys: `joins`, in place of the gaps, has "(", ")" and "-" where a short code has to have them (8(a), A-10), and with `number` a
# number is a whole one, as it is with a symbol: 675,008.12 is not in 2,675,008.12. With `group`, on a number without commas, a match is
# none where it is only part of a number with commas (_GROUPED): 250 is not in 250,000 or 1,250. The index finds such a word by itself, so these
# terms are also found where the index has a text's words otherwise than written (_any_form).
_WORD_CHAR, _OTHER_CHAR = r"[^\W_]", r"[\W_]"
_HYPHEN = "[-\u00ad\u2010-\u2015\u2212]"
_LIGATURE = re.compile("ff[il]?|f[il]")
_LIGATURES = {"ff": "(?:ff|\ufb00)", "fi": "(?:fi|\ufb01)", "fl": "(?:fl|\ufb02)", "ffi": "(?:ffi|\ufb03|\ufb00i|f\ufb01)", "ffl": "(?:ffl|\ufb04|\ufb00l|f\ufb02)"}
_ACCENTED = re.compile("[\u00aa\u00ba\u00c0-\u02af\u0386-\u04ff\u1e00-\u1fff]")
_ACCENTED_BYTES = [b"\xc2\xaa", b"\xc2\xba", *(bytes([lead]) for lead in (*range(0xC3, 0xCB), *range(0xCE, 0xD4), 0xE1))]  # how they begin in UTF-8


@functools.lru_cache(maxsize=None)
def _plain(letter: str) -> str:
    plain = unicodedata.normalize("NFD", letter)[0].lower()
    return plain if len(plain) == 1 else letter


def _fold(text: str) -> str:
    if text.isascii():
        return text.lower()
    return _ACCENTED.sub(lambda found: _plain(found[0]), text).lower()


def _between(gap: str) -> str:
    out = ""
    for run in re.finditer(r"(.)\1*", gap):
        mark, many = run[1], len(run[0])
        if mark == " ":
            out += f"{_OTHER_CHAR}*"
        elif mark == "&":
            out += rf"\s*&{{{many}}}\s*"
        elif mark == ".":  # .NET, and not example.net or ASP.NET
            out += r"(?<![^\W_])(?<!\.)\."
        elif mark == "(":  # 8(a) and 8 (a)
            out += r"\s*\(\s*"
        elif mark == ")":
            out += r"\s*\)"
        elif mark == "-":  # A-10, also at a line's end and with the other hyphens and dashes
            out += rf"(?:{_HYPHEN}\s?|\s{_HYPHEN})"
        else:  # C+ is not in C++
            one = re.escape(mark)
            out += f"(?<!{one}){one}{{{many}}}(?!{one})"
    return out


SYMBOL_WORD_CHARS, SYMBOL_RUN, PART_OF_NUMBER = 40, 8, " "  # as in sam_attachments_index.py


def _spelled(word: str) -> str:
    """A pattern for a word, also with \ufb01 and the like in it."""
    return _LIGATURE.sub(lambda found: _LIGATURES[found[0]], re.escape(word))


@functools.lru_cache(maxsize=None)
def _single_forms() -> dict[str, str]:
    """For a letter or digit, the single characters that stand for it, as \u00b2 does for 2."""
    forms: dict[str, str] = {}
    for char, plain in _single_characters()[1].items():
        if len(plain) == 1 and len(char.lower()) == 1:
            forms[plain.lower()] = forms.get(plain.lower(), "") + char.lower()
    return forms


def _any_form(word: str) -> str:
    """A pattern for a word in every form that indexed_words (sam_attachments_index.py) reads as it."""
    out, at, forms = [], 0, _single_forms()
    while at < len(word):
        joined = _LIGATURE.match(word, at)
        out.append(_LIGATURES[joined[0]] if joined else f"[{re.escape(word[at] + forms.get(word[at], ''))}]")
        at += len(joined[0]) if joined else 1
    return f"(?:{JOINED})?".join(out)


# A number with commas, and its decimals. Not the end of a list such as 2026,250,300 or 52.219,252.
_GROUPED = re.compile(r"(?<![0-9])(?<![0-9][.,])([0-9]{1,3}(?:,[0-9]{3})+)(?![0-9])(?:\.[0-9]+)?")


_COMMA_NUMBER = frozenset("0123456789,.")


def _part_of_number(text: str, start: int, end: int) -> bool:
    """Whether a match begins or ends inside a number with commas."""
    if not (start and text[start - 1] in ",.") and text[end:end + 1] != ",":
        return False
    lo, hi = start, end
    while lo and text[lo - 1] in _COMMA_NUMBER:
        lo -= 1
    while hi < len(text) and text[hi] in _COMMA_NUMBER:
        hi += 1
    return any(found.start() < start < found.end() or found.start() < end < found.end(1) for found in _GROUPED.finditer(text, lo, hi))


def _signs(run: str) -> str:
    return run[:1] if run[:1] == "&" else run[:SYMBOL_RUN]


class _Term:
    def __init__(self, how: dict[str, Any]) -> None:
        words, gaps = [[_fold(word) for word in forms] for forms in how["words"]], how.get("joins") or how["gaps"]
        first, last = gaps[0], gaps[-1]
        joins, self.group = bool(how.get("joins")), bool(how.get("group"))
        spelled = _any_form if self.group else _spelled
        symbols = any(gap.strip() for gap in gaps) or bool(how.get("number"))
        # With a symbol, a number is a whole one: 50% is not in 0.50%, nor $5,000 in $5,000,000.
        find = _between(first) if first else f"(?<!{_WORD_CHAR})" + (r"(?<!\d[.,])" if symbols and words[0][0][0].isdigit() else "")
        for place, forms in enumerate(words):
            find += f"(?:{'|'.join(spelled(form) for form in sorted(forms, key=len, reverse=True))})"
            if place + 1 < len(words):
                find += _between(gaps[place + 1]) if gaps[place + 1].strip() else f"{_OTHER_CHAR}+"
        if last:
            find += _between(last)
        else:
            find += f"{_WORD_CHAR}*" if how.get("star") else f"(?!{_WORD_CHAR})" + (r"(?!,\d{3})" if symbols and words[-1][0][-1].isdigit() else "")
        self.find = re.compile(find)
        # What a text with the term has for certain, to pass over most texts at little cost: its longest run of symbols, and a word
        # with the symbols that touch it.
        self.mark = b"" if joins else max((run[0] for gap in gaps for run in re.finditer(r"([^ ])\1*", gap)), key=len, default="").encode()
        touching = lambda gap: "" if joins or "&" in gap else gap
        self.number = None
        if self.group and len(words) == 1 and re.fullmatch("[0-9]+", words[0][0]):
            # The number first: Python looks for plain text much faster than for what is before it.
            self.number = re.compile(rb"%b(?![0-9A-Za-z])(?<![0-9A-Za-z]%b)" % ((words[0][0].encode(),) * 2))
        written = [len(forms) == 1 and not (_LIGATURE.search(forms[0]) or self.group and not forms[0].isdigit()) for forms in words]  # in one way only
        whole = [touching(gaps[i].rpartition(" ")[2]) + forms[0] + touching(gaps[i + 1].partition(" ")[0]) for i, forms in enumerate(words) if written[i]]
        self.piece = max(whole, key=lambda piece: (any(not char.isalnum() for char in piece), len(piece)), default="")

        # Where a match can begin is found much faster by plain text than by `find`: at what a term begins with, or, for R&D, before a sign.
        self.begins = whole[0] if written[0] and "&" not in first else ""
        self.sign = gaps[1][0] if written[0] and gaps[1].startswith("&") and "&" not in first else ""
        # Such a code is in the table as a whole.
        code = words[0][0] + ("(" + words[1][0] + ")" if "(" in gaps[1] else "-" + words[1][0]) if joins else ""
        self.joins, self.key = joins, (code, code, True) if joins else self._key(words, gaps, bool(how.get("star")))

    @staticmethod
    def _key(words: list[list[str]], gaps: list[str], star: bool) -> tuple[str, str, bool] | None:
        """From which word to which the index's table symbol_words has the passages that can have the term (symbol_words in
        sam_attachments_index.py), and whether all of those have it. Null when no symbol touches a word in a way the table knows."""
        keys = []
        for place, forms in enumerate(words):
            before, after = gaps[place], gaps[place + 1]
            before, after = before[len(before.rstrip(before[-1:])):], after[:len(after) - len(after.lstrip(after[:1]))]
            open_end = star and place + 1 == len(words)
            if len(forms) == 1:
                word = forms[0][:SYMBOL_WORD_CHARS]
                for signs, key in ((before, _signs(before) + word), (after, word + _signs(after))):
                    if signs.strip() and not (signs is after and ("." in after or open_end)):
                        whole = len(words) == 1 and not star and "&" not in signs and "".join(gaps) == signs and len(word) < SYMBOL_WORD_CHARS and len(signs) < SYMBOL_RUN
                        keys.append((len(word), key, key + ("\U0010ffff" if open_end else ""), whole))
        return max(keys)[1:] if keys else None

    def may_be_in(self, raw: bytes) -> bool:
        """Cheaply, before the text is read as text; now and then yes where find then finds nothing."""
        return self.mark in raw and (self.piece.encode() in raw.lower() or (not raw.isascii() and any(lead in raw for lead in _ACCENTED_BYTES)))

    def spans(self, folded: str) -> list[tuple[int, int]]:
        return list(self._own_spans(folded))

    def _own_spans(self, folded: str) -> Iterator[tuple[int, int]]:
        """Without those that start in the next page's first words, or are only part of a number."""
        end, spans = folded.find(PAGE_END), self._spans(folded)
        if self.group:
            spans = (span for span in spans if not _part_of_number(folded, *span))
        return spans if end < 0 else itertools.takewhile(lambda span: span[0] < end, spans)

    def _spans(self, folded: str) -> Iterator[tuple[int, int]]:
        if self.piece not in folded:
            return
        if not self.begins:
            yield from (found.span() for found in self.find.finditer(folded))
            return
        end, at = 0, folded.find(self.sign or self.begins)
        while at >= 0:
            start = at
            if self.sign:
                while start and folded[start - 1].isspace():
                    start -= 1
                start -= len(self.begins)
            if start >= end and (found := self.find.match(folded, start)):
                yield found.span()
                end = found.end()
            at = folded.find(self.sign or self.begins, at + 1)

    def is_in(self, folded: str) -> bool:
        return next(self._own_spans(folded), None) is not None

    def is_in_raw(self, raw: bytes) -> bool:
        """The same of a text not yet read as text. A number by itself is nearly always found, or not, without that."""
        if self.number:
            text, unsure = None, b"\xef\xbc" in raw or b"\xf0\x9d\x9f" in raw  # digits of another width or type
            for found in self.number.finditer(raw, 0, len(raw) if (end := raw.find(b"\x1d")) < 0 else end):
                before, after = raw[found.start() - 1:found.start()], raw[found.end():found.end() + 1]
                if before > b"\x7f" or after > b"\x7f":  # part of a letter, or of a dash or space
                    unsure = True
                elif before not in (b",", b".") and after != b",":
                    return True
                else:
                    text = text or raw.decode("latin-1")
                    if not _part_of_number(text, *found.span()):
                        return True
            if not unsure:
                return False
        return self.may_be_in(raw) and self.is_in(_fold(raw.decode("utf-8")))


@functools.lru_cache(maxsize=256)
def _term(how: str) -> _Term:
    return _Term(json.loads(how))


@functools.lru_cache(maxsize=256)
def _terms(hows: str) -> tuple[_Term, ...]:
    return tuple(_term(json.dumps(how)) for how in json.loads(hows))


# Where a passage has a term, as found once in a request: the functions below each need it, for the same passages.
_Seen = dict[tuple[_Term, bytes], list[tuple[int, int]]]
SEEN_MOST = 20_000


def _symbol_keys(wanted: str, unwanted: str, codes: bool = True) -> str | None:
    """The ranges of symbol_words to read for some terms, as JSON: from, to, the term's bit in exact_words, and whether every passage
    there has the term. Null when the table does not cover one of them; without `codes` it has no short codes yet."""
    keys = [(term.key, bit) for bit, term in _bits(wanted, unwanted)]
    if any(key is None for key, _ in keys) or not codes and any(term.joins for _, term in _bits(wanted, unwanted)):
        return None
    # A number in a longer term may be stored as part of one.
    return json.dumps([[*ends, bit, int(whole)] for (first, last, whole), bit in keys
                       for ends in ([(first, last)] if whole or first != last else [(first, last), (first + PART_OF_NUMBER, last + PART_OF_NUMBER)])])


def _bits(wanted: str, unwanted: str) -> list[tuple[int, _Term]]:
    return [*((1, term) for term in _terms(unwanted)), *((2 << place, term) for place, term in enumerate(_terms(wanted)))]


def _symbols_filled(conn: sqlite3.Connection) -> bool:
    """Whether symbol_words has every text of the index. Not in an index from before the table, nor while texts are left to fill, nor
    after code from before the table has added some."""
    if not conn.execute("SELECT 1 FROM main.sqlite_master WHERE name = 'symbol_words'").fetchone():
        # So that a query that names it is not refused.
        conn.execute("CREATE TEMP TABLE symbol_words (word TEXT, passage INTEGER)")
        return False
    known = conn.execute("SELECT value FROM main.meta WHERE key = 'symbols_next'").fetchone()
    last = conn.execute("SELECT max(seq) FROM main.sqlite_sequence WHERE name = 'texts'").fetchone()[0] or 0
    return bool(known) and int(known[0]) > last and not conn.execute("SELECT 1 FROM main.symbols_left LIMIT 1").fetchone()


def _words_filled(conn: sqlite3.Connection) -> bool:
    """Whether every text of the index was indexed by code that knows indexed_words and short_codes (words_left in sam_attachments_index.py)."""
    if not conn.execute("SELECT 1 FROM main.sqlite_master WHERE name = 'words_left'").fetchone():
        return False
    known = conn.execute("SELECT value FROM main.meta WHERE key = 'words_next'").fetchone()
    last = conn.execute("SELECT max(seq) FROM main.sqlite_sequence WHERE name = 'texts'").fetchone()[0] or 0
    return bool(known) and int(known[0]) > last and not conn.execute("SELECT 1 FROM main.words_left LIMIT 1").fetchone()


def _exact_words(packed: bytes, wanted: str, unwanted: str, seen: _Seen | None = None) -> int:
    """Which terms a passage has: 1 for any of the unwanted, 2 for the first wanted, 4 for the second..., added up."""
    raw, folded, has = zlib.decompress(packed), None, 0
    for bit, term in _bits(wanted, unwanted):
        if term.may_be_in(raw):
            folded = _fold(raw.decode("utf-8")) if folded is None else folded
            if bit == 1 or seen is None or len(seen) >= SEEN_MOST:
                has |= bit if term.is_in(folded) else 0
            elif spans := term.spans(folded):
                seen[term, packed] = spans
                has |= bit
    return has


def _text_has(known: set[tuple[int, int, str]], text: int, which: int, hows: str, packed: bytes | None) -> int:
    """Whether a text has a passage with one of some terms, or, with `which` -1, one with all of them, asked of one passage after another.
    Without `packed`: whether one asked before had it, so that the text's others need not be read. A passage read for one term is
    looked through for the others too."""
    asked = (text, which, hows)
    if packed is None or asked in known:
        return int(asked in known)
    raw, terms = zlib.decompress(packed), _terms(hows)
    if which < 0:
        if all(term.is_in_raw(raw) for term in terms):
            known.update((text, place, hows) for place in range(-1, len(terms)))
    else:
        known.update((text, place, hows) for place, term in enumerate(terms) if (text, place, hows) not in known and term.is_in_raw(raw))
    return int(asked in known)


def _exact_text(text: str | None, how: str | None) -> int:
    """Whether a title or description has a term (how: a list of one; null: the index was enough)."""
    return 1 if how is None or (text and _terms(how)[0].is_in(_fold(text))) else 0


def _exact_spans(packed: bytes, hows: str, own: int) -> str:
    """As _match_spans, for any of the terms."""
    text = _unpack(packed)
    folded = _fold(text)
    at = (lambda place: place) if text.isascii() else (lambda place: len(text[:place].encode("utf-16-le")) // 2)
    spans = [(at(start), at(end)) for start, end in sorted({span for term in _terms(hows) for span in term.spans(folded)})]
    return json.dumps([place for span in spans if span[0] < own for place in span], separators=(",", ":"))


def _places(packed: bytes, text: str, hows: str, seen: _Seen | None) -> list[tuple[int, int, int]]:
    """(start, end, which term) of every match, in order."""
    folded, places = None, []
    for which, term in enumerate(_terms(hows)):
        spans = seen.get((term, packed)) if seen else None
        if spans is None:
            folded = _fold(text) if folded is None else folded
            spans = term.spans(folded)
            if spans and seen is not None and len(seen) < SEEN_MOST:
                seen[term, packed] = spans
        places += [(start, end, which) for start, end in spans]
    return sorted(places)


# bm25's own constants, and the usual length of a passage.
_K1, _B, _USUAL_CHARS = 1.2, 0.75, 3000


def _exact_rank(packed: bytes, hows: str, near: int, seen: _Seen | None = None) -> str | None:
    """[score, near] of a passage, or null when it has none of the terms. The score is bm25's without the weight of rare words, and
    near is 1 when it has every term with at most `near` other words between them."""
    text, terms = _unpack(packed), _terms(hows)
    places = _places(packed, text, hows, seen)
    if not places:
        return None
    times = collections.Counter(which for _, _, which in places)
    score = sum(n * (_K1 + 1) / (n + _K1 * (1 - _B + _B * len(text) / _USUAL_CHARS)) for n in times.values())
    return json.dumps([round(score, 6), int(len(times) == len(terms) and any(_together(text, places, len(terms), near)))])


def _together(text: str, places: list[tuple[int, int, int]], terms: int, near: int) -> Iterator[bool]:
    last: dict[int, tuple[int, int]] = {}
    for start, end, which in places:
        last[which] = (start, end)
        if len(last) == terms:
            first = min(last.values())
            between = text[first[1]:start]
            yield len(between) < 2000 and len(re.findall(f"{_WORD_CHAR}+", between)) <= near


_WORDS = re.compile(f"{_WORD_CHAR}+")
NEAR_CHARS = 16  # for each word of a snippet, most often enough on either side


def _exact_snippet(packed: bytes, hows: str, opened: str, closed: str, cut: str, most: int, seen: _Seen | None = None) -> str:
    """As FTS5's snippet(), around the first place with the most of the terms."""
    text = _unpack(packed)
    places = _places(packed, text, hows, seen)
    if not places:
        return ""
    if len({which for _, _, which in places}) == 1:
        # The first is it, and what is far from it need not be read.
        lo, hi = max(0, places[0][0] - most * NEAR_CHARS), min(len(text), places[0][1] + most * NEAR_CHARS)
        words = [found.span() for found in _WORDS.finditer(text, lo, hi)]
        if (lo and sum(end <= places[0][0] for _, end in words) <= most) or (hi < len(text) and sum(start >= places[0][1] for start, _ in words) <= most):
            words = [found.span() for found in _WORDS.finditer(text)]
            lo, hi = 0, len(text)
        places = places[:1]
    else:
        words, lo, hi = [found.span() for found in _WORDS.finditer(text)], 0, len(text)
    starts, ends = [start for start, _ in words], [end for _, end in words]
    spans = [(bisect.bisect_right(ends, start), max(bisect.bisect_left(starts, end) - 1, 0)) for start, end, _ in places]
    best = (0, 0, 0)  # how many terms, and the first and last match
    held: collections.Counter[int] = collections.Counter()
    begin = 0
    for i, (_, _, which) in enumerate(places):
        held[which] += 1
        while begin < i and spans[i][1] - spans[begin][0] >= most:
            held[places[begin][2]] -= 1
            begin += 1
        while begin < i and held[places[begin][2]] > 1:
            held[places[begin][2]] -= 1
            begin += 1
        many = sum(1 for n in held.values() if n)
        if many > best[0]:
            best = (many, begin, i)
    _, begin, end = best
    spare = max(0, most - (spans[end][1] - spans[begin][0] + 1))
    left = max(0, min(spans[begin][0] - spare // 2, len(words) - most))
    right = min(len(words) - 1, max(left + most - 1, spans[end][1]))
    start = 0 if left == 0 and lo == 0 else min(starts[left], places[begin][0])
    stop = len(text) if right == len(words) - 1 and hi == len(text) else max(ends[right], places[end][1])
    out, at = [cut if start else ""], start
    for from_, to, _ in places:
        if from_ >= at and to <= stop:
            out += (text[at:from_], opened, text[from_:to], closed)
            at = to
    return "".join([*out, text[at:stop], cut if stop < len(text) else ""])


# ---------- what else to look for ----------
# The words of a query (attachmentTerms in deploy/sam-gov/src/attachment-search.ts) in the other ways the index can have them.
_QUOTED = re.compile(r'"([^"]*)"(\*?)')
_QUERY = re.compile(r'(?:"[^"]*"\*?|NEAR\(|, \d+\)|[() ]|AND|OR)+')
_NEAR = re.compile(r'NEAR\((?:"[^"]*"\*?|[^)"])*\)')
_FRACTIONS = {unicodedata.normalize("NFKC", char).replace("\u2044", " "): char for char in map(chr, (*range(0xBC, 0xBF), *range(0x2150, 0x215F)))}
_FRACTION = re.compile(f"[{''.join(_FRACTIONS.values())}]")
_FRACTION_WORDS = re.compile(rf"(?<![^ ])(\d+ )?({'|'.join(_FRACTIONS)})(?![^ ])")
NEXT_WORDS = 16  # as in sam_attachments_index.py
COMMON_PAGES = 1_000


@functools.lru_cache(maxsize=None)
def _single_characters() -> tuple[re.Pattern[str], dict[str, str]]:
    """As in sam_attachments_index.py."""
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


def _plain_characters(text: str) -> str:
    if text.isascii():
        return text
    find, plain = _single_characters()
    return find.sub(lambda found: "".join(plain[char] for char in found[0]), text)


def _other_forms(words: str, star: str) -> list[str]:
    """A phrase in the other spellings of its characters: speci\ufb01c as specific, and 1 2 as \u00bd (3 1 2 also as 3\u00bd) or the other way round."""
    forms = [_plain_characters(words)]
    if _FRACTION.search(words):
        names = {char: name for name, char in _FRACTIONS.items()}
        forms.append(" ".join(_FRACTION.sub(lambda found: f" {names[found[0]]} ", words).split()))
    if not star and _FRACTION_WORDS.search(words):
        forms += [_FRACTION_WORDS.sub(lambda found: (found[1] or "").replace(" ", between) + _FRACTIONS[found[2]], words) for between in (" ", "")]
    return [form for form in dict.fromkeys(forms) if form != words]


def _over_page_ends(words: str) -> list[str]:
    """A phrase as the index has it where it starts on one page and ends on the next: after its first word, its first two..."""
    each = words.split()
    return [" ".join([*each[:cut], *(NEXT_PAGE + word for word in each[cut:])]) for cut in range(max(1, len(each) - NEXT_WORDS), len(each))]


def _widened(conn: sqlite3.Connection, statements: list[tuple[str, list[Any]]]) -> tuple[list[tuple[str, list[Any]]], bool]:
    """The statements with each phrase of their queries also in its other forms, but only those that some attachment has: nearly every query
    stays as it is. And whether one of those forms goes over a page's end. In a search across notices, a phrase on more than COMMON_PAGES
    pages is not looked for over page ends: that found no other notice for any of 25 common phrases (December 2026),
    but makes the search slower and changes its order."""
    known: dict[str, str] = {}
    ranked = any("bm25(" in sql or "exact_rank(" in sql for sql, _ in statements)

    def has(match: str, pages: int = 1) -> bool:
        return conn.execute("SELECT count(*) FROM (SELECT 1 FROM passages_fts WHERE passages_fts MATCH ? LIMIT ?)", (match, pages)).fetchone()[0] >= pages

    def phrase(found: re.Match[str]) -> str:
        whole, words, star = found[0], found[1], found[2]
        if whole not in known:
            spelled = [words, *_other_forms(words, star)]
            held = [match for form in spelled[1:] if has(match := f'"{form}"{star}')]
            if " " in words.strip() and not (ranked and has(whole, COMMON_PAGES)):
                held += [match for form in spelled for over in _over_page_ends(form) if has(match := f'"{over}"{star}')]
            known[whole] = f"({' OR '.join([whole, *held])})" if held else whole
        return known[whole]

    def query(text: str) -> str:
        # NEAR takes phrases only.
        out, at = "", 0
        for near in _NEAR.finditer(text):
            out += _QUOTED.sub(phrase, text[at:near.start()]) + _plain_characters(near[0])
            at = near.end()
        return out + _QUOTED.sub(phrase, text[at:])

    def param(value: Any) -> Any:
        if not isinstance(value, str) or '"' not in value:
            return value
        if _QUERY.fullmatch(value):
            return query(value)
        if value.startswith("["):  # a list of queries, or of lists that begin with one
            try:
                items = json.loads(value)
            except ValueError:
                return value
            is_query = lambda item: isinstance(item, str) and '"' in item and _QUERY.fullmatch(item)
            if isinstance(items, list) and any(is_query(item[0] if isinstance(item, list) and item else item) for item in items):
                return json.dumps([query(item) if is_query(item) else [query(item[0]), *item[1:]] if isinstance(item, list) and item and is_query(item[0]) else item for item in items])
        return value

    widened = [(sql, [param(value) for value in params] if " MATCH " in sql else params) for sql, params in statements]
    return widened, any(NEXT_PAGE in query for query in known.values())


def _index_connection() -> sqlite3.Connection:
    """A connection to the attachment index with the notices (and the archive) attached. A new one for each request: the
    job puts a whole new file in place, and one kept open would hold on to the old one."""
    conn = sqlite3.connect(f"file:{INDEX_DB_PATH}?mode=ro", uri=True, isolation_level=None)
    try:
        conn.execute("ATTACH DATABASE ? AS active", (f"file:{NOTICES_DB_PATH}?mode=ro",))
        if os.path.exists(DB_PATH):
            conn.execute("ATTACH DATABASE ? AS archive", (f"file:{DB_PATH}?mode=ro",))
        # The index reads its text through a view that calls unpack, which SQLite otherwise refuses in a schema.
        conn.execute("PRAGMA trusted_schema = ON")
        conn.execute("PRAGMA busy_timeout = 2000")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute(f"PRAGMA cache_size = {CACHE_SIZE_KIB}")
        if MMAP_SIZE_BYTES > 0:
            conn.execute(f"PRAGMA mmap_size = {MMAP_SIZE_BYTES}")
        filled, codes = _symbols_filled(conn), _words_filled(conn)  # after temp_store, which drops every temporary table
        conn.execute("PRAGMA query_only = ON")
        conn.create_function("unpack", 1, _unpack, deterministic=True)
        conn.create_function("match_spans", 2, _match_spans, deterministic=True)
        conn.create_function("wording", 1, _wording, deterministic=True)
        conn.create_function("symbol_keys", 2, lambda wanted, unwanted: _symbol_keys(wanted, unwanted, codes) if filled else None)
        seen: _Seen = {}
        for name, takes, function in (("exact_words", 3, functools.partial(_exact_words, seen=seen)), ("exact_text", 2, _exact_text),
                                      ("exact_spans", 3, _exact_spans), ("exact_rank", 3, functools.partial(_exact_rank, seen=seen)),
                                      ("exact_snippet", 6, functools.partial(_exact_snippet, seen=seen))):
            conn.create_function(name, takes, function, deterministic=True)
        conn.create_function("text_has", 4, functools.partial(_text_has, set()))
        conn.set_authorizer(_authorizer(INDEX_ALLOWED_TABLES))
    except BaseException:
        conn.close()
        raise
    _TLS.allow_tx = False
    return conn


def _data_version(path: str | None = None) -> tuple[int, bytes]:
    """(inode, header change counter). The counter (bytes 24-27) changes on every commit."""
    fd = os.open(path or DB_PATH, os.O_RDONLY)
    try:
        return os.fstat(fd).st_ino, os.pread(fd, 4, 24)
    finally:
        os.close(fd)


class _AnswerCache:
    """Byte-bounded LRU of response bodies keyed on (data version, request).

    Used only from the event loop thread, so it needs no lock."""

    def __init__(self, max_entries: int, max_bytes: int) -> None:
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._d: collections.OrderedDict[Any, bytes] = collections.OrderedDict()
        self._bytes = 0
        self._version: Any = None
        self.hits = 0
        self.misses = 0

    def _check_version(self, version: Any) -> None:
        if version != self._version:
            self._d.clear()
            self._bytes = 0
            self._version = version

    def get(self, version: Any, key: str) -> bytes | None:
        self._check_version(version)
        body = self._d.get(key)
        if body is None:
            self.misses += 1
            return None
        self._d.move_to_end(key)
        self.hits += 1
        return body

    @staticmethod
    def _cost(key: str, body: bytes) -> int:
        return len(key) + len(body) + ANSWER_CACHE_ENTRY_OVERHEAD

    def put(self, version: Any, key: str, body: bytes) -> None:
        cost = self._cost(key, body)
        if self.max_entries <= 0 or len(body) > ANSWER_CACHE_MAX_ENTRY_BYTES or cost > self.max_bytes:
            return
        self._check_version(version)
        old = self._d.pop(key, None)
        if old is not None:
            self._bytes -= self._cost(key, old)
        self._d[key] = body
        self._bytes += cost
        while self._d and (len(self._d) > self.max_entries or self._bytes > self.max_bytes):
            k, ev = self._d.popitem(last=False)
            self._bytes -= self._cost(k, ev)

    def __len__(self) -> int:
        return len(self._d)


_ANSWERS = _AnswerCache(ANSWER_CACHE_ENTRIES, ANSWER_CACHE_BYTES)
# Its own cache: a cache is emptied whenever its database changes, and the two change at different times.
_NOTICE_ANSWERS = _AnswerCache(ANSWER_CACHE_ENTRIES, ANSWER_CACHE_BYTES)

_INDEX_ANSWERS = _AnswerCache(ANSWER_CACHE_ENTRIES, ANSWER_CACHE_BYTES // 4)


def _copy_current(path: str) -> bool:
    """Whether the job that keeps this copy confirmed it recently (it touches <name>.checked)."""
    try:
        return time.time() - os.stat(os.path.splitext(path)[0] + ".checked").st_mtime <= COPY_MAX_AGE_SECONDS
    except OSError:
        return False


_WARM_STATE: dict[str, Any] = {"runs": 0, "last_seconds": None, "last_error": None}


def _warm_once() -> float:
    """Reads every page of WARM_OBJECTS once (COUNT walks each B-tree's pages)."""
    started = time.monotonic()
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA query_only = ON")
        if MMAP_SIZE_BYTES > 0:
            conn.execute(f"PRAGMA mmap_size = {MMAP_SIZE_BYTES}")
        known = dict(conn.execute(
            "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'index')"
        ).fetchall())
        for name in WARM_OBJECTS:
            kind = known.get(name)
            if kind is None or not re.fullmatch(r"[A-Za-z0-9_]+", name):
                continue
            if kind == "index":
                table = conn.execute("SELECT tbl_name FROM sqlite_master WHERE name = ?", (name,)).fetchone()[0]
                cols = [r[2] for r in conn.execute(f"PRAGMA index_info({name})") if r[2]]
                # COUNT(*) ignores INDEXED BY and counts the smallest index instead; counting the
                # index's last column forces a covering scan of this index's own pages.
                conn.execute(f'SELECT COUNT("{cols[-1]}") FROM {table} INDEXED BY {name}').fetchone()
            else:
                conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()
    finally:
        conn.close()
    return time.monotonic() - started


def _warm_loop() -> None:
    while True:
        try:
            _WARM_STATE["last_seconds"] = round(_warm_once(), 2)
            _WARM_STATE["last_error"] = None
            _WARM_STATE["runs"] += 1
        except Exception as exc:  # keep warming; the next pass retries
            _WARM_STATE["last_error"] = type(exc).__name__
        time.sleep(max(WARM_SECONDS, 30.0))


def start_warmer() -> None:
    if WARM_SECONDS > 0 and WARM_OBJECTS:
        threading.Thread(target=_warm_loop, name="warmer", daemon=True).start()


# ---------------------------------------------------------------------------
# Index pinner


def _coalesce_pages(pages: Any) -> list[tuple[int, int]]:
    """Sorted unique page numbers -> [(first_page, page_count)] contiguous runs."""
    runs: list[tuple[int, int]] = []
    for pg in sorted(set(pages)):
        if runs and runs[-1][0] + runs[-1][1] == pg:
            runs[-1] = (runs[-1][0], runs[-1][1] + 1)
        else:
            runs.append((pg, 1))
    return runs


def _byte_ranges(runs: list[tuple[int, int]], page_size: int, file_size: int,
                 os_page: int = mmap.PAGESIZE) -> list[tuple[int, int]]:
    """Page runs -> [(offset, length)] aligned to OS pages, clipped to the file, merged."""
    out: list[tuple[int, int]] = []
    for first, count in runs:
        start = (first - 1) * page_size
        end = min(start + count * page_size, file_size)
        start -= start % os_page
        end = min(-(-end // os_page) * os_page, -(-file_size // os_page) * os_page)
        if end <= start:
            continue
        if out and out[-1][0] + out[-1][1] >= start:
            prev_start = out[-1][0]
            out[-1] = (prev_start, max(out[-1][0] + out[-1][1], end) - prev_start)
        else:
            out.append((start, end - start))
    return out


def _discover_pages(path: str, objects: tuple[str, ...], max_bytes: int) -> dict[str, Any]:
    """Exact page numbers of `objects` (in order, capped at max_bytes) from SQLite's dbstat."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        conn.execute("BEGIN")  # one consistent snapshot across all objects
        try:
            ordered: list[int] = []
            seen: set[int] = set()
            for name in objects:
                for (pg,) in conn.execute("SELECT pageno FROM dbstat WHERE name = ?", (name,)):
                    if pg not in seen:
                        seen.add(pg)
                        ordered.append(pg)
        finally:
            conn.execute("COMMIT")
    finally:
        conn.close()
    limit = max(max_bytes, 0) // page_size
    return {
        "page_size": page_size,
        "pages": ordered[:limit],
        "wanted_bytes": len(ordered) * page_size,
        "capped": len(ordered) > limit,
    }


class _Libc:
    """mmap/mlock through libc; returns errno (0 on success) so callers never raise."""

    def __init__(self) -> None:
        libc = ctypes.CDLL(None, use_errno=True)
        self._mmap = libc.mmap
        self._mmap.restype = ctypes.c_void_p
        self._mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_long]
        self._munmap = libc.munmap
        self._mlock = libc.mlock
        self._munlock = libc.munlock
        for fn in (self._munmap, self._mlock, self._munlock):
            fn.restype = ctypes.c_int
            fn.argtypes = [ctypes.c_void_p, ctypes.c_size_t]

    def map(self, fd: int, length: int) -> int:
        addr = self._mmap(None, length, mmap.PROT_READ, mmap.MAP_SHARED, fd, 0)
        if addr is None or addr == ctypes.c_void_p(-1).value:
            raise OSError(ctypes.get_errno(), "mmap failed")
        return addr

    def _call(self, fn: Any, addr: int, length: int) -> int:
        return 0 if fn(addr, length) == 0 else (ctypes.get_errno() or errno.EINVAL)

    def unmap(self, addr: int, length: int) -> int:
        return self._call(self._munmap, addr, length)

    def lock(self, addr: int, length: int) -> int:
        return self._call(self._mlock, addr, length)

    def unlock(self, addr: int, length: int) -> int:
        return self._call(self._munlock, addr, length)


_PIN_STATE: dict[str, Any] = {
    "pinned_bytes": 0, "pinned_ranges": 0, "wanted_bytes": 0, "capped": False,
    "last_pin_seconds": None, "last_pin_at": None, "pin_error": None, "runs": 0,
}


class _Pinner:
    def __init__(self, path: str, objects: tuple[str, ...], max_bytes: int, libc: Any = None) -> None:
        self.path = path
        self.objects = objects
        self.max_bytes = max_bytes
        self._libc = libc
        self._map: tuple[int, int, int] | None = None  # (addr, length, inode)
        self._locked: set[tuple[int, int]] = set()
        self._logged: set[str] = set()

    def _log_once(self, msg: str) -> None:
        if msg not in self._logged:
            self._logged.add(msg)
            print(f"sam-history pinner: {msg}", file=sys.stderr, flush=True)

    def version(self) -> tuple[int, int, bytes]:
        fd = os.open(self.path, os.O_RDONLY)
        try:
            st = os.fstat(fd)
            return st.st_ino, st.st_size, os.pread(fd, 4, 24)
        finally:
            os.close(fd)

    def _lock_all(self, addr: int, ranges: list[tuple[int, int]]) -> tuple[set[tuple[int, int]], int]:
        done: set[tuple[int, int]] = set()
        for off, length in ranges:
            err = self._libc.lock(addr + off, length)
            if err:
                return done, err
            done.add((off, length))
        return done, 0

    def sync(self) -> dict[str, Any]:
        """Bring the locked set in line with the B-trees' current pages. Never raises on lock refusal."""
        started = time.monotonic()
        if self._libc is None:
            self._libc = _Libc()
        found = _discover_pages(self.path, self.objects, self.max_bytes)
        fd = os.open(self.path, os.O_RDONLY)
        try:
            st = os.fstat(fd)
            ranges = _byte_ranges(_coalesce_pages(found["pages"]), found["page_size"], st.st_size)
            wanted = set(ranges)
            err = 0
            if self._map is None or self._map[1] != st.st_size or self._map[2] != st.st_ino:
                # File grew, shrank or was replaced: lock on a fresh mapping, then drop the old one
                # (munmap releases its locks), so pinned pages never go unlocked in between.
                old = self._map
                addr = self._libc.map(fd, st.st_size) if st.st_size else 0
                self._map = (addr, st.st_size, st.st_ino)
                self._locked, err = self._lock_all(addr, ranges) if addr else (set(), 0)
                if old is not None:
                    self._libc.unmap(old[0], old[1])
            else:
                addr = self._map[0]
                for off, length in sorted(self._locked - wanted):
                    self._libc.unlock(addr + off, length)
                self._locked &= wanted
                added, err = self._lock_all(addr, sorted(wanted - self._locked))
                self._locked |= added
        finally:
            os.close(fd)
        error = None
        if err:
            error = f"{errno.errorcode.get(err, err)}: mlock refused ({os.strerror(err)}); warmer still running"
            self._log_once(error)
        elif found["capped"]:
            self._log_once(f"pin set {found['wanted_bytes']} bytes exceeds cap {self.max_bytes}; pinned the cap")
        return {
            "pinned_bytes": sum(length for _, length in self._locked),
            "pinned_ranges": len(self._locked),
            "wanted_bytes": found["wanted_bytes"],
            "capped": found["capped"],
            "last_pin_seconds": round(time.monotonic() - started, 2),
            "pin_error": error,
        }


def _pin_loop(pinner: _Pinner) -> None:
    last_version: Any = None
    last_sync = 0.0
    while True:
        try:
            version = pinner.version()
            if version != last_version or time.monotonic() - last_sync >= max(PIN_SECONDS, 30.0):
                result = pinner.sync()
                _PIN_STATE.update(result)
                _PIN_STATE["last_pin_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                _PIN_STATE["runs"] += 1
                last_version, last_sync = version, time.monotonic()
        except Exception as exc:  # never take the server down; try again next round
            _PIN_STATE["pin_error"] = f"{type(exc).__name__}: {exc}"[:200]
            pinner._log_once(_PIN_STATE["pin_error"])
            last_sync = time.monotonic()
        time.sleep(PIN_CHECK_SECONDS)


def start_pinner() -> None:
    if PIN_SECONDS > 0 and PIN_OBJECTS and PIN_MAX_BYTES > 0:
        pinner = _Pinner(DB_PATH, PIN_OBJECTS, PIN_MAX_BYTES)
        threading.Thread(target=_pin_loop, args=(pinner,), name="pinner", daemon=True).start()
    else:
        _PIN_STATE["pin_error"] = "disabled"


def _validate_statement(item: Any) -> tuple[str, list[Any]]:
    if not isinstance(item, dict):
        raise ClientQueryError("Each statement must be a JSON object.")
    sql = item.get("sql")
    if not isinstance(sql, str) or not sql.strip():
        raise ClientQueryError("Statement sql must be a non-empty string.")
    if len(sql) > 32_768:
        raise ClientQueryError("Statement sql exceeds maximum length.")
    params = item.get("params", [])
    if params is None:
        params = []
    if not isinstance(params, list) or len(params) > MAX_PARAMS:
        raise ClientQueryError("Statement params must be a list within parameter limits.")
    for p in params:
        if p is not None and not isinstance(p, (bool, int, float, str)):
            raise ClientQueryError("Unsupported parameter type.")
    return sql, params


def _run_index_sync(statements: list[tuple[str, list[Any]]], is_batch: bool) -> list[dict[str, Any]]:
    with contextlib.closing(_index_connection()) as conn:
        widened, over = _widened(conn, statements)
        outputs = _run_on(conn, widened, is_batch, INDEX_TIMEOUT_SECONDS)
    for (sql, _), output in zip(statements, outputs):
        _as_written(output["results"], own=not over and " MATCH " in sql)
    return outputs


def _run_statements_sync(statements: list[tuple[str, list[Any]]], is_batch: bool, notices: bool = False) -> list[dict[str, Any]]:
    return _run_on(_get_connection(notices), statements, is_batch, QUERY_TIMEOUT_SECONDS)


def _run_on(conn: sqlite3.Connection, statements: list[tuple[str, list[Any]]], is_batch: bool, seconds: float) -> list[dict[str, Any]]:
    deadline = time.monotonic() + seconds
    timed_out = False

    def progress() -> int:
        nonlocal timed_out
        if time.monotonic() >= deadline:
            timed_out = True
            return 1
        return 0

    conn.set_progress_handler(progress, 10_000)
    in_tx = False
    try:
        if is_batch:
            _TLS.allow_tx = True
            try:
                conn.execute("BEGIN DEFERRED")
                in_tx = True
            finally:
                _TLS.allow_tx = False

        outputs: list[dict[str, Any]] = []
        for sql, params in statements:
            try:
                cur = conn.execute(sql, params)
            except sqlite3.Error as exc:
                if timed_out or "interrupted" in str(exc).lower():
                    raise QueryTimeoutError("Query timed out.") from exc
                err_code = getattr(exc, "sqlite_errorcode", None)
                msg = str(exc)
                low = msg.lower()
                if (
                    err_code == sqlite3.SQLITE_AUTH
                    or isinstance(exc, sqlite3.ProgrammingError)
                    or "not authorized" in low
                    or "authorization denied" in low
                    or "prohibited" in low
                    or "only execute one statement" in low
                    or "syntax error" in low
                    or "no such" in low
                ):
                    raise ClientQueryError(msg) from exc
                raise

            if cur.description is None:
                raise ClientQueryError("Only SELECT queries are permitted.")
            cols = [d[0] for d in cur.description]
            try:
                rows = cur.fetchmany(MAX_ROWS_PER_STMT + 1)
            except sqlite3.OperationalError as exc:
                if timed_out or "interrupted" in str(exc).lower():
                    raise QueryTimeoutError("Query timed out.") from exc
                raise
            finally:
                cur.close()
            if len(rows) > MAX_ROWS_PER_STMT:
                raise ClientQueryError(f"Query returned more than {MAX_ROWS_PER_STMT} rows.")
            outputs.append({"results": [dict(zip(cols, row)) for row in rows]})
        return outputs
    finally:
        conn.set_progress_handler(None, 0)
        if in_tx:
            _TLS.allow_tx = True
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            finally:
                _TLS.allow_tx = False


def _health_sync() -> dict[str, Any]:
    conn = _get_connection()
    cur = conn.execute(
        "SELECT key, value FROM history_status WHERE key IN ('loaded_at', 'file_date', 'archived_notices', 'latest_versions')"
    )
    meta: dict[str, Any] = {}
    for k, v in cur.fetchall():
        try:
            meta[k] = json.loads(v)
        except (TypeError, ValueError):
            meta[k] = v
    cur.close()
    if "loaded_at" not in meta:
        raise RuntimeError("history_status missing loaded_at")
    return {
        "status": "ok",
        "sqlite_version": sqlite3.sqlite_version,
        "release_sha": RELEASE_SHA,
        "file_date": meta.get("file_date"),
        "loaded_at": meta.get("loaded_at"),
        "archived_notices": meta.get("archived_notices"),
        "latest_versions": meta.get("latest_versions"),
        "answer_cache": {"entries": len(_ANSWERS), "bytes": _ANSWERS._bytes, "max_bytes": _ANSWERS.max_bytes,
                         "hits": _ANSWERS.hits, "misses": _ANSWERS.misses},
        "notices": {"current": _copy_current(NOTICES_DB_PATH),
                    "answer_cache": {"entries": len(_NOTICE_ANSWERS), "bytes": _NOTICE_ANSWERS._bytes,
                                     "hits": _NOTICE_ANSWERS.hits, "misses": _NOTICE_ANSWERS.misses}},
        "attachments": {"current": _copy_current(ATTACHMENTS_DB_PATH)},
        "attachments_index": {"current": _copy_current(INDEX_DB_PATH)},
        "warmer": dict(_WARM_STATE),
        "pinned_bytes": _PIN_STATE["pinned_bytes"],
        "pinned_ranges": _PIN_STATE["pinned_ranges"],
        "last_pin_seconds": _PIN_STATE["last_pin_seconds"],
        "pin_error": _PIN_STATE["pin_error"],
        "pinner": dict(_PIN_STATE),
    }


async def health(_request: Request) -> Response:
    loop = asyncio.get_running_loop()
    try:
        info = await asyncio.wait_for(loop.run_in_executor(_HEALTH_EXECUTOR, _health_sync), timeout=3.0)
        return JSONResponse(info, status_code=200)
    except Exception as exc:
        return JSONResponse(
            {"status": "unavailable", "error": type(exc).__name__, "release_sha": RELEASE_SHA},
            status_code=503,
        )


_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def log_request(request: Request, response: Response, started: float) -> None:
    """One JSON line per /query to stdout (the container log), like the gateway's and the other servers':
    the Worker's request id, status, time, answer cache, lane, statement count and answer size. No client
    address, SQL, parameters or answer text (the gateway strips addresses before this server anyway)."""
    rid = request.headers.get("x-1102tools-request-id", "")
    line = {
        "event": "query",
        "db": getattr(request.state, "db", "archive"),
        "rid": rid if _REQUEST_ID.fullmatch(rid) else "",
        "status": response.status_code,
        "ms": round((time.monotonic() - started) * 1000),
        "answer_cache": response.headers.get("x-answer-cache", "-"),
        "lane": getattr(request.state, "lane", "-"),
        "statements": getattr(request.state, "statements", 0),
        "bytes": len(response.body or b""),
    }
    try:
        sys.stdout.write(json.dumps(line, separators=(",", ":")) + "\n")
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


async def query(request: Request) -> Response:
    started = time.monotonic()
    response = await _query(request)
    log_request(request, response, started)
    return response


async def notices_query(request: Request) -> Response:
    # On this path, which the gateway already sends here, so the index needs no route of its own there.
    if request.headers.get("x-database") == "attachments-index":
        return await index_query(request)
    started = time.monotonic()
    request.state.db = "notices"
    if _copy_current(NOTICES_DB_PATH):
        response = await _query(request, notices=True)
    else:
        response = JSONResponse({"error": "The notices copy is not current."}, status_code=503)
    log_request(request, response, started)
    return response


async def index_query(request: Request) -> Response:
    """Searches of the attachment index. 503 while there is none or it is not kept up: there is no other copy of it."""
    started = time.monotonic()
    request.state.db = "attachments-index"
    if _copy_current(INDEX_DB_PATH) and _copy_current(NOTICES_DB_PATH):
        response = await _query(request, index=True)
    else:
        response = JSONResponse({"error": "The attachment index is not current."}, status_code=503)
    log_request(request, response, started)
    return response


def _attachment_sync(key: str) -> bytes | None:
    conn = sqlite3.connect(f"file:{ATTACHMENTS_DB_PATH}?mode=ro", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("PRAGMA busy_timeout = 2000")
        row = conn.execute("SELECT body FROM objects WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


async def attachment(request: Request) -> Response:
    """One stored attachment bundle, byte for byte. 404: no such bundle. 503: ask Cloudflare."""
    started = time.monotonic()
    request.state.db = "attachments"
    key = request.path_params["key"]
    if not _copy_current(ATTACHMENTS_DB_PATH):
        response: Response = JSONResponse({"error": "The attachments copy is not current."}, status_code=503)
    else:
        try:
            body = await asyncio.get_running_loop().run_in_executor(_FAST_EXECUTOR, _attachment_sync, key)
            response = (JSONResponse({"error": "Not found."}, status_code=404) if body is None
                        else Response(content=body, media_type="application/json" if key.endswith(".json") else "application/gzip"))
        except sqlite3.Error as exc:
            response = JSONResponse({"error": f"Database unavailable: {type(exc).__name__}"}, status_code=503)
    log_request(request, response, started)
    return response


def _version(index: bool, path: str) -> Any:
    """Changes with every change to what a query can read."""
    if not index:
        return _data_version(path)
    return tuple(_data_version(one) for one in (path, NOTICES_DB_PATH, DB_PATH) if os.path.exists(one))


async def _query(request: Request, notices: bool = False, index: bool = False) -> Response:
    answers, path = ((_INDEX_ANSWERS, INDEX_DB_PATH) if index else (_NOTICE_ANSWERS, NOTICES_DB_PATH) if notices
                     else (_ANSWERS, DB_PATH))
    raw = await request.body()
    if len(raw) > MAX_REQUEST_BYTES:
        return JSONResponse({"error": "Request body too large."}, status_code=413)
    try:
        payload = json.loads(raw)
    except ValueError:
        return JSONResponse({"error": "Invalid JSON body."}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "Body must be a JSON object."}, status_code=400)

    is_batch = "batch" in payload
    try:
        if is_batch:
            batch_items = payload["batch"]
            if not isinstance(batch_items, list) or not batch_items or len(batch_items) > MAX_BATCH_STMTS:
                raise ClientQueryError(f"batch must contain 1 to {MAX_BATCH_STMTS} statements.")
            stmts = [_validate_statement(item) for item in batch_items]
        else:
            stmts = [_validate_statement(payload)]
    except ClientQueryError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)

    request.state.statements = len(stmts)
    cache_key = json.dumps([is_batch, stmts], separators=(",", ":"))
    try:
        version: Any = _version(index, path)
    except OSError:
        version = None
    if version is not None:
        cached = answers.get(version, cache_key)
        if cached is not None:
            return Response(content=cached, status_code=200, media_type="application/json",
                            headers={"X-Answer-Cache": "hit"})

    if index:
        request.state.lane, sem, executor = "index", _INDEX_SEMAPHORE, _INDEX_EXECUTOR
    elif _is_fast_query(stmts):
        request.state.lane, sem, executor = "fast", _FAST_SEMAPHORE, _FAST_EXECUTOR
    else:
        request.state.lane, sem, executor = "heavy", _SEMAPHORE, _EXECUTOR
    try:
        await asyncio.wait_for(sem.acquire(), timeout=2.0)
    except TimeoutError:
        return JSONResponse({"error": "Origin busy; try again shortly."}, status_code=503)

    loop = asyncio.get_running_loop()
    try:
        outputs = await (loop.run_in_executor(executor, _run_index_sync, stmts, is_batch) if index
                         else loop.run_in_executor(executor, _run_statements_sync, stmts, is_batch, notices))
    except ClientQueryError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    except QueryTimeoutError:
        return JSONResponse({"error": "Query timed out."}, status_code=504)
    except sqlite3.OperationalError as exc:
        return JSONResponse({"error": f"Database unavailable: {type(exc).__name__}"}, status_code=503)
    except Exception:
        return JSONResponse({"error": "Internal query error."}, status_code=500)
    finally:
        sem.release()

    body = json.dumps({"batch": outputs} if is_batch else outputs[0], separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_RESPONSE_BYTES:
        return JSONResponse({"error": "Query response exceeds size limit."}, status_code=413)
    if version is not None:
        try:
            # Store only when no commit landed while the query ran.
            if _version(index, path) == version:
                answers.put(version, cache_key, body)
        except OSError:
            pass
    return Response(content=body, status_code=200, media_type="application/json",
                    headers={"X-Answer-Cache": "miss"})


@contextlib.asynccontextmanager
async def lifespan(_app: Starlette):
    start_warmer()
    start_pinner()
    yield


app = Starlette(
    routes=[
        Route("/health", health, methods=["GET"]),
        Route("/query", query, methods=["POST"]),
        Route("/notices/query", notices_query, methods=["POST"]),
        Route("/attachments/{key:path}", attachment, methods=["GET"]),
    ],
    lifespan=lifespan,
)
