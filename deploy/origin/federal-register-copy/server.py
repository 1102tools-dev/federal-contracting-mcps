"""Read-only query service over the origin server's Federal Register copy.

POST /answer {"url": "<Federal Register API URL>", "stale_ok": false}
  -> {"answer": <the API's JSON>, "data_date": "YYYY-MM-DD"}   answered from the copy
  -> {"pass": "<reason>"}                                      ask the live API instead
GET /health -> copy status (no arguments, addresses or user ids are ever logged)

Answers keep the API's JSON shape. Anything this service does not understand,
cannot answer completely, or that a stale copy might answer wrong is a pass.
`stale_ok` (sent only after the live API has failed) accepts an old copy.
"""
from __future__ import annotations

import base64
import calendar
import contextlib
import datetime as dt
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import zlib

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

DATA = os.environ.get("FEDERAL_REGISTER_COPY_DIR", "/data")
API = "https://www.federalregister.gov/api/v1"
PREFIX = "/api/v1"
FRESH_SECONDS = 3 * 3600          # records refreshed within this long count as current
PI_FRESH_SECONDS = 15 * 60        # public inspection snapshot
AGENCIES_FRESH_SECONDS = 3 * 86400
COUNT_CAP = 10_000
MAX_PAGE = 50
MIN_TEXT_COVERAGE = 0.98

TYPES = {"RULE": "Rule", "PRORULE": "Proposed Rule", "NOTICE": "Notice", "PRESDOCU": "Presidential Document"}
TYPE_CODES = {v: k for k, v in TYPES.items()}
FIELDS = {
    "abstract", "action", "agencies", "body_html_url", "cfr_references", "citation", "comment_url",
    "comments_close_on", "correction_of", "corrections", "dates", "disposition_notes", "docket_ids",
    "dockets", "document_number", "effective_on", "end_page", "executive_order_notes",
    "executive_order_number", "full_text_xml_url", "html_url", "images", "images_metadata", "json_url",
    "mods_url", "not_received_for_publication", "page_length", "page_views", "pdf_url",
    "presidential_document_number", "proclamation_number", "public_inspection_pdf_url",
    "publication_date", "raw_text_url", "regulation_id_number_info", "regulation_id_numbers",
    "regulations_dot_gov_info", "regulations_dot_gov_url", "significant", "signing_date", "start_page",
    "subtype", "title", "toc_doc", "toc_subject", "topics", "type", "volume",
}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DOCNUM_RE = re.compile(r"^[A-Za-z0-9-]{3,40}$")


class Pass(Exception):
    pass


# ---------------------------------------------------------------- state

_local = threading.local()
_state_lock = threading.Lock()
_state = {"checked": 0.0, "manifest": {}, "meta": {}, "agencies": None, "agencies_mtime": 0.0}


def _manifest() -> dict:
    with _state_lock:
        if time.monotonic() - _state["checked"] > 5:
            try:
                with open(os.path.join(DATA, "manifest.json")) as f:
                    _state["manifest"] = json.load(f)
            except (OSError, ValueError):
                _state["manifest"] = {}
            _state["checked"] = time.monotonic()
        return _state["manifest"]


def _db() -> sqlite3.Connection:
    name = _manifest().get("copy")
    if not name:
        raise Pass("no copy")
    conn = getattr(_local, "conn", None)
    if conn is None or getattr(_local, "name", None) != name:
        if conn is not None:
            conn.close()
        path = os.path.join(DATA, name, "copy.sqlite")
        if not os.path.exists(path):
            raise Pass("no copy")
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5, check_same_thread=False)
        conn.execute("PRAGMA cache_size=-65536")
        conn.execute("PRAGMA mmap_size=1073741824")
        _local.conn, _local.name = conn, name
    return conn


def _has_slim(db: sqlite3.Connection) -> bool:
    """True when this copy has the slim index (copies built before it do not)."""
    name = getattr(_local, "name", None)
    if getattr(_local, "slim_for", None) != name:
        _local.slim = db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='docs_slim'").fetchone() is not None
        _local.slim_for = name
    return _local.slim


def _meta(db: sqlite3.Connection) -> dict:
    return dict(db.execute("SELECT key, value FROM meta").fetchall())


def _age(stamp: str | None) -> float:
    if not stamp:
        return float("inf")
    try:
        t = dt.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return float("inf")
    return (dt.datetime.now(dt.timezone.utc) - t).total_seconds()


def _snapshot(name: str) -> dict | None:
    try:
        with open(os.path.join(DATA, "snapshots", name)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _agencies() -> dict[str, str]:
    """slug -> name from the saved agency list (re-read when it changes)."""
    path = os.path.join(DATA, "snapshots", "agencies.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        raise Pass("no agency list")
    with _state_lock:
        if _state["agencies"] is None or mtime != _state["agencies_mtime"]:
            snap = _snapshot("agencies.json") or {}
            _state["agencies"] = {a["slug"]: a.get("name") or a["slug"] for a in snap.get("answer") or []
                                  if isinstance(a, dict) and a.get("slug")}
            _state["agencies_mtime"] = mtime
        return _state["agencies"]


def _eastern_today() -> dt.date:
    now = dt.datetime.now(dt.timezone.utc)
    y = now.year
    # US Eastern: DST from 2nd Sunday of March 07:00 UTC to 1st Sunday of November 06:00 UTC.
    def nth_sunday(month: int, n: int) -> int:
        days = [d for d in range(1, 32) if _valid(y, month, d) and dt.date(y, month, d).weekday() == 6]
        return days[n - 1]
    start = dt.datetime(y, 3, nth_sunday(3, 2), 7, tzinfo=dt.timezone.utc)
    end = dt.datetime(y, 11, nth_sunday(11, 1), 6, tzinfo=dt.timezone.utc)
    return (now - dt.timedelta(hours=4 if start <= now < end else 5)).date()


def _valid(y: int, m: int, d: int) -> bool:
    try:
        dt.date(y, m, d)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------- documents

def _doc(db: sqlite3.Connection, number: str) -> dict | None:
    row = db.execute("SELECT json FROM docs WHERE number=?", (number,)).fetchone()
    return json.loads(zlib.decompress(row[0])) if row else None


def _rows_json(db: sqlite3.Connection, ids: list[int]) -> list[bytes]:
    """The stored JSON of these documents, in the order given (one read of the wide rows)."""
    if not ids:
        return []
    found = dict(db.execute(f"SELECT id, json FROM docs WHERE id IN ({','.join('?' * len(ids))})", ids))
    return [found[i] for i in ids if i in found]


def answer_documents(db, numbers_part: str, query: list[tuple[str, str]]) -> dict:
    if query:
        raise Pass("document fields")
    numbers = numbers_part.split(",")
    if not numbers or not all(_DOCNUM_RE.match(n) for n in numbers):
        raise Pass("document number")
    if len(numbers) == 1:
        doc = _doc(db, numbers[0])
        if doc is None:
            raise Pass("not in copy")
        return doc
    results, seen, missing = [], set(), []
    for n in numbers:
        if n.upper() in seen:
            continue
        seen.add(n.upper())
        doc = _doc(db, n)
        if doc is None:
            missing.append(n)
        else:
            results.append(doc)
    if missing:
        raise Pass("not in copy")  # the live API decides what does not exist
    return {"count": len(results), "results": results}


# ---------------------------------------------------------------- search

_ALLOWED_SEARCH = {
    "conditions[agencies][]", "conditions[type][]", "conditions[term]", "conditions[docket_id]",
    "conditions[regulation_id_number]", "conditions[publication_date][gte]",
    "conditions[publication_date][lte]", "conditions[publication_date][is]",
    "conditions[comment_date][gte]", "conditions[comment_date][lte]",
    "conditions[effective_date][gte]", "conditions[effective_date][lte]", "conditions[correction]",
    "conditions[significant]", "conditions[cfr][title]", "conditions[cfr][part]",
    "conditions[presidential_document_type][]", "conditions[executive_order_numbers][]",
    "fields[]", "per_page", "page", "order",
}
_FACET_ALLOWED = {
    "conditions[agencies][]", "conditions[type][]", "conditions[term]",
    "conditions[publication_date][gte]", "conditions[publication_date][lte]",
    "conditions[cfr][title]", "conditions[cfr][part]", "conditions[presidential_document_type][]",
}


def fts_query(term: str) -> str:
    """The Federal Register's search syntax as an FTS5 query: words AND'ed,
    "quoted phrases", a|b alternatives, -excluded, trailing * prefix."""
    must, must_not = [], []
    for neg, phrase, word in re.findall(r'(-?)(?:"([^"]*)"|(\S+))', term):
        if phrase:
            words = re.findall(r"[\w]+", phrase, re.UNICODE)
            if not words:
                continue
            clause = '"' + " ".join(words) + '"'
        else:
            alts = []
            for alt in word.split("|"):
                prefix = alt.endswith("*")
                words = re.findall(r"[\w]+", alt, re.UNICODE)
                if not words:
                    continue
                q = '"' + " ".join(words) + '"'
                alts.append(q + ("*" if prefix and len(words) == 1 else ""))
            if not alts:
                continue
            clause = alts[0] if len(alts) == 1 else "(" + " OR ".join(alts) + ")"
        (must_not if neg else must).append(clause)
    if not must:
        raise Pass("term")
    q = " AND ".join(must)
    for clause in must_not:
        q += " NOT " + clause
    return q


def _date(v: str) -> str:
    if not _DATE_RE.match(v) or not _valid(*map(int, v.split("-"))):
        raise Pass("date")
    return v


class Filters:
    def __init__(self, db, query: list[tuple[str, str]], allowed: set[str], meta: dict, stale_ok: bool):
        self.db = db
        self.where: list[str] = []
        self.args: list = []
        self.term: str | None = None
        self.pub_gte: str | None = None
        self.pub_lte: str | None = None
        self.by_id = False  # a filter that names documents by id (agency, docket, RIN, CFR)
        multi: dict[str, list[str]] = {}
        single: dict[str, str] = {}
        for k, v in query:
            if k not in allowed:
                raise Pass(f"parameter {k}")
            if k.endswith("[]"):
                multi.setdefault(k, []).append(v)
            elif k in single:
                raise Pass("repeated parameter")
            else:
                single[k] = v
        self.multi, self.single = multi, single
        c = "conditions"
        if f"{c}[agencies][]" in multi:
            known = _agencies()
            slugs = multi[f"{c}[agencies][]"]
            if any(s not in known for s in slugs):
                raise Pass("unknown agency")  # the live API answers with its own error
            self.by_id = True
            self.where.append(f"d.id IN (SELECT id FROM doc_agency WHERE slug IN ({','.join('?' * len(slugs))}))")
            self.args += slugs
        if f"{c}[type][]" in multi:
            codes = multi[f"{c}[type][]"]
            if any(t not in TYPES for t in codes):
                raise Pass("type")
            self.where.append(f"d.type IN ({','.join('?' * len(codes))})")
            self.args += [TYPES[t] for t in codes]
        term = single.get(f"{c}[term]")
        if term is not None and term.strip():
            self.term = fts_query(term)
        if f"{c}[docket_id]" in single:
            words = re.findall(r"\w+", single[f"{c}[docket_id]"])
            if not words:
                raise Pass("docket")
            self.by_id = True
            self.where.append("d.id IN (SELECT rowid FROM docket_fts WHERE docket_fts MATCH ?)")
            self.args.append('"' + " ".join(words) + '"')
        if f"{c}[regulation_id_number]" in single:
            self.by_id = True
            self.where.append("d.id IN (SELECT id FROM doc_rin WHERE rin=?)")
            self.args.append(single[f"{c}[regulation_id_number]"].strip())
        for key, col in (("publication_date", "d.pub"), ("comment_date", "d.comments_close"),
                         ("effective_date", "d.effective")):
            for op, sql in (("gte", ">="), ("lte", "<="), ("is", "=")):
                v = single.get(f"{c}[{key}][{op}]")
                if v is None:
                    continue
                v = _date(v)
                self.where.append(f"{col} {sql} ?")
                self.args.append(v)
                if key == "publication_date":
                    if op in ("gte", "is"):
                        self.pub_gte = max(self.pub_gte or v, v)
                    if op in ("lte", "is"):
                        self.pub_lte = min(self.pub_lte or v, v)
        for key, col in (("correction", "d.correction"), ("significant", "d.significant")):
            v = single.get(f"{c}[{key}]")
            if v is None:
                continue
            if v not in ("0", "1"):
                raise Pass(key)
            self.where.append(f"{col} = 1" if v == "1" else f"{col} IS NOT 1")
        if f"{c}[cfr][title]" in single:
            try:
                title = int(single[f"{c}[cfr][title]"])
                part = int(single[f"{c}[cfr][part]"]) if f"{c}[cfr][part]" in single else None
            except ValueError:
                raise Pass("cfr")
            if part is None:
                self.by_id = True
                self.where.append("d.id IN (SELECT id FROM doc_cfr WHERE title=?)")
                self.args.append(title)
            else:
                self.by_id = True
                self.where.append("d.id IN (SELECT id FROM doc_cfr WHERE title=? AND part=?)")
                self.args += [title, part]
        elif f"{c}[cfr][part]" in single:
            raise Pass("cfr part without title")
        if f"{c}[presidential_document_type][]" in multi:
            kinds = multi[f"{c}[presidential_document_type][]"]
            self.where.append("d.type='Presidential Document' AND "
                              f"lower(replace(d.subtype,' ','_')) IN ({','.join('?' * len(kinds))})")
            self.args += [k.lower() for k in kinds]
        if f"{c}[executive_order_numbers][]" in multi:
            try:
                eos = [int(x) for x in multi[f"{c}[executive_order_numbers][]"]]
            except ValueError:
                raise Pass("eo")
            self.where.append(f"d.eo IN ({','.join('?' * len(eos))})")
            self.args += eos
        self._check_currency(meta, stale_ok)

    def _check_currency(self, meta: dict, stale_ok: bool) -> None:
        if self.term:
            coverage = json.loads(meta.get("text_coverage") or "{}")
            first = int((self.pub_gte or "1994")[:4])
            last = int((self.pub_lte or _eastern_today().isoformat())[:4])
            if any(coverage.get(str(y), 0) < MIN_TEXT_COVERAGE for y in range(first, last + 1)):
                if not stale_ok:
                    raise Pass("full text not loaded for those years")
        if stale_ok or _age(meta.get("refreshed_at")) < FRESH_SECONDS:
            return
        if self.pub_lte is None or self.pub_lte > (meta.get("data_date") or ""):
            raise Pass("copy not current")

    def sql(self) -> tuple[str, str, list]:
        """(FROM clause, WHERE clause, args)."""
        # Documents picked by id (or by the text index) are read from the slim index, never
        # the wide rows; SQLite would otherwise look each one up in the table itself.
        docs = "docs d INDEXED BY docs_slim" if (self.by_id or self.term) and _has_slim(self.db) else "docs d"
        frm = docs
        where = list(self.where)
        args = list(self.args)
        if self.term:
            frm = f"fts JOIN {docs} ON d.id = fts.rowid"
            where.insert(0, "fts MATCH ?")
            args.insert(0, self.term)
        return frm, (" WHERE " + " AND ".join(where)) if where else "", args


def _listing(items: list[str], word: str = "or") -> str:
    if len(items) <= 2:
        return f" {word} ".join(items)
    return ", ".join(items[:-1]) + ", and " + items[-1]


def _us(day: str) -> str:
    return f"{day[5:7]}/{day[8:10]}/{day[:4]}"


def _range(single: dict, key: str) -> str | None:
    c = f"conditions[{key}]"
    is_, gte, lte = single.get(f"{c}[is]"), single.get(f"{c}[gte]"), single.get(f"{c}[lte]")
    if is_:
        return f"on {_us(is_)}"
    if gte and lte:
        return f"from {_us(gte)} to {_us(lte)}"
    if gte:
        return f"on or after {_us(gte)}"
    if lte:
        return f"on or before {_us(lte)}"
    return None


def _rin_title(db, rin: str) -> str:
    row = db.execute("SELECT d.json FROM doc_rin r JOIN docs d ON d.id = r.id WHERE r.rin=? LIMIT 1", (rin,)).fetchone()
    if not row:
        return ""
    info = (json.loads(zlib.decompress(row[0])).get("regulation_id_number_info") or {}).get(rin) or {}
    return info.get("title") or "" if isinstance(info, dict) else ""


def _describe(db, f: Filters) -> str:
    """The API's own sentence for a search (same clauses, same order)."""
    s, m, c = f.single, f.multi, "conditions"
    parts = []
    term = s.get(f"{c}[term]", "").strip()
    if term:
        parts.append(f"matching '{term}'")
    if (r := _range(s, "publication_date")):
        parts.append(f"published {r}")
    if (r := _range(s, "effective_date")):
        parts.append(f"with an effective date {r}")
    if (r := _range(s, "comment_date")):
        parts.append(f"with a comment closing date {r}")
    if f"{c}[agencies][]" in m:
        known = _agencies()
        parts.append("from " + _listing([known.get(x, x) for x in m[f"{c}[agencies][]"]]))
    if f"{c}[type][]" in m:
        parts.append("of type " + _listing([TYPES[t] for t in m[f"{c}[type][]"]]))
    if f"{c}[presidential_document_type][]" in m:
        kinds = [k.replace("_", " ").title() for k in m[f"{c}[presidential_document_type][]"]]
        parts.append("of presidential document type " + _listing(kinds))
    if f"{c}[docket_id]" in s:
        parts.append(f"filed under agency docket {s[f'{c}[docket_id]']}")
    if f"{c}[regulation_id_number]" in s:
        rin = s[f"{c}[regulation_id_number]"]
        parts.append(f"associated with RIN {rin} - {_rin_title(db, rin)}")
    if f"{c}[cfr][title]" in s:
        parts.append(f"affecting {s[f'{c}[cfr][title]']} CFR {s.get(f'{c}[cfr][part]', '')}")
    if f"{c}[significant]" in s:
        parts.append("whose Associated Unified Agenda Deemed Significant Under EO 12866")
    if not parts:
        return "All Documents"
    return "Documents " + _listing(parts, "and")


def _page_url(query: list[tuple[str, str]], page: int, cursor: str | None) -> str:
    q = [(k, v) for k, v in query if k not in ("page", "format", "search_after_cursor")]
    q += [("format", "json"), ("page", str(page))]
    if cursor:
        q.append(("search_after_cursor", cursor))
    q.sort(key=lambda kv: kv[0])  # stable: repeated keys keep their order
    return f"{API}/documents?" + urllib.parse.urlencode(q)


def _cursor(doc: dict) -> str:
    day = dt.date.fromisoformat(doc["publication_date"])
    ms = calendar.timegm(day.timetuple()) * 1000
    raw = json.dumps([ms, doc["document_number"]], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def answer_search(db, query, meta, stale_ok) -> dict:
    f = Filters(db, query, _ALLOWED_SEARCH, meta, stale_ok)
    fields = f.multi.get("fields[]")
    if not fields or any(x not in FIELDS for x in fields):
        raise Pass("fields")
    try:
        per_page = int(f.single.get("per_page", "20"))
        page = int(f.single.get("page", "1"))
    except ValueError:
        raise Pass("paging")
    asked_per_page = per_page  # the API serves exactly per_page, 1 included (checked 2026-12-19)
    if not 1 <= per_page <= 1000 or page < 1:
        raise Pass("paging")
    if page > MAX_PAGE:
        page = 1  # the API serves page 1 for any later page
    if page * per_page > COUNT_CAP:
        raise Pass("past the API's paging limit")
    order = f.single.get("order", "relevance" if f.term else "newest")
    frm, where, args = f.sql()
    if order not in ("newest", "oldest", "relevance"):
        raise Pass("order")
    total = db.execute(f"SELECT count(*) FROM (SELECT 1 FROM {frm}{where} LIMIT {COUNT_CAP})", args).fetchone()[0]
    # Under the count cap the count above already walked every match through the
    # filters' own indexes; sorting those few is cheaper than walking the date
    # index from one end until enough match ("+" keeps the date index out of it).
    # A search matching 10,000 or more walks the date index and stops early.
    pub = "+d.pub" if total < COUNT_CAP or f.by_id or f.term else "d.pub"
    if order == "relevance" and f.term:
        order_sql = "bm25(fts, 10.0, 5.0, 1.0), d.pub DESC"
    elif order == "oldest":
        order_sql = f"{pub} ASC, d.number ASC"
    else:
        order_sql = f"{pub} DESC, d.number DESC"
    ids = [r[0] for r in db.execute(f"SELECT d.id FROM {frm}{where} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                                    args + [per_page, (page - 1) * per_page])]
    rows = _rows_json(db, ids)
    results = []
    for blob in rows:
        doc = json.loads(zlib.decompress(blob))
        results.append({k: doc.get(k) for k in fields})
    out: dict = {"description": _describe(db, f), "count": total}
    if total == 0:
        return out
    total_pages = -(-total // asked_per_page)
    out["total_pages"] = total_pages
    if page < total_pages and results:
        cursor = None
        if order in ("newest", "oldest") and not f.term:
            last = json.loads(zlib.decompress(rows[-1]))
            cursor = _cursor(last)
        out["next_page_url"] = _page_url(query, page + 1, cursor)
    if page > 1:
        out["previous_page_url"] = _page_url(query, page - 1, None)
    out["results"] = results
    return out


# ---------------------------------------------------------------- facets

_MONTHS = list(calendar.month_name)


def _add_months(d: dt.date, n: int) -> dt.date:
    y, m = divmod(d.month - 1 + n, 12)
    y += d.year
    return dt.date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def _buckets(facet: str, start: dt.date, end: dt.date) -> list[tuple[dt.date, str]]:
    out = []
    if facet == "daily":
        d = start
        while d <= end:
            out.append((d, f"{d.month:02d}/{d.day:02d}/{d.year}"))
            d += dt.timedelta(days=1)
    elif facet == "weekly":
        d = start - dt.timedelta(days=start.weekday())
        while d <= end:
            out.append((d, f"{d.year} Week {int(d.strftime('%W'))}"))
            d += dt.timedelta(days=7)
    elif facet == "monthly":
        k = 0
        while (d := _add_months(start, k)) <= end:
            out.append((d, f"{_MONTHS[d.month]} {d.year}"))
            k += 1
    elif facet == "quarterly":
        d = dt.date(start.year, 3 * ((start.month - 1) // 3) + 1, 1)
        while d <= end:
            out.append((d, f"Q{(d.month - 1) // 3 + 1} {d.year}"))
            d = _add_months(d, 3)
    elif facet == "yearly":
        d = dt.date(start.year, 1, 1)
        while d <= end:
            out.append((d, str(d.year)))
            d = dt.date(d.year + 1, 1, 1)
    return out


def answer_facet(db, facet: str, query, meta, stale_ok) -> dict:
    f = Filters(db, query, _FACET_ALLOWED, meta, stale_ok)
    frm, where, args = f.sql()
    sub = f"SELECT d.id AS id, d.pub AS pub, d.type AS type FROM {frm}{where}"
    if facet == "type":
        rows = db.execute(f"SELECT type, count(*) c FROM ({sub}) GROUP BY type ORDER BY c DESC, type", args)
        return {TYPE_CODES.get(t, t): {"count": c, "name": t} for t, c in rows if t}
    if facet == "agency":
        names = _agencies()
        rows = db.execute(f"SELECT a.slug, count(*) c FROM ({sub}) s JOIN doc_agency a ON a.id = s.id "
                          "GROUP BY a.slug ORDER BY c DESC, a.slug", args)
        return {s: {"count": c, "name": names.get(s, s)} for s, c in rows}
    if facet == "topic":
        rows = db.execute(f"SELECT t.slug, count(*) c, (SELECT name FROM topics WHERE slug=t.slug) "
                          f"FROM ({sub}) s JOIN doc_topic t ON t.id = s.id "
                          "GROUP BY t.slug ORDER BY c DESC, t.slug", args)
        return {s: {"count": c, "name": n or s} for s, c, n in rows}
    if facet not in ("daily", "weekly", "monthly", "quarterly", "yearly"):
        raise Pass("facet")
    counts = dict(db.execute(f"SELECT pub, count(*) FROM ({sub}) GROUP BY pub", args).fetchall())
    if not counts:
        return {}
    start = dt.date.fromisoformat(f.pub_gte or min(counts))
    end = dt.date.fromisoformat(f.pub_lte) if f.pub_lte else _eastern_today()
    buckets = _buckets(facet, start, end)
    out = {}
    for i, (key, name) in enumerate(buckets):
        nxt = buckets[i + 1][0].isoformat() if i + 1 < len(buckets) else "9999-12-31"
        n = sum(c for p, c in counts.items() if key.isoformat() <= p < nxt)
        out[key.isoformat()] = {"count": n, "name": name}
    return out


# ---------------------------------------------------------------- dispatch

def answer(url: str, stale_ok: bool) -> tuple[object, str]:
    if os.path.exists(os.path.join(DATA, "DISABLED")):
        raise Pass("disabled")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "www.federalregister.gov" or not parts.path.startswith(PREFIX):
        raise Pass("not the Federal Register API")
    path = parts.path[len(PREFIX):]
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    if path == "/public-inspection-documents/current.json":
        snap = _snapshot("public-inspection.json")
        if not snap or query or (_age(snap.get("saved_at")) > PI_FRESH_SECONDS and not stale_ok):
            raise Pass("public inspection snapshot")
        return snap["answer"], snap["saved_at"][:10]
    if path == "/agencies.json":
        snap = _snapshot("agencies.json")
        if not snap or query or (_age(snap.get("saved_at")) > AGENCIES_FRESH_SECONDS and not stale_ok):
            raise Pass("agency snapshot")
        return snap["answer"], snap["saved_at"][:10]
    db = _db()
    meta = _meta(db)
    data_date = meta.get("data_date") or ""
    if path == "/documents.json":
        return answer_search(db, query, meta, stale_ok), data_date
    if path.startswith("/documents/facets/"):
        return answer_facet(db, path[len("/documents/facets/"):], query, meta, stale_ok), data_date
    m = re.fullmatch(r"/documents/([^/]+)\.json", path)
    if m:
        return answer_documents(db, urllib.parse.unquote(m.group(1)), query), data_date
    raise Pass("endpoint")


_counts = {"answered": 0, "passed": 0, "errors": 0}


async def answer_route(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        url = body["url"]
        stale_ok = bool(body.get("stale_ok"))
    except Exception:
        return JSONResponse({"pass": "bad request"}, status_code=400)
    try:
        result, data_date = await run_in_threadpool(answer, url, stale_ok)
    except Pass as e:
        _counts["passed"] += 1
        return JSONResponse({"pass": str(e)})
    except sqlite3.Error:
        _counts["errors"] += 1
        return JSONResponse({"pass": "copy error"})
    _counts["answered"] += 1
    return JSONResponse({"answer": result, "data_date": data_date})


def _health() -> dict:
    out = {"status": "ok", "release_sha": os.environ.get("RELEASE_SHA", "development"),
           "disabled": os.path.exists(os.path.join(DATA, "DISABLED")), "counts": dict(_counts),
           "copy": _manifest().get("copy"), "warm": dict(_warm)}
    try:
        meta = _meta(_db())
        out.update(data_date=meta.get("data_date"), refreshed_at=meta.get("refreshed_at"),
                   full_refresh_at=meta.get("full_refresh_at"),
                   text_coverage=json.loads(meta.get("text_coverage") or "{}"))
    except (Pass, sqlite3.Error) as e:
        out["status"] = f"no copy ({e})"
    for name in ("public-inspection.json", "agencies.json"):
        snap = _snapshot(name) or {}
        out[name.split(".")[0] + "_saved_at"] = snap.get("saved_at")
    return out


async def health_route(request: Request) -> JSONResponse:
    return JSONResponse(await run_in_threadpool(_health))


# ---------------------------------------------------------------- warm-up

# The small structures every search reads (about 0.5 GB), read through once per copy and
# again every half hour so the page cache keeps them; the wide rows and the text index
# (several GB) are left to the page cache's own choice.
WARM = [("docs", "docs_slim"), ("docs", "docs_type_pub"), ("docs", "docs_close_pub"), ("docs", "docs_pub"),
        ("doc_agency", "doc_agency_slug"), ("doc_topic", "doc_topic_slug"), ("doc_cfr", "doc_cfr_tp"),
        ("doc_rin", "doc_rin_rin"), ("fts_idx", None), ("fts_docsize", None), ("docket_fts_data", None),
        ("docket_fts_idx", None)]
WARM_EVERY = 1800
_warm = {"copy": None, "at": None, "seconds": None}


def warm_once() -> None:
    db = _db()
    t = time.monotonic()
    for table, index in WARM:
        try:
            db.execute(f"SELECT count(*) FROM {table}" + (f" INDEXED BY {index}" if index else "")).fetchone()
        except sqlite3.Error:
            pass  # an older copy without that index
    _warm.update(copy=_local.name, at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 seconds=round(time.monotonic() - t, 1))


def _warm_loop() -> None:
    last = 0.0
    while True:
        try:
            if _manifest().get("copy") != _warm["copy"] or time.monotonic() - last > WARM_EVERY:
                warm_once()
                last = time.monotonic()
        except (Pass, sqlite3.Error):
            pass
        time.sleep(30)


@contextlib.asynccontextmanager
async def _lifespan(app):
    if os.environ.get("FEDERAL_REGISTER_COPY_WARM", "1") != "0":
        threading.Thread(target=_warm_loop, name="warm", daemon=True).start()
    yield


app = Starlette(routes=[Route("/answer", answer_route, methods=["POST"]), Route("/health", health_route)],
                lifespan=_lifespan)
