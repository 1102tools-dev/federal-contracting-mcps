"""Recipient answers (/recipient/, /recipient/{id}/, /recipient/children/{uei or duns}/, /autocomplete/recipient/)
from USAspending's own recipient tables, kept in build_recipients.py's DuckDB file, plus the copy's transactions.

Used by server.py only when USASPENDING_RECIPIENTS_DB names the file; without it nothing here runs. Every answer
must be what USAspending returns (usaspending-api recipient/v2/views/recipients.py, list_recipients.py,
references/v2/views/recipients.py), otherwise Pass and the caller asks USAspending.

Where each part comes from:
  - names, UEI / DUNS, parents in SAM, addresses, SAM business types, alternate names, the recipient levels and the
    autocomplete's rows: the monthly database download's rpt.recipient_lookup, rpt.recipient_profile and int.duns
    (build_recipients.py). Live refreshes them nightly; the file is a month behind at most, and older than
    MAX_AGE_DAYS passes.
  - amounts and transaction counts: the copy's contract transactions (hot.recipient_month by fiscal month, tx for
    part months), the way live sums its transaction index (generated_pragmatic_obligation, doc count). Live's sums
    cover every award type: a recipient with any assistance transaction in the assistance copy passes.
  - alternate names: the file's, unless a contract transaction since the file was made carries a name it lacks.

Passes (fail closed): no file, an old or unreadable file, an id live would reject, a recipient the file does not
hold (new since the dump), a recipient keyed by name, any assistance transaction, rows in an order live leaves
unspecified (equal amounts, more than one child without activity in the year), names outside ASCII, and every
request shape not handled here.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import threading
import uuid
from decimal import Decimal
from typing import Any, Callable

import duckdb

import usaspending_business_categories as ubc

DB_PATH = os.environ.get("USASPENDING_RECIPIENTS_DB") or ""
MAX_AGE_DAYS = int(os.environ.get("USASPENDING_RECIPIENTS_MAX_AGE_DAYS", "45"))
SCHEMA = 1
MAX_SEARCH_ROWS = 2000  # a keyword matching more recipient rows than this passes (amounts are summed per row)
NEW_NAME_DAYS = 120  # contract actions this many days before the file's date are read for names it lacks
MAX_ASSISTANCE_ROWS = 5000  # more assistance recipients matching a text than this: pass
API_SEARCH_MIN_DATE = dt.date(2007, 10, 1)
FIRST_FY = 2008

# recipient/v2/lookups.py
SPECIAL_CASES = ["MULTIPLE RECIPIENTS", "REDACTED DUE TO PII", "MULTIPLE FOREIGN RECIPIENTS", "PRIVATE INDIVIDUAL",
                 "INDIVIDUAL RECIPIENT", "MISCELLANEOUS FOREIGN AWARDEES"]
AC_MESSAGES = ["The response value of 'recipient_level' is deprecated to avoid to confusion when returning only a "
               "single Recipient in the response. The request value of 'recipient_levels' will continue to limit the "
               "response."]

_ID = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-([PCR])$")
_UEI = re.compile(r"^[0-9A-Za-z]{12}$")
_DUNS = re.compile(r"^[0-9]{9}$")
_ASCII = re.compile(r"^[ -~]*$")
_AC_TEXT = re.compile(r"^[A-Za-z0-9 ]+$")
_KEYWORD = re.compile(r"^[ -~]+$")
_JOINERS = re.compile(r"[0-9A-Za-z][.,'_:][0-9A-Za-z]")  # where Unicode word breaks keep one token, not two
_TOKEN = re.compile(r"[0-9a-z]+")

RCP_COLS = ("recipient_name", "recipient_uei", "recipient_duns", "recipient_parent_name", "recipient_parent_uei",
            "recipient_parent_duns")


class Pass(Exception):
    """Replaced by server.Pass when server.py imports this module."""


class Copy:
    """What the copy lends: set by server.py.
    db()            this thread's copy connection (hot file attached when present)
    hot(table)      whether the hot file is attached with that table
    tx_columns()    the copy's tx column names
    assistance(where_sql, args) -> assistance recipients (arcp rows, RCP_COLS) matching, at most
                    MAX_ASSISTANCE_ROWS + 1; raises Pass if the assistance copy is not in use or not current
    """
    db: Callable[[], Any] = staticmethod(lambda: None)
    hot: Callable[[str], bool] = staticmethod(lambda table: False)
    tx_columns: Callable[[], set] = staticmethod(lambda: set())
    assistance: Callable[[str, list], list] = staticmethod(lambda where, args: [])


COPY = Copy()

_LOCK = threading.Lock()
_STATE: dict[str, Any] = {"checked": 0.0, "stat": None, "meta": None, "error": None}
_TLS = threading.local()


def enabled() -> bool:
    return bool(DB_PATH)


def _stat() -> tuple | None:
    try:
        st = os.stat(DB_PATH)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def version() -> Any:
    """What a cached answer depends on: the file and the day (the file ages out; 'latest' windows move daily)."""
    if not DB_PATH:
        return None
    return (_stat(), dt.date.today().toordinal())


def _connection() -> Any:
    st = _stat()
    if st is None:
        raise Pass("recipients_missing")
    if getattr(_TLS, "stat", None) != st:
        old = getattr(_TLS, "con", None)
        try:
            old and old.close()
        except Exception:
            pass
        _TLS.con = duckdb.connect(DB_PATH, read_only=True, config={"threads": 2})
        _TLS.stat = st
    return _TLS.con


def read_meta(con: Any) -> dict[str, Any]:
    return {k: json.loads(v) for k, v in con.execute("SELECT k, v FROM meta").fetchall()}


def ready(today: dt.date | None = None) -> tuple[Any, dict[str, Any]]:
    """(connection, meta) for the current file, or Pass."""
    if not DB_PATH:
        raise Pass("recipients_off")
    con = _connection()
    with _LOCK:
        meta = _STATE["meta"] if _STATE["stat"] == _TLS.stat else None
    if meta is None:
        try:
            meta = read_meta(con)
        except (duckdb.Error, ValueError) as e:
            with _LOCK:
                _STATE["error"] = type(e).__name__
            raise Pass("recipients_unreadable")
        with _LOCK:
            _STATE.update(stat=_TLS.stat, meta=meta, error=None)
    if meta.get("schema") != SCHEMA:
        raise Pass("recipients_schema")
    try:
        made = dt.date.fromisoformat(str(meta["dump_date"]))
    except (KeyError, ValueError):
        raise Pass("recipients_unreadable")
    if ((today or dt.date.today()) - made).days > MAX_AGE_DAYS:
        raise Pass("recipients_stale")
    return con, meta


def health() -> dict[str, Any]:
    if not DB_PATH:
        return {"enabled": False}
    st = _stat()
    with _LOCK:
        meta, error = (_STATE["meta"] or {}), _STATE["error"]
    return {"enabled": True, "present": st is not None, "error": error, "dump_file": meta.get("dump_file"),
            "dump_date": meta.get("dump_date"), "rows": meta.get("rows")}


# ---------------------------------------------------------------------------
# Ids, windows, matching
# ---------------------------------------------------------------------------

def hash_of(key: str) -> str:
    """MD5(UPPER(key)) as a UUID: recipient_hash in recipient_lookup and the transaction index."""
    return str(uuid.UUID(hashlib.md5(key.upper().encode()).hexdigest()))


def _form(h: str, uei: str | None, duns: str | None) -> tuple[str, str]:
    """How transactions name the recipient with hash h: ("uei", UEI) or ("duns", DUNS). A hash of a name passes."""
    if uei and hash_of("uei-" + uei) == h:
        return "uei", uei
    if duns and hash_of("duns-" + duns) == h:
        return "duns", duns
    raise Pass("recipient_name_hash")


def own_sql(form: tuple[str, str]) -> tuple[str, list[Any]]:
    if form[0] == "uei":
        return "recipient_uei = ?", [form[1]]
    return "(recipient_uei IS NULL AND recipient_duns = ?)", [form[1]]


def parent_sql(form: tuple[str, str]) -> tuple[str, list[Any]]:
    if form[0] == "uei":
        return "recipient_parent_uei = ?", [form[1]]
    return "(recipient_parent_uei IS NULL AND recipient_parent_duns = ?)", [form[1]]


def own_hash(r: dict[str, Any]) -> str:
    """A transaction's recipient_hash (uei, else duns, else name), as the transaction index computes it."""
    if r["recipient_uei"]:
        return hash_of("uei-" + r["recipient_uei"])
    if r["recipient_duns"]:
        return hash_of("duns-" + r["recipient_duns"])
    name = r["recipient_name"] or ""
    if not _ASCII.match(name):
        raise Pass("recipient_name_not_ascii")  # Postgres and Python upper-case some letters differently
    return hash_of("name-" + name)


def _is_own(r: dict[str, Any], form: tuple[str, str]) -> bool:
    if form[0] == "uei":
        return r["recipient_uei"] == form[1]
    return not r["recipient_uei"] and r["recipient_duns"] == form[1]


def _is_child_of(r: dict[str, Any], form: tuple[str, str]) -> bool:
    if form[0] == "uei":
        return r["recipient_parent_uei"] == form[1]
    return not r["recipient_parent_uei"] and r["recipient_parent_duns"] == form[1]


def _level_match(r: dict[str, Any], form: tuple[str, str], level: str) -> bool:
    """query_with_filters._RecipientId: P = parent_recipient_hash; C = recipient_hash (any parent); R = recipient_hash
    and no parent_uei."""
    if level == "P":
        return _is_child_of(r, form)
    return _is_own(r, form) and (level == "C" or not r["recipient_parent_uei"])


def _year(params: Any) -> str:
    params = params or {}
    if set(params) - {"year"}:
        raise Pass("params")
    year = str(params.get("year") or "latest").strip()
    if not (year.isdigit() or year in ("all", "latest")):
        raise Pass("recipient_year")  # live: 400
    return year


def window(year: str, today: dt.date) -> tuple[dt.date, dt.date]:
    """recipient/v2/helpers.py reshape_filters: [start, end], both days included (action_date gte / lte)."""
    if year.isdigit():
        fy = int(year)
        if fy < FIRST_FY or fy > 9998:
            raise Pass("recipient_year")  # before the copy (and live's transaction index)
        return dt.date(fy - 1, 10, 1), dt.date(fy, 9, 30)
    if year == "all":
        return API_SEARCH_MIN_DATE, today
    try:
        start = today.replace(year=today.year - 1)
    except ValueError:  # Feb 29: relativedelta(years=1) gives Feb 28
        start = today.replace(year=today.year - 1, day=28)
    return start, today


def _ym(d: dt.date) -> int:
    """fiscal_year * 12 + fiscal_month (October = 1), the keys of hot.recipient_month."""
    return (d.year + (1 if d.month >= 10 else 0)) * 12 + (d.month + 2) % 12 + 1


def _month_after(d: dt.date) -> dt.date:
    return dt.date(d.year + (d.month == 12), d.month % 12 + 1, 1)


def month_plan(start: dt.date, end: dt.date) -> tuple[tuple[int, int] | None, list[tuple[dt.date, dt.date]]]:
    """Whole months inside [start, end] as a (first, last) _ym range, and the part months as day ranges."""
    first = start if start.day == 1 else _month_after(start)
    after_end = end + dt.timedelta(days=1)
    last_excl = after_end if after_end.day == 1 else dt.date(end.year, end.month, 1)
    if first >= last_excl:
        return None, [(start, end)]
    parts = []
    if start < first:
        parts.append((start, first - dt.timedelta(days=1)))
    if last_excl <= end:
        parts.append((last_excl, end))
    return (_ym(first), _ym(last_excl - dt.timedelta(days=1))), parts


def _need_hot() -> None:
    if not COPY.hot("recipient_month"):
        raise Pass("recipient_needs_hot")


def _rows(db: Any, sql: str, args: list[Any]) -> list[dict[str, Any]]:
    cur = db.execute(sql, args)
    names = [d[0] for d in cur.description]
    return [dict(zip(names, r)) for r in cur.fetchall()]


def contract_sums(db: Any, cond: str, args: list[Any], start: dt.date, end: dt.date) -> list[dict[str, Any]]:
    """Contract obligations and transaction counts in [start, end] per distinct recipient columns, for the
    transactions matching `cond` (whole months from hot.recipient_month, part months from tx)."""
    full, parts = month_plan(start, end)
    cols = ", ".join(RCP_COLS)
    out: list[dict[str, Any]] = []
    if full:
        out += _rows(db, f"SELECT {cols}, sum(obligation) AS amount, sum(tx_count) AS n FROM hot.recipient_month "
                         f"WHERE fiscal_year * 12 + fiscal_month BETWEEN ? AND ? AND ({cond}) GROUP BY ALL",
                     [full[0], full[1], *args])
    for a, b in parts:
        out += _rows(db, f"SELECT {cols}, sum(federal_action_obligation) AS amount, count(*) AS n FROM tx "
                         f"WHERE action_date BETWEEN ? AND ? AND ({cond}) GROUP BY ALL", [a, b, *args])
    for r in out:
        r["amount"] = Decimal(0) if r["amount"] is None else Decimal(str(r["amount"]))
        r["n"] = int(r["n"] or 0)
    return out


def _money(v: Decimal) -> float:
    """The transaction index's scaled sum (cents), as DRF writes a Decimal (a JSON number)."""
    return float(v.quantize(Decimal("0.01")))


def _no_assistance(where: str, args: list[Any]) -> None:
    if COPY.assistance(where, args):
        raise Pass("recipient_has_assistance")  # live's sums and names cover grants, loans and the rest too


def _all_in_file(con: Any, rows: list[dict[str, Any]], parents: bool = True) -> None:
    """Pass when a recipient on these transaction rows has no profile row in the file for the level the transaction
    gives it (C with a parent UEI, R without; P for the parent UEI): new since the dump, so live lists or counts a row
    the copy cannot."""
    want = set()
    for r in rows:
        want.add((own_hash(r), "C" if r["recipient_parent_uei"] else "R"))
        if parents and r["recipient_parent_uei"]:
            want.add((hash_of("uei-" + r["recipient_parent_uei"]), "P"))
    if want:
        keys = sorted(f"{h}-{lv}" for h, lv in want)
        have = {x[0] for x in con.execute("SELECT recipient_hash || '-' || recipient_level FROM recipient_profile "
                                          "WHERE recipient_hash IN (SELECT unnest(?::VARCHAR[]))",
                                          [sorted({h for h, _lv in want})]).fetchall()}
        if set(keys) - have:
            raise Pass("recipient_new_since_file")


def _assistance_matching(cond: str, args: list[Any]) -> list[dict[str, Any]]:
    rows = COPY.assistance(cond, args)
    if len(rows) > MAX_ASSISTANCE_ROWS:
        raise Pass("recipient_assistance_broad")
    return rows


def _lookup(con: Any, h: str) -> dict[str, Any] | None:
    got = _rows(con, "SELECT * FROM recipient_lookup WHERE recipient_hash = ?", [h])
    return got[0] if got else None


# ---------------------------------------------------------------------------
# /recipient/{id}/
# ---------------------------------------------------------------------------

def _location(con: Any, lk: dict[str, Any]) -> dict[str, Any]:
    """recipients.py extract_location + cleanup_location."""
    loc = {"address_line1": None, "address_line2": None, "address_line3": None, "foreign_province": None,
           "city_name": None, "county_name": None, "state_code": None, "zip": None, "zip4": None,
           "foreign_postal_code": None, "country_name": None, "country_code": None, "congressional_code": None}
    loc.update({"address_line1": lk["address_line_1"], "address_line2": lk["address_line_2"], "city_name": lk["city"],
                "state_code": lk["state"], "zip": lk["zip5"], "zip4": lk["zip4"], "country_code": lk["country_code"],
                "congressional_code": lk["congressional_district"]})
    if loc["country_code"] == "UNITED STATES":
        loc["country_code"] = "USA"
    if loc["country_code"]:
        got = con.execute("SELECT country_name FROM ref_country_code WHERE country_code = ?",
                          [loc["country_code"]]).fetchall()
        loc["country_name"] = got[0][0] if got else None
    cd = loc["congressional_code"]
    if cd:
        if "." in cd:
            cd = cd[:cd.rindex(".")]
        if len(cd) == 4:
            cd = cd[2:]
        loc["congressional_code"] = cd
    return loc


def _sam_categories(con: Any, name: str | None, uei: str | None) -> set[str]:
    """recipients.py extract_business_categories, the DUNS (SAM) half: the latest SAM record with this legal name
    and UEI, its business type codes (and entity structure) as FPDS flags."""
    got = con.execute("SELECT business_types_codes, entity_structure, update_date FROM duns WHERE "
                      "legal_business_name = ? AND uei IS NOT DISTINCT FROM ? ORDER BY update_date DESC LIMIT 2",
                      [name, uei]).fetchall()
    if not got:
        return set()
    if len(got) > 1 and got[0][2] == got[1][2] and (list(got[0][0] or []), got[0][1]) != (list(got[1][0] or []),
                                                                                          got[1][1]):
        raise Pass("recipient_sam_tie")  # no tie-breaker upstream
    codes = list(got[0][0] or [])
    if got[0][1]:
        codes.append(got[0][1])
    mapping = ubc.sam_business_types_mapping()
    flags = {mapping[c]: True for c in codes if c in mapping}
    return set(ubc.get_business_categories(flags, data_type="fpds"))


def _latest_categories(db: Any, form: tuple[str, str], months: list[dict[str, Any]]) -> set[str]:
    """recipients.py extract_business_categories, the transaction half: the business categories of the recipient's
    latest transaction (action date, then transaction id: equal dates with different categories pass)."""
    own = [r for r in months if _is_own(r, form) and r.get("last_action_date")]
    if not own:
        return set()
    latest = max(r["last_action_date"] for r in own)
    have = COPY.tx_columns()
    cols = sorted(set(ubc.FPDS_TO_CSV.values()))
    if any(c not in have for c in cols):
        raise Pass("recipient_no_business_columns")
    cond, args = own_sql(form)
    rows = _rows(db, f"SELECT {', '.join(cols)} FROM tx WHERE action_date = ? AND {cond}", [latest, *args])
    if not rows:
        raise Pass("recipient_latest_missing")
    sets = set()
    for r in rows:
        try:
            sets.add(tuple(ubc.get_business_categories(ubc.fpds_row(r.get), data_type="fpds")))
        except ValueError:
            raise Pass("recipient_business_flag")
    if len(sets) > 1:
        raise Pass("recipient_latest_tie")
    return set(next(iter(sets)))


def _names_since(db: Any, form: tuple[str, str], since: dt.date) -> set[str]:
    """Upper-cased raw recipient and parent names on contract actions from `since` on (own and as a parent)."""
    have = COPY.tx_columns()
    if not {"recipient_name_raw", "recipient_parent_name_raw"} <= have:
        raise Pass("recipient_no_raw_names")
    o, oa = own_sql(form)
    p, pa = parent_sql(form)
    names = set()
    for (n,) in db.execute(f"SELECT DISTINCT recipient_name_raw FROM tx WHERE action_date >= ? AND {o}",
                           [since, *oa]).fetchall():
        names.add(n)
    for (n,) in db.execute(f"SELECT DISTINCT recipient_parent_name_raw FROM tx WHERE action_date >= ? AND {p}",
                           [since, *pa]).fetchall():
        names.add(n)
    out = set()
    for n in names:
        if n is None or n == "":
            continue
        if not _ASCII.match(n):
            raise Pass("recipient_name_not_ascii")
        out.add(n.upper())
    return out


def profile(rid: str, params: Any, today: dt.date | None = None) -> dict[str, Any]:
    today = today or dt.date.today()
    con, meta = ready(today)
    m = _ID.match(rid)
    if not m:
        raise Pass("recipient_id")
    h, level = m.group(1), m.group(2)
    start, end = window(_year(params), today)
    prof = _rows(con, "SELECT recipient_affiliations FROM recipient_profile WHERE recipient_hash = ? AND "
                      "recipient_level = ?", [h, level])
    if not prof:
        raise Pass("recipient_not_in_file")  # live: 400 unless new since the file
    lk = _lookup(con, h)
    if lk is None or not (lk["legal_business_name"] or lk["duns"] or lk["uei"]):
        raise Pass("recipient_not_in_file")
    name, duns, uei = lk["legal_business_name"], lk["duns"], lk["uei"]
    form = _form(h, uei, duns)
    o, oa = own_sql(form)
    p, pa = parent_sql(form)
    _no_assistance(f"{o} OR {p}", oa + pa)
    _need_hot()
    db = COPY.db()
    cond, args = f"{o} OR {p}", oa + pa
    if uei and form[0] == "duns":
        cond, args = cond + " OR recipient_uei = ?", args + [uei]
    months = _rows(db, f"SELECT {', '.join(RCP_COLS)}, max(last_action_date) AS last_action_date FROM "
                       f"hot.recipient_month WHERE fiscal_year >= ? AND ({cond}) GROUP BY ALL", [FIRST_FY, *args])

    # Totals for the year (one bucket of the transaction index).
    amount, count = Decimal(0), 0
    for r in contract_sums(db, f"{o} OR {p}", oa + pa, start, end):
        if _level_match(r, form, level):
            amount += r["amount"]
            count += r["n"]

    # Alternate names: the file's, unless a recent contract action names the recipient another way.
    alternate = list(lk["alternate_names"] or [])
    known = set(alternate) | {name}
    try:
        made = dt.date.fromisoformat(str(meta["dump_date"]))
    except ValueError:
        raise Pass("recipients_unreadable")
    if _names_since(db, form, made - dt.timedelta(days=NEW_NAME_DAYS)) - known:
        raise Pass("recipient_new_name")

    parents: list[dict[str, Any]] = []
    if level == "C":
        # restock_recipient_profile.sql step 6: every parent UEI on the recipient UEI's transactions, sorted.
        aff = sorted({r["recipient_parent_uei"] for r in months
                      if uei and r["recipient_uei"] == uei and r["recipient_parent_uei"]})
        if any(not re.match(r"^[0-9A-Z]+$", a) for a in aff):
            raise Pass("recipient_parent_order")  # array_agg(DISTINCT) sorts in the database's collation
        for a in aff:
            got = _rows(con, "SELECT recipient_hash, uei, duns, legal_business_name FROM recipient_lookup "
                             "WHERE uei = ? ORDER BY update_date DESC LIMIT 1", [a])
            g = got[0] if got else None
            parents.append({"parent_duns": g and g["duns"], "parent_name": g and g["legal_business_name"],
                            "parent_id": g and f"{g['recipient_hash']}-P", "parent_uei": g and g["uei"]})
    elif level == "P":
        parents = [{"parent_id": rid, "parent_duns": duns, "parent_uei": uei, "parent_name": name}]

    if name in SPECIAL_CASES:
        business = []
    else:
        business = sorted(_sam_categories(con, name, uei) | _latest_categories(db, form, months))
    first = parents[0] if parents else {}
    return {"name": name, "alternate_names": sorted(alternate), "duns": duns, "uei": uei, "recipient_id": rid,
            "recipient_level": level, "parent_id": first.get("parent_id"), "parent_name": first.get("parent_name"),
            "parent_duns": first.get("parent_duns"), "parent_uei": first.get("parent_uei"), "parents": parents,
            "business_types": business, "location": _location(con, lk),
            "total_transaction_amount": _money(amount) if count else 0, "total_transactions": count,
            "total_face_value_loan_amount": _money(Decimal(0)) if count else 0,
            "total_face_value_loan_transactions": 0}


# ---------------------------------------------------------------------------
# /recipient/children/{duns_or_uei}/
# ---------------------------------------------------------------------------

def _one_level(levels: set[str]) -> str:
    for lv in ("C", "R", "P"):
        if lv in levels:
            return lv
    return ""


def children(ident: str, params: Any, today: dt.date | None = None) -> list[dict[str, Any]]:
    today = today or dt.date.today()
    con, _meta = ready(today)
    if not (_DUNS.match(ident) or _UEI.match(ident)):
        raise Pass("recipient_children_id")
    year = _year(params)
    start, end = window(year, today)
    if len(ident) == 9:
        got = con.execute("SELECT recipient_hash, uei, duns FROM recipient_lookup WHERE duns = ? LIMIT 2",
                          [ident]).fetchall()
        if len(got) > 1:
            raise Pass("recipient_duns_ambiguous")  # .first() without an order
    else:
        got = con.execute("SELECT recipient_hash, uei, duns FROM recipient_lookup WHERE uei = ? LIMIT 2",
                          [ident.upper()]).fetchall()
    if not got:
        raise Pass("recipient_not_in_file")  # live: 400 unless new since the file
    ph, puei, pduns = got[0]
    form = _form(ph, puei, pduns)
    p, pa = parent_sql(form)
    _no_assistance(p, pa)
    _need_hot()
    db = COPY.db()

    # The transaction index's buckets: transactions whose parent hash is the parent's, per recipient_agg_key
    # (recipient hash / one level), ordered by count, then key.
    buckets: dict[str, list] = {}
    for r in contract_sums(db, p, pa, start, end):
        b = buckets.setdefault(own_hash(r), [Decimal(0), 0])
        b[0] += r["amount"]
        b[1] += r["n"]
    hashes = sorted(buckets)
    info: dict[str, dict[str, Any]] = {}
    levels: dict[str, set[str]] = {}
    if hashes:
        for r in _rows(con, "SELECT recipient_hash, duns, uei, legal_business_name, state FROM recipient_lookup "
                            "WHERE recipient_hash IN (SELECT unnest(?::VARCHAR[]))", [hashes]):
            info[r["recipient_hash"]] = r
        for hh, lv in con.execute("SELECT recipient_hash, recipient_level FROM recipient_profile WHERE recipient_hash "
                                  "IN (SELECT unnest(?::VARCHAR[]))", [hashes]).fetchall():
            levels.setdefault(hh, set()).add(lv)
    if any(hh not in info for hh in hashes):
        raise Pass("recipient_child_not_in_file")  # live names it from its lookup
    for hh in hashes:  # recipient_hash_and_levels: no levels for a placeholder name
        if info[hh]["legal_business_name"] is None or info[hh]["legal_business_name"] in SPECIAL_CASES:
            levels[hh] = set()
    order = sorted(hashes, key=lambda hh: (-buckets[hh][1], f"{hh}/{_one_level(levels.get(hh, set()))}"))
    results = [{"recipient_id": f"{hh}-C", "name": info[hh]["legal_business_name"], "duns": info[hh]["duns"],
                "uei": info[hh]["uei"], "amount": _money(buckets[hh][0])} for hh in order]

    if year != "all":
        prof = con.execute("SELECT 1 FROM recipient_profile WHERE recipient_hash = ? AND recipient_level = 'P'",
                           [ph]).fetchall()
        if not prof:
            raise Pass("recipient_not_a_parent")  # live: 400
        # restock step 5: the UEIs on every transaction naming this parent UEI (all years).
        if form[0] != "uei":
            raise Pass("recipient_parent_without_uei")
        kids = {r[0] for r in db.execute("SELECT DISTINCT recipient_uei FROM hot.recipient_month WHERE "
                                         "fiscal_year >= ? AND recipient_parent_uei = ? AND recipient_uei IS NOT "
                                         "NULL", [FIRST_FY, puei]).fetchall()}
        found = {r["uei"] for r in results}
        missing = sorted(kids - found)
        if missing:
            rows = _rows(con, "SELECT recipient_hash, recipient_name, recipient_unique_id, uei FROM recipient_profile "
                              "WHERE recipient_level = 'C' AND uei IN (SELECT unnest(?::VARCHAR[]))", [missing])
            if len({r["uei"] for r in rows}) < len(missing):
                raise Pass("recipient_child_not_in_file")
            if len(rows) > 1:
                raise Pass("recipient_children_order")  # appended in the database's own row order
            for r in rows:
                results.append({"recipient_id": f"{r['recipient_hash']}-C", "name": r["recipient_name"],
                                "duns": r["recipient_unique_id"], "uei": r["uei"], "amount": 0})
                if r["recipient_hash"] not in info:
                    got = _rows(con, "SELECT recipient_hash, state FROM recipient_lookup WHERE recipient_hash = ?",
                                [r["recipient_hash"]])
                    if not got:
                        raise Pass("recipient_child_not_in_file")
                    info[r["recipient_hash"]] = got[0]
    for r in results:
        r["state_province"] = info[r["recipient_id"][:-2]]["state"]
    return results


# ---------------------------------------------------------------------------
# /recipient/ (search_recipients)
# ---------------------------------------------------------------------------

def _page_meta(page: int, limit: int, total: int) -> dict[str, Any]:
    has_next = page * limit < total
    return {"page": page, "total": total, "limit": limit, "next": page + 1 if has_next else None,
            "previous": page - 1 if page > 1 else None, "hasNext": has_next, "hasPrevious": page > 1}


def _restock_window(data_date: dt.date) -> dt.date:
    """restock_recipient_profile.sql: action_date >= now() - 1 year, now() being the nightly restock after the data
    date's load; returned as the first day counted (no upper bound)."""
    try:
        return data_date.replace(year=data_date.year - 1) + dt.timedelta(days=1)
    except ValueError:
        return dt.date(data_date.year - 1, 3, 1)


def search(body: dict[str, Any], data_date: dt.date, today: dt.date | None = None) -> dict[str, Any]:
    """list_recipients.py over rpt.recipient_profile: keyword (name contains the upper-cased text, or DUNS / UEI
    contains it), award_type, order by amount (no tie-breaker), page. Amounts are last_12_months (every award type;
    with "contracts", last_12_contracts and rows with a contract in the year), recomputed from the copy's
    transactions as the nightly restock does."""
    today = today or dt.date.today()
    con, _meta = ready(today)
    if set(body) - {"keyword", "award_type", "sort", "order", "limit", "page"}:
        raise Pass("body_keys")
    award_type = body.get("award_type") or "all"
    if award_type not in ("all", "contracts"):
        raise Pass("recipient_award_type")
    if (body.get("sort") or "amount") != "amount":
        raise Pass("recipient_sort")  # name / DUNS / UEI orders depend on the database's collation and ties
    order = body.get("order") or "desc"
    if order not in ("asc", "desc"):
        raise Pass("recipient_order")
    try:
        limit = int(body.get("limit") or 50)
        page = int(body.get("page") or 1)
    except (TypeError, ValueError):
        raise Pass("recipient_page")
    if not (1 <= limit <= 1000) or page < 1:
        raise Pass("recipient_page")
    kw = body.get("keyword")
    if not isinstance(kw, str) or not kw.strip():
        raise Pass("recipient_no_keyword")  # every recipient: new ones since the file change the total
    kw = kw.strip()
    if not _KEYWORD.match(kw):
        raise Pass("recipient_keyword_chars")
    up = kw.upper()
    rows = _rows(con, "SELECT recipient_hash, recipient_level, recipient_unique_id, uei, recipient_name FROM "
                      "recipient_profile WHERE (contains(recipient_name, ?) OR contains(recipient_unique_id, ?) OR "
                      "contains(uei, ?)) AND (recipient_name IS NULL OR recipient_name NOT IN (SELECT unnest(?)))",
                 [up, kw, kw, SPECIAL_CASES])
    if len(rows) > MAX_SEARCH_ROWS:
        raise Pass("recipient_keyword_broad")
    _need_hot()
    db = COPY.db()
    start = _restock_window(data_date)
    if start < API_SEARCH_MIN_DATE:
        raise Pass("recipient_year")

    # Recipients with contract actions in the year that the file does not hold (new since it was made): if one
    # matches the keyword, live lists a row the copy cannot.
    kw_cond = ("(contains(upper(recipient_name), ?) OR contains(recipient_uei, ?) OR contains(recipient_duns, ?) OR "
               "contains(upper(recipient_parent_name), ?) OR contains(recipient_parent_uei, ?) OR "
               "contains(recipient_parent_duns, ?))")
    kw_args = [up, kw, kw, up, kw, kw]
    seen = _rows(db, f"SELECT DISTINCT {', '.join(RCP_COLS)} FROM hot.recipient_month WHERE fiscal_year * 12 + "
                     f"fiscal_month >= ? AND {kw_cond}", [_ym(start), *kw_args])
    if award_type == "all":
        seen += _assistance_matching(kw_cond, kw_args)  # assistance recipients (no dates kept: every one)
    _all_in_file(con, seen)

    # Amounts: one pass over the matched recipients' transactions. C / R rows: the transactions of that recipient
    # hash with / without a parent UEI; P rows: the transactions naming the row's UEI as parent.
    ueis = sorted({r["uei"] for r in rows if r["uei"]})
    dunss = sorted({r["recipient_unique_id"] for r in rows if r["recipient_unique_id"]})
    forms = {}
    for r in rows:
        if r["recipient_level"] != "P":
            forms[r["recipient_hash"]] = _form(r["recipient_hash"], r["uei"], r["recipient_unique_id"])
    sums: list[dict[str, Any]] = []
    if ueis or dunss:
        where = ("recipient_uei IN (SELECT unnest(?::VARCHAR[])) OR recipient_duns IN (SELECT unnest(?::VARCHAR[])) "
                 "OR recipient_parent_uei IN (SELECT unnest(?::VARCHAR[]))")
        args = [ueis, dunss, ueis]
        if award_type == "all":
            _no_assistance(where, args)  # grants, loans and the rest are in last_12_months too
        # No upper bound upstream: actions dated after today count as well.
        sums = contract_sums(db, where, args, start, today) + _rows_after(db, where, args, today)
    out = []
    for r in rows:
        level = r["recipient_level"]
        amt, has = Decimal(0), False
        for s in sums:
            if level == "P":
                hit = bool(r["uei"]) and s["recipient_parent_uei"] == r["uei"]
            else:
                hit = _is_own(s, forms[r["recipient_hash"]]) and bool(s["recipient_parent_uei"]) == (level == "C")
            if hit:
                amt += s["amount"]
                has = has or s["n"] > 0
        if award_type == "contracts" and not has:
            continue  # award_types holds the categories with a transaction in the year
        out.append((r, amt))
    out.sort(key=lambda x: x[1], reverse=(order == "desc"))
    total = len(out)
    lo, hi = (page - 1) * limit, page * limit
    part = out[lo:hi]
    edge = out[max(0, lo - 1):min(total, hi + 1)]
    if any(a[1] == b[1] for a, b in zip(edge, edge[1:])):
        raise Pass("recipient_amount_ties")  # ORDER BY amount alone
    return {"page_metadata": _page_meta(page, limit, total),
            "results": [{"id": f"{r['recipient_hash']}-{r['recipient_level']}", "duns": r["recipient_unique_id"],
                         "uei": r["uei"], "name": r["recipient_name"], "recipient_level": r["recipient_level"],
                         "amount": _money(a)} for r, a in part]}


def _rows_after(db: Any, where: str, args: list[Any], today: dt.date) -> list[dict[str, Any]]:
    out = _rows(db, f"SELECT {', '.join(RCP_COLS)}, sum(federal_action_obligation) AS amount, count(*) AS n FROM tx "
                    f"WHERE action_date > ? AND ({where}) GROUP BY ALL", [today, *args])
    for r in out:
        r["amount"] = Decimal(0) if r["amount"] is None else Decimal(str(r["amount"]))
        r["n"] = int(r["n"] or 0)
    return out


# ---------------------------------------------------------------------------
# /autocomplete/recipient/
# ---------------------------------------------------------------------------

def _tokens(s: str) -> list[str]:
    return _TOKEN.findall(s.lower())


def _phrase_prefix(have: list[str], want: list[str]) -> str | None:
    """match_phrase_prefix on the standard analyzer: the words in order, the last a prefix. The matched last term."""
    n = len(want)
    for i in range(len(have) - n + 1):
        if have[i:i + n - 1] == want[:-1] and have[i + n - 1].startswith(want[-1]):
            return have[i + n - 1]
    return None


def autocomplete(body: dict[str, Any], today: dt.date | None = None) -> dict[str, Any]:
    """references/v2/views/recipients.py over the recipient index (one document per recipient_profile row): names
    matching the text (as a substring of the upper-cased name, the "contains" ngram field; as a phrase whose last word
    is a prefix; or every word), counted per name, most documents first, then by name. UEI / DUNS matches add rows
    whose name comes from the best-scoring document: those pass."""
    today = today or dt.date.today()
    con, _meta = ready(today)
    if set(body) - {"search_text", "limit"}:
        raise Pass("body_keys")
    text = body.get("search_text")
    if not isinstance(text, str) or not text.strip():
        raise Pass("search_text")
    try:
        limit = int(body.get("limit") or 10)
    except (TypeError, ValueError):
        raise Pass("limit")
    if not 1 <= limit <= 500:
        raise Pass("limit")
    if not _AC_TEXT.match(text):
        raise Pass("recipient_ac_chars")  # es_sanitize escapes or drops these; the analyzers differ on them
    up = text.upper()
    want = _tokens(text)
    if not want:
        raise Pass("search_text")
    # UEI / DUNS fields: a substring (ngram), the whole value or its prefix (one token).
    ids = con.execute("SELECT count(*) FROM recipient_profile WHERE contains(upper(uei), ?) OR "
                      "contains(recipient_unique_id, ?)", [up, up]).fetchone()[0]
    if ids:
        raise Pass("recipient_ac_id_match")
    # Names: candidates have the substring, or every word somewhere in them.
    like = " AND ".join("contains(lower(recipient_name), ?)" for _ in want)
    cand = con.execute(f"SELECT recipient_name, count(*) FROM recipient_profile WHERE recipient_name IS NOT NULL AND "
                       f"(contains(upper(recipient_name), ?) OR ({like})) GROUP BY 1", [up, *want]).fetchall()
    counts: dict[str, int] = {}
    prefix_only: list[tuple[str, str]] = []
    for name, n in cand:
        if up in name.upper() and _ASCII.match(name):
            counts[name] = n
            continue
        if not _ASCII.match(name):
            raise Pass("recipient_name_not_ascii")
        have = _tokens(name)
        every = all(w in have for w in want)
        last = _phrase_prefix(have, want)
        if not (every or last):
            continue
        if _JOINERS.search(name):
            raise Pass("recipient_ac_word_breaks")  # Unicode word breaks join these; the copy's tokens split them
        if not every:
            prefix_only.append((name, last))
        counts[name] = n
    if prefix_only:
        # match_phrase_prefix expands the last word to at most 50 index terms: beyond the first 50 (in term order)
        # live may or may not match.
        terms = set()
        for (name,) in con.execute("SELECT DISTINCT recipient_name FROM recipient_profile WHERE recipient_name IS NOT "
                                   "NULL AND contains(lower(recipient_name), ?)", [want[-1]]).fetchall():
            terms.update(t for t in _tokens(name) if t.startswith(want[-1]))
        first50 = set(sorted(terms)[:50])
        if any(last not in first50 for _n, last in prefix_only):
            raise Pass("recipient_ac_prefix_expansions")
    # Recipients new since the file whose transaction names match: live's index may hold them.
    m_cond = f"(contains(upper(recipient_name), ?) OR ({like}))"
    since = dt.date.fromisoformat(str(_meta["dump_date"])) - dt.timedelta(days=NEW_NAME_DAYS)
    _need_hot()
    recent = _rows(COPY.db(), f"SELECT DISTINCT {', '.join(RCP_COLS)} FROM hot.recipient_month WHERE "
                              f"fiscal_year * 12 + fiscal_month >= ? AND {m_cond}", [_ym(since), up, *want])
    recent += _assistance_matching(m_cond, [up, *want])
    _all_in_file(con, recent, parents=False)
    names = sorted(counts, key=lambda nm: (-counts[nm], nm.encode()))[:limit]
    results = [{"recipient_name": nm, "recipient_level": None, "uei": None, "duns": None} for nm in names]
    return {"count": len(results), "results": results, "messages": list(AC_MESSAGES)}
