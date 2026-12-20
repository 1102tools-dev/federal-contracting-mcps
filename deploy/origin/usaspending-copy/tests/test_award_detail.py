"""award_detail.py on a small fixture copy: the exact answer for a delivery order and an IDV, and every part that passes.

File C and the subaward copy have their own tests (test_filec.py, test_subawards.py); here their answers are stubbed.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import importlib
import json
import os
import sqlite3
import sys
import uuid

import duckdb
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

from test_server import SOURCE_DAY, TODAY, _type  # noqa: E402

DO1 = "CONT_AWD_DO1_9700_IDV1_9700"
IDV1 = "CONT_IDV_IDV1_9700"
C2 = "CONT_AWD_C2_3600_-NONE-_-NONE-"
ORPHAN = "CONT_AWD_DO9_9700_OLDIDV_9700"

ARMY = {"awarding_agency_name": "DEPT OF DEFENSE", "awarding_agency_code": "097", "awarding_sub_agency_code": "2100",
        "awarding_sub_agency_name": "DEPT OF THE ARMY", "funding_agency_name": "DEPT OF DEFENSE",
        "funding_sub_agency_code": "2100", "funding_sub_agency_name": "DEPT OF THE ARMY",
        "awarding_office_name": "W6QK ACC-APG", "funding_office_name": "W6QK ACC-APG"}
FLAGS_OFF = {c: "f" for c in ("woman_owned_business", "for_profit_organization", "veteran_owned_business",
                              "minority_owned_business", "nonprofit_organization", "1862_land_grant_college",
                              "us_state_government", "foreign_owned")}
PLACE = {"recipient_country_code": "USA", "recipient_country_name": "UNITED STATES", "recipient_state_code": "VA",
         "recipient_state_name": "VIRGINIA", "recipient_city_name": "FAIRFAX", "recipient_county_name": "FAIRFAX",
         "prime_award_transaction_recipient_state_fips_code": "51",
         "prime_award_transaction_recipient_county_fips_code": "51059",
         "prime_award_transaction_recipient_cd_current": "VA-11", "recipient_zip_4_code": "220301234",
         "recipient_address_line_1": "1 MAIN ST",
         "primary_place_of_performance_country_code": "USA",
         "primary_place_of_performance_country_name": "UNITED STATES",
         "primary_place_of_performance_state_code": "VA", "primary_place_of_performance_state_name": "VIRGINIA",
         "primary_place_of_performance_city_name": "FAIRFAX", "primary_place_of_performance_county_name": "FAIRFAX",
         "prime_award_transaction_place_of_performance_state_fips_code": "51",
         "prime_award_transaction_place_of_performance_county_fips_code": "51059",
         "prime_award_transaction_place_of_performance_cd_current": "VA-11",
         "primary_place_of_performance_zip_4": "22030"}
ACME = {"recipient_name": "ACME CORPORATION", "recipient_name_raw": "ACME CORP", "recipient_uei": "UEIACME00001",
        "recipient_duns": "123456789", "recipient_parent_uei": "UEIPARENT001", "recipient_parent_duns": "987654321",
        "recipient_parent_name": "ACME HOLDINGS INC", "recipient_parent_name_raw": "ACME HOLDINGS"}


def _tx(key, txkey, date, mod, amount, **kw):
    row = {"contract_award_unique_key": key, "contract_transaction_unique_key": txkey, "action_date": date,
           "modification_number": mod, "federal_action_obligation": amount,
           "base_and_exercised_options_value": amount, "base_and_all_options_value": amount * 2,
           "last_modified_date": dt.datetime(2021, 3, 2, 8, 30), "action_type_code": "A", "action_type": "NEW",
           **ARMY, **FLAGS_OFF, **PLACE, **ACME}
    row.update(kw)
    return row


ORDER = dict(award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER", award_id_piid="DO1",
             parent_award_id_piid="IDV1", parent_award_agency_id="9700", parent_award_agency_name="DEPT OF DEFENSE",
             prime_award_base_transaction_description="BASE DESC", product_or_service_code="R499",
             product_or_service_code_description="SUPPORT- PROFESSIONAL: OTHER", naics_code="541512",
             naics_description="COMPUTER SYSTEMS DESIGN SERVICES")


def _rows():
    return [
        # The order: the base, then two modifications on one day. Live's latest is P00002 (modification DESC); the
        # copy's own awards row is P00001 (the fixture picks it on purpose).
        _tx(DO1, "TX-DO1-0", "2020-01-10", "0", 100, transaction_description="BASE DESC",
            period_of_performance_start_date="2020-01-15", highly_compensated_officer_1_name="JANE ROE",
            highly_compensated_officer_1_amount=250000, highly_compensated_officer_2_name="JOHN DOE",
            highly_compensated_officer_2_amount=200000, **ORDER),
        _tx(DO1, "TX-DO1-2", "2021-03-01", "P00002", 50, transaction_description="MOD 2", solicitation_identifier="S2",
            period_of_performance_start_date="2021-03-01", period_of_performance_current_end_date="2024-09-30",
            period_of_performance_potential_end_date="2025-09-30", woman_owned_business="t",
            for_profit_organization="t", contracting_officers_determination_of_business_size_code="S",
            domestic_or_foreign_entity_code="A", small_business_competitiveness_demonstration_program="f",
            number_of_offers_received=3, extent_competed_code="A", extent_competed="FULL AND OPEN COMPETITION",
            **ORDER),
        _tx(DO1, "TX-DO1-1", "2021-03-01", "P00001", 25, transaction_description="MOD 1", solicitation_identifier="S1",
            **ORDER),
        # The parent IDV (an IDC, IDIQ), awarded by DoD's own sub-tier code.
        _tx(IDV1, "TX-IDV1-0", "2019-05-01", "0", 0, award_or_idv_flag="IDV", award_id_piid="IDV1",
            idv_type_code="B", idv_type="IDC", type_of_idc_code="B",
            type_of_idc="INDEFINITE DELIVERY / INDEFINITE QUANTITY", multiple_or_single_award_idv="MULTIPLE AWARD",
            awarding_sub_agency_code="9700", awarding_sub_agency_name="DEPT OF DEFENSE",
            ordering_period_end_date="2029-04-30", period_of_performance_start_date="2019-05-01",
            transaction_description="IDV BASE", prime_award_base_transaction_description="IDV BASE",
            product_or_service_code="R499", naics_code="541512", base_and_exercised_options_value=None),
        # A VA definitive contract whose recipient has only a DUNS.
        _tx(C2, "TX-C2-0", "2022-06-01", "0", 10, award_or_idv_flag="AWARD", award_type_code="D",
            award_type="DEFINITIVE CONTRACT", award_id_piid="C2", awarding_sub_agency_code="3600",
            funding_sub_agency_code="3600", transaction_description="VA WORK",
            prime_award_base_transaction_description="VA WORK", recipient_uei=None, recipient_parent_uei=None,
            recipient_parent_duns=None, product_or_service_code="Q201", naics_code="621111"),
        # An order under an IDV the copy does not hold (all its actions before FY2008, say).
        _tx(ORPHAN, "TX-DO9-0", "2022-01-01", "0", 5, award_or_idv_flag="AWARD", award_type_code="C",
            award_type="DELIVERY ORDER", award_id_piid="DO9", parent_award_id_piid="OLDIDV",
            parent_award_agency_id="9700", transaction_description="X", prime_award_base_transaction_description="X"),
    ]


AWARD_ROWS = ("TX-DO1-1", "TX-IDV1-0", "TX-C2-0", "TX-DO9-0")
EXTRA = ["contract_award_unique_key", "federal_action_obligation", "base_and_exercised_options_value",
         "base_and_all_options_value", "period_of_performance_start_date", "action_type_code", "action_type",
         "awarding_agency_code", "initial_report_date"]

PSC_REF = [
    {"code": "Service", "description": "", "ancestors": [], "level": 0, "count": 5},
    {"code": "Product", "description": "", "ancestors": [], "level": 0, "count": 3},  # nothing listed: unproven
    {"code": "R", "description": "SUPPORT SVCS (PROF, ADMIN, MGMT)", "ancestors": ["Service"], "level": 1, "count": 2},
    {"code": "R4", "description": "PROFESSIONAL SERVICES", "ancestors": ["Service", "R"], "level": 2, "count": 1},
    {"code": "R499", "description": "SUPPORT- PROFESSIONAL: OTHER", "ancestors": ["Service", "R", "R4"], "level": 3},
    {"code": "Q", "description": "MEDICAL SERVICES", "ancestors": ["Service"], "level": 1, "count": 0},
    {"code": "Q201", "description": "MEDICAL- GENERAL HEALTH CARE", "ancestors": ["Service", "Q", "Q2"], "level": 3},
]
NAICS_REF = [
    {"code": "54", "description": "Professional, Scientific, and Technical Services", "level": 2, "count": 1},
    {"code": "5415", "description": "Computer Systems Design and Related Services", "level": 4, "count": 1},
    {"code": "541512", "description": "Computer Systems Design Services", "level": 6},
    {"code": "62", "description": "Health Care and Social Assistance", "level": 2, "count": 2},  # one 6-digit listed
    {"code": "621111", "description": "Offices of Physicians (except Mental Health Specialists)", "level": 6},
]


def _agency(i, top, code, abbr, sub, sub_abbr, sub_code, flag, top_id):
    return {"id": i, "toptier_flag": flag, "toptier_code": code, "toptier_abbreviation": abbr, "toptier_name": top,
            "subtier_name": sub, "subtier_abbreviation": sub_abbr, "subtier_code": sub_code,
            "toptier_agency_id": top_id, "seen_as": ["awarding", "funding"]}


AGENCIES = {
    "complete": True, "complete_kinds": ["awarding", "funding"], "toptier_ids_verified": True,
    "rows": [_agency(1173, "Department of Defense", "097", "DOD", "Department of Defense", "DOD", "9700", True, 126),
             _agency(1188, "Department of Defense", "097", "DOD", "Department of the Army", "USA", "2100", False, 126),
             _agency(561, "Department of Veterans Affairs", "036", "VA", "Department of Veterans Affairs", "VA",
                     "3600", True, 37)],
    "id_by_subtier_code": {"9700": 1173, "2100": 1188, "3600": 561},
    "subtier_codes_by_toptier": {"097": {"DEPARTMENT OF DEFENSE": ["9700"], "DEPARTMENT OF THE ARMY": ["2100"]},
                                 "036": {"DEPARTMENT OF VETERANS AFFAIRS": ["3600"]}},
}


def _build(tmp, server):
    base = tmp / "base-test"
    base.mkdir()
    cols = list(dict.fromkeys([*EXTRA, *server.AWARD_DETAIL_COLS]))
    cols = [c for c in cols if c not in ("award_first_action_date", "award_base_start_date")]
    con = duckdb.connect(str(base / "copy.duckdb"))
    con.execute("CREATE TABLE tx (" + ", ".join(f'"{c}" {_type(c)}' for c in cols) + ")")
    for r in _rows():
        con.execute(f"INSERT INTO tx ({', '.join(chr(34) + c + chr(34) for c in r)}) VALUES "
                    f"({', '.join('?' * len(r))})", list(r.values()))
    keys = ", ".join(f"'{k}'" for k in AWARD_ROWS)
    con.execute(f"""CREATE TABLE awards AS
        SELECT t.*, p.award_first_action_date, p.award_transaction_count, p.award_sum_obligation,
               p.award_base_start_date, p.award_has_base, p.award_rowid
        FROM tx t JOIN (
          SELECT contract_award_unique_key, min(action_date) AS award_first_action_date,
                 count(*) AS award_transaction_count, sum(federal_action_obligation) AS award_sum_obligation,
                 arg_min(period_of_performance_start_date, action_date) AS award_base_start_date,
                 arg_min(modification_number, action_date) = '0' AS award_has_base,
                 row_number() OVER (ORDER BY contract_award_unique_key) AS award_rowid
          FROM tx GROUP BY contract_award_unique_key) p USING (contract_award_unique_key)
        WHERE t.contract_transaction_unique_key IN ({keys})""")
    con.close()
    (base / "base.json").write_text(json.dumps({"source_files": [
        f"FY2026_All_Contracts_Full_{SOURCE_DAY:%Y%m%d}.duckdb"]}))
    db = sqlite3.connect(str(base / "fts.sqlite"))
    db.execute("""CREATE VIRTUAL TABLE award_text USING fts5(recipient_name, naics_description, psc_description,
                  psc_code, description, tx_descriptions, recipient_ids, detail=full)""")
    db.commit()
    db.close()
    ref = tmp / "ref"
    ref.mkdir()
    (ref / "toptier_agencies.json").write_text(json.dumps([
        {"agency_id": 1173, "toptier_code": "097", "abbreviation": "DOD", "agency_name": "Department of Defense",
         "agency_slug": "department-of-defense"}]))
    (ref / "psc.json").write_text(json.dumps(PSC_REF))
    (ref / "naics.json").write_text(json.dumps(NAICS_REF))
    (ref / "agencies.json").write_text(json.dumps(AGENCIES))
    (tmp / "manifest.json").write_text(json.dumps({
        "base": "base-test", "data_date": str(TODAY), "last_updated": TODAY.strftime("%m/%d/%Y"),
        "coverage_start": "2007-10-01", "coverage_end": str(TODAY), "complete": True}))


ACCOUNT = {"total_account_outlay": 12.0, "total_account_obligation": 150.0,
           "account_outlays_by_defc": [{"code": "Q", "amount": 12.0}],
           "account_obligations_by_defc": [{"code": "Q", "amount": 150.0}], "total_outlay": 12.0}


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("detail")
    os.environ["USASPENDING_COPY_DIR"] = str(tmp)
    os.environ["USASPENDING_COPY_WARM"] = "0"
    os.environ["USASPENDING_COPY_THREADS"] = "1"
    os.environ["USASPENDING_COPY_MEMORY"] = "256MB"
    os.environ["USASPENDING_COPY_INEXACT"] = ""
    import server
    server = importlib.reload(server)
    _build(tmp, server)
    server.SNAP.refresh()
    return server


@pytest.fixture
def on(srv, monkeypatch):
    """File C and the subaward copy on (stubbed), DoD with a published DABS submission, VA without."""
    monkeypatch.setattr(srv.fc, "enabled", lambda: True)
    monkeypatch.setattr(srv.sa, "enabled", lambda: True)
    monkeypatch.setattr(srv.fc, "account_details", lambda *a: dict(ACCOUNT))
    monkeypatch.setattr(srv.sa, "detail_fields", lambda *a: {"subaward_count": 2, "total_subaward_amount": 30.0})
    monkeypatch.setattr(srv.fc, "published_toptiers", lambda: ({"097"}, {"DEPARTMENT OF DEFENSE"}))
    srv._ref_tables.clear()
    srv.ad._REF.clear()
    return srv


def ask(srv, award_id):
    srv.SNAP.loaded_at = 0
    srv._CACHE.clear()
    return srv._answer_sync("GET", f"/api/v2/awards/{award_id}/", {}, {})


def _hash(prefix, value, level):
    return f"{uuid.UUID(hashlib.md5(f'{prefix}-{value}'.upper().encode()).hexdigest())}-{level}"


def test_delivery_order_exact(on):
    a = ask(on, DO1)["answer"]
    assert (a["category"], a["type"], a["type_description"], a["piid"]) == ("contract", "C", "DELIVERY ORDER", "DO1")
    # Sums of every transaction; the earliest gives the signing date, description and start date.
    assert (a["total_obligation"], a["base_exercised_options"], a["base_and_all_options"]) == (175.0, 175.0, 350.0)
    assert (a["date_signed"], a["description"]) == ("2020-01-10", "BASE DESC")
    assert a["period_of_performance"] == {"start_date": "2020-01-15", "end_date": "2024-09-30",
                                          "last_modified_date": "2021-03-02",
                                          "potential_end_date": "2025-09-30 00:00:00"}
    # Live's latest is P00002 (same day as P00001, modification DESC), not the copy's awards row.
    c = a["latest_transaction_contract_data"]
    assert (c["solicitation_identifier"], c["number_of_offers_received"], c["small_business_competitive"]) == (
        "S2", "3", False)
    assert (c["extent_competed"], c["extent_competed_description"]) == ("A", "FULL AND OPEN COMPETITION")
    # Officers: the latest transaction that names them (the base).
    assert a["executive_details"]["officers"][:3] == [{"name": "JANE ROE", "amount": 250000.0},
                                                       {"name": "JOHN DOE", "amount": 200000.0},
                                                       {"name": None, "amount": None}]
    r = a["recipient"]
    assert r["recipient_name"] == "ACME CORP" and r["parent_recipient_name"] == "ACME HOLDINGS"  # FPDS's own names
    assert r["recipient_hash"] == _hash("uei", "UEIACME00001", "C")
    assert r["parent_recipient_hash"] == _hash("uei", "UEIPARENT001", "P")
    assert r["business_categories"] == ["Category Business", "Small Business", "Special Designations",
                                        "U.S.-Owned Business", "Woman Owned Business"]
    assert r["location"] == {
        "location_country_code": "USA", "country_name": "UNITED STATES", "state_code": "VA", "state_name": "VIRGINIA",
        "city_name": "FAIRFAX", "county_code": "059", "county_name": "FAIRFAX", "address_line1": "1 MAIN ST",
        "address_line2": None, "address_line3": None, "congressional_code": "11", "zip4": "1234", "zip5": "22030",
        "foreign_postal_code": None, "foreign_province": None}
    pop = a["place_of_performance"]
    assert (pop["zip5"], pop["zip4"], pop["county_code"], pop["congressional_code"]) == ("22030", None, "059", "11")
    army = {"id": 1188, "has_agency_page": True,
            "toptier_agency": {"name": "Department of Defense", "code": "097", "abbreviation": "DOD",
                               "slug": "department-of-defense"},
            "subtier_agency": {"name": "Department of the Army", "code": "2100", "abbreviation": "USA"},
            "office_agency_name": "W6QK ACC-APG"}
    assert a["awarding_agency"] == army and a["funding_agency"] == army
    assert a["parent_award"] == {
        "agency_id": 1173, "agency_name": "Department of Defense", "agency_slug": "department-of-defense",
        "sub_agency_id": "9700", "sub_agency_name": "Department of Defense", "award_id": None,
        "generated_unique_award_id": IDV1, "idv_type_description": "IDC",
        "multiple_or_single_aw_desc": "MULTIPLE AWARD", "piid": "IDV1",
        "type_of_idc_description": "INDEFINITE DELIVERY / INDEFINITE QUANTITY"}
    assert a["psc_hierarchy"] == {"toptier_code": {"code": "R", "description": "SUPPORT SVCS (PROF, ADMIN, MGMT)"},
                                  "midtier_code": {"code": "R4", "description": "PROFESSIONAL SERVICES"},
                                  "subtier_code": {},
                                  "base_code": {"code": "R499", "description": "SUPPORT- PROFESSIONAL: OTHER"}}
    assert a["naics_hierarchy"]["midtier_code"] == {"code": "5415",
                                                    "description": "Computer Systems Design and Related Services"}
    assert (a["subaward_count"], a["total_subaward_amount"]) == (2, 30.0)
    assert {k: a[k] for k in ACCOUNT} == ACCOUNT
    assert list(a)[-1] == "total_outlay" and a["id"] is None


def test_idv_exact(on):
    a = ask(on, IDV1)["answer"]
    assert (a["category"], a["type"], a["type_description"]) == (
        "idv", "IDV_B_B", "INDEFINITE DELIVERY / INDEFINITE QUANTITY")
    assert a["parent_award"] is None  # no parent PIID
    assert a["period_of_performance"]["end_date"] == "2029-04-30"  # the ordering period's end
    assert a["base_exercised_options"] is None  # every value null: SQL SUM is null
    assert a["awarding_agency"]["subtier_agency"] == {"name": "Department of Defense", "code": "9700",
                                                      "abbreviation": "DOD"}


def test_parts_that_pass(on, monkeypatch):
    assert ask(on, C2) == {"pass": "recipient_duns_only"}
    assert ask(on, ORPHAN) == {"pass": "parent_idv_not_in_copy"}
    assert ask(on, "CONT_AWD_NOPE_9700_-NONE-_-NONE-") == {"pass": "award_not_in_copy"}
    with pytest.raises(on.Pass, match="award_id_form"):
        on.ad.answer("ASST_NON_X_1")
    monkeypatch.setattr(on.ad, "recipient_hash", lambda *a: None)
    assert ask(on, C2) == {"pass": "naics_reference_incomplete"}  # sector 62 lists one of its two 6-digit codes


def test_research_psc_parents_from_the_whole_table(on, monkeypatch, tmp_path):
    # R&D codes need the "A" and 3-character rows, which no filter tree answer lists: psc.json "table" has them once
    # R&D's count is matched (ref_snapshot.snap_psc, here against tests/fake_psc_live.py); the rows then answer
    # fetch_psc_hierarchy exactly, and a row the table lacks is proven absent.
    import fake_psc_live as F
    import ref_snapshot as rs
    live = F.FakePSC(F.sample_table())

    class Http(rs.Http):
        def call(self, method, path, body):
            self.requests += 1
            return live(method, path, body)
    psc = rs.snap_psc(Http(str(tmp_path / "_cache")), str(tmp_path), [])
    monkeypatch.setitem(on.SNAP.ref_meta, "psc", psc)
    node = lambda c: {"code": c, "description": dict(F.sample_table())[c]}  # noqa: E731
    assert on.ad.psc_hierarchy("AJ11") == {"toptier_code": node("A"), "midtier_code": node("AJ"),
                                           "subtier_code": node("AJ1"), "base_code": node("AJ11")}
    # AU skips the 3-character level: no AU1 row, so no subtier.
    assert on.ad.psc_hierarchy("AU11")["subtier_code"] == {}
    incomplete = dict(psc, table=dict(psc["table"], groups=dict(
        psc["table"]["groups"], **{"Research and Development": {"count": 19, "known": 18, "complete": False}})))
    monkeypatch.setitem(on.SNAP.ref_meta, "psc", incomplete)
    with pytest.raises(on.Pass, match="psc_research_parents"):
        on.ad.psc_hierarchy("AJ11")


def test_needs_both_copies(srv, monkeypatch):
    monkeypatch.setattr(srv.fc, "enabled", lambda: False)
    monkeypatch.setattr(srv.sa, "enabled", lambda: False)
    assert ask(srv, DO1) == {"pass": "award_detail_needs_file_c_and_subawards"}
    monkeypatch.setattr(srv.fc, "enabled", lambda: True)
    assert ask(srv, DO1) == {"pass": "award_detail_needs_subawards"}


def test_unproven_inputs_pass(on, monkeypatch):
    ad = on.ad
    with pytest.raises(on.Pass, match="psc_research_parents"):
        ad.psc_hierarchy("AJ11")
    with pytest.raises(on.Pass, match="psc_reference_incomplete"):
        ad.psc_hierarchy("5998")  # the Product group's count is not matched by the codes listed
    assert ad.psc_hierarchy("R4ZZ")["base_code"] == {}  # Service group complete: a code it lacks is not on live
    with pytest.raises(on.Pass, match="recipient_zip_form"):
        ad._zip("SW1A1AA", "GBR", "recipient")
    with pytest.raises(on.Pass, match="recipient_zip_form"):
        ad._zip("2203", "USA", "recipient")
    assert ad._zip(None, "GBR", "pop") == (None, None) and ad._zip("22030-1234", "USA", "pop") == ("22030", "1234")
    with pytest.raises(on.Pass, match="pop_county_unproven"):
        ad._county(None, None, "FAIRFAX", "pop")
    with pytest.raises(on.Pass, match="recipient_cd_unproven"):
        ad._cd(None, None, "USA", "recipient")
    assert ad._cd(None, None, "GBR", "recipient") is None
    with pytest.raises(on.Pass, match="parent_recipient_lookup_unproven"):
        ad.parent_hash(None, "UEIPARENT001", None)
    assert ad.recipient_hash("SOLO SHOP", None, None, None) == _hash("name", "SOLO SHOP", "R")
    with pytest.raises(on.Pass, match="agency_unknown_code"):
        ad.agency("1234", None)
    monkeypatch.setattr(on.fc, "published_toptiers", lambda: (_ for _ in ()).throw(on.Pass("filec_snapshot_old")))
    assert ask(on, DO1) == {"pass": "filec_snapshot_old"}


def test_transaction_order_ties():
    import award_detail as ad
    import filec
    import server
    ad.srv = server
    server.fc = filec

    def t(key, day, mod):
        return {"contract_transaction_unique_key": key, "action_date": day, "modification_number": mod}
    rows = [t("K0", "2020-01-01", "0"), t("K2", "2021-01-01", "P00002"), t("K1", "2021-01-01", "P00001")]
    assert ad.pick(rows, latest=True)["contract_transaction_unique_key"] == "K2"
    assert ad.pick(rows, latest=False)["contract_transaction_unique_key"] == "K0"
    # Case: C puts "B01" before "a01", a locale collation "a01" first.
    with pytest.raises(Exception, match="tx_order_unproven"):
        ad.pick([t("A", "2021-01-01", "a01"), t("B", "2021-01-01", "B01")], latest=True)
    assert ad.pick([t("A", "2021-01-01", "p00003"), t("B", "2021-01-01", "P00002")], latest=True)[
        "contract_transaction_unique_key"] == "A"  # the digits decide under either
    with pytest.raises(Exception, match="tx_order_unproven"):
        ad.pick([t("A", "2021-01-01", None), t("B", "2021-01-01", "P00002")], latest=True)


def test_business_categories():
    import award_detail as ad

    def cats(**kw):
        row = {c: "f" for c in ad.BIZ_FLAGS.values()}
        row.update(kw)
        return ad.business_categories(row)
    assert cats() == []
    assert cats(contracting_officers_determination_of_business_size_code="O") == [
        "Category Business", "Not Designated a Small Business"]
    assert cats(**{"1862_land_grant_college": "t"}) == ["Higher Education", "Higher Education (Public)"]
    assert cats(us_state_government="t") == ["Government", "U.S. Regional/State Government"]
    assert cats(service_disabled_veteran_owned_business="t", small_disadvantaged_business="t") == [
        "Category Business", "Service Disabled Veteran Owned Business", "Small Business",
        "Small Disadvantaged Business", "Special Designations", "Veteran Owned Business"]
    assert cats(domestic_or_foreign_entity_code="D", foundation="t") == [
        "Foreign Owned", "Foundation", "Nonprofit Organization", "Special Designations"]


def test_lenient_leaves_unproven_parts_null(srv, monkeypatch):
    monkeypatch.setattr(srv, "INEXACT", {"award_detail"})
    monkeypatch.setattr(srv.fc, "DB_PATH", "")
    monkeypatch.setattr(srv.sa, "DB_PATH", "")
    a = ask(srv, C2)["answer"]
    assert a["recipient"]["recipient_hash"] is None and a["naics_hierarchy"] == {}
    assert a["subaward_count"] is None and a["total_account_obligation"] is None
    assert a["awarding_agency"]["has_agency_page"] is False  # no DABS list: the toptier reference decides
