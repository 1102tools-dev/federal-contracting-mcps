"""Answers from USAspending's own tables (the database download, build_dump.py): the eight hosted tools the contracts
copy could not answer exactly. Exact or Pass, as everywhere in the copy.

Used by server.py only when USASPENDING_DUMP_DB names the file; without it nothing here runs. The nightly delta file
(build_dump.py delta, USASPENDING_DUMP_DELTA_DB) carries what changed since the dump.

  search_recipients        /api/v2/recipient/                 rpt.recipient_profile, amounts recomputed nightly
  autocomplete_recipient   /api/v2/autocomplete/recipient/    the recipient index's rows (rpt.recipient_profile)
  get_recipient_profile    /api/v2/recipient/{id}/            rpt.recipient_lookup, duns, transactions
  get_recipient_children   /api/v2/recipient/children/{id}/   transactions by parent hash, recipient_profile
  search_subawards         /api/v2/subawards/                 rpt.subaward_search
  get_award_subaward_count /api/v2/awards/count/subaward/{id}/  award_search.subaward_count
  get_award_funding        /api/v2/awards/funding/            financial_accounts_by_awards and its joins
  get_award_detail         File C sums and subaward totals for award_detail.py (the rest from the contracts copy)

What keeps answers exact after the dump's date (each failure passes):
  - the file is at most MAX_AGE_DAYS old (USASPENDING_DUMP_MAX_AGE_DAYS, 45: one monthly dump plus slack);
  - recipients: the delta file is for this dump and today or yesterday, built from a contracts copy current within
    DELTA_MAX_LAG_DAYS (and the assistance copy whenever amounts include assistance); no recipient the answer could
    show is new since the dump or renamed in the newer data; every amount is the same under both restock windows;
  - subawards: the files-based subaward copy (subawards.py) holds the same rows for the award (count, numbers,
    amounts, dates), or the dump is at most SUBAWARDS_MAX_AGE_DAYS old;
  - File C: USAspending's submission snapshot (ref/filec_submissions.json, under its max age) shows no submission of
    the award's agencies that the dump lacks or that was published again since; no File C row that USAspending could
    still link to the award; the award's agencies agree with the contracts copy.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
from decimal import Decimal
from typing import Any, Callable

import duckdb

import award_detail as ad
import build_filec
import dump_tables as dtab

DB_PATH = os.environ.get("USASPENDING_DUMP_DB") or ""
DELTA_PATH = os.environ.get("USASPENDING_DUMP_DELTA_DB") or ""
MAX_AGE_DAYS = int(os.environ.get("USASPENDING_DUMP_MAX_AGE_DAYS", "45"))
SUBAWARDS_MAX_AGE_DAYS = int(os.environ.get("USASPENDING_DUMP_SUBAWARDS_MAX_AGE_DAYS", "3"))
DELTA_MAX_LAG_DAYS = 3
SNAPSHOT_MAX_HOURS = float(os.environ.get("USASPENDING_FILEC_SNAPSHOT_MAX_HOURS", "24"))
REF_DIR = ""  # set by server.py
SEARCH_START = dt.date(2007, 10, 1)
MAX_ROWS = 20_000


class Pass(Exception):
    """Replaced by server.Pass when server.py imports this module."""


_TLS = threading.local()
_LOCK = threading.Lock()
_STATE: dict[str, Any] = {"key": None, "meta": None, "dmeta": None, "error": None}


def enabled() -> bool:
    return bool(DB_PATH)


def _stat(path: str) -> tuple | None:
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def version() -> Any:
    if not DB_PATH:
        return None
    return (_stat(DB_PATH), _stat(DELTA_PATH), dt.date.today().isoformat())


def begin() -> None:
    _TLS.data_date = None


def used_data_date() -> str | None:
    return getattr(_TLS, "data_date", None)


def _use(day: str | None) -> None:
    if day:
        cur = getattr(_TLS, "data_date", None)
        _TLS.data_date = day if cur is None else min(cur, day)


def _today() -> dt.date:
    return dt.date.today()


def _connection() -> Any:
    st = (_stat(DB_PATH), _stat(DELTA_PATH))
    if st[0] is None:
        raise Pass("dump_missing")
    if getattr(_TLS, "stat", None) != st:
        old = getattr(_TLS, "con", None)
        try:
            old and old.close()
        except Exception:
            pass
        con = duckdb.connect(DB_PATH, read_only=True, config={"threads": 1, "memory_limit": "1GB"})
        alias = None
        if st[1] is not None:
            # Connections to one file share its catalog, so the delta is attached once under a name of its own
            # version (a new delta file gets a new name; the queries' dl. prefix is rewritten to it).
            alias = f"dl_{st[1][0]}_{st[1][1]}"
            con.execute("ATTACH IF NOT EXISTS '" + DELTA_PATH.replace("'", "''") + f"' AS {alias} (READ_ONLY)")
        _TLS.con, _TLS.stat = _Con(con, alias), st
    return _TLS.con


_DL = re.compile(r"\bdl\.")


class _Con:
    """A connection whose SQL names the delta file `dl`."""

    def __init__(self, con: Any, alias: str | None):
        self.con, self.alias = con, alias

    def execute(self, sql: str, args: Any = None) -> Any:
        if self.alias:
            sql = _DL.sub(self.alias + ".", sql)
        return self.con.execute(sql, args) if args is not None else self.con.execute(sql)

    def close(self) -> None:
        self.con.close()


def ready() -> tuple[Any, dict[str, Any]]:
    if not DB_PATH:
        raise Pass("dump_off")
    con = _connection()
    with _LOCK:
        meta = _STATE["meta"] if _STATE["key"] == _TLS.stat else None
    if meta is None:
        try:
            meta = json.loads(con.execute("SELECT v FROM meta WHERE k = 'meta'").fetchone()[0])
            dmeta = None
            if _TLS.stat[1] is not None:
                dmeta = json.loads(con.execute("SELECT v FROM dl.dmeta WHERE k = 'meta'").fetchone()[0])
        except (duckdb.Error, TypeError, ValueError) as e:
            with _LOCK:
                _STATE["error"] = type(e).__name__
            raise Pass("dump_unreadable") from None
        with _LOCK:
            _STATE.update(key=_TLS.stat, meta=meta, dmeta=dmeta, error=None)
    if meta.get("schema") != 1:
        raise Pass("dump_schema")
    try:
        age = (_today() - dt.date.fromisoformat(str(meta.get("dump_date")))).days
    except ValueError:
        raise Pass("dump_date") from None
    if not 0 <= age <= MAX_AGE_DAYS:
        raise Pass("dump_old")
    return con, meta


def _delta(need_assistance: bool) -> dict[str, Any]:
    """The delta's meta when it is usable for today's answers, else Pass."""
    con, meta = ready()
    with _LOCK:
        dmeta = _STATE["dmeta"]
    if not dmeta:
        raise Pass("dump_no_delta")
    if dmeta.get("dump_zip") != meta.get("zip") or dmeta.get("dump_built_at") != meta.get("built_at"):
        raise Pass("dump_delta_other_dump")
    today = _today()
    try:
        made_for = dt.date.fromisoformat(str(dmeta.get("today")))
        through = dt.date.fromisoformat(str(dmeta.get("contracts_changes_through")))
    except ValueError:
        raise Pass("dump_delta_dates") from None
    if (today - made_for).days not in (0, 1) or (today - through).days > DELTA_MAX_LAG_DAYS:
        raise Pass("dump_delta_stale")
    if need_assistance:
        try:
            checked = dt.date.fromisoformat(str(dmeta.get("assistance_checked_through")))
        except ValueError:
            raise Pass("dump_delta_no_assistance") from None
        if not dmeta.get("assistance") or (today - checked).days > DELTA_MAX_LAG_DAYS:
            raise Pass("dump_delta_no_assistance")
    return dmeta


def health() -> dict[str, Any]:
    if not DB_PATH:
        return {"enabled": False}
    out: dict[str, Any] = {"enabled": True, "present": _stat(DB_PATH) is not None,
                           "delta_present": _stat(DELTA_PATH) is not None}
    try:
        _con, meta = ready()
        out.update(ready=True, dump_date=meta.get("dump_date"), built_at=meta.get("built_at"))
        try:
            d = _delta(False)
            out.update(delta_ready=True, delta_today=d.get("today"), delta_counts=d.get("counts"))
        except Pass as p:
            out.update(delta_ready=False, delta_reason=str(p))
    except Pass as p:
        out.update(ready=False, reason=str(p))
    with _LOCK:
        out["error"] = _STATE["error"]
    return out


def _money(v: Any) -> float | None:
    return None if v is None else float(v)


def _page_meta(page: int, limit: int, n_plus: int) -> dict[str, Any]:
    has_next = n_plus > limit
    return {"page": page, "next": page + 1 if has_next else None, "previous": page - 1 if page > 1 else None,
            "hasNext": has_next, "hasPrevious": page > 1}


def _int(v: Any, default: int, lo: int, hi: int | None, what: str) -> int:
    if v is None:
        return default
    if not isinstance(v, int) or isinstance(v, bool) or v < lo or (hi is not None and v > hi):
        raise Pass(f"{what}_value")
    return v


def _ties(keys: list[Any], lo: int, hi: int) -> bool:
    """True when two neighbouring sort keys are equal anywhere from the row before the page to the row after it."""
    window = keys[max(lo - 1, 0):hi + 1]
    return any(a == b for a, b in zip(window, window[1:]))


def _collation_guard(vals: list[Any], reason: str) -> None:
    from filec import collation_safe
    texts = [v for v in vals if isinstance(v, str)]
    for a, b in zip(texts, texts[1:]):
        if a != b and not collation_safe(min(a, b), max(a, b)):
            raise Pass(reason)


# ---------------------------------------------------------------------------
# Recipients
# ---------------------------------------------------------------------------

SPECIAL_CASES = ("MULTIPLE RECIPIENTS", "REDACTED DUE TO PII", "MULTIPLE FOREIGN RECIPIENTS", "PRIVATE INDIVIDUAL",
                 "INDIVIDUAL RECIPIENT", "MISCELLANEOUS FOREIGN AWARDEES")
AWARD_TYPES = {"contracts": ("c", "contract"), "grants": ("g", "grant"), "direct_payments": ("dp", "direct payment"),
               "loans": ("l", "loans"), "other_financial_assistance": ("o", "other")}
LEVELS = ("P", "C", "R")
_RECIPIENT_ID = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-([PCR])$")
LOAN_TYPES = ("07", "08", "F003", "F004")

# SAM functional data dictionary (usaspending-api data/sam_functional_data_dictionary.csv): SAM business type and
# entity structure codes -> the FPDS flag names get_business_categories reads (codes without a flag are left out).
SAM_CODES = {"JT": "sba_certified_8_a_joint_ve", "A7": "the_ability_one_program", "2R": "us_federal_government",
             "2F": "us_state_government", "12": "us_local_government", "3I": "us_tribal_government",
             "CY": "foreign_government", "20": "foreign_owned_and_located", "1D": "small_agricultural_coopera",
             "LJ": "limited_liability_corporat", "XS": "subchapter_s_corporation", "MF": "manufacturer_of_goods",
             "2X": "for_profit_organization", "A8": "nonprofit_organization", "2U": "other_not_for_profit_organ",
             "HK": "community_developed_corpor", "A3": "labor_surplus_area_firm", "A5": "veteran_owned_business",
             "QF": "service_disabled_veteran_o", "A2": "woman_owned_business", "23": "minority_owned_business",
             "FR": "asian_pacific_american_own", "QZ": "subcontinent_asian_asian_i", "OY": "black_american_owned_busin",
             "PI": "hispanic_american_owned_bu", "NB": "native_american_owned_busi", "ZZ": "other_minority_owned_busin",
             "8W": "women_owned_small_business", "27": "self_certified_small_disad", "8E": "economically_disadvantaged",
             "8C": "joint_venture_women_owned", "8D": "joint_venture_economically", "NG": "federal_agency",
             "QW": "federally_funded_research", "C8": "city_local_government", "C7": "county_local_government",
             "ZR": "inter_municipal_local_gove", "MG": "local_government_owned", "C6": "municipality_local_governm",
             "H6": "school_district_local_gove", "TW": "transit_authority", "UD": "council_of_governments",
             "8B": "housing_authorities_public", "86": "interstate_entity", "KM": "planning_commission",
             "T4": "port_authority", "H2": "community_development_corp", "6D": "domestic_shelter",
             "M8": "educational_institution", "G6": "c1862_land_grant_college", "G7": "c1890_land_grant_college",
             "G8": "c1994_land_grant_college", "HB": "historically_black_college", "1A": "minority_institution",
             "1R": "private_university_or_coll", "ZW": "school_of_forestry", "GW": "hispanic_servicing_institu",
             "OH": "state_controlled_instituti", "HS": "tribal_college", "QU": "veterinary_college",
             "G3": "alaskan_native_servicing_i", "G5": "native_hawaiian_servicing", "BZ": "foundation",
             "80": "hospital_flag", "FY": "veterinary_hospital", "HQ": "dot_certified_disadvantage",
             "05": "alaskan_native_owned_corpo", "OW": "american_indian_owned_busi", "XY": "indian_tribe_federally_rec",
             "8U": "native_hawaiian_owned_busi", "1B": "tribally_owned_business", "FO": "township_local_government",
             "TR": "airport_authority", "2J": "sole_proprietorship", "2K": "partnership_or_limited_lia",
             "2L": "corporate_entity_not_tax_e", "8H": "corporate_entity_tax_exemp", "2A": "us_government_entity",
             "X6": "international_organization"}


def _one_level(levels: Any) -> str | None:
    """RecipientProfile.return_one_level: C, then R, then P."""
    lv = dtab.pg_array(levels) if isinstance(levels, str) else (levels or [])
    for x in ("C", "R", "P"):
        if x in lv:
            return x
    return None


def _renamed(con: Any, hashes: list[str]) -> bool:
    if not hashes:
        return False
    return bool(con.execute("SELECT count(*) FROM dl.rcp_renamed WHERE recipient_hash IN (SELECT unnest(?))",
                            [hashes]).fetchone()[0])


def search_recipients(body: Any) -> dict[str, Any]:
    """POST /api/v2/recipient/ (list_recipients.py get_recipients): rpt.recipient_profile filtered on the keyword
    (name contains the upper-cased keyword, or DUNS / UEI contains it as given) and the award type (award_types
    overlap), placeholder names left out, sorted on one column with no tie-breaker."""
    if not isinstance(body, dict) or set(body) - {"keyword", "award_type", "sort", "order", "limit", "page"}:
        raise Pass("body_keys")
    award_type = body.get("award_type") or "all"
    if award_type != "all" and award_type not in AWARD_TYPES:
        raise Pass("recipient_award_type")
    sort = body.get("sort") or "amount"
    order = body.get("order") or "desc"
    if sort not in ("amount", "name", "duns", "uei") or order not in ("asc", "desc"):
        raise Pass("recipient_sort")
    limit = _int(body.get("limit"), 50, 1, 1000, "limit")
    page = _int(body.get("page"), 1, 1, None, "page")
    keyword = body.get("keyword")
    if keyword is not None and (not isinstance(keyword, str) or not keyword.strip()):
        raise Pass("recipient_keyword")
    con, meta = ready()
    dmeta = _delta(need_assistance=award_type not in ("contracts",))
    where, args = [], []
    if keyword is not None:
        where.append("(strpos(recipient_name, ?) > 0 OR strpos(recipient_unique_id, ?) > 0 OR strpos(uei, ?) > 0)")
        args += [keyword.upper(), keyword, keyword]
        new = con.execute("SELECT count(*) FROM dl.rcp_new WHERE strpos(name, ?) > 0 OR strpos(recipient_unique_id, ?) "
                          "> 0 OR strpos(recipient_uei, ?) > 0", [keyword.upper(), keyword, keyword]).fetchone()[0]
        flip = con.execute("SELECT count(*) FROM dl.rcp_renamed r JOIN rl USING (recipient_hash) WHERE "
                           "(strpos(r.name, ?) > 0) <> (strpos(rl.legal_business_name, ?) > 0)",
                           [keyword.upper(), keyword.upper()]).fetchone()[0]
        if flip:
            raise Pass("recipient_renamed")
    else:
        new = con.execute("SELECT count(*) FROM dl.rcp_new").fetchone()[0]
    if new:
        raise Pass("recipient_new_since_dump")
    where.append("(recipient_name IS NULL OR recipient_name NOT IN (SELECT unnest(?)))")
    args.append(list(SPECIAL_CASES))
    answers = []
    for win in ("t", "y"):
        amt = f"amt_{win}_total" if award_type == "all" else f"amt_{win}_{AWARD_TYPES[award_type][0]}"
        w = list(where)
        if award_type != "all":
            w.append(f"list_contains(types_{win}, ?)")
        a = list(args) + ([AWARD_TYPES[award_type][1]] if award_type != "all" else [])
        col = {"amount": amt, "name": "recipient_name", "duns": "recipient_unique_id", "uei": "uei"}[sort]
        if sort in ("name", "duns"):
            nulls = "NULLS LAST"
        elif sort == "uei":
            nulls = "NULLS FIRST" if order == "desc" else "NULLS LAST"
        else:
            nulls = ""
        cond = " AND ".join(w)
        total = con.execute(f"SELECT count(*) FROM dl.rp_now WHERE {cond}", a).fetchone()[0]
        offset = (page - 1) * limit
        lo = max(offset - 1, 0)
        rows = con.execute(f"SELECT recipient_hash, recipient_level, recipient_unique_id, uei, recipient_name, "
                           f"coalesce({amt}, 0) AS amount, {col} AS k FROM dl.rp_now WHERE {cond} "
                           f"ORDER BY {col} {order.upper()} {nulls} LIMIT {offset + limit + 1 - lo} OFFSET {lo}",
                           a).fetchall()
        keys = [r[6] for r in rows]
        start = offset - lo
        if _ties(keys, start, start + limit):
            raise Pass("sort_ties")
        if sort != "amount":
            _collation_guard(keys, "recipient_collation")
        page_rows = rows[start:start + limit]
        answers.append((total, [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in page_rows]))
    if answers[0] != answers[1]:
        raise Pass("recipient_window_edge")  # live's last restock may have used either day's window
    total, page_rows = answers[0]
    if _renamed(con, [r[0] for r in page_rows]):
        raise Pass("recipient_renamed")
    _use(dmeta.get("contracts_changes_through"))
    has_next = limit * page < total
    has_prev = page > 1 and limit * (page - 2) < total  # get_pagination_metadata
    return {"page_metadata": {"page": page, "total": total, "limit": limit,
                              "next": page + 1 if has_next else None, "previous": page - 1 if has_prev else None,
                              "hasNext": has_next, "hasPrevious": has_prev},
            "results": [{"id": f"{h}-{lvl}", "duns": duns, "uei": uei, "name": name, "recipient_level": lvl,
                         "amount": float(amount)} for h, lvl, duns, uei, name, amount in page_rows]}


_WORD_SPLIT = (re.compile(r"[^0-9A-Z]+"), re.compile(r"[^0-9A-Z.'&]+"))  # two readings of the standard tokenizer


def _tokens(text: str, rx: re.Pattern) -> list[str]:
    return [t.strip(".'&") for t in rx.split(text.upper()) if t.strip(".'&")]


def _ac_match(name: str, text: str, tokens_by: list[list[str]]) -> tuple[bool, bool]:
    """(matches, ambiguous) for one recipient name under live's recipient autocomplete query: the text as a
    substring (the ngram `contains` field), the text's words as a phrase whose last word may be partial, or all of
    its words in any order. Ambiguous when the two tokenizer readings disagree, or when only the phrase-prefix rule
    matches (Elasticsearch expands the partial word to at most 50 terms per shard)."""
    up = name.upper()
    sub = text in up
    results = []
    phrase_only = False
    for rx, want in zip(_WORD_SPLIT, tokens_by):
        have = _tokens(up, rx)
        every = bool(want) and all(w in have for w in want)
        n = len(want)
        phrase = bool(want) and any(have[i:i + n - 1] == want[:-1] and have[i + n - 1].startswith(want[-1])
                                    for i in range(len(have) - n + 1))
        results.append(sub or every or phrase)
        phrase_only = phrase_only or (phrase and not sub and not every)
    return results[0], results[0] != results[1] or phrase_only


def autocomplete_recipient(body: Any) -> dict[str, Any]:
    """POST /api/v2/autocomplete/recipient/ (references/v2/views/recipients.py): terms buckets of recipient names,
    then UEIs, then DUNS, each ordered by row count then value, at most `limit` of each. Answered only when every
    shard returns every matching value (no more distinct matches than Elasticsearch's shard size, limit x 1.5 + 10),
    so the counts and the cut are exact."""
    if not isinstance(body, dict) or set(body) - {"search_text", "limit"}:
        raise Pass("body_keys")
    text = body.get("search_text")
    if not isinstance(text, str):
        raise Pass("search_text")
    up = re.sub(r'([|{}()?\\"+\[\]<>])', "", text).upper().strip()  # es_sanitize's removals, upper-cased
    if not up or not re.fullmatch(r"[0-9A-Z ]+", up) or "  " in up:
        raise Pass("search_text_form")  # punctuation is escaped and analyzed in ways not reproduced here
    limit = _int(body.get("limit"), 10, 1, 500, "limit")
    shard_size = int(limit * 1.5 + 10)
    con, meta = ready()
    dmeta = _delta(need_assistance=False)
    tokens_by = [_tokens(up, rx) for rx in _WORD_SPLIT]
    words = tokens_by[0]
    cand = con.execute("SELECT recipient_name, recipient_hash FROM rp WHERE recipient_name IS NOT NULL AND "
                       + " AND ".join(["strpos(upper(recipient_name), ?) > 0"] * len(words)), words).fetchall()
    counts: dict[str, int] = {}
    hashes: set[str] = set()
    for name, h in cand:
        ok, amb = _ac_match(name, up, tokens_by)
        if amb:
            raise Pass("ac_tokenizer")
        if ok:
            counts[name] = counts.get(name, 0) + 1
            hashes.add(h)
    if len(counts) > shard_size:
        raise Pass("ac_shard_cut")
    new = con.execute("SELECT name FROM dl.rcp_new WHERE name IS NOT NULL").fetchall()
    if any(_ac_match(n, up, tokens_by)[0] for (n,) in new):
        raise Pass("recipient_new_since_dump")
    results = [{"recipient_name": n, "recipient_level": None, "uei": None, "duns": None}
               for n, _c in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]]
    if len(words) == 1:  # a single word can also be inside a UEI or DUNS (their `contains` fields)
        for field, out_key in (("uei", "uei"), ("recipient_unique_id", "duns")):
            got = con.execute(f"SELECT {field}, count(*), list(DISTINCT recipient_name), list(recipient_hash) FROM rp "
                              f"WHERE strpos(upper({field}), ?) > 0 GROUP BY 1", [up]).fetchall()
            if len(got) > shard_size:
                raise Pass("ac_shard_cut")
            if any(len(names) != 1 for _v, _c, names, _h in got):
                raise Pass("ac_name_ambiguous")  # top_hits picks one document's name by score
            for _v, _c, _n, hs in got:
                hashes.update(hs)
            for v, _c, names, _h in sorted(got, key=lambda r: (-r[1], r[0]))[:limit]:
                results.append({"recipient_name": names[0], "recipient_level": None, "uei": None, "duns": None,
                                out_key: v})
    if _renamed(con, sorted(hashes)):
        raise Pass("recipient_renamed")
    if not results:
        raise Pass("ac_no_match")  # live's empty answer also depends on the index's own analysis; let it say so
    _use(dmeta.get("contracts_changes_through"))
    return {"count": len(results), "results": results,
            "messages": ["The response value of 'recipient_level' is deprecated to avoid to confusion when returning "
                         "only a single Recipient in the response. The request value of 'recipient_levels' will "
                         "continue to limit the response."]}


def _year_window(params: Any) -> tuple[dt.date, dt.date]:
    """reshape_filters' time period for year: latest (today less one year to today), all (2007-10-01 to today) or a
    fiscal year; both ends included."""
    params = params or {}
    if set(params) - {"year"}:
        raise Pass("params")
    year = str(params.get("year") or "latest")
    today = _today()
    if year == "latest":
        try:
            start = today.replace(year=today.year - 1)
        except ValueError:
            start = today.replace(year=today.year - 1, day=28)
        return start, today
    if year == "all":
        return SEARCH_START, today
    if year.isdigit():
        fy = int(year)
        return dt.date(fy - 1, 10, 1), dt.date(fy, 9, 30)
    raise Pass("recipient_year")


def _totals_sql(level: str) -> tuple[str, str]:
    """(dump rows, delta rows) filters of obtain_recipient_totals' recipient_id filter (_RecipientId)."""
    if level == "P":
        return "parent_recipient_hash = ?", "parent_recipient_hash = ?"
    if level == "C":
        return "recipient_hash = ?", "recipient_hash = ?"
    return ("recipient_hash = ? AND (parent_uei IS NULL OR parent_uei = '')",
            "recipient_hash = ? AND (parent_uei IS NULL OR parent_uei = '')")


def _totals(con: Any, h: str, level: str, start: dt.date, end: dt.date) -> tuple[Decimal, int, Decimal, int]:
    src = "ts_parent" if level == "P" else "ts"
    f_dump, f_dl = _totals_sql(level)
    loans = list(LOAN_TYPES)
    sql = (f"SELECT coalesce(sum(generated_pragmatic_obligation), 0), count(*), "
           f"coalesce(sum(CASE WHEN type IN (SELECT unnest(?)) THEN face_value_loan_guarantee END), 0), "
           f"count(CASE WHEN type IN (SELECT unnest(?)) THEN 1 END) FROM ("
           f"SELECT generated_pragmatic_obligation, face_value_loan_guarantee, type FROM {src} WHERE {f_dump} "
           f"AND action_date BETWEEN ? AND ? AND transaction_unique_id NOT IN "
           f"(SELECT transaction_unique_id FROM dl.dtx) "
           f"UNION ALL SELECT generated_pragmatic_obligation, face_value_loan_guarantee, type FROM dl.dtx "
           f"WHERE {f_dl} AND action_date BETWEEN ? AND ?)")
    amt, n, loan_amt, loan_n = con.execute(sql, [loans, loans, h, start, end, h, start, end]).fetchone()
    return Decimal(amt), int(n), Decimal(loan_amt), int(loan_n)


def _cleanup_location(con: Any, loc: dict[str, Any]) -> dict[str, Any]:
    if loc.get("country_code") == "UNITED STATES":
        loc["country_code"] = "USA"
    if loc.get("country_code") and not loc.get("country_name"):
        row = con.execute("SELECT country_name FROM ref_country_code WHERE country_code = ? LIMIT 1",
                          [loc["country_code"]]).fetchone()
        loc["country_name"] = row[0] if row else None
    cd = loc.get("congressional_code")
    if cd:
        if "." in cd:
            cd = cd[: cd.rindex(".")]
        if len(cd) == 4:
            cd = cd[2:]
        loc["congressional_code"] = cd
    return loc


def _business_types(con: Any, name: str | None, uei: str | None, h: str) -> list[str]:
    """extract_business_categories: SAM's latest record for the name and UEI (duns table), plus the latest
    transaction's business categories."""
    if name in SPECIAL_CASES:
        return []
    cats: set[str] = set()
    rows = con.execute("SELECT update_date, business_types_codes, entity_structure FROM dn WHERE legal_business_name = ? "
                       "AND uei = ? ORDER BY update_date DESC", [name, uei]).fetchall()
    if rows:
        top = [r for r in rows if r[0] == rows[0][0]]
        if len({(r[1], r[2]) for r in top}) > 1:
            raise Pass("recipient_sam_record_ties")  # order_by("-update_date").first(): ties have no order
        codes = dtab.pg_array(top[0][1]) or []
        if top[0][2]:
            codes = codes + [top[0][2]]
        flags = {ad.BIZ_FLAGS[SAM_CODES[c]]: "t" for c in codes if c in SAM_CODES and SAM_CODES[c] in ad.BIZ_FLAGS}
        cats |= set(ad.business_category_slugs(flags))
    newer = con.execute("SELECT business_categories, ambiguous FROM dl.rcp_biz_new WHERE recipient_hash = ?",
                        [h]).fetchone()
    if newer is not None:
        if newer[1]:
            raise Pass("recipient_latest_transaction_unknown")
        cats |= set(dtab.pg_array(newer[0]) or [])
    else:
        row = con.execute("SELECT business_categories FROM rcp_biz WHERE recipient_hash = ?", [h]).fetchone()
        if row and row[0]:
            cats |= set(dtab.pg_array(row[0]) or [])
    return sorted(cats)


def recipient_profile(rid: str, params: Any) -> dict[str, Any]:
    """GET /api/v2/recipient/{hash}-{level}/ (recipients.py RecipientOverView)."""
    m = _RECIPIENT_ID.match(rid or "")
    if not m:
        raise Pass("recipient_id")
    h, level = m.group(1), m.group(2)
    start, end = _year_window(params)
    con, meta = ready()
    dmeta = _delta(need_assistance=True)  # totals cover every award type
    if not con.execute("SELECT count(*) FROM rp WHERE recipient_hash = ? AND recipient_level = ?",
                       [h, level]).fetchone()[0]:
        raise Pass("recipient_not_found")  # live answers 400 (or the recipient is new since the dump)
    if _renamed(con, [h]):
        raise Pass("recipient_renamed")
    lk = con.execute("SELECT duns, uei, legal_business_name, alternate_names, address_line_1, address_line_2, city, "
                     "state, zip5, zip4, country_code, congressional_district FROM rl WHERE recipient_hash = ?",
                     [h]).fetchone()
    if lk is None:
        raise Pass("recipient_not_in_lookup")
    duns, uei, name = lk[0], lk[1], lk[2]
    if not (name or duns or uei):
        raise Pass("recipient_not_found")
    parents: list[dict[str, Any]] = []
    rid_out = f"{h}-{level}"
    if level == "C":
        aff = con.execute("SELECT recipient_affiliations FROM rp WHERE recipient_hash = ? AND recipient_level = 'C'",
                          [h]).fetchone()
        ueis = dtab.pg_array(aff[0]) if aff else []
        if uei and con.execute("SELECT count(*) FROM dl.dtx WHERE recipient_uei = ? AND parent_uei IS NOT NULL AND "
                               "parent_uei NOT IN (SELECT unnest(?))", [uei, ueis or [""]]).fetchone()[0]:
            raise Pass("recipient_parent_new_since_dump")
        for pu in ueis or []:
            p = con.execute("SELECT recipient_hash, uei, duns, legal_business_name FROM rl WHERE uei = ? "
                            "ORDER BY update_date DESC LIMIT 2", [pu]).fetchall()
            if len(p) > 1 and p[0] != p[1]:
                raise Pass("recipient_parent_ambiguous")
            if p:
                ph, puei, pduns, pname = p[0]
                parents.append({"parent_duns": pduns, "parent_name": pname, "parent_id": f"{ph}-P", "parent_uei": puei})
            else:
                parents.append({"parent_duns": None, "parent_name": None, "parent_id": None, "parent_uei": None})
    elif level == "P":
        parents = [{"parent_id": rid_out, "parent_duns": duns, "parent_uei": uei, "parent_name": name}]
    location = {"address_line1": lk[4], "address_line2": lk[5], "address_line3": None, "foreign_province": None,
                "city_name": lk[6], "county_name": None, "state_code": lk[7], "zip": lk[8], "zip4": lk[9],
                "foreign_postal_code": None, "country_name": None, "country_code": lk[10],
                "congressional_code": lk[11]}
    location = _cleanup_location(con, location)
    business = _business_types(con, name, uei, h)
    amt, n, loan_amt, loan_n = _totals(con, h, level, start, end)
    first = parents[0] if parents else {}
    _use(dmeta.get("contracts_changes_through"))
    return {"name": name, "alternate_names": sorted(dtab.pg_array(lk[3]) or []), "duns": duns, "uei": uei,
            "recipient_id": rid_out, "recipient_level": level, "parent_id": first.get("parent_id"),
            "parent_name": first.get("parent_name"), "parent_duns": first.get("parent_duns"),
            "parent_uei": first.get("parent_uei"), "parents": parents, "business_types": business,
            "location": location,
            "total_transaction_amount": float(amt) if n else 0, "total_transactions": n,
            "total_face_value_loan_amount": float(loan_amt) if n else 0, "total_face_value_loan_transactions": loan_n}


MAX_CHILDREN = 2500  # below Elasticsearch's exact cardinality range (the bucket count live asks for)


def recipient_children(ident: str, params: Any) -> list[dict[str, Any]]:
    """GET /api/v2/recipient/children/{uei or duns}/ (recipients.py ChildRecipients): the parent's transactions
    grouped by child (recipient hash and level), by count then key, then (unless year=all) the parent's other
    children at 0. The zero-amount children come in no fixed order upstream (no ORDER BY); here by UEI."""
    if not isinstance(ident, str) or not re.fullmatch(r"[0-9]{9}|[0-9a-zA-Z]{12}", ident):
        raise Pass("recipient_children_id")
    params = params or {}
    year = str(params.get("year") or "latest")
    start, end = _year_window(params)
    con, meta = ready()
    dmeta = _delta(need_assistance=True)
    if len(ident) == 9:
        row = con.execute("SELECT recipient_hash FROM rl WHERE duns = ? ORDER BY id LIMIT 1", [ident]).fetchone()
    else:
        row = con.execute("SELECT recipient_hash FROM rl WHERE uei = ? LIMIT 1", [ident.upper()]).fetchone()
    if not row:
        raise Pass("recipient_not_found")
    ph = row[0]
    buckets = con.execute(
        "SELECT recipient_hash, levels, sum(generated_pragmatic_obligation) AS amt, count(*) AS n FROM ("
        "SELECT recipient_hash, recipient_levels AS levels, generated_pragmatic_obligation FROM ts_parent "
        "WHERE parent_recipient_hash = ? AND action_date BETWEEN ? AND ? AND transaction_unique_id NOT IN "
        "(SELECT transaction_unique_id FROM dl.dtx) UNION ALL SELECT recipient_hash, levels, "
        "generated_pragmatic_obligation FROM dl.dtx WHERE parent_recipient_hash = ? AND action_date BETWEEN ? AND ?"
        ") GROUP BY ALL", [ph, start, end, ph, start, end]).fetchall()
    grouped: dict[str, list] = {}
    for h, levels, amt, n in buckets:
        lv = _one_level(levels)
        key = "" if h is None else f"{h}/{lv or ''}"
        g = grouped.setdefault(key, [Decimal(0), 0])
        g[0] += Decimal(amt or 0)
        g[1] += int(n)
    if len(grouped) > MAX_CHILDREN:
        raise Pass("children_too_many")
    ordered = sorted(grouped.items(), key=lambda kv: (-kv[1][1], kv[0]))
    hashes = [k.split("/")[0] for k, _v in ordered if k]
    info = {r[0]: r[1:] for r in con.execute("SELECT recipient_hash, uei, duns, legal_business_name FROM rl "
                                             "WHERE recipient_hash IN (SELECT unnest(?))", [hashes or [""]]).fetchall()}
    results = []
    for key, (amt, _n) in ordered:
        rh = key.split("/")[0] if key else None
        u, d, nm = info.get(rh, (None, None, None))
        results.append({"recipient_id": f"{rh}-C", "name": nm, "duns": d, "uei": u, "amount": float(amt)})
    if year != "all":
        prow = con.execute("SELECT recipient_affiliations, uei FROM rp WHERE recipient_hash = ? AND "
                           "recipient_level = 'P'", [ph]).fetchone()
        if not prow:
            raise Pass("recipient_not_parent")  # live answers 400
        child_ueis = dtab.pg_array(prow[0]) or []
        if prow[1] and con.execute("SELECT count(*) FROM dl.dtx WHERE parent_uei = ? AND recipient_uei IS NOT NULL "
                                   "AND recipient_uei NOT IN (SELECT unnest(?))",
                                   [prow[1], child_ueis or [""]]).fetchone()[0]:
            raise Pass("recipient_child_new_since_dump")
        found = {r["uei"] for r in results}
        missing = [u for u in child_ueis if u not in found]
        for h2, nm, d, u in con.execute("SELECT recipient_hash, recipient_name, recipient_unique_id, uei FROM rp WHERE "
                                        "uei IN (SELECT unnest(?)) AND recipient_level = 'C' ORDER BY uei, "
                                        "recipient_hash", [missing or [""]]).fetchall():
            results.append({"recipient_id": f"{h2}-C", "name": nm, "duns": d, "uei": u, "amount": 0})
    all_hashes = [r["recipient_id"][:-2] for r in results]
    if _renamed(con, [x for x in all_hashes if x != "None"]):
        raise Pass("recipient_renamed")
    states = {r[0]: r[1] for r in con.execute("SELECT recipient_hash, state FROM rl WHERE recipient_hash IN "
                                              "(SELECT unnest(?))", [all_hashes or [""]]).fetchall()}
    for r in results:
        k = r["recipient_id"][:-2]
        if k in states:
            r["state_province"] = states[k]
    _use(dmeta.get("contracts_changes_through"))
    return results


# ---------------------------------------------------------------------------
# Subawards
# ---------------------------------------------------------------------------

SUB_SORTS = {"id": "broker_subaward_id", "subaward_number": "subaward_number", "description": "subaward_description",
             "action_date": "sub_action_date", "amount": "subaward_amount",
             "recipient_name": "sub_awardee_or_recipient_legal"}
SUB_TEXT = {"subaward_number", "description", "recipient_name"}


def _sub_fresh(con: Any, meta: dict[str, Any], award_key: str | None,
               files_rows: Callable[[str], list[tuple]] | None) -> None:
    """The dump's rows for the award still hold: the files-based subaward copy has the same rows (its own data date
    then stands), or the dump is young enough (the dump's date stands)."""
    age = (_today() - dt.date.fromisoformat(meta["dump_date"])).days
    if award_key is not None and files_rows is not None:
        try:
            have = sorted((_sub_key(r) for r in files_rows(award_key)), key=repr)
        except Pass:
            have = None  # the files copy cannot vouch (its own reason): the age rule decides
        if have is not None:
            mine = sorted((_sub_key(r) for r in con.execute(
                "SELECT subaward_number, subaward_amount, sub_action_date FROM sub WHERE unique_award_key = ?",
                [award_key]).fetchall()), key=repr)
            if have != mine:
                raise Pass("dump_subawards_changed")
            return
    if age > SUBAWARDS_MAX_AGE_DAYS:
        raise Pass("dump_subawards_old")
    _use(meta.get("dump_date"))


def _sub_key(r: tuple) -> tuple:
    n, amount, day = r[:3]
    if isinstance(day, dt.datetime):
        day = day.date()
    return (n, None if amount is None else Decimal(str(amount)).quantize(Decimal("0.01")), day)


def subawards_search(body: Any, files_rows: Callable[[str], list[tuple]] | None = None) -> dict[str, Any]:
    """POST /api/v2/subawards/ (awards/v2/views/subawards.py): subaward_search rows of the award (or every row),
    ordered by the sort column (desc NULLS LAST, asc NULLS FIRST) then broker_subaward_id."""
    if not isinstance(body, dict) or set(body) - {"page", "limit", "sort", "order", "award_id"}:
        raise Pass("subawards_body")
    limit = _int(body.get("limit"), 10, 1, 100, "limit")
    page = _int(body.get("page"), 1, 1, None, "page")
    sort = body.get("sort", "subaward_number")
    order = body.get("order", "desc")
    if sort not in SUB_SORTS or order not in ("asc", "desc"):
        raise Pass("subawards_sort")
    award_id = body.get("award_id")
    con, meta = ready()
    if award_id is None:
        where, args, key = "TRUE", [], None
    elif isinstance(award_id, int) and not isinstance(award_id, bool):
        row = con.execute("SELECT generated_unique_award_id FROM aw WHERE award_id = ?", [award_id]).fetchone()
        key = row[0] if row else None
        where, args = "award_id = ?", [award_id]
    elif isinstance(award_id, str) and award_id.strip():
        key = award_id.strip()
        where, args = "unique_award_key = ?", [key]
    else:
        raise Pass("award_id_form")
    _sub_fresh(con, meta, key, files_rows)
    col = SUB_SORTS[sort]
    direction = "DESC NULLS LAST" if order == "desc" else "ASC NULLS FIRST"
    tie = "DESC" if order == "desc" else "ASC"
    offset = (page - 1) * limit
    lo = max(offset - 1, 0)
    rows = con.execute(f"SELECT broker_subaward_id, subaward_number, subaward_description, sub_action_date, "
                       f"subaward_amount, sub_awardee_or_recipient_legal, {col} FROM sub WHERE {where} "
                       f"ORDER BY {col} {direction}, broker_subaward_id {tie} LIMIT {offset + limit + 2 - lo} "
                       f"OFFSET {lo}", args).fetchall()
    if sort in SUB_TEXT:
        _collation_guard([r[6] for r in rows], "subawards_collation")
    start = offset - lo
    page_rows = rows[start:start + limit]
    return {"page_metadata": _page_meta(page, limit, len(rows) - start),
            "results": [{"id": r[0], "subaward_number": r[1], "description": r[2],
                         "action_date": r[3].isoformat() if r[3] else None, "amount": _money(r[4]),
                         "recipient_name": r[5]} for r in page_rows]}


def _award(con: Any, award_id: Any) -> dict[str, Any]:
    if isinstance(award_id, int) and not isinstance(award_id, bool):
        where, arg = "award_id = ?", award_id
    elif isinstance(award_id, str):
        where, arg = "generated_unique_award_id = ?", award_id
    else:
        raise Pass("award_id_form")
    cols = ("award_id", "generated_unique_award_id", "subaward_count", "total_subaward_amount", "awarding_agency_id",
            "funding_agency_id", "piid", "parent_award_piid", "fain", "uri", "category")
    row = con.execute(f"SELECT {', '.join(cols)} FROM aw WHERE {where}", [arg]).fetchall()
    if len(row) != 1:
        raise Pass("award_not_in_dump")  # live answers 404 (or the award is new since the dump)
    return dict(zip(cols, row[0]))


def subaward_count(award_id: str, files_rows: Callable[[str], list[tuple]] | None = None) -> dict[str, Any]:
    """GET /api/v2/awards/count/subaward/{id}/: the award row's subaward_count."""
    con, meta = ready()
    a = _award(con, int(award_id) if isinstance(award_id, str) and award_id.isdigit() else award_id)
    _sub_fresh(con, meta, a["generated_unique_award_id"], files_rows)
    n = con.execute("SELECT count(*) FROM sub WHERE unique_award_key = ?", [a["generated_unique_award_id"]]).fetchone()[0]
    if n != (a["subaward_count"] or 0):
        raise Pass("dump_subaward_count_differs")  # the award row and the rows disagree in the dump itself
    return {"subawards": a["subaward_count"] or 0}


def subaward_detail_fields(award_id: str, files_rows: Callable[[str], list[tuple]] | None = None) -> dict[str, Any]:
    con, meta = ready()
    a = _award(con, award_id)
    _sub_fresh(con, meta, award_id, files_rows)
    return {"subaward_count": a["subaward_count"] or 0, "total_subaward_amount": _money(a["total_subaward_amount"])}


# ---------------------------------------------------------------------------
# File C
# ---------------------------------------------------------------------------

FUNDING_SORTS = {
    "account_title": [("account_title", "text")],
    "awarding_agency_name": [("awarding_agency_name", "text")],
    "disaster_emergency_fund_code": [("disaster_emergency_fund_code", "text")],
    "federal_account": [("federal_account", "text")],
    "funding_agency_name": [("funding_agency_name", "text")],
    "gross_outlay_amount": [("gross_outlay_amount", "num")],
    "object_class": [("object_class", "text"), ("object_class_name", "text")],
    "program_activity": [("program_activity_code", "text"), ("program_activity_name", "text")],
    "reporting_fiscal_date": [("reporting_fiscal_year", "num"), ("reporting_fiscal_month", "num")],
    "transaction_obligated_amount": [("transaction_obligated_amount", "num")],
}
FB_COLS = ("transaction_obligated_amount", "gross_outlay_amount", "disaster_emergency_fund_code", "federal_account",
           "account_title", "object_class", "object_class_name", "program_activity_code", "program_activity_name",
           "reporting_fiscal_year", "reporting_fiscal_quarter", "reporting_fiscal_month", "is_quarterly_submission",
           "is_final_balances_for_fy", "reporting_agency_name", "submission_reveal_date", "ussgl487200", "ussgl497200")


def _filec_status(con: Any) -> dict[str, Any]:
    """build_filec.status of the dump's submissions against today's submission snapshot."""
    path = os.path.join(REF_DIR, "filec_submissions.json")
    try:
        with open(path) as f:
            snap = json.load(f)
        fetched = dt.datetime.fromisoformat(str(snap.get("fetched_at")))
    except (OSError, ValueError, AttributeError):
        raise Pass("filec_no_snapshot") from None
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=dt.timezone.utc)
    age = (dt.datetime.now(dt.timezone.utc) - fetched).total_seconds() / 3600
    if not 0 <= age <= SNAPSHOT_MAX_HOURS:
        raise Pass("filec_snapshot_old")
    key = (getattr(_TLS, "stat", None), _stat(path))
    with _LOCK:
        cached = _STATE.get("filec") if _STATE.get("filec_key") == key else None
    if cached is None:
        subs = con.execute("SELECT reporting_agency_name, reporting_fiscal_year, reporting_fiscal_period, "
                           "quarter_format_flag, strftime(published_date AT TIME ZONE 'UTC', '%Y-%m-%d') FROM submission_attributes s "
                           "JOIN dabs_submission_window_schedule w ON w.id = s.submission_window_id "
                           "WHERE w.submission_reveal_date <= now()").fetchall()
        fys = sorted({r[1] for r in subs})
        cached = build_filec.status(build_filec.file_subs(subs), snap, fys)
        with _LOCK:
            _STATE.update(filec=cached, filec_key=key)
    if cached["missing_fys"] or cached["newest_fy"] is None:
        raise Pass("filec_missing_fy")
    return cached


def _agency_names(con: Any, awarding_id: Any, funding_id: Any) -> dict[str, Any]:
    out = {}
    for kind, aid in (("awarding", awarding_id), ("funding", funding_id)):
        row = con.execute("SELECT a.id, a.toptier_agency_id, t.name FROM agency a LEFT JOIN toptier_agency t "
                          "ON t.toptier_agency_id = a.toptier_agency_id WHERE a.id = ?", [aid]).fetchone() if aid else None
        out[kind] = {"id": row[0], "toptier_id": row[1], "name": row[2]} if row else \
            {"id": None, "toptier_id": None, "name": None}
    return out


def _fc_rows(con: Any, award_id: Any, award_info: Callable | None) -> tuple[dict, list[dict], dict, dict]:
    a = _award(con, award_id)
    st = _filec_status(con)
    names = _agency_names(con, a["awarding_agency_id"], a["funding_agency_id"])
    got = con.execute(f"SELECT {', '.join(FB_COLS)} FROM fb WHERE award_id = ? LIMIT {MAX_ROWS + 1}",
                      [a["award_id"]]).fetchall()
    if len(got) > MAX_ROWS:
        raise Pass("filec_too_many_rows")
    rows = [dict(zip(FB_COLS, r)) for r in got]
    # Rows USAspending could still link to this award (unlinked, or linked elsewhere, with the same ids).
    for kind, v, parent in (("piid", a["piid"], a["parent_award_piid"]), ("fain", a["fain"], None),
                            ("uri", a["uri"], None)):
        if not v:
            continue
        for par, other in con.execute("SELECT parent, award_id FROM fb_ids WHERE kind = ? AND id = ?",
                                      [kind, v]).fetchall():
            if other == a["award_id"]:
                continue
            if other is None or kind != "piid" or (par or None) == (parent or None):
                raise Pass("filec_shared_id")
    agencies = {build_filec.norm(r["reporting_agency_name"]) for r in rows}
    agencies |= {build_filec.norm(n["name"]) for n in names.values() if n["name"]}
    if agencies & set(st["stale"]):
        raise Pass("filec_agency_stale")
    if award_info is not None:  # the contracts copy's current agencies for the award must be the dump's
        info = award_info(a["generated_unique_award_id"], [])
        for kind in ("awarding", "funding") if info else ():
            if build_filec.norm(info.get(kind)) != build_filec.norm(names[kind]["name"]):
                raise Pass("filec_agency_changed")
    return a, rows, names, st


def funding(body: Any, award_info: Callable | None, slug: Callable[[str | None], Any]) -> dict[str, Any]:
    """POST /api/v2/awards/funding/ (awards/v2/views/funding.py FUNDING_SQL), with USAspending's own ids."""
    if not isinstance(body, dict) or set(body) - {"award_id", "limit", "page", "sort", "order"}:
        raise Pass("funding_body")
    limit = _int(body.get("limit"), 10, 1, 100, "limit")
    page = _int(body.get("page"), 1, 1, None, "page")
    sort = body.get("sort", "federal_account")
    order = body.get("order", "desc")
    if sort not in FUNDING_SORTS or order not in ("asc", "desc"):
        raise Pass("funding_sort")
    con, meta = ready()
    a, rows, names, _st = _fc_rows(con, body.get("award_id"), award_info)
    now = dt.datetime.now(dt.timezone.utc)
    shown = []
    for r in rows:
        rev = r["submission_reveal_date"]
        if rev is None:
            continue
        rev_utc = rev if getattr(rev, "tzinfo", None) else rev.replace(tzinfo=dt.timezone.utc)
        if rev_utc <= now:
            r["awarding_agency_name"] = names["awarding"]["name"]
            r["funding_agency_name"] = names["funding"]["name"]
            shown.append(r)
    cols = FUNDING_SORTS[sort]

    def key(r: dict[str, Any]) -> tuple:
        # Postgres: ASC puts NULLs last, DESC first; reverse=True on (is None, value) does the same.
        return tuple((r[c] is None, r[c] if r[c] is not None else 0) for c, _k in cols)

    if order == "desc":
        shown.sort(key=lambda r: tuple((r[c] is not None, r[c] if r[c] is not None else 0) for c, _k in cols),
                   reverse=True)
    else:
        shown.sort(key=key)
    for c, kind in cols:
        if kind == "text":
            _collation_guard([r[c] for r in shown], "funding_collation")
    offset = (page - 1) * limit
    keys = [key(r) for r in shown]
    if _ties(keys, offset, offset + limit):
        raise Pass("sort_ties")
    out = []
    for r in shown[offset:offset + limit]:
        out.append({
            "transaction_obligated_amount": _money(r["transaction_obligated_amount"]),
            "gross_outlay_amount": _money(r["gross_outlay_amount"]),
            "disaster_emergency_fund_code": r["disaster_emergency_fund_code"],
            "federal_account": r["federal_account"], "account_title": r["account_title"],
            "funding_agency_name": names["funding"]["name"], "funding_agency_id": names["funding"]["id"],
            "funding_toptier_agency_id": names["funding"]["toptier_id"],
            "awarding_agency_name": names["awarding"]["name"], "awarding_agency_id": names["awarding"]["id"],
            "awarding_toptier_agency_id": names["awarding"]["toptier_id"],
            "object_class": r["object_class"], "object_class_name": r["object_class_name"],
            "program_activity_code": r["program_activity_code"], "program_activity_name": r["program_activity_name"],
            "reporting_fiscal_year": r["reporting_fiscal_year"], "reporting_fiscal_quarter": r["reporting_fiscal_quarter"],
            "reporting_fiscal_month": r["reporting_fiscal_month"],
            "is_quarterly_submission": r["is_quarterly_submission"],
            "awarding_agency_slug": slug(names["awarding"]["name"]), "funding_agency_slug": slug(names["funding"]["name"]),
        })
    return {"results": out, "page_metadata": _page_meta(page, limit, len(shown) - offset)}


def account_details(award_id: str, award_info: Callable | None) -> dict[str, Any]:
    """Award detail's File C fields (orm.py fetch_account_details_award with defc_sql, and fetch_total_outlays)."""
    con, meta = ready()
    _a, rows, _names, _st = _fc_rows(con, award_id, award_info)
    codes = {r[0] for r in con.execute("SELECT code FROM disaster_emergency_fund_code").fetchall()}

    def num(v: Any) -> Decimal:
        return Decimal(v) if v is not None else Decimal(0)

    def outlay(r: dict[str, Any]) -> Decimal:
        return num(r["gross_outlay_amount"]) + num(r["ussgl487200"]) + num(r["ussgl497200"])

    by_code: dict[str, list[Decimal]] = {}
    for r in rows:
        c = r["disaster_emergency_fund_code"]
        if c not in codes:
            continue  # inner join on the disaster code table
        s = by_code.setdefault(c, [Decimal(0), Decimal(0)])
        s[0] += outlay(r) if r["is_final_balances_for_fy"] else Decimal(0)
        s[1] += num(r["transaction_obligated_amount"])
    ordered = sorted(by_code.items(), key=lambda kv: kv[1][1], reverse=True)
    if any(x[1][1] == y[1][1] for x, y in zip(ordered, ordered[1:])):
        raise Pass("defc_order_ties")
    finals = [r for r in rows if r["is_final_balances_for_fy"]]
    total_outlay = None
    if finals and sum((outlay(r) for r in finals), Decimal(0)) != 0:
        vals = [outlay(r) for r in finals if r["gross_outlay_amount"] is not None and r["gross_outlay_amount"] != 0]
        total_outlay = float(sum(vals, Decimal(0))) if vals else None
    return {"total_account_outlay": float(sum((v[0] for _c, v in ordered), Decimal(0))),
            "total_account_obligation": float(sum((v[1] for _c, v in ordered), Decimal(0))),
            "account_outlays_by_defc": [{"code": c, "amount": float(v[0])} for c, v in ordered],
            "account_obligations_by_defc": [{"code": c, "amount": float(v[1])} for c, v in ordered],
            "total_outlay": total_outlay}
