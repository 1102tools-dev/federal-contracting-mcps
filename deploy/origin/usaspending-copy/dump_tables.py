"""USAspending's database download: which tables the copy takes from it, and how to read the dump without Postgres.

The download (`usaspending-db_YYYYMMDD.zip` on files.usaspending.gov's database download page) is a zip holding one
PostgreSQL dump in the directory format (`pg_dump --format=directory`): a `toc.dat` (the table of contents: every
schema object's SQL and, for each table's data, its `COPY ... FROM stdin;` statement and the data file's name) and one
`NNNN.dat.gz` per table's data (`NNNN` is the entry's dump id; `.dat` when uncompressed, `.dat.lz4` / `.dat.zst` with
newer pg_dump compression). Each data file is the table's rows in COPY text format: one line per row, fields split by
tabs, NULL written `\\N`, backslash escapes for backslash, tab, newline, carriage return, backspace, form feed and
vertical tab, and a last line `\\.`.

So a table can be read straight from its data file: no restore into Postgres and no Postgres heap on disk. read_toc
parses toc.dat (pg_backup_archiver.c ReadHead / ReadToc, archive versions 1.12 to 1.16); the column names come from
the entry's COPY statement and the column types from its CREATE TABLE. `pg_restore --list DIR` reads the same file and
is a cross-check where it is installed (dump_restore.py inventory --pg-restore).

WANTED names every table the copy reads, the columns kept (None: all), and the tools it serves. usaspending-api
(master, 2026-12-17) says which tables back each endpoint; README "USAspending database download" has the mapping.
"""
from __future__ import annotations

import re
import struct
from typing import Any

# ---------------------------------------------------------------------------
# The tables the copy takes from the dump
# ---------------------------------------------------------------------------

# Columns of rpt.transaction_search the copy keeps (the table has about 400; the slim set is what recipient totals,
# the restock rule and business categories read).
TS_COLUMNS = (
    "transaction_id", "transaction_unique_id", "generated_unique_award_id", "award_id", "is_fpds", "action_date",
    "fiscal_year", "last_modified_date", "etl_update_date", "type", "award_category", "recipient_hash",
    "recipient_levels", "recipient_uei", "recipient_unique_id", "recipient_name_raw", "recipient_name",
    "parent_recipient_hash", "parent_uei", "parent_recipient_unique_id", "parent_recipient_name_raw",
    "generated_pragmatic_obligation", "federal_action_obligation", "original_loan_subsidy_cost",
    "face_value_loan_guarantee", "business_categories",
)

AWARD_COLUMNS = (
    "award_id", "generated_unique_award_id", "category", "type", "type_description", "display_award_id", "piid",
    "fain", "uri", "parent_award_piid", "total_obligation", "total_subsidy_cost", "total_loan_value",
    "base_exercised_options_val", "base_and_all_options_value", "subaward_count", "total_subaward_amount",
    "date_signed", "action_date", "period_of_performance_start_date", "period_of_performance_current_end_date",
    "last_modified_date", "update_date", "awarding_agency_id", "funding_agency_id", "awarding_toptier_agency_name",
    "funding_toptier_agency_name", "awarding_toptier_agency_code", "funding_toptier_agency_code",
    "awarding_subtier_agency_code", "funding_subtier_agency_code", "recipient_hash", "recipient_uei",
    "recipient_unique_id", "recipient_name", "parent_uei", "description", "latest_transaction_id",
    "earliest_transaction_id",
)

SUBAWARD_COLUMNS = (
    "broker_subaward_id", "unique_award_key", "award_id", "subaward_number", "subaward_description",
    "sub_action_date", "subaward_amount", "sub_awardee_or_recipient_legal", "prime_award_group", "action_date",
    "broker_updated_at",
)

FABA_COLUMNS = (
    "financial_accounts_by_awards_id", "award_id", "submission_id", "treasury_account_id", "object_class_id",
    "program_activity_id", "disaster_emergency_fund_code", "transaction_obligated_amount",
    "gross_outlay_amount_by_award_cpe", "ussgl487200_down_adj_pri_ppaid_undel_orders_oblig_refund_cpe",
    "ussgl497200_down_adj_pri_paid_deliv_orders_oblig_refund_cpe", "piid", "parent_award_id", "fain", "uri",
    "distinct_award_key",
)

# name: (schemas to look in, in order; columns kept or None for all; columns that must be present; tools served)
WANTED: dict[str, dict[str, Any]] = {
    "recipient_lookup": {"schemas": ("rpt", "public"), "keep": None,
                         "need": ("recipient_hash", "legal_business_name", "duns", "uei", "parent_uei",
                                  "address_line_1", "city", "state", "zip5", "country_code", "congressional_district",
                                  "alternate_names", "update_date"),
                         "tools": ("get_recipient_profile", "get_recipient_children", "search_recipients")},
    "recipient_profile": {"schemas": ("rpt", "public"), "keep": None,
                          "need": ("recipient_hash", "recipient_level", "recipient_unique_id", "uei", "recipient_name",
                                   "recipient_affiliations", "award_types", "last_12_months", "last_12_contracts",
                                   "last_12_grants", "last_12_direct_payments", "last_12_loans", "last_12_other"),
                          "tools": ("search_recipients", "autocomplete_recipient", "get_recipient_profile",
                                    "get_recipient_children")},
    "duns": {"schemas": ("int", "raw", "public", "rpt"),
             "keep": ("broker_duns_id", "legal_business_name", "uei", "business_types_codes", "entity_structure",
                      "update_date"),
             "need": ("legal_business_name", "uei", "business_types_codes", "entity_structure", "update_date"),
             "tools": ("get_recipient_profile",)},
    "transaction_search": {"schemas": ("rpt",), "keep": TS_COLUMNS,
                           "need": ("transaction_id", "transaction_unique_id", "action_date", "type", "recipient_hash",
                                    "recipient_levels", "recipient_uei", "recipient_unique_id", "recipient_name_raw",
                                    "parent_recipient_hash", "parent_uei", "generated_pragmatic_obligation",
                                    "face_value_loan_guarantee", "business_categories", "last_modified_date"),
                           "tools": ("get_recipient_profile", "get_recipient_children", "search_recipients")},
    "award_search": {"schemas": ("rpt",), "keep": AWARD_COLUMNS,
                     "need": ("award_id", "generated_unique_award_id", "subaward_count", "total_subaward_amount",
                              "awarding_agency_id", "funding_agency_id", "piid", "fain", "uri", "category"),
                     "tools": ("get_award_subaward_count", "get_award_funding", "get_award_detail")},
    "subaward_search": {"schemas": ("rpt",), "keep": SUBAWARD_COLUMNS,
                        "need": ("broker_subaward_id", "unique_award_key", "subaward_number", "subaward_description",
                                 "sub_action_date", "subaward_amount", "sub_awardee_or_recipient_legal"),
                        "tools": ("search_subawards", "get_award_detail")},
    "financial_accounts_by_awards": {"schemas": ("public", "raw", "int", "rpt"), "keep": FABA_COLUMNS,
                                     "need": ("award_id", "submission_id", "treasury_account_id", "object_class_id",
                                              "program_activity_id", "disaster_emergency_fund_code",
                                              "transaction_obligated_amount", "gross_outlay_amount_by_award_cpe",
                                              "ussgl487200_down_adj_pri_ppaid_undel_orders_oblig_refund_cpe",
                                              "ussgl497200_down_adj_pri_paid_deliv_orders_oblig_refund_cpe"),
                                     "tools": ("get_award_funding", "get_award_detail")},
    "submission_attributes": {"schemas": ("public", "raw", "int", "rpt"), "keep": None,
                              "need": ("submission_id", "submission_window_id", "published_date", "toptier_code",
                                       "reporting_agency_name", "reporting_fiscal_year", "reporting_fiscal_quarter",
                                       "reporting_fiscal_period", "quarter_format_flag", "is_final_balances_for_fy"),
                              "tools": ("get_award_funding", "get_award_detail")},
    "dabs_submission_window_schedule": {"schemas": ("public", "raw", "int", "rpt"), "keep": None,
                                        "need": ("id", "submission_reveal_date"),
                                        "tools": ("get_award_funding",)},
    "treasury_appropriation_account": {"schemas": ("public", "raw", "int", "rpt"),
                                       "keep": ("treasury_account_identifier", "federal_account_id", "tas_rendering_label",
                                                "account_title"),
                                       "need": ("treasury_account_identifier", "federal_account_id"),
                                       "tools": ("get_award_funding",)},
    "federal_account": {"schemas": ("public", "raw", "int", "rpt"), "keep": None,
                        "need": ("id", "federal_account_code", "account_title"), "tools": ("get_award_funding",)},
    "object_class": {"schemas": ("public", "raw", "int", "rpt"), "keep": None,
                     "need": ("id", "object_class", "object_class_name"), "tools": ("get_award_funding",)},
    "ref_program_activity": {"schemas": ("public", "raw", "int", "rpt"), "keep": None,
                             "need": ("id", "program_activity_code", "program_activity_name"),
                             "tools": ("get_award_funding",)},
    "disaster_emergency_fund_code": {"schemas": ("public", "raw", "int", "rpt"), "keep": None, "need": ("code",),
                                     "tools": ("get_award_detail",)},
    "agency": {"schemas": ("public", "raw", "int", "rpt"), "keep": None,
               "need": ("id", "toptier_agency_id", "subtier_agency_id"), "tools": ("get_award_funding",)},
    "toptier_agency": {"schemas": ("public", "raw", "int", "rpt"), "keep": None,
                       "need": ("toptier_agency_id", "toptier_code", "name"), "tools": ("get_award_funding",)},
    "subtier_agency": {"schemas": ("public", "raw", "int", "rpt"), "keep": None, "need": ("subtier_agency_id",),
                       "tools": ("get_award_detail",)},
    "ref_country_code": {"schemas": ("public", "raw", "int", "rpt"), "keep": None,
                         "need": ("country_code", "country_name"), "tools": ("get_recipient_profile",)},
    "external_data_load_date": {"schemas": ("public", "raw", "int", "rpt"), "keep": None, "need": (),
                                "tools": ("awards_last_updated",)},
    "external_data_type": {"schemas": ("public", "raw", "int", "rpt"), "keep": None, "need": (),
                           "tools": ("awards_last_updated",)},
}

# Rough size factors for the plan (no real dump measured yet): uncompressed COPY text per compressed byte, and the
# Parquet written per uncompressed byte of the columns kept. Measured on the synthetic test dumps and typical of
# wide, sparse text tables; the plan states them as estimates.
GZIP_RATIO = 6.0
PARQUET_RATIO = 0.12
PARSE_MB_PER_SECOND = 120.0  # uncompressed COPY text read and written per second at 2 threads (estimate)


# ---------------------------------------------------------------------------
# toc.dat (pg_backup_archiver.c)
# ---------------------------------------------------------------------------

class TocError(ValueError):
    pass


class _Reader:
    def __init__(self, data: bytes):
        self.b = data
        self.i = 0
        self.int_size = 4

    def byte(self) -> int:
        if self.i >= len(self.b):
            raise TocError("toc.dat ends early")
        v = self.b[self.i]
        self.i += 1
        return v

    def raw(self, n: int) -> bytes:
        if self.i + n > len(self.b):
            raise TocError("toc.dat ends early")
        v = self.b[self.i:self.i + n]
        self.i += n
        return v

    def int(self) -> int:
        """ReadInt: a sign byte, then int_size bytes, least significant first."""
        sign = self.byte()
        v = 0
        for k in range(self.int_size):
            v |= self.byte() << (8 * k)
        return -v if sign else v

    def str(self) -> str | None:
        n = self.int()
        if n < 0:
            return None
        return self.raw(n).decode("utf-8", errors="strict")


def _ver(a: int, b: int, c: int = 0) -> int:
    return (a * 256 + b) * 256 + c


def read_toc(data: bytes) -> dict[str, Any]:
    """Parse a directory-format toc.dat: {"version", "compression", "dbname", "server_version", "pg_dump_version",
    "entries": [{"dump_id", "had_dumper", "tag", "desc", "section", "defn", "copy_stmt", "namespace", "owner",
    "deps", "filename"}]}."""
    r = _Reader(data)
    if r.raw(5) != b"PGDMP":
        raise TocError("not a pg_dump archive (no PGDMP header)")
    vmaj, vmin, vrev = r.byte(), r.byte(), r.byte()
    version = _ver(vmaj, vmin, vrev)
    if version < _ver(1, 12) or version > _ver(1, 16, 255):
        raise TocError(f"archive version {vmaj}.{vmin}.{vrev} not supported (1.12 to 1.16)")
    r.int_size = r.byte()
    off_size = r.byte()
    fmt = r.byte()
    if fmt not in (3, 5):  # pg_dump 16 writes 3 in a directory dump's toc.dat; 1 (custom) has no data file names
        raise TocError(f"archive format {fmt} is not a directory dump's table of contents")
    if version >= _ver(1, 15):
        compression = {0: "none", 1: "gzip", 2: "lz4", 3: "zstd"}.get(r.byte(), "unknown")
    else:
        level = r.int()
        compression = "gzip" if level != 0 else "none"
    for _ in range(7):  # creation time: sec, min, hour, mday, mon, year, isdst
        r.int()
    dbname = r.str()
    server_version = r.str()
    dump_version = r.str()
    count = r.int()
    entries = []
    for _ in range(count):
        e: dict[str, Any] = {"dump_id": r.int(), "had_dumper": bool(r.int())}
        r.str()  # table oid
        r.str()  # oid
        e["tag"] = r.str()
        e["desc"] = r.str()
        e["section"] = r.int()
        e["defn"] = r.str()
        r.str()  # drop statement
        e["copy_stmt"] = r.str()
        e["namespace"] = r.str()
        r.str()  # tablespace
        if version >= _ver(1, 14):
            r.str()  # table access method
        if version >= _ver(1, 16):
            r.int()  # relkind
        e["owner"] = r.str()
        r.str()  # "with oids" flag (always "false")
        deps = []
        while True:
            d = r.str()
            if d is None:
                break
            deps.append(int(d))
        e["deps"] = deps
        e["filename"] = r.str() or None  # directory format's extra TOC field: the data file ("" when none)
        entries.append(e)
    return {"version": f"{vmaj}.{vmin}.{vrev}", "int_size": r.int_size, "off_size": off_size,
            "compression": compression, "dbname": dbname, "server_version": server_version,
            "pg_dump_version": dump_version, "entries": entries}


# ---------------------------------------------------------------------------
# Column names and types
# ---------------------------------------------------------------------------

def _ident_list(text: str) -> list[str]:
    """Split a comma list of SQL identifiers (bare or double-quoted) into names."""
    out, cur, quoted, i = [], [], False, 0
    while i < len(text):
        ch = text[i]
        if quoted:
            if ch == '"':
                if i + 1 < len(text) and text[i + 1] == '"':
                    cur.append('"')
                    i += 1
                else:
                    quoted = False
            else:
                cur.append(ch)
        elif ch == '"':
            quoted = True
        elif ch == ",":
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    if cur or out:
        out.append("".join(cur).strip())
    return [x for x in out if x]


def copy_columns(copy_stmt: str) -> list[str]:
    """`COPY schema.table (a, "b c") FROM stdin;` -> ["a", "b c"]."""
    m = re.match(r"\s*COPY\s+.+?\s*\((.*)\)\s+FROM\s+stdin;?\s*$", copy_stmt or "", re.S | re.I)
    if not m:
        raise TocError(f"unexpected COPY statement: {copy_stmt[:120]!r}")
    return _ident_list(m.group(1))


def _top_level_split(text: str) -> list[str]:
    parts, depth, cur, quoted = [], 0, [], False
    for ch in text:
        if ch == '"':
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
        if ch == "," and depth == 0 and not quoted:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if cur:
        parts.append("".join(cur))
    return [p.strip() for p in parts if p.strip()]


_CONSTRAINT_START = re.compile(r"^(CONSTRAINT|PRIMARY\s+KEY|UNIQUE|CHECK|FOREIGN\s+KEY|EXCLUDE|LIKE)\b", re.I)
_TYPE_END = re.compile(r"\s+(DEFAULT|NOT\s+NULL|NULL|COLLATE|GENERATED|CONSTRAINT|CHECK|REFERENCES|PRIMARY|UNIQUE)\b",
                       re.I)


def table_columns(defn: str) -> dict[str, str]:
    """CREATE TABLE text -> {column: Postgres type, lower case}. Empty for a definition without a column list."""
    m = re.search(r"CREATE\s+(?:UNLOGGED\s+)?TABLE\s+\S+\s*\(", defn or "", re.I)
    if not m:
        return {}
    depth, start, end = 1, m.end(), None
    quoted = False
    for i in range(start, len(defn)):
        ch = defn[i]
        if ch == '"':
            quoted = not quoted
        elif not quoted and ch == "(":
            depth += 1
        elif not quoted and ch == ")":
            depth -= 1
            if depth == 0:
                end = i
                break
    if end is None:
        raise TocError("CREATE TABLE without a closing parenthesis")
    cols: dict[str, str] = {}
    for item in _top_level_split(defn[start:end]):
        if _CONSTRAINT_START.match(item):
            continue
        if item.startswith('"'):
            close = item.index('"', 1)
            while close + 1 < len(item) and item[close + 1] == '"':
                close = item.index('"', close + 2)
            name, rest = item[1:close].replace('""', '"'), item[close + 1:]
        else:
            name, _, rest = item.partition(" ")
        typ = _TYPE_END.split(" " + rest.strip(), maxsplit=1)[0].strip()
        cols[name] = typ.lower()
    return cols


def duck_type(pg_type: str) -> str | None:
    """The DuckDB type a Postgres column is cast to; None keeps it as text (after COPY unescaping)."""
    t = pg_type.strip().lower()
    if t.endswith("[]"):
        return None  # arrays stay as Postgres array text; pg_array() parses one when it is read
    if t in ("bigint", "int8", "bigserial"):
        return "BIGINT"
    if t in ("integer", "int", "int4", "serial"):
        return "INTEGER"
    if t in ("smallint", "int2", "smallserial"):
        return "SMALLINT"
    if t in ("boolean", "bool"):
        return "BOOLEAN"
    if t == "date":
        return "DATE"
    if t.startswith("timestamp") and "with time zone" in t:
        return "TIMESTAMPTZ"
    if t.startswith("timestamp"):
        return "TIMESTAMP"
    if t in ("double precision", "float8", "real", "float4"):
        return "DOUBLE"
    m = re.fullmatch(r"(?:numeric|decimal)\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", t)
    if m and int(m.group(1)) <= 38:
        return f"DECIMAL({m.group(1)},{m.group(2)})"
    if t in ("numeric", "decimal") or t.startswith("numeric") or t.startswith("decimal"):
        return "DOUBLE"  # unconstrained numeric: no exact DuckDB type; the copy reads none of these as money
    return None


SENTINEL = "\ue000"  # private-use character standing in for an escaped backslash while the others are decoded


def unescape_sql(expr: str) -> str:
    """DuckDB expression decoding COPY text escapes in `expr` (only when it holds a backslash). A value that already
    holds the sentinel character fails the conversion rather than decode wrongly."""
    chain = f"replace({expr}, '\\\\', '{SENTINEL}')"
    for esc, code in (("n", 10), ("t", 9), ("r", 13), ("b", 8), ("f", 12), ("v", 11)):
        chain = f"replace({chain}, '\\{esc}', chr({code}))"
    chain = f"replace({chain}, '{SENTINEL}', '\\')"
    return (f"CASE WHEN {expr} IS NULL OR strpos({expr}, '\\') = 0 THEN "
            f"(CASE WHEN strpos({expr}, '{SENTINEL}') > 0 THEN error('sentinel character in data') ELSE {expr} END) "
            f"ELSE {chain} END")


def field_sql(i: int, pg_type: str) -> str:
    """Field i (1-based) of the split line `f`, NULL for \\N, unescaped and cast."""
    raw = f"(CASE WHEN f[{i}] = '\\N' THEN NULL ELSE f[{i}] END)"
    dt = duck_type(pg_type)
    if dt is None:
        return unescape_sql(raw)
    return f"CAST({raw} AS {dt})"


def pg_array(text: str | None) -> list[str | None] | None:
    """Parse a one-dimensional Postgres array literal ('{a,"b c",NULL}')."""
    if text is None:
        return None
    s = text.strip()
    if not (s.startswith("{") and s.endswith("}")):
        raise ValueError(f"not an array literal: {text[:60]!r}")
    body = s[1:-1]
    out: list[str | None] = []
    if body == "":
        return out
    i, n = 0, len(body)
    while i <= n:
        if i < n and body[i] == '"':
            i += 1
            cur = []
            while i < n and body[i] != '"':
                if body[i] == "\\" and i + 1 < n:
                    i += 1
                cur.append(body[i])
                i += 1
            i += 1  # closing quote
            out.append("".join(cur))
        else:
            j = body.find(",", i)
            j = n if j < 0 else j
            tok = body[i:j].strip()
            out.append(None if tok.upper() == "NULL" else tok)
            i = j
        if i < n and body[i] == ",":
            i += 1
            continue
        break
    return out


def pg_bytes_le(n: int, size: int = 4) -> bytes:
    """ReadInt's encoding of n (for tests that write a toc.dat)."""
    return bytes([1 if n < 0 else 0]) + struct.pack("<Q", abs(n))[:size]
