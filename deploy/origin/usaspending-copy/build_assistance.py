"""Build and update the grants and loans (assistance) copy.

    build_assistance.py PARQUET_DIR OUT.duckdb [--threads N] [--memory 20GB] [--data-date YYYY-MM-DD]
    build_assistance.py apply --db LIVE.duckdb --out NEW.duckdb --zip DELTA.zip [...] [--memory 3GB] [--threads 2]
    build_assistance.py apply --db LIVE.duckdb --out NEW.duckdb --export EXPORT.zip --since YYYY-MM-DD
                              --checked-through YYYY-MM-DD [...]
    build_assistance.py verify DB.duckdb

Build input: one Parquet per fiscal year, every column text exactly as published in USAspending's
FY{YYYY}_All_Assistance_Full_{date}.zip (116 columns). Apply input: USAspending's assistance Delta file
(FY(All)_All_Assistance_Delta_{date}.zip): new and corrected transactions, plus deletions flagged 'D' in
correction_delete_indicator (or correction_delete_ind in the older file layout). Or a custom export of assistance
transactions by last_modified_date (POST /api/v2/bulk_download/awards/; All_Assistance_PrimeTransactions_*.csv, the
same 116 columns as the full files, no delete flag): new and corrected transactions only.

Neither kind of change file can roll a transaction back: a changed row older (last_modified_date) than the copy's row
for the same transaction is skipped, and so is a deletion of a row modified after the deletion.

Output: one DuckDB file (no ART indexes: lookups go through hash-sorted tables, so an update never rebuilds an
index) with
  atx      every transaction, typed, sorted by action_date; award_type_code = its award's type (latest transaction)
  aawards  one row per award (sorted by award_rowid when built): its latest transaction's columns plus award values
           (award_* columns, computed the way USAspending computes its awards table and award search index)
  agap     awards whose history starts before the copy (FY2008): what the copy's sums miss, from the files' award totals
  aaw_id   award_display_id -> award_rowid, sorted by a hash of the id
  aaw_cfda every (award key, assistance listing) pair, sorted by listing
  aday     per day, transaction type, award type, agencies, place country and assistance listing: obligations
  arday    the same per recipient (rkey), sorted by rkey
  arcp     distinct transaction recipients (rkey); arcpa distinct award recipients (award_rkey)
  ameta    data date (full and Delta files), checked_through (daily exports), coverage, files and changes applied,
           newest_last_modified (the newest last_modified_date the copy holds)
and a by-fiscal-year count/sum check printed at the end (and saved as <out>.check.json).

Nothing is dropped: rows whose dates or amounts don't parse keep NULL in the typed column, and the raw text of those
values is counted and reported so they can be looked at, never silently lost.
"""

import argparse
import datetime as dt
import glob
import json
import os
import re
import shutil
import sys
import uuid
import tempfile
import time
import zipfile

import duckdb

SCHEMA = 2
COVERAGE_START = "2007-10-01"  # FY2008: USAspending's searches start here, and the full files the copy loads too
DATE_COLS = ["action_date", "period_of_performance_start_date", "period_of_performance_current_end_date",
             "initial_report_date"]
TIMESTAMP_COLS = ["last_modified_date"]
MONEY_COLS = [
    "federal_action_obligation", "total_obligated_amount", "total_outlayed_amount_for_overall_award",
    "indirect_cost_federal_share_amount", "non_federal_funding_amount", "total_non_federal_funding_amount",
    "face_value_of_loan", "original_loan_subsidy_cost", "total_face_value_of_loan", "total_loan_subsidy_cost",
    "generated_pragmatic_obligations",
    "outlayed_amount_from_COVID-19_supplementals_for_overall_award",
    "obligated_amount_from_COVID-19_supplementals_for_overall_award",
    "outlayed_amount_from_IIJA_supplemental_for_overall_award",
    "obligated_amount_from_IIJA_supplemental_for_overall_award",
    "highly_compensated_officer_1_amount", "highly_compensated_officer_2_amount",
    "highly_compensated_officer_3_amount", "highly_compensated_officer_4_amount",
    "highly_compensated_officer_5_amount",
]
INT_COLS = ["action_date_fiscal_year"]
KEY = "assistance_award_unique_key"
TXKEY = "assistance_transaction_unique_key"
FULL_RE = re.compile(r"FY(\d{4})_All_Assistance_Full_(\d{8})")
DELTA_RE = re.compile(r"_Assistance_Delta_(\d{8})")

# USAspending's award type groups (usaspending_api/awards/v2/lookups/lookups.py).
LOAN_TYPES = ("07", "08", "F003", "F004")
# Assistance types whose FAIN is the displayed award id ("-1", Not Specified, shows the URI).
FAIN_TYPES = ("02", "03", "04", "05", "F001", "F002", "06", "10", "F006", "F007", "07", "08", "F003", "F004",
              "09", "11", "F005", "F008", "F009", "F010")

# One award's transactions, in USAspending's order (load_transactions_in_delta.py, transaction_latest /
# transaction_earliest): the latest is action_date DESC NULLS FIRST, modification_number DESC NULLS FIRST, transaction
# key DESC; the earliest is the same order reversed (ascending, NULLs last), i.e. the last row of this order.
LATEST_ORDER = f"action_date DESC NULLS FIRST, modification_number DESC NULLS FIRST, {TXKEY} DESC"
# The same order as one tuple (max = latest, min = earliest; a NULL date or modification number ranks above every
# value), for small sets.
ORDER_KEY = (f"(action_date IS NULL, coalesce(action_date, DATE '0001-01-01'), modification_number IS NULL, "
             f"coalesce(modification_number, ''), {TXKEY})")


def make_pick(con, src: str, where: str = "") -> None:
    """apick: one row per award of src (rows matching `where`): rid = its latest transaction's rowid, the award-wide
    sums (the way USAspending computes award totals) and its earliest transaction's start date and description.
    Done as a sort (row numbers) plus a plain sum aggregate: one aggregate holding the tuples and texts of 34M awards
    ran out of 16 GB."""
    con.execute(f"""CREATE OR REPLACE TEMP TABLE ark AS SELECT rowid AS rid, {KEY} AS k,
                    row_number() OVER (PARTITION BY {KEY} ORDER BY {LATEST_ORDER}) AS rn FROM {src} {where}""")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE asum AS
        SELECT {KEY} AS k,
               min(action_date) AS award_first_action_date,
               count(*) AS award_transaction_count,
               sum(federal_action_obligation) AS award_sum_obligation,
               sum(face_value_of_loan) AS award_sum_face_value_of_loan,
               sum(original_loan_subsidy_cost) AS award_sum_loan_subsidy_cost,
               sum(non_federal_funding_amount) AS award_sum_non_federal_funding,
               sum(indirect_cost_federal_share_amount) AS award_sum_indirect_cost
        FROM {src} {where} GROUP BY 1""")
    con.execute(f"""CREATE OR REPLACE TEMP TABLE apick AS
        SELECT s.k AS pick_key, l.rid, s.* EXCLUDE (k),
               e.period_of_performance_start_date AS award_base_start_date,
               e.transaction_description AS award_base_description
        FROM asum s JOIN ark l ON l.k = s.k AND l.rn = 1
        JOIN ark f ON f.k = s.k AND f.rn = s.award_transaction_count
        JOIN {src} e ON e.rowid = f.rid""")
    con.execute("DROP TABLE ark")
    con.execute("DROP TABLE asum")


# Award recipient key (award search index fields: name, raw parent name, UEI/DUNS and parent UEI/DUNS) and
# transaction recipient key (transaction index: the parent name is the looked-up, upper-cased one).
AWARD_RCP_COLS = ("recipient_name", "recipient_parent_name_raw", "recipient_uei", "recipient_duns",
                  "recipient_parent_uei", "recipient_parent_duns")
TX_RCP_COLS = ("recipient_name", "recipient_parent_name", "recipient_uei", "recipient_duns",
               "recipient_parent_uei", "recipient_parent_duns")


def rkey_sql(cols, alias: str = "") -> str:
    return "md5_number_upper(" + " || chr(31) || ".join(f"coalesce({alias}{c}, chr(1))" for c in cols) + ")"


# The award row is its latest transaction's copy of every column, plus the award-wide values above, and the values
# USAspending's award search index holds (award_search.py): award_amount is the subsidy cost for loans and the
# obligation otherwise; the displayed id is the FAIN (the URI for type -1 or no FAIN). agap adds what the copy's sums
# miss for awards whose history starts before FY2008.
AWARDS_SELECT = f"""
SELECT t.* EXCLUDE (award_type_code), p.* EXCLUDE (pick_key, rid),
       (g.{KEY} IS NOT NULL) AS award_gap,
       CASE WHEN t.assistance_type_code IN {LOAN_TYPES} THEN 0
            ELSE coalesce(p.award_sum_obligation, 0) + coalesce(g.gap_obligation, 0) END::DECIMAL(23,2) AS award_obligation,
       CASE WHEN t.assistance_type_code IN {LOAN_TYPES}
            THEN coalesce(p.award_sum_face_value_of_loan, 0) + coalesce(g.gap_face, 0) ELSE 0 END::DECIMAL(23,2)
           AS award_loan_value,
       CASE WHEN t.assistance_type_code IN {LOAN_TYPES}
            THEN coalesce(p.award_sum_loan_subsidy_cost, 0) + coalesce(g.gap_subsidy, 0) ELSE 0 END::DECIMAL(23,2)
           AS award_subsidy_cost,
       CASE WHEN g.{KEY} IS NOT NULL THEN t.prime_award_base_transaction_description
            ELSE p.award_base_description END AS award_description,
       CASE WHEN t.assistance_type_code IN {FAIN_TYPES} AND t.award_id_fain IS NOT NULL THEN t.award_id_fain
            ELSE t.award_id_uri END AS award_display_id,
       {rkey_sql(AWARD_RCP_COLS, 't.')} AS award_rkey
FROM apick p JOIN {{src}} t ON t.rowid = p.rid LEFT JOIN agap g ON g.{KEY} = p.pick_key
"""

DAY_GROUP = ("action_date, assistance_type_code AS tx_type, award_type_code, awarding_agency_name, "
             "awarding_sub_agency_name, funding_agency_name, funding_sub_agency_name, "
             "primary_place_of_performance_country_code AS pop_country_code, cfda_number")
DERIVED = ("aaw_id", "aaw_cfda", "aday", "arday", "arcp", "arcpa")


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def typed(c: str) -> str:
    q = f'"{c}"'
    if c in DATE_COLS:
        return f"TRY_CAST(NULLIF({q}, '') AS DATE) AS {q}"
    if c in TIMESTAMP_COLS:
        return f"TRY_CAST(NULLIF({q}, '') AS TIMESTAMP) AS {q}"
    if c in MONEY_COLS:
        return f"TRY_CAST(NULLIF({q}, '') AS DECIMAL(18,2)) AS {q}"
    if c in INT_COLS:
        return f"TRY_CAST(NULLIF({q}, '') AS INTEGER) AS {q}"
    return f"NULLIF({q}, '') AS {q}"


def fy_end(fy: int) -> str:
    return f"{fy}-09-30"


GAP_SQL = f"""
SELECT p.pick_key AS {KEY},
       CASE WHEN t.assistance_type_code IN {LOAN_TYPES} THEN 0
            ELSE coalesce(d.total_obligated_amount, 0) - coalesce(p.award_sum_obligation, 0) END AS gap_obligation,
       CASE WHEN t.assistance_type_code IN {LOAN_TYPES}
            THEN coalesce(d.total_face_value_of_loan, 0) - coalesce(p.award_sum_face_value_of_loan, 0)
            ELSE 0 END AS gap_face,
       CASE WHEN t.assistance_type_code IN {LOAN_TYPES}
            THEN coalesce(d.total_loan_subsidy_cost, 0) - coalesce(p.award_sum_loan_subsidy_cost, 0)
            ELSE 0 END AS gap_subsidy,
       d.prime_award_base_transaction_description IS DISTINCT FROM p.award_base_description AS desc_differs
FROM apick p JOIN {{src}} t ON t.rowid = p.rid {{totals}}
"""


def make_gap(con, src: str) -> None:
    """agap: awards whose full-file award totals (the latest row's total_* columns, USAspending's own award totals
    when the files were made) differ from the sum of the transactions the copy holds, or whose base description (the
    award's earliest transaction, as USAspending has it) is not the copy's earliest transaction's: their history
    starts before FY2008."""
    con.execute("CREATE OR REPLACE TABLE agap AS " + GAP_SQL.format(src=src, totals=f"JOIN {src} d ON d.rowid = p.rid"))
    con.execute("DELETE FROM agap WHERE gap_obligation = 0 AND gap_face = 0 AND gap_subsidy = 0 AND NOT desc_differs")


def update_gap(con) -> None:
    """After an update (apick holds the touched awards): an award with a changed row takes USAspending's award totals
    and base description from its row in the newest Delta file (any of its rows carries them, a row dated before
    FY2008 too), so a change to its history before FY2008 is followed; an award touched only by deletions keeps its
    gap (what was deleted is in the copy's sums); an award with no transaction left loses it."""
    con.execute(f"""CREATE TEMP TABLE dtot AS
        SELECT {KEY}, arg_max(total_obligated_amount, (delta_date, last_modified_date)) AS total_obligated_amount,
               arg_max(total_face_value_of_loan, (delta_date, last_modified_date)) AS total_face_value_of_loan,
               arg_max(total_loan_subsidy_cost, (delta_date, last_modified_date)) AS total_loan_subsidy_cost,
               arg_max(prime_award_base_transaction_description, (delta_date, last_modified_date))
                   AS prime_award_base_transaction_description
        FROM chg1 WHERE NOT is_delete GROUP BY 1""")
    # A row with no award totals at all says nothing about them (the files always fill them): the gap stays.
    con.execute("DELETE FROM dtot WHERE total_obligated_amount IS NULL AND total_face_value_of_loan IS NULL "
                "AND total_loan_subsidy_cost IS NULL")
    con.execute(f"""DELETE FROM agap WHERE {KEY} IN (SELECT {KEY} FROM dtot)
                    OR ({KEY} IN (SELECT {KEY} FROM touched) AND {KEY} NOT IN (SELECT pick_key FROM apick))""")
    con.execute("INSERT INTO agap " + GAP_SQL.format(src="atx", totals=f"JOIN dtot d ON d.{KEY} = p.pick_key"))
    con.execute("DELETE FROM agap WHERE gap_obligation = 0 AND gap_face = 0 AND gap_subsidy = 0 AND NOT desc_differs")
    con.execute("DROP TABLE dtot")


def make_derived(con) -> None:
    """Every table made from atx and aawards that the query service reads besides them (rebuilt whole each time)."""
    for t in DERIVED:
        con.execute(f"DROP TABLE IF EXISTS {t}")
    log("aaw_id")
    con.execute("CREATE TABLE aaw_id AS SELECT md5_number_upper(award_display_id) AS id_hash, award_display_id, "
                "award_rowid FROM aawards WHERE award_display_id IS NOT NULL ORDER BY id_hash")
    con.execute("CHECKPOINT")
    log("aaw_cfda")
    # Every assistance listing an award's transactions carry (USAspending's award index `cfdas`).
    con.execute(f"CREATE TABLE aaw_cfda AS SELECT DISTINCT {KEY}, cfda_number FROM atx WHERE cfda_number IS NOT NULL "
                f"ORDER BY cfda_number")
    con.execute("CHECKPOINT")
    log("aday")
    con.execute(f"CREATE TABLE aday AS SELECT {DAY_GROUP}, sum(generated_pragmatic_obligations)::DECIMAL(38,2) AS amount, "
                f"count(*) AS n FROM atx GROUP BY ALL ORDER BY action_date")
    con.execute("CHECKPOINT")
    log("arday")
    con.execute(f"CREATE TABLE arday AS SELECT {rkey_sql(TX_RCP_COLS)} AS rkey, {DAY_GROUP}, "
                f"sum(generated_pragmatic_obligations)::DECIMAL(38,2) AS amount FROM atx GROUP BY ALL "
                f"ORDER BY rkey, action_date")
    con.execute("CHECKPOINT")
    log("arcp")
    cols = ", ".join(TX_RCP_COLS)
    con.execute(f"CREATE TABLE arcp AS SELECT DISTINCT {rkey_sql(TX_RCP_COLS)} AS rkey, {cols} FROM atx")
    con.execute("CHECKPOINT")
    log("arcpa")
    cols = ", ".join(AWARD_RCP_COLS)
    con.execute(f"CREATE TABLE arcpa AS SELECT DISTINCT award_rkey, {cols} FROM aawards")
    con.execute("CHECKPOINT")


def write_meta(con, meta: dict) -> None:
    con.execute("CREATE OR REPLACE TABLE ameta (k VARCHAR, v VARCHAR)")
    con.executemany("INSERT INTO ameta VALUES (?, ?)", [(k, json.dumps(v)) for k, v in meta.items()])


def read_meta(con) -> dict:
    return {k: json.loads(v) for k, v in con.execute("SELECT k, v FROM ameta").fetchall()}


def fiscal_year(day: str) -> int:
    d = dt.date.fromisoformat(day)
    return d.year + (1 if d.month >= 10 else 0)


def coverage(fys: list[int], data_date: str, checked_through: str | None = None,
             full_through: int | None = None) -> dict:
    """Coverage of a copy holding the full files of these fiscal years with data through data_date, and every
    transaction modified up to checked_through (daily exports since data_date, without a gap; default data_date).

    Complete (award-level answers need every year: an award's totals and latest action span years) when it holds the
    full file of every fiscal year from FY2008 to full_through (the last fiscal year USAspending had published a full
    file for when the files were fetched; default the newest year held), full_through is at least the year before the
    data date's (that year has ended, so its file exists), and the daily checks reach back to the data date. A later
    fiscal year with no full file is then fine: any action in it was modified after the data date, so a daily check
    picked it up. Coverage then ends on checked_through; otherwise on the earlier of the last year's end and that day.
    """
    checked = max(checked_through or data_date, data_date)
    full_through = full_through if full_through is not None else (max(fys) if fys else 0)
    complete = (bool(fys) and set(range(2008, full_through + 1)) <= set(fys)
                and full_through >= fiscal_year(data_date) - 1)
    end = min(fy_end(max(fys)), checked) if fys else COVERAGE_START
    return {"coverage_start": COVERAGE_START if 2008 in fys else f"{min(fys) - 1}-10-01",
            "coverage_end": checked if complete else end, "complete": complete, "checked_through": checked,
            "full_fys_through": full_through}


def copy_id(meta: dict) -> str:
    """Identity of one copy file (a new one for every file built or updated). Files made before copy_id existed:
    a fingerprint of their build stamp and counts."""
    return str(meta.get("copy_id") or
               f"{meta.get('built_at')}|{meta.get('data_date')}|{meta.get('rows')}|{meta.get('awards')}|"
               f"{len(meta.get('deltas') or [])}")


def checked_path(db_path: str) -> str:
    """The daily check record beside a copy file (sync.py writes it after a clean check with no changes)."""
    return os.path.splitext(db_path)[0] + ".checked.json"


def held_checked_through(db_path: str, meta: dict) -> str:
    """The copy's checked_through: its ameta's, moved later by the daily check record beside it when that record
    names this file's copy_id (the query service applies the same rule)."""
    held = str(meta.get("checked_through") or meta.get("data_date"))
    try:
        with open(checked_path(db_path)) as f:
            side = json.load(f)
    except (OSError, ValueError):
        return held
    if (isinstance(side, dict) and side.get("copy_id") == copy_id(meta)
            and str(side.get("checked_through") or "") > held):
        return str(side["checked_through"])
    return held


def newest_modified(con, table: str = "atx") -> str | None:
    """The newest last_modified_date in a table (or select), as text; None when it holds none."""
    v = con.execute(f"SELECT max(last_modified_date) FROM {table}").fetchone()[0]
    return None if v is None else str(v)


def data_day(newest: str | None) -> str | None:
    """The day of a newest_modified value: what the data shows USAspending had loaded by then."""
    return None if newest is None else str(dt.date.fromisoformat(newest[:10]))


def checks(con) -> dict:
    by_fy = con.execute("SELECT action_date_fiscal_year, count(*), sum(federal_action_obligation), "
                        "sum(face_value_of_loan) FROM atx GROUP BY 1 ORDER BY 1").fetchall()
    awards = con.execute("SELECT count(*) FROM aawards").fetchone()[0]
    n = con.execute("SELECT count(*) FROM atx").fetchone()[0]
    dup = con.execute(f"SELECT count(*) - count(DISTINCT {TXKEY}) FROM atx").fetchone()[0]
    return {"rows": n, "awards": awards, "duplicate_transaction_keys": dup,
            "by_fiscal_year": [{"fy": r[0], "rows": r[1], "obligation": float(r[2] or 0),
                                "face_value_of_loan": float(r[3] or 0)} for r in by_fy]}


def verify(path: str) -> dict:
    """Read-only consistency check of a built or updated copy; {"ok": bool, "problems": [...]}."""
    problems = []
    meta: dict = {}
    try:
        con = duckdb.connect(path, read_only=True)
    except duckdb.Error as e:
        return {"ok": False, "problems": [f"{type(e).__name__}: {e}"]}
    try:
        meta = read_meta(con)
        if meta.get("schema") != SCHEMA:
            problems.append(f"schema {meta.get('schema')} != {SCHEMA}")
        n_tx, n_aw, n_keys = con.execute(f"SELECT (SELECT count(*) FROM atx), (SELECT count(*) FROM aawards), "
                                         f"(SELECT count(DISTINCT {KEY}) FROM atx)").fetchone()
        if n_aw != n_keys:
            problems.append(f"aawards {n_aw} rows, atx {n_keys} awards")
        if meta.get("rows") != n_tx or meta.get("awards") != n_aw:
            problems.append("ameta counts differ from the tables")
        day_sum, tx_sum = con.execute("SELECT (SELECT sum(amount) FROM aday), "
                                      "(SELECT sum(generated_pragmatic_obligations) FROM atx)").fetchone()
        if (day_sum or 0) != (tx_sum or 0):
            problems.append(f"aday total {day_sum} != atx total {tx_sum}")
        rday = con.execute("SELECT sum(amount) FROM arday").fetchone()[0]
        if (rday or 0) != (tx_sum or 0):
            problems.append(f"arday total {rday} != atx total {tx_sum}")
        bad_type = con.execute(f"SELECT count(*) FROM atx t JOIN aawards a USING ({KEY}) "
                               f"WHERE t.award_type_code IS DISTINCT FROM a.assistance_type_code").fetchone()[0]
        if bad_type:
            problems.append(f"{bad_type} transactions whose award_type_code is not their award's type")
        dup = con.execute("SELECT count(*) - count(DISTINCT award_rowid) FROM aawards").fetchone()[0]
        if dup:
            problems.append(f"{dup} duplicate award_rowid")
    except duckdb.Error as e:
        problems.append(f"{type(e).__name__}: {e}")
        meta = {}
    finally:
        con.close()
    return {"ok": not problems, "problems": problems, "copy_id": copy_id(meta) if meta else None,
            "checked_through": held_checked_through(path, meta) if meta else None,
            **{k: meta.get(k) for k in ("data_date", "coverage_end", "complete", "rows", "awards", "fiscal_years",
                                        "full_fys_through", "newest_last_modified")}}


def build(a) -> None:
    files = sorted(glob.glob(os.path.join(a.parquet_dir, "FY*_All_Assistance_Full_*.parquet")))
    if not files:
        raise SystemExit("no parquet files")
    tmp = a.out + ".tmp"
    for p in (tmp, tmp + ".wal"):
        if os.path.exists(p):
            os.remove(p)
    con = duckdb.connect(tmp)
    con.execute(f"SET threads={a.threads}; SET memory_limit='{a.memory}'; SET preserve_insertion_order=false; "
                f"SET temp_directory='{a.out}.spill'")
    src = "read_parquet([" + ",".join(f"'{f}'" for f in files) + "], union_by_name=true)"
    cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src}").fetchall()]
    raw_rows = con.execute(f"SELECT count(*) FROM {src}").fetchone()[0]
    log(f"{len(files)} files, {len(cols)} columns, {raw_rows:,} rows")

    # Values present as text that didn't parse: counted so nothing is lost without a trace.
    unparsed = {}
    for c in [c for c in cols if c in DATE_COLS + TIMESTAMP_COLS + MONEY_COLS + INT_COLS]:
        t = ("DATE" if c in DATE_COLS else "TIMESTAMP" if c in TIMESTAMP_COLS
             else "INTEGER" if c in INT_COLS else "DECIMAL(18,2)")
        n = con.execute(f'SELECT count(*) FROM {src} WHERE NULLIF("{c}", \'\') IS NOT NULL '
                        f'AND TRY_CAST("{c}" AS {t}) IS NULL').fetchone()[0]
        if n:
            unparsed[c] = n
    log(f"unparsed typed values: {unparsed or 'none'}")

    log("atx")
    # award_type_code: each transaction carries its award's type (the latest transaction's). USAspending buckets
    # spending over time by the award's category, while its award type filter reads the transaction's own type.
    con.execute(f"CREATE TABLE atx0 AS SELECT {', '.join(typed(c) for c in cols)}, NULL::VARCHAR AS award_type_code "
                f"FROM {src}")
    n = con.execute("SELECT count(*) FROM atx0").fetchone()[0]
    if n != raw_rows:
        raise SystemExit(f"ROW CHECK FAILED: {raw_rows} in, {n} loaded")
    con.execute("CHECKPOINT")

    log("aawards")
    make_pick(con, "atx0")
    con.execute("CREATE TEMP TABLE apick_n AS SELECT *, row_number() OVER (ORDER BY pick_key) AS award_rowid FROM apick")
    con.execute("DROP TABLE apick")
    con.execute("ALTER TABLE apick_n RENAME TO apick")
    make_gap(con, "atx0")
    # Sorted by award_rowid: a result page reads its awards' row groups only. An update appends the awards it
    # rebuilds (keeping their award_rowid) at the end, a few row groups every lookup also checks.
    # Built in award_rowid chunks: one sort of every wide award row spilled ~90 GB for 19 years.
    sel = AWARDS_SELECT.format(src='atx0')
    total = con.execute("SELECT count(*) FROM apick").fetchone()[0]
    step = max(1, -(-total // 12))
    for lo in range(1, total + 1, step):
        hi = lo + step - 1
        if lo == 1:
            con.execute(f"CREATE TABLE aawards AS {sel} WHERE p.award_rowid BETWEEN {lo} AND {hi} ORDER BY p.award_rowid")
        else:
            con.execute(f"INSERT INTO aawards {sel} WHERE p.award_rowid BETWEEN {lo} AND {hi} ORDER BY p.award_rowid")
        log(f"aawards rows to {min(hi, total):,} of {total:,}")
    con.execute("DROP TABLE apick")
    con.execute("CHECKPOINT")
    con.execute(f"""CREATE TABLE atx AS SELECT t.* REPLACE (a.award_type AS award_type_code) FROM atx0 t
                    JOIN (SELECT {KEY} AS k, assistance_type_code AS award_type FROM aawards) a ON a.k = t.{KEY}""")
    con.execute("DROP TABLE atx0")
    con.execute("CHECKPOINT")
    if con.execute("SELECT count(*) FROM atx").fetchone()[0] != raw_rows:
        raise SystemExit("ROW CHECK FAILED after adding award types")
    make_derived(con)

    fys = sorted({int(m.group(1)) for f in files if (m := FULL_RE.search(os.path.basename(f)))})
    dates = [m.group(2) for f in files if (m := FULL_RE.search(os.path.basename(f)))]
    # The data date comes from the data: the day of the newest last_modified_date the files hold, and never later
    # than the day before the oldest file (a file made on day D holds at most what was loaded before D). The file
    # name alone overstated it: 2026-12, full files named 12-15 whose rows ended on 12-04.
    newest = newest_modified(con)
    by_name = str(dt.datetime.strptime(min(dates), "%Y%m%d").date() - dt.timedelta(days=1))
    data_date = a.data_date or min(by_name, data_day(newest) or by_name)
    check = {"files": [os.path.basename(f) for f in files], "unparsed": unparsed, **checks(con)}
    if a.last_full_fy is not None and a.last_full_fy not in fys:
        raise SystemExit(f"--last-full-fy {a.last_full_fy}: no full file for that year")
    meta = {"schema": SCHEMA, "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "copy_id": uuid.uuid4().hex, "data_date": data_date, "fiscal_years": fys,
            **coverage(fys, data_date, data_date, a.last_full_fy),
            "source_files": check["files"], "deltas": [], "rows": check["rows"], "awards": check["awards"],
            "newest_last_modified": newest,
            "gap_awards": con.execute("SELECT count(*) FROM agap").fetchone()[0]}
    write_meta(con, meta)
    con.execute("CHECKPOINT")
    con.close()
    shutil.rmtree(a.out + ".spill", ignore_errors=True)
    v = verify(tmp)
    if not v["ok"]:
        raise SystemExit(f"VERIFY FAILED: {v['problems']}")
    os.replace(tmp, a.out)
    with open(os.path.splitext(a.out)[0] + ".check.json", "w") as f:
        json.dump(check, f, indent=1)
    log(f"done: {check['rows']:,} transactions, {check['awards']:,} awards, {meta['gap_awards']:,} with history "
        f"before FY2008, duplicate tx keys {check['duplicate_transaction_keys']}; coverage {meta['coverage_start']} to "
        f"{meta['coverage_end']} (complete: {meta['complete']})")
    for r in check["by_fiscal_year"]:
        log(f"  FY{r['fy']}: {r['rows']:,} rows, ${r['obligation']:,.0f} obligated, ${r['face_value_of_loan']:,.0f} loan face")


def delete_flag_column(cols: list[str]) -> str:
    for c in ("correction_delete_indicator", "correction_delete_ind"):
        if c in cols:
            return c
    raise ValueError("no correction_delete_indicator / correction_delete_ind column")


def apply(a) -> None:
    """Make a new copy = live copy + one or more Delta files (--zip) or custom exports (--export), step by step with a
    checkpoint after each (the live file is copied, never touched; the copy is thrown away on any failure). Rows are
    kept one per transaction key (the most recently modified; a deletion wins a tie); rows that would roll the copy
    back are skipped (a changed row older than the copy's, a deletion of a row modified after it); every other listed
    key is removed, then the new and corrected rows are inserted (FY2008 on, as the full files hold), the touched
    awards are rebuilt (an award with nothing left goes), and every derived table is made again.

    An export covers transactions modified from --since (which must not be after the copy's checked_through: no gap)
    to --checked-through; the copy's checked_through becomes exactly that day (sync.py caps it when USAspending
    handed back an older file, and the repair resets it). A Delta file dated D moves the data date (never back) to the
    day of the newest last_modified_date its rows hold, at most D - 1, and checked_through to that data date: a Delta
    file proves nothing about later days, so the old file's checked_through is never carried past it (2026-12-20: a
    daily check that had wrongly claimed 12-20 was baked into the Delta-applied file)."""
    exports = bool(a.export)
    if exports == bool(a.zip):
        sys.exit("give Delta files (--zip) or exports (--export), not both")
    if exports and not (a.since and a.checked_through):
        sys.exit("--export needs --since and --checked-through")
    if os.path.exists(a.out):
        sys.exit(f"{a.out} exists; a copy is never changed in place")
    t0 = time.time()
    tmp = a.out + ".tmp"
    for p in (tmp, tmp + ".wal"):
        if os.path.exists(p):
            os.remove(p)
    shutil.copyfile(a.db, tmp)
    con = duckdb.connect(tmp)
    con.execute(f"SET memory_limit='{a.memory}'; SET threads={a.threads}; SET preserve_insertion_order=false")
    base = a.scratch or os.path.dirname(os.path.abspath(a.out))
    os.makedirs(base, exist_ok=True)
    scratch = tempfile.mkdtemp(prefix="asst-apply-", dir=base)
    con.execute(f"SET temp_directory='{scratch}'")
    meta = read_meta(con)
    if meta.get("schema") != SCHEMA:
        sys.exit(f"{a.db}: schema {meta.get('schema')}, this script makes {SCHEMA}; rebuild from full files")
    atx_cols = [r[0] for r in con.execute("DESCRIBE atx").fetchall() if r[0] != "award_type_code"]
    held_through = held_checked_through(a.db, meta)
    if exports and a.since > held_through:
        sys.exit(f"export starts {a.since}, after the copy's checked_through {held_through}: a gap; nothing applied")
    n_files, deltas = 0, []
    for z in (a.export or a.zip):
        if exports:
            # Every row of an export dates (for ordering only) from the day it was checked through.
            deltas.append({"file": os.path.basename(z), "date": a.checked_through})
        else:
            m = DELTA_RE.search(os.path.basename(z))
            if not m:
                sys.exit(f"{z}: not an assistance Delta file name")
            deltas.append({"file": os.path.basename(z),
                           "date": str(dt.datetime.strptime(m.group(1), "%Y%m%d").date())})
        with zipfile.ZipFile(z) as zf:
            for name in [i.filename for i in zf.infolist() if i.filename.endswith(".csv")]:
                dest = os.path.join(scratch, os.path.basename(name))
                with zf.open(name) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst, 16 * 1024 * 1024)
                # Single-threaded: descriptions hold quoted line breaks; never skip a row.
                src_sql = (f"read_csv('{dest}', header=true, all_varchar=true, quote='\"', escape='\"', "
                           f"strict_mode=false, parallel=false)")
                cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src_sql}").fetchall()]
                if exports:
                    # An export is the transaction as it stands: never a deletion. It must carry every column the
                    # copy holds, or the rows it replaces would lose values.
                    gone_cols = [c for c in atx_cols if c not in cols]
                    if gone_cols:
                        sys.exit(f"{name}: export lacks columns the copy holds: {gone_cols}")
                    is_delete = "false"
                else:
                    is_delete = f"upper(trim(coalesce(\"{delete_flag_column(cols)}\", ''))) = 'D'"
                missing = [c for c in (TXKEY, KEY, "action_date", "last_modified_date") if c not in cols]
                if missing:
                    sys.exit(f"{name}: missing columns {missing}")
                sel = ", ".join(typed(c) if c in cols else f'NULL AS "{c}"' for c in atx_cols)
                verb = "CREATE TEMP TABLE chg AS" if n_files == 0 else "INSERT INTO chg BY NAME"
                con.execute(f"{verb} SELECT {sel}, {is_delete} AS is_delete, "
                            f"DATE '{deltas[-1]['date']}' AS delta_date FROM {src_sql}")
                os.remove(dest)
                n_files += 1
    if n_files == 0 and not exports:
        sys.exit("no change files")
    if n_files == 0:  # an export zip with no CSV: nothing changed
        con.execute(f"CREATE TEMP TABLE chg AS SELECT * EXCLUDE (award_type_code), false AS is_delete, "
                    f"DATE '{a.checked_through}' AS delta_date FROM atx LIMIT 0")
    con.execute(f"DELETE FROM chg WHERE {TXKEY} IS NULL")
    # Deletion rows carry the key in upper case (populate_monthly_delta_files.py split_transaction_id).
    con.execute(f"UPDATE chg SET {TXKEY} = upper({TXKEY}) WHERE is_delete")
    con.execute(f"""CREATE TEMP TABLE chg1 AS SELECT * EXCLUDE (rn) FROM (
        SELECT *, row_number() OVER (PARTITION BY {TXKEY} ORDER BY delta_date DESC, last_modified_date DESC NULLS LAST,
                                                    is_delete DESC)
        AS rn FROM chg) WHERE rn = 1""")
    con.execute("DROP TABLE chg")
    chg_newest = data_day(newest_modified(con, "chg1"))
    # Never roll back: a changed row older than the copy's row for its transaction, or a deletion of a row modified
    # after it (after the Delta file's date when the deletion row carries no date), is skipped. A row with no
    # last_modified_date on either side applies.
    n_stale = con.execute(f"""SELECT count(*) FROM chg1 c JOIN atx t USING ({TXKEY}) WHERE
        (NOT c.is_delete AND t.last_modified_date > c.last_modified_date)
        OR (c.is_delete AND (t.last_modified_date > c.last_modified_date OR (c.last_modified_date IS NULL
            AND t.last_modified_date >= CAST(c.delta_date AS TIMESTAMP))))""").fetchone()[0]
    if n_stale:
        con.execute(f"""DELETE FROM chg1 WHERE {TXKEY} IN (SELECT c.{TXKEY} FROM chg1 c JOIN atx t USING ({TXKEY})
            WHERE (NOT c.is_delete AND t.last_modified_date > c.last_modified_date)
               OR (c.is_delete AND (t.last_modified_date > c.last_modified_date OR (c.last_modified_date IS NULL
                   AND t.last_modified_date >= CAST(c.delta_date AS TIMESTAMP)))))""")
        log(f"{n_stale:,} rows older than the copy's skipped (never rolled back)")
    n_chg, n_del, n_old = con.execute(
        f"SELECT count(*), count(*) FILTER (WHERE is_delete), count(*) FILTER (WHERE NOT is_delete AND "
        f"(action_date IS NULL OR action_date < DATE '{COVERAGE_START}')) FROM chg1").fetchone()
    log(f"{n_chg:,} changed transactions ({n_del:,} deletions, {n_old:,} dated before FY2008 and left out)")
    if n_chg and not con.execute(f"SELECT count(*) FROM chg1 WHERE NOT is_delete AND {KEY} IS NULL").fetchone()[0] == 0:
        sys.exit("changed rows without an award key")
    con.execute(f"CREATE TEMP TABLE touched AS SELECT DISTINCT {KEY} FROM chg1 WHERE {KEY} IS NOT NULL AND NOT is_delete")
    # Deletions (and moved keys) take their award from the copy.
    con.execute(f"""INSERT INTO touched SELECT DISTINCT t.{KEY} FROM atx t JOIN chg1 c USING ({TXKEY})
                    WHERE t.{KEY} NOT IN (SELECT {KEY} FROM touched)""")
    con.execute("CHECKPOINT")
    gone = con.execute(f"SELECT count(*) FROM atx WHERE {TXKEY} IN (SELECT {TXKEY} FROM chg1)").fetchone()[0]
    con.execute(f"DELETE FROM atx WHERE {TXKEY} IN (SELECT {TXKEY} FROM chg1)")
    con.execute("CHECKPOINT")
    con.execute(f"INSERT INTO atx BY NAME SELECT * EXCLUDE (is_delete, delta_date), NULL AS award_type_code FROM chg1 "
                f"WHERE NOT is_delete AND action_date >= DATE '{COVERAGE_START}'")
    con.execute("CHECKPOINT")
    con.execute(f"CREATE TEMP TABLE old_ids AS SELECT {KEY}, award_rowid FROM aawards WHERE {KEY} IN "
                f"(SELECT {KEY} FROM touched)")
    con.execute(f"DELETE FROM aawards WHERE {KEY} IN (SELECT {KEY} FROM touched)")
    con.execute("CHECKPOINT")
    make_pick(con, "atx", f"WHERE {KEY} IN (SELECT {KEY} FROM touched)")
    update_gap(con)
    next_id = con.execute("SELECT coalesce(max(award_rowid), 0) FROM aawards").fetchone()[0]
    next_id = max(next_id, con.execute("SELECT coalesce(max(award_rowid), 0) FROM old_ids").fetchone()[0])
    # A rebuilt award keeps its award_rowid; a new one is numbered after every id in use.
    con.execute(f"""INSERT INTO aawards BY NAME
        SELECT n.*, coalesce(o.award_rowid, {next_id} + row_number() OVER (ORDER BY n.{KEY})) AS award_rowid
        FROM ({AWARDS_SELECT.format(src="atx")}) n LEFT JOIN old_ids o USING ({KEY})""")
    con.execute("DROP TABLE apick")
    con.execute("CHECKPOINT")
    # Transactions of touched awards carry the (possibly new) award type.
    con.execute(f"""UPDATE atx SET award_type_code = a.assistance_type_code FROM aawards a
                    WHERE atx.{KEY} = a.{KEY} AND atx.{KEY} IN (SELECT {KEY} FROM touched)
                      AND atx.award_type_code IS DISTINCT FROM a.assistance_type_code""")
    con.execute("CHECKPOINT")
    make_derived(con)
    stats = checks(con)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if exports:
        data_date = meta["data_date"]
        checked = a.checked_through
    else:
        # The data date is what the Delta rows show (their newest last_modified_date), at most the day before the
        # newest file's date; an older Delta file (its rows already held) never moves it back.
        newest = max(d["date"] for d in deltas)
        by_name = str(dt.date.fromisoformat(newest) - dt.timedelta(days=1))
        data_date = max(meta["data_date"], min(by_name, chg_newest)) if chg_newest else meta["data_date"]
        checked = data_date
    meta.update({"copy_id": uuid.uuid4().hex, "data_date": data_date,
                 **coverage(meta["fiscal_years"], data_date, checked, meta.get("full_fys_through")),
                 "rows": stats["rows"], "awards": stats["awards"], "newest_last_modified": newest_modified(con),
                 "gap_awards": con.execute("SELECT count(*) FROM agap").fetchone()[0]})
    entries = [{**d, "applied_at": stamp, "changed": n_chg, "deleted": n_del, "removed": gone, "skipped_older": n_stale}
               for d in deltas]
    if exports:
        meta["exports"] = (meta.get("exports") or [])[-59:] + [{**e, "since": a.since} for e in entries]
    else:
        meta["deltas"] = meta.get("deltas", []) + entries
    write_meta(con, meta)
    con.execute("CHECKPOINT")
    con.close()
    shutil.rmtree(scratch, ignore_errors=True)
    v = verify(tmp)
    if not v["ok"]:
        os.remove(tmp)
        sys.exit(f"VERIFY FAILED: {v['problems']}")
    os.replace(tmp, a.out)
    log(f"applied {', '.join(d['file'] for d in deltas)}: {n_chg:,} changes, {gone:,} rows replaced or removed, "
        f"data date {data_date}, checked through {meta['checked_through']}, {time.time() - t0:.0f}s -> {a.out}")


def main(argv=None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["apply"]:
        ap = argparse.ArgumentParser(prog="build_assistance.py apply")
        ap.add_argument("--db", required=True, help="the live copy (read, never changed)")
        ap.add_argument("--out", required=True, help="the new copy to write")
        ap.add_argument("--zip", nargs="+", help="assistance Delta file(s)")
        ap.add_argument("--export", nargs="+", help="custom export zip(s) of assistance transactions by "
                                                    "last_modified_date")
        ap.add_argument("--since", help="with --export: the first last_modified_date day it covers")
        ap.add_argument("--checked-through", help="with --export: the last day it covers")
        ap.add_argument("--scratch", help="temp folder (default: beside --out)")
        ap.add_argument("--threads", type=int, default=2)
        ap.add_argument("--memory", default="3GB")
        apply(ap.parse_args(argv[1:]))
        return
    if argv[:1] == ["verify"]:
        out = verify(argv[1])
        print(json.dumps(out), flush=True)
        sys.exit(0 if out["ok"] else 1)
    ap = argparse.ArgumentParser()
    ap.add_argument("parquet_dir")
    ap.add_argument("out")
    ap.add_argument("--threads", type=int, default=os.cpu_count())
    ap.add_argument("--memory", default="20GB")
    ap.add_argument("--data-date", help="default: the day of the newest last_modified_date in the files, at most "
                                        "the day before the oldest full file's date")
    ap.add_argument("--last-full-fy", type=int, help="the last fiscal year USAspending published a full file for "
                                                     "(default: the newest year in PARQUET_DIR)")
    build(ap.parse_args(argv))


if __name__ == "__main__":
    main()
