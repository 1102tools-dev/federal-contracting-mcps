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
  award_display    one row per award: the columns search pages, award detail, PIID lookups and the IDV pages
                   read or filter on (DISPLAY_NARROW, plus DISPLAY_DETAIL unless --display narrow), sorted by
                   award_rowid so a page of ids prunes to its row groups
  award_key        (key_hash, contract_award_unique_key, award_rowid) sorted by key_hash = hash(key): an
                   award key lookup reads one row group (sorted strings sharing the CONT_AWD_ prefix barely prune)
  piid_key         (piid_hash, award_id_piid, award_rowid, award_or_idv_flag) sorted by piid_hash, the same for PIIDs
  meta             base name, build time, source and built row counts, recipient_12m_end

Usage: python build_hot.py --src DIR --out DIR --base NAME [--data-date YYYY-MM-DD] [--threads 2] [--memory 3GB]
                           [--no-index]
                           [--display full|narrow|none]
       python build_hot.py --src DIR --out DIR --base NAME --verify [--data-date YYYY-MM-DD --max-date-skew N]
           checks an existing hot.duckdb (meta.base, row counts against the source, hash probe, 12-month window
           end) and prints one JSON line; exit 0 when it is valid for the base. sync.py runs both.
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

DISPLAY_NARROW = tuple(c.strip() for c in (
    "award_rowid, contract_award_unique_key, award_id_piid, parent_award_id_piid, parent_award_agency_id, "
    "action_date, award_base_start_date, award_first_action_date, award_has_base, award_or_idv_flag, award_type, "
    "award_type_code, awarding_agency_name, awarding_sub_agency_code, awarding_sub_agency_name, "
    "current_total_value_of_award, extent_competed_code, funding_agency_name, funding_sub_agency_name, idv_type, "
    "last_modified_date, multiple_or_single_award_idv, naics_code, naics_description, ordering_period_end_date, "
    "period_of_performance_current_end_date, period_of_performance_potential_end_date, "
    "potential_total_value_of_award, primary_place_of_performance_country_code, "
    "primary_place_of_performance_state_code, prime_award_base_transaction_description, product_or_service_code, "
    "product_or_service_code_description, recipient_duns, recipient_name, recipient_parent_duns, "
    "recipient_parent_name, recipient_parent_uei, recipient_uei, total_dollars_obligated, "
    "total_outlayed_amount_for_overall_award, type_of_contract_pricing_code, type_of_idc, type_of_set_aside_code "
).split(","))
DISPLAY_DETAIL = tuple(c.strip() for c in (
    "awarding_office_name, clinger_cohen_act_planning, clinger_cohen_act_planning_code, "
    "commercial_item_acquisition_procedures, commercial_item_acquisition_procedures_code, consolidated_contract, "
    "consolidated_contract_code, construction_wage_rate_requirements, construction_wage_rate_requirements_code, "
    "contracting_officers_determination_of_business_size, cost_or_pricing_data, cost_or_pricing_data_code, "
    "disaster_emergency_fund_codes_for_overall_award, dod_acquisition_program_code, "
    "dod_acquisition_program_description, dod_claimant_program_code, dod_claimant_program_description, "
    "domestic_or_foreign_entity, domestic_or_foreign_entity_code, evaluated_preference, evaluated_preference_code, "
    "extent_competed, fair_opportunity_limited_sources, fair_opportunity_limited_sources_code, fed_biz_opps, "
    "fed_biz_opps_code, for_profit_organization, foreign_funding, foreign_funding_description, funding_office_name, "
    "funding_sub_agency_code, idv_type_code, information_technology_commercial_item_category, "
    "information_technology_commercial_item_category_code, interagency_contracting_authority, "
    "interagency_contracting_authority_code, labor_standards, labor_standards_code, major_program, "
    "materials_supplies_articles_equipment, materials_supplies_articles_equipment_code, multi_year_contract, "
    "multi_year_contract_code, national_interest_action, national_interest_action_code, nonprofit_organization, "
    "number_of_offers_received, other_than_full_and_open_competition, other_than_full_and_open_competition_code, "
    "parent_award_agency_name, parent_award_single_or_multiple, parent_award_type, "
    "price_evaluation_adjustment_preference_percent_difference, primary_place_of_performance_city_name, "
    "primary_place_of_performance_country_name, primary_place_of_performance_county_name, "
    "primary_place_of_performance_state_name, primary_place_of_performance_zip_4, "
    "prime_award_transaction_place_of_performance_cd_current, "
    "prime_award_transaction_place_of_performance_county_fips_code, prime_award_transaction_recipient_cd_current, "
    "prime_award_transaction_recipient_county_fips_code, program_acronym, purchase_card_as_payment_method, "
    "purchase_card_as_payment_method_code, recipient_address_line_1, recipient_address_line_2, recipient_city_name, "
    "recipient_country_code, recipient_country_name, recipient_county_name, recipient_state_code, "
    "recipient_state_name, recipient_zip_4_code, sea_transportation, sea_transportation_code, "
    "simplified_procedures_for_certain_commercial_items, simplified_procedures_for_certain_commercial_items_code, "
    "small_business_competitiveness_demonstration_program, solicitation_identifier, solicitation_procedures, "
    "solicitation_procedures_code, subcontracting_plan, subcontracting_plan_code, type_of_contract_pricing, "
    "type_of_idc_code, type_of_set_aside, woman_owned_business, women_owned_small_business, veteran_owned_business, "
    "service_disabled_veteran_owned_business, minority_owned_business, c8a_program_participant, "
    "historically_underutilized_business_zone_hubzone_firm, small_disadvantaged_business, foreign_owned, "
    "educational_institution, us_government_entity, highly_compensated_officer_1_name, "
    "highly_compensated_officer_1_amount, highly_compensated_officer_2_name, highly_compensated_officer_2_amount, "
    "highly_compensated_officer_3_name, highly_compensated_officer_3_amount, highly_compensated_officer_4_name, "
    "highly_compensated_officer_4_amount, highly_compensated_officer_5_name, highly_compensated_officer_5_amount "
).split(","))

# meta.hash_probe = hash(HASH_PROBE) at build time; the server uses the key tables only when its DuckDB agrees.
HASH_PROBE = "CONT_AWD_HASH_PROBE"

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


def verify(src: str, final: str, base: str, end: dt.date | None, max_skew_days: int) -> tuple[bool, dict]:
    """Check an existing hot.duckdb against its source: meta names the base, row counts match the source, the
    12-month window ends within max_skew_days of `end`, and the hash probe matches this DuckDB."""
    report: dict = {"base": base, "hot": final}
    problems: list[str] = []
    try:
        con = duckdb.connect(final, read_only=True)
    except duckdb.Error as e:
        return False, {**report, "problems": [f"unreadable: {type(e).__name__}: {e}"]}
    try:
        cols = {r[0] for r in con.execute("SELECT column_name FROM duckdb_columns() WHERE table_name = 'meta'").fetchall()}
        meta = dict(zip([d[0] for d in con.execute("SELECT * FROM meta LIMIT 1").description],
                        con.execute("SELECT * FROM meta LIMIT 1").fetchone() or ()))
        report["meta"] = {k: (str(v) if isinstance(v, (dt.date, dt.datetime)) else v) for k, v in meta.items()}
        if meta.get("base") != base:
            problems.append(f"meta.base {meta.get('base')} != {base}")
        tables = {r[0] for r in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
        need = {"tx_by_award", "idv_kids", "recipient_month", "recipient_12m", "ref_psc", "ref_naics", "ref_agency", "meta"}
        if need - tables:
            problems.append(f"missing tables {sorted(need - tables)}")
        if "hash_probe" in cols and con.execute("SELECT hash_probe = hash(?::VARCHAR) FROM meta",
                                                [HASH_PROBE]).fetchone()[0] is not True:
            problems.append("hash_probe differs from this DuckDB")
        con.execute(f"ATTACH '{src}' AS src (READ_ONLY)")
        src_tx = con.execute("SELECT count(*) FROM src.tx").fetchone()[0]
        src_awards = con.execute("SELECT count(*) FROM src.awards").fetchone()[0]
        got = {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
               for t in ("tx_by_award", "idv_kids", "award_display") if t in tables}
        report.update(src_tx=src_tx, src_awards=src_awards, rows=got)
        if got.get("tx_by_award") != src_tx or meta.get("src_tx_rows") != src_tx:
            problems.append(f"tx_by_award {got.get('tx_by_award')} / meta {meta.get('src_tx_rows')} != source tx {src_tx}")
        if "idv_kids" in got and got["idv_kids"] != meta.get("src_awards_with_parent"):
            problems.append(f"idv_kids {got['idv_kids']} != meta {meta.get('src_awards_with_parent')}")
        if "award_display" in got and got["award_display"] != src_awards:
            problems.append(f"award_display {got['award_display']} != source awards {src_awards}")
        if end is not None:
            got_end = meta.get("recipient_12m_end")
            if got_end is None or abs((end - got_end).days) > max_skew_days:
                problems.append(f"recipient_12m_end {got_end} is not within {max_skew_days} days of {end}")
    except duckdb.Error as e:
        problems.append(f"{type(e).__name__}: {e}")
    finally:
        con.close()
    report["problems"] = problems
    return not problems, report


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--verify", action="store_true",
                    help="check the existing <out>/<base>/hot.duckdb against the source; build nothing")
    ap.add_argument("--max-date-skew", type=int, default=0,
                    help="with --verify and --data-date: days recipient_12m_end may differ from the data date")
    ap.add_argument("--src", required=True, help="directory holding <base>/copy.duckdb")
    ap.add_argument("--out", required=True, help="directory to write <base>/hot.duckdb under")
    ap.add_argument("--base", required=True, help="base directory name, e.g. base-final")
    ap.add_argument("--data-date", help="end of the 12-month recipient window (default: see above)")
    ap.add_argument("--threads", type=int, default=2)
    ap.add_argument("--memory", default="3GB")
    ap.add_argument("--no-index", action="store_true", help="skip ART indexes (sorted data still prunes by zone maps)")
    ap.add_argument("--display", choices=("full", "narrow", "none"), default="full",
                    help="award_display columns: full (award detail too), narrow (search / PIID / IDV pages), none")
    a = ap.parse_args()

    src = os.path.join(a.src, a.base, "copy.duckdb")
    out_dir = os.path.join(a.out, a.base)
    final = os.path.join(out_dir, "hot.duckdb")
    if a.verify:
        if not os.path.exists(final):
            print(json.dumps({"ok": False, "hot": final, "problems": ["missing"]}), flush=True)
            return 1
        end = dt.date.fromisoformat(a.data_date) if a.data_date else None
        ok, report = verify(src, final, a.base, end, a.max_date_skew)
        print(json.dumps({"ok": ok, **report}, default=str), flush=True)
        return 0 if ok else 1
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

    src_awards = con.execute("SELECT count(*) FROM src.awards").fetchone()[0]
    got_display = None
    if a.display != "none":
        have = {r[0] for r in con.execute("SELECT column_name FROM duckdb_columns() WHERE database_name = 'src' "
                                          "AND table_name = 'awards'").fetchall()}
        want = list(dict.fromkeys(DISPLAY_NARROW + (DISPLAY_DETAIL if a.display == "full" else ())))
        missing = [c for c in want if c not in have]
        if missing:
            log(f"award_display: source lacks {len(missing)} columns, left out: {', '.join(missing)}")
        cols = ", ".join(f'"{c}"' for c in want if c in have)
        # load.py numbers award_rowid over the stored rows; when they are already in that order, a plain copy
        # (insertion order kept) is sorted without a sort of ~150 wide columns.
        lo, hi = con.execute("SELECT min(award_rowid - rowid), max(award_rowid - rowid) FROM src.awards").fetchone()
        order = "" if lo == hi else " ORDER BY award_rowid"
        timings["award_display"] = step(con, f"award_display ({len(want) - len(missing)} columns, {src_awards:,} rows"
                                        f"{', sorted' if order else ', already in award_rowid order'})",
                                        f"CREATE TABLE award_display AS SELECT {cols} FROM src.awards{order}")
        con.execute("CHECKPOINT")
        timings["award_key"] = step(con, "award_key", "CREATE TABLE award_key AS SELECT hash(contract_award_unique_key) "
                                    "AS key_hash, contract_award_unique_key, award_rowid FROM award_display ORDER BY 1")
        timings["piid_key"] = step(con, "piid_key", "CREATE TABLE piid_key AS SELECT hash(award_id_piid) AS piid_hash, "
                                   "award_id_piid, award_rowid, award_or_idv_flag FROM award_display "
                                   "WHERE award_id_piid IS NOT NULL ORDER BY 1")
        con.execute("CHECKPOINT")
        got_display = con.execute("SELECT count(*) FROM award_display").fetchone()[0]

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
    ok = got_tx == src_tx and got_kids == src_kids and got_display in (None, src_awards) and abs(float(sum_src or 0) - float(sum_rm or 0)) < 1
    con.execute("DETACH src")
    con.execute("CREATE TABLE meta AS SELECT ?::VARCHAR AS base, ?::TIMESTAMP AS built_at, ?::BIGINT AS src_tx_rows, "
                "?::BIGINT AS src_awards_with_parent, ?::BIGINT AS tx_by_award_rows, ?::BIGINT AS idv_kids_rows, "
                "?::BIGINT AS recipient_month_rows, ?::VARCHAR AS indexes, ?::DOUBLE AS build_seconds, "
                "?::DATE AS recipient_12m_end, ?::BIGINT AS src_awards, ?::BIGINT AS award_display_rows, "
                "hash(?::VARCHAR) AS hash_probe",
                [a.base, dt.datetime.now(dt.timezone.utc).replace(tzinfo=None), src_tx, src_kids, got_tx, got_kids,
                 got_rm, ",".join(indexes), time.time() - started, end, src_awards, got_display, HASH_PROBE])
    con.execute("CHECKPOINT")
    con.close()
    shutil.rmtree(spill, ignore_errors=True)
    log(f"built: tx_by_award={got_tx:,} idv_kids={got_kids:,} recipient_month={got_rm:,} award_display={got_display} "
        f"obligation src={sum_src} hot={sum_rm}")
    if not ok:
        log("row counts or obligation total differ from the source; leaving hot.duckdb.tmp in place")
        return 1
    os.replace(tmp, final)
    log(f"done in {time.time() - started:.0f}s: {final} ({os.path.getsize(final) / 1e9:.2f} GB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
