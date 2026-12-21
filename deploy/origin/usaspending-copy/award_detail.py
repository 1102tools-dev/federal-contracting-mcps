"""Award detail (GET /api/v2/awards/{generated id}/, get_award_detail) for contracts and IDVs: live's answer or Pass.

server.py sets `Pass` and `srv` (the server module) at import and calls answer(award_id, lenient). Every field is
built the way usaspending-api builds it (awards/v2/data_layer/orm.py construct_contract_response /
construct_idv_response, orm_mappers.FPDS_AWARD_FIELDS / FPDS_CONTRACT_FIELDS), from what the copy holds:

  award totals       sums of the award's transactions (etl/award_helpers.py: total_obligation,
                     base_exercised_options_val, base_and_all_options_value; IDVs too)
  latest / earliest  live's own order: action_date, modification_number, transaction key (DESC for the latest,
                     ASC for the earliest); the latest gives type, agencies, recipient, places, contract data, end
                     dates; the earliest gives date_signed, description and the start date
  officers           the latest transaction whose officer 1 name is set (award_helpers executive_comp)
  business categories  get_business_categories_fpds (broker/helpers/get_business_categories.py) on the latest
                     transaction's FPDS flags, named by business_categories_helper, in slug order
  recipient ids      obtain_recipient_uri (common/recipient_lookups.py) with the profile rules of
                     restock_recipient_profile.sql / recipient_lookup/*.sql
  agencies           the reference agency table (ref/agencies.json) by sub-tier code; has_agency_page and slugs
                     from the toptier agencies with a revealed DABS submission (File C snapshot's publish dates)
  PSC / NAICS        the reference filter trees (ref/psc.json, ref/naics.json), used only where their own counts
                     prove they hold every code of the group
  File C, subawards  filec.account_details and subawards.detail_fields (exact or pass)

Anything the copy cannot prove raises Pass with a specific reason. With lenient=True (USASPENDING_COPY_INEXACT
award_detail, side-by-side checks only) a part that cannot be proven is approximated or left null instead.
"""
from __future__ import annotations

import hashlib
import re
import uuid
from decimal import Decimal
from typing import Any

Pass = Exception  # replaced by server.Pass
srv: Any = None   # the server module, set by server.py

# get_business_categories_fpds's inputs (transaction_fpds names) -> the bulk file's columns
# (download/delta_downloads/transaction_contract_monthly.py aliases).
BIZ_FLAGS = {
    "corporate_entity_tax_exemp": "corporate_entity_tax_exempt",
    "corporate_entity_not_tax_e": "corporate_entity_not_tax_exempt",
    "partnership_or_limited_lia": "partnership_or_limited_liability_partnership",
    "sole_proprietorship": "sole_proprietorship",
    "manufacturer_of_goods": "manufacturer_of_goods",
    "subchapter_s_corporation": "subchapter_scorporation",
    "limited_liability_corporat": "limited_liability_corporation",
    "for_profit_organization": "for_profit_organization",
    "alaskan_native_owned_corpo": "alaskan_native_corporation_owned_firm",
    "american_indian_owned_busi": "american_indian_owned_business",
    "asian_pacific_american_own": "asian_pacific_american_owned_business",
    "black_american_owned_busin": "black_american_owned_business",
    "hispanic_american_owned_bu": "hispanic_american_owned_business",
    "native_american_owned_busi": "native_american_owned_business",
    "native_hawaiian_owned_busi": "native_hawaiian_organization_owned_firm",
    "subcontinent_asian_asian_i": "subcontinent_asian_asian_indian_american_owned_business",
    "tribally_owned_business": "tribally_owned_firm",
    "other_minority_owned_busin": "other_minority_owned_business",
    "minority_owned_business": "minority_owned_business",
    "women_owned_small_business": "women_owned_small_business",
    "economically_disadvantaged": "economically_disadvantaged_women_owned_small_business",
    "joint_venture_women_owned": "joint_venture_women_owned_small_business",
    "joint_venture_economically": "joint_venture_economic_disadvantaged_women_owned_small_bus",
    "woman_owned_business": "woman_owned_business",
    "service_disabled_veteran_o": "service_disabled_veteran_owned_business",
    "veteran_owned_business": "veteran_owned_business",
    "c8a_program_participant": "c8a_program_participant",
    "the_ability_one_program": "the_ability_one_program",
    "dot_certified_disadvantage": "dot_certified_disadvantage",
    "emerging_small_business": "emerging_small_business",
    "federally_funded_research": "federally_funded_research_and_development_corp",
    "historically_underutilized": "historically_underutilized_business_zone_hubzone_firm",
    "labor_surplus_area_firm": "labor_surplus_area_firm",
    "sba_certified_8_a_joint_ve": "sba_certified_8a_joint_venture",
    "self_certified_small_disad": "self_certified_small_disadvantaged_business",
    "small_agricultural_coopera": "small_agricultural_cooperative",
    "small_disadvantaged_busine": "small_disadvantaged_business",
    "community_developed_corpor": "community_developed_corporation_owned_firm",
    "foreign_owned_and_located": "foreign_owned",
    "foreign_government": "foreign_government",
    "international_organization": "international_organization",
    "domestic_shelter": "domestic_shelter",
    "hospital_flag": "hospital_flag",
    "veterinary_hospital": "veterinary_hospital",
    "foundation": "foundation",
    "community_development_corp": "community_development_corporation",
    "nonprofit_organization": "nonprofit_organization",
    "educational_institution": "educational_institution",
    "other_not_for_profit_organ": "other_not_for_profit_organization",
    "state_controlled_instituti": "state_controlled_institution_of_higher_learning",
    "c1862_land_grant_college": "1862_land_grant_college",
    "c1890_land_grant_college": "1890_land_grant_college",
    "c1994_land_grant_college": "1994_land_grant_college",
    "private_university_or_coll": "private_university_or_college",
    "minority_institution": "minority_institution",
    "historically_black_college": "historically_black_college",
    "tribal_college": "tribal_college",
    "alaskan_native_servicing_i": "alaskan_native_servicing_institution",
    "native_hawaiian_servicing": "native_hawaiian_servicing_institution",
    "hispanic_servicing_institu": "hispanic_servicing_institution",
    "school_of_forestry": "school_of_forestry",
    "veterinary_college": "veterinary_college",
    "us_federal_government": "us_federal_government",
    "federal_agency": "federal_agency",
    "us_government_entity": "us_government_entity",
    "interstate_entity": "interstate_entity",
    "us_state_government": "us_state_government",
    "council_of_governments": "council_of_governments",
    "city_local_government": "city_local_government",
    "county_local_government": "county_local_government",
    "inter_municipal_local_gove": "inter_municipal_local_government",
    "municipality_local_governm": "municipality_local_government",
    "township_local_government": "township_local_government",
    "us_local_government": "us_local_government",
    "local_government_owned": "local_government_owned",
    "school_district_local_gove": "school_district_local_government",
    "us_tribal_government": "us_tribal_government",
    "indian_tribe_federally_rec": "indian_tribe_federally_recognized",
    "housing_authorities_public": "housing_authorities_public_tribal",
    "airport_authority": "airport_authority",
    "port_authority": "port_authority",
    "transit_authority": "transit_authority",
    "planning_commission": "planning_commission",
}
BIZ_TEXT = {"contracting_officers_deter": "contracting_officers_determination_of_business_size_code",
            "domestic_or_foreign_entity": "domestic_or_foreign_entity_code"}

# common/helpers/business_categories_helper.py BUSINESS_CATEGORIES_LOOKUP_DICT (the slugs FPDS can produce)
BIZ_NAMES = {
    "category_business": "Category Business", "small_business": "Small Business",
    "other_than_small_business": "Not Designated a Small Business",
    "corporate_entity_tax_exempt": "Corporate Entity Tax Exempt",
    "corporate_entity_not_tax_exempt": "Corporate Entity Not Tax Exempt",
    "partnership_or_limited_liability_partnership": "Partnership or Limited Liability Partnership",
    "sole_proprietorship": "Sole Proprietorship", "manufacturer_of_goods": "Manufacturer of Goods",
    "subchapter_s_corporation": "Subchapter S Corporation",
    "limited_liability_corporation": "Limited Liability Corporation",
    "minority_owned_business": "Minority Owned Business",
    "alaskan_native_corporation_owned_firm": "Alaskan Native Corporation Owned Firm",
    "american_indian_owned_business": "American Indian Owned Business",
    "asian_pacific_american_owned_business": "Asian Pacific American Owned Business",
    "black_american_owned_business": "Black American Owned Business",
    "hispanic_american_owned_business": "Hispanic American Owned Business",
    "native_american_owned_business": "Native American Owned Business",
    "native_hawaiian_organization_owned_firm": "Native Hawaiian Organization Owned Firm",
    "subcontinent_asian_indian_american_owned_business": "Indian (Subcontinent) American Owned Business",
    "tribally_owned_firm": "Tribally Owned Firm", "other_minority_owned_business": "Other Minority Owned Business",
    "woman_owned_business": "Woman Owned Business", "women_owned_small_business": "Women Owned Small Business",
    "economically_disadvantaged_women_owned_small_business": "Economically Disadvantaged Women Owned Small Business",
    "joint_venture_women_owned_small_business": "Joint Venture Women Owned Small Business",
    "joint_venture_economically_disadvantaged_women_owned_small_business":
        "Joint Venture Economically Disadvantaged Women Owned Small Business",
    "veteran_owned_business": "Veteran Owned Business",
    "service_disabled_veteran_owned_business": "Service Disabled Veteran Owned Business",
    "special_designations": "Special Designations", "8a_program_participant": "8(a) Program Participant",
    "ability_one_program": "AbilityOne Program Participant",
    "dot_certified_disadvantaged_business_enterprise": "DoT Certified Disadvantaged Business Enterprise",
    "emerging_small_business": "Emerging Small Business",
    "federally_funded_research_and_development_corp": "Federally Funded Research and Development Corp",
    "historically_underutilized_business_firm": "HUBZone Firm", "labor_surplus_area_firm": "Labor Surplus Area Firm",
    "sba_certified_8a_joint_venture": "SBA Certified 8 a Joint Venture",
    "self_certified_small_disadvanted_business": "Self-Certified Small Disadvantaged Business",
    "small_agricultural_cooperative": "Small Agricultural Cooperative",
    "small_disadvantaged_business": "Small Disadvantaged Business",
    "community_developed_corporation_owned_firm": "Community Developed Corporation Owned Firm",
    "us_owned_business": "U.S.-Owned Business",
    "foreign_owned_and_us_located_business": "Foreign-Owned and U.S.-Incorporated Business",
    "foreign_owned": "Foreign Owned", "foreign_government": "Foreign Government",
    "international_organization": "International Organization", "domestic_shelter": "Domestic Shelter",
    "hospital": "Hospital", "veterinary_hospital": "Veterinary Hospital", "nonprofit": "Nonprofit Organization",
    "foundation": "Foundation", "community_development_corporations": "Community Development Corporation",
    "higher_education": "Higher Education", "public_institution_of_higher_education": "Higher Education (Public)",
    "private_institution_of_higher_education": "Higher Education (Private)",
    "minority_serving_institution_of_higher_education": "Higher Education (Minority Serving)",
    "educational_institution": "Educational Institution", "school_of_forestry": "School of Forestry",
    "veterinary_college": "Veterinary College", "government": "Government",
    "national_government": "U.S. National Government",
    "regional_and_state_government": "U.S. Regional/State Government",
    "interstate_entity": "U.S. Interstate Government Entity", "local_government": "U.S. Local Government",
    "indian_native_american_tribal_government": "Native American Tribal Government",
    "authorities_and_commissions": "U.S. Government Authorities", "council_of_governments": "Council of Governments",
}

OFFICER_COLS = tuple(f"highly_compensated_officer_{i}_{k}" for i in range(1, 6) for k in ("name", "amount"))

# Every awards column the answer reads from the latest transaction's row (build_hot.py DISPLAY_* must hold them all
# for the fast path; tests check it).
COLS = tuple(dict.fromkeys((
    "contract_transaction_unique_key", "action_date", "modification_number",
    "award_id_piid", "award_or_idv_flag", "award_type",
    "award_type_code", "awarding_agency_name", "awarding_office_name", "awarding_sub_agency_code",
    "awarding_sub_agency_name", "clinger_cohen_act_planning", "clinger_cohen_act_planning_code",
    "commercial_item_acquisition_procedures", "commercial_item_acquisition_procedures_code",
    "consolidated_contract", "consolidated_contract_code", "construction_wage_rate_requirements",
    "construction_wage_rate_requirements_code", "contracting_officers_determination_of_business_size",
    "contracting_officers_determination_of_business_size_code",
    "cost_or_pricing_data", "cost_or_pricing_data_code", "current_total_value_of_award",
    "disaster_emergency_fund_codes_for_overall_award", "dod_acquisition_program_code",
    "dod_acquisition_program_description", "dod_claimant_program_code", "dod_claimant_program_description",
    "domestic_or_foreign_entity", "domestic_or_foreign_entity_code", "evaluated_preference",
    "evaluated_preference_code", "extent_competed", "extent_competed_code", "fair_opportunity_limited_sources",
    "fair_opportunity_limited_sources_code", "fed_biz_opps", "fed_biz_opps_code",
    "foreign_funding", "foreign_funding_description", "funding_agency_name", "funding_office_name",
    "funding_sub_agency_code", "funding_sub_agency_name", "idv_type", "idv_type_code",
    "information_technology_commercial_item_category", "information_technology_commercial_item_category_code",
    "interagency_contracting_authority", "interagency_contracting_authority_code", "labor_standards",
    "labor_standards_code", "last_modified_date", "major_program", "materials_supplies_articles_equipment",
    "materials_supplies_articles_equipment_code", "multi_year_contract", "multi_year_contract_code",
    "multiple_or_single_award_idv", "naics_code", "naics_description", "national_interest_action",
    "national_interest_action_code", "number_of_offers_received",
    "ordering_period_end_date", "other_than_full_and_open_competition",
    "other_than_full_and_open_competition_code", "parent_award_agency_id", "parent_award_agency_name",
    "parent_award_id_piid", "parent_award_single_or_multiple", "parent_award_type",
    "period_of_performance_current_end_date", "period_of_performance_potential_end_date",
    "potential_total_value_of_award", "price_evaluation_adjustment_preference_percent_difference",
    "primary_place_of_performance_city_name", "primary_place_of_performance_country_code",
    "primary_place_of_performance_country_name", "primary_place_of_performance_county_name",
    "primary_place_of_performance_state_code", "primary_place_of_performance_state_name",
    "primary_place_of_performance_zip_4", "prime_award_base_transaction_description",
    "prime_award_transaction_place_of_performance_cd_current",
    "prime_award_transaction_place_of_performance_county_fips_code",
    "prime_award_transaction_place_of_performance_state_fips_code",
    "prime_award_transaction_recipient_cd_current", "prime_award_transaction_recipient_county_fips_code",
    "prime_award_transaction_recipient_state_fips_code",
    "product_or_service_code", "product_or_service_code_description", "program_acronym",
    "purchase_card_as_payment_method", "purchase_card_as_payment_method_code", "recipient_address_line_1",
    "recipient_address_line_2", "recipient_city_name", "recipient_country_code", "recipient_country_name",
    "recipient_county_name", "recipient_duns", "recipient_name", "recipient_name_raw", "recipient_parent_duns",
    "recipient_parent_name", "recipient_parent_name_raw", "recipient_parent_uei", "recipient_state_code",
    "recipient_state_name", "recipient_uei", "recipient_zip_4_code", "sea_transportation", "sea_transportation_code",
    "simplified_procedures_for_certain_commercial_items",
    "simplified_procedures_for_certain_commercial_items_code",
    "small_business_competitiveness_demonstration_program", "solicitation_identifier",
    "solicitation_procedures", "solicitation_procedures_code", "subcontracting_plan",
    "subcontracting_plan_code", "total_dollars_obligated", "total_outlayed_amount_for_overall_award",
    "type_of_contract_pricing", "type_of_contract_pricing_code", "type_of_idc", "type_of_idc_code",
    "type_of_set_aside", "type_of_set_aside_code", "transaction_description",
    *BIZ_FLAGS.values(), *BIZ_TEXT.values(), *OFFICER_COLS,
)))
PARENT_COLS = ("contract_transaction_unique_key", "action_date", "modification_number", "award_or_idv_flag",
               "award_id_piid", "awarding_sub_agency_code", "idv_type", "multiple_or_single_award_idv", "type_of_idc")
COPY_START = "2007-10-01"  # the copy's first action date; live's recipient profiles count transactions from here
MAX_TX = 20_000  # an award with more transactions passes (each is ordered here)
ZIP_RE = re.compile(r"^\d{5}(-?\d{4})?$")
_REF: dict[str, Any] = {}


# ---------------------------------------------------------------------------
# Business categories
# ---------------------------------------------------------------------------

def business_categories(row: dict[str, Any]) -> list[str]:
    """get_business_categories_fpds on the row's flags ('t' is True; the bulk files print every flag as t/f), then
    get_business_category_display_names over the sorted slugs."""
    return [BIZ_NAMES[slug] for slug in business_category_slugs(row) if slug in BIZ_NAMES]


def business_category_slugs(row: dict[str, Any]) -> list[str]:
    """get_business_categories_fpds on the row's flags (bulk column names, BIZ_FLAGS values): the sorted slugs, as
    USAspending stores them (transaction business_categories; the recipient profile's business_types)."""
    def on(name: str) -> bool:
        return str(row.get(BIZ_FLAGS[name]) or "").strip().lower() in ("t", "true")

    cod = row.get(BIZ_TEXT["contracting_officers_deter"])
    dfe = row.get(BIZ_TEXT["domestic_or_foreign_entity"])
    s: set[str] = set()
    if cod == "S" or any(on(n) for n in ("women_owned_small_business", "economically_disadvantaged",
                                          "joint_venture_women_owned", "emerging_small_business",
                                          "self_certified_small_disad", "small_agricultural_coopera",
                                          "small_disadvantaged_busine")):
        s.add("small_business")
    if cod == "O":
        s.add("other_than_small_business")
    for flag, slug in (("corporate_entity_tax_exemp", "corporate_entity_tax_exempt"),
                       ("corporate_entity_not_tax_e", "corporate_entity_not_tax_exempt"),
                       ("partnership_or_limited_lia", "partnership_or_limited_liability_partnership"),
                       ("sole_proprietorship", "sole_proprietorship"),
                       ("manufacturer_of_goods", "manufacturer_of_goods"),
                       ("subchapter_s_corporation", "subchapter_s_corporation"),
                       ("limited_liability_corporat", "limited_liability_corporation")):
        if on(flag):
            s.add(slug)
    if on("for_profit_organization") or s & {"small_business", "other_than_small_business",
                                              "corporate_entity_tax_exempt", "corporate_entity_not_tax_exempt",
                                              "partnership_or_limited_liability_partnership", "sole_proprietorship",
                                              "manufacturer_of_goods", "subchapter_s_corporation",
                                              "limited_liability_corporation"}:
        s.add("category_business")
    minority = {"alaskan_native_owned_corpo": "alaskan_native_corporation_owned_firm",
                "american_indian_owned_busi": "american_indian_owned_business",
                "asian_pacific_american_own": "asian_pacific_american_owned_business",
                "black_american_owned_busin": "black_american_owned_business",
                "hispanic_american_owned_bu": "hispanic_american_owned_business",
                "native_american_owned_busi": "native_american_owned_business",
                "native_hawaiian_owned_busi": "native_hawaiian_organization_owned_firm",
                "subcontinent_asian_asian_i": "subcontinent_asian_indian_american_owned_business",
                "tribally_owned_business": "tribally_owned_firm",
                "other_minority_owned_busin": "other_minority_owned_business"}
    s |= {slug for flag, slug in minority.items() if on(flag)}
    if on("minority_owned_business") or s & set(minority.values()):
        s.add("minority_owned_business")
    women = {"women_owned_small_business": "women_owned_small_business",
             "economically_disadvantaged": "economically_disadvantaged_women_owned_small_business",
             "joint_venture_women_owned": "joint_venture_women_owned_small_business",
             "joint_venture_economically": "joint_venture_economically_disadvantaged_women_owned_small_business"}
    s |= {slug for flag, slug in women.items() if on(flag)}
    if on("woman_owned_business") or s & set(women.values()):
        s.add("woman_owned_business")
    if on("service_disabled_veteran_o"):
        s.add("service_disabled_veteran_owned_business")
    if on("veteran_owned_business") or "service_disabled_veteran_owned_business" in s:
        s.add("veteran_owned_business")
    special = {"c8a_program_participant": "8a_program_participant", "the_ability_one_program": "ability_one_program",
               "dot_certified_disadvantage": "dot_certified_disadvantaged_business_enterprise",
               "emerging_small_business": "emerging_small_business",
               "federally_funded_research": "federally_funded_research_and_development_corp",
               "historically_underutilized": "historically_underutilized_business_firm",
               "labor_surplus_area_firm": "labor_surplus_area_firm",
               "sba_certified_8_a_joint_ve": "sba_certified_8a_joint_venture",
               "self_certified_small_disad": "self_certified_small_disadvanted_business",
               "small_agricultural_coopera": "small_agricultural_cooperative",
               "small_disadvantaged_busine": "small_disadvantaged_business",
               "community_developed_corpor": "community_developed_corporation_owned_firm"}
    s |= {slug for flag, slug in special.items() if on(flag)}
    if dfe == "A":
        s.add("us_owned_business")
    if dfe == "C":
        s.add("foreign_owned_and_us_located_business")
    if dfe == "D" or on("foreign_owned_and_located"):
        s.add("foreign_owned")
    for flag, slug in (("foreign_government", "foreign_government"),
                       ("international_organization", "international_organization"),
                       ("domestic_shelter", "domestic_shelter"), ("hospital_flag", "hospital"),
                       ("veterinary_hospital", "veterinary_hospital")):
        if on(flag):
            s.add(slug)
    if s & {*special.values(), "us_owned_business", "foreign_owned_and_us_located_business", "foreign_owned",
            "foreign_government", "international_organization", "domestic_shelter", "hospital",
            "veterinary_hospital"}:
        s.add("special_designations")
    if on("foundation"):
        s.add("foundation")
    if on("community_development_corp"):
        s.add("community_development_corporations")
    if on("nonprofit_organization") or on("other_not_for_profit_organ") or s & {
            "foundation", "community_development_corporations"}:
        s.add("nonprofit")
    if on("educational_institution"):
        s.add("educational_institution")
    if any(on(n) for n in ("state_controlled_instituti", "c1862_land_grant_college", "c1890_land_grant_college",
                           "c1994_land_grant_college")):
        s.add("public_institution_of_higher_education")
    if on("private_university_or_coll"):
        s.add("private_institution_of_higher_education")
    if any(on(n) for n in ("minority_institution", "historically_black_college", "tribal_college",
                           "alaskan_native_servicing_i", "native_hawaiian_servicing", "hispanic_servicing_institu")):
        s.add("minority_serving_institution_of_higher_education")
    if on("school_of_forestry"):
        s.add("school_of_forestry")
    if on("veterinary_college"):
        s.add("veterinary_college")
    if s & {"educational_institution", "public_institution_of_higher_education",
            "private_institution_of_higher_education", "school_of_forestry",
            "minority_serving_institution_of_higher_education", "veterinary_college"}:
        s.add("higher_education")
    if on("us_federal_government") or on("federal_agency") or on("us_government_entity"):
        s.add("national_government")
    if on("interstate_entity"):
        s.add("interstate_entity")
    if on("us_state_government"):
        s.add("regional_and_state_government")
    if on("council_of_governments"):
        s.add("council_of_governments")
    if any(on(n) for n in ("city_local_government", "county_local_government", "inter_municipal_local_gove",
                           "municipality_local_governm", "township_local_government", "us_local_government",
                           "local_government_owned", "school_district_local_gove")):
        s.add("local_government")
    if on("us_tribal_government") or on("indian_tribe_federally_rec"):
        s.add("indian_native_american_tribal_government")
    if any(on(n) for n in ("housing_authorities_public", "airport_authority", "port_authority", "transit_authority",
                           "planning_commission")):
        s.add("authorities_and_commissions")
    if s & {"national_government", "regional_and_state_government", "local_government",
            "indian_native_american_tribal_government", "authorities_and_commissions", "interstate_entity",
            "council_of_governments"}:
        s.add("government")
    return sorted(s)


# ---------------------------------------------------------------------------
# Live's transaction order
# ---------------------------------------------------------------------------

def _safe(a: str, b: str) -> bool:
    return srv.fc.collation_safe(a, b)


def pick(rows: list[dict[str, Any]], latest: bool) -> dict[str, Any]:
    """The award's latest (or earliest) transaction in live's order: action_date, modification_number, transaction
    key (all DESC, or all ASC; Postgres text order). Pass when a tie could fall either way under the database's
    collation, or a modification number is missing among same-day transactions (NULLS sort apart)."""
    if not rows:
        raise Pass("award_not_in_copy")
    if any(r["action_date"] is None for r in rows):
        raise Pass("tx_order_unproven")
    day = (max if latest else min)(r["action_date"] for r in rows)
    cands = [r for r in rows if r["action_date"] == day]
    if len(cands) == 1:
        return cands[0]
    if any(r["modification_number"] is None or r["contract_transaction_unique_key"] is None for r in cands):
        raise Pass("tx_order_unproven")
    cands.sort(key=lambda r: (r["modification_number"], r["contract_transaction_unique_key"]), reverse=latest)
    top, nxt = cands[0], cands[1]
    for r in cands[1:]:
        a, b = top["modification_number"], r["modification_number"]
        if a != b and not _safe(a, b):
            raise Pass("tx_order_unproven")
    if top["modification_number"] == nxt["modification_number"]:
        for r in cands[1:]:
            if r["modification_number"] != top["modification_number"]:
                break
            if not _safe(top["contract_transaction_unique_key"], r["contract_transaction_unique_key"]):
                raise Pass("tx_order_unproven")
    return top


def _tx_list(db: Any, key: str) -> list[dict[str, Any]]:
    """Every transaction of the award: key, date, modification and the three amounts (hot copy when attached)."""
    src = "hot.tx_by_award" if srv._hot("tx_by_award") else "tx"
    got = db.execute("SELECT contract_transaction_unique_key, action_date, modification_number, "
                     "federal_action_obligation, base_and_exercised_options_value, base_and_all_options_value "
                     f"FROM {src} WHERE contract_award_unique_key = ? LIMIT {MAX_TX + 1}", [key]).fetchall()
    if len(got) > MAX_TX:
        raise Pass("award_too_many_transactions")
    names = ("contract_transaction_unique_key", "action_date", "modification_number", "obligation", "exercised",
             "all_options")
    return [dict(zip(names, r)) for r in got]


def _award_row(db: Any, key: str, cols: tuple[str, ...]) -> dict[str, Any] | None:
    """The copy's awards row (its latest transaction by the copy's own order), from the hot copy when it holds
    every column."""
    sel = ", ".join(f'"{c}"' for c in cols)
    if srv._display(db, cols):
        got, names = srv._display_by_rowid(db, sel, srv._rowids_by_key(db, [key]))
        if not got:
            return None
        return dict(zip(names[1:], got[0][1:]))
    row = db.execute(f"SELECT {sel} FROM awards WHERE contract_award_unique_key = ?", [key]).fetchone()
    return dict(zip(cols, row)) if row else None


def _tx_row(db: Any, key: str, pick_: dict[str, Any], cols: tuple[str, ...]) -> dict[str, Any]:
    """One transaction's columns, by action date (tx is ordered by it) and transaction key."""
    sel = ", ".join(f'"{c}"' for c in cols)
    row = db.execute(f"SELECT {sel} FROM tx WHERE action_date = ? AND contract_transaction_unique_key = ? "
                     "AND contract_award_unique_key = ?",
                     [pick_["action_date"], pick_["contract_transaction_unique_key"], key]).fetchall()
    if len(row) != 1:
        raise Pass("tx_row_unknown")
    return dict(zip(cols, row[0]))


def latest_row(db: Any, key: str, cols: tuple[str, ...]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """(the award's latest transaction in live's order with these columns, every transaction) or (None, []) when
    the copy does not hold the award."""
    txs = _tx_list(db, key)
    if not txs:
        return None, []
    want = pick(txs, latest=True)
    row = _award_row(db, key, cols)
    if row is None or row.get("contract_transaction_unique_key") != want["contract_transaction_unique_key"]:
        row = _tx_row(db, key, want, cols)
    return row, txs


def _officers(db: Any, key: str, latest: dict[str, Any], txs: list[dict[str, Any]]) -> dict[str, Any]:
    """The latest transaction (live's order) whose officer 1 name is set; nulls without one."""
    if latest.get("highly_compensated_officer_1_name") is not None:
        return latest
    days = sorted({t["action_date"] for t in txs})
    got = db.execute("SELECT contract_transaction_unique_key, action_date, modification_number, "
                     + ", ".join(OFFICER_COLS) + " FROM tx WHERE action_date IN (" + ",".join("?" * len(days))
                     + ") AND contract_award_unique_key = ? AND highly_compensated_officer_1_name IS NOT NULL",
                     [*days, key]).fetchall()
    rows = [dict(zip(("contract_transaction_unique_key", "action_date", "modification_number", *OFFICER_COLS), r))
            for r in got]
    return pick(rows, latest=True) if rows else {}


# ---------------------------------------------------------------------------
# Reference lookups
# ---------------------------------------------------------------------------

def _agency_table() -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """(proven sub-tier code -> reference row, toptier code -> the toptier row's agency id) from agencies.json."""
    names = srv._subagency_names()
    if names is None:
        raise Pass("no_subagency_reference")
    tops = {}
    for r in srv.SNAP.ref.get("agencies") or ():
        if r.get("toptier_flag") is True and isinstance(r.get("id"), int) and r.get("toptier_code"):
            tops.setdefault(r["toptier_code"], []).append(r["id"])
    return names, {k: v[0] for k, v in tops.items() if len(v) == 1}


def _has_page(top_code: str | None, top_name: str | None, lenient: bool = False) -> bool:
    """agency_has_file_c_submission: the toptier agency has a submission in a revealed DABS window (live's
    vw_published_dabs_toptier_agency, which is the agency list of /reporting/agencies/publish_dates/)."""
    try:
        codes, names = srv.fc.published_toptiers()
    except Pass:
        if not lenient:
            raise
        return bool(srv.SNAP.toptier.get(top_name or ""))
    return (bool(top_code) and top_code in codes) or srv.fc.build_filec.norm(top_name) in names


def agency(code: str | None, office: str | None, lenient: bool = False) -> dict[str, Any] | None:
    """fetch_agency_details for the Agency row of this sub-tier code, plus office_agency_name."""
    if not code:
        return None
    names, _tops = _agency_table()
    ref = names.get(code)
    if ref is None:
        raise Pass("agency_unknown_code")
    page = _has_page(ref["_top"], ref["agency_name"], lenient)
    return {"id": ref["id"], "has_agency_page": page,
            "toptier_agency": {"name": ref["agency_name"], "code": ref["_top"], "abbreviation": ref["agency_abbreviation"],
                               "slug": srv._slugify(ref["agency_name"]) if page else None},
            "subtier_agency": {"name": ref["name"], "code": code, "abbreviation": ref["code"]},
            "office_agency_name": office}


def _tree(name: str) -> dict[str, Any]:
    """{code: row} of a reference tree plus which groups its own counts prove complete."""
    rows = srv.SNAP.ref.get(name) or []
    if _REF.get(name, {}).get("src") is rows:
        return _REF[name]
    by = {}
    for r in rows:
        c = r.get("code")
        if isinstance(c, str):
            by.setdefault(c, []).append(r)
    codes = {c: v[0] for c, v in by.items() if len(v) == 1}
    complete: set[str] = set()
    if name == "psc":
        # Each PSC group's count is the number of distinct 4-character prefixes of its codes (psc_filter_tree
        # get_count): equal to the codes listed under it only when the tree lists every one.
        for group in ("Service", "Product"):
            g = codes.get(group)
            members = {c[:4] for c, r in codes.items() if (r.get("ancestors") or [None])[0] == group}
            if g is not None and isinstance(g.get("count"), int) and g["count"] == len(members) and members:
                complete.add(group)
    else:
        # A 2-digit NAICS row's count is its number of 6-digit codes (references/naics.py).
        for c, r in codes.items():
            if len(c) == 2 and isinstance(r.get("count"), int):
                if r["count"] == sum(1 for x in codes if len(x) == 6 and x.startswith(c)):
                    complete.add(c)
    _REF[name] = {"src": rows, "codes": codes, "complete": complete}
    return _REF[name]


def _node(row: dict[str, Any] | None) -> dict[str, Any]:
    return {"code": row["code"], "description": row.get("description")} if row else {}


def psc_hierarchy(psc: str) -> dict[str, Any]:
    """fetch_psc_hierarchy: toptier (services only), midtier, base; subtier only for R&D codes."""
    if not re.fullmatch(r"[0-9A-Z]{1,4}", psc):
        raise Pass("psc_form")
    if psc[0] == "A":
        # R&D: the 1- and 3-character rows (A, AJ1) are not in the filter tree (it shows AJ10's text as AJ1). They
        # come from psc.json "table" (ref_snapshot.py finds them through the PSC autocomplete), used only when its
        # rows match the group's count (every row starting with A is then known, so a missing one is proven absent).
        t = (srv.SNAP.ref_meta.get("psc") or {}).get("table")
        g = ((t.get("groups") if isinstance(t, dict) else None) or {}).get("Research and Development") or {}
        if not isinstance(t, dict) or t.get("consistent") is not True or g.get("complete") is not True:
            raise Pass("psc_research_parents")
        known = {r.get("product_or_service_code"): r.get("psc_description") for r in t.get("rows") or ()}

        def rd(c: str) -> dict[str, Any]:
            return {"code": c, "description": known[c]} if c in known else {}
        return {"toptier_code": rd(psc[0]), "midtier_code": rd(psc[:2]), "subtier_code": rd(psc[:3]),
                "base_code": rd(psc)}
    t = _tree("psc")
    group = "Product" if psc[0].isdigit() else "Service"
    if group not in t["complete"]:
        raise Pass("psc_reference_incomplete")
    codes = t["codes"]
    return {"toptier_code": _node(codes.get(psc[0])) if psc[0].isalpha() else {},
            "midtier_code": _node(codes.get(psc[:2])), "subtier_code": {}, "base_code": _node(codes.get(psc))}


def naics_hierarchy(naics: str) -> dict[str, Any]:
    if not re.fullmatch(r"\d{6}", naics):
        raise Pass("naics_form")  # the tree lists 2-, 4- and 6-digit codes only
    t = _tree("naics")
    codes = t["codes"]
    if naics[:2] not in t["complete"] or (naics in codes and naics[:4] not in codes):
        raise Pass("naics_reference_incomplete")  # the sector's count covers 6-digit codes, not their 4-digit parents
    return {"toptier_code": _node(codes.get(naics[:2])), "midtier_code": _node(codes.get(naics[:4])),
            "base_code": _node(codes.get(naics))}


# ---------------------------------------------------------------------------
# Recipient and places
# ---------------------------------------------------------------------------

def _md5_uuid(prefix: str, value: str) -> str:
    return str(uuid.UUID(hashlib.md5(f"{prefix}-{value}".upper().encode()).hexdigest()))


def recipient_hash(name: str | None, uei: str | None, parent_uei: str | None, duns: str | None) -> str | None:
    """obtain_recipient_uri for the transaction's recipient (level R, or C with a parent UEI). The profile exists:
    this transaction (on or after 2007-10-01) puts the hash and level in restock_recipient_profile's transaction
    view, and recipient_lookup holds the hash (a UEI or DUNS with a name, or name-only, from the transaction)."""
    if name is None and uei is None and duns is None:
        return None
    level = "C" if parent_uei is not None else "R"
    if uei is not None:
        if name is None:
            raise Pass("recipient_lookup_unproven")  # no name: only SAM could have put it in recipient_lookup
        return f"{_md5_uuid('uei', uei)}-{level}"
    if duns is not None:
        raise Pass("recipient_duns_only")  # RecipientLookup by DUNS may hold a UEI-based hash
    if not name.isascii():
        raise Pass("recipient_name_not_ascii")  # Postgres UPPER vs Python upper
    return f"{_md5_uuid('name', name)}-{level}"


def parent_hash(parent_name: str | None, parent_uei: str | None, parent_duns: str | None) -> str | None:
    """obtain_recipient_uri(..., is_parent_recipient=True): level P, which exists when recipient_lookup holds the
    parent UEI (this transaction adds it when it names the parent) and some transaction names it as parent."""
    if parent_uei is None and parent_duns is None:
        return None
    if parent_uei is None:
        raise Pass("parent_recipient_duns_only")
    if parent_name is None:
        raise Pass("parent_recipient_lookup_unproven")
    return f"{_md5_uuid('uei', parent_uei)}-P"


def _county(fips: str | None, state_fips: str | None, county_name: str | None, what: str) -> str | None:
    """The raw county code: the bulk files carry state FIPS + county code (null when either is)."""
    if fips is None:
        if county_name is not None:
            raise Pass(f"{what}_county_unproven")
        return None
    if not state_fips or not fips.startswith(state_fips) or len(fips) - len(state_fips) != 3:
        raise Pass(f"{what}_county_unproven")
    return fips[len(state_fips):]


def _cd(cd: str | None, state: str | None, country: str | None, what: str) -> str | None:
    """The current congressional district: the bulk files print it as STATE-CD, and only with a state code."""
    if cd is not None:
        if not state or not cd.startswith(state + "-"):
            raise Pass(f"{what}_cd_form")
        return cd[len(state) + 1:]
    if not state and country == "USA":
        raise Pass(f"{what}_cd_unproven")
    return None


def _zip(raw: str | None, country: str | None, what: str) -> tuple[str | None, str | None]:
    """(zip5, last 4) as the broker splits a US ZIP (load_sam_contract / pull_fpds_data): a valid US ZIP only."""
    if raw is None:
        return None, None
    if country != "USA" or not ZIP_RE.match(raw):
        raise Pass(f"{what}_zip_form")
    return raw[:5], (raw[-4:] if len(raw) > 5 else None)


def recipient_location(a: dict[str, Any]) -> dict[str, Any]:
    cc = a["recipient_country_code"]
    zip5, last4 = _zip(a["recipient_zip_4_code"], cc, "recipient")
    return {"location_country_code": cc, "country_name": a["recipient_country_name"],
            "state_code": a["recipient_state_code"], "state_name": a["recipient_state_name"],
            "city_name": a["recipient_city_name"],
            "county_code": _county(a["prime_award_transaction_recipient_county_fips_code"],
                                   a["prime_award_transaction_recipient_state_fips_code"], a["recipient_county_name"],
                                   "recipient"),
            "county_name": a["recipient_county_name"], "address_line1": a["recipient_address_line_1"],
            "address_line2": a["recipient_address_line_2"], "address_line3": None,
            "congressional_code": _cd(a["prime_award_transaction_recipient_cd_current"], a["recipient_state_code"], cc,
                                      "recipient"),
            # legal_entity_zip_last4 or legal_entity_zip4: a 5-digit ZIP shows itself
            "zip4": last4 or a["recipient_zip_4_code"], "zip5": zip5,
            "foreign_postal_code": None, "foreign_province": None}


def place_of_performance(a: dict[str, Any]) -> dict[str, Any]:
    cc = a["primary_place_of_performance_country_code"]
    st, stn = a["primary_place_of_performance_state_code"], a["primary_place_of_performance_state_name"]
    if (st is None) != (stn is None):
        raise Pass("pop_state_derived")  # live fills one from the other with its own table
    zip5, last4 = _zip(a["primary_place_of_performance_zip_4"], cc, "pop")
    return {"location_country_code": cc, "country_name": a["primary_place_of_performance_country_name"],
            "county_code": _county(a["prime_award_transaction_place_of_performance_county_fips_code"],
                                   a["prime_award_transaction_place_of_performance_state_fips_code"],
                                   a["primary_place_of_performance_county_name"], "pop"),
            "county_name": a["primary_place_of_performance_county_name"],
            "city_name": a["primary_place_of_performance_city_name"], "state_code": st, "state_name": stn,
            "congressional_code": _cd(a["prime_award_transaction_place_of_performance_cd_current"], st, cc, "pop"),
            "zip4": last4, "zip5": zip5, "address_line1": None, "address_line2": None, "address_line3": None,
            "foreign_province": None, "foreign_postal_code": None}


# ---------------------------------------------------------------------------
# The answer
# ---------------------------------------------------------------------------

def award_type(a: dict[str, Any]) -> tuple[str | None, str | None, str | None]:
    """(type, type_description, category) as load_transactions_in_delta derives transaction_normalized's."""
    flag = a["award_or_idv_flag"]
    if flag == "AWARD":
        typ = a["award_type_code"]
        return typ, a["award_type"], "contract" if typ in ("A", "B", "C", "D") else None
    if flag != "IDV":
        return None, None, None
    idv, idc, idc_desc = a["idv_type_code"], a["type_of_idc_code"], a["type_of_idc"]
    by_desc = {"INDEFINITE DELIVERY / REQUIREMENTS": "IDV_B_A", "INDEFINITE DELIVERY / INDEFINITE QUANTITY": "IDV_B_B",
               "INDEFINITE DELIVERY / DEFINITE QUANTITY": "IDV_B_C"}
    if idv == "B" and idc is not None:
        typ = "IDV_B_" + idc
    elif idv == "B" and idc_desc in by_desc:
        typ = by_desc[idc_desc]
    else:
        typ = None if idv is None else "IDV_" + idv
    if idv == "B" and idc_desc is not None and idc_desc.upper() != "NAN":
        desc = idc_desc
    elif idv == "B":
        desc = "INDEFINITE DELIVERY CONTRACT"
    else:
        desc = a["idv_type"]
    idv_types = ("IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C", "IDV_C", "IDV_D", "IDV_E")
    return typ, desc, "idv" if typ in idv_types else None


def _sum(vals: list[Any]) -> float | None:
    vals = [v for v in vals if v is not None]
    return float(sum(vals, Decimal(0))) if vals else None  # SQL SUM: null when every value is


def _money(v: Any) -> float | None:
    return None if v is None else float(v)


def _day(v: Any) -> str | None:
    return None if v is None else str(v)[:10]


def ltcd(g: Any) -> dict[str, Any]:
    """latest_transaction_contract_data: FPDS_CONTRACT_FIELDS without the underscore keys."""
    offers = g("number_of_offers_received")
    sbc = g("small_business_competitiveness_demonstration_program")
    return {
        "idv_type_description": g("idv_type"), "type_of_idc_description": g("type_of_idc"),
        "referenced_idv_agency_iden": g("parent_award_agency_id"),
        "referenced_idv_agency_desc": g("parent_award_agency_name"),
        "multiple_or_single_award_description": g("multiple_or_single_award_idv"),
        "solicitation_identifier": g("solicitation_identifier"),
        "solicitation_procedures": g("solicitation_procedures_code"),
        "solicitation_procedures_description": g("solicitation_procedures"),
        "number_of_offers_received": None if offers is None else str(offers),
        "extent_competed": g("extent_competed_code"), "extent_competed_description": g("extent_competed"),
        "other_than_full_and_open": g("other_than_full_and_open_competition_code"),
        "other_than_full_and_open_description": g("other_than_full_and_open_competition"),
        "type_set_aside": g("type_of_set_aside_code"), "type_set_aside_description": g("type_of_set_aside"),
        "commercial_item_acquisition": g("commercial_item_acquisition_procedures_code"),
        "commercial_item_acquisition_description": g("commercial_item_acquisition_procedures"),
        "commercial_item_test_program": g("simplified_procedures_for_certain_commercial_items_code"),
        "commercial_item_test_program_description": g("simplified_procedures_for_certain_commercial_items"),
        "evaluated_preference": g("evaluated_preference_code"),
        "evaluated_preference_description": g("evaluated_preference"),
        "fed_biz_opps": g("fed_biz_opps_code"), "fed_biz_opps_description": g("fed_biz_opps"),
        "small_business_competitive": None if sbc is None else str(sbc).strip().lower() in ("t", "true"),
        "fair_opportunity_limited": g("fair_opportunity_limited_sources_code"),
        "fair_opportunity_limited_description": g("fair_opportunity_limited_sources"),
        "product_or_service_code": g("product_or_service_code"),
        "product_or_service_description": g("product_or_service_code_description"),
        "naics": g("naics_code"), "naics_description": g("naics_description"),
        "dod_claimant_program": g("dod_claimant_program_code"),
        "dod_claimant_program_description": g("dod_claimant_program_description"),
        "dod_acquisition_program": g("dod_acquisition_program_code"),
        "dod_acquisition_program_description": g("dod_acquisition_program_description"),
        "information_technology_commercial_item_category": g("information_technology_commercial_item_category_code"),
        "information_technology_commercial_item_category_description":
            g("information_technology_commercial_item_category"),
        "sea_transportation": g("sea_transportation_code"), "sea_transportation_description": g("sea_transportation"),
        "clinger_cohen_act_planning": g("clinger_cohen_act_planning_code"),
        "clinger_cohen_act_planning_description": g("clinger_cohen_act_planning"),
        "construction_wage_rate": g("construction_wage_rate_requirements_code"),
        "construction_wage_rate_description": g("construction_wage_rate_requirements"),
        "labor_standards": g("labor_standards_code"), "labor_standards_description": g("labor_standards"),
        "materials_supplies": g("materials_supplies_articles_equipment_code"),
        "materials_supplies_description": g("materials_supplies_articles_equipment"),
        "cost_or_pricing_data": g("cost_or_pricing_data_code"),
        "cost_or_pricing_data_description": g("cost_or_pricing_data"),
        "domestic_or_foreign_entity": g("domestic_or_foreign_entity_code"),
        "domestic_or_foreign_entity_description": g("domestic_or_foreign_entity"),
        "foreign_funding": g("foreign_funding"), "foreign_funding_description": g("foreign_funding_description"),
        "interagency_contracting_authority": g("interagency_contracting_authority_code"),
        "interagency_contracting_authority_description": g("interagency_contracting_authority"),
        "major_program": g("major_program"),
        "price_evaluation_adjustment": g("price_evaluation_adjustment_preference_percent_difference"),
        "program_acronym": g("program_acronym"),
        "subcontracting_plan": g("subcontracting_plan_code"), "subcontracting_plan_description": g("subcontracting_plan"),
        "multi_year_contract": g("multi_year_contract_code"), "multi_year_contract_description": g("multi_year_contract"),
        "purchase_card_as_payment_method": g("purchase_card_as_payment_method_code"),
        "purchase_card_as_payment_method_description": g("purchase_card_as_payment_method"),
        "consolidated_contract": g("consolidated_contract_code"),
        "consolidated_contract_description": g("consolidated_contract"),
        "type_of_contract_pricing": g("type_of_contract_pricing_code"),
        "type_of_contract_pricing_description": g("type_of_contract_pricing"),
        "national_interest_action": g("national_interest_action_code"),
        "national_interest_action_description": g("national_interest_action"),
    }


def parent_award(db: Any, key: str, is_idv: bool, piid: str | None, agency_id: str | None,
                 lenient: bool = False) -> dict[str, Any] | None:
    """_fetch_parent_award_details. A contract's parent is the IDV keyed CONT_IDV_{parent PIID}_{parent agency}
    (ParentAward holds every IDV); an IDV's is the IDV whose PIID and latest awarding sub-tier code are its parent
    PIID and agency (restock_parent_award.sql), not itself. The parent must be in the copy: an IDV whose actions all
    predate it is on live and not here."""
    if is_idv and (piid is None or agency_id is None):
        return None  # p.piid = c.parent_award_piid / p.fpds_agency_id = ... never match a null
    if not is_idv and piid is None and agency_id is None:
        return None  # CONT_IDV_NONE_NONE
    pkey = f"CONT_IDV_{piid or 'NONE'}_{agency_id or 'NONE'}"
    if is_idv and pkey == key:
        return None
    srv._rekeyed_award(pkey)
    p, _txs = latest_row(db, pkey, PARENT_COLS)
    if p is None:
        raise Pass("parent_idv_not_in_copy")
    if p["award_or_idv_flag"] != "IDV" or (is_idv and p["awarding_sub_agency_code"] != agency_id):
        raise Pass("parent_idv_unproven")
    code = p["awarding_sub_agency_code"]
    try:
        names, tops = _agency_table()
        ref = names.get(code) if code else None
        if code and ref is None:
            raise Pass("parent_agency_unknown_code")
        top_id = tops.get(ref["_top"]) if ref else None
        if ref and top_id is None:
            raise Pass("parent_agency_unknown_code")
    except Pass:
        if not lenient:
            raise
        ref, top_id = None, None
    top_name = ref["agency_name"] if ref else None
    page = _has_page(ref["_top"], top_name, lenient) if ref else False
    return {"agency_id": top_id, "agency_name": top_name,
            "agency_slug": srv._slugify(top_name) if page and top_name else None,
            "sub_agency_id": code, "sub_agency_name": ref["name"] if ref else None,
            "award_id": None, "generated_unique_award_id": pkey,
            "idv_type_description": p["idv_type"], "multiple_or_single_aw_desc": p["multiple_or_single_award_idv"],
            "piid": p["award_id_piid"], "type_of_idc_description": p["type_of_idc"]}


def _approx_account(a: dict[str, Any]) -> dict[str, Any]:
    """Lenient mode without File C: the bulk file's award-level outlay and obligation (not live's File C sums)."""
    outlay, obl = a["total_outlayed_amount_for_overall_award"], a["total_dollars_obligated"]
    codes = [c.split(":")[0].strip() for c in (a.get("disaster_emergency_fund_codes_for_overall_award") or "").split(";")
             if c.strip()]

    def defc(v: Any) -> list[dict[str, Any]]:
        return [{"code": codes[0], "amount": _money(v)}] if len(codes) == 1 and v is not None else []
    return {"total_account_outlay": _money(outlay), "total_account_obligation": _money(obl),
            "account_outlays_by_defc": defc(outlay), "account_obligations_by_defc": defc(obl),
            "total_outlay": _money(outlay)}


def _dump_on() -> bool:
    dd = getattr(srv, "dd", None)
    return bool(dd is not None and dd.enabled())


def _dump_first(from_dump: Any, from_copy: Any, copy_on: bool) -> Any:
    """The database download's answer when it can give one, else the files-based copy's (when that is on)."""
    if _dump_on():
        try:
            return from_dump()
        except Pass:
            if not copy_on:
                raise
    return from_copy()


def _account_fields(award_id: str) -> dict[str, Any]:
    return _dump_first(lambda: srv.dd.account_details(award_id, srv._filec_award),
                       lambda: srv.fc.account_details(award_id, srv._filec_award, srv._toptier_by_code()),
                       srv.fc.enabled())


def _subaward_fields(award_id: str) -> dict[str, Any]:
    return _dump_first(lambda: srv.dd.subaward_detail_fields(award_id, srv._sub_files_rows),
                       lambda: srv.sa.detail_fields(award_id, srv._sub_award), srv.sa.enabled())


def answer(award_id: str, lenient: bool = False) -> dict[str, Any]:
    if not isinstance(award_id, str) or not re.fullmatch(r"CONT_(AWD|IDV)_.+", award_id):
        raise Pass("award_id_form")
    if not lenient:
        dump_on = _dump_on()
        missing = [x for x, on in (("file_c", srv.fc.enabled() or dump_on), ("subawards", srv.sa.enabled() or dump_on))
                   if not on]
        if missing:
            raise Pass("award_detail_needs_" + "_and_".join(missing))

    def part(fn: Any, fallback: Any) -> Any:
        if not lenient:
            return fn()
        try:
            return fn()
        except Pass:
            return fallback() if callable(fallback) else fallback

    srv._rekeyed_award(award_id)
    db, _ = srv._connections()
    a, txs = latest_row(db, award_id, COLS)
    if a is None:
        raise Pass("award_not_in_copy")
    if str(a["action_date"]) < COPY_START:
        raise Pass("award_before_copy")
    typ, typ_desc, category = award_type(a)
    if category is None:
        raise Pass("award_type_unknown")
    is_idv = category == "idv"
    first = pick(txs, latest=False)
    if first["modification_number"] != "0" or str(first["action_date"])[:10] < srv.FILES_START:
        raise Pass("award_history_before_copy")  # totals, dates and description would be short (server.INCOMPLETE_SQL)
    early = _tx_row(db, award_id, first, ("period_of_performance_start_date", "transaction_description"))
    if early["transaction_description"] != a["prime_award_base_transaction_description"] and not lenient:
        raise Pass("award_description_differs")  # awards.description is the earliest's; the award column agrees
    officers = _officers(db, award_id, a, txs)
    g = a.get

    account = part(lambda: _account_fields(award_id), lambda: _approx_account(a))
    subs = part(lambda: _subaward_fields(award_id), {"subaward_count": None, "total_subaward_amount": None})
    parent = part(lambda: parent_award(db, award_id, is_idv, g("parent_award_id_piid"),
                                       g("parent_award_agency_id"), lenient), None)
    funding = part(lambda: agency(g("funding_sub_agency_code"), g("funding_office_name"), lenient), None)
    awarding = part(lambda: agency(g("awarding_sub_agency_code"), g("awarding_office_name"), lenient), None)
    rname, rpname = g("recipient_name_raw"), g("recipient_parent_name_raw")
    rhash = part(lambda: recipient_hash(rname, g("recipient_uei"), g("recipient_parent_uei"), g("recipient_duns")),
                 None)
    phash = part(lambda: parent_hash(rpname, g("recipient_parent_uei"), g("recipient_parent_duns")), None)
    rloc = part(lambda: recipient_location(a), None)
    pop = part(lambda: place_of_performance(a), None)
    pot = g("period_of_performance_potential_end_date")
    out = {
        "id": None, "generated_unique_award_id": award_id, "piid": g("award_id_piid"), "category": category,
        "type": typ, "type_description": typ_desc, "description": early["transaction_description"],
        "total_obligation": _sum([t["obligation"] for t in txs]),
        "subaward_count": subs["subaward_count"], "total_subaward_amount": subs["total_subaward_amount"],
        "date_signed": _day(first["action_date"]),
        "base_exercised_options": _sum([t["exercised"] for t in txs]),
        "base_and_all_options": _sum([t["all_options"] for t in txs]),
        "total_account_outlay": account["total_account_outlay"],
        "total_account_obligation": account["total_account_obligation"],
        "account_outlays_by_defc": account["account_outlays_by_defc"],
        "account_obligations_by_defc": account["account_obligations_by_defc"],
        "parent_award": parent, "latest_transaction_contract_data": ltcd(g),
        "funding_agency": funding, "awarding_agency": awarding,
        "period_of_performance": {
            "start_date": _day(early["period_of_performance_start_date"]),
            "end_date": _day(g("ordering_period_end_date") if is_idv else g("period_of_performance_current_end_date")),
            "last_modified_date": _day(g("last_modified_date")),
            "potential_end_date": (_day(pot) + " 00:00:00") if pot else None},
        "recipient": {"recipient_hash": rhash, "recipient_name": rname, "recipient_uei": g("recipient_uei"),
                      "recipient_unique_id": g("recipient_duns"), "parent_recipient_hash": phash,
                      "parent_recipient_name": rpname, "parent_recipient_uei": g("recipient_parent_uei"),
                      "parent_recipient_unique_id": g("recipient_parent_duns"),
                      "business_categories": business_categories(a), "location": rloc},
        "executive_details": {"officers": [{"name": officers.get(f"highly_compensated_officer_{i}_name"),
                                            "amount": _money(officers.get(f"highly_compensated_officer_{i}_amount"))}
                                           for i in range(1, 6)]},
        "place_of_performance": pop,
    }
    psc, naics = g("product_or_service_code"), g("naics_code")
    if psc:
        out["psc_hierarchy"] = part(lambda: psc_hierarchy(psc), {})
    if naics:
        out["naics_hierarchy"] = part(lambda: naics_hierarchy(naics), {})
    out["total_outlay"] = account["total_outlay"]
    return out
