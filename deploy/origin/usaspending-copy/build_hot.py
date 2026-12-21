"""Build the small "hot" side file for a USAspending copy base.

Reads <src>/<base>/copy.duckdb read-only and writes <out>/<base>/hot.duckdb (built as .tmp, then renamed):

  tx_by_award      the columns the transactions endpoint returns, plus contract_award_unique_key and the two
                   option values IDV amounts/activity sum, sorted by award then action_date so one award's rows sit
                   together (the base keeps no indexes: this is the per-award transaction lookup)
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
  piid_prefix      (award_id_piid, award_rowid) sorted by award_id_piid: a keyword's contract-number prefix match
                   reads only the row groups of that prefix (live matches every keyword as a PIID prefix)
  tx_kw            the transaction keyword search's table: per transaction its award_rowid, the columns the search
                   filters, sorts, shows or matches by name (TX_KW_COLS), sorted by action_date so a date window
                   reads only its own row groups; a keyword's matched award rowids, description pattern and name
                   values then filter, sort and page in one pass
  tx_names         (col, value): the distinct values of tx_kw's name columns, the text a keyword is matched against
  rcp_name         (name_id, name, awards): the distinct recipient names award answers match recipient text against
                   (awards.recipient_name and recipient_parent_name_raw), numbered in name order, with how many
                   awards carry each
  rcp_award        (name_id, award_rowid): every award under each of its names, sorted by name_id, so the awards of
                   the names a recipient text matches are found without scanning the awards' names
  rcp_id           the distinct recipient ids (UEI / DUNS, own and parent's) in recipient_month, sorted: whether an
                   id-like recipient text starts any id at all
  tx_kw_text       row for row with tx_kw (rowid i is tx_kw's rowid i): the award_rowid and the keyword index's
                   award fields of the row's award (load.FTS_ROWS_SQL: recipient name, NAICS and PSC descriptions,
                   PSC code, recipient ids), so the keyword search reads them with the row instead of looking each
                   award up in award_display (about 0.6 ms an award); built in TX_TEXT_PASSES slices of tx_kw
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
           "modification_number, transaction_description, federal_action_obligation, base_and_exercised_options_value, "
           "base_and_all_options_value")

# tx_kw: the keyword transaction search (server.py _tx_keyword_rows_kw). TX_KW_NAMES are the name fields upstream's
# keyword_search matches beyond the keyword index (server.py NAME_COLS), read per transaction.
TX_KW_NAMES = ("awarding_agency_name", "awarding_sub_agency_name", "funding_agency_name", "funding_sub_agency_name",
               "recipient_parent_name", "primary_place_of_performance_city_name",
               "primary_place_of_performance_county_name", "primary_place_of_performance_country_name",
               "recipient_city_name", "recipient_county_name", "recipient_country_name")
TX_KW_COLS = ("action_date", "federal_action_obligation", "award_type_code", "award_or_idv_flag", "idv_type_code",
              "type_of_idc_code", "action_type_code", "modification_number", "contract_transaction_unique_key",
              "transaction_description", *TX_KW_NAMES)
# Built in source order (src.tx is sorted by action_date, with each night's changes appended), so the wide rows
# are never sorted, joined or spilled. Award rowids are found on narrow rows: the transactions' award key hashes
# (temp table) are joined to award_key in TX_PASSES slices of the hash range (award_key is sorted by key_hash,
# so each slice's build side is small and read alone); key hashes two awards share are joined on the key itself.
# The result, sorted by source rowid, is lined up with the wide columns by POSITIONAL JOIN, and the line-up is
# checked row by row through a hash of the transaction key.
TX_PASSES = 8
TX_KW = ("CREATE TABLE tx_kw AS SELECT w.award_rowid, " + ", ".join(f"t.{c}" for c in TX_KW_COLS) +
         " FROM (SELECT " + ", ".join(TX_KW_COLS) + " FROM src.tx) t POSITIONAL JOIN (SELECT award_rowid FROM tx_aw) w")
TX_KW_CHECK = ("SELECT count(*) FILTER (WHERE w.h IS DISTINCT FROM hash(k.contract_transaction_unique_key)), count(*) "
               "FROM (SELECT contract_transaction_unique_key FROM tx_kw) k POSITIONAL JOIN (SELECT h FROM tx_aw) w")


def build_tx_kw(con: duckdb.DuckDBPyConnection, timings: dict) -> tuple[int, int, int]:
    """Create tx_kw (see TX_KW). Returns (rows, rows without an award, rows whose line-up check failed)."""
    t = time.time()
    con.execute("CREATE TEMP TABLE tx_h AS SELECT rowid AS r, hash(contract_award_unique_key) AS key_hash, "
                "hash(contract_transaction_unique_key) AS h FROM src.tx")
    con.execute("CREATE TEMP TABLE dup_hash AS SELECT key_hash FROM award_key GROUP BY 1 HAVING count(*) > 1")
    con.execute("CREATE TEMP TABLE tx_aw_parts (r BIGINT, h UBIGINT, award_rowid BIGINT)")
    edges = [round(i * 2**64 / TX_PASSES) for i in range(TX_PASSES + 1)]
    # LEFT JOINs: a transaction whose award is missing keeps its place (NULL award_rowid), so the line-up holds.
    for lo, hi in zip(edges, edges[1:]):
        con.execute("INSERT INTO tx_aw_parts SELECT t.r, t.h, k.award_rowid FROM (SELECT * FROM tx_h WHERE key_hash >= "
                    "?::UBIGINT AND key_hash < ?::HUGEINT AND key_hash NOT IN (SELECT key_hash FROM dup_hash)) t "
                    "LEFT JOIN (SELECT key_hash, award_rowid FROM award_key WHERE key_hash >= ?::UBIGINT AND "
                    "key_hash < ?::HUGEINT) k USING (key_hash)", [lo, hi, lo, hi])
    if con.execute("SELECT count(*) FROM dup_hash").fetchone()[0]:
        con.execute("INSERT INTO tx_aw_parts SELECT x.rowid, hash(x.contract_transaction_unique_key), k.award_rowid "
                    "FROM (SELECT rowid, * FROM src.tx WHERE hash(contract_award_unique_key) IN "
                    "(SELECT key_hash FROM dup_hash)) x LEFT JOIN award_key k ON k.key_hash = "
                    "hash(x.contract_award_unique_key) AND k.contract_award_unique_key = x.contract_award_unique_key")
    con.execute("CREATE TEMP TABLE tx_aw AS SELECT r, h, award_rowid FROM tx_aw_parts ORDER BY r")
    con.execute("DROP TABLE tx_aw_parts")
    con.execute("DROP TABLE tx_h")
    timings["tx_aw"] = time.time() - t
    log(f"tx_aw (award rowid per transaction, temp): {timings['tx_aw']:.1f}s")
    timings["tx_kw"] = step(con, "tx_kw", TX_KW)
    misaligned, _ = con.execute(TX_KW_CHECK).fetchone()
    con.execute("DROP TABLE tx_aw")
    con.execute("DROP TABLE dup_hash")
    con.execute("CHECKPOINT")
    rows, orphans = con.execute("SELECT count(*), count(*) FILTER (award_rowid IS NULL) FROM tx_kw").fetchone()
    log(f"tx_kw: {rows:,} rows, {orphans:,} without an award, {misaligned:,} misaligned")
    return rows, orphans, misaligned


# tx_kw_text: per tx_kw row, its award's fields as the keyword index holds them (load.FTS_ROWS_SQL), in tx_kw's
# order. Each slice of tx_kw rowids joins its award rowids to award_display and is inserted in rowid order; the
# line-up is then checked row by row on award_rowid.
TX_TEXT_PASSES = 16
TX_KW_TEXT_COLS = ("aw_recipient_name", "aw_naics_description", "aw_psc_description", "aw_psc_code", "aw_recipient_ids")
TX_TEXT_SRC = ("recipient_name", "naics_description", "product_or_service_code_description", "product_or_service_code",
               "recipient_uei", "recipient_duns", "recipient_parent_uei", "recipient_parent_duns")
TX_KW_TEXT_CHECK = ("SELECT count(*) FILTER (WHERE k.award_rowid IS DISTINCT FROM t.award_rowid), count(*) FROM "
                    "(SELECT award_rowid FROM tx_kw) k POSITIONAL JOIN (SELECT award_rowid FROM tx_kw_text) t")


def build_tx_kw_text(con: duckdb.DuckDBPyConnection, timings: dict) -> tuple[int, int] | None:
    """Create tx_kw_text (see TX_KW_TEXT_COLS). Returns (rows, rows whose line-up check failed); None when
    award_display lacks a field (nothing is built; the search then reads award_display)."""
    have = {r[0] for r in con.execute("SELECT column_name FROM duckdb_columns() WHERE database_name = "
                                      "current_database() AND table_name = 'award_display'").fetchall()}
    if set(TX_TEXT_SRC) - have:
        log(f"tx_kw_text: award_display lacks {sorted(set(TX_TEXT_SRC) - have)}, not built")
        return None
    t = time.time()
    con.execute("CREATE TABLE tx_kw_text (award_rowid BIGINT, " + ", ".join(f"{c} VARCHAR" for c in TX_KW_TEXT_COLS) + ")")
    n = con.execute("SELECT count(*) FROM tx_kw").fetchone()[0]
    edges = [round(i * n / TX_TEXT_PASSES) for i in range(TX_TEXT_PASSES + 1)]
    for lo, hi in zip(edges, edges[1:]):
        con.execute("INSERT INTO tx_kw_text SELECT k.award_rowid, d.recipient_name, d.naics_description, "
                    "d.product_or_service_code_description, d.product_or_service_code, concat_ws(' ', d.recipient_uei, "
                    "d.recipient_duns, d.recipient_parent_uei, d.recipient_parent_duns) FROM (SELECT rowid AS r, "
                    "award_rowid FROM tx_kw WHERE rowid >= ? AND rowid < ?) k LEFT JOIN award_display d "
                    "USING (award_rowid) ORDER BY k.r", [lo, hi])
    timings["tx_kw_text"] = time.time() - t
    misaligned, rows = con.execute(TX_KW_TEXT_CHECK).fetchone()
    con.execute("CHECKPOINT")
    log(f"tx_kw_text: {rows:,} rows, {misaligned:,} misaligned, {timings['tx_kw_text']:.1f}s")
    return rows, misaligned


TX_NAMES = ("CREATE TABLE tx_names AS " + " UNION ALL ".join(
    f"SELECT '{c}' AS col, {c} AS value FROM tx_kw WHERE {c} IS NOT NULL GROUP BY ALL" for c in TX_KW_NAMES) +
    " ORDER BY col, value")


# Recipient text on award answers (server.py _recipient_award_ids): the text is matched against these few distinct
# names (under a million) instead of every award's two name columns (77M rows each), and the matched names' awards
# are read from rcp_award by name_id. The names are exactly the values the full scan reads (NULLs match nothing).
RCP_NAME = ("CREATE TABLE rcp_name AS SELECT (row_number() OVER (ORDER BY name))::INTEGER AS name_id, name, "
            "count(*) AS awards FROM (SELECT recipient_name AS name FROM src.awards WHERE recipient_name IS NOT NULL "
            "UNION ALL SELECT recipient_parent_name_raw FROM src.awards WHERE recipient_parent_name_raw IS NOT NULL "
            "AND recipient_parent_name_raw IS DISTINCT FROM recipient_name) GROUP BY name ORDER BY name_id")
RCP_AWARD = ("CREATE TABLE rcp_award AS SELECT n.name_id, a.award_rowid FROM (SELECT award_rowid, recipient_name AS name "
             "FROM src.awards WHERE recipient_name IS NOT NULL UNION ALL SELECT award_rowid, recipient_parent_name_raw "
             "FROM src.awards WHERE recipient_parent_name_raw IS NOT NULL AND recipient_parent_name_raw IS DISTINCT "
             "FROM recipient_name) a JOIN rcp_name n USING (name) ORDER BY 1, 2")
RCP_ID = ("CREATE TABLE rcp_id AS SELECT DISTINCT id FROM (SELECT unnest([recipient_uei, recipient_duns, "
          "recipient_parent_uei, recipient_parent_duns]) AS id FROM recipient_month) WHERE id IS NOT NULL ORDER BY 1")
# rcp_award must hold one row per (award, name): as many as rcp_name's award counts add up to.
RCP_CHECK = "SELECT (SELECT count(*) FROM rcp_award), (SELECT coalesce(sum(awards), 0) FROM rcp_name)"


def build_rcp(con: duckdb.DuckDBPyConnection, timings: dict) -> bool:
    """Create rcp_name, rcp_award and rcp_id (see RCP_NAME). False when rcp_award's rows do not add up."""
    timings["rcp_name"] = step(con, "rcp_name", RCP_NAME)
    timings["rcp_award"] = step(con, "rcp_award", RCP_AWARD)
    timings["rcp_id"] = step(con, "rcp_id", RCP_ID)
    con.execute("CHECKPOINT")
    got, want = con.execute(RCP_CHECK).fetchone()
    log(f"rcp_award: {got:,} rows, rcp_name award counts add up to {want:,}")
    return got == want


# Union of the IDV children (CHILD_COLS + sort columns), activity (ACT_*) and amounts (AMOUNT_COLS) columns.
KID_COLS = ("parent_award_id_piid, parent_award_agency_id, contract_award_unique_key, award_id_piid, award_or_idv_flag, "
            "awarding_sub_agency_code, award_has_base, award_type, idv_type, prime_award_base_transaction_description, "
            "funding_agency_name, awarding_agency_name, ordering_period_end_date, total_dollars_obligated, "
            "current_total_value_of_award, potential_total_value_of_award, period_of_performance_current_end_date, "
            "period_of_performance_potential_end_date, award_base_start_date, recipient_name, recipient_uei, "
            "recipient_duns, recipient_parent_uei, recipient_parent_duns, award_sum_obligation")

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
    "total_outlayed_amount_for_overall_award, type_of_contract_pricing_code, type_of_idc, type_of_set_aside_code, "
    "award_sum_obligation "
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
    "highly_compensated_officer_4_amount, highly_compensated_officer_5_name, highly_compensated_officer_5_amount, "
    # award_detail.py: live's transaction order, raw recipient names, state FIPS and every business-category flag
    "contract_transaction_unique_key, modification_number, contracting_officers_determination_of_business_size_code, "
    "prime_award_transaction_place_of_performance_state_fips_code, prime_award_transaction_recipient_state_fips_code, "
    "recipient_name_raw, recipient_parent_name_raw, transaction_description, corporate_entity_tax_exempt, "
    "corporate_entity_not_tax_exempt, partnership_or_limited_liability_partnership, sole_proprietorship, "
    "manufacturer_of_goods, subchapter_scorporation, limited_liability_corporation, "
    "alaskan_native_corporation_owned_firm, american_indian_owned_business, asian_pacific_american_owned_business, "
    "black_american_owned_business, hispanic_american_owned_business, native_american_owned_business, "
    "native_hawaiian_organization_owned_firm, subcontinent_asian_asian_indian_american_owned_business, "
    "tribally_owned_firm, other_minority_owned_business, economically_disadvantaged_women_owned_small_business, "
    "joint_venture_women_owned_small_business, joint_venture_economic_disadvantaged_women_owned_small_bus, "
    "the_ability_one_program, dot_certified_disadvantage, emerging_small_business, "
    "federally_funded_research_and_development_corp, labor_surplus_area_firm, sba_certified_8a_joint_venture, "
    "self_certified_small_disadvantaged_business, small_agricultural_cooperative, "
    "community_developed_corporation_owned_firm, foreign_government, international_organization, domestic_shelter, "
    "hospital_flag, veterinary_hospital, foundation, community_development_corporation, "
    "other_not_for_profit_organization, state_controlled_institution_of_higher_learning, 1862_land_grant_college, "
    "1890_land_grant_college, 1994_land_grant_college, private_university_or_college, minority_institution, "
    "historically_black_college, tribal_college, alaskan_native_servicing_institution, "
    "native_hawaiian_servicing_institution, hispanic_servicing_institution, school_of_forestry, veterinary_college, "
    "us_federal_government, federal_agency, interstate_entity, us_state_government, council_of_governments, "
    "city_local_government, county_local_government, inter_municipal_local_government, municipality_local_government, "
    "township_local_government, us_local_government, local_government_owned, school_district_local_government, "
    "us_tribal_government, indian_tribe_federally_recognized, housing_authorities_public_tribal, airport_authority, "
    "port_authority, transit_authority, planning_commission "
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
        need = {"tx_by_award", "idv_kids", "recipient_month", "recipient_12m", "ref_psc", "ref_naics", "ref_agency",
                "meta", "tx_kw", "tx_names"}
        if need - tables:
            problems.append(f"missing tables {sorted(need - tables)}")
        if "hash_probe" in cols and con.execute("SELECT hash_probe = hash(?::VARCHAR) FROM meta",
                                                [HASH_PROBE]).fetchone()[0] is not True:
            problems.append("hash_probe differs from this DuckDB")
        con.execute(f"ATTACH '{src}' AS src (READ_ONLY)")
        src_tx = con.execute("SELECT count(*) FROM src.tx").fetchone()[0]
        src_awards = con.execute("SELECT count(*) FROM src.awards").fetchone()[0]
        got = {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
               for t in ("tx_by_award", "idv_kids", "award_display", "tx_kw") if t in tables}
        report.update(src_tx=src_tx, src_awards=src_awards, rows=got)
        if got.get("tx_by_award") != src_tx or meta.get("src_tx_rows") != src_tx:
            problems.append(f"tx_by_award {got.get('tx_by_award')} / meta {meta.get('src_tx_rows')} != source tx {src_tx}")
        if "idv_kids" in got and got["idv_kids"] != meta.get("src_awards_with_parent"):
            problems.append(f"idv_kids {got['idv_kids']} != meta {meta.get('src_awards_with_parent')}")
        if "tx_kw" in got:
            kw_cols = {r[0] for r in con.execute("SELECT column_name FROM duckdb_columns() WHERE database_name = "
                                                 "current_database() AND table_name = 'tx_kw'").fetchall()}
            if {"award_rowid", *TX_KW_COLS} - kw_cols:
                problems.append(f"tx_kw lacks {sorted({'award_rowid', *TX_KW_COLS} - kw_cols)}")
            if got["tx_kw"] != src_tx:
                problems.append(f"tx_kw {got['tx_kw']} != source tx {src_tx}")
            elif con.execute("SELECT count(*) FROM tx_kw WHERE award_rowid IS NULL").fetchone()[0]:
                problems.append("tx_kw has transactions without an award_rowid")
            odd = [r[0] for r in con.execute("SELECT DISTINCT col FROM tx_names").fetchall() if r[0] not in TX_KW_NAMES]
            if odd:
                problems.append(f"tx_names holds unknown columns {odd}")
            if "tx_kw_text" in tables:  # optional (older files lack it), but when there it must line up with tx_kw
                bad, n = con.execute(TX_KW_TEXT_CHECK).fetchone()
                if n != got["tx_kw"] or bad:
                    problems.append(f"tx_kw_text: {n} rows, {bad} not lined up with tx_kw")
        if "piid_prefix" in tables and "piid_key" in tables:  # optional (older files lack it)
            n_prefix, n_key = con.execute("SELECT (SELECT count(*) FROM piid_prefix), "
                                          "(SELECT count(*) FROM piid_key)").fetchone()
            if n_prefix != n_key:
                problems.append(f"piid_prefix {n_prefix} != piid_key {n_key}")
        if {"rcp_name", "rcp_award"} <= tables:  # optional (older files lack them); when there they must add up
            n, want = con.execute(RCP_CHECK).fetchone()
            if n != want:
                problems.append(f"rcp_award {n} rows != rcp_name award counts {want}")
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
    rcp_ok = build_rcp(con, timings)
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
        timings["piid_prefix"] = step(con, "piid_prefix", "CREATE TABLE piid_prefix AS SELECT award_id_piid, "
                                      "award_rowid FROM piid_key ORDER BY award_id_piid")
        con.execute("CHECKPOINT")
        got_display = con.execute("SELECT count(*) FROM award_display").fetchone()[0]

    got_kw = kw_orphans = kw_misaligned = text = None
    if a.display != "none":  # award rowids come from award_key
        got_kw, kw_orphans, kw_misaligned = build_tx_kw(con, timings)
        timings["tx_names"] = step(con, "tx_names", TX_NAMES)
        con.execute("CHECKPOINT")
        text = build_tx_kw_text(con, timings)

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
    kw_ok = got_kw is None or (got_kw == src_tx and not kw_orphans and not kw_misaligned)
    if got_kw is not None and text is not None and (text[0] != got_kw or text[1]):
        log(f"tx_kw_text: {text[0]:,} rows, {text[1]:,} misaligned against tx_kw {got_kw:,}")
        kw_ok = False
    if not rcp_ok:
        log("rcp_award rows do not add up to rcp_name's award counts")
    ok = rcp_ok and kw_ok and got_tx == src_tx and got_kids == src_kids and got_display in (None, src_awards) and abs(float(sum_src or 0) - float(sum_rm or 0)) < 1
    con.execute("DETACH src")
    con.execute("CREATE TABLE meta AS SELECT ?::VARCHAR AS base, ?::TIMESTAMP AS built_at, ?::BIGINT AS src_tx_rows, "
                "?::BIGINT AS src_awards_with_parent, ?::BIGINT AS tx_by_award_rows, ?::BIGINT AS idv_kids_rows, "
                "?::BIGINT AS recipient_month_rows, ?::VARCHAR AS indexes, ?::DOUBLE AS build_seconds, "
                "?::DATE AS recipient_12m_end, ?::BIGINT AS src_awards, ?::BIGINT AS award_display_rows, "
                "hash(?::VARCHAR) AS hash_probe, ?::BIGINT AS tx_kw_rows",
                [a.base, dt.datetime.now(dt.timezone.utc).replace(tzinfo=None), src_tx, src_kids, got_tx, got_kids,
                 got_rm, ",".join(indexes), time.time() - started, end, src_awards, got_display, HASH_PROBE, got_kw])
    con.execute("CHECKPOINT")
    con.close()
    shutil.rmtree(spill, ignore_errors=True)
    log(f"built: tx_by_award={got_tx:,} idv_kids={got_kids:,} recipient_month={got_rm:,} award_display={got_display} "
        f"tx_kw={got_kw} "
        f"obligation src={sum_src} hot={sum_rm}")
    if not ok:
        log("row counts or obligation total differ from the source; leaving hot.duckdb.tmp in place")
        return 1
    os.replace(tmp, final)
    log(f"done in {time.time() - started:.0f}s: {final} ({os.path.getsize(final) / 1e9:.2f} GB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
