#!/usr/bin/env python3
"""Builds and refreshes the origin server's own copy of the Federal Register.

Sources (listed from the sources, never guessed):
- Document records: the Federal Register API's documents.json with every field
  get_document returns, 1,000 per call, one publication-date window per call.
  Each record is the exact object /documents/{number}.json returns.
- Full text from 2000 on: govinfo's Federal Register bulk XML
  (https://www.govinfo.gov/bulkdata/json/FR lists years, months and files).
  Each document in an issue ends with <FRDOC>[FR Doc. <number> Filed ...]</FRDOC>.
- Full text before 2000: each document's raw_text_url, fetched slowly (backfill).
- Public inspection and the agency list: one API call each, saved as files.

Commands:
  build      new copy.sqlite in a new folder from every record and every issue,
             then point manifest.json at it (the live copy is never touched)
  refresh    re-read recent records (and new issues' text) into the live copy;
             --full re-reads every record (page views, comment counts, edits)
  snapshots  save public inspection (and, with --agencies, the agency list)
  backfill   fetch missing full text from raw_text_url, slowly

Stdlib only. One connection per host, at most one call every --pace seconds
(default 2) to the Federal Register; govinfo files one at a time.

All commands share one request budget per host across processes (the files in
DATA/.pacing): a call waits until --pace seconds after the last call any of
them made to that host. An HTTP 403 means the host is blocking us: the command
that got it stops at once (exit 75) and every command skips that host for an
hour (exit 0), so nothing keeps poking during a block.

refresh and backfill write the live copy; they take turns on DATA/.writer.lock.
refresh holds it for its whole run (if it cannot get it within --lock-wait
seconds, it skips cleanly with exit 0: the nightly --full run holds it for over
an hour); backfill takes it for one document at a time and so pauses while a
refresh runs.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import gzip
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
import zlib

API = "https://www.federalregister.gov/api/v1"
GOVINFO = "https://www.govinfo.gov"
UA = "1102tools-federal-register-copy/1.0"
FIRST_DAY = dt.date(1994, 1, 1)
FIRST_TEXT_YEAR = 2000  # govinfo bulk XML starts here
FIELDS = [
    "abstract", "action", "agencies", "body_html_url", "cfr_references", "citation", "comment_url",
    "comments_close_on", "correction_of", "corrections", "dates", "disposition_notes", "docket_ids",
    "dockets", "document_number", "effective_on", "end_page", "executive_order_notes",
    "executive_order_number", "full_text_xml_url", "html_url", "images", "images_metadata", "json_url",
    "mods_url", "not_received_for_publication", "page_length", "page_views", "pdf_url",
    "presidential_document_number", "proclamation_number", "public_inspection_pdf_url",
    "publication_date", "raw_text_url", "regulation_id_number_info", "regulation_id_numbers",
    "regulations_dot_gov_info", "regulations_dot_gov_url", "significant", "signing_date", "start_page",
    "subtype", "title", "toc_doc", "toc_subject", "topics", "type", "volume",
]
SCHEMA = """
PRAGMA page_size=8192;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS docs(
  id INTEGER PRIMARY KEY, number TEXT NOT NULL UNIQUE COLLATE NOCASE, pub TEXT NOT NULL,
  type TEXT, comments_close TEXT, effective TEXT, significant INTEGER, correction INTEGER,
  eo INTEGER, subtype TEXT, has_text INTEGER NOT NULL DEFAULT 0, json BLOB NOT NULL);
CREATE INDEX IF NOT EXISTS docs_pub ON docs(pub, number);
CREATE INDEX IF NOT EXISTS docs_close ON docs(comments_close);
CREATE INDEX IF NOT EXISTS docs_eff ON docs(effective);
CREATE INDEX IF NOT EXISTS docs_eo ON docs(eo) WHERE eo IS NOT NULL;
-- Slim copies of the filter and order columns, so searches, counts and facets
-- read small indexes and touch the wide docs rows (exact JSON) only for the page they return.
CREATE INDEX IF NOT EXISTS docs_slim ON docs(
  id, pub, number, type, comments_close, effective, significant, correction, eo, subtype);
CREATE INDEX IF NOT EXISTS docs_type_pub ON docs(type, pub, number);
CREATE INDEX IF NOT EXISTS docs_close_pub ON docs(comments_close, pub, number);
CREATE TABLE IF NOT EXISTS doc_agency(id INTEGER NOT NULL, slug TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS doc_agency_slug ON doc_agency(slug, id);
CREATE INDEX IF NOT EXISTS doc_agency_id ON doc_agency(id);
CREATE TABLE IF NOT EXISTS doc_cfr(id INTEGER NOT NULL, title INTEGER, part INTEGER);
CREATE INDEX IF NOT EXISTS doc_cfr_tp ON doc_cfr(title, part, id);
CREATE INDEX IF NOT EXISTS doc_cfr_id ON doc_cfr(id);
CREATE TABLE IF NOT EXISTS doc_rin(id INTEGER NOT NULL, rin TEXT NOT NULL COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS doc_rin_rin ON doc_rin(rin, id);
CREATE INDEX IF NOT EXISTS doc_rin_id ON doc_rin(id);
CREATE TABLE IF NOT EXISTS doc_topic(id INTEGER NOT NULL, slug TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS doc_topic_slug ON doc_topic(slug, id);
CREATE INDEX IF NOT EXISTS doc_topic_id ON doc_topic(id);
CREATE TABLE IF NOT EXISTS topics(slug TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS bodies(id INTEGER PRIMARY KEY, z BLOB NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  title, abstract, body, content='', contentless_delete=1, tokenize='porter unicode61');
CREATE VIRTUAL TABLE IF NOT EXISTS docket_fts USING fts5(
  docket, content='', contentless_delete=1, tokenize='unicode61');
"""
_FRDOC_RE = re.compile(r"FR\s*Doc\.?\s*([A-Z0-9]+(?:-[A-Z0-9]+)+)", re.I)
_DOC_TAGS = {"RULE", "PRORULE", "NOTICE", "PRESDOCU", "CORRECT"}


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


EX_TEMPFAIL = 75
BLOCK_SECONDS = 3600


class Blocked(RuntimeError):
    """A host answered 403 (now, or within the last BLOCK_SECONDS for another command)."""

    def __init__(self, msg: str, *, ours: bool):
        super().__init__(msg)
        self.ours = ours


class Paced:
    """One request at a time per host, at least `pace` seconds apart, with backoff.

    With `state_dir`, the spacing is shared by every process using that folder
    (one lock file per host holds the time of the last call), and a 403 stops
    every one of them for BLOCK_SECONDS.
    """

    def __init__(self, pace: float, state_dir: str | None = None):
        self.pace = pace
        self.state_dir = state_dir
        self.last: dict[str, float] = {}
        if state_dir:
            os.makedirs(state_dir, exist_ok=True)

    def _path(self, host: str, suffix: str) -> str:
        return os.path.join(self.state_dir, re.sub(r"[^A-Za-z0-9.-]", "_", host) + suffix)

    def _check_block(self, host: str) -> None:
        if not self.state_dir:
            return
        try:
            with open(self._path(host, ".blocked")) as f:
                until = float(f.read().strip() or 0)
        except (OSError, ValueError):
            return
        if time.time() < until:
            raise Blocked(f"{host} answered 403 recently; skipping it until "
                          f"{time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(until))}Z", ours=False)

    def _set_block(self, host: str) -> None:
        if not self.state_dir:
            return
        tmp = self._path(host, ".blocked.tmp")
        with open(tmp, "w") as f:
            f.write(f"{time.time() + BLOCK_SECONDS:.0f}\n")
        os.replace(tmp, self._path(host, ".blocked"))

    def _turn(self, host: str) -> None:
        """Wait until `pace` seconds after the last call to `host` (by any process sharing state_dir)."""
        if not self.state_dir:
            wait = self.last.get(host, 0.0) + self.pace - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.last[host] = time.monotonic()
            return
        with open(self._path(host, ".pace"), "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)  # held while waiting, so callers line up
            f.seek(0)
            try:
                last = float(f.read().strip() or 0)
            except ValueError:
                last = 0.0
            wait = last + self.pace - time.time()
            if wait > 0:
                time.sleep(min(wait, self.pace))
            f.seek(0)
            f.truncate()
            f.write(f"{time.time():.3f}\n")
            f.flush()

    def get(self, url: str, *, accept: str | None = None, timeout: int = 120, tries: int = 6) -> bytes:
        host = urllib.parse.urlsplit(url).netloc
        delay = 30.0
        for attempt in range(tries):
            self._check_block(host)
            self._turn(host)
            headers = {"User-Agent": UA}
            if accept:
                headers["Accept"] = accept
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    raise
                if e.code == 403:
                    self._set_block(host)
                    raise Blocked(f"{host}: HTTP 403 (blocked); stopping, and every copy command skips "
                                  f"{host} for {BLOCK_SECONDS // 60} minutes", ours=True) from e
                if e.code not in (429, 500, 502, 503, 504) or attempt == tries - 1:
                    raise
                log(f"{host}: HTTP {e.code}; waiting {delay:.0f}s")
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if attempt == tries - 1:
                    raise
                log(f"{host}: {e}; waiting {delay:.0f}s")
            time.sleep(delay)
            delay = min(delay * 2, 600)
        raise RuntimeError("unreachable")


def pacer(a) -> Paced:
    return Paced(a.pace, os.path.join(a.data, ".pacing"))


@contextlib.contextmanager
def writer_lock(data: str, wait: float | None):
    """Hold DATA/.writer.lock; yields False (without it) if not free within `wait` seconds (None: forever)."""
    with open(os.path.join(data, ".writer.lock"), "a") as f:
        deadline = None if wait is None else time.monotonic() + wait
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if deadline is not None and time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.5)
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ---------------------------------------------------------------- records

def records_url(gte: dt.date, lte: dt.date, page: int = 1) -> str:
    q = [("fields[]", f) for f in FIELDS]
    q += [("per_page", "1000"), ("page", str(page)), ("order", "oldest"),
          ("conditions[publication_date][gte]", gte.isoformat()),
          ("conditions[publication_date][lte]", lte.isoformat())]
    return f"{API}/documents.json?{urllib.parse.urlencode(q)}"


def fetch_window(http: Paced, gte: dt.date, lte: dt.date) -> list[dict]:
    """Every record published gte..lte; splits a window that holds over 1,000."""
    first = json.loads(http.get(records_url(gte, lte)))
    count = int(first.get("count") or 0)
    results = list(first.get("results") or [])
    if count <= 1000:
        if len(results) != count:
            raise RuntimeError(f"{gte}..{lte}: count {count} but {len(results)} records")
        return results
    if gte < lte:
        mid = gte + (lte - gte) // 2
        return fetch_window(http, gte, mid) + fetch_window(http, mid + dt.timedelta(days=1), lte)
    for page in range(2, -(-count // 1000) + 1):  # one day over 1,000 (never seen)
        results += json.loads(http.get(records_url(gte, lte, page))).get("results") or []
    if len(results) != count:
        raise RuntimeError(f"{gte}: count {count} but {len(results)} records")
    return results


def weeks(start: dt.date, end: dt.date):
    d = start
    while d <= end:
        yield d, min(d + dt.timedelta(days=6), end)
        d += dt.timedelta(days=7)


def pull_records(http: Paced, raw_dir: str, start: dt.date, end: dt.date, *, reuse: bool):
    """Yield (window start, records). Raw windows are kept so a stopped build resumes."""
    os.makedirs(raw_dir, exist_ok=True)
    for gte, lte in weeks(start, end):
        path = os.path.join(raw_dir, f"{gte.isoformat()}_{lte.isoformat()}.json.gz")
        if reuse and os.path.exists(path):
            with gzip.open(path, "rb") as f:
                yield gte, json.load(f)
            continue
        recs = fetch_window(http, gte, lte)
        tmp = path + ".part"
        with gzip.open(tmp, "wb", compresslevel=5) as f:
            f.write(json.dumps(recs, separators=(",", ":")).encode())
        os.replace(tmp, path)
        yield gte, recs


_SLUG_DROP = {"and", "of", "the", "for", "in", "on", "to", "a", "an", "or"}


def _slug(text: str) -> str:
    """Fallback topic slug (the API drops small words: 'practice and procedure' -> 'practice-procedure')."""
    words = [w for w in re.split(r"[^a-z0-9]+", text.lower()) if w and w not in _SLUG_DROP]
    return "-".join(words)


def _is_correction(rec: dict) -> int:
    n = str(rec.get("document_number") or "")
    return int(bool(rec.get("correction_of")) or bool(re.match(r"^[CR]\d-", n, re.I)))


def upsert(db: sqlite3.Connection, rec: dict, topic_slugs: dict[str, str]) -> None:
    number = rec.get("document_number")
    pub = rec.get("publication_date")
    if not number or not pub:
        return
    blob = zlib.compress(json.dumps(rec, separators=(",", ":"), ensure_ascii=False).encode(), 6)
    eo = rec.get("executive_order_number")
    try:
        eo = int(eo) if eo not in (None, "") else None
    except (TypeError, ValueError):
        eo = None
    row = db.execute("SELECT id, json FROM docs WHERE number=?", (number,)).fetchone()
    vals = (pub, rec.get("type"), rec.get("comments_close_on"), rec.get("effective_on"),
            None if rec.get("significant") is None else int(bool(rec.get("significant"))),
            _is_correction(rec), eo, rec.get("subtype"), blob)
    if row is None:
        cur = db.execute(
            "INSERT INTO docs(number,pub,type,comments_close,effective,significant,correction,eo,subtype,json)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)", (number, *vals))
        doc_id = cur.lastrowid
        old = None
    else:
        doc_id = row[0]
        old = json.loads(zlib.decompress(row[1]))
        if old == rec:
            return
        db.execute("UPDATE docs SET pub=?,type=?,comments_close=?,effective=?,significant=?,correction=?,"
                   "eo=?,subtype=?,json=? WHERE id=?", (*vals, doc_id))
        for t in ("doc_agency", "doc_cfr", "doc_rin", "doc_topic"):
            db.execute(f"DELETE FROM {t} WHERE id=?", (doc_id,))
    db.executemany("INSERT INTO doc_agency VALUES(?,?)", [
        (doc_id, a["slug"]) for a in rec.get("agencies") or [] if isinstance(a, dict) and a.get("slug")])
    db.executemany("INSERT INTO doc_cfr VALUES(?,?,?)", [
        (doc_id, _int(c.get("title")), _int(c.get("part")))
        for c in rec.get("cfr_references") or [] if isinstance(c, dict)])
    db.executemany("INSERT INTO doc_rin VALUES(?,?)", [
        (doc_id, r) for r in rec.get("regulation_id_numbers") or [] if isinstance(r, str)])
    topic_rows = [(topic_slugs.get(t) or _slug(t), t) for t in rec.get("topics") or [] if isinstance(t, str)]
    db.executemany("INSERT INTO doc_topic VALUES(?,?)", [(doc_id, slug) for slug, _ in topic_rows])
    db.executemany("INSERT OR IGNORE INTO topics VALUES(?,?)", topic_rows)
    dockets = " ; ".join(d for d in rec.get("docket_ids") or [] if isinstance(d, str))
    old_dockets = None if old is None else " ; ".join(d for d in old.get("docket_ids") or [] if isinstance(d, str))
    if old is None or dockets != old_dockets:
        if old is not None:
            db.execute("DELETE FROM docket_fts WHERE rowid=?", (doc_id,))
        if dockets:
            db.execute("INSERT INTO docket_fts(rowid, docket) VALUES(?,?)", (doc_id, dockets))
    if old is None or (old.get("title"), old.get("abstract")) != (rec.get("title"), rec.get("abstract")):
        reindex(db, doc_id, rec, None if old is None else body_of(db, doc_id))


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def body_of(db: sqlite3.Connection, doc_id: int) -> str | None:
    row = db.execute("SELECT z FROM bodies WHERE id=?", (doc_id,)).fetchone()
    return zlib.decompress(row[0]).decode() if row else None


def reindex(db: sqlite3.Connection, doc_id: int, rec: dict, body: str | None) -> None:
    db.execute("DELETE FROM fts WHERE rowid=?", (doc_id,))
    db.execute("INSERT INTO fts(rowid,title,abstract,body) VALUES(?,?,?,?)",
               (doc_id, rec.get("title") or "", rec.get("abstract") or "", body or ""))


def set_body(db: sqlite3.Connection, number: str, text: str) -> bool:
    row = db.execute("SELECT id, json, has_text FROM docs WHERE number=?", (number,)).fetchone()
    if row is None:
        return False
    if row[2] == 1:
        return True  # already indexed; an issue's text does not change
    text = re.sub(r"[ \t\r\f\v]+", " ", text).strip()
    db.execute("INSERT OR REPLACE INTO bodies VALUES(?,?)", (row[0], zlib.compress(text.encode(), 6)))
    db.execute("UPDATE docs SET has_text=1 WHERE id=?", (row[0],))
    reindex(db, row[0], json.loads(zlib.decompress(row[1])), text)
    return True


# ---------------------------------------------------------------- full text

def govinfo_list(http: Paced, path: str) -> list[dict]:
    data = json.loads(http.get(f"{GOVINFO}/bulkdata/json/FR{path}", accept="application/json"))
    return data.get("files") or []


# Header and printing elements the Federal Register's own search leaves out
# (e.g. "Office of Federal Procurement Policy" in the agency lines).
_SKIP_TAGS = {"AGENCY", "SUBAGY", "AGY", "PRTPAGE", "FRDOC", "BILCOD", "GID", "CFR", "DEPDOC", "RIN"}


def _searchable_text(el: ET.Element):
    """Text of el without skipped elements (their tails are kept: they belong to the parent)."""
    if el.tag in _SKIP_TAGS:
        return
    if el.text and el.text.strip():
        yield el.text.strip()
    for child in el:
        yield from _searchable_text(child)
        if child.tail and child.tail.strip():
            yield child.tail.strip()


def issue_documents(xml_bytes: bytes):
    """Yield (document number, text) for each document in one issue's XML."""
    stack: list[ET.Element] = []
    for event, el in ET.iterparse(io.BytesIO(xml_bytes), events=("start", "end")):
        if event == "start":
            stack.append(el)
            continue
        stack.pop()
        if el.tag not in _DOC_TAGS:
            continue
        frdoc = el.find("FRDOC")
        if frdoc is None:
            frdoc = el.find(".//FRDOC")
        if frdoc is None:
            continue
        m = _FRDOC_RE.search("".join(frdoc.itertext()))
        if m:
            yield m.group(1).upper(), " ".join(_searchable_text(el))
        el.clear()


def load_issue(db: sqlite3.Connection, xml_bytes: bytes) -> tuple[int, int]:
    found = matched = 0
    try:
        for number, text in issue_documents(xml_bytes):
            found += 1
            matched += set_body(db, number, text)
    except ET.ParseError as e:
        log(f"  unreadable issue XML ({e}); skipped")
    return found, matched


def load_month_zip(db: sqlite3.Connection, path: str) -> tuple[int, int]:
    found = matched = 0
    with zipfile.ZipFile(path) as z:
        for name in sorted(z.namelist()):
            if name.lower().endswith(".xml"):
                f, m = load_issue(db, z.read(name))
                found += f
                matched += m
    return found, matched


def text_from_govinfo(db, http: Paced, raw_dir: str, start_year: int, end: dt.date, *, months: int | None = None):
    """Load full text: monthly zips for finished months, daily files for the current one."""
    os.makedirs(raw_dir, exist_ok=True)
    total_found = total_matched = 0
    years = sorted(int(f["name"]) for f in govinfo_list(http, "") if str(f.get("name", "")).isdigit())
    todo = [(y, m) for y in years if start_year <= y <= end.year for m in range(1, 13)
            if dt.date(y, m, 1) <= end]
    if months is not None:
        todo = todo[-months:]
    for y, m in todo:
        month_zip = f"FR-{y}-{m:02d}.zip"
        current_month = (y, m) == (end.year, end.month)
        on_disk = not current_month and os.path.exists(os.path.join(raw_dir, month_zip))
        files = {month_zip: {}} if on_disk else {f["name"]: f for f in govinfo_list(http, f"/{y}/{m:02d}")}
        if month_zip in files and not current_month:
            dest = os.path.join(raw_dir, month_zip)
            if not os.path.exists(dest):
                tmp = dest + ".part"
                with open(tmp, "wb") as f:
                    f.write(http.get(files[month_zip]["link"], timeout=600))
                os.replace(tmp, dest)
            found, matched = load_month_zip(db, dest)
        else:
            found = matched = 0
            for name in sorted(n for n in files if n.endswith(".xml")):
                dest = os.path.join(raw_dir, name)
                if not os.path.exists(dest):
                    data = http.get(files[name]["link"], timeout=300)
                    with open(dest + ".part", "wb") as f:
                        f.write(data)
                    os.replace(dest + ".part", dest)
                with open(dest, "rb") as f:
                    fo, ma = load_issue(db, f.read())
                found += fo
                matched += ma
        db.commit()
        total_found += found
        total_matched += matched
        log(f"text {y}-{m:02d}: {matched}/{found} documents matched")
    return total_found, total_matched


def text_coverage(db: sqlite3.Connection) -> dict[str, float]:
    return {y: round(t / n, 4) for y, n, t in db.execute(
        "SELECT substr(pub,1,4), count(*), sum(has_text) FROM docs GROUP BY 1")}


# ---------------------------------------------------------------- manifest

def read_manifest(data: str) -> dict:
    try:
        with open(os.path.join(data, "manifest.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_manifest(data: str, **changes) -> None:
    m = read_manifest(data)
    m.update(changes)
    fd, tmp = tempfile.mkstemp(dir=data, prefix=".manifest.")
    with os.fdopen(fd, "w") as f:
        json.dump(m, f, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, os.path.join(data, "manifest.json"))


def set_meta(db: sqlite3.Connection, **kv) -> None:
    db.executemany("INSERT OR REPLACE INTO meta VALUES(?,?)", [(k, str(v)) for k, v in kv.items()])


def open_db(path: str) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=600)  # several writers (refresh, backfill) take turns
    db.execute("PRAGMA journal_mode=DELETE")  # readers mount the folder read-only
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA cache_size=-262144")
    db.executescript(SCHEMA)
    return db


def load_topics(db: sqlite3.Connection, http: Paced) -> dict[str, str]:
    """Topic name -> slug, from the API's own topic facet over everything."""
    data = json.loads(http.get(f"{API}/documents/facets/topic?conditions%5Bpublication_date%5D%5Bgte%5D=1994-01-01"))
    pairs = {v["name"]: k for k, v in data.items() if isinstance(v, dict) and v.get("name")}
    db.execute("DELETE FROM topics")
    db.executemany("INSERT OR REPLACE INTO topics VALUES(?,?)", [(s, n) for n, s in pairs.items()])
    return pairs


def topic_map(db: sqlite3.Connection) -> dict[str, str]:
    return {n: s for s, n in db.execute("SELECT slug, name FROM topics")}


def eastern_today() -> dt.date:
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=5)).date()


# ---------------------------------------------------------------- commands

def cmd_build(a) -> None:
    http = pacer(a)
    stamp = time.strftime("%Y%m%d%H%M")
    folder = os.path.join(a.data, f"copy-{stamp}")
    os.makedirs(folder)
    db = open_db(os.path.join(folder, "copy.sqlite"))
    # A new copy nobody reads yet: a crash means building again, so skip the syncs.
    db.execute("PRAGMA journal_mode=MEMORY")
    db.execute("PRAGMA synchronous=OFF")
    topics = load_topics(db, http)
    end = eastern_today()
    n = 0
    start = dt.date.fromisoformat(a.start)
    for gte, recs in pull_records(http, os.path.join(a.data, "raw", "api"), start, end, reuse=True):
        for rec in recs:
            upsert(db, rec, topics)
        n += len(recs)
        db.commit()
        if gte.month == 1 and gte.day <= 7:
            log(f"records through {gte.year}: {n}")
    log(f"records: {n}")
    text_from_govinfo(db, http, os.path.join(a.data, "raw", "govinfo"), max(FIRST_TEXT_YEAR, start.year), end,
                      months=None if start == FIRST_DAY else (end.year - start.year) * 12 + end.month - start.month + 1)
    finish(db, a.data, folder, full=True)
    db.execute("INSERT INTO fts(fts) VALUES('optimize')")
    db.execute("ANALYZE")
    db.commit()
    db.execute("PRAGMA journal_mode=DELETE")
    db.close()
    os.sync()
    snapshots(a.data, http, agencies=True)
    write_manifest(a.data, copy=os.path.basename(folder))
    log(f"live copy is now {os.path.basename(folder)}")


def finish(db, data: str, folder: str, *, full: bool) -> None:
    newest = db.execute("SELECT max(pub) FROM docs").fetchone()[0]
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    kv = {"data_date": newest, "refreshed_at": now, "text_coverage": json.dumps(text_coverage(db))}
    if full:
        kv["full_refresh_at"] = now
    set_meta(db, **kv)
    db.commit()


def live_db_path(data: str) -> str:
    name = read_manifest(data).get("copy")
    if not name:
        sys.exit("no live copy in manifest.json; run build first")
    return os.path.join(data, name, "copy.sqlite")


def cmd_refresh(a) -> None:
    with writer_lock(a.data, a.lock_wait) as held:
        if not held:
            log(f"refresh skipped: another writer (the nightly --full run?) has held {a.data}/.writer.lock "
                f"for over {a.lock_wait:.0f}s")
            return
        _refresh(a)


def _refresh(a) -> None:
    http = pacer(a)
    db = open_db(live_db_path(a.data))
    end = eastern_today()
    topics = load_topics(db, http) if a.full else topic_map(db)
    start = FIRST_DAY if a.full else end - dt.timedelta(days=a.days)
    n = 0
    for _gte, recs in pull_records(http, os.path.join(a.data, "raw", "refresh"), start, end, reuse=False):
        for rec in recs:
            upsert(db, rec, topics)
        n += len(recs)
        db.commit()  # short write transactions: readers wait at most a moment
    log(f"records re-read: {n}")
    missing = db.execute("SELECT count(*) FROM docs WHERE has_text=0 AND pub>=?",
                         ((end - dt.timedelta(days=45)).isoformat(),)).fetchone()[0]
    if missing:
        text_from_govinfo(db, http, os.path.join(a.data, "raw", "govinfo"), FIRST_TEXT_YEAR, end, months=2)
    finish(db, a.data, os.path.dirname(live_db_path(a.data)), full=a.full)
    db.close()
    for f in os.listdir(os.path.join(a.data, "raw", "refresh")):
        os.remove(os.path.join(a.data, "raw", "refresh", f))
    if a.agencies:
        snapshots(a.data, http, agencies=True)


def snapshots(data: str, http: Paced, *, agencies: bool) -> None:
    snap = os.path.join(data, "snapshots")
    os.makedirs(snap, exist_ok=True)
    targets = [("public-inspection.json", f"{API}/public-inspection-documents/current.json", dict)]
    if agencies:
        targets.append(("agencies.json", f"{API}/agencies.json", list))
    for name, url, kind in targets:
        body = http.get(url)
        parsed = json.loads(body)
        if not isinstance(parsed, kind):
            raise RuntimeError(f"{name}: unexpected answer")
        wrapped = {"saved_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "answer": parsed}
        fd, tmp = tempfile.mkstemp(dir=snap, prefix=f".{name}.")
        with os.fdopen(fd, "w") as f:
            json.dump(wrapped, f, separators=(",", ":"))
        os.chmod(tmp, 0o644)
        os.replace(tmp, os.path.join(snap, name))


def cmd_download_text(a) -> None:
    """Download govinfo's monthly issue files only (no database), so a build can run alongside it."""
    http = pacer(a)
    raw = os.path.join(a.data, "raw", "govinfo")
    os.makedirs(raw, exist_ok=True)
    end = eastern_today()
    years = sorted(int(f["name"]) for f in govinfo_list(http, "") if str(f.get("name", "")).isdigit())
    for y in years:
        for m in range(1, 13):
            if not (FIRST_TEXT_YEAR <= y and dt.date(y, m, 1) <= end) or (y, m) == (end.year, end.month):
                continue
            name = f"FR-{y}-{m:02d}.zip"
            dest = os.path.join(raw, name)
            if os.path.exists(dest):
                continue
            files = {f["name"]: f for f in govinfo_list(http, f"/{y}/{m:02d}")}
            if name not in files:
                log(f"{name}: not listed")
                continue
            data = http.get(files[name]["link"], timeout=900)
            with open(dest + ".part", "wb") as f:
                f.write(data)
            os.replace(dest + ".part", dest)
            log(f"{name}: {len(data) / 1e6:.1f} MB")


def cmd_snapshots(a) -> None:
    snapshots(a.data, pacer(a), agencies=a.agencies)


def cmd_backfill(a) -> None:
    """Full text for documents govinfo's bulk files do not cover (before 2000, a few later).

    One document per turn on the writer lock (fetch and write), then a pause of --pace seconds
    outside it, so a refresh waiting for the lock gets it within moments and the two never
    fetch at the same time.
    """
    http = pacer(a)
    with writer_lock(a.data, None):
        db = open_db(live_db_path(a.data))
        rows = db.execute("SELECT number, json FROM docs WHERE has_text=0 AND pub<? ORDER BY pub DESC LIMIT ?",
                          (a.before, a.limit)).fetchall()
    done = gone = 0
    deadline = time.monotonic() + a.hours * 3600
    try:
        for number, blob in rows:
            if time.monotonic() > deadline:
                break
            with writer_lock(a.data, None):
                if db.execute("SELECT has_text FROM docs WHERE number=?", (number,)).fetchone() != (0,):
                    continue  # a refresh filled it meanwhile
                url = json.loads(zlib.decompress(blob)).get("raw_text_url")
                text = ""
                if url:
                    try:
                        text = http.get(url, timeout=120).decode("utf-8", "replace")
                    except urllib.error.HTTPError as e:
                        if e.code != 404:
                            raise
                if not text:
                    gone += 1
                    db.execute("UPDATE docs SET has_text=2 WHERE number=?", (number,))  # 2 = no text exists
                else:
                    set_body(db, number, re.sub(r"<[^>]+>", " ", text))
                    done += 1
                db.commit()  # one document per write, so a refresh never waits long
            time.sleep(a.pace)
    finally:
        with writer_lock(a.data, None):
            set_meta(db, text_coverage=json.dumps(text_coverage(db)))
            db.commit()
        log(f"backfill: {done} texts added, {gone} without text")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data", required=True, help="copy folder (manifest.json lives here)")
    p.add_argument("--pace", type=float, default=2.0, help="seconds between calls to one host")
    sub = p.add_subparsers(dest="cmd", required=True)
    bl = sub.add_parser("build")
    bl.add_argument("--start", default=FIRST_DAY.isoformat(), help="first publication date (testing)")
    bl.set_defaults(fn=cmd_build)
    r = sub.add_parser("refresh")
    r.add_argument("--days", type=int, default=120)
    r.add_argument("--full", action="store_true")
    r.add_argument("--agencies", action="store_true")
    r.add_argument("--lock-wait", type=float, default=600,
                   help="seconds to wait for the writer lock before skipping (exit 0)")
    r.set_defaults(fn=cmd_refresh)
    s = sub.add_parser("snapshots")
    s.add_argument("--agencies", action="store_true")
    s.set_defaults(fn=cmd_snapshots)
    sub.add_parser("download-text").set_defaults(fn=cmd_download_text)
    b = sub.add_parser("backfill")
    b.add_argument("--before", default=f"{FIRST_TEXT_YEAR}-01-01")
    b.add_argument("--limit", type=int, default=1_000_000)
    b.add_argument("--hours", type=float, default=20)
    b.set_defaults(fn=cmd_backfill)
    a = p.parse_args()
    try:
        a.fn(a)
    except Blocked as e:
        log(str(e))
        sys.exit(EX_TEMPFAIL if e.ours else 0)


if __name__ == "__main__":
    main()
