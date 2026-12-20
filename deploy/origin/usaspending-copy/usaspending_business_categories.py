"""USAspending's business categories, vendored from usaspending-api (CC0 1.0, public domain).

get_business_categories, fpds_boolean_columns and build_business_categories_boolean_dict are copied unchanged from
usaspending_api/broker/helpers/get_business_categories.py and build_business_categories_boolean_dict.py (master,
2026-12-17). sam_functional_data_dictionary.csv beside this file is usaspending_api/data/ of the same commit (SAM
business type code -> FPDS column name, read by recipient/v2/helpers.py get_duns_business_types_mapping).

FPDS_TO_CSV maps each FPDS column the FPDS branch reads to its column in USAspending's contract downloads (from
usaspending_api/download/v2/download_column_historical_lookups.py, query_paths["transaction_search"]), so a copy row
can be turned into the row the function expects (fpds_row).
"""
import csv
import os

FPDS_TO_CSV = {
    "airport_authority": "airport_authority",
    "alaskan_native_owned_corpo": "alaskan_native_corporation_owned_firm",
    "alaskan_native_servicing_i": "alaskan_native_servicing_institution",
    "american_indian_owned_busi": "american_indian_owned_business",
    "asian_pacific_american_own": "asian_pacific_american_owned_business",
    "black_american_owned_busin": "black_american_owned_business",
    "c1862_land_grant_college": "1862_land_grant_college",
    "c1890_land_grant_college": "1890_land_grant_college",
    "c1994_land_grant_college": "1994_land_grant_college",
    "c8a_program_participant": "c8a_program_participant",
    "city_local_government": "city_local_government",
    "community_developed_corpor": "community_developed_corporation_owned_firm",
    "community_development_corp": "community_development_corporation",
    "contracting_officers_deter": "contracting_officers_determination_of_business_size_code",
    "contracts": "receives_contracts",
    "corporate_entity_not_tax_e": "corporate_entity_not_tax_exempt",
    "corporate_entity_tax_exemp": "corporate_entity_tax_exempt",
    "council_of_governments": "council_of_governments",
    "county_local_government": "county_local_government",
    "domestic_or_foreign_entity": "domestic_or_foreign_entity_code",
    "domestic_shelter": "domestic_shelter",
    "dot_certified_disadvantage": "dot_certified_disadvantage",
    "economically_disadvantaged": "economically_disadvantaged_women_owned_small_business",
    "educational_institution": "educational_institution",
    "emerging_small_business": "emerging_small_business",
    "federal_agency": "federal_agency",
    "federally_funded_research": "federally_funded_research_and_development_corp",
    "for_profit_organization": "for_profit_organization",
    "foreign_government": "foreign_government",
    "foreign_owned_and_located": "foreign_owned",
    "foundation": "foundation",
    "grants": "receives_financial_assistance",
    "hispanic_american_owned_bu": "hispanic_american_owned_business",
    "hispanic_servicing_institu": "hispanic_servicing_institution",
    "historically_black_college": "historically_black_college",
    "historically_underutilized": "historically_underutilized_business_zone_hubzone_firm",
    "hospital_flag": "hospital_flag",
    "housing_authorities_public": "housing_authorities_public_tribal",
    "indian_tribe_federally_rec": "indian_tribe_federally_recognized",
    "inter_municipal_local_gove": "inter_municipal_local_government",
    "international_organization": "international_organization",
    "interstate_entity": "interstate_entity",
    "joint_venture_economically": "joint_venture_economic_disadvantaged_women_owned_small_bus",
    "joint_venture_women_owned": "joint_venture_women_owned_small_business",
    "labor_surplus_area_firm": "labor_surplus_area_firm",
    "limited_liability_corporat": "limited_liability_corporation",
    "local_government_owned": "local_government_owned",
    "manufacturer_of_goods": "manufacturer_of_goods",
    "minority_institution": "minority_institution",
    "minority_owned_business": "minority_owned_business",
    "municipality_local_governm": "municipality_local_government",
    "native_american_owned_busi": "native_american_owned_business",
    "native_hawaiian_owned_busi": "native_hawaiian_organization_owned_firm",
    "native_hawaiian_servicing": "native_hawaiian_servicing_institution",
    "nonprofit_organization": "nonprofit_organization",
    "other_minority_owned_busin": "other_minority_owned_business",
    "other_not_for_profit_organ": "other_not_for_profit_organization",
    "partnership_or_limited_lia": "partnership_or_limited_liability_partnership",
    "planning_commission": "planning_commission",
    "port_authority": "port_authority",
    "private_university_or_coll": "private_university_or_college",
    "receives_contracts_and_gra": "receives_contracts_and_financial_assistance",
    "sba_certified_8_a_joint_ve": "sba_certified_8a_joint_venture",
    "school_district_local_gove": "school_district_local_government",
    "school_of_forestry": "school_of_forestry",
    "self_certified_small_disad": "self_certified_small_disadvantaged_business",
    "service_disabled_veteran_o": "service_disabled_veteran_owned_business",
    "small_agricultural_coopera": "small_agricultural_cooperative",
    "small_business_competitive": "small_business_competitiveness_demonstration_program",
    "small_disadvantaged_busine": "small_disadvantaged_business",
    "sole_proprietorship": "sole_proprietorship",
    "state_controlled_instituti": "state_controlled_institution_of_higher_learning",
    "subchapter_s_corporation": "subchapter_scorporation",
    "subcontinent_asian_asian_i": "subcontinent_asian_asian_indian_american_owned_business",
    "the_ability_one_program": "the_ability_one_program",
    "township_local_government": "township_local_government",
    "transit_authority": "transit_authority",
    "tribal_college": "tribal_college",
    "tribally_owned_business": "tribally_owned_firm",
    "us_federal_government": "us_federal_government",
    "us_government_entity": "us_government_entity",
    "us_local_government": "us_local_government",
    "us_state_government": "us_state_government",
    "us_tribal_government": "us_tribal_government",
    "veteran_owned_business": "veteran_owned_business",
    "veterinary_college": "veterinary_college",
    "veterinary_hospital": "veterinary_hospital",
    "woman_owned_business": "woman_owned_business",
    "women_owned_small_business": "women_owned_small_business",
}


fpds_boolean_columns = [
    "small_business_competitive",
    "city_local_government",
    "county_local_government",
    "inter_municipal_local_gove",
    "local_government_owned",
    "municipality_local_governm",
    "school_district_local_gove",
    "township_local_government",
    "us_state_government",
    "us_federal_government",
    "federal_agency",
    "federally_funded_research",
    "us_tribal_government",
    "foreign_government",
    "community_developed_corpor",
    "labor_surplus_area_firm",
    "corporate_entity_not_tax_e",
    "corporate_entity_tax_exemp",
    "partnership_or_limited_lia",
    "sole_proprietorship",
    "small_agricultural_coopera",
    "international_organization",
    "us_government_entity",
    "emerging_small_business",
    "c8a_program_participant",
    "sba_certified_8_a_joint_ve",
    "dot_certified_disadvantage",
    "self_certified_small_disad",
    "historically_underutilized",
    "small_disadvantaged_busine",
    "the_ability_one_program",
    "historically_black_college",
    "c1862_land_grant_college",
    "c1890_land_grant_college",
    "c1994_land_grant_college",
    "minority_institution",
    "private_university_or_coll",
    "school_of_forestry",
    "state_controlled_instituti",
    "tribal_college",
    "veterinary_college",
    "educational_institution",
    "alaskan_native_servicing_i",
    "community_development_corp",
    "native_hawaiian_servicing",
    "domestic_shelter",
    "manufacturer_of_goods",
    "hospital_flag",
    "veterinary_hospital",
    "hispanic_servicing_institu",
    "foundation",
    "woman_owned_business",
    "minority_owned_business",
    "women_owned_small_business",
    "economically_disadvantaged",
    "joint_venture_women_owned",
    "joint_venture_economically",
    "veteran_owned_business",
    "service_disabled_veteran_o",
    "contracts",
    "grants",
    "receives_contracts_and_gra",
    "airport_authority",
    "council_of_governments",
    "housing_authorities_public",
    "interstate_entity",
    "planning_commission",
    "port_authority",
    "transit_authority",
    "subchapter_s_corporation",
    "limited_liability_corporat",
    "foreign_owned_and_located",
    "american_indian_owned_busi",
    "alaskan_native_owned_corpo",
    "indian_tribe_federally_rec",
    "native_hawaiian_owned_busi",
    "tribally_owned_business",
    "asian_pacific_american_own",
    "black_american_owned_busin",
    "hispanic_american_owned_bu",
    "native_american_owned_busi",
    "subcontinent_asian_asian_i",
    "other_minority_owned_busin",
    "for_profit_organization",
    "nonprofit_organization",
    "other_not_for_profit_organ",
    "us_local_government",
]


def build_business_categories_boolean_dict(row):
    return {column: row.get(column, False) for column in fpds_boolean_columns}


def get_business_categories(row, data_type):
    business_category_set = set()

    if data_type == "fabs":
        # BUSINESS (FOR-PROFIT)
        business_types = row.get("business_types")
        if business_types in ("R", "23"):
            business_category_set.add("small_business")

        if business_types in ("Q", "22"):
            business_category_set.add("other_than_small_business")

        if business_category_set & {"small_business", "other_than_small_business"}:
            business_category_set.add("category_business")

        # NON-PROFIT
        if business_types in ("M", "N", "12"):
            business_category_set.add("nonprofit")

        # HIGHER EDUCATION
        if business_types in ("H", "06"):
            business_category_set.add("public_institution_of_higher_education")

        if business_types in ("O", "20"):
            business_category_set.add("private_institution_of_higher_education")

        if business_types in ("T", "U", "V", "S"):
            business_category_set.add("minority_serving_institution_of_higher_education")

        if business_category_set & {
            "public_institution_of_higher_education",
            "private_institution_of_higher_education",
            "minority_serving_institution_of_higher_education",
        }:
            business_category_set.add("higher_education")

        # GOVERNMENT
        if business_types in ("A", "00"):
            business_category_set.add("regional_and_state_government")

        if business_types == "E":
            business_category_set.add("regional_organization")

        if business_types == "F":
            business_category_set.add("us_territory_or_possession")

        if business_types in ("B", "C", "D", "G", "01", "02", "04", "05"):
            business_category_set.add("local_government")

        if business_types in ("I", "J", "K", "11"):
            business_category_set.add("indian_native_american_tribal_government")

        if business_types == "L":
            business_category_set.add("authorities_and_commissions")

        if business_category_set & {
            "regional_and_state_government",
            "us_territory_or_possession",
            "local_government",
            "indian_native_american_tribal_government",
            "authorities_and_commissions",
            "regional_organization",
        }:
            business_category_set.add("government")

        # INDIVIDUALS
        if business_types in ("P", "21"):
            business_category_set.add("individuals")

        return sorted(business_category_set)

    elif data_type == "fpds":
        business_categories_boolean_dict = build_business_categories_boolean_dict(row)

        # BUSINESS (FOR-PROFIT)
        if (
            row.get("contracting_officers_deter") == "S"
            or business_categories_boolean_dict["women_owned_small_business"] is True
            or business_categories_boolean_dict["economically_disadvantaged"] is True
            or business_categories_boolean_dict["joint_venture_women_owned"] is True
            or business_categories_boolean_dict["emerging_small_business"] is True
            or business_categories_boolean_dict["self_certified_small_disad"] is True
            or business_categories_boolean_dict["small_agricultural_coopera"] is True
            or business_categories_boolean_dict["small_disadvantaged_busine"] is True
        ):
            business_category_set.add("small_business")

        if row.get("contracting_officers_deter") == "O":
            business_category_set.add("other_than_small_business")

        if business_categories_boolean_dict["corporate_entity_tax_exemp"] is True:
            business_category_set.add("corporate_entity_tax_exempt")

        if business_categories_boolean_dict["corporate_entity_not_tax_e"] is True:
            business_category_set.add("corporate_entity_not_tax_exempt")

        if business_categories_boolean_dict["partnership_or_limited_lia"] is True:
            business_category_set.add("partnership_or_limited_liability_partnership")

        if business_categories_boolean_dict["sole_proprietorship"] is True:
            business_category_set.add("sole_proprietorship")

        if business_categories_boolean_dict["manufacturer_of_goods"] is True:
            business_category_set.add("manufacturer_of_goods")

        if business_categories_boolean_dict["subchapter_s_corporation"] is True:
            business_category_set.add("subchapter_s_corporation")

        if business_categories_boolean_dict["limited_liability_corporat"] is True:
            business_category_set.add("limited_liability_corporation")

        if business_categories_boolean_dict["for_profit_organization"] is True or (
            business_category_set
            & {
                "small_business",
                "other_than_small_business",
                "corporate_entity_tax_exempt",
                "corporate_entity_not_tax_exempt",
                "partnership_or_limited_liability_partnership",
                "sole_proprietorship",
                "manufacturer_of_goods",
                "subchapter_s_corporation",
                "limited_liability_corporation",
            }
        ):
            business_category_set.add("category_business")

        # MINORITY BUSINESS
        if business_categories_boolean_dict["alaskan_native_owned_corpo"] is True:
            business_category_set.add("alaskan_native_corporation_owned_firm")

        if business_categories_boolean_dict["american_indian_owned_busi"] is True:
            business_category_set.add("american_indian_owned_business")

        if business_categories_boolean_dict["asian_pacific_american_own"] is True:
            business_category_set.add("asian_pacific_american_owned_business")

        if business_categories_boolean_dict["black_american_owned_busin"] is True:
            business_category_set.add("black_american_owned_business")

        if business_categories_boolean_dict["hispanic_american_owned_bu"] is True:
            business_category_set.add("hispanic_american_owned_business")

        if business_categories_boolean_dict["native_american_owned_busi"] is True:
            business_category_set.add("native_american_owned_business")

        if business_categories_boolean_dict["native_hawaiian_owned_busi"] is True:
            business_category_set.add("native_hawaiian_organization_owned_firm")

        if business_categories_boolean_dict["subcontinent_asian_asian_i"] is True:
            business_category_set.add("subcontinent_asian_indian_american_owned_business")

        if business_categories_boolean_dict["tribally_owned_business"] is True:
            business_category_set.add("tribally_owned_firm")

        if business_categories_boolean_dict["other_minority_owned_busin"] is True:
            business_category_set.add("other_minority_owned_business")

        if business_categories_boolean_dict["minority_owned_business"] is True or (
            business_category_set
            & {
                "alaskan_native_corporation_owned_firm",
                "american_indian_owned_business",
                "asian_pacific_american_owned_business",
                "black_american_owned_business",
                "hispanic_american_owned_business",
                "native_american_owned_business",
                "native_hawaiian_organization_owned_firm",
                "subcontinent_asian_indian_american_owned_business",
                "tribally_owned_firm",
                "other_minority_owned_business",
            }
        ):
            business_category_set.add("minority_owned_business")

        # WOMEN OWNED BUSINESS
        if business_categories_boolean_dict["women_owned_small_business"] is True:
            business_category_set.add("women_owned_small_business")

        if business_categories_boolean_dict["economically_disadvantaged"] is True:
            business_category_set.add("economically_disadvantaged_women_owned_small_business")

        if business_categories_boolean_dict["joint_venture_women_owned"] is True:
            business_category_set.add("joint_venture_women_owned_small_business")

        if business_categories_boolean_dict["joint_venture_economically"] is True:
            business_category_set.add("joint_venture_economically_disadvantaged_women_owned_small_business")

        if business_categories_boolean_dict["woman_owned_business"] is True or (
            business_category_set
            & {
                "women_owned_small_business",
                "economically_disadvantaged_women_owned_small_business",
                "joint_venture_women_owned_small_business",
                "joint_venture_economically_disadvantaged_women_owned_small_business",
            }
        ):
            business_category_set.add("woman_owned_business")

        # VETERAN OWNED BUSINESS
        if business_categories_boolean_dict["service_disabled_veteran_o"] is True:
            business_category_set.add("service_disabled_veteran_owned_business")

        if business_categories_boolean_dict["veteran_owned_business"] is True or (
            business_category_set & {"service_disabled_veteran_owned_business"}
        ):
            business_category_set.add("veteran_owned_business")

        # SPECIAL DESIGNATIONS
        if business_categories_boolean_dict["c8a_program_participant"] is True:
            business_category_set.add("8a_program_participant")

        if business_categories_boolean_dict["the_ability_one_program"] is True:
            business_category_set.add("ability_one_program")

        if business_categories_boolean_dict["dot_certified_disadvantage"] is True:
            business_category_set.add("dot_certified_disadvantaged_business_enterprise")

        if business_categories_boolean_dict["emerging_small_business"] is True:
            business_category_set.add("emerging_small_business")

        if business_categories_boolean_dict["federally_funded_research"] is True:
            business_category_set.add("federally_funded_research_and_development_corp")

        if business_categories_boolean_dict["historically_underutilized"] is True:
            business_category_set.add("historically_underutilized_business_firm")

        if business_categories_boolean_dict["labor_surplus_area_firm"] is True:
            business_category_set.add("labor_surplus_area_firm")

        if business_categories_boolean_dict["sba_certified_8_a_joint_ve"] is True:
            business_category_set.add("sba_certified_8a_joint_venture")

        if business_categories_boolean_dict["self_certified_small_disad"] is True:
            business_category_set.add("self_certified_small_disadvanted_business")

        if business_categories_boolean_dict["small_agricultural_coopera"] is True:
            business_category_set.add("small_agricultural_cooperative")

        if business_categories_boolean_dict["small_disadvantaged_busine"] is True:
            business_category_set.add("small_disadvantaged_business")

        if business_categories_boolean_dict["community_developed_corpor"] is True:
            business_category_set.add("community_developed_corporation_owned_firm")

        # U.S. Owned Business
        if row.get("domestic_or_foreign_entity") == "A":
            business_category_set.add("us_owned_business")

        # Foreign-Owned Business Incorporated in the U.S.
        if row.get("domestic_or_foreign_entity") == "C":
            business_category_set.add("foreign_owned_and_us_located_business")

        # Foreign-Owned Business Not Incorporated in the U.S.
        if (
            row.get("domestic_or_foreign_entity") == "D"
            or business_categories_boolean_dict["foreign_owned_and_located"] is True
        ):
            business_category_set.add("foreign_owned")

        if business_categories_boolean_dict["foreign_government"] is True:
            business_category_set.add("foreign_government")

        if business_categories_boolean_dict["international_organization"] is True:
            business_category_set.add("international_organization")

        if business_categories_boolean_dict["domestic_shelter"] is True:
            business_category_set.add("domestic_shelter")

        if business_categories_boolean_dict["hospital_flag"] is True:
            business_category_set.add("hospital")

        if business_categories_boolean_dict["veterinary_hospital"] is True:
            business_category_set.add("veterinary_hospital")

        if business_category_set & {
            "8a_program_participant",
            "ability_one_program",
            "dot_certified_disadvantaged_business_enterprise",
            "emerging_small_business",
            "federally_funded_research_and_development_corp",
            "historically_underutilized_business_firm",
            "labor_surplus_area_firm",
            "sba_certified_8a_joint_venture",
            "self_certified_small_disadvanted_business",
            "small_agricultural_cooperative",
            "small_disadvantaged_business",
            "community_developed_corporation_owned_firm",
            "us_owned_business",
            "foreign_owned_and_us_located_business",
            "foreign_owned",
            "foreign_government",
            "international_organization",
            "domestic_shelter",
            "hospital",
            "veterinary_hospital",
        }:
            business_category_set.add("special_designations")

        # NON-PROFIT
        if business_categories_boolean_dict["foundation"] is True:
            business_category_set.add("foundation")

        if business_categories_boolean_dict["community_development_corp"] is True:
            business_category_set.add("community_development_corporations")

        if (
            business_categories_boolean_dict["nonprofit_organization"] is True
            or business_categories_boolean_dict["other_not_for_profit_organ"] is True
            or (business_category_set & {"foundation", "community_development_corporations"})
        ):
            business_category_set.add("nonprofit")

        # HIGHER EDUCATION
        if business_categories_boolean_dict["educational_institution"] is True:
            business_category_set.add("educational_institution")

        if (
            business_categories_boolean_dict["state_controlled_instituti"] is True
            or business_categories_boolean_dict["c1862_land_grant_college"] is True
            or business_categories_boolean_dict["c1890_land_grant_college"] is True
            or business_categories_boolean_dict["c1994_land_grant_college"] is True
        ):
            business_category_set.add("public_institution_of_higher_education")

        if business_categories_boolean_dict["private_university_or_coll"] is True:
            business_category_set.add("private_institution_of_higher_education")

        if (
            business_categories_boolean_dict["minority_institution"] is True
            or business_categories_boolean_dict["historically_black_college"] is True
            or business_categories_boolean_dict["tribal_college"] is True
            or business_categories_boolean_dict["alaskan_native_servicing_i"] is True
            or business_categories_boolean_dict["native_hawaiian_servicing"] is True
            or business_categories_boolean_dict["hispanic_servicing_institu"] is True
        ):
            business_category_set.add("minority_serving_institution_of_higher_education")

        if business_categories_boolean_dict["school_of_forestry"] is True:
            business_category_set.add("school_of_forestry")

        if business_categories_boolean_dict["veterinary_college"] is True:
            business_category_set.add("veterinary_college")

        if business_category_set & {
            "educational_institution",
            "public_institution_of_higher_education",
            "private_institution_of_higher_education",
            "school_of_forestry",
            "minority_serving_institution_of_higher_education",
            "veterinary_college",
        }:
            business_category_set.add("higher_education")

        # GOVERNMENT
        if (
            business_categories_boolean_dict["us_federal_government"] is True
            or business_categories_boolean_dict["federal_agency"] is True
            or business_categories_boolean_dict["us_government_entity"] is True
        ):
            business_category_set.add("national_government")

        if business_categories_boolean_dict["interstate_entity"] is True:
            business_category_set.add("interstate_entity")

        if business_categories_boolean_dict["us_state_government"] is True:
            business_category_set.add("regional_and_state_government")

        if business_categories_boolean_dict["council_of_governments"] is True:
            business_category_set.add("council_of_governments")

        if (
            business_categories_boolean_dict["city_local_government"] is True
            or business_categories_boolean_dict["county_local_government"] is True
            or business_categories_boolean_dict["inter_municipal_local_gove"] is True
            or business_categories_boolean_dict["municipality_local_governm"] is True
            or business_categories_boolean_dict["township_local_government"] is True
            or business_categories_boolean_dict["us_local_government"] is True
            or business_categories_boolean_dict["local_government_owned"] is True
            or business_categories_boolean_dict["school_district_local_gove"] is True
        ):
            business_category_set.add("local_government")

        if (
            business_categories_boolean_dict["us_tribal_government"] is True
            or business_categories_boolean_dict["indian_tribe_federally_rec"] is True
        ):
            business_category_set.add("indian_native_american_tribal_government")

        if (
            business_categories_boolean_dict["housing_authorities_public"] is True
            or business_categories_boolean_dict["airport_authority"] is True
            or business_categories_boolean_dict["port_authority"] is True
            or business_categories_boolean_dict["transit_authority"] is True
            or business_categories_boolean_dict["planning_commission"] is True
        ):
            business_category_set.add("authorities_and_commissions")

        if business_category_set & {
            "national_government",
            "regional_and_state_government",
            "local_government",
            "indian_native_american_tribal_government",
            "authorities_and_commissions",
            "interstate_entity",
            "council_of_governments",
        }:
            business_category_set.add("government")

        return sorted(business_category_set)
    else:
        raise ValueError(
            "Invalid object type provided to update_business_categories. "
            "Must be one of the following types: TransactionFPDS, TransactionFABS"
        )


_SAM_TYPES: dict = {}


def sam_business_types_mapping() -> dict:
    """SAM business type code -> terse label (FPDS column name), as get_duns_business_types_mapping builds it."""
    if not _SAM_TYPES:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sam_functional_data_dictionary.csv")
        with open(path, newline="") as f:
            for row in csv.DictReader(f, delimiter=","):
                _SAM_TYPES[row["code"]] = row["terse_label"]
    return _SAM_TYPES


_TRUE = {"t", "true", "y", "yes", "1"}
_FALSE = {"f", "false", "n", "no", "0", ""}


def fpds_row(get) -> dict:
    """The row get_business_categories(row, "fpds") reads, from a copy row (`get(csv_column)`). Flags become True /
    False (a blank flag is False, as a missing FPDS boolean is); a flag with any other value raises ValueError."""
    row = {}
    for col, csv_col in FPDS_TO_CSV.items():
        v = get(csv_col)
        if col in fpds_boolean_columns:
            if isinstance(v, bool):
                row[col] = v
                continue
            s = "" if v is None else str(v).strip().lower()
            if s in _TRUE:
                row[col] = True
            elif s in _FALSE:
                row[col] = False
            else:
                raise ValueError(f"{csv_col}={v!r}")
        else:
            row[col] = (str(v).strip() or None) if v is not None else None
    return row
