"""Build the USAspending contracts copy from USAspending's bulk contract files.

    python load.py base --raw DIR --out DIR [--fy 2023 ...]

Reads every FY*_All_Contracts_Full_*.zip in --raw (USAspending's own monthly full files, listed by
/api/v2/bulk_download/list_monthly_files/), and writes a new base folder:

    copy.duckdb   tx (every transaction, all bulk columns, ordered by action_date)
                  awards (one row per award: its latest transaction's fields plus totals)
    fts.sqlite    keyword index over the award fields USAspending's keyword search reads

Nothing is changed in place: the base is written to a new folder and only becomes live when the
manifest names it, so readers are never blocked. All bulk columns are kept, so a field the answers
need later never forces a reload.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile

import duckdb

# Bulk columns read as typed values; everything else stays text exactly as published.
DATE_COLS = [
    "action_date", "period_of_performance_start_date", "period_of_performance_current_end_date",
    "period_of_performance_potential_end_date", "ordering_period_end_date", "solicitation_date",
    "initial_report_date",
]
TIMESTAMP_COLS = ["last_modified_date"]
MONEY_COLS = [
    "federal_action_obligation", "total_dollars_obligated", "total_outlayed_amount_for_overall_award",
    "base_and_exercised_options_value", "current_total_value_of_award", "base_and_all_options_value",
    "potential_total_value_of_award",
    "outlayed_amount_from_COVID-19_supplementals_for_overall_award",
    "obligated_amount_from_COVID-19_supplementals_for_overall_award",
    "outlayed_amount_from_IIJA_supplemental_for_overall_award",
    "obligated_amount_from_IIJA_supplemental_for_overall_award",
    "highly_compensated_officer_1_amount", "highly_compensated_officer_2_amount",
    "highly_compensated_officer_3_amount", "highly_compensated_officer_4_amount",
    "highly_compensated_officer_5_amount",
]
INT_COLS = ["action_date_fiscal_year", "number_of_offers_received", "number_of_actions"]

FULL_RE = re.compile(r"^FY(\d{4})_All_Contracts_Full_(\d{8})\.zip$")


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


def typed_select(columns: list[str]) -> str:
    out = []
    for c in columns:
        q = f'"{c}"'
        if c in DATE_COLS:
            out.append(f"TRY_CAST(NULLIF({q}, '') AS DATE) AS {q}")
        elif c in TIMESTAMP_COLS:
            out.append(f"TRY_CAST(NULLIF({q}, '') AS TIMESTAMP) AS {q}")
        elif c in MONEY_COLS:
            out.append(f"TRY_CAST(NULLIF({q}, '') AS DECIMAL(18,2)) AS {q}")
        elif c in INT_COLS:
            out.append(f"TRY_CAST(NULLIF({q}, '') AS INTEGER) AS {q}")
        else:
            out.append(f"NULLIF({q}, '') AS {q}")
    return ", ".join(out)


def full_files(raw: str, years: list[int] | None) -> list[tuple[int, str, str]]:
    found = []
    for path in sorted(glob.glob(os.path.join(raw, "FY*_All_Contracts_Full_*.zip"))):
        m = FULL_RE.match(os.path.basename(path))
        if m and (not years or int(m.group(1)) in years):
            found.append((int(m.group(1)), m.group(2), path))
    return found


def load_zip(con, path: str, tmp: str, first: bool) -> int:
    """Stream one zip's CSV parts to scratch, load them, then delete the scratch copies."""
    with zipfile.ZipFile(path) as z:
        parts = [i.filename for i in z.infolist() if i.filename.endswith(".csv")]
        loaded = 0
        for name in parts:
            dest = os.path.join(tmp, os.path.basename(name))
            with z.open(name) as src, open(dest, "wb") as dst:
                shutil.copyfileobj(src, dst, 16 * 1024 * 1024)
            # Single-threaded on purpose: descriptions contain quoted line breaks that the parallel
            # reader refuses, and skipping rows (ignore_errors) would silently drop transactions.
            src_sql = (f"read_csv('{dest}', header=true, all_varchar=true, quote='\"', escape='\"', "
                       f"strict_mode=false, parallel=false)")
            cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src_sql}").fetchall()]
            sel = typed_select(cols)
            if first and loaded == 0:
                con.execute(f"CREATE TABLE tx_load AS SELECT {sel} FROM {src_sql}")
            else:
                con.execute(f"INSERT INTO tx_load BY NAME SELECT {sel} FROM {src_sql}")
            loaded += 1
            os.remove(dest)
        return loaded


# The award row is the latest transaction's copy of every column (USAspending's "latest transaction"),
# with award-wide values taken from it; the earliest action gives the award's first signing.
AWARDS_SQL = """
CREATE TABLE awards AS
WITH ranked AS (
  SELECT *, row_number() OVER (PARTITION BY contract_award_unique_key
                               ORDER BY action_date DESC, last_modified_date DESC, contract_transaction_unique_key DESC) AS rn,
         min(action_date) OVER (PARTITION BY contract_award_unique_key) AS award_first_action_date,
         count(*) OVER (PARTITION BY contract_award_unique_key) AS award_transaction_count,
         sum(federal_action_obligation) OVER (PARTITION BY contract_award_unique_key) AS award_sum_obligation,
         arg_min(period_of_performance_start_date, (action_date, contract_transaction_unique_key))
             OVER (PARTITION BY contract_award_unique_key) AS award_base_start_date,
         arg_min(modification_number, (action_date, contract_transaction_unique_key))
             OVER (PARTITION BY contract_award_unique_key) = '0' AS award_has_base
  FROM tx
)
SELECT * EXCLUDE (rn) FROM ranked WHERE rn = 1
"""

FTS_INSERT = ("INSERT INTO award_text(rowid, recipient_name, naics_description, psc_description, psc_code, "
              "description, tx_descriptions, recipient_ids) VALUES (?,?,?,?,?,?,?,?)")
FTS_ROWS_SQL = """
    SELECT a.award_rowid, a.recipient_name, a.naics_description, a.product_or_service_code_description,
           a.product_or_service_code, a.prime_award_base_transaction_description,
           d.descs,
           concat_ws(' ', a.recipient_uei, a.recipient_duns, a.recipient_parent_uei, a.recipient_parent_duns)
    FROM awards a LEFT JOIN (
      SELECT contract_award_unique_key, string_agg(DISTINCT transaction_description, ' ¶ ') AS descs
      FROM tx {tx_filter} GROUP BY 1) d USING (contract_award_unique_key)
    {award_filter}
"""
PICK_SQL = """
    SELECT arg_max(rowid, (action_date, last_modified_date, contract_transaction_unique_key)) AS rid,
           min(action_date) AS award_first_action_date, count(*) AS award_transaction_count,
           sum(federal_action_obligation) AS award_sum_obligation,
           arg_min(period_of_performance_start_date, (action_date, contract_transaction_unique_key))
               AS award_base_start_date,
           arg_min(modification_number, (action_date, contract_transaction_unique_key)) = '0'
               AS award_has_base
    FROM tx {where} GROUP BY contract_award_unique_key
"""


INDEXES = (("tx_award", "tx", "contract_award_unique_key"), ("tx_piid", "tx", "award_id_piid"),
           ("aw_key", "awards", "contract_award_unique_key"), ("aw_piid", "awards", "award_id_piid"),
           ("aw_rowid", "awards", "award_rowid"), ("aw_parent", "awards", "parent_award_id_piid"),
           ("aw_uei", "awards", "recipient_uei"))


def create_indexes(con) -> None:
    log("indexes")
    for name, table, col in INDEXES:
        con.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table}({col})")


def build_fts(con, path: str) -> None:
    """Keyword index over the same award fields USAspending's keyword search reads.

    One row per award (rowid = awards.award_rowid). detail=full so phrase searches work, which is how
    USAspending matches a keyword (a phrase whose last word may be partial).
    """
    if os.path.exists(path):
        os.remove(path)
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=OFF")
    db.execute("PRAGMA synchronous=OFF")
    db.execute("""CREATE VIRTUAL TABLE award_text USING fts5(
        recipient_name, naics_description, psc_description, psc_code, description, tx_descriptions,
        recipient_ids, tokenize='unicode61 remove_diacritics 2', detail=full)""")
    q = con.execute(FTS_ROWS_SQL.format(award_filter="", tx_filter=""))
    n = 0
    while True:
        rows = q.fetchmany(50_000)
        if not rows:
            break
        db.executemany(FTS_INSERT, rows)
        n += len(rows)
    db.commit()
    db.execute("INSERT INTO award_text(award_text) VALUES('optimize')")
    db.commit()
    db.close()
    log(f"fts: {n:,} awards indexed, {os.path.getsize(path) / 1e9:.2f} GB")


def base(args) -> None:
    files = full_files(args.raw, args.fy)
    if not files:
        sys.exit(f"no FY*_All_Contracts_Full_*.zip in {args.raw}")
    os.makedirs(args.out, exist_ok=True)
    db_path = os.path.join(args.out, "copy.duckdb")
    if os.path.exists(db_path):
        sys.exit(f"{db_path} exists; bases are never rebuilt in place")
    con = duckdb.connect(db_path)
    con.execute(f"SET memory_limit='{args.memory}'")
    con.execute(f"SET threads={args.threads}")
    con.execute("SET preserve_insertion_order=false")
    tmp = tempfile.mkdtemp(prefix="usaspending-csv-", dir=args.scratch or args.out)
    t0 = time.time()
    try:
        for i, (fy, stamp, path) in enumerate(files):
            t = time.time()
            parts = load_zip(con, path, tmp, first=(i == 0))
            log(f"FY{fy} ({stamp}): {parts} parts loaded in {time.time() - t:.0f}s")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    # Each full file holds one fiscal year: its newest last_modified_date is the day its data is complete through
    # (sync.covered_through; the file's name carries the day it was written, up to two weeks later).
    newest = dict(con.execute("SELECT action_date_fiscal_year, max(CAST(last_modified_date AS DATE)) FROM tx_load "
                              "GROUP BY 1").fetchall())
    through = {os.path.basename(p): str(newest[fy]) for fy, _s, p in files if newest.get(fy) is not None}
    log("ordering transactions by action date")
    con.execute("CREATE TABLE tx AS SELECT * FROM tx_load ORDER BY action_date, contract_award_unique_key")
    con.execute("DROP TABLE tx_load")
    log("building awards")
    con.execute(AWARDS_SQL)
    con.execute("ALTER TABLE awards ADD COLUMN award_rowid BIGINT")
    con.execute("CREATE SEQUENCE award_seq START 1")
    con.execute("UPDATE awards SET award_rowid = nextval('award_seq')")
    create_indexes(con)
    stats = con.execute("""SELECT count(*), count(DISTINCT contract_award_unique_key),
                                  min(action_date), max(action_date), sum(federal_action_obligation) FROM tx""").fetchone()
    by_fy = con.execute("SELECT action_date_fiscal_year, count(*), sum(federal_action_obligation) FROM tx GROUP BY 1 ORDER BY 1").fetchall()
    con.execute("CHECKPOINT")
    build_fts(con, os.path.join(args.out, "fts.sqlite"))
    con.close()
    info = {
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source_files": [os.path.basename(p) for _fy, _s, p in files],
        "source_data_through": through,
        "transactions": stats[0], "awards": stats[1], "first_action": str(stats[2]), "last_action": str(stats[3]),
        "obligations": float(stats[4] or 0),
        "by_fiscal_year": {str(fy): {"transactions": n, "obligations": float(s or 0)} for fy, n, s in by_fy},
        "duckdb_bytes": os.path.getsize(db_path),
        "seconds": round(time.time() - t0),
    }
    with open(os.path.join(args.out, "base.json"), "w") as f:
        json.dump(info, f, indent=1)
    log(f"base done: {stats[0]:,} transactions, {stats[1]:,} awards, {info['duckdb_bytes'] / 1e9:.2f} GB, {info['seconds']}s")


def stage(args) -> None:
    """Load one bulk zip into its own DuckDB file, so many years can be prepared in parallel."""
    name = os.path.basename(args.zip)
    out = os.path.join(args.out, re.sub(r"\.zip$", ".duckdb", name))
    if os.path.exists(out):
        log(f"{name}: already staged")
        return
    os.makedirs(args.out, exist_ok=True)
    tmp = tempfile.mkdtemp(prefix="stage-", dir=args.scratch or args.out)
    if os.path.exists(out + ".tmp"):
        os.remove(out + ".tmp")
    con = duckdb.connect(out + ".tmp")
    con.execute(f"SET memory_limit='{args.memory}'")
    con.execute(f"SET threads={args.threads}")
    con.execute("SET preserve_insertion_order=false")
    con.execute(f"SET temp_directory='{tmp}'")
    t = time.time()
    try:
        parts = load_zip(con, args.zip, tmp, first=True)
        n = con.execute("SELECT count(*) FROM tx_load").fetchone()[0]
        con.execute("CHECKPOINT")
        con.close()
        os.replace(out + ".tmp", out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    log(f"{name}: {parts} parts, {n:,} rows staged in {time.time() - t:.0f}s")


def base_from_staged(args) -> None:
    """Build a base from staged per-year DuckDB files (every year at once, all cores)."""
    files = sorted(glob.glob(os.path.join(args.staged, "*.duckdb")))
    if not files:
        sys.exit(f"no staged .duckdb files in {args.staged}")
    os.makedirs(args.out, exist_ok=True)
    db_path = os.path.join(args.out, "copy.duckdb")
    if os.path.exists(db_path):
        sys.exit(f"{db_path} exists; bases are never rebuilt in place")
    con = duckdb.connect(db_path)
    con.execute(f"SET memory_limit='{args.memory}'")
    con.execute(f"SET threads={args.threads}")
    con.execute("SET preserve_insertion_order=false")
    if args.scratch:
        con.execute(f"SET temp_directory='{args.scratch}'")
    t0 = time.time()
    # Load one file at a time in date order, each sorted on its own: a global sort of every wide
    # row does not fit in memory, and per-file order is enough for date-range skipping.
    order = []
    through = {}  # file -> its newest last_modified_date: the day its data is complete through (sync.covered_through)
    for f in files:
        c = duckdb.connect(f, read_only=True)
        first, newest = c.execute("SELECT min(action_date), max(CAST(last_modified_date AS DATE)) FROM tx_load").fetchone()
        c.close()
        order.append((str(first), f))
        if newest is not None:
            through[os.path.basename(f)] = str(newest)
    order.sort()
    log(f"loading {len(order)} staged files")
    for i, (_first, f) in enumerate(order):
        con.execute(f"ATTACH '{f}' AS y (READ_ONLY)")
        sel = "SELECT * FROM y.tx_load ORDER BY action_date, contract_award_unique_key"
        if i == 0:
            con.execute(f"CREATE TABLE tx AS {sel}")
        else:
            con.execute(f"INSERT INTO tx BY NAME {sel}")
        con.execute("DETACH y")
        log(f"  {os.path.basename(f)}")
    # The same transaction can sit in two files (a year file and a quarter file, or a corrected
    # row); keep the most recently modified copy. Found with narrow columns, deleted by rowid.
    dup = con.execute("SELECT count(*) - count(DISTINCT contract_transaction_unique_key) FROM tx").fetchone()[0]
    if dup:
        log(f"removing {dup:,} repeated transactions")
        con.execute("""DELETE FROM tx WHERE rowid IN (
            SELECT rid FROM (
              SELECT rowid AS rid, row_number() OVER (PARTITION BY contract_transaction_unique_key
                                                      ORDER BY last_modified_date DESC, rowid DESC) AS rn
              FROM tx WHERE contract_transaction_unique_key IN (
                SELECT contract_transaction_unique_key FROM tx GROUP BY 1 HAVING count(*) > 1))
            WHERE rn > 1)""")
    log("building awards")
    con.execute("""CREATE TEMP TABLE pick AS
        SELECT arg_max(rowid, (action_date, last_modified_date, contract_transaction_unique_key)) AS rid,
               min(action_date) AS award_first_action_date, count(*) AS award_transaction_count,
               arg_min(period_of_performance_start_date, (action_date, contract_transaction_unique_key))
                   AS award_base_start_date,
               arg_min(modification_number, (action_date, contract_transaction_unique_key)) = '0'
                   AS award_has_base,
               sum(federal_action_obligation) AS award_sum_obligation
        FROM tx GROUP BY contract_award_unique_key""")
    con.execute("""CREATE TABLE awards AS
        SELECT t.*, p.award_first_action_date, p.award_transaction_count, p.award_sum_obligation,
               p.award_base_start_date, p.award_has_base
        FROM tx t JOIN pick p ON t.rowid = p.rid""")
    con.execute("DROP TABLE pick")
    con.execute("ALTER TABLE awards ADD COLUMN award_rowid BIGINT")
    con.execute("CREATE SEQUENCE award_seq START 1")
    con.execute("UPDATE awards SET award_rowid = nextval('award_seq')")
    create_indexes(con)
    stats = con.execute("""SELECT count(*), count(DISTINCT contract_award_unique_key),
                                  min(action_date), max(action_date), sum(federal_action_obligation) FROM tx""").fetchone()
    by_fy = con.execute("SELECT action_date_fiscal_year, count(*), sum(federal_action_obligation) FROM tx GROUP BY 1 ORDER BY 1").fetchall()
    con.execute("CHECKPOINT")
    build_fts(con, os.path.join(args.out, "fts.sqlite"))
    con.close()
    info = {
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source_files": [os.path.basename(f) for f in files],
        "source_data_through": through,
        "transactions": stats[0], "awards": stats[1], "first_action": str(stats[2]), "last_action": str(stats[3]),
        "obligations": float(stats[4] or 0),
        "by_fiscal_year": {str(fy): {"transactions": n, "obligations": float(s or 0)} for fy, n, s in by_fy},
        "duckdb_bytes": os.path.getsize(db_path),
        "seconds": round(time.time() - t0),
    }
    with open(os.path.join(args.out, "base.json"), "w") as f:
        json.dump(info, f, indent=1)
    log(f"base done: {stats[0]:,} transactions, {stats[1]:,} awards, {info['duckdb_bytes'] / 1e9:.2f} GB, {info['seconds']}s")


def _load_deletes(con, paths: list[str]) -> int:
    """Read delete lists (CSV: contract_transaction_unique_key, deleted_on; written by sync.py from USAspending's
    monthly Delta file, whose correction_delete_ind 'D' rows are FPDS deletions) into TEMP TABLE gone: the base's
    transactions to delete. A transaction modified on or after its delete list's date is newer than the deletion
    (deleted, then reported again) and is kept; so is one this run's change files replace anyway."""
    con.execute("CREATE TEMP TABLE dels (contract_transaction_unique_key VARCHAR, deleted_on DATE)")
    for p in paths:
        con.execute(f"""INSERT INTO dels SELECT contract_transaction_unique_key, TRY_CAST(deleted_on AS DATE)
                        FROM read_csv('{p}', header=true, all_varchar=true)""")
    bad = con.execute("SELECT count(*) FROM dels WHERE contract_transaction_unique_key IS NULL "
                      "OR deleted_on IS NULL").fetchone()[0]
    if bad:
        sys.exit(f"delete lists: {bad} rows without a transaction key or date")
    con.execute("""CREATE TEMP TABLE gone AS
        SELECT t.contract_transaction_unique_key, t.contract_award_unique_key
        FROM tx t JOIN (SELECT contract_transaction_unique_key, max(deleted_on) AS deleted_on FROM dels GROUP BY 1) d
          USING (contract_transaction_unique_key)
        WHERE (t.last_modified_date IS NULL OR CAST(t.last_modified_date AS DATE) < d.deleted_on)
          AND t.contract_transaction_unique_key NOT IN (SELECT contract_transaction_unique_key FROM chg1)""")
    listed, n = con.execute("SELECT (SELECT count(*) FROM dels), (SELECT count(*) FROM gone)").fetchone()
    log(f"delete lists: {listed:,} deletions listed, {n:,} present in the base and deleted")
    return n


# How far back apply looks for re-reported awards: replacement records modified within this many days of the base's
# newest record. Wide enough that a missed night or a late load is still caught on the next run.
SUPERSEDED_LOOKBACK_DAYS = 60


def _set_aside_superseded(con) -> int:
    """Move transactions FPDS replaced under a new award key from tx to tx_superseded; returns how many.

    When an agency's code changes, FPDS deletes its records and enters them again under the new code (USAID to State,
    7200 to 1900, on 2026-12-18 and 12-21). The daily exports carry the new records but no deletions, so tx holds
    both and every total counts the award twice. An old award is set aside only when every one of its transactions
    has a newer twin under ONE other award key: same PIID, parent PIID, modification, transaction number, action
    date, obligation and recipient, with an agency code in the key as the only difference. A partial match (some of
    the new records not loaded yet) is left alone and looked at again on the next run. Rows are kept in
    tx_superseded, not thrown away. Fills TEMP TABLE superseded (the old award keys)."""
    con.execute(f"""CREATE TEMP TABLE fresh AS
        SELECT contract_award_unique_key AS k, left(contract_award_unique_key, 9) AS kind, award_id_piid AS piid,
               coalesce(parent_award_id_piid, '') AS parent, coalesce(modification_number, '') AS mod,
               coalesce(transaction_number, '') AS tn, action_date AS d, federal_action_obligation AS amt,
               recipient_uei AS uei, last_modified_date AS lm
        FROM tx WHERE last_modified_date >= (SELECT max(last_modified_date) FROM tx)
                                            - INTERVAL {SUPERSEDED_LOOKBACK_DAYS} DAY
          AND award_id_piid IS NOT NULL AND recipient_uei IS NOT NULL""")
    con.execute("""CREATE TEMP TABLE twins AS
        SELECT DISTINCT t.contract_award_unique_key AS old_key, f.k AS new_key, t.contract_transaction_unique_key AS txk
        FROM tx t JOIN fresh f ON t.award_id_piid = f.piid AND coalesce(t.parent_award_id_piid, '') = f.parent
          AND coalesce(t.modification_number, '') = f.mod AND coalesce(t.transaction_number, '') = f.tn
          AND t.action_date = f.d AND t.federal_action_obligation IS NOT DISTINCT FROM f.amt
          AND t.recipient_uei = f.uei AND left(t.contract_award_unique_key, 9) = f.kind
        WHERE t.contract_award_unique_key <> f.k AND t.last_modified_date < f.lm""")
    con.execute("""CREATE TEMP TABLE superseded AS
        SELECT p.old_key, p.new_key FROM
          (SELECT old_key, min(new_key) AS new_key, count(DISTINCT txk) AS n FROM twins
           GROUP BY old_key HAVING count(DISTINCT new_key) = 1) p
        JOIN (SELECT contract_award_unique_key AS k, count(*) AS n FROM tx
              WHERE contract_award_unique_key IN (SELECT old_key FROM twins) GROUP BY 1) a
          ON a.k = p.old_key AND a.n = p.n""")
    partial = con.execute("SELECT count(DISTINCT old_key) FROM twins "
                          "WHERE old_key NOT IN (SELECT old_key FROM superseded)").fetchone()[0]
    con.execute("DROP TABLE fresh")
    con.execute("DROP TABLE twins")
    con.execute("CREATE TABLE IF NOT EXISTS tx_superseded AS SELECT *, '' AS superseded_by, "
                "current_date AS set_aside_on FROM tx LIMIT 0")
    con.execute("""INSERT INTO tx_superseded BY NAME
        SELECT t.*, s.new_key AS superseded_by, current_date AS set_aside_on
        FROM tx t JOIN superseded s ON t.contract_award_unique_key = s.old_key""")
    n = con.execute("SELECT count(*) FROM tx WHERE contract_award_unique_key IN "
                    "(SELECT old_key FROM superseded)").fetchone()[0]
    con.execute("DELETE FROM tx WHERE contract_award_unique_key IN (SELECT old_key FROM superseded)")
    awards = con.execute("SELECT count(*) FROM superseded").fetchone()[0]
    log(f"re-reported under a new award key: {n:,} transactions of {awards:,} awards set aside, "
        f"{partial:,} awards only partly re-reported and kept")
    return n


def apply_changes(args) -> None:
    """Make a new base from a live base plus change files (daily changed-record exports, or the
    monthly delta file with its delete flag). The live base is copied, never touched."""
    if os.path.exists(args.out):
        sys.exit(f"{args.out} exists; bases are never changed in place")
    t0 = time.time()
    tmp_out = args.out + ".tmp"
    shutil.rmtree(tmp_out, ignore_errors=True)
    shutil.copytree(args.base, tmp_out)
    con = duckdb.connect(os.path.join(tmp_out, "copy.duckdb"))
    con.execute(f"SET memory_limit='{args.memory}'")
    con.execute(f"SET threads={args.threads}")
    con.execute("SET preserve_insertion_order=false")
    scratch = tempfile.mkdtemp(prefix="apply-", dir=args.scratch or tmp_out)
    con.execute(f"SET temp_directory='{scratch}'")
    tx_cols = [r[0] for r in con.execute("DESCRIBE tx").fetchall()]
    n_files = 0
    for z in args.zip:
        with zipfile.ZipFile(z) as zf:
            for name in [i.filename for i in zf.infolist() if i.filename.endswith(".csv")]:
                dest = os.path.join(scratch, os.path.basename(name))
                with zf.open(name) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst, 16 * 1024 * 1024)
                src_sql = (f"read_csv('{dest}', header=true, all_varchar=true, quote='\"', escape='\"', "
                           f"strict_mode=false, parallel=false)")
                cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src_sql}").fetchall()]
                missing = [c for c in tx_cols if c not in cols]
                if missing:
                    sys.exit(f"{name}: missing columns {missing[:5]}")
                delete_col = "correction_delete_ind" if "correction_delete_ind" in cols else None
                sel = typed_select([c for c in cols if c in tx_cols])
                flag = f", upper(trim({delete_col})) = 'D' AS is_delete" if delete_col else ", FALSE AS is_delete"
                verb = "CREATE TEMP TABLE chg AS" if n_files == 0 else "INSERT INTO chg BY NAME"
                con.execute(f"{verb} SELECT {sel}{flag} FROM {src_sql}")
                os.remove(dest)
                n_files += 1
    if n_files == 0:
        sys.exit("no change files")
    # Keep one row per transaction: the most recently modified.
    con.execute("""CREATE TEMP TABLE chg1 AS SELECT * EXCLUDE (rn) FROM (
        SELECT *, row_number() OVER (PARTITION BY contract_transaction_unique_key
                                     ORDER BY last_modified_date DESC NULLS LAST, is_delete) AS rn FROM chg) WHERE rn = 1""")
    con.execute("DROP TABLE chg")
    n_chg, n_del = con.execute("SELECT count(*), count(*) FILTER (WHERE is_delete) FROM chg1").fetchone()
    log(f"{n_chg:,} changed transactions ({n_del:,} deletions)")
    n_gone = _load_deletes(con, args.deletes) if getattr(args, "deletes", None) else 0
    con.execute("CREATE TEMP TABLE touched AS SELECT DISTINCT contract_award_unique_key FROM chg1 "
                "WHERE contract_award_unique_key IS NOT NULL")
    # Deletions may carry only the transaction key; their award comes from the base.
    con.execute("""INSERT INTO touched SELECT DISTINCT t.contract_award_unique_key FROM tx t
                   JOIN chg1 c USING (contract_transaction_unique_key)
                   WHERE t.contract_award_unique_key NOT IN (SELECT contract_award_unique_key FROM touched)""")
    if n_gone:
        # Transactions USAspending deleted: their awards are rebuilt (or dropped when nothing is left).
        con.execute("""INSERT INTO touched SELECT DISTINCT contract_award_unique_key FROM gone
                       WHERE contract_award_unique_key NOT IN (SELECT contract_award_unique_key FROM touched)""")
    # The indexes come off and stay off. Changing an index makes DuckDB hold and rewrite all of it, and building
    # one on the full tables needs about 6-10GB per text-key index (measured), so both ran out of memory on
    # 2026-12-19 (312,491 changes, at 3GB and 4GB). Lookups do not need them: the hot file (build_hot.py) has
    # hash-sorted key tables, and a base goes live only with its hot file built and checked (sync.py
    # ensure_derived). Without the hot file the base still answers, by scanning. No single transaction either:
    # tmp_out is a private copy thrown away on any failure.
    for name, _table, _col in INDEXES:
        con.execute(f"DROP INDEX IF EXISTS {name}")
    con.execute("CHECKPOINT")
    if n_gone:
        con.execute("DELETE FROM tx WHERE contract_transaction_unique_key IN "
                    "(SELECT contract_transaction_unique_key FROM gone)")
    con.execute("DELETE FROM tx WHERE contract_transaction_unique_key IN (SELECT contract_transaction_unique_key FROM chg1)")
    con.execute("CHECKPOINT")
    con.execute("INSERT INTO tx BY NAME SELECT * EXCLUDE (is_delete) FROM chg1 WHERE NOT is_delete")
    con.execute("CHECKPOINT")
    n_superseded = _set_aside_superseded(con)
    con.execute("INSERT INTO touched SELECT old_key FROM superseded "
                "WHERE old_key NOT IN (SELECT contract_award_unique_key FROM touched)")
    con.execute("CHECKPOINT")
    con.execute("CREATE TEMP TABLE old_ids AS SELECT contract_award_unique_key, award_rowid FROM awards "
                "WHERE contract_award_unique_key IN (SELECT contract_award_unique_key FROM touched)")
    con.execute("DELETE FROM awards WHERE contract_award_unique_key IN (SELECT contract_award_unique_key FROM touched)")
    con.execute("CHECKPOINT")
    con.execute("CREATE TEMP TABLE pick AS " + PICK_SQL.format(
        where="WHERE contract_award_unique_key IN (SELECT contract_award_unique_key FROM touched)"))
    con.execute("""INSERT INTO awards BY NAME
        SELECT t.*, p.award_first_action_date, p.award_transaction_count, p.award_sum_obligation,
               p.award_base_start_date, p.award_has_base,
               coalesce(o.award_rowid, nextval('award_seq')) AS award_rowid
        FROM tx t JOIN pick p ON t.rowid = p.rid
        LEFT JOIN old_ids o USING (contract_award_unique_key)""")
    con.execute("CHECKPOINT")
    # Keyword index: drop every touched award's entry (gone awards included), then re-add the survivors.
    db = sqlite3.connect(os.path.join(tmp_out, "fts.sqlite"))
    db.execute("PRAGMA journal_mode=OFF")
    gone = [r[0] for r in con.execute("SELECT award_rowid FROM old_ids").fetchall()]
    for i in range(0, len(gone), 10_000):
        part = gone[i:i + 10_000]
        db.execute(f"DELETE FROM award_text WHERE rowid IN ({','.join('?' * len(part))})", part)
    q = con.execute(FTS_ROWS_SQL.format(
        award_filter="WHERE a.contract_award_unique_key IN (SELECT contract_award_unique_key FROM touched)",
        tx_filter="WHERE contract_award_unique_key IN (SELECT contract_award_unique_key FROM touched)"))
    n = 0
    while True:
        rows = q.fetchmany(50_000)
        if not rows:
            break
        db.executemany(FTS_INSERT, rows)
        n += len(rows)
    db.commit()
    db.close()
    stats = con.execute("SELECT count(*), max(cast(last_modified_date AS DATE)) FROM tx").fetchone()
    n_awards = con.execute("SELECT count(*) FROM awards").fetchone()[0]
    con.close()
    shutil.rmtree(scratch, ignore_errors=True)
    info_path = os.path.join(tmp_out, "base.json")
    info = json.load(open(info_path)) if os.path.exists(info_path) else {}
    info.setdefault("changes", []).append({
        "applied_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "files": [os.path.basename(z) for z in args.zip], "changed": n_chg, "deleted": n_del + n_gone,
        "superseded": n_superseded,
        "delete_lists": [os.path.basename(d) for d in (getattr(args, "deletes", None) or [])],
        "awards_touched": len(gone) or n,
    })
    info.update({"transactions": stats[0], "awards": n_awards, "last_modified": str(stats[1])})
    with open(info_path, "w") as f:
        json.dump(info, f, indent=1)
    os.replace(tmp_out, args.out)
    log(f"applied: {n_chg:,} changes, {n:,} awards reindexed, {time.time() - t0:.0f}s -> {args.out}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("stage", help="load one bulk zip into its own DuckDB file")
    s.add_argument("--zip", required=True)
    s.add_argument("--out", required=True)
    s.add_argument("--scratch")
    s.add_argument("--memory", default="3GB")
    s.add_argument("--threads", type=int, default=2)
    bp = sub.add_parser("base-staged", help="build a base from staged per-year DuckDB files")
    bp.add_argument("--staged", required=True)
    bp.add_argument("--out", required=True)
    bp.add_argument("--scratch")
    bp.add_argument("--memory", default="20GB")
    bp.add_argument("--threads", type=int, default=10)
    b = sub.add_parser("base", help="build a new base from the full yearly files")
    b.add_argument("--raw", required=True)
    b.add_argument("--out", required=True)
    b.add_argument("--fy", type=int, nargs="*")
    b.add_argument("--scratch", help="where CSVs are unpacked one part at a time (default: --out)")
    b.add_argument("--memory", default="4GB")
    b.add_argument("--threads", type=int, default=3)
    ap = sub.add_parser("apply", help="new base = live base + change files (never edits the live base)")
    ap.add_argument("--base", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--zip", required=True, nargs="+")
    ap.add_argument("--deletes", nargs="+", help="delete lists (CSV contract_transaction_unique_key,deleted_on) "
                    "made by sync.py --apply-deletes from USAspending's Delta file")
    ap.add_argument("--scratch")
    ap.add_argument("--memory", default="3GB")
    ap.add_argument("--threads", type=int, default=2)
    args = p.parse_args()
    if args.cmd == "base":
        base(args)
    elif args.cmd == "stage":
        stage(args)
    elif args.cmd == "base-staged":
        base_from_staged(args)
    elif args.cmd == "apply":
        apply_changes(args)


if __name__ == "__main__":
    main()
