"""Build the small "hot" side file for a USAspending copy base.

Reads <src>/<base>/copy.duckdb read-only and writes <out>/<base>/hot.duckdb (built as .tmp, then renamed):

  tx_by_award      the columns the transactions endpoint returns, plus contract_award_unique_key,
                   sorted by award then action_date so one award's rows sit together
  idv_kids         awards with a parent_award_id_piid, only the columns the IDV children /
                   activity / amounts endpoints read, sort or show, sorted by parent_award_id_piid
  recipient_month  obligation sums and transaction counts by recipient, agency, award type code,
                   award/IDV flag and fiscal year / fiscal month, for recipient-filtered spending_over_time and
                   spending_by_category(recipient)
  recipient_12m    per recipient (UEI, else DUNS, else name): latest ids and names and the obligation sum over
                   the 12 months ending on the data date (meta.recipient_12m_end), for recipient/ and the
                   recipient autocomplete without the in-memory rollup at start
  ref_psc          distinct PSC codes with their latest description   (PSC autocomplete)
  ref_naics        distinct NAICS codes with their latest description (NAICS autocomplete)
  ref_agency       awarding / funding agency + sub-agency pairs       (agency autocompletes)
  meta             base name, build time, source and built row counts, recipient_12m_end

Usage: python build_hot.py --src DIR --out DIR --base NAME [--data-date YYYY-MM-DD] [--threads 2] [--memory 3GB]
                           [--no-index]
--data-date defaults to the manifest's data_date when <src>/manifest.json names this base, else today.
Run it at low priority beside production, e.g. nice -n 15 ionice -c3.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import sys
import time

import duckdb

TX_COLS = ("contract_award_unique_key, contract_transaction_unique_key, award_or_idv_flag, award_type_code, award_type, "
           "idv_type_code, idv_type, type_of_idc_code, type_of_idc, action_date, action_type_code, action_type, "
           "modification_number, transaction_description, federal_action_obligation")

# Union of the IDV children (CHILD_COLS + sort columns), activity (ACT_*) and amounts (AMOUNT_COLS) columns.
KID_COLS = ("parent_award_id_piid, parent_award_agency_id, contract_award_unique_key, award_id_piid, award_or_idv_flag, "
            "awarding_sub_agency_code, award_has_base, award_type, idv_type, prime_award_base_transaction_description, "
            "funding_agency_name, awarding_agency_name, ordering_period_end_date, total_dollars_obligated, "
            "current_total_value_of_award, potential_total_value_of_award, period_of_performance_current_end_date, "
            "period_of_performance_potential_end_date, award_base_start_date, recipient_name, recipient_uei, "
            "recipient_duns, recipient_parent_uei, recipient_parent_duns")

FY = "(year(action_date) + CASE WHEN month(action_date) >= 10 THEN 1 ELSE 0 END)"
FM = "((month(action_date) + 2) % 12 + 1)"  # fiscal month, October = 1

RECIPIENT_MONTH = f"""
SELECT recipient_name, recipient_uei, recipient_duns, recipient_parent_name, recipient_parent_uei,
       recipient_parent_duns, awarding_agency_code, awarding_agency_name, funding_agency_name, award_type_code,
       award_or_idv_flag,
       {FY}::SMALLINT AS fiscal_year, {FM}::TINYINT AS fiscal_month,
       sum(federal_action_obligation) AS obligation, count(*)::INTEGER AS tx_count,
       max(action_date) AS last_action_date
FROM src.tx
WHERE action_date IS NOT NULL
GROUP BY ALL
ORDER BY recipient_name, fiscal_year, fiscal_month
"""


# Same queries as server.py (RECIPIENT_12M_SQL, _code_rows, AGENCY_PAIRS_SQL), over the attached source.
RECIPIENT_12M = """
SELECT arg_max(recipient_uei, action_date) AS recipient_uei, arg_max(recipient_duns, action_date) AS recipient_duns,
       arg_max(recipient_name, action_date) AS recipient_name,
       arg_max(recipient_parent_uei, action_date) AS recipient_parent_uei,
       arg_max(recipient_parent_duns, action_date) AS recipient_parent_duns,
       arg_max(recipient_parent_name, action_date) AS recipient_parent_name,
       sum(federal_action_obligation) AS amount
FROM src.tx WHERE action_date > ? AND action_date <= ?
GROUP BY coalesce('uei-' || recipient_uei, 'duns-' || recipient_duns, 'name-' || recipient_name)
"""
REF_CODES = ("SELECT {code} AS code, arg_max({desc}, action_date) AS description FROM src.awards "
             "WHERE {code} IS NOT NULL GROUP BY 1 ORDER BY 1")
REF_AGENCY = " UNION ALL ".join(
    f"SELECT '{k}' AS kind, {k}_agency_code AS toptier_code, {k}_agency_name AS toptier_name, "
    f"{k}_sub_agency_name AS subtier_name FROM src.awards WHERE {k}_sub_agency_name IS NOT NULL GROUP BY ALL"
    for k in ("awarding", "funding"))


def data_date(src_dir: str, base: str, given: str | None) -> dt.date:
    if given:
        return dt.date.fromisoformat(given)
    try:
        with open(os.path.join(src_dir, "manifest.json")) as f:
            m = json.load(f)
        if m.get("base") == base and m.get("data_date"):
            return dt.date.fromisoformat(str(m["data_date"]))
    except (OSError, ValueError):
        pass
    return dt.date.today()


def window(end: dt.date) -> tuple[dt.date, dt.date]:
    start = end.replace(year=end.year - 1) if not (end.month == 2 and end.day == 29) else end - dt.timedelta(days=365)
    return start, end


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%H:%M:%S}] {msg}", flush=True)


def step(con: duckdb.DuckDBPyConnection, label: str, sql: str) -> float:
    t = time.time()
    con.execute(sql)
    took = time.time() - t
    log(f"{label}: {took:.1f}s")
    return took


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src", required=True, help="directory holding <base>/copy.duckdb")
    ap.add_argument("--out", required=True, help="directory to write <base>/hot.duckdb under")
    ap.add_argument("--base", required=True, help="base directory name, e.g. base-final")
    ap.add_argument("--data-date", help="end of the 12-month recipient window (default: see above)")
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--memory", default="3GB")
    ap.add_argument("--no-index", action="store_true", help="skip ART indexes (sorted data still prunes by zone maps)")
    a = ap.parse_args()

    src = os.path.join(a.src, a.base, "copy.duckdb")
    out_dir = os.path.join(a.out, a.base)
    final = os.path.join(out_dir, "hot.duckdb")
    tmp = final + ".tmp"
    spill = os.path.join(out_dir, ".spill")
    os.makedirs(out_dir, exist_ok=True)
    for p in (tmp, tmp + ".wal"):
        if os.path.exists(p):
            os.remove(p)
    os.makedirs(spill, exist_ok=True)

    started = time.time()
    con = duckdb.connect(tmp)
    con.execute(f"PRAGMA threads={int(a.threads)}")
    con.execute(f"SET memory_limit='{a.memory}'")
    con.execute(f"SET temp_directory='{spill}'")
    con.execute("SET preserve_insertion_order=true")
    con.execute(f"ATTACH '{src}' AS src (READ_ONLY)")
    timings: dict[str, float] = {}

    src_tx = con.execute("SELECT count(*) FROM src.tx").fetchone()[0]
    src_kids = con.execute("SELECT count(*) FROM src.awards WHERE parent_award_id_piid IS NOT NULL").fetchone()[0]
    log(f"source: tx={src_tx:,} awards_with_parent={src_kids:,}")

    timings["tx_by_award"] = step(con, "tx_by_award", f"CREATE TABLE tx_by_award AS SELECT {TX_COLS} FROM src.tx "
                                  "ORDER BY contract_award_unique_key, action_date")
    con.execute("CHECKPOINT")
    timings["idv_kids"] = step(con, "idv_kids", f"CREATE TABLE idv_kids AS SELECT {KID_COLS} FROM src.awards "
                               "WHERE parent_award_id_piid IS NOT NULL ORDER BY parent_award_id_piid, parent_award_agency_id")
    con.execute("CHECKPOINT")
    timings["recipient_month"] = step(con, "recipient_month", "CREATE TABLE recipient_month AS " + RECIPIENT_MONTH)
    con.execute("CHECKPOINT")
    end = data_date(a.src, a.base, a.data_date)
    t = time.time()
    con.execute("CREATE TABLE recipient_12m AS " + RECIPIENT_12M, list(window(end)))
    timings["recipient_12m"] = time.time() - t
    log(f"recipient_12m (to {end}): {timings['recipient_12m']:.1f}s")
    timings["ref_psc"] = step(con, "ref_psc", "CREATE TABLE ref_psc AS " + REF_CODES.format(
        code="product_or_service_code", desc="product_or_service_code_description"))
    timings["ref_naics"] = step(con, "ref_naics", "CREATE TABLE ref_naics AS " + REF_CODES.format(
        code="naics_code", desc="naics_description"))
    timings["ref_agency"] = step(con, "ref_agency", "CREATE TABLE ref_agency AS " + REF_AGENCY)
    con.execute("CHECKPOINT")

    indexes = []
    if not a.no_index:
        for name, sql in (("hot_tx_award", "CREATE INDEX hot_tx_award ON tx_by_award(contract_award_unique_key)"),
                          ("hot_kids_parent", "CREATE INDEX hot_kids_parent ON idv_kids(parent_award_id_piid)")):
            try:
                timings[name] = step(con, name, sql)
                con.execute("CHECKPOINT")
                indexes.append(name)
            except duckdb.Error as e:  # an index that will not fit in memory: the sort order still prunes
                log(f"{name} skipped: {e}")

    got_tx = con.execute("SELECT count(*) FROM tx_by_award").fetchone()[0]
    got_kids = con.execute("SELECT count(*) FROM idv_kids").fetchone()[0]
    got_rm = con.execute("SELECT count(*) FROM recipient_month").fetchone()[0]
    sum_src = con.execute("SELECT sum(federal_action_obligation) FROM src.tx WHERE action_date IS NOT NULL").fetchone()[0]
    sum_rm = con.execute("SELECT sum(obligation) FROM recipient_month").fetchone()[0]
    ok = got_tx == src_tx and got_kids == src_kids and abs(float(sum_src or 0) - float(sum_rm or 0)) < 1
    con.execute("DETACH src")
    con.execute("CREATE TABLE meta AS SELECT ?::VARCHAR AS base, ?::TIMESTAMP AS built_at, ?::BIGINT AS src_tx_rows, "
                "?::BIGINT AS src_awards_with_parent, ?::BIGINT AS tx_by_award_rows, ?::BIGINT AS idv_kids_rows, "
                "?::BIGINT AS recipient_month_rows, ?::VARCHAR AS indexes, ?::DOUBLE AS build_seconds, "
                "?::DATE AS recipient_12m_end",
                [a.base, dt.datetime.now(dt.timezone.utc).replace(tzinfo=None), src_tx, src_kids, got_tx, got_kids,
                 got_rm, ",".join(indexes), time.time() - started, end])
    con.execute("CHECKPOINT")
    con.close()
    shutil.rmtree(spill, ignore_errors=True)
    log(f"built: tx_by_award={got_tx:,} idv_kids={got_kids:,} recipient_month={got_rm:,} "
        f"obligation src={sum_src} hot={sum_rm}")
    if not ok:
        log("row counts or obligation total differ from the source; leaving hot.duckdb.tmp in place")
        return 1
    os.replace(tmp, final)
    log(f"done in {time.time() - started:.0f}s: {final} ({os.path.getsize(final) / 1e9:.2f} GB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
