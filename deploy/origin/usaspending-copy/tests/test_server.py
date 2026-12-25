"""Copy service tests on a tiny fixture copy (same table and column names as load.py builds).

    pip install duckdb starlette httpx pytest && python -m pytest deploy/origin/usaspending-copy/tests
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import os
import re
import sqlite3
import sys
import threading
import time

import duckdb
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

TODAY = dt.date.today()
RECENT = TODAY - dt.timedelta(days=30)

DATE_COLS = {"action_date", "period_of_performance_start_date", "period_of_performance_current_end_date",
             "period_of_performance_potential_end_date", "ordering_period_end_date", "award_first_action_date",
             "award_base_start_date", "initial_report_date"}
MONEY_COLS = {"federal_action_obligation", "total_dollars_obligated", "total_outlayed_amount_for_overall_award",
              "current_total_value_of_award", "potential_total_value_of_award",
              "base_and_exercised_options_value", "base_and_all_options_value",
              *(f"highly_compensated_officer_{i}_amount" for i in range(1, 6))}
EXTRA_COLS = ["contract_award_unique_key", "contract_transaction_unique_key", "action_date", "federal_action_obligation",
              "modification_number", "transaction_description", "action_type_code", "action_type",
              "awarding_agency_code", "funding_agency_code", "period_of_performance_start_date",
              "base_and_exercised_options_value", "base_and_all_options_value", "initial_report_date",
              "treasury_accounts_funding_this_award"]
# The base's oldest source file (base.json): records first reported after it may sit beside deleted ones.
SOURCE_DAY = TODAY - dt.timedelta(days=10)


def _columns(server) -> list[str]:
    cols = list(dict.fromkeys([*EXTRA_COLS, *server.AWARD_DETAIL_COLS]))
    return [c for c in cols if c not in ("award_first_action_date", "award_base_start_date")]


def _type(c: str) -> str:
    if c in DATE_COLS:
        return "DATE"
    if c in MONEY_COLS:
        return "DECIMAL(18,2)"
    if c == "last_modified_date":
        return "TIMESTAMP"
    return "VARCHAR"


def _tx(key, txkey, date, amount, **kw):
    row = {"contract_award_unique_key": key, "contract_transaction_unique_key": txkey, "action_date": date,
           "federal_action_obligation": amount, "modification_number": kw.pop("mod", "0"),
           "awarding_agency_name": "General Services Administration", "awarding_agency_code": "047",
           "awarding_sub_agency_name": "Federal Acquisition Service", "awarding_sub_agency_code": "4732",
           "funding_agency_name": "Department of Veterans Affairs", "funding_agency_code": "036",
           "funding_sub_agency_name": "Department of Veterans Affairs",
           "last_modified_date": dt.datetime(2026, 1, 1), "action_type_code": "A", "action_type": "NEW",
           "transaction_description": "fixture"}
    row.update(kw)
    return row


def _rows():
    rows = [
        # An IDV with two child orders and one child BPA with a call (grandchild).
        _tx("CONT_IDV_GS00Q14_4732", "T-IDV-0", "2015-01-05", 0, award_id_piid="GS00Q14", award_or_idv_flag="IDV",
            idv_type_code="B", idv_type="IDC", type_of_idc="INDEFINITE DELIVERY / INDEFINITE QUANTITY",
            type_of_idc_code="B", recipient_name="ACME CORP", recipient_uei="UEIACME00001",
            potential_total_value_of_award=1000, current_total_value_of_award=500,
            base_and_exercised_options_value=500, base_and_all_options_value=1000),
        _tx("CONT_AWD_TO1_4732_GS00Q14_4732", "T-TO1-0", "2007-02-01", 100, award_id_piid="TO1",
            prime_award_base_transaction_description="NEW ELEVATORS MAINTENANCE",
            base_and_exercised_options_value=150, base_and_all_options_value=250,
            award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER", parent_award_id_piid="GS00Q14",
            parent_award_agency_id="4732", recipient_name="ACME CORP", recipient_uei="UEIACME00001",
            recipient_parent_uei="UEIPARENT001", recipient_parent_name="ACME HOLDINGS",
            total_dollars_obligated=150, current_total_value_of_award=200, potential_total_value_of_award=300,
            product_or_service_code="R499", product_or_service_code_description="SUPPORT- PROFESSIONAL: OTHER",
            naics_code="541512", naics_description="Computer Systems Design Services"),
        _tx("CONT_AWD_TO1_4732_GS00Q14_4732", "T-TO1-1", str(RECENT), 50, mod="P00001", award_id_piid="TO1",
            prime_award_base_transaction_description="NEW ELEVATORS MAINTENANCE",
            base_and_exercised_options_value=50, base_and_all_options_value=50,
            transaction_description="BODY ARMOR VESTS AND SONAR-ARRAY REPAIRS",
            award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER", parent_award_id_piid="GS00Q14",
            parent_award_agency_id="4732", recipient_name="ACME CORP", recipient_uei="UEIACME00001",
            recipient_parent_uei="UEIPARENT001", recipient_parent_name="ACME HOLDINGS",
            total_dollars_obligated=150, current_total_value_of_award=200, potential_total_value_of_award=300,
            product_or_service_code="R499", product_or_service_code_description="SUPPORT- PROFESSIONAL: OTHER",
            naics_code="541512", naics_description="Computer Systems Design Services",
            primary_place_of_performance_state_code="VA", primary_place_of_performance_state_name="VIRGINIA",
            primary_place_of_performance_country_code="USA", primary_place_of_performance_country_name="UNITED STATES"),
        # TO2's award-level bulk columns are stale (as for N6523623F3039 in the 2026-12-19 audit): USAspending
        # reports the sums of its transactions (25 obligated, 40 exercised, 60 all options), not these.
        _tx("CONT_AWD_TO2_4732_GS00Q14_4732", "T-TO2-0", str(RECENT), 25, award_id_piid="TO2",
            award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER", parent_award_id_piid="GS00Q14",
            parent_award_agency_id="4732", recipient_name="BETA LLC", recipient_uei="UEIBETA00001",
            total_dollars_obligated=9025, current_total_value_of_award=9040, potential_total_value_of_award=9060,
            base_and_exercised_options_value=40, base_and_all_options_value=60,
            product_or_service_code="D302", product_or_service_code_description="IT AND TELECOM- SYSTEMS DEVELOPMENT",
            naics_code="541511", naics_description="Custom Computer Programming Services",
            primary_place_of_performance_state_code="MD", primary_place_of_performance_state_name="MARYLAND",
            primary_place_of_performance_country_code="USA", primary_place_of_performance_country_name="UNITED STATES"),
        # Moved to another agency code after it was awarded: its key and its calls keep the first one (4732).
        _tx("CONT_IDV_BPA1_4732", "T-BPA-0", "2020-01-01", 0, award_id_piid="BPA1", award_or_idv_flag="IDV",
            awarding_sub_agency_code="4730",
            idv_type_code="E", idv_type="BPA", parent_award_id_piid="GS00Q14", parent_award_agency_id="4732",
            recipient_name="BETA LLC", recipient_uei="UEIBETA00001"),
        _tx("CONT_AWD_CALL1_4732_BPA1_4732", "T-CALL-0", str(RECENT), 10, award_id_piid="CALL1",
            prime_award_base_transaction_description="FAC_ELEVATOR MAINTENANCE",
            award_or_idv_flag="AWARD", award_type_code="A", award_type="BPA CALL", parent_award_id_piid="BPA1",
            parent_award_agency_id="4732", recipient_name="BETA LLC", recipient_uei="UEIBETA00001",
            total_dollars_obligated=10, current_total_value_of_award=11, potential_total_value_of_award=12,
            base_and_exercised_options_value=11, base_and_all_options_value=12),
        # Same PIID under another agency: not a child.
        _tx("CONT_AWD_TO9_9700_GS00Q14_9700", "T-TO9-0", str(RECENT), 999, award_id_piid="TO9",
            award_or_idv_flag="AWARD", award_type_code="C", parent_award_id_piid="GS00Q14",
            parent_award_agency_id="9700", recipient_name="GAMMA INC", recipient_uei="UEIGAMMA0001",
            total_dollars_obligated=999, awarding_agency_name="Department of Defense", awarding_agency_code="097",
            awarding_sub_agency_name="Department of the Army", awarding_sub_agency_code="2100"),
    ]
    return rows


def _build(tmp, server, rows=None):
    base = tmp / "base-test"
    base.mkdir()
    cols = _columns(server)
    con = duckdb.connect(str(base / "copy.duckdb"))
    con.execute("CREATE TABLE tx (" + ", ".join(f'"{c}" {_type(c)}' for c in cols) + ")")
    for r in rows or _rows():
        con.execute(f"INSERT INTO tx ({', '.join(chr(34) + c + chr(34) for c in r)}) VALUES "
                    f"({', '.join('?' * len(r))})", list(r.values()))
    con.execute("""CREATE TABLE awards AS
        SELECT t.*, p.award_first_action_date, p.award_transaction_count, p.award_sum_obligation,
               p.award_base_start_date, p.award_has_base, p.award_rowid
        FROM tx t JOIN (
          SELECT arg_max(rowid, action_date) AS rid, min(action_date) AS award_first_action_date,
                 count(*) AS award_transaction_count, sum(federal_action_obligation) AS award_sum_obligation,
                 arg_min(period_of_performance_start_date, action_date) AS award_base_start_date,
                 arg_min(modification_number, action_date) = '0' AS award_has_base,
                 row_number() OVER (ORDER BY contract_award_unique_key) AS award_rowid
          FROM tx GROUP BY contract_award_unique_key) p ON t.rowid = p.rid""")
    con.close()
    (base / "base.json").write_text(json.dumps({"source_files": [
        f"FY2026_All_Contracts_Full_{SOURCE_DAY:%Y%m%d}.duckdb",
        f"All_PrimeTransactions_{SOURCE_DAY + dt.timedelta(days=2)}_H15M47S44341011.duckdb"]}))
    db = sqlite3.connect(str(base / "fts.sqlite"))
    db.execute("""CREATE VIRTUAL TABLE award_text USING fts5(recipient_name, naics_description, psc_description,
                  psc_code, description, tx_descriptions, recipient_ids, detail=full)""")
    con = duckdb.connect(str(base / "copy.duckdb"), read_only=True)
    # The columns load.py indexes (FTS_ROWS_SQL).
    for rid, name, naics, psc_desc, psc, descs, uei, puei, desc in con.execute(
            "SELECT award_rowid, recipient_name, naics_description, product_or_service_code_description, "
            "product_or_service_code, (SELECT string_agg(DISTINCT t.transaction_description, ' ¶ ') FROM tx t "
            "WHERE t.contract_award_unique_key = a.contract_award_unique_key), recipient_uei, recipient_parent_uei, "
            "prime_award_base_transaction_description FROM awards a").fetchall():
        db.execute("INSERT INTO award_text(rowid, recipient_name, naics_description, psc_description, psc_code, "
                   "description, tx_descriptions, recipient_ids) VALUES (?,?,?,?,?,?,?,?)",
                   (rid, name, naics, psc_desc, psc, desc, descs, " ".join(x for x in (uei, puei) if x)))
    con.close()
    db.commit()
    db.close()
    (tmp / "ref").mkdir()
    (tmp / "ref" / "toptier_agencies.json").write_text(json.dumps([
        {"agency_id": 614, "toptier_code": "047", "abbreviation": "GSA", "agency_name": "General Services Administration",
         "agency_slug": "general-services-administration"},
        {"agency_id": 561, "toptier_code": "036", "abbreviation": "VA", "agency_name": "Department of Veterans Affairs",
         "agency_slug": "department-of-veterans-affairs"}]))
    _write_refs(tmp / "ref")
    (tmp / "manifest.json").write_text(json.dumps({
        "base": "base-test", "data_date": str(TODAY), "last_updated": TODAY.strftime("%m/%d/%Y"),
        "coverage_start": "2007-10-01", "coverage_end": str(TODAY), "complete": True}))


PSC_REF = [  # psc.json rows as ref_snapshot.py writes them (the PSC filter tree)
    {"code": "Service", "description": "", "ancestors": [], "level": 0},
    {"code": "R", "description": "SUPPORT SVCS (PROF, ADMIN, MGMT)", "ancestors": ["Service"], "level": 1},
    {"code": "R4", "description": "PROFESSIONAL SERVICES", "ancestors": ["Service", "R"], "level": 2},
    {"code": "R499", "description": "SUPPORT- PROFESSIONAL: OTHER", "ancestors": ["Service", "R", "R4"], "level": 3},
    {"code": "D302", "description": "IT AND TELECOM- SYSTEMS DEVELOPMENT", "ancestors": ["Service", "D", "D3"],
     "level": 3},
    {"code": "AC1", "description": "NATIONAL DEFENSE R&D SERVICES; DEPARTMENT OF DEFENSE - MILITARY; BASIC RESEARCH",
     "ancestors": ["Research and Development", "AC"], "level": 2},
    {"code": "AC11", "description": "NATIONAL DEFENSE R&D SVCS; DOD - MILITARY; BASIC RESEARCH",
     "ancestors": ["Research and Development", "AC", "AC1"], "level": 3},
]
NAICS_REF = [
    {"code": "54", "description": "Professional, Scientific, and Technical Services", "year_retired": None, "level": 2},
    {"code": "5415", "description": "Computer Systems Design and Related Services", "year_retired": None,
     "level": 4},
    {"code": "541512", "description": "Computer Systems Design Services", "year_retired": None, "level": 6},
    {"code": "541511", "description": "Custom Computer Programming Services", "year_retired": None, "level": 6},
    {"code": "541510", "description": "Computer Systems Design and Related Services", "year_retired": 2002,
     "level": 6},
    {"code": "541710", "description": "Research and Development in the Physical, Engineering, and Life Sciences",
     "year_retired": 2007, "level": 6},
    {"code": "541713", "description": "Research and Development in Nanotechnology", "year_retired": None, "level": 6},
]


def _agency_row(i, top, top_code, top_abbr, sub, sub_abbr, flag, seen):
    return {"id": i, "toptier_flag": flag, "toptier_code": top_code, "toptier_abbreviation": top_abbr,
            "toptier_name": top, "subtier_name": sub, "subtier_abbreviation": sub_abbr, "subtier_code": None,
            "seen_as": seen}


AGENCY_REF = {"complete": True, "complete_kinds": ["awarding", "funding"], "rows": [
    _agency_row(1173, "Department of Defense", "097", "DOD", "Department of Defense", "DOD", True,
                ["awarding", "funding"]),
    _agency_row(1188, "Department of Defense", "097", "DOD", "Department of the Army", "USA", False,
                ["awarding", "funding"]),
    _agency_row(561, "Department of Veterans Affairs", "036", "VA", "Department of Veterans Affairs", "VA", True,
                ["funding"]),
    _agency_row(614, "General Services Administration", "047", "GSA", "General Services Administration", "GSA",
                True, ["awarding", "funding"]),
    _agency_row(633, "General Services Administration", "047", "GSA", "Federal Acquisition Service", "FAS", False,
                ["awarding"]),
]}


def _write_refs(ref):
    (ref / "psc.json").write_text(json.dumps(PSC_REF))
    (ref / "naics.json").write_text(json.dumps(NAICS_REF))
    (ref / "agencies.json").write_text(json.dumps(AGENCY_REF))


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("copy")
    os.environ["USASPENDING_COPY_DIR"] = str(tmp)
    os.environ["USASPENDING_COPY_WARM"] = "0"
    os.environ["USASPENDING_COPY_THREADS"] = "1"
    os.environ["USASPENDING_COPY_MEMORY"] = "256MB"
    # The approximate recipient, award detail and IDV amounts answers are still tested here; production passes them.
    os.environ["USASPENDING_COPY_INEXACT"] = "award_detail,recipients,idv_amounts,contracts_only"
    import server
    server = importlib.reload(server)
    _build(tmp, server)
    server.SNAP.refresh()
    return server


def ask(srv, method, path, body=None, params=None):
    srv.SNAP.loaded_at = 0
    return srv._answer_sync(method, path, params or {}, body or {})


def warm(srv):
    srv.SNAP.refresh()
    srv._warm_start()
    for _ in range(200):
        if srv._WARM["state"] in ("ready", "failed"):
            break
        time.sleep(0.05)
    assert srv._WARM["state"] == "ready", srv._WARM


def test_query_seconds_default():
    import server
    assert server.QUERY_SECONDS == float(os.environ.get("USASPENDING_COPY_QUERY_SECONDS", "6"))


def test_idv_amounts(srv):
    r = ask(srv, "GET", "/api/v2/idvs/amounts/CONT_IDV_GS00Q14_4732/")
    a = r["answer"]
    assert list(a)[:4] == ["award_id", "generated_unique_award_id", "child_idv_count", "child_award_count"]
    assert a["award_id"] is None and a["child_idv_count"] == 1 and a["child_award_count"] == 2
    assert a["child_award_total_obligation"] == 175.0  # the other agency's TO9 is not a child
    assert a["child_award_base_exercised_options_val"] == 240.0
    assert a["child_award_base_and_all_options_value"] == 360.0
    assert a["grandchild_award_count"] == 1 and a["grandchild_award_total_obligation"] == 10.0
    assert a["child_award_total_outlay"] is None and a["child_account_obligations_by_defc"] == []
    assert ask(srv, "GET", "/api/v2/idvs/amounts/CONT_IDV_NOPE_4732/") == {"pass": "idv_not_in_copy"}
    assert ask(srv, "GET", "/api/v2/idvs/amounts/123/") == {"pass": "idv_id_form"}


def test_recipients_and_warm(srv):
    srv._WARM.update(key=None, state="idle", data={})
    assert ask(srv, "POST", "/api/v2/recipient/", {"award_type": "contracts"}) == {"pass": "warming"}
    warm(srv)
    a = ask(srv, "POST", "/api/v2/recipient/", {"award_type": "contracts", "limit": 10, "page": 1,
                                                 "sort": "amount", "order": "desc"})["answer"]
    names = [(r["name"], r["recipient_level"], r["amount"]) for r in a["results"]]
    # Last 12 months only: ACME's 2007 action is outside the window.
    assert names[0] == ("GAMMA INC", "R", 999.0)
    assert ("ACME CORP", "C", 50.0) in names and ("ACME HOLDINGS", "P", 50.0) in names
    assert ("BETA LLC", "R", 35.0) in names
    assert set(a["results"][0]) == {"id", "duns", "uei", "name", "recipient_level", "amount"}
    assert a["results"][0]["id"].endswith("-R")
    assert a["page_metadata"]["total"] == 4 and a["page_metadata"]["hasNext"] is False
    kw = ask(srv, "POST", "/api/v2/recipient/", {"award_type": "contracts", "keyword": "acme"})["answer"]
    assert {r["recipient_level"] for r in kw["results"]} == {"C", "P"}
    page = ask(srv, "POST", "/api/v2/recipient/", {"award_type": "contracts", "limit": 1, "page": 2,
                                                    "sort": "name", "order": "asc"})["answer"]
    assert page["results"][0]["name"] == "ACME HOLDINGS" and page["page_metadata"]["hasNext"] is True
    assert ask(srv, "POST", "/api/v2/recipient/", {"award_type": "all"}) == {"pass": "recipient_award_type"}


def test_autocompletes(srv):
    def ac(kind, text, limit=10):
        body = {"search_text": text} if limit is None else {"search_text": text, "limit": limit}
        return ask(srv, "POST", f"/api/v2/autocomplete/{kind}/", body)
    # PSC: a 4-character code alone (any case); research and development codes ending in 0 sit under 3 characters
    # in the filter tree. Description searches pass (live returns them in table order, hidden rows included).
    assert ac("psc", "d302")["answer"] == {"results": [{"product_or_service_code": "D302",
                                                        "psc_description": "IT AND TELECOM- SYSTEMS DEVELOPMENT"}]}
    assert ac("psc", "AC10")["answer"]["results"][0]["psc_description"].endswith("BASIC RESEARCH")
    assert ac("psc", "professional") == {"pass": "psc_description_search"}
    assert ac("psc", "R49") == {"pass": "psc_description_search"}
    assert ac("psc", "AC1") == {"pass": "psc_description_search"}
    # NAICS: digits inside six-digit codes, other text inside descriptions; code order, retired codes in place.
    assert [r["naics"] for r in ac("naics", "5415")["answer"]["results"]] == ["541510", "541511", "541512"]
    assert ac("naics", "5415", 3)["answer"]["results"][0] == {
        "naics": "541510", "naics_description": "Computer Systems Design and Related Services", "year_retired": 2002}
    # No ORDER BY upstream: more matches than the limit leaves which rows live keeps open, so it passes.
    assert ac("naics", "5415", 2) == {"pass": "naics_cut"} and ac("naics", "54", 4) == {"pass": "naics_cut"}
    assert len(ac("naics", "54", 5)["answer"]["results"]) == 5
    assert ac("naics", "computer", 2) == {"pass": "naics_cut"}
    assert [r["naics"] for r in ac("naics", "research and")["answer"]["results"]] == ["541710", "541713"]
    assert ac("naics", "54")["answer"]["results"][0]["naics"] == "541510"  # 2- and 4-digit rows never
    assert ac("naics", "professional")["answer"] == {"results": []}  # only the 2-digit row says it
    # Agencies: sub-agency name or abbreviation, cited as awarding / funding; top tiers first, then by names.
    ag = ac("awarding_agency", "army")["answer"]
    assert [r["subtier_agency"]["name"] for r in ag["results"]] == ["Department of the Army"]
    assert ag["results"][0]["id"] == 1188 and ag["messages"] == srv.AGENCY_AC_MESSAGES
    va = ac("funding_agency", "veterans")["answer"]
    assert va["results"][0] == {"id": 561, "toptier_flag": True,
                                "toptier_agency": {"toptier_code": "036", "abbreviation": "VA",
                                                   "name": "Department of Veterans Affairs"},
                                "subtier_agency": {"abbreviation": "VA", "name": "Department of Veterans Affairs"}}
    assert ac("awarding_agency", "veterans")["answer"]["results"] == []  # VA is not cited as awarding here
    dep = [r["subtier_agency"]["name"] for r in ac("awarding_agency", "e")["answer"]["results"]]
    assert dep == ["Department of Defense", "General Services Administration", "Department of the Army",
                   "Federal Acquisition Service"]
    assert ac("awarding_agency", "fas")["answer"]["results"][0]["id"] == 633  # abbreviation
    # What live would reject, and non-ASCII text, pass.
    assert ac("naics", "5415", 0) == {"pass": "limit"} and ac("naics", "5415", 501) == {"pass": "limit"}
    assert ac("naics", "  ") == {"pass": "search_text"} and ac("naics", "caf\u00e9") == {"pass": "non_ascii_text"}
    assert ac("naics", "5415", None)["answer"]["results"]  # limit defaults to 10


def test_psc_autocomplete_from_the_table(srv, monkeypatch, tmp_path):
    # psc.json with "table" (ref_snapshot.snap_psc, here against tests/fake_psc_live.py): description searches
    # answer as live, exactly or not at all; a stale or unverified table passes them (codes in the tree still answer).
    import datetime as _dt
    import random
    import fake_psc_live as F
    import ref_snapshot as rs
    rows = F.sample_table()
    random.Random(4).shuffle(rows)
    live = F.FakePSC(rows)

    class Http(rs.Http):
        def call(self, method, path, body):
            self.requests += 1
            return live(method, path, body)
    psc = rs.snap_psc(Http(str(tmp_path / "_cache")), str(tmp_path), [])

    def use(table_changes=None):
        meta = dict(psc, table={**psc["table"], **(table_changes or {})})
        monkeypatch.setitem(srv.SNAP.ref, "psc", meta["rows"])
        monkeypatch.setitem(srv.SNAP.ref_meta, "psc", meta)
        monkeypatch.setattr(srv.SNAP, "loaded_at", time.monotonic() + 3600)  # no reload during the test
        srv._ref_tables.pop("psc4", None)
        srv._CACHE.clear()

    def ac(text, limit=10):
        return srv._answer_sync("POST", "/api/v2/autocomplete/psc/", {}, {"search_text": text, "limit": limit})
    use()
    for text in ("medical", "IT", "software", "D3", "construction", "fuel", "furniture", "research", "AJ"):
        assert ac(text) == {"answer": live.autocomplete(text, 10), "data_date": str(TODAY)}, text
    assert ac("7030")["answer"] == live.autocomplete("7030", 10)  # a product code (the old snapshot had none)
    assert ac("AU10")["answer"] == live.autocomplete("AU10", 10)  # a row no tree answer lists
    assert ac("zzqx")["answer"] == {"results": []}
    assert ac("office") == {"pass": "order_unknown"}
    old = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=srv.PSC_MAX_HOURS + 1)).isoformat()
    use({"checked_at": old})
    assert ac("medical") == {"pass": "psc_table_old"}
    assert ac("R425")["answer"]["results"][0]["product_or_service_code"] == "R425"  # from the tree
    use({"verified": False})
    assert ac("medical") == {"pass": "psc_table_unverified"}
    use({"rows": None})
    assert ac("medical") == {"pass": "psc_table_format"}


def test_reference_autocompletes_need_the_reference_files(srv, monkeypatch):
    monkeypatch.setattr(srv, "_ref_tables", {})
    monkeypatch.setattr(srv.SNAP, "ref", {})
    monkeypatch.setattr(srv.SNAP, "ref_meta", {})
    monkeypatch.setattr(srv.SNAP, "loaded_at", time.monotonic() + 3600)  # no reload during the test
    srv._CACHE.clear()
    for kind, text, why in (("psc", "R499", "no_psc_reference"), ("naics", "5415", "no_naics_reference"),
                            ("awarding_agency", "army", "no_agency_reference")):
        assert srv._answer_sync("POST", f"/api/v2/autocomplete/{kind}/", {}, {"search_text": text}) == {"pass": why}


def test_agency_autocomplete_needs_a_complete_sweep_and_a_safe_order(srv, monkeypatch):
    def ac(text):
        srv._CACHE.clear()
        return srv._answer_sync("POST", "/api/v2/autocomplete/awarding_agency/", {}, {"search_text": text})
    monkeypatch.setattr(srv.SNAP, "loaded_at", time.monotonic() + 3600)
    monkeypatch.setitem(srv.SNAP.ref_meta, "agencies", {**AGENCY_REF, "complete": False})
    assert ac("army") == {"pass": "no_agency_reference"}
    monkeypatch.setitem(srv.SNAP.ref_meta, "agencies", {**AGENCY_REF, "complete_kinds": ["funding"]})
    assert ac("army") == {"pass": "no_agency_reference"}
    monkeypatch.setitem(srv.SNAP.ref_meta, "agencies", AGENCY_REF)
    # "Air Force" / "Aircraft": glibc may skip the space and put AIRCRAFT first; C puts AIR FORCE first.
    rows = [_agency_row(1, "Department of Defense", "097", "DOD", "Air Force Unit", None, False, ["awarding"]),
            _agency_row(2, "Department of Defense", "097", "DOD", "Aircraft Unit", None, False, ["awarding"])]
    monkeypatch.setitem(srv.SNAP.ref, "agencies", rows)
    assert ac("unit") == {"pass": "agency_name_order"}
    assert ac("force")["answer"]["results"][0]["id"] == 1  # one row: nothing to order
    # FEMA sorts after every other agency (fema_sort), its own sub-tier first.
    rows = [_agency_row(10, "Federal Emergency Management Agency", "058", "FEMA", "Federal Emergency Management "
                        "Agency", "FEMA", True, ["awarding"]),
            _agency_row(11, "Federal Emergency Management Agency", "058", "FEMA", "Agency Office", None, False,
                        ["awarding"]),
            _agency_row(12, "Small Business Administration", "073", "SBA", "Small Business Agency Unit", None,
                        False, ["awarding"])]
    monkeypatch.setitem(srv.SNAP.ref, "agencies", rows)
    assert [r["id"] for r in ac("agency")["answer"]["results"]] == [12, 10, 11]
    assert srv._collation_safe("DEPARTMENT OF THE ARMY", "DEPARTMENT OF THE NAVY")
    assert not srv._collation_safe("AIR FORCE", "AIRCRAFT")
    assert srv._collation_safe("OFFICE", "OFFICE OF X") and not srv._collation_safe("OFFICE", "OFFICE.")


def test_toptier_agencies_from_a_fresh_snapshot(srv, monkeypatch):
    response = {"results": [{"agency_id": 614, "toptier_code": "047", "abbreviation": "GSA",
                             "agency_name": "General Services Administration", "obligated_amount": 1.5}]}
    path = "/api/v2/references/toptier_agencies/"
    monkeypatch.setattr(srv.SNAP, "loaded_at", time.monotonic() + 3600)

    def get(fetched, params=None):
        srv._CACHE.clear()
        monkeypatch.setattr(srv.SNAP, "toptier_api", None if fetched is None else
                            {"fetched_at": fetched.isoformat(), "response": response})
        return srv._answer_sync("GET", path, params, None)
    now = dt.datetime.now(dt.timezone.utc)
    assert get(now - dt.timedelta(hours=2))["answer"] == response
    assert get(now - dt.timedelta(hours=2), {"sort": "agency_name", "order": "asc"})["answer"] == response
    assert get(now - dt.timedelta(hours=30)) == {"pass": "toptier_snapshot_old"}
    assert get(None) == {"pass": "no_toptier_snapshot"}
    assert get(now, {"sort": "obligated_amount"}) == {"pass": "toptier_params"}
    assert srv._path_pattern("GET", path) == path


def test_autocomplete_recipient_matches_live_rules(srv):
    """Audit 2026-12-19: "HAMILTON BOOZ ALLEN" gave 0 names (live 8), a grant recipient gave 0 (live 1)."""
    def ac(text, limit=1):
        return ask(srv, "POST", "/api/v2/autocomplete/recipient/", {"search_text": text, "limit": limit})
    # Every word, in any order (live's match with operator AND), and a phrase with a partial last word.
    assert ac("corp acme")["answer"]["results"][0]["recipient_name"] == "ACME CORP"
    assert ac("acme co")["answer"]["results"][0]["recipient_name"] == "ACME CORP"
    # Fewer names than asked: live may also hold assistance recipients the copy lacks, so live answers.
    assert ac("acme", limit=5) == {"pass": "recipient_page_not_full"}
    # Nothing in the contracts copy is never an empty answer (a grant recipient, say): live answers.
    assert ac("pennsylvania department of human services") == {"pass": "recipient_not_in_copy"}
    # UEI / DUNS text: live matches those fields too.
    assert ac("UEIACME00001") == {"pass": "recipient_id_text"}
    assert ac("123456789") == {"pass": "recipient_id_text"}
    # Names with more recipients rank first, then by name (live's terms aggregation order).
    assert srv._ac_name_matches("BOOZ ALLEN HAMILTON INC", ["hamilton", "booz", "allen"])
    assert srv._ac_name_matches("LOCKHEED MARTIN CORP", ["martin", "corp"])
    assert srv._ac_name_matches("LOCKHEED MARTIN CORP", ["martin", "co"])
    assert not srv._ac_name_matches("LOCKHEED MARTIN CORP", ["martin", "inc"])


def test_contracts_only_note(srv):
    period = [{"start_date": "2025-10-01", "end_date": str(TODAY)}]
    a = ask(srv, "POST", "/api/v2/search/spending_by_award_count/", {"filters": {"time_period": period}})["answer"]
    assert a["results"]["contracts"] >= 1 and a["results"]["grants"] == 0
    assert srv.CONTRACTS_ONLY_NOTE in a["messages"]
    c = ask(srv, "POST", "/api/v2/search/spending_by_category/awarding_agency/",
            {"filters": {"time_period": period}})["answer"]
    assert srv.CONTRACTS_ONLY_NOTE in c["messages"] and c["results"]
    o = ask(srv, "POST", "/api/v2/search/spending_over_time/",
            {"group": "fiscal_year", "filters": {"time_period": period}})["answer"]
    assert srv.CONTRACTS_ONLY_NOTE in o["messages"]
    typed = ask(srv, "POST", "/api/v2/search/spending_over_time/",
                {"group": "fiscal_year", "filters": {"time_period": period, "award_type_codes": ["A", "B", "C", "D"]}})
    assert srv.CONTRACTS_ONLY_NOTE not in typed["answer"]["messages"]
    assert ask(srv, "POST", "/api/v2/search/spending_over_time/",
               {"group": "fiscal_year", "filters": {"time_period": period, "award_type_codes": ["02"]}}) == {
        "pass": "award_type_not_copied"}


def test_a_contracts_only_answer_goes_to_live(srv, monkeypatch):
    """2026-12-24: FY2026 "body armor" said 0 grants beside a note, live 36."""
    monkeypatch.setattr(srv, "INEXACT", srv.INEXACT - {"contracts_only"})
    srv._CACHE.clear()  # answers cached by the test above
    period = [{"start_date": "2025-10-01", "end_date": str(TODAY)}]
    for path, body in (("spending_by_award_count/", {}), ("spending_by_category/awarding_agency/", {}),
                       ("spending_over_time/", {"group": "fiscal_year"})):
        path = "/api/v2/search/" + path
        assert ask(srv, "POST", path, {**body, "filters": {"time_period": period}}) == {"pass": "contracts_only"}, path
        assert "answer" in ask(srv, "POST", path, {**body, "filters": {"time_period": period,
                                                                       "naics_codes": ["541512"]}}), path
    assert ask(srv, "POST", "/api/v2/search/spending_over_time/", {"group": "fiscal_year", "filters": {
        "time_period": period, "award_type_codes": ["A", "02"]}}) == {"pass": "contracts_only"}


def test_transactions_answer_old_awards(srv):
    a = ask(srv, "POST", "/api/v2/transactions/", {"award_id": "CONT_AWD_TO1_4732_GS00Q14_4732", "limit": 10})
    assert [t["modification_number"] for t in a["answer"]["results"]] == ["0", "P00001"]


def test_award_detail_reads_listed_columns(srv):
    a = ask(srv, "GET", "/api/v2/awards/CONT_AWD_TO1_4732_GS00Q14_4732/")["answer"]
    assert a["piid"] == "TO1" and a["total_obligation"] == 150.0 and a["parent_award"]["piid"] == "GS00Q14"


def test_recipient_search_text_uses_index(srv):
    body = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": ["acme"],
                        "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]},
            "fields": ["Award ID", "Recipient Name"], "limit": 10}
    a = ask(srv, "POST", "/api/v2/search/spending_by_award/", body)["answer"]
    assert [r["Award ID"] for r in a["results"]] == ["TO1"]
    by_parent_uei = dict(body, filters={**body["filters"], "recipient_search_text": ["UEIPARENT001"]})
    assert [r["Award ID"] for r in ask(srv, "POST", "/api/v2/search/spending_by_award/", by_parent_uei)[
        "answer"]["results"]] == ["TO1"]
    tx = ask(srv, "POST", "/api/v2/search/spending_by_transaction/", {
        "filters": {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": ["beta"],
                    "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]},
        "fields": ["Award ID", "Transaction Amount"], "limit": 10})["answer"]
    assert sorted(r["Award ID"] for r in tx["results"]) == ["CALL1", "TO2"]


def test_recipient_search_text_list_matches_any_name(srv):
    """Several names in one recipient_search_text (the tools' recipient_names): an award or transaction matches
    when ANY name matches, as live's bool should / minimum_should_match=1 does."""
    window = [{"start_date": "2007-10-01", "end_date": str(TODAY)}]

    def awards(terms):
        body = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": terms,
                            "time_period": window}, "fields": ["Award ID", "Recipient Name"], "limit": 10}
        return sorted(r["Award ID"] for r in ask(srv, "POST", "/api/v2/search/spending_by_award/", body)[
            "answer"]["results"])

    def tx(terms):
        body = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": terms,
                            "time_period": window}, "fields": ["Award ID", "Transaction Amount"], "limit": 10}
        return sorted(r["Award ID"] for r in ask(srv, "POST", "/api/v2/search/spending_by_transaction/", body)[
            "answer"]["results"])

    assert awards(["acme", "beta"]) == sorted(set(awards(["acme"])) | set(awards(["beta"])))
    assert set(awards(["acme"])) < set(awards(["acme", "beta"]))
    assert tx(["acme", "beta"]) == sorted(tx(["acme"]) + tx(["beta"]))


def test_stats_counts_only(srv):
    from starlette.testclient import TestClient
    srv._STATS.clear()
    client = TestClient(srv.app)
    client.post("/answer", json={"method": "GET", "path": "/api/v2/idvs/amounts/CONT_IDV_GS00Q14_4732/"})
    client.post("/answer", json={"method": "GET", "path": "/api/v2/idvs/amounts/CONT_IDV_SECRET_4732/"})
    client.post("/answer", json={"method": "POST", "path": "/api/v2/search/spending_by_award/",
                                 "body": {"filters": {}, "fields": ["My Private Field"]}})
    client.post("/answer", json={"method": "POST", "path": "/api/v2/nowhere/xyz/"})
    s = client.get("/stats").json()
    amounts = s["paths"]["/api/v2/idvs/amounts/{id}/"]
    assert amounts["calls"] == 2 and amounts["outcomes"] == {"answered": 1, "idv_not_in_copy": 1}
    assert sum(amounts["latency_seconds"].values()) == 2 and list(amounts["latency_seconds"])[-1] == ">=8"
    assert s["paths"]["/api/v2/search/spending_by_award/"]["outcomes"] in ({"field_*": 1}, {"needs_all_years": 1})
    assert s["paths"]["other"]["outcomes"] == {"endpoint": 1}
    text = json.dumps(s)
    assert "SECRET" not in text and "Private" not in text
    assert client.get("/health").json()["stats"]["paths"].keys() == s["paths"].keys()


def test_idv_activity_children_and_grandchildren(srv):
    a = ask(srv, "POST", "/api/v2/idvs/activity/", {"award_id": "CONT_IDV_GS00Q14_4732", "limit": 10})["answer"]
    got = [(r["piid"], r["grandchild"], r["obligated_amount"]) for r in a["results"]]
    assert got == [("TO1", False, 150.0), ("TO2", False, 25.0), ("CALL1", True, 10.0)]
    assert a["results"][2]["parent_generated_unique_award_id"] == "CONT_IDV_BPA1_4732"
    assert a["page_metadata"]["total"] == 3


def test_answers_are_cached_per_request(srv):
    path = "/api/v2/idvs/amounts/CONT_IDV_GS00Q14_4732/"
    first = ask(srv, "GET", path)
    assert ask(srv, "GET", path) is first


def test_fts_prefers_complete_hot_copy(srv, tmp_path, monkeypatch):
    data = os.path.join(srv.DATA_DIR, "base-test", "fts.sqlite")
    monkeypatch.setattr(srv, "HOT_DIR", str(tmp_path))
    assert srv._fts_path("base-test") == (data, "data")  # no hot copy
    hot = tmp_path / "base-test" / "fts.sqlite"
    hot.parent.mkdir()
    hot.write_bytes(b"partial")
    assert srv._fts_path("base-test")[1] == "data"  # size differs: still copying
    hot.write_bytes(open(data, "rb").read())
    st = os.stat(data)
    os.utime(hot, (st.st_atime, st.st_mtime - 10))
    assert srv._fts_path("base-test")[1] == "data"  # older than the data copy
    os.utime(hot, (st.st_atime, st.st_mtime + 10))
    assert srv._fts_path("base-test") == (str(hot), "hot")
    from starlette.testclient import TestClient
    assert TestClient(srv.app).get("/health").json()["fts_path"] == "hot"


def test_fts_prefers_matching_slim_copy(srv, tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "HOT_DIR", str(tmp_path))
    base_json = os.path.join(srv.DATA_DIR, "base-test", "base.json")
    saved = open(base_json).read() if os.path.exists(base_json) else None
    src = sqlite3.connect(os.path.join(srv.DATA_DIR, "base-test", "fts.sqlite"))
    rows = src.execute("SELECT rowid, recipient_name, recipient_ids FROM award_text").fetchall()
    src.close()
    slim = tmp_path / "base-test" / "fts-slim.sqlite"
    slim.parent.mkdir()
    db = sqlite3.connect(str(slim))
    db.execute("""CREATE VIRTUAL TABLE award_text USING fts5(recipient_name, naics_description, psc_description,
                  psc_code, description, tx_descriptions, recipient_ids, detail=full, content='', columnsize=0)""")
    db.executemany("INSERT INTO award_text(rowid, recipient_name, recipient_ids) VALUES (?,?,?)", rows)
    db.execute("CREATE TABLE slim_meta(base TEXT, src_rows INTEGER, built_at TEXT)")
    db.execute("INSERT INTO slim_meta VALUES ('base-test', ?, 'now')", (len(rows),))
    db.commit()
    db.close()
    try:
        with open(base_json, "w") as f:
            json.dump({"awards": len(rows) + 1}, f)
        assert srv._fts_path("base-test")[1] == "data"  # row count differs: built for another state
        with open(base_json, "w") as f:
            json.dump({"awards": len(rows)}, f)
        assert srv._fts_path("base-test") == (str(slim), "slim")
        assert srv._fts_path("base-other")[1] == "data"  # other base
        fts = sqlite3.connect(f"file:{slim}?mode=ro", uri=True)
        assert srv._recipient_rowids(fts, [rows[0][1]]) == srv._recipient_rowids(
            sqlite3.connect(os.path.join(srv.DATA_DIR, "base-test", "fts.sqlite")), [rows[0][1]])
    finally:
        if saved is None:
            os.remove(base_json)
        else:
            open(base_json, "w").write(saved)


def test_two_phase_keyword_search_and_grandchildren(srv):
    body = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "keywords": ["beta"],
                        "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]},
            "fields": ["Award ID", "Award Amount", "NAICS"], "sort": "Award Amount", "order": "desc", "limit": 1}
    a = ask(srv, "POST", "/api/v2/search/spending_by_award/", body)["answer"]
    assert [(r["Award ID"], r["Award Amount"]) for r in a["results"]] == [("TO2", 25.0)]
    assert a["page_metadata"]["hasNext"] is True and a["page_metadata"]["last_record_sort_value"] == "2500"
    p2 = ask(srv, "POST", "/api/v2/search/spending_by_award/", {**body, "page": 2})["answer"]
    assert [r["Award ID"] for r in p2["results"]] == ["CALL1"] and p2["page_metadata"]["hasNext"] is False
    g = ask(srv, "POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_GS00Q14_4732", "type": "grandchild_awards"})
    assert [r["piid"] for r in g["answer"]["results"]] == ["CALL1"]


def test_transaction_keyword_rule():
    import re
    from server import _desc_rule, _min_stem
    assert [_min_stem(w) for w in ("parachutes", "armies", "asbestos", "glass", "bus", "shoes", "boxes", "a")] == [
        "parachute", "army", "asbesto", "glass", "bus", "shoes", "boxe", "a"]
    q, pat = _desc_rule("body armor")
    assert q == '{tx_descriptions} : ("body armor"* OR "bodys armor"* OR "bodies armor"*)'
    for text, hit in (("BODY ARMOR VESTS", True), ("bodies armored", True), ("nobody armor", False),
                      ("body x armor", False), ("body_armor", False), ("body-armor", True)):
        assert bool(re.search(pat, text.lower())) is hit, text


def test_keyword_matches_a_contract_number_prefix(srv):
    # Fourth-round sweep 2026-12-21: live matches a keyword as a prefix of the contract number, ignoring case
    # ("70B04C25F0000013": live 4 awards, the copy 0, so lookup_piid's fallback said "no match").
    cnt = "/api/v2/search/spending_by_award_count/"
    for words, want in ((["gs00q"], (0, 1)), (["GS00Q14"], (0, 1)), (["call"], (1, 0)), (["TO"], (3, 0)),
                        (["GS00Q15"], (0, 0)), (["gs00 q"], (0, 0))):
        srv._CACHE.clear()
        r = ask(srv, "POST", cnt, {"filters": {"keywords": words}})["answer"]["results"]
        assert (r["contracts"], r["idvs"]) == want, words
    a = ask(srv, "POST", "/api/v2/search/spending_by_award/", {
        "filters": {"keywords": ["to"], "award_type_codes": ["A", "B", "C", "D"]}, "fields": ["Award ID"],
        "sort": "Award ID", "order": "asc"})["answer"]
    assert [r["Award ID"] for r in a["results"]] == ["TO1", "TO2", "TO9"]


def test_keyword_match_is_a_phrase_prefix(srv):
    # Fourth-round sweep 2026-12-21: live matches a keyword's last word as a prefix; the copy matched an exact phrase
    # plus a plural ("software engineer" in FY2026: copy 15 contracts, live 238, which hold "software engineering").
    from server import _keyword_match
    assert _keyword_match(["drone"]) == '"drone"*'
    assert _keyword_match(["software", "license"]) == '"software license"*'
    assert _keyword_match(["part", "123"]) == '"part 123"*'
    cnt = "/api/v2/search/spending_by_award_count/"
    for words, want in ((["systems design"], 1), (["computer systems des"], 1), (["professional oth"], 1),
                        (["systems designs"], 0)):
        srv._CACHE.clear()
        assert ask(srv, "POST", cnt, {"filters": {"keywords": words}})["answer"]["results"]["contracts"] == want, words


def test_award_keyword_stems_the_description(srv):
    # 2026-12-24: "elevator maintenance" also finds "elevators maintenance" in live (547 contracts, copy 523), in the
    # description only, and "FAC_ELEVATOR" is one word there.
    cnt = "/api/v2/search/spending_by_award_count/"
    for word, want in (("elevator maintenance", 1), ("elevators maintenance", 1), ("elevator maintenances", 1),
                       ("elevator mainten", 1), ("maintenance elevator", 0), ("fac_elevator", 0),
                       ("computer system design", 0)):
        srv._CACHE.clear()
        assert ask(srv, "POST", cnt, {"filters": {"keywords": [word]}})["answer"]["results"]["contracts"] == want, word


# ---------------------------------------------------------------------------
# Hot side file (build_hot.py): same answers with and without it.
# ---------------------------------------------------------------------------

@pytest.fixture
def hot(srv, tmp_path, monkeypatch):
    import build_hot
    out = tmp_path / "hot"
    monkeypatch.setattr(sys, "argv", ["build_hot.py", "--src", os.environ["USASPENDING_COPY_DIR"], "--out", str(out),
                                      "--base", "base-test", "--threads", "1", "--memory", "256MB"])
    assert build_hot.main() == 0
    monkeypatch.setattr(srv, "HOT_DIR", str(out))
    srv._hot_reset()
    srv._CACHE.clear()
    yield srv
    srv._TLS.db.execute("DETACH DATABASE IF EXISTS hot")
    srv._hot_reset()
    srv._CACHE.clear()


def _both(srv, monkeypatch, method, path, body=None):
    """(answer without the hot file, answer with it)."""
    got = []
    for use in (False, True):
        monkeypatch.setattr(srv, "USE_HOT", use)
        srv._hot_reset()
        srv._CACHE.clear()
        got.append(ask(srv, method, path, body))
        assert srv._hot("tx_by_award") is use
    return got


def test_hot_attaches_and_reports(hot):
    from starlette.testclient import TestClient
    ask(hot, "GET", "/api/v2/idvs/amounts/CONT_IDV_GS00Q14_4732/")
    h = TestClient(hot.app).get("/health").json()
    assert h["hot_db"] is True
    assert {"tx_by_award", "idv_kids", "recipient_month", "meta"} <= set(h["hot_tables"])


def test_hot_ignored_for_another_base(hot):
    hot._TLS.db.execute("DETACH DATABASE IF EXISTS hot")
    con = duckdb.connect(hot._hot_path("base-test"))
    con.execute("UPDATE meta SET base = 'base-older'")
    con.close()
    hot._hot_reset()
    ask(hot, "GET", "/api/v2/idvs/amounts/CONT_IDV_GS00Q14_4732/")
    assert hot._hot("tx_by_award") is False and hot._HOT["error"] == "meta_base_mismatch"


def test_hot_same_transactions_and_idv_answers(hot, monkeypatch):
    calls = [
        ("POST", "/api/v2/transactions/", {"award_id": "CONT_AWD_TO1_4732_GS00Q14_4732", "limit": 10}),
        ("POST", "/api/v2/transactions/", {"award_id": "CONT_AWD_TO1_4732_GS00Q14_4732", "sort": "federal_action_obligation",
                                           "order": "desc", "limit": 1, "page": 2}),
        ("POST", "/api/v2/transactions/", {"award_id": "CONT_IDV_GS00Q14_4732"}),
        ("POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_GS00Q14_4732", "type": "child_awards"}),
        ("POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_GS00Q14_4732", "type": "child_idvs"}),
        ("POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_GS00Q14_4732", "type": "grandchild_awards"}),
        ("POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_GS00Q14_4732", "type": "child_awards",
                                          "sort": "obligated_amount", "order": "asc"}),
        ("POST", "/api/v2/idvs/activity/", {"award_id": "CONT_IDV_GS00Q14_4732", "limit": 10}),
        ("POST", "/api/v2/idvs/activity/", {"award_id": "CONT_IDV_GS00Q14_4732", "limit": 2, "page": 2,
                                            "hide_edge_cases": True}),
        ("GET", "/api/v2/idvs/amounts/CONT_IDV_GS00Q14_4732/", None),
    ]
    for method, path, body in calls:
        cold, warm_ = _both(hot, monkeypatch, method, path, body)
        assert "answer" in cold, (path, body, cold)
        assert cold == warm_, (path, body)
    assert hot._kids_source(hot._TLS.db, hot.CHILD_COLS) == "hot.idv_kids"
    assert hot._kids_source(hot._TLS.db, hot.AMOUNT_COLS) == "hot.idv_kids"


ALL_TIME = [{"start_date": "2007-10-01", "end_date": str(TODAY)}]
DISPLAY_CALLS = [
    ("POST", "/api/v2/search/spending_by_award_count/", {"filters": {"keywords": ["gs00q"]}}),  # hot.piid_prefix
    ("POST", "/api/v2/search/spending_by_award_count/", {"filters": {"keywords": ["TO"]}}),
    ("GET", "/api/v2/awards/CONT_AWD_TO1_4732_GS00Q14_4732/", None),  # child order: parent IDV row too
    ("GET", "/api/v2/awards/CONT_IDV_GS00Q14_4732/", None),
    ("GET", "/api/v2/awards/CONT_IDV_BPA1_4732/", None),
    ("GET", "/api/v2/awards/CONT_AWD_TO9_9700_GS00Q14_9700/", None),  # parent key not in the copy
    ("GET", "/api/v2/awards/CONT_AWD_NOPE_4732/", None),
    *(("POST", "/api/v2/search/spending_by_award/", {
        "filters": {"award_type_codes": codes, "time_period": ALL_TIME, **extra}, "fields": fields, "sort": sort,
        "order": order, "limit": limit, "page": page})
      for codes, extra, fields, sort, order, limit, page in (
          (["A", "B", "C", "D"], {}, ["Award ID", "Recipient Name", "Award Amount", "NAICS", "PSC"], "Award Amount",
           "desc", 2, 1),
          (["A", "B", "C", "D"], {}, ["Award ID", "Award Amount"], "Award Amount", "desc", 2, 2),
          (["A", "B", "C", "D"], {}, ["Award ID", "Description", "Start Date", "End Date", "Last Modified Date",
                                      "generated_internal_id", "Contract Award Type"], "Start Date", "asc", 10, 1),
          (["A", "B", "C", "D"], {"keywords": ["beta"]}, ["Award ID", "Award Amount", "NAICS"], "Award Amount",
           "desc", 1, 2),
          (["A", "B", "C", "D"], {"recipient_search_text": ["acme"]}, ["Award ID", "Recipient UEI", "Total Outlays"],
           "Recipient Name", "asc", 10, 1),
          (["A", "B", "C", "D"], {"award_ids": ["to1", "TO2", "CALL1"]}, ["Award ID", "Awarding Sub Agency",
                                                                          "Funding Agency"], "Award ID", "asc", 10, 1),
          (["A", "B", "C", "D"], {"keywords": ["TO9-000"]}, ["Award ID"], "Award ID", "asc", 10, 1),
          (["IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C", "IDV_C", "IDV_D", "IDV_E"], {},
           ["Award ID", "Last Date to Order", "Funding Sub Agency"], "Last Date to Order", "desc", 10, 1),
          (["A", "B", "C", "D"], {"agencies": [{"type": "awarding", "tier": "subtier",
                                                "name": "Department of the Army"}],
                                  "place_of_performance_locations": [{"country": "usa"}]},
           ["Award ID", "Awarding Agency"], "Awarding Agency", "asc", 10, 1),
      )),
    ("POST", "/api/v2/search/spending_by_award_count/", {"filters": {"award_ids": ["TO1", "gs00q14", "NOPE"]}}),
    ("POST", "/api/v2/search/spending_by_award_count/", {"filters": {"keywords": ["acme"], "time_period": ALL_TIME}}),
    ("POST", "/api/v2/search/spending_by_transaction/", {
        "filters": {"award_type_codes": ["A", "B", "C", "D"], "keywords": ["beta"], "time_period": ALL_TIME},
        "fields": ["Award ID", "Transaction Amount"], "limit": 10}),
    ("POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_GS00Q14_4732", "type": "grandchild_awards"}),
    ("POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_NOPE_4732", "type": "child_awards"}),
    ("POST", "/api/v2/idvs/activity/", {"award_id": "CONT_IDV_GS00Q14_4732", "limit": 10}),
    ("POST", "/api/v2/idvs/activity/", {"award_id": "CONT_IDV_GS00Q14_4732", "limit": 1, "page": 2}),
    ("GET", "/api/v2/idvs/amounts/CONT_IDV_GS00Q14_4732/", None),
    ("POST", "/api/v2/autocomplete/recipient/", {"search_text": "acm", "limit": 5}),
]


def _same_display_answers(srv, monkeypatch):
    for method, path, body in DISPLAY_CALLS:
        cold, warm_ = _both(srv, monkeypatch, method, path, body)
        assert cold == warm_, (path, body, cold, warm_)


def test_display_columns_cover_every_reader():
    """build_hot.py's award_display holds every awards column the answers read or filter on."""
    import build_hot
    import server
    full = set(build_hot.DISPLAY_NARROW) | set(build_hot.DISPLAY_DETAIL)
    narrow = set(build_hot.DISPLAY_NARROW)
    assert set(server.AWARD_DETAIL_COLS) <= full
    reads = {c for c, _ in server.AWARD_FIELDS.values()} | {
        "naics_code", "naics_description", "product_or_service_code", "product_or_service_code_description",
        "awarding_agency_name", "contract_award_unique_key", "award_rowid", "award_id_piid"}
    for cols in (server.CHILD_COLS, server.ACT_PAGE_COLS, server.ACT_KEY_COLS, server.ACT_EDGE_COLS, server.AMOUNT_COLS,
                 "awarding_agency_name, type_of_idc, idv_type, multiple_or_single_award_idv"):
        reads |= server._col_set(cols.strip(", "))
    # Every column a search filter reads (alias a.) after the keyword / PIID phase.
    filters = {"award_type_codes": ["A"], "agencies": [
        {"type": t, "tier": "subtier", "name": "x", "toptier_name": "y"} for t in ("awarding", "funding")],
        "award_ids": ["X"], "set_aside_type_codes": ["x"], "extent_competed_type_codes": ["x"],
        "contract_pricing_type_codes": ["x"], "naics_codes": ["1"], "psc_codes": ["X"],
        "award_amounts": [{"lower_bound": 1, "upper_bound": 2}],
        "place_of_performance_locations": [{"country": "USA", "state": "VA"}]}
    for dt_ in (None, "action_date", "date_signed", "last_modified_date"):
        where, *_ = server._where({**filters, "time_period": [{"date_type": dt_}] if dt_ else [{}]}, None)
        reads |= server._where_columns(where)
    reads |= server._where_columns([server._recipient_like(["ABC123"])[0]])
    assert reads <= narrow, sorted(reads - narrow)


def test_hot_display_same_answers(hot, monkeypatch):
    con = hot._TLS.db
    _same_display_answers(hot, monkeypatch)
    assert hot._display(con, hot.AWARD_DETAIL_COLS) and hot._keys_ok(con)
    # The answers really read the side file.
    seen = []
    real = hot._display_by_rowid
    monkeypatch.setattr(hot, "_display_by_rowid", lambda *a: seen.append(a[1]) or real(*a))
    hot._CACHE.clear()
    assert ask(hot, "GET", "/api/v2/awards/CONT_AWD_TO1_4732_GS00Q14_4732/")["answer"]["piid"] == "TO1"
    assert len(seen) == 2  # the award and its parent IDV
    meta = duckdb.connect(hot._hot_path("base-test"), read_only=True)
    n_display, n_src = meta.execute("SELECT award_display_rows, src_awards FROM meta").fetchone()
    meta.close()
    assert n_display == n_src == 6


def test_hot_display_narrow_build(srv, tmp_path, monkeypatch):
    """--display narrow: search, PIID and IDV pages read the side file; award detail falls back to copy.duckdb."""
    import build_hot
    out = tmp_path / "hot"
    monkeypatch.setattr(sys, "argv", ["build_hot.py", "--src", os.environ["USASPENDING_COPY_DIR"], "--out", str(out),
                                      "--base", "base-test", "--threads", "1", "--memory", "256MB",
                                      "--display", "narrow"])
    assert build_hot.main() == 0
    monkeypatch.setattr(srv, "HOT_DIR", str(out))
    try:
        _same_display_answers(srv, monkeypatch)
        con = srv._TLS.db
        assert not srv._display(con, srv.AWARD_DETAIL_COLS) and srv._display(con, srv.CHILD_COLS)
    finally:
        srv._TLS.db.execute("DETACH DATABASE IF EXISTS hot")
        srv._hot_reset()
        srv._CACHE.clear()


def test_hot_display_hash_mismatch_falls_back(hot, monkeypatch):
    hot._TLS.db.execute("DETACH DATABASE IF EXISTS hot")
    con = duckdb.connect(hot._hot_path("base-test"))
    con.execute("UPDATE meta SET hash_probe = hash_probe + 1")
    con.close()
    _same_display_answers(hot, monkeypatch)
    assert hot._hot("award_display") and not hot._keys_ok(hot._TLS.db)
    assert not hot._display(hot._TLS.db, hot.CHILD_COLS)


def test_hot_same_spending_over_time(hot, monkeypatch):
    used = []
    real = hot._over_time_hot

    def spy(*a):
        r = real(*a)
        if threading.current_thread() is threading.main_thread():  # not the warm-up's own questions
            used.append(r is not None)
        return r
    monkeypatch.setattr(hot, "_over_time_hot", spy)
    # Recipient trends always sum from recipient_month when the hot file is attached: per-transaction recipient
    # names, as live USAspending matches them (on real data within 0.2% of live, where the award-level query
    # missed by up to 11%). So the answer may differ from the full query; it must come from the hot table.
    body = {"group": "month", "filters": {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": ["acme"],
                                          "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]}}
    cold, warm_ = _both(hot, monkeypatch, "POST", "/api/v2/search/spending_over_time/", body)
    assert "answer" in warm_ and used == [False, True]
    monkeypatch.setattr(hot, "MAX_KEYWORD_MATCHES", 0)  # every term "too broad": the name-scan form
    end_month = (TODAY.replace(day=28) + dt.timedelta(days=4)).replace(day=1) - dt.timedelta(days=1)
    windows = [("2007-10-01", str(TODAY)), ("2007-10-01", str(end_month)), (str(RECENT.replace(day=1)), str(TODAY))]
    filters = [
        {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": ["acme"]},
        {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": ["beta"]},
        {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": ["acme corp"]},
        {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": ["UEIPARENT001"]},
        {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": ["acme", "gam"]},
        {"award_type_codes": ["C"], "recipient_search_text": ["beta"]},
        {"award_type_codes": ["A"], "recipient_search_text": ["beta"]},
        {"award_type_codes": hot.IDV_CODES, "recipient_search_text": ["beta"]},
        {"award_type_codes": ["A", "B", "C", "D"]},
        {"recipient_search_text": ["acme"]},
    ]
    n = 0
    for start, end in windows:
        for f in filters:
            for group in ("fiscal_year", "quarter", "month"):
                body = {"group": group, "filters": {**f, "time_period": [{"start_date": start, "end_date": end}]}}
                used.clear()
                cold, warm_ = _both(hot, monkeypatch, "POST", "/api/v2/search/spending_over_time/", body)
                assert "answer" in cold, (body, cold)
                assert cold == warm_, body
                assert used == [False, True], body
                n += 1
    assert n == 90
    # A non-zero total really comes from the hot table.
    body = {"group": "fiscal_year", "filters": {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": ["acme"],
                                                 "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]}}
    total = sum(r["aggregated_amount"] for r in ask(hot, "POST", "/api/v2/search/spending_over_time/", body)["answer"]["results"])
    assert total == 50.0


def test_hot_over_time_falls_back(hot, monkeypatch):
    used = []
    real = hot._over_time_hot
    monkeypatch.setattr(hot, "_over_time_hot", lambda *a: used.append(real(*a)) or used[-1])
    base = {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": ["acme"]}
    # Start mid-month; end before later activity in its month; another filter.
    monkeypatch.setattr(hot, "MAX_KEYWORD_MATCHES", 0)
    for f, (s, e) in ((base, ("2007-10-02", str(TODAY))),
                      (base, (str(RECENT.replace(day=1)), str(RECENT - dt.timedelta(days=1))) if RECENT.day > 1 else
                       ("2007-10-01", "2007-10-31")),
                      ({**base, "naics_codes": ["5415"]}, ("2007-10-01", str(TODAY)))):
        used.clear()
        body = {"group": "month", "filters": {**f, "time_period": [{"start_date": s, "end_date": e}]}}
        cold, warm_ = _both(hot, monkeypatch, "POST", "/api/v2/search/spending_over_time/", body)
        assert cold == warm_ and used[-1] is None, body


def test_hot_over_time_agencies_same_answers(hot, monkeypatch):
    """Toptier agency trends (no recipient text) sum from recipient_month with the full query's exact answers;
    subtiers, and agencies together with recipient text, keep the transaction scan."""
    used = []
    real = hot._over_time_hot

    def spy(*a):
        r = real(*a)
        used.append(r is not None)
        return r
    monkeypatch.setattr(hot, "_over_time_hot", spy)
    ag = lambda t, n, **k: {"type": t, "tier": "toptier", "name": n, **k}
    cases = [
        ({"agencies": [ag("awarding", "General Services Administration")]}, True),
        ({"agencies": [ag("awarding", "Department of Defense")], "award_type_codes": ["A", "B", "C", "D"]}, True),
        ({"agencies": [ag("funding", "Department of Veterans Affairs")], "award_type_codes": hot.IDV_CODES}, True),
        ({"agencies": [ag("awarding", "General Services Administration"),
                       ag("funding", "Department of Veterans Affairs")]}, True),
        ({"agencies": [ag("awarding", "Nobody")], "award_type_codes": ["C"]}, True),
        ({"agencies": [{"type": "awarding", "tier": "subtier", "name": "Federal Acquisition Service"}]}, False),
        ({"agencies": [ag("awarding", "General Services Administration")], "recipient_search_text": ["acme"]}, False),
    ]
    for f, want in cases:
        for group in ("fiscal_year", "quarter", "month"):
            body = {"group": group, "filters": {**f, "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]}}
            used.clear()
            cold, warm_ = _both(hot, monkeypatch, "POST", "/api/v2/search/spending_over_time/", body)
            assert "answer" in cold and cold == warm_, body
            assert used == [False, want], body


def test_hot_over_time_broad_recipient_scans_names(hot, monkeypatch):
    monkeypatch.setattr(hot, "MAX_KEYWORD_MATCHES", 0)  # every term "too broad": the name scan (parent names too)
    for terms in (["acme holdings"], ["UEIACME00001"], ["beta"]):
        body = {"group": "quarter", "filters": {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": terms,
                                                 "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]}}
        cold, warm_ = _both(hot, monkeypatch, "POST", "/api/v2/search/spending_over_time/", body)
        assert "answer" in cold and "answer" in warm_, terms


def test_hot_without_flag_column(hot, monkeypatch):
    """A hot file built before recipient_month carried award_or_idv_flag: contracts still answer, IDVs fall back."""
    hot._TLS.db.execute("DETACH DATABASE IF EXISTS hot")
    con = duckdb.connect(hot._hot_path("base-test"))
    con.execute("ALTER TABLE recipient_month DROP COLUMN award_or_idv_flag")
    con.close()
    monkeypatch.setattr(hot, "MAX_KEYWORD_MATCHES", 0)
    used = []
    real = hot._over_time_hot
    monkeypatch.setattr(hot, "_over_time_hot", lambda *a: used.append(real(*a) is not None) or real(*a))
    for codes, want in ((["A", "B", "C", "D"], [False, True]), (hot.IDV_CODES, [False, False])):
        used.clear()
        body = {"group": "fiscal_year", "filters": {"award_type_codes": codes, "recipient_search_text": ["beta"],
                                                     "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]}}
        cold, warm_ = _both(hot, monkeypatch, "POST", "/api/v2/search/spending_over_time/", body)
        assert cold == warm_ and used == want, codes


def test_over_time_without_window_answers(srv):
    """The tool sends no time_period when the caller gives none: answer all history instead of passing."""
    body = {"group": "fiscal_year", "filters": {"award_type_codes": ["A", "B", "C", "D"], "recipient_search_text": ["acme"]}}
    assert "answer" in ask(srv, "POST", "/api/v2/search/spending_over_time/", body)


# ---------------------------------------------------------------------------
# More answered locally: transaction keywords and amounts, warm lists without waiting, narrow PIID rows,
# more categories.
# ---------------------------------------------------------------------------

TX_BODY = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "keywords": ["computer systems"]},
           "fields": ["Award ID", "Recipient Name", "Transaction Amount", "Action Date", "Mod",
                      "generated_internal_id", "internal_id"],
           "sort": "Transaction Amount", "order": "desc", "limit": 10, "page": 1}


def test_transaction_keywords(srv, monkeypatch):
    a = ask(srv, "POST", "/api/v2/search/spending_by_transaction/", TX_BODY)["answer"]
    # The IDV is not a contract award type; TO1's base (2007-02-01) is before live's search start (SEARCH_START).
    assert [(r["Award ID"], r["Transaction Amount"], r["Mod"]) for r in a["results"]] == [("TO1", 50.0, "P00001")]
    assert a["results"][0]["internal_id"] is None and a["page_metadata"]["hasNext"] is False
    assert a["results"][0]["generated_internal_id"] == "CONT_AWD_TO1_4732_GS00Q14_4732"
    # Live's two messages on a keyword search (the renamed keyword filter is listed as not used); one without.
    assert a["messages"] == [srv.SEARCH_MESSAGE, srv.TX_KEYWORD_MESSAGE]
    plain = ask(srv, "POST", "/api/v2/search/spending_by_transaction/",
                {**TX_BODY, "filters": {"award_type_codes": ["A", "B", "C", "D"]}})["answer"]
    assert plain["messages"] == [srv.SEARCH_MESSAGE]
    page = ask(srv, "POST", "/api/v2/search/spending_by_transaction/",
               {**TX_BODY, "filters": {**TX_BODY["filters"], "keywords": ["veterans affairs"]}, "limit": 1, "page": 2,
                "sort": "Transaction Amount", "order": "asc"})["answer"]
    assert [r["Award ID"] for r in page["results"]] == ["TO2"] and page["page_metadata"]["hasPrevious"] is True
    # Upstream matches each transaction on its own description: only the modification that says so.
    for words in (["sonar"], ["body armor"], ["armored vest"], ["bodies armor"], ["sonar arrays"], ["repair"]):
        got = ask(srv, "POST", "/api/v2/search/spending_by_transaction/",
                  {**TX_BODY, "filters": {**TX_BODY["filters"], "keywords": words}})
        assert [r["Mod"] for r in got["answer"]["results"]] == ([] if words == ["armored vest"] else ["P00001"]), words
    # Agency, parent recipient and place names match every transaction of the award (upstream's wider field list).
    for words, want in ((["acme holdings"], [50.0]), (["veterans affairs"], [999.0, 50.0, 25.0, 10.0])):
        got = ask(srv, "POST", "/api/v2/search/spending_by_transaction/",
                  {**TX_BODY, "filters": {**TX_BODY["filters"], "keywords": words}})["answer"]
        assert [r["Transaction Amount"] for r in got["results"]] == want, words
    # Award type names and code-like terms are passed on.
    for words, why in ((["delivery order"], "tx_keyword_names"),
                       (["purchase"], "tx_keyword_names"),
                       (["VA"], "tx_keyword_code"), (["541512"], "tx_keyword_code"), (["nonprofit"], "tx_keyword_code")):
        assert ask(srv, "POST", "/api/v2/search/spending_by_transaction/",
                   {**TX_BODY, "filters": {**TX_BODY["filters"], "keywords": words}}) == {"pass": why}, words
    none = ask(srv, "POST", "/api/v2/search/spending_by_transaction/",
               {**TX_BODY, "filters": {**TX_BODY["filters"], "keywords": ["zzzunmatched"]}})["answer"]
    assert none["results"] == []
    srv._CACHE.clear()
    monkeypatch.setattr(srv, "MAX_TX_KEYWORD_AWARDS", 0)
    assert ask(srv, "POST", "/api/v2/search/spending_by_transaction/", TX_BODY) == {"pass": "tx_keywords_too_broad"}


def _tx_piid_prefix_case(srv):
    path = "/api/v2/search/spending_by_transaction/"
    for words in (["to"], ["acme", "to"], ["TO"]):
        srv._CACHE.clear()
        got = ask(srv, "POST", path, {**TX_BODY, "filters": {**TX_BODY["filters"], "keywords": words}})
        assert got == {"pass": "tx_keyword_piid_prefix"}, words
    # A word that starts no contract number is still answered from the copy.
    srv._CACHE.clear()
    assert "answer" in ask(srv, "POST", path, {**TX_BODY, "filters": {**TX_BODY["filters"], "keywords": ["acme"]}})
    # The award search and counts keep matching the prefix, as live does there.
    srv._CACHE.clear()
    cnt = ask(srv, "POST", "/api/v2/search/spending_by_award_count/", {"filters": {"keywords": ["TO"]}})
    assert cnt["answer"]["results"]["contracts"] == 3


def test_transaction_keyword_that_starts_contract_numbers_goes_live(srv):
    # Fifth-round sweep 2026-12-21: live's transaction search (keyword_search) matches a contract number only whole,
    # while #516 made the copy's shared PIID match a prefix, so the copy listed transactions live does not:
    # "70B04C25F0000013" FY2025-FY2027: copy 5 transactions (70B04C25F00000133 to 139), live 0; "hhsn" in
    # FY2027 Q1: copy 46 transactions, live 8 (HHSN272201700082C and others matched on their contract number only).
    _tx_piid_prefix_case(srv)


def test_transaction_keyword_that_starts_contract_numbers_goes_live_hot(hot):
    ask(hot, "POST", "/api/v2/search/spending_by_award_count/", {"filters": {"keywords": ["TO"]}})  # attaches it
    assert hot._hot("piid_prefix")  # the guard reads the PIID-sorted table there
    _tx_piid_prefix_case(hot)


@pytest.mark.parametrize("block,path", [(1024, "kw"), (1024, "kw-list"), (1024, "award"), (1, "award"), (2, "award"),
                                        (3, "award")])
def test_transaction_keywords_same_with_hot(hot, monkeypatch, block, path):
    """Same answers from tx (no hot file), hot.tx_kw, and (hot files built before tx_kw) hot.tx_by_award."""
    monkeypatch.setattr(hot, "TX_BLOCK", block)
    hot._TX_SAMPLES.clear()
    used = []
    if path == "award":
        monkeypatch.setattr(hot, "_tx_keyword_rows_kw", lambda *a: None)
    if path == "kw-list":  # matched names sent as a list, not written into the SQL
        monkeypatch.setattr(hot, "MAX_NAME_LITERALS", 0)
    name = "_tx_keyword_rows_kw" if path.startswith("kw") else "_tx_keyword_rows_hot"
    real = getattr(hot, name)
    monkeypatch.setattr(hot, name, lambda *a: used.append(real(*a)) or used[-1])
    for body in (TX_BODY, {**TX_BODY, "sort": "Action Date", "order": "asc", "limit": 1},
                 {**TX_BODY, "filters": {**TX_BODY["filters"], "award_type_codes": ["*ALL*"], "keywords": ["beta"]}},
                 {**TX_BODY, "filters": {**TX_BODY["filters"], "agencies": [
                     {"type": "awarding", "tier": "toptier", "name": "General Services Administration"}]}},
                 *({**TX_BODY, "filters": {**TX_BODY["filters"], "keywords": w}}
                   for w in (["acme holdings"], ["veterans affairs"], ["sonar arrays"], ["zzzunmatched"]))):
        cold, warm_ = _both(hot, monkeypatch, "POST", "/api/v2/search/spending_by_transaction/", body)
        assert "answer" in cold and cold == warm_, body
    assert ask(hot, "POST", "/api/v2/search/spending_by_transaction/",
               {**TX_BODY, "filters": {**TX_BODY["filters"], "award_type_codes": ["*ALL*"], "keywords": ["beta"]}}
               )["answer"]["results"][0]["Award ID"] == "TO2"
    assert any(u is not None for u in used)  # the hot path answered, not the tx fallback


# Keyword transaction searches on hot.tx_kw: the walk down the sort order, the short award lists and the full
# award lists give the same rows (the walk with or without hot.tx_kw_text, in blocks of any size).
TX_KW_BODIES = [
    {**TX_BODY, "filters": {**TX_BODY["filters"], "keywords": w}, "sort": sort, "order": order, "limit": limit,
     "page": page}
    for w in (["computer systems"], ["acme holdings"], ["veterans affairs"], ["sonar arrays"], ["body armor"],
              ["beta", "sonar"], ["zzzunmatched"], ["army"], ["acme"])
    for sort, order, limit, page in (("Transaction Amount", "desc", 10, 1), ("Transaction Amount", "asc", 1, 2),
                                     ("Action Date", "desc", 1, 1), ("Action Date", "asc", 2, 2),
                                     ("Transaction Amount", "desc", 1, 3))]


def _tx_kw_modes(srv, monkeypatch, mode):
    """Force one way of the keyword transaction search."""
    if mode == "sets":
        monkeypatch.setattr(srv, "_tx_kw_fast", lambda *a: None)
    if mode.startswith("walk"):
        monkeypatch.setattr(srv, "_tx_kw_lists", lambda *a: None)
        monkeypatch.setattr(srv, "TX_WALK_ROWS", 10_000)
    if mode == "walk-small":  # blocks and decided chunks of one or two rows (ties on the sort value cross them)
        monkeypatch.setattr(srv, "TX_WALK_STEPS", (1, 2))
        monkeypatch.setattr(srv, "TX_WALK_FIRST", 1)
        monkeypatch.setattr(srv, "TX_WALK_CHUNK", 2)
    if mode == "walk-display":  # a hot file without tx_kw_text: award fields from award_display
        monkeypatch.setattr(srv, "_kw_text", lambda db: False)
    if mode == "lists":
        monkeypatch.setattr(srv, "TX_FTS_FIRST_SECONDS", 60.0)


@pytest.mark.parametrize("mode", ["walk", "walk-small", "walk-display", "lists"])
def test_transaction_keywords_fast_ways_same_rows(hot, monkeypatch, mode):
    path = "/api/v2/search/spending_by_transaction/"
    with monkeypatch.context() as m:
        _tx_kw_modes(hot, m, "sets")
        hot._CACHE.clear()
        want = [ask(hot, "POST", path, b) for b in TX_KW_BODIES]
    assert sum("answer" in w and bool(w["answer"]["results"]) for w in want) > 15
    fast = []
    real = hot._tx_kw_fast
    monkeypatch.setattr(hot, "_tx_kw_fast", lambda *a: fast.append(real(*a)) or fast[-1])
    _tx_kw_modes(hot, monkeypatch, mode)
    hot._AWARD_TEXT.clear()
    hot._CACHE.clear()
    got = [ask(hot, "POST", path, b) for b in TX_KW_BODIES]
    for b, g, w in zip(TX_KW_BODIES, got, want):
        assert g == w, (mode, b)
    assert fast and all(f is not None for f in fast)  # every search was settled by the forced way


def test_transaction_keywords_hot_text_lines_up(hot):
    """hot.tx_kw_text holds, row for row with tx_kw, the award fields the keyword index holds for the row's award."""
    hot._connections()
    db = hot._TLS.db
    assert hot._kw_text(db)
    rows = db.execute("SELECT k.award_rowid, t.award_rowid, t.aw_recipient_name, t.aw_naics_description, "
                      "t.aw_psc_code, t.aw_recipient_ids FROM (SELECT award_rowid FROM hot.tx_kw) k POSITIONAL JOIN "
                      "(SELECT * FROM hot.tx_kw_text) t").fetchall()
    assert rows and all(r[0] == r[1] for r in rows)
    disp = {r[0]: r[1:] for r in db.execute("SELECT award_rowid, recipient_name, naics_description, "
                                             "product_or_service_code, concat_ws(' ', recipient_uei, recipient_duns, "
                                             "recipient_parent_uei, recipient_parent_duns) FROM hot.award_display").fetchall()}
    assert all(tuple(r[2:]) == disp[r[0]] for r in rows)


def test_transaction_keywords_walk_defers_unsure_descriptions(hot, monkeypatch):
    """A description the pattern matches but the index's query on it alone does not (here a letter the pattern
    does not count as one sits before the word) is not decided by the walk: only the award's other descriptions
    could tell, so the full lists answer."""
    hot._connections()
    judge = hot._TxKwJudge(hot._TLS.db, hot._TLS.fts, hot._tx_kw_words(hot._TLS.db, ["body armor"], {}),
                           hot._desc_rule("body armor")[1], set())
    monkeypatch.setattr(hot, "_award_text", lambda db, rows: {aw: ("X", None, None, None, "") for aw in rows})
    for text, want in (("BODY ARMOR VESTS", True), ("ÉBODY ARMOR VESTS", None), ("ARMOR", False)):
        monkeypatch.setattr(hot, "_pattern_rows", lambda db, rids, pat, with_text=False, t=text: [
            (r, t) for r in rids if re.search(pat, t.lower())])
        judge.not_whole.clear()
        assert judge.decide([(1, 7, False)]) == [want], text
    # A row the walk cannot decide hands the search to the full lists, which still answer.
    monkeypatch.setattr(hot._TxKwJudge, "decide", lambda self, rows: [None] * len(rows))
    monkeypatch.setattr(hot, "_tx_kw_lists", lambda *a: None)
    hot._CACHE.clear()
    got = ask(hot, "POST", "/api/v2/search/spending_by_transaction/", TX_BODY)
    assert [r["Transaction Amount"] for r in got["answer"]["results"]] == [50.0]


def test_rekey_guard_reads_kept_rows(srv, monkeypatch):
    """The re-report guard runs on the kept copy of the re-reported awards' rows when it holds every column the
    conditions name, and on tx otherwise; both give the same verdicts."""
    srv._connections()
    db = srv._TLS.db
    monkeypatch.setattr(srv, "_rekeyed", lambda: {"keys": ("CONT_AWD_TO1_4732_GS00Q14_4732",),
                                                 "rowids": (1, 2), "rows": (
        ("rid", "contract_award_unique_key", "action_date", "federal_action_obligation", "transaction_description"),
        tuple(db.execute("SELECT rowid, contract_award_unique_key, action_date, federal_action_obligation, "
                         "transaction_description FROM tx WHERE rowid IN (1, 2) ORDER BY rowid").fetchall()))})
    srv._TLS.rekey_table = None
    sqls = []
    real = db.execute

    class Spy:
        def execute(self, sql, args=None):
            sqls.append(sql)
            return real(sql, args) if args is not None else real(sql)

        def __getattr__(self, n):
            return getattr(db, n)
    for where, args, want in ((["a.federal_action_obligation >= ?"], [60], True),
                              (["a.federal_action_obligation >= ?"], [101], False),
                              (["a.action_date BETWEEN ? AND ?"], ["2007-01-01", "2007-12-31"], True),
                              (["regexp_matches(lower(coalesce(a.transaction_description, '')), ?)"], ["sonar"], True),
                              (["a.award_type_code = ?"], ["C"], True), (["a.award_type_code = ?"], ["A"], False)):
        sqls.clear()
        assert srv._rekey_hit(Spy(), where, args) is want, where
        kept = any("FROM rekey_rows" in q for q in sqls)
        assert kept is (where[0] != "a.award_type_code = ?"), where  # not a kept column: read from tx


def test_stats_keep_the_copys_own_sort_reason(srv):
    assert srv._outcome({"pass": "sort_ties_at_edge"}) == "sort_ties_at_edge"
    assert srv._outcome({"pass": "sort_Some Field"}) == "sort_*"


def test_transaction_amounts_bound_the_transaction(srv):
    body = {**TX_BODY, "filters": {"award_type_codes": ["A", "B", "C", "D"], "award_amounts": [{"lower_bound": 40}],
                                   "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]}}
    a = ask(srv, "POST", "/api/v2/search/spending_by_transaction/", body)["answer"]
    assert [r["Transaction Amount"] for r in a["results"]] == [999.0, 50.0]  # TO1's 2007 action is outside the window
    body["filters"]["award_amounts"] = [{"lower_bound": 20, "upper_bound": 60}]
    a = ask(srv, "POST", "/api/v2/search/spending_by_transaction/", body)["answer"]
    assert [r["Transaction Amount"] for r in a["results"]] == [50.0, 25.0]


def _cold_warm(srv):
    srv._WARM.update(key=None, state="idle", data={}, error=None)
    srv._CACHE.clear()


def test_autocompletes_answer_before_warm(srv, monkeypatch):
    calls = [("/api/v2/autocomplete/psc/", {"search_text": "d302"}),
             ("/api/v2/autocomplete/naics/", {"search_text": "5415"}),
             ("/api/v2/autocomplete/naics/", {"search_text": "programming"}),
             ("/api/v2/autocomplete/awarding_agency/", {"search_text": "army"}),
             ("/api/v2/autocomplete/funding_agency/", {"search_text": "veterans"}),
             ("/api/v2/autocomplete/funding_agency/", {"search_text": "va"}),
             ("/api/v2/autocomplete/awarding_agency/", {"search_text": "gsa"})]
    monkeypatch.setattr(srv, "_warm_start", lambda: None)  # the background build never finishes
    _cold_warm(srv)
    got = [ask(srv, "POST", path, body) for path, body in calls]
    assert all("answer" in g for g in got)
    assert ask(srv, "POST", "/api/v2/recipient/", {"award_type": "contracts"}) == {"pass": "warming"}


def test_warm_lists_from_hot_without_waiting(hot, monkeypatch):
    warm(hot)
    calls = [("/api/v2/recipient/", {"award_type": "contracts", "limit": 10}),
             ("/api/v2/recipient/", {"award_type": "contracts", "keyword": "acme"}),
             ("/api/v2/autocomplete/recipient/", {"search_text": "acme", "limit": 1})]
    hot._CACHE.clear()
    want = [ask(hot, "POST", path, body) for path, body in calls]
    used = []
    real = hot._warm_from_hot
    monkeypatch.setattr(hot, "_warm_from_hot", lambda db, name, key: used.append(name) or real(db, name, key))
    monkeypatch.setattr(hot, "_warm_start", lambda: None)
    monkeypatch.setattr(hot, "_warm_compute", lambda *a: pytest.fail("built in memory"))
    _cold_warm(hot)
    got = [ask(hot, "POST", path, body) for path, body in calls]
    assert got == want and all("answer" in g for g in got)
    assert "recipients" in used
    # A recipient window for another data date is not used.
    _cold_warm(hot)
    hot.SNAP.manifest["data_date"] = str(TODAY + dt.timedelta(days=30))
    try:
        assert hot._warm_from_hot(hot._TLS.db, "recipients", hot._warm_key()) is None
    finally:
        hot.SNAP.manifest["data_date"] = str(TODAY)
        _cold_warm(hot)


def test_piid_rows_narrow_same_answers(srv, monkeypatch):
    srv._connections()
    every = {r[0] for r in srv._TLS.db.execute("SELECT column_name FROM duckdb_columns() WHERE table_name = 'awards'"
                                               " AND database_name = current_database()").fetchall()}
    period = [{"start_date": "2007-10-01", "end_date": str(TODAY)}]
    bodies = []
    for fields, sort in ((["Award ID", "Recipient Name", "Award Amount"], "Award Amount"),
                         (["Award ID", "Description", "Start Date", "End Date", "NAICS", "PSC"], "Start Date"),
                         (["Award ID", "Awarding Agency", "Awarding Sub Agency", "generated_internal_id",
                           "Last Modified Date"], "Last Modified Date"),
                         (["Award ID", "Last Date to Order", "Contract Award Type"], "Recipient Name")):
        for extra in ({}, {"naics_codes": ["5415"]}, {"agencies": [{"type": "awarding", "tier": "subtier",
                                                                      "name": "Federal Acquisition Service"}]},
                      {"award_amounts": [{"lower_bound": 20}], "set_aside_type_codes": []}):
            bodies.append({"filters": {"award_type_codes": ["A", "B", "C", "D"], "award_ids": ["to1", "TO2", "TO9"],
                                       "time_period": period, **extra},
                           "fields": fields, "sort": sort, "order": "asc", "limit": 2, "page": 1})
    count_body = {"filters": {"award_ids": ["TO1", "GS00Q14"], "naics_codes": ["5415"]}}
    srv._CACHE.clear()
    narrow = [ask(srv, "POST", "/api/v2/search/spending_by_award/", b) for b in bodies]
    narrow.append(ask(srv, "POST", "/api/v2/search/spending_by_award_count/", count_body))
    cols = {r[0] for r in srv._TLS.db.execute("SELECT column_name FROM duckdb_columns() WHERE table_name = 'piid_rows'").fetchall()}
    assert len(cols) < 12 < len(every)
    monkeypatch.setattr(srv, "_where_columns", lambda where: set(every))  # the old copy of every column
    srv._CACHE.clear()
    wide = [ask(srv, "POST", "/api/v2/search/spending_by_award/", b) for b in bodies]
    wide.append(ask(srv, "POST", "/api/v2/search/spending_by_award_count/", count_body))
    assert narrow == wide and all("answer" in a for a in narrow)
    assert any(a["answer"]["results"] for a in narrow[:-1])


def test_more_categories(srv):
    period = [{"start_date": "2007-10-01", "end_date": str(TODAY)}]
    body = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "time_period": period}, "limit": 10}

    def cat(name, b=body):
        return ask(srv, "POST", f"/api/v2/search/spending_by_category/{name}/", b)["answer"]

    st = cat("state_territory")
    assert [(r["code"], r["name"], r["amount"]) for r in st["results"]] == [("VA", "Virginia", 50.0), ("MD", "Maryland", 25.0)]
    assert set(st["results"][0]) == {"id", "code", "name", "amount", "total_outlays"} and st["category"] == "state_territory"
    assert [(r["code"], r["amount"]) for r in cat("country")["results"]] == [("USA", 75.0)]
    assert [(r["code"], r["name"]) for r in cat("naics")["results"]] == [
        ("541512", "Computer Systems Design Services"), ("541511", "Custom Computer Programming Services")]
    # compare_live 2026-12-20: PSC and NAICS rows with keywords differed from live's; every category with keywords goes to live.
    psc_kw = {**body, "filters": {**body["filters"], "keywords": ["beta"]}}
    for name in ("psc", "naics", "recipient", "awarding_agency", "state_territory"):
        assert ask(srv, "POST", f"/api/v2/search/spending_by_category/{name}/", psc_kw) == {"pass": "category_keywords"}
    assert cat("psc")["results"]  # without keywords the copy still answers
    # Sub-agency rows carry the top-tier agency's own table id (DoD 126): an agencies.json without verified top-tier
    # table ids (this fixture's, like every file before 2026-12-20) passes them (fail closed).
    for sub in ("awarding_subagency", "funding_subagency"):
        assert ask(srv, "POST", f"/api/v2/search/spending_by_category/{sub}/", body) == {"pass": "no_subagency_reference"}
    for name, word in (("naics", "beta"), ("naics", "sonar"), ("recipient", "acme")):
        kw_body = {**body, "filters": {**body["filters"], "keywords": [word]}}
        assert ask(srv, "POST", f"/api/v2/search/spending_by_category/{name}/", kw_body) == {"pass": "category_keywords"}
    assert ask(srv, "POST", "/api/v2/search/spending_by_category/cfda/", body) == {"pass": "category_cfda"}


def test_psc_family_codes_match_every_code_under_them(srv):
    # Fourth-round sweep 2026-12-21: live reads a listed PSC as a node of the PSC tree (DHS FY2025 ["D3"]: live 531
    # contracts, the copy 0, matching the four-character code exactly). TO1 is R499, TO2 is D302.
    cnt = "/api/v2/search/spending_by_award_count/"
    for codes, want in ((["R4"], 1), (["R"], 1), (["R499"], 1), (["D3"], 1), (["D"], 1), (["D302"], 1),
                        (["R4", "D3"], 2), (["R49"], 1), (["R42"], 0), (["Y1"], 0)):
        srv._CACHE.clear()
        got = ask(srv, "POST", cnt, {"filters": {"psc_codes": codes}})["answer"]["results"]["contracts"]
        assert got == want, codes
    body = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "psc_codes": ["R4"],
                        "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]}, "limit": 9}
    rows = ask(srv, "POST", "/api/v2/search/spending_by_category/psc/", body)["answer"]["results"]
    assert [r["code"] for r in rows] == ["R499"]
    # Lower case (live refuses it) and other shapes pass.
    for codes in (["r4"], ["D3 "], [302], ["R4999"]):
        srv._CACHE.clear()
        assert ask(srv, "POST", cnt, {"filters": {"psc_codes": codes}}) == {"pass": "psc_shape"}, codes


def test_psc_category_names_come_from_the_reference_table(srv, monkeypatch):
    # 2026-12-24: live names PSC rows from its PSC table, mixed case for some ("IT and Telecom - End User: ...").
    path = "/api/v2/search/spending_by_category/psc/"
    body = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "psc_codes": ["R4"],
                        "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]}, "limit": 9}
    monkeypatch.setitem(srv.SNAP.ref, "psc", list(PSC_REF))
    monkeypatch.setitem(srv.SNAP.ref_meta, "psc", {"table": {"rows": [
        {"product_or_service_code": "R499", "psc_description": "Support - Professional: Other"}]}})
    srv._CACHE.clear()
    assert [r["name"] for r in ask(srv, "POST", path, body)["answer"]["results"]] == ["Support - Professional: Other"]
    monkeypatch.setattr(srv, "_psc_names", lambda: {})
    srv._CACHE.clear()
    assert ask(srv, "POST", path, body) == {"pass": "category_psc_unknown_code"}


def test_recipient_category_duns(srv):
    # Live keeps a recipient's DUNS after filings stopped carrying it (April 2022).
    con = duckdb.connect()
    con.execute("CREATE TABLE tx (recipient_uei VARCHAR, recipient_duns VARCHAR, action_date DATE)")
    con.execute("INSERT INTO tx VALUES ('U1','111','2019-01-01'),('U1','222','2021-01-01'),('U1',NULL,'2024-01-01'),"
                "('U2',NULL,'2024-01-01')")
    row = ("U1", 5, "ONE", "U1", None, False)
    assert srv._fill_recipient_duns(con, [row, ("U3", 4, "X", "U3", "9", True)]) == [
        ("U1", 5, "ONE", "U1", "222", False), ("U3", 4, "X", "U3", "9", True)]
    with pytest.raises(srv.Pass, match="category_recipient_duns_unknown"):
        srv._fill_recipient_duns(con, [row, ("U2", 3, "TWO", "U2", None, False)])


def test_naics_category_names_come_from_the_reference_table(srv, monkeypatch):
    # Audit 2026-12-19: live names NAICS rows from its reference table ("Computer Systems Design Services"); the
    # filed description is often upper case. compare_live 2026-12-20: live's rows also carry that table's
    # year_retired (null for current codes).
    monkeypatch.setitem(srv.SNAP.ref, "naics", [
        {"code": "541512", "description": "Reference Name", "year_retired": None, "level": 6},
        {"code": "541511", "description": "Old Name", "year_retired": 2022, "level": 6}])
    body = {"filters": {"award_type_codes": ["A", "B", "C", "D"],
                        "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]}, "limit": 9}
    rows = ask(srv, "POST", "/api/v2/search/spending_by_category/naics/", body)["answer"]["results"]
    assert [(r["code"], r["name"], r["year_retired"]) for r in rows] == [
        ("541512", "Reference Name", None), ("541511", "Old Name", 2022)]
    assert set(rows[0]) == {"id", "code", "name", "year_retired", "amount", "total_outlays"}
    # A code the reference lacks: live's name and year_retired are unknown, so pass.
    monkeypatch.setitem(srv.SNAP.ref, "naics", [{"code": "541512", "description": "Reference Name", "level": 6}])
    srv._CACHE.clear()
    assert ask(srv, "POST", "/api/v2/search/spending_by_category/naics/", body) == {
        "pass": "category_naics_unknown_code"}
    monkeypatch.setitem(srv.SNAP.ref, "naics", [])
    srv._CACHE.clear()
    assert ask(srv, "POST", "/api/v2/search/spending_by_category/naics/", body) == {"pass": "no_naics_reference"}


def test_transaction_keywords_page_from_hot(hot, monkeypatch):
    sqls = []
    real = hot._tx_keyword_rows

    def spy(db, *a):
        class Spy:
            def execute(self, sql, args=None):
                sqls.append(sql)
                return db.execute(sql, args) if args is not None else db.execute(sql)

            def __getattr__(self, n):
                return getattr(db, n)
        return real(Spy(), *a)
    monkeypatch.setattr(hot, "_tx_keyword_rows", spy)
    hot._CACHE.clear()
    assert ask(hot, "POST", "/api/v2/search/spending_by_transaction/", TX_BODY)["answer"]["results"]
    assert any("FROM hot.tx_kw" in s for s in sqls) and not any("FROM hot.tx_by_award" in s for s in sqls)
    # A hot file built before tx_kw: the tx_by_award path.
    sqls.clear()
    hot._TLS.hot_tables = hot._TLS.hot_tables - {"tx_kw"}
    hot._CACHE.clear()
    assert ask(hot, "POST", "/api/v2/search/spending_by_transaction/", TX_BODY)["answer"]["results"]
    assert any("FROM hot.tx_by_award" in s for s in sqls) and not any("FROM hot.tx_kw" in s for s in sqls)



def test_caller_may_shorten_the_query_limit_and_health_names_the_base(srv, monkeypatch):
    from starlette.testclient import TestClient
    monkeypatch.setattr(srv, "_answer_sync", lambda *a: time.sleep(1.5) or {"answer": {}, "data_date": "x"})
    client = TestClient(srv.app)
    t = time.monotonic()
    r = client.post("/answer", json={"method": "GET", "path": "/api/v2/awards/x/", "seconds": 0.2}).json()
    assert r == {"pass": "timeout"} and time.monotonic() - t < 1.4
    # A longer limit than the copy's own is ignored (the default 6 s here lets the slow answer finish).
    r = client.post("/answer", json={"method": "GET", "path": "/api/v2/awards/x/", "seconds": 600}).json()
    assert r == {"answer": {}, "data_date": "x"}
    assert client.get("/health").json()["base"] == srv.SNAP.manifest["base"]


# ---------------------------------------------------------------------------
# Regressions from the 2026-12-19 audit (copy answers that differed from live)
# ---------------------------------------------------------------------------

def test_award_totals_are_transaction_sums(srv):
    """Award amounts are the sums of the award's transactions (USAspending's rule), not the bulk file's award-level
    columns on the latest row: TO2 carries stale 9025 / 9040 / 9060 there (live: 25 / 40 / 60)."""
    d = ask(srv, "GET", "/api/v2/awards/CONT_AWD_TO2_4732_GS00Q14_4732/")["answer"]
    assert (d["total_obligation"], d["base_exercised_options"], d["base_and_all_options"]) == (25.0, 40.0, 60.0)
    search = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "award_ids": ["TO2"]},
              "fields": ["Award ID", "Award Amount"], "sort": "Award Amount", "order": "desc", "limit": 5}
    assert ask(srv, "POST", "/api/v2/search/spending_by_award/", search)["answer"]["results"][0]["Award Amount"] == 25.0
    # The award_amounts filter reads the same total: TO2 is not a $1,000+ award.
    big = {**search, "filters": {"award_type_codes": ["A", "B", "C", "D"], "naics_codes": ["541511"],
                                 "award_amounts": [{"lower_bound": 1000}]}}
    assert ask(srv, "POST", "/api/v2/search/spending_by_award/", big)["answer"]["results"] == []
    small = {**big, "filters": {**big["filters"], "award_amounts": [{"lower_bound": 20, "upper_bound": 30}]}}
    assert [r["Award ID"] for r in ask(srv, "POST", "/api/v2/search/spending_by_award/", small)["answer"]["results"]] \
        == ["TO2"]
    kids = ask(srv, "POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_GS00Q14_4732", "type": "child_awards",
                                                       "sort": "obligated_amount", "order": "desc"})["answer"]
    assert [(r["piid"], r["obligated_amount"]) for r in kids["results"]] == [("TO1", 150.0), ("TO2", 25.0)]
    act = ask(srv, "POST", "/api/v2/idvs/activity/", {"award_id": "CONT_IDV_GS00Q14_4732", "limit": 10})["answer"]
    to2 = next(r for r in act["results"] if r["piid"] == "TO2")
    assert (to2["obligated_amount"], to2["awarded_amount"]) == (25.0, 60.0)


def test_award_keywords_skip_modification_descriptions(srv):
    """Award search matches the award's own fields; a word only in a modification's description (TO1 P00001:
    "BODY ARMOR VESTS AND SONAR-ARRAY REPAIRS") does not match the award (live's award index has no such field)."""
    body = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "keywords": ["sonar"]},
            "fields": ["Award ID", "Award Amount"], "sort": "Award Amount", "order": "desc", "limit": 5}
    assert ask(srv, "POST", "/api/v2/search/spending_by_award/", body)["answer"]["results"] == []
    cnt = ask(srv, "POST", "/api/v2/search/spending_by_award_count/", {"filters": {"keywords": ["sonar"]}})
    assert cnt["answer"]["results"]["contracts"] == 0
    # The award's own fields still match (recipient name, NAICS description).
    hit = {**body, "filters": {**body["filters"], "keywords": ["computer systems design"]}}
    assert [r["Award ID"] for r in ask(srv, "POST", "/api/v2/search/spending_by_award/", hit)["answer"]["results"]] \
        == ["TO1"]
    assert srv.KW_AWARD_COLS.startswith("{") and "tx_descriptions" not in srv.KW_AWARD_COLS


def test_copy_errors_are_logged_by_type_only(srv, monkeypatch, capsys):
    def boom(_body):
        raise srv.duckdb.IOException("disk read failed at /data/secret-path for 'some search text'")
    monkeypatch.setitem(srv.ROUTES, ("POST", "/api/v2/search/spending_by_award/"), boom)
    srv._CACHE.clear()
    assert ask(srv, "POST", "/api/v2/search/spending_by_award/", {"filters": {"keywords": ["x"]}}) == {
        "pass": "error_IOException"}
    err = capsys.readouterr().err
    assert "copy error: /api/v2/search/spending_by_award/ IOException; passed to live" in err
    assert "secret" not in err and "search text" not in err


def test_hot_tx_sums_batched_matches_base(hot, monkeypatch):
    """Many awards: one IN list on hot.tx_by_award gives the same sums as the per-award base lookup."""
    db, _ = hot._connections()
    keys = [k for (k,) in db.execute("SELECT DISTINCT contract_award_unique_key FROM tx").fetchall()]
    missing = [f"CONT_AWD_NOPE{i}" for i in range(5)]
    assert len(keys + missing) > 8  # past the per-award threshold
    assert set(hot.TX_SUM_COLS) <= hot._hot_columns(db, "tx_by_award")
    with_hot = hot._tx_sums(db, keys + missing)
    monkeypatch.setattr(hot, "USE_HOT", False)
    assert with_hot == hot._tx_sums(db, keys) and not set(missing) & set(with_hot)


# ---------------------------------------------------------------------------
# More tools (2026-12-19 round): what passes by design, sort ties, per-path query limits
# ---------------------------------------------------------------------------

def test_inexact_endpoints_pass_by_default(srv, monkeypatch):
    monkeypatch.setattr(srv, "INEXACT", set())
    srv._CACHE.clear()
    assert ask(srv, "GET", "/api/v2/awards/CONT_AWD_TO1_4732_GS00Q14_4732/") == {
        "pass": "award_detail_needs_file_c_and_subawards"}
    assert ask(srv, "POST", "/api/v2/recipient/", {"award_type": "contracts"}) == {"pass": "recipient_names_from_sam"}
    assert ask(srv, "POST", "/api/v2/autocomplete/recipient/", {"search_text": "acme", "limit": 1}) == {
        "pass": "recipient_names_from_sam"}
    for path in ("/api/v2/recipient/0b6a0ca8-1c2c-4f1e-0d3a-6f2a3c0f9e1d-P/",
                 "/api/v2/recipient/children/UEIPARENT001/"):
        assert ask(srv, "GET", path) == {"pass": "recipient_names_from_sam"}, path
    assert ask(srv, "GET", "/api/v2/awards/ASST_NON_X_123/") == {"pass": "endpoint"}
    assert ask(srv, "GET", "/api/v2/recipient/state/") == {"pass": "endpoint"}


def test_transaction_search_passes_on_sort_ties_at_a_page_edge(srv):
    """Live sorts on the one field with no tie-breaker: ties inside the page are answered (which rows is fixed, only
    their order is not), a tie across a page edge passes (which rows would be on the page is not fixed)."""
    tx = "/api/v2/search/spending_by_transaction/"
    body = {**TX_BODY, "filters": {"award_type_codes": ["A", "B", "C", "D"],
                                   "time_period": [{"start_date": str(RECENT), "end_date": str(RECENT)}]}}
    # Four contract transactions share RECENT's action date: all four on one page is the whole result.
    whole = ask(srv, "POST", tx, {**body, "sort": "Action Date"})["answer"]
    assert sorted(r["Transaction Amount"] for r in whole["results"]) == [10.0, 25.0, 50.0, 999.0]
    assert whole["page_metadata"]["hasNext"] is False
    assert ask(srv, "POST", tx, {**body, "sort": "Action Date", "limit": 4})["answer"]["results"] == whole["results"]
    assert ask(srv, "POST", tx, {**body, "sort": "Action Date", "limit": 3}) == {"pass": "sort_ties_at_edge"}
    assert ask(srv, "POST", tx, {**body, "sort": "Action Date", "limit": 2, "page": 2}) == {
        "pass": "sort_ties_at_edge"}
    amounts = ask(srv, "POST", tx, {**body, "sort": "Transaction Amount", "limit": 2})["answer"]
    assert [r["Transaction Amount"] for r in amounts["results"]] == [999.0, 50.0]
    assert amounts["page_metadata"]["hasNext"] is True
    # Page 2 reads the row before it as well: still no tie, same rows as one long page.
    p2 = ask(srv, "POST", tx, {**body, "sort": "Transaction Amount", "limit": 2, "page": 2})["answer"]
    assert [r["Transaction Amount"] for r in p2["results"]] == [25.0, 10.0] and p2["page_metadata"]["hasNext"] is False


def test_transaction_page_rows_pass_only_ties_across_a_page_edge(srv):
    """_tx_page_rows on rows read with one extra row after the page (and one before it past page 1); column 0 is
    the sort value."""
    f = srv._tx_page_rows
    rows = [(5,), (4,), (4,), (3,), (2,)]
    assert f(rows[:3], 0, 3, False, True) == (rows[:3], False)  # the whole result, ties and all
    assert f(rows[:4], 0, 3, False, True) == (rows[:3], True)  # tie inside the page, 3 vs 3 after: fine
    assert f(rows[1:5], 0, 3, False, True) == (rows[1:4], True)
    for args in ((rows[1:3], 0, 1, False, True),  # 4 on the page, 4 after it
                 (rows[:3], 0, 1, True, True),  # page 2 of 1: 5 before, 4 on the page, 4 after it
                 (rows[1:4], 0, 2, True, True)):  # 4 before the page, 4 first on it
        try:
            f(*args)
        except srv.Pass as e:
            assert str(e) == "sort_ties_at_edge", args
        else:
            raise AssertionError(args)
    assert f([(5,), (4,), (3,)], 0, 1, True, True) == ([(4,)], True)  # page 2 of 1: no tie either side
    assert f([(None,), (1,)], 0, 2, True, True) == ([(1,)], False)
    try:
        f([(1,), (None,), (None,)], 0, 1, True, True)
    except srv.Pass as e:
        assert str(e) == "sort_ties_at_edge"
    else:
        raise AssertionError("null ties")
    # Text sorts: a cut page passes (collation could pick other rows); the whole result answers.
    assert f([("b",), ("a",)], 0, 5, False, False) == ([("b",), ("a",)], False)
    for args in (([("b",), ("a",)], 0, 1, False, False), ([("c",), ("b",)], 0, 1, True, False)):
        try:
            f(*args)
        except srv.Pass as e:
            assert str(e) == "tx_text_sort_cut", args
        else:
            raise AssertionError(args)


def test_transaction_search_text_sorts_and_deep_pages(srv):
    tx = "/api/v2/search/spending_by_transaction/"
    body = {**TX_BODY, "filters": {"award_type_codes": ["A", "B", "C", "D"],
                                   "time_period": [{"start_date": str(RECENT), "end_date": str(RECENT)}]},
            "sort": "Mod", "order": "asc"}
    assert len(ask(srv, "POST", tx, body)["answer"]["results"]) == 4  # the whole result: any sort answers
    assert ask(srv, "POST", tx, {**body, "limit": 2}) == {"pass": "tx_text_sort_cut"}
    assert ask(srv, "POST", tx, {**body, "limit": 100, "page": 101}) == {"pass": "tx_past_window"}
    assert "answer" in ask(srv, "POST", tx, {**body, "sort": "Transaction Amount", "limit": 100, "page": 100})


def test_transaction_search_has_a_shorter_query_limit(srv, monkeypatch):
    from starlette.testclient import TestClient
    assert srv._path_seconds("/a/=3,/b/=x,=2,/c/=0") == {"/a/": 3.0}
    assert srv.PATH_SECONDS == {"/api/v2/search/spending_by_transaction/": 3.0}
    monkeypatch.setattr(srv, "PATH_SECONDS", {"/api/v2/search/spending_by_transaction/": 0.2})
    monkeypatch.setattr(srv, "_answer_sync", lambda *a: time.sleep(1.5) or {"answer": {}, "data_date": "x"})
    client = TestClient(srv.app)
    t = time.monotonic()
    r = client.post("/answer", json={"method": "POST", "path": "/api/v2/search/spending_by_transaction/",
                                     "body": {}, "seconds": 6}).json()
    assert r == {"pass": "timeout"} and time.monotonic() - t < 1.4


# ---------------------------------------------------------------------------
# Recipient profile and children (approximate, INEXACT only) and the CFDA / glossary autocompletes
# ---------------------------------------------------------------------------

def test_recipient_profile_and_children_from_transactions(srv):
    warm(srv)
    acme = srv._recipient_hash("UEIACME00001", None, True)
    parent = srv._recipient_hash("UEIPARENT001", None, True)[:-2] + "-P"
    p = ask(srv, "GET", f"/api/v2/recipient/{acme}/")["answer"]
    assert (p["name"], p["recipient_level"], p["uei"], p["parent_uei"], p["parent_id"]) == (
        "ACME CORP", "C", "UEIACME00001", "UEIPARENT001", parent)
    # Latest (12 months): the recent modification only; "all" adds the 2007 action and the IDV's base (0).
    assert (p["total_transaction_amount"], p["total_transactions"]) == (50.0, 1)
    a = ask(srv, "GET", f"/api/v2/recipient/{acme}/", params={"year": "all"})["answer"]
    assert a["total_transactions"] == 2  # the 2007 action is before FY2008, as live's "all"
    assert set(p["location"]) == {"address_line1", "address_line2", "address_line3", "foreign_province", "city_name",
                                  "county_name", "state_code", "zip", "zip4", "country_name", "country_code",
                                  "congressional_code"}
    pp = ask(srv, "GET", f"/api/v2/recipient/{parent}/")["answer"]
    assert pp["recipient_level"] == "P" and pp["parents"][0]["parent_id"] == parent and pp["total_transactions"] == 1
    kids = ask(srv, "GET", "/api/v2/recipient/children/UEIPARENT001/")["answer"]
    assert kids == [{"recipient_id": acme, "name": "ACME CORP", "duns": None, "uei": "UEIACME00001", "amount": 50.0,
                     "state_province": None}]
    assert ask(srv, "GET", "/api/v2/recipient/children/UEINOBODY001/") == {"pass": "recipient_children_none"}
    assert ask(srv, "GET", f"/api/v2/recipient/{acme}/", params={"year": "1999x"}) == {"pass": "recipient_year"}
    gone = srv._recipient_hash("UEINOBODY001", None, False)
    assert ask(srv, "GET", f"/api/v2/recipient/{gone}/") == {"pass": "recipient_not_recent"}
    assert srv._path_pattern("GET", f"/api/v2/recipient/{acme}/") == "/api/v2/recipient/{id}/"


def _ref_table(ra, rows, texts, match, key):
    """A snapshot as ref_snapshot.py writes it, from a fake live table in its own (physical) order."""
    answers = {t: [r for r in rows if match(t, r)][:500] for t in texts}
    out, edges, ok = ra.merge_order(list(answers.values()))
    now = dt.datetime.now(dt.timezone.utc).isoformat()
    return {"fetched_at": now, "checked_at": now, "complete": True, "verified": True, "consistent": ok,
            "rows": out, "edges": edges, "envelope": {}, "open_nodes": [], "titles_complete": True}


CFDA_ROWS = [  # table order on purpose not by number
    {"program_number": "93.778", "program_title": "Medical Assistance Program", "popular_name": "Medicaid"},
    {"program_number": "10.555", "program_title": "National School Lunch Program", "popular_name": None},
    {"program_number": "84.063", "program_title": "Federal Pell Grant Program", "popular_name": "Pell"},
    {"program_number": "20.205", "program_title": "Highway Planning and Construction", "popular_name": None},
    {"program_number": "10.551", "program_title": "Supplemental Nutrition Assistance Program", "popular_name": "SNAP"},
]
GLOSSARY_ROWS = [{"term": t, "slug": t.lower().replace(" ", "-"), "data_act_term": None, "plain": "p " + t,
                  "official": None, "resources": None}
                 for t in ("Obligation", "Award", "Outlay", "Program Activity", "Budget Authority")]


def _cfda_match(t, r):
    up = t.upper()
    if t.replace(".", "").isnumeric():
        return up in r["program_number"]
    return up in r["program_title"].upper() or up in (r["popular_name"] or "").upper()


def test_cfda_autocomplete_from_the_snapshot(srv, monkeypatch):
    ra = srv.ra
    texts = list("0123456789") + list("abcdefghijklmnopqrstuvwxyz")
    snap = _ref_table(ra, CFDA_ROWS, texts, _cfda_match, "program_number")
    monkeypatch.setattr(srv.SNAP, "loaded_at", time.monotonic() + 3600)
    monkeypatch.setitem(srv.SNAP.answers_ref, "cfda", snap)

    def ac(text, limit=10):
        srv._CACHE.clear()
        return srv._answer_sync("POST", "/api/v2/autocomplete/cfda/", {}, {"search_text": text, "limit": limit})
    # Digits (and dots) search program numbers only; other text titles and popular names, in table order.
    assert ac("10.55")["answer"] == {"results": [CFDA_ROWS[1], CFDA_ROWS[4]]}
    assert ac("10.55", 1)["answer"] == {"results": [CFDA_ROWS[1]]}
    assert ac("program")["answer"]["results"] == [CFDA_ROWS[0], CFDA_ROWS[1], CFDA_ROWS[2], CFDA_ROWS[4]]
    assert ac("snap")["answer"] == {"results": [CFDA_ROWS[4]]}  # popular name
    assert ac("medicaid")["answer"]["results"][0]["program_number"] == "93.778"
    assert ac("zzz")["answer"] == {"results": []}
    # Old, unverified or missing snapshots pass; so does an order the snapshot never saw.
    monkeypatch.setitem(srv.SNAP.answers_ref, "cfda", {**snap, "checked_at": "2020-01-01T00:00:00+00:00"})
    assert ac("snap") == {"pass": "cfda_snapshot_old"}
    monkeypatch.setitem(srv.SNAP.answers_ref, "cfda", {**snap, "verified": False})
    assert ac("snap") == {"pass": "cfda_snapshot_unverified"}
    monkeypatch.setitem(srv.SNAP.answers_ref, "cfda", {**snap, "edges": []})
    assert ac("snap")["answer"]["results"] == [CFDA_ROWS[4]]  # one row: no order to prove
    assert ac("10.55") == {"pass": "order_unknown"}
    # Open regions (a full "93." page): numbers that could fall there and every title search pass.
    monkeypatch.setitem(srv.SNAP.answers_ref, "cfda", {**snap, "open_nodes": ["93."], "titles_complete": False})
    assert ac("10.55")["answer"]["results"] == [CFDA_ROWS[1], CFDA_ROWS[4]]
    assert ac("93") == {"pass": "cfda_numbers_incomplete"} and ac("snap") == {"pass": "cfda_titles_incomplete"}
    # As many matches as live's page cap: live's cut is not proven, so the copy passes.
    monkeypatch.setitem(srv.SNAP.answers_ref, "cfda", {**snap, "page_cap": 2})
    assert ac("10.55") == {"pass": "cfda_cap_page"} and ac("snap")["answer"]["results"] == [CFDA_ROWS[4]]
    monkeypatch.setitem(srv.SNAP.answers_ref, "cfda", {k: v for k, v in snap.items() if k != "open_nodes"})
    assert ac("snap") == {"pass": "cfda_snapshot_format"}
    monkeypatch.delitem(srv.SNAP.answers_ref, "cfda")
    assert ac("snap") == {"pass": "no_cfda_snapshot"}
    assert srv._path_pattern("POST", "/api/v2/autocomplete/cfda/") == "/api/v2/autocomplete/cfda/"


def test_glossary_autocomplete_from_the_snapshot(srv, monkeypatch):
    ra = srv.ra
    snap = _ref_table(ra, GLOSSARY_ROWS, list("abcdefghijklmnopqrstuvwxyz0123456789"),
                      lambda t, r: t.upper() in r["term"].upper(), "term")
    monkeypatch.setattr(srv.SNAP, "loaded_at", time.monotonic() + 3600)
    monkeypatch.setitem(srv.SNAP.answers_ref, "glossary", snap)

    def ac(text, limit=10):
        srv._CACHE.clear()
        return srv._answer_sync("POST", "/api/v2/autocomplete/glossary/", {}, {"search_text": text, "limit": limit})
    a = ac("ou")["answer"]
    assert a == {"search_text": "ou", "results": ["Outlay"], "count": 1, "matched_terms": [GLOSSARY_ROWS[2]]}
    a = ac("o", 2)["answer"]
    # matched_terms: table order, cut at the limit; results: every match sorted by term, then cut.
    assert [r["term"] for r in a["matched_terms"]] == ["Obligation", "Outlay"]
    assert a["results"] == ["Budget Authority", "Obligation"] and a["count"] == 2
    assert ac("BUDGET")["answer"]["results"] == ["Budget Authority"]
    assert ac("nothing")["answer"] == {"search_text": "nothing", "results": [], "count": 0, "matched_terms": []}
    assert ac("o", 0) == {"pass": "limit"}
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=9)).isoformat()
    monkeypatch.setitem(srv.SNAP.answers_ref, "glossary", {**snap, "checked_at": old})
    assert ac("ou") == {"pass": "glossary_snapshot_old"}


# Live's glossary on the origin server, 2026-12-20: "a", limit 10, and "obligation".
LIVE_A_RESULTS = ["Account Balance (File A)", "Account Breakdown by Award (File C)",
                  "Account Breakdown by Program Activity & Object Class (File B)", "Acquisition of Assets",
                  "Action Date", "Action Type", "Agency", "Agency Identifier",
                  "Allocation Transfer Agency (ATA) Identifier", "Appropriation"]


def test_glossary_results_are_every_match_in_term_order(srv, monkeypatch):
    table = ["Task Order Contract", "Transaction", "Transaction Description", "Treasury Account Symbol (TAS)",
             "Ultimate Parent Legal Entity Name", "Unlinked Award", "Account Balance (File A)",
             "Federal Action Obligation", "Deobligation", "Obligation"] + LIVE_A_RESULTS[1:][::-1]
    rows = [{"term": t, "slug": None, "data_act_term": None, "plain": "x", "official": None, "resources": None}
            for t in table]
    snap = _ref_table(srv.ra, rows, list("abcdefghijklmnopqrstuvwxyz0123456789"),
                      lambda t, r: t.upper() in r["term"].upper(), "term")
    monkeypatch.setattr(srv.SNAP, "loaded_at", time.monotonic() + 3600)
    monkeypatch.setitem(srv.SNAP.answers_ref, "glossary", snap)

    def ac(text, limit=10):
        srv._CACHE.clear()
        return srv._answer_sync("POST", "/api/v2/autocomplete/glossary/", {}, {"search_text": text, "limit": limit})
    a = ac("a")["answer"]
    assert a["results"] == LIVE_A_RESULTS and a["count"] == 10
    assert [r["term"] for r in a["matched_terms"]][:7] == table[:7]
    o = ac("obligation")["answer"]
    assert o["results"] == ["Deobligation", "Federal Action Obligation", "Obligation"] and o["count"] == 3
    assert [r["term"] for r in o["matched_terms"]] == ["Federal Action Obligation", "Deobligation", "Obligation"]


def test_glossary_term_order_passes_when_collations_disagree(srv):
    ra = srv.ra
    assert ra.sorted_terms(["Obligation", "Deobligation", "Federal Action Obligation"], 10) == [
        "Deobligation", "Federal Action Obligation", "Obligation"]
    for terms in (["Award Type", "Awarding Agency"],            # C: space first; glibc ignores it (AWARDI < AWARDT)
                  ["abc", "ABD"],                             # C puts upper case first, a locale does not
                  ["Caf\u00e9", "Cafe"],                      # non-ASCII
                  ["A-B", "AB"]):                             # tie once punctuation is ignored
        try:
            ra.sorted_terms(terms, 10)
            raise AssertionError(terms)
        except ra.Pass as e:
            assert str(e) == "term_order_collation"
    # A cut that is the same under every collation answers even when later terms would disagree.
    assert ra.sorted_terms(["Agency", "abd", "ABC"], 1) == ["ABC"]
    try:
        ra.sorted_terms(["Agency", "abd", "ABC"], 2)  # C: ABC, Agency; a locale: ABC, abd
        raise AssertionError("should pass")
    except ra.Pass:
        pass


SUB_META = {"complete": True, "complete_kinds": ["awarding", "funding"], "toptier_ids_verified": True,
            "toptier_agency_ids": {"097": 126, "047": 140},
            "id_by_subtier_code": {"2100": 1188, "4732": 633},
            "subtier_code_by_name": {"Department of the Army": ["2100"], "Federal Acquisition Service": ["4732"]}}


def _sub_ref(srv, monkeypatch, meta=None, rows=None):
    rows = rows if rows is not None else [
        {**_agency_row(1188, "Department of Defense", "097", "DOD", "Department of the Army", "USA", False,
                       ["awarding"]), "subtier_code": "2100", "toptier_agency_id": 126},
        {**_agency_row(633, "General Services Administration", "047", "GSA", "Federal Acquisition Service", "FAS",
                       False, ["awarding"]), "subtier_code": "4732", "toptier_agency_id": 140}]
    meta = {**SUB_META, **(meta or {})}
    monkeypatch.setitem(srv.SNAP.ref, "agencies", rows)
    monkeypatch.setitem(srv.SNAP.ref_meta, "agencies", {**meta, "rows": rows})
    srv._ref_tables.pop("subagency", None)


ARMY = {"id": 1188, "code": "USA", "name": "Department of the Army", "agency_id": 126, "agency_abbreviation": "DOD",
        "agency_name": "Department of Defense", "agency_slug": "department-of-defense",
        "subagency_slug": "department-of-the-army", "amount": 999.0, "total_outlays": None}


@pytest.fixture
def sub_srv(srv, monkeypatch):
    _sub_ref(srv, monkeypatch)
    yield srv
    srv._ref_tables.pop("subagency", None)


def test_sub_agency_categories_from_the_reference(sub_srv, monkeypatch):
    # Live groups on the sub-tier code and names each row from its agency tables, agency_id being the top-tier
    # agency's own table id (DoD 126) from bulk_download/list_agencies (ref_snapshot.py, 2026-12-20).
    srv = sub_srv
    path = "/api/v2/search/spending_by_category/awarding_subagency/"
    period = [{"start_date": "2007-10-01", "end_date": str(TODAY)}]
    body = {"filters": {"award_type_codes": ["A", "B", "C", "D"], "time_period": period}, "limit": 10, "page": 1}
    a = ask(srv, "POST", path, body)["answer"]
    fas = {"id": 633, "code": "FAS", "name": "Federal Acquisition Service", "agency_id": 140,
           "agency_abbreviation": "GSA", "agency_name": "General Services Administration",
           "agency_slug": "general-services-administration", "subagency_slug": "federal-acquisition-service",
           "amount": 85.0, "total_outlays": None}
    assert a["results"] == [ARMY, fas] and a["category"] == "awarding_subagency"
    assert list(a["results"][0]) == list(ARMY)
    assert a["page_metadata"]["hasNext"] is False
    # Paging: page 2 of 1 is FAS; page 1 has a next page.
    p1 = ask(srv, "POST", path, {**body, "limit": 1})["answer"]
    assert p1["results"] == [ARMY] and p1["page_metadata"]["hasNext"] is True
    p2 = ask(srv, "POST", path, {**body, "limit": 1, "page": 2})["answer"]
    assert p2["results"] == [fas] and p2["page_metadata"]["hasPrevious"] is True and not p2["page_metadata"]["hasNext"]
    # Keywords go to live, as for every category.
    kw = ask(srv, "POST", path, {**body, "filters": {**body["filters"], "keywords": ["sonar"]}})
    assert kw == {"pass": "category_keywords"}
    # The fixture's funding rows have no sub-tier code: no bucket (live's terms aggregation skips missing keys).
    f = ask(srv, "POST", "/api/v2/search/spending_by_category/funding_subagency/", body)["answer"]
    assert f["results"] == [] and f["category"] == "funding_subagency"


def test_sub_agency_rows_that_cannot_be_proven_pass(sub_srv, monkeypatch):
    srv = sub_srv
    path = "/api/v2/search/spending_by_category/awarding_subagency/"
    body = {"filters": {"award_type_codes": ["A", "B", "C", "D"],
                        "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]}, "limit": 10}

    def asks(**meta):
        _sub_ref(srv, monkeypatch, meta)
        return ask(srv, "POST", path, body)

    # The self-check failed or the field is missing: every sub-agency category passes.
    assert asks(toptier_ids_verified=False) == {"pass": "no_subagency_reference"}
    _sub_ref(srv, monkeypatch)
    del srv.SNAP.ref_meta["agencies"]["toptier_ids_verified"]
    srv._ref_tables.pop("subagency", None)
    assert ask(srv, "POST", path, body) == {"pass": "no_subagency_reference"}
    # A code the reference lacks, or a name with two known codes (live's autocomplete merges same-named sub-tiers,
    # so the id is not proven).
    assert asks(id_by_subtier_code={"2100": 1188}) == {"pass": "category_subagency_unknown_code"}
    assert asks(subtier_code_by_name={"Department of the Army": ["2100"],
                                      "Federal Acquisition Service": ["4732", "4740"]}) == {
        "pass": "category_subagency_unknown_code"}
    # The FAS case on the origin server (2026-12-20, NAICS 541512 FY2026): its top tier gives the name three codes
    # and its agency row none; said as its own reason.
    assert asks(subtier_codes_by_toptier={"097": {"DEPARTMENT OF THE ARMY": ["2100"]},
                                          "047": {"FEDERAL ACQUISITION SERVICE": ["4730", "4732", "4735"]}},
                id_by_subtier_code={"2100": 1188}) == {"pass": "category_subagency_shared_name"}
    # A row without its top-tier table id.
    _sub_ref(srv, monkeypatch, rows=[
        {**_agency_row(1188, "Department of Defense", "097", "DOD", "Department of the Army", "USA", False,
                       ["awarding"]), "subtier_code": "2100", "toptier_agency_id": 126},
        {**_agency_row(633, "General Services Administration", "047", "GSA", "Federal Acquisition Service", "FAS",
                       False, ["awarding"]), "subtier_code": "4732"}])
    assert ask(srv, "POST", path, body) == {"pass": "category_subagency_unknown_code"}
    # The transactions' sub-tier name differs from the reference's (renamed): not proven.
    _sub_ref(srv, monkeypatch, rows=[
        {**_agency_row(1188, "Department of Defense", "097", "DOD", "Department of the Army", "USA", False,
                       ["awarding"]), "subtier_code": "2100", "toptier_agency_id": 126},
        {**_agency_row(633, "General Services Administration", "047", "GSA", "Federal Acquisition Svc", "FAS",
                       False, ["awarding"]), "subtier_code": "4732", "toptier_agency_id": 140}],
             meta={"subtier_code_by_name": {"Department of the Army": ["2100"], "Federal Acquisition Svc": ["4732"]}})
    assert ask(srv, "POST", path, body) == {"pass": "category_subagency_names"}
    # Equal amounts in or at the edge of the page: live's order among them is not known.
    _sub_ref(srv, monkeypatch)
    from decimal import Decimal
    rows = [("2100", Decimal(5), "Department of the Army", "Department of the Army", "097", "097"),
            ("4732", Decimal(5), "Federal Acquisition Service", "Federal Acquisition Service", "047", "047")]
    monkeypatch.setattr(srv, "_category_rows", lambda *a, **k: rows)
    assert ask(srv, "POST", path, {**body, "limit": 1}) == {"pass": "category_subagency_ties"}


FAS_SHARED = {"subtier_codes_by_toptier": {"097": {"DEPARTMENT OF THE ARMY": ["2100"]},
                                           "047": {"FEDERAL ACQUISITION SERVICE": ["4730", "4732", "4735"]}},
              "id_by_subtier_code": {"2100": 1188}}
FAS_PROOF = {"id": 634, "subtier_name": "Federal Acquisition Service", "subtier_abbreviation": "FAS",
             "toptier_code": "047", "toptier_name": "General Services Administration", "toptier_abbreviation": "GSA",
             "toptier_agency_id": 140, "award": "CONT_AWD_X", "source": "award detail"}


def test_shared_name_codes_are_named_from_their_award_detail_proof(sub_srv, monkeypatch):
    # PR #495: ref_snapshot.py proves each shared-name code's agency row from one award detail (agencies.json
    # shared_name_codes). The fixture's 4732 rows then answer with the proof's id; any doubt about a proof passes.
    import ref_snapshot as rs
    srv = sub_srv
    path = "/api/v2/search/spending_by_category/awarding_subagency/"
    body = {"filters": {"award_type_codes": ["A", "B", "C", "D"],
                        "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]}, "limit": 10}
    fas_row = {**_agency_row(633, "General Services Administration", "047", "GSA", "Federal Acquisition Service",
                             "FAS", False, ["awarding"]), "toptier_agency_id": 140}  # live's merged row: no code
    rows = [{**_agency_row(1188, "Department of Defense", "097", "DOD", "Department of the Army", "USA", False,
                           ["awarding"]), "subtier_code": "2100", "toptier_agency_id": 126}, fas_row]

    def asks(proofs, extra_rows=(), **meta):
        _sub_ref(srv, monkeypatch, {**FAS_SHARED, "shared_name_codes": proofs, **meta}, rows=rows + list(extra_rows))
        srv._CACHE.clear()  # the reference changed without a new file time
        return ask(srv, "POST", path, body)

    a = asks({"4732": FAS_PROOF})["answer"]
    fas = {"id": 634, "code": "FAS", "name": "Federal Acquisition Service", "agency_id": 140,
           "agency_abbreviation": "GSA", "agency_name": "General Services Administration",
           "agency_slug": "general-services-administration", "subagency_slug": "federal-acquisition-service",
           "amount": 85.0, "total_outlays": None}
    assert a["results"] == [ARMY, fas]
    assert list(a["results"][1]) == list(ARMY)
    meta = srv.SNAP.ref_meta["agencies"]
    assert sorted(srv._subagency_names()) == ["2100", "4732"]
    assert rs.subtier_coverage(meta)["codes_named"] == 2
    # The proof's id may be the merged row's own (633, no code): still one-to-one.
    assert asks({"4732": dict(FAS_PROOF, id=633)})["answer"]["results"][1]["id"] == 633
    # No proof, or one that does not hold up: the code passes as a shared name, as before.
    shared = {"pass": "category_subagency_shared_name"}
    assert asks({}) == shared
    assert asks({"4730": FAS_PROOF}) == shared                                   # another code's proof
    assert asks({"4732": dict(FAS_PROOF, toptier_agency_id=141)}) == shared      # top-tier table id differs
    assert asks({"4732": dict(FAS_PROOF, toptier_agency_id=True)}) == shared
    assert asks({"4732": dict(FAS_PROOF, id="634")}) == shared                    # not an integer id
    assert asks({"4732": dict(FAS_PROOF, id=1188)}) == shared                     # the Army's row (code 2100)
    assert asks({"4732": dict(FAS_PROOF, subtier_name="")}) == shared
    assert asks({"4732": dict(FAS_PROOF, toptier_name=None)}) == shared
    assert asks({"4732": dict(FAS_PROOF, toptier_code="097")}) == shared         # not a shared name there
    assert asks({"4732": dict(FAS_PROOF, subtier_name="Public Buildings Service")}) == shared
    assert asks({"4732": FAS_PROOF, "4735": dict(FAS_PROOF, award="CONT_AWD_Y")}) == shared  # one id, two codes
    assert asks({"4732": FAS_PROOF}, subtier_codes_by_toptier={
        "097": {"DEPARTMENT OF THE ARMY": ["2100"]}, "047": {"FEDERAL ACQUISITION SERVICE": ["4732"]}}) == {
        "pass": "category_subagency_unknown_code"}                                # the name has one code only
    # The id is a known row of another top tier or name.
    other = {**_agency_row(634, "General Services Administration", "047", "GSA", "Public Buildings Service", "PBS",
                           False, ["awarding"]), "toptier_agency_id": 140}
    assert asks({"4732": FAS_PROOF}, extra_rows=[other]) == shared
    # The file's own checks failed: nothing is named, proofs included.
    assert asks({"4732": FAS_PROOF}, toptier_ids_verified=False) == {"pass": "no_subagency_reference"}


def test_sub_agency_names_judge_other_codes_within_the_top_tier(sub_srv, monkeypatch):
    # Live merges same-named sub-tiers only within a top tier (mv_agency_autocomplete groups by top tier and
    # upper(name)), so a name another top tier also uses (with its own code) does not make a code unproven when the
    # file has subtier_codes_by_toptier. Without that map (older files) any other code for the name still passes.
    import ref_snapshot as rs
    srv = sub_srv
    shared = {"Department of the Army": ["2100", "9999"], "Federal Acquisition Service": ["4732"]}
    _sub_ref(srv, monkeypatch, {"subtier_code_by_name": shared})
    assert sorted(srv._subagency_names()) == ["4732"]
    by_top = {"097": {"DEPARTMENT OF THE ARMY": ["2100"]}, "047": {"FEDERAL ACQUISITION SERVICE": ["4732"]}}
    _sub_ref(srv, monkeypatch, {"subtier_code_by_name": shared, "subtier_codes_by_toptier": by_top})
    assert sorted(srv._subagency_names()) == ["2100", "4732"]
    meta = srv.SNAP.ref_meta["agencies"]
    assert rs.subtier_coverage(meta)["codes_named"] == len(srv._subagency_names())
    # Two codes for the name within its own top tier: not proven.
    _sub_ref(srv, monkeypatch, {"subtier_codes_by_toptier": {**by_top, "097": {"DEPARTMENT OF THE ARMY": ["2100",
                                                                                                         "2101"]}}})
    assert sorted(srv._subagency_names()) == ["4732"]
    meta = srv.SNAP.ref_meta["agencies"]
    cov = rs.subtier_coverage(meta)
    # 2101 is on no agency row: known (the autocompletes gave it) and not named.
    assert cov["codes_named"] == 1 and cov["unnamed_codes"] == {"2100": "the name has another code in its top tier",
                                                                "2101": "the name has several codes in its top tier"}
    assert cov["codes_known"] == 3


def test_slugify_matches_django():
    import server
    assert server._slugify("Federal Prison System / Bureau of Prisons") == "federal-prison-system-bureau-of-prisons"
    assert server._slugify("Bureau of Alcohol, Tobacco, Firearms and Explosives") == \
        "bureau-of-alcohol-tobacco-firearms-and-explosives"
    assert server._slugify("U.S. Marshals Service") == "us-marshals-service"
    assert server._slugify("Office of the Secretary - Café") == "office-of-the-secretary-cafe"


# FPDS re-reports (server._rekeyed_compute). As N0001923F2625 on 2026-12-17/18: FPDS deleted the order's _4/_5
# records and entered mod 0 again as transaction 0 after the base's source files; the copy still holds the _4/_5
# records (P00001's too, not entered again yet). Live and the FPDS feed hold only the new record.
REKEY_KEY = "CONT_AWD_N1_9700_IDVN_9700"


def _rekey_rows():
    navy = dict(award_id_piid="N1", award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER",
                parent_award_id_piid="IDVN", parent_award_agency_id="9700", recipient_name="DELTA CORP",
                recipient_uei="UEIDELTA0001", awarding_agency_name="Department of Defense", awarding_agency_code="097",
                awarding_sub_agency_name="Department of the Navy", awarding_sub_agency_code="1700",
                funding_agency_name="Department of Defense", funding_agency_code="097",
                funding_sub_agency_name="Department of the Navy", funding_sub_agency_code="1700")
    first = str(SOURCE_DAY - dt.timedelta(days=400))
    late = SOURCE_DAY + dt.timedelta(days=1)
    corrected = dict(navy, award_id_piid="N2", parent_award_id_piid=None, parent_award_agency_id=None)
    return [
        _tx("CONT_IDV_IDVN_9700", "9700_-NONE-_IDVN_0_-NONE-_0", first, 0, initial_report_date=first,
            **dict(navy, award_id_piid="IDVN", award_or_idv_flag="IDV", award_type_code=None, idv_type_code="B",
                   idv_type="IDC", parent_award_id_piid=None, parent_award_agency_id=None)),
        # Its oldest record names the recipient before a rename and has its own description.
        _tx(REKEY_KEY, "9700_9700_N1_0_IDVN_4", first, 60, initial_report_date=first,
            **dict(navy, recipient_name="ECHO MARINE", transaction_description="PERISCOPE OVERHAUL")),
        _tx(REKEY_KEY, "9700_9700_N1_0_IDVN_5", first, 40, initial_report_date=first, **navy),
        _tx(REKEY_KEY, "9700_9700_N1_0_IDVN_0", first, 100, initial_report_date=str(late), **navy),
        _tx(REKEY_KEY, "9700_9700_N1_P00001_IDVN_4", str(RECENT), 7, mod="P00001", initial_report_date=str(RECENT),
            **navy),
        # Two records of one mod first reported days apart, both before the source files: FPDS kept both.
        _tx("CONT_AWD_N2_9700_-NONE-_-NONE-", "9700_-NONE-_N2_0_-NONE-_1", first, 5, initial_report_date=first,
            **corrected),
        _tx("CONT_AWD_N2_9700_-NONE-_-NONE-", "9700_-NONE-_N2_0_-NONE-_2", first, 6,
            initial_report_date=str(SOURCE_DAY - dt.timedelta(days=30)), **corrected),
    ]


def _outlay_rows():
    def one(n, amount, outlay, accounts, **kw):
        return _tx(f"CONT_AWD_{n}_4732_-NONE-_-NONE-", f"T-{n}", str(RECENT), amount, award_id_piid=n,
                   award_or_idv_flag="AWARD", award_type_code="D", recipient_name="OUTLAY CO", recipient_uei="UEIOUTLAY001",
                   total_dollars_obligated=amount, total_outlayed_amount_for_overall_award=outlay,
                   treasury_accounts_funding_this_award=accounts, **kw)
    return [one("OUT1", 40, 12.5, "047-X-4534-001", product_or_service_code="R702",
                product_or_service_code_description="DATA COLLECTION SERVICES"),
            one("OUT2", 30, None, "047-X-4534-001", product_or_service_code="ZZ99",
                product_or_service_code_description="AS FILED"),
            one("OUT3", 20, None, None), one("OUT4", 10, 0, "047-X-4534-001")]


def test_blank_outlays_and_psc_names_read_as_live_shows_them(srv, tmp_path, monkeypatch):
    """2026-12-24: 27 of 43 award searches differed from live only here. The files leave an outlay blank both when it
    is 0 and when no agency has reported the award's accounts; live shows 0 and null."""
    monkeypatch.setattr(sys.modules[__name__], "_rows", lambda base=_rows: base() + _outlay_rows())
    _build(tmp_path, srv)
    os.rename(tmp_path / "base-test", tmp_path / "base-outlay")
    m = json.loads((tmp_path / "manifest.json").read_text())
    (tmp_path / "manifest.json").write_text(json.dumps({**m, "base": "base-outlay"}))
    with monkeypatch.context() as mp:
        mp.setattr(srv, "DATA_DIR", str(tmp_path))
        mp.setattr(srv, "_psc_names", lambda: {"R702": "SUPPORT- MANAGEMENT: DATA COLLECTION"})
        srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
        srv.SNAP.refresh()

        def search(fields, **kw):
            return ask(srv, "POST", "/api/v2/search/spending_by_award/", {
                "filters": {"recipient_search_text": ["outlay co"], "award_type_codes": ["A", "B", "C", "D"]},
                "fields": fields, "sort": "Award Amount", "order": "desc", "limit": 10, "page": 1, **kw})
        got = search(["Award ID", "Total Outlays", "PSC"])["answer"]["results"]
        assert [(r["Award ID"], r["Total Outlays"]) for r in got] == [
            ("OUT1", 12.5), ("OUT2", 0.0), ("OUT3", None), ("OUT4", 0.0)]
        assert [r["PSC"] and r["PSC"]["description"] for r in got] == [
            "SUPPORT- MANAGEMENT: DATA COLLECTION", "AS FILED", None, None]
        # Sorted by outlay, a page is live's only while it stays among the reported amounts.
        by = {"sort": "Total Outlays"}
        assert search(["Award ID", "Total Outlays"], **by) == {"pass": "outlay_sort_blank"}
        assert search(["Award ID"], limit=1, **by) == {"pass": "outlay_sort_blank"}  # the next row decides hasNext
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()


@pytest.fixture
def rekey_srv(srv, tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "_rows", lambda base=_rows: base() + _rekey_rows())
    _build(tmp_path, srv)
    os.rename(tmp_path / "base-test", tmp_path / "base-rekey")
    m = json.loads((tmp_path / "manifest.json").read_text())
    (tmp_path / "manifest.json").write_text(json.dumps({**m, "base": "base-rekey"}))
    monkeypatch.setattr(srv, "DATA_DIR", str(tmp_path))
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()
    yield srv
    monkeypatch.undo()
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()


def test_rekey_cutoff_reads_the_oldest_source_file(srv, tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "DATA_DIR", str(tmp_path))
    (tmp_path / "b").mkdir()
    (tmp_path / "b" / "base.json").write_text(json.dumps({"source_files": [
        "All_PrimeTransactions_2026-12-18_H15M47S44341011.duckdb", "FY2007_All_Contracts_Full_20261215.duckdb",
        "FY2023_All_Contracts_Full_20261218.duckdb"]}))
    assert srv._rekey_cutoff("b") == dt.date(2026, 12, 8)  # the oldest file less the margin
    (tmp_path / "b" / "base.json").write_text(json.dumps({"source_files": ["copy.duckdb"]}))
    assert srv._rekey_cutoff("b") is None
    assert srv._rekey_cutoff("missing") is None


def test_rekeyed_award_found(rekey_srv):
    srv = rekey_srv
    db, _ = srv._connections()
    got = srv._rekeyed_compute(db, srv._warm_key())
    assert got["keys"] == (REKEY_KEY,)  # N2's later record came before the source files: kept
    n = db.execute("SELECT count(*) FROM tx WHERE contract_award_unique_key = ?", [REKEY_KEY]).fetchone()[0]
    assert len(got["rowids"]) == n == 4  # the IDV's own record is not part of the order


def test_answers_reading_a_rekeyed_award_pass(rekey_srv):
    srv = rekey_srv
    wide = [{"start_date": "2007-10-01", "end_date": str(TODAY)}]
    recent = [{"start_date": str(RECENT), "end_date": str(TODAY)}]
    codes = ["A", "B", "C", "D"]
    dod = [{"type": "awarding", "tier": "toptier", "name": "Department of Defense"}]
    gsa = [{"type": "awarding", "tier": "toptier", "name": "General Services Administration"}]
    pend = {"pass": "pending_fpds_deletes"}
    for cat in ("awarding_agency", "funding_agency", "recipient", "psc"):
        assert ask(srv, "POST", f"/api/v2/search/spending_by_category/{cat}/",
                   {"filters": {"award_type_codes": codes, "time_period": wide}}) == pend, cat
    cat = "/api/v2/search/spending_by_category/awarding_agency/"
    # P00001 alone (deleted in FPDS, not entered again) is enough.
    assert ask(srv, "POST", cat, {"filters": {"award_type_codes": codes, "time_period": recent, "agencies": dod}}) == pend
    # Filters no transaction of the award meets: answered.
    a = ask(srv, "POST", cat, {"filters": {"award_type_codes": codes, "time_period": wide, "agencies": gsa}})
    assert a["answer"]["results"][0]["name"] == "General Services Administration"
    sot = "/api/v2/search/spending_over_time/"
    assert ask(srv, "POST", sot, {"group": "fiscal_year", "filters": {"award_type_codes": codes, "time_period": wide,
                                                                      "agencies": dod}}) == pend
    assert ask(srv, "POST", sot, {"group": "fiscal_year", "filters": {"time_period": wide}}) == pend
    assert "answer" in ask(srv, "POST", sot, {"group": "fiscal_year", "filters": {
        "award_type_codes": codes, "time_period": wide, "agencies": gsa}})
    tx = {"filters": {"award_type_codes": codes, "time_period": wide}, "fields": ["Award ID", "Transaction Amount"],
          "sort": "Transaction Amount", "limit": 10}
    assert ask(srv, "POST", "/api/v2/search/spending_by_transaction/", tx) == pend
    aw = {"filters": {"award_type_codes": codes, "time_period": wide}, "fields": ["Award ID", "Award Amount"],
          "limit": 10}
    assert ask(srv, "POST", "/api/v2/search/spending_by_award/", aw) == pend
    assert "answer" in ask(srv, "POST", "/api/v2/search/spending_by_award/",
                           {**aw, "filters": {**aw["filters"], "agencies": gsa}})
    assert ask(srv, "POST", "/api/v2/transactions/", {"award_id": REKEY_KEY, "limit": 10}) == pend
    assert ask(srv, "GET", f"/api/v2/awards/{REKEY_KEY}/") == pend
    assert "answer" in ask(srv, "POST", "/api/v2/transactions/", {"award_id": "CONT_AWD_TO1_4732_GS00Q14_4732"})
    # The parent IDV's rollups and child lists read the order too.
    assert ask(srv, "GET", "/api/v2/idvs/amounts/CONT_IDV_IDVN_9700/") == pend
    assert ask(srv, "POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_IDVN_9700", "type": "child_awards"}) == pend
    assert ask(srv, "POST", "/api/v2/idvs/activity/", {"award_id": "CONT_IDV_IDVN_9700"}) == pend
    assert "answer" in ask(srv, "GET", "/api/v2/idvs/amounts/CONT_IDV_GS00Q14_4732/")
    assert "answer" in ask(srv, "POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_GS00Q14_4732",
                                                                 "type": "child_awards"})


def test_rekey_guard_reads_the_answers_own_filters(rekey_srv):
    """Only questions a transaction of the re-reported award could change pass: keywords and recipient text are
    matched against every transaction of the award (its award-level text after FPDS's deletes is one of them)."""
    srv = rekey_srv
    wide = [{"start_date": "2007-10-01", "end_date": str(TODAY)}]
    codes = ["A", "B", "C", "D"]
    dod = [{"type": "awarding", "tier": "toptier", "name": "Department of Defense"}]
    pend = {"pass": "pending_fpds_deletes"}
    sbt = "/api/v2/search/spending_by_transaction/"
    tx = {"filters": {"award_type_codes": codes, "time_period": wide}, "fields": ["Award ID", "Transaction Amount"],
          "sort": "Transaction Amount", "limit": 10}
    # A keyword no transaction of the order matches: answered (the old guard left keywords out and passed).
    got = ask(srv, "POST", sbt, {**tx, "filters": {**tx["filters"], "keywords": ["sonar"]}})
    assert got["answer"]["results"] and all(r["Award ID"] != "N1" for r in got["answer"]["results"])
    assert "answer" in ask(srv, "POST", sbt, {**tx, "filters": {**tx["filters"], "keywords": ["zzzunmatched"]}})
    # Its own description (a record FPDS deleted), or the name on an older record (the award's text once the newer
    # ones are deleted): pass.
    assert ask(srv, "POST", sbt, {**tx, "filters": {**tx["filters"], "keywords": ["periscope"]}}) == pend
    assert ask(srv, "POST", sbt, {**tx, "filters": {**tx["filters"], "keywords": ["echo marine"]}}) == pend
    assert ask(srv, "POST", sbt, {**tx, "filters": {**tx["filters"], "keywords": ["delta corp"]}}) == pend
    # A matched transaction outside the window: answered.
    old = [{"start_date": str(RECENT - dt.timedelta(days=5)), "end_date": str(TODAY)}]
    assert "answer" in ask(srv, "POST", sbt, {**tx, "filters": {**tx["filters"], "time_period": old,
                                                                 "keywords": ["periscope"]}})
    # Recipient text: by any transaction's name, in categories, transaction rows, award search and the trend.
    cat = "/api/v2/search/spending_by_category/awarding_agency/"
    for who, want in ((["ECHO MARINE"], pend), (["DELTA CORP"], pend), (["ACME"], None)):
        f = {"award_type_codes": codes, "time_period": wide, "recipient_search_text": who}
        for path, body in ((cat, {"filters": f}), (sbt, {**tx, "filters": f}),
                           ("/api/v2/search/spending_by_award/", {"filters": f, "fields": ["Award ID"], "limit": 10}),
                           ("/api/v2/search/spending_over_time/", {"group": "fiscal_year", "filters": f})):
            got = ask(srv, "POST", path, body)
            assert (got == want) if want else ("answer" in got), (who, path, got)
    # Trend over IDVs only: the order is a contract, so it is not summed (the old guard read every award type).
    sot = "/api/v2/search/spending_over_time/"
    idvs = ["IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C", "IDV_C", "IDV_D", "IDV_E"]
    assert "answer" in ask(srv, "POST", sot, {"group": "fiscal_year", "filters": {
        "award_type_codes": idvs, "time_period": wide, "agencies": dod}})
    assert ask(srv, "POST", sot, {"group": "fiscal_year", "filters": {
        "award_type_codes": ["C"], "time_period": wide, "agencies": dod}}) == pend
    assert "answer" in ask(srv, "POST", sot, {"group": "fiscal_year", "filters": {
        "award_type_codes": ["A"], "time_period": wide, "agencies": dod}})


def test_rekey_award_search_tries_each_transaction_as_the_award(rekey_srv):
    """The award's row after the deletes is one of its transactions with sums not known: an award-amount bound it
    misses now can still pass, and a filter none of its transactions meets is answered."""
    srv = rekey_srv
    wide = [{"start_date": "2007-10-01", "end_date": str(TODAY)}]
    codes = ["A", "B", "C", "D"]
    dod = [{"type": "awarding", "tier": "toptier", "name": "Department of Defense"}]
    pend = {"pass": "pending_fpds_deletes"}
    sba = "/api/v2/search/spending_by_award/"
    aw = {"filters": {"award_type_codes": codes, "time_period": wide, "agencies": dod},
          "fields": ["Award ID", "Award Amount"], "limit": 10}
    db, _ = srv._connections()
    now = float(db.execute("SELECT sum(federal_action_obligation) FROM tx WHERE contract_award_unique_key = ?",
                           [REKEY_KEY]).fetchone()[0])
    # The copy's sum (207) is outside the bound, live's (the records FPDS kept) may not be.
    assert ask(srv, "POST", sba, {**aw, "filters": {**aw["filters"], "award_amounts": [
        {"lower_bound": now + 1}]}}) == pend
    # Keywords on the award's own fields, any transaction's: the old recipient name matches, a word does not.
    assert ask(srv, "POST", sba, {**aw, "filters": {**aw["filters"], "keywords": ["echo marine"]}}) == pend
    assert "answer" in ask(srv, "POST", sba, {**aw, "filters": {**aw["filters"], "keywords": ["zzzunmatched"]}})
    # Modification descriptions are not in the award search: answered.
    assert "answer" in ask(srv, "POST", sba, {**aw, "filters": {**aw["filters"], "keywords": ["periscope"]}})
    # No transaction of the order is a purchase order (type A): answered.
    assert "answer" in ask(srv, "POST", sba, {**aw, "filters": {**aw["filters"], "award_type_codes": ["A"]}})
    # Award counts read the award the same way; a contract-number lookup counts it either way.
    cnt = "/api/v2/search/spending_by_award_count/"
    assert ask(srv, "POST", cnt, {"filters": {"time_period": wide, "agencies": dod}}) == pend
    assert ask(srv, "POST", cnt, {"filters": {"award_ids": ["N1"]}})["answer"]["results"]["contracts"] == 1
    assert "answer" in ask(srv, "POST", cnt, {"filters": {"time_period": wide, "keywords": ["zzzunmatched"]}})


def test_rekey_check_fails_closed(rekey_srv, monkeypatch):
    srv = rekey_srv
    body = {"filters": {"award_type_codes": ["A", "B", "C", "D"],
                        "time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}],
                        "agencies": [{"type": "awarding", "tier": "toptier",
                                      "name": "General Services Administration"}]}}
    path = "/api/v2/search/spending_by_category/awarding_agency/"
    assert "answer" in ask(srv, "POST", path, body)
    srv._CACHE.clear()
    with monkeypatch.context() as m:
        m.setattr(srv, "MAX_REKEYED_AWARDS", 0)  # too many re-reported awards to check: every guarded answer passes
        assert ask(srv, "POST", path, body) == {"pass": "pending_fpds_deletes"}
    # Too many re-reported transactions to keep in memory: answers that read them through the kept rows (keywords,
    # recipient text, award search) pass; the rest still check tx.
    srv._CACHE.clear()
    with srv._WARM_LOCK:
        srv._WARM["data"].pop("rekeyed", None)
    with monkeypatch.context() as m:
        m.setattr(srv, "MAX_REKEYED_ROWS", 1)
        kw = {"filters": {**body["filters"], "keywords": ["sonar"]}, "fields": ["Award ID"],
              "sort": "Transaction Amount", "limit": 10}
        kw["filters"]["agencies"] = [{"type": "awarding", "tier": "toptier", "name": "Department of Defense"}]
        assert ask(srv, "POST", "/api/v2/search/spending_by_transaction/", kw) == {"pass": "pending_fpds_deletes"}
        assert ask(srv, "POST", "/api/v2/search/spending_by_award/", {"filters": body["filters"],
                                                                      "fields": ["Award ID"]}) == \
            {"pass": "pending_fpds_deletes"}
        assert "answer" in ask(srv, "POST", path, body)
    srv._CACHE.clear()
    with srv._WARM_LOCK:
        srv._WARM["data"].pop("rekeyed", None)
    (open(os.path.join(srv.DATA_DIR, "base-rekey", "base.json"), "w")).write("{}")  # no dated source file
    assert ask(srv, "POST", path, body) == {"pass": "no_rekey_check"}


# Awards whose history starts before the copy (server.INCOMPLETE_SQL). As DTFT6004D00013 in the 2026-12-21 sweep:
# begun 2004, live $21.7M and 49 transactions from 2001 on; the copy (contract files from FY2007) holds one later
# modification, so it showed $0.00, a 2008 start and 1 transaction, and left the IDV out of a FY2024 count whose
# window ends before the copy's first action (live counts it: its real first action is 2004).
OLD_KEY = "CONT_AWD_OLD1_4732_GS00Q14_4732"
IDV = "CONT_IDV_GS00Q14_4732"


def _old_rows():
    old = dict(award_id_piid="OLD1", award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER",
               parent_award_id_piid="GS00Q14", parent_award_agency_id="4732", recipient_name="ZETA SYSTEMS",
               recipient_uei="UEIZETA00001", naics_code="541512", naics_description="Computer Systems Design Services")
    return [_tx(OLD_KEY, "T-OLD-11", "2015-06-01", 3, mod="P00011", **old),
            _tx(OLD_KEY, "T-OLD-12", str(RECENT), 4, mod="P00012", **old)]


@pytest.fixture
def old_srv(srv, tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "_rows", lambda base=_rows: base() + _old_rows())
    _build(tmp_path, srv)
    os.rename(tmp_path / "base-test", tmp_path / "base-old")
    m = json.loads((tmp_path / "manifest.json").read_text())
    (tmp_path / "manifest.json").write_text(json.dumps({**m, "base": "base-old"}))
    monkeypatch.setattr(srv, "DATA_DIR", str(tmp_path))
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()
    srv._CACHE.clear()
    yield srv
    monkeypatch.undo()
    srv._CACHE.clear()
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()


def _old_answers(srv):
    gone = {"pass": "award_history_before_copy"}
    award = "/api/v2/search/spending_by_award/"
    contracts = ["A", "B", "C", "D"]
    fields = ["Award ID", "Award Amount", "Start Date"]
    # Its Award Amount (7.00 of a larger total) and start date are short: any search it could be in passes,
    # a contract-number lookup included; searches it cannot be in still answer.
    assert ask(srv, "POST", award, {"filters": {"award_type_codes": contracts, "recipient_search_text": ["zeta"]},
                                    "fields": fields}) == gone
    assert ask(srv, "POST", award, {"filters": {"award_type_codes": contracts, "award_ids": ["OLD1"]},
                                    "fields": fields}) == gone
    a = ask(srv, "POST", award, {"filters": {"award_type_codes": contracts, "award_ids": ["TO2"]}, "fields": fields})
    assert [r["Award ID"] for r in a["answer"]["results"]] == ["TO2"]
    # An award amount window: its total is unknown, so it could fall in any window.
    assert ask(srv, "POST", award, {"filters": {"award_type_codes": contracts, "recipient_search_text": ["zeta"],
                                                "award_amounts": [{"lower_bound": 1000}]}, "fields": fields}) == gone
    # Counts: a window ending before the copy's first action of it (2015-06-01) leaves it out of the copy's count,
    # but live counts it (its real first action is earlier): pass. A window the copy counts it in answers.
    cnt = "/api/v2/search/spending_by_award_count/"
    early = {"filters": {"recipient_search_text": ["zeta"],
                         "time_period": [{"start_date": "2014-10-01", "end_date": "2015-03-31"}]}}
    assert ask(srv, "POST", cnt, early) == gone
    later = {"filters": {"recipient_search_text": ["zeta"],
                         "time_period": [{"start_date": "2015-10-01", "end_date": "2016-09-30"}]}}
    assert ask(srv, "POST", cnt, later)["answer"]["results"]["contracts"] == 1
    # A contract-number count reads the PIID only.
    assert ask(srv, "POST", cnt, {"filters": {"award_ids": ["OLD1"]}})["answer"]["results"]["contracts"] == 1
    # A signing-date window: its signing is before the copy's first action of it (2015-06-01), so the copy counted it
    # as signed in FY2015 and live did not (second-round sweep 2026-12-21: Coast Guard NAICS 334511 signed in FY2025,
    # copy 256, live 208). A window starting after that first action cannot hold its signing: still answered.
    for dt_ in ("date_signed", "new_awards_only"):
        signed = {"filters": {"recipient_search_text": ["zeta"], "time_period": [
            {"start_date": "2014-10-01", "end_date": "2015-09-30", "date_type": dt_}]}}
        assert ask(srv, "POST", cnt, signed) == gone
        # A window ending before that first action may still hold its real signing: the count and the search pass.
        signed["filters"]["time_period"][0].update(start_date="2013-10-01", end_date="2014-09-30")
        assert ask(srv, "POST", cnt, signed) == gone
        assert ask(srv, "POST", award, {"filters": {**signed["filters"], "award_type_codes": contracts},
                                        "fields": fields}) == gone
        signed["filters"]["time_period"][0].update(start_date="2015-10-01", end_date="2016-09-30")
        assert ask(srv, "POST", cnt, signed)["answer"]["results"]["contracts"] == 0
    # Its transactions (live lists the earlier ones too) and its parent IDV's children, activity and amounts.
    assert ask(srv, "POST", "/api/v2/transactions/", {"award_id": OLD_KEY, "limit": 10}) == gone
    assert ask(srv, "POST", "/api/v2/idvs/awards/", {"award_id": IDV, "type": "child_awards", "limit": 10}) == gone
    assert ask(srv, "POST", "/api/v2/idvs/activity/", {"award_id": IDV, "limit": 10}) == gone
    assert ask(srv, "GET", f"/api/v2/idvs/amounts/{IDV}/") == gone
    assert ask(srv, "GET", f"/api/v2/awards/{OLD_KEY}/") == gone  # award detail (INEXACT here) as well
    # Awards with their base in the copy still answer.
    a = ask(srv, "POST", "/api/v2/transactions/", {"award_id": "CONT_AWD_TO2_4732_GS00Q14_4732", "limit": 10})
    assert [t["modification_number"] for t in a["answer"]["results"]] == ["0"]
    a = ask(srv, "POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_BPA1_4732", "type": "child_awards",
                                                   "limit": 10})
    assert [r["piid"] for r in a["answer"]["results"]] == ["CALL1"]


def test_awards_with_history_before_the_copy_pass(old_srv):
    _old_answers(old_srv)


def test_awards_with_history_before_the_copy_pass_hot(old_srv, tmp_path, monkeypatch):
    import build_hot
    out = tmp_path / "hot"
    monkeypatch.setattr(sys, "argv", ["build_hot.py", "--src", str(tmp_path), "--out", str(out), "--base", "base-old",
                                      "--threads", "1", "--memory", "256MB"])
    assert build_hot.main() == 0
    monkeypatch.setattr(old_srv, "HOT_DIR", str(out))
    old_srv._hot_reset()
    old_srv._CACHE.clear()
    try:
        assert old_srv._kids_source(old_srv._connections()[0], old_srv.CHILD_COLS) == "hot.idv_kids"
        _old_answers(old_srv)
    finally:
        old_srv._TLS.db.execute("DETACH DATABASE IF EXISTS hot")
        old_srv._hot_reset()
        old_srv._CACHE.clear()


def test_idv_amounts_pass_without_file_c(srv, monkeypatch):
    # Live fills the File C account obligations and outlays; the copy has none (2026-12-21 sweep: 47QSWA18D008Q
    # child account obligations $258.9M, the copy null). Only USASPENDING_COPY_INEXACT=idv_amounts answers.
    monkeypatch.setattr(srv, "INEXACT", set())
    srv._CACHE.clear()
    assert ask(srv, "GET", f"/api/v2/idvs/amounts/{IDV}/") == {"pass": "idv_amounts_file_c"}
    srv._CACHE.clear()


# An award whose base row is in the copy but dated before the contract files (FY2007), as 223034416 in the second
# round of the 2026-12-21 sweep: FDA, base 2003-05-01 and a P00006 on 2026-12-14 in the copy; live also has
# modification 4 of 2005-05-01, so live's Award Amount was $131,839.81 and 3 transactions against the copy's
# $11,108.67 and 2. award_has_base is true, so only its first action date tells it (server.FILES_START).
EARLY_KEY = "CONT_AWD_OLD2_4732_GS00Q14_4732"


def _early_rows():
    old = dict(award_id_piid="OLD2", award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER",
               parent_award_id_piid="GS00Q14", parent_award_agency_id="4732", recipient_name="THETA HEALTH",
               recipient_uei="UEITHETA0001", naics_code="621111", naics_description="Offices of Physicians")
    return [_tx(EARLY_KEY, "T-OLD2-0", "2003-05-01", 232029.01, **old),
            _tx(EARLY_KEY, "T-OLD2-6", str(RECENT), -220920.34, mod="P00006", **old)]


@pytest.fixture
def early_srv(srv, tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "_rows", lambda base=_rows: base() + _early_rows())
    _build(tmp_path, srv)
    os.rename(tmp_path / "base-test", tmp_path / "base-early")
    m = json.loads((tmp_path / "manifest.json").read_text())
    (tmp_path / "manifest.json").write_text(json.dumps({**m, "base": "base-early"}))
    monkeypatch.setattr(srv, "DATA_DIR", str(tmp_path))
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()
    srv._CACHE.clear()
    yield srv
    monkeypatch.undo()
    srv._CACHE.clear()
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()


def _early_answers(srv):
    gone = {"pass": "award_history_before_copy"}
    award = "/api/v2/search/spending_by_award/"
    contracts = ["A", "B", "C", "D"]
    fields = ["Award ID", "Award Amount", "Start Date"]
    assert ask(srv, "POST", award, {"filters": {"award_type_codes": contracts, "recipient_search_text": ["theta"]},
                                    "fields": fields}) == gone
    assert ask(srv, "POST", award, {"filters": {"award_type_codes": contracts, "award_ids": ["OLD2"]},
                                    "fields": fields}) == gone
    a = ask(srv, "POST", award, {"filters": {"award_type_codes": contracts, "award_ids": ["TO2"]}, "fields": fields})
    assert [r["Award ID"] for r in a["answer"]["results"]] == ["TO2"]
    # Counts read membership only, and its first action (2003) is as early as live's: the copy counts it as live does.
    cnt = "/api/v2/search/spending_by_award_count/"
    later = {"filters": {"recipient_search_text": ["theta"],
                         "time_period": [{"start_date": "2015-10-01", "end_date": "2016-09-30"}]}}
    assert ask(srv, "POST", cnt, later)["answer"]["results"]["contracts"] == 1
    assert ask(srv, "POST", cnt, {"filters": {"recipient_search_text": ["theta"], "award_amounts": [
        {"lower_bound": 1000}]}}) == gone  # its total is unknown
    assert ask(srv, "POST", "/api/v2/transactions/", {"award_id": EARLY_KEY, "limit": 10}) == gone
    assert ask(srv, "POST", "/api/v2/idvs/awards/", {"award_id": IDV, "type": "child_awards", "limit": 10}) == gone
    assert ask(srv, "POST", "/api/v2/idvs/activity/", {"award_id": IDV, "limit": 10}) == gone
    assert ask(srv, "GET", f"/api/v2/idvs/amounts/{IDV}/") == gone
    assert ask(srv, "GET", f"/api/v2/awards/{EARLY_KEY}/") == gone  # award detail (INEXACT here) as well
    # Awards whose base is in the contract files still answer.
    a = ask(srv, "POST", "/api/v2/transactions/", {"award_id": "CONT_AWD_TO2_4732_GS00Q14_4732", "limit": 10})
    assert [t["modification_number"] for t in a["answer"]["results"]] == ["0"]
    a = ask(srv, "POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_BPA1_4732", "type": "child_awards",
                                                   "limit": 10})
    assert [r["piid"] for r in a["answer"]["results"]] == ["CALL1"]


def test_awards_with_base_before_the_contract_files_pass(early_srv):
    early_srv._WARM["data"].pop("early_base", None)
    _early_answers(early_srv)


def test_awards_with_base_before_the_contract_files_pass_hot(early_srv, tmp_path, monkeypatch):
    import build_hot
    out = tmp_path / "hot"
    monkeypatch.setattr(sys, "argv", ["build_hot.py", "--src", str(tmp_path), "--out", str(out), "--base", "base-early",
                                      "--threads", "1", "--memory", "256MB"])
    assert build_hot.main() == 0
    monkeypatch.setattr(early_srv, "HOT_DIR", str(out))
    early_srv._hot_reset()
    early_srv._CACHE.clear()
    early_srv._WARM["data"].pop("early_base", None)
    try:
        assert early_srv._kids_source(early_srv._connections()[0], early_srv.CHILD_COLS) == "hot.idv_kids"
        _early_answers(early_srv)
    finally:
        early_srv._TLS.db.execute("DETACH DATABASE IF EXISTS hot")
        early_srv._hot_reset()
        early_srv._CACHE.clear()


# IDVs with history before the copy (server._idv_short): their orders placed before the contract files that never had
# a later action are not in the copy at all, so its children lists, activity and amounts were short. Second round of
# the 2026-12-21 sweep: ING05WRCN0500 (begun 2005) listed 10 child awards, live 15; GS05P04GAC0181 12, live 16.
def _old_idv_rows():
    idv = dict(award_or_idv_flag="IDV", idv_type_code="B", idv_type="IDC", recipient_name="IOTA SUPPLY",
               type_of_idc="INDEFINITE DELIVERY / INDEFINITE QUANTITY", type_of_idc_code="B", recipient_uei="UEIIOTA00001")
    order = dict(award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER", parent_award_agency_id="4732",
                 recipient_name="IOTA SUPPLY", recipient_uei="UEIIOTA00001", total_dollars_obligated=70)
    return [
        # Begun 2005 (its base is not in the copy); one order placed in the copy's years.
        _tx("CONT_IDV_OLDIDV1_4732", "T-OLDIDV1-4", "2010-03-01", 0, mod="P00004", award_id_piid="OLDIDV1", **idv),
        _tx("CONT_AWD_NEWTO1_4732_OLDIDV1_4732", "T-NEWTO1-0", str(RECENT), 70, award_id_piid="NEWTO1",
            parent_award_id_piid="OLDIDV1", **order),
        # Base in the copy but dated 2004 (before the contract files); one order in the copy's years.
        _tx("CONT_IDV_OLDIDV2_4732", "T-OLDIDV2-0", "2004-03-01", 0, award_id_piid="OLDIDV2", **idv),
        _tx("CONT_AWD_NEWTO2_4732_OLDIDV2_4732", "T-NEWTO2-0", str(RECENT), 70, award_id_piid="NEWTO2",
            parent_award_id_piid="OLDIDV2", **order),
        # A child IDV of GS00Q14 begun 2004, with one call in the copy's years: GS00Q14's grandchildren are short.
        _tx("CONT_IDV_OLDBPA_4732", "T-OLDBPA-0", "2004-03-01", 0, award_id_piid="OLDBPA", parent_award_id_piid="GS00Q14",
            parent_award_agency_id="4732", **{**idv, "idv_type_code": "E", "idv_type": "BPA"}),
        _tx("CONT_AWD_NEWCALL_4732_OLDBPA_4732", "T-NEWCALL-0", str(RECENT), 70, award_id_piid="NEWCALL",
            parent_award_id_piid="OLDBPA", **{**order, "award_type_code": "A", "award_type": "BPA CALL"}),
    ]


@pytest.fixture
def old_idv_srv(srv, tmp_path, monkeypatch):
    monkeypatch.setattr(sys.modules[__name__], "_rows", lambda base=_rows: base() + _old_idv_rows())
    _build(tmp_path, srv)
    os.rename(tmp_path / "base-test", tmp_path / "base-oldidv")
    m = json.loads((tmp_path / "manifest.json").read_text())
    (tmp_path / "manifest.json").write_text(json.dumps({**m, "base": "base-oldidv"}))
    monkeypatch.setattr(srv, "DATA_DIR", str(tmp_path))
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()
    srv._CACHE.clear()
    yield srv
    monkeypatch.undo()
    srv._CACHE.clear()
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()


def _old_idv_answers(srv):
    gone = {"pass": "idv_history_before_copy"}
    for idv in ("CONT_IDV_OLDIDV1_4732", "CONT_IDV_OLDIDV2_4732"):
        for kind in ("child_awards", "child_idvs", "grandchild_awards"):
            assert ask(srv, "POST", "/api/v2/idvs/awards/", {"award_id": idv, "type": kind, "limit": 10}) == gone
        assert ask(srv, "POST", "/api/v2/idvs/activity/", {"award_id": idv, "limit": 10}) == gone
        assert ask(srv, "GET", f"/api/v2/idvs/amounts/{idv}/") == gone
    # GS00Q14 is whole, but its child BPA begun 2004 misses its earlier calls.
    assert ask(srv, "POST", "/api/v2/idvs/awards/", {"award_id": IDV, "type": "grandchild_awards", "limit": 10}) == gone
    assert ask(srv, "POST", "/api/v2/idvs/activity/", {"award_id": IDV, "limit": 10}) == gone
    assert ask(srv, "GET", f"/api/v2/idvs/amounts/{IDV}/") == gone
    # Its direct children are all in the copy: still answered. So is an IDV begun in the copy's years.
    a = ask(srv, "POST", "/api/v2/idvs/awards/", {"award_id": IDV, "type": "child_awards", "limit": 10})
    assert sorted(r["piid"] for r in a["answer"]["results"]) == ["TO1", "TO2"]
    a = ask(srv, "POST", "/api/v2/idvs/awards/", {"award_id": "CONT_IDV_BPA1_4732", "type": "child_awards",
                                                   "limit": 10})
    assert [r["piid"] for r in a["answer"]["results"]] == ["CALL1"]


def test_idvs_with_history_before_the_copy_pass(old_idv_srv):
    old_idv_srv._WARM["data"].pop("early_base", None)
    _old_idv_answers(old_idv_srv)


def test_idvs_with_history_before_the_copy_pass_hot(old_idv_srv, tmp_path, monkeypatch):
    import build_hot
    out = tmp_path / "hot"
    monkeypatch.setattr(sys, "argv", ["build_hot.py", "--src", str(tmp_path), "--out", str(out), "--base",
                                      "base-oldidv", "--threads", "1", "--memory", "256MB"])
    assert build_hot.main() == 0
    monkeypatch.setattr(old_idv_srv, "HOT_DIR", str(out))
    old_idv_srv._hot_reset()
    old_idv_srv._CACHE.clear()
    old_idv_srv._WARM["data"].pop("early_base", None)
    try:
        assert old_idv_srv._kids_source(old_idv_srv._connections()[0], old_idv_srv.CHILD_COLS) == "hot.idv_kids"
        _old_idv_answers(old_idv_srv)
    finally:
        old_idv_srv._TLS.db.execute("DETACH DATABASE IF EXISTS hot")
        old_idv_srv._hot_reset()
        old_idv_srv._CACHE.clear()


# A search with no time window reads only what live's search indexes hold: awards last active on or after
# 2007-10-01 and transactions dated on or after it (server.SEARCH_START). The contract files start at FY2007, so the
# copy counted and summed a year live does not. Third-round sweep 2026-12-21: VA NAICS 325412 with no window, copy
# 99,980 contracts, live 76,680; V765PPVFY07APRTOAUG (VA, $269M, all in 2007) found by contract number in the copy
# only; spending by recipient, Cardinal Health copy $306.74M, live $304.23M (its FY2007 transactions).
FY7_KEY = "CONT_AWD_FY7ONLY_3600_-NONE-_-NONE-"


def _fy7_rows():
    fy7 = dict(award_id_piid="FY7ONLY", award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER",
               recipient_name="KAPPA PHARMA", recipient_uei="UEIKAPPA0001", naics_code="325412",
               naics_description="Pharmaceutical Preparation Manufacturing")
    return [_tx(FY7_KEY, "T-FY7-0", "2007-04-01", 5000, **fy7), _tx(FY7_KEY, "T-FY7-1", "2007-08-31", 700,
                                                                   mod="P00001", **fy7)]


@pytest.fixture
def fy7_srv(srv, tmp_path, monkeypatch):
    # These rows carry no DUNS (test_recipient_category_duns covers it).
    monkeypatch.setattr(srv, "_fill_recipient_duns", lambda db, rows: rows)
    monkeypatch.setattr(sys.modules[__name__], "_rows", lambda base=_rows: base() + _fy7_rows())
    _build(tmp_path, srv)
    os.rename(tmp_path / "base-test", tmp_path / "base-fy7")
    m = json.loads((tmp_path / "manifest.json").read_text())
    (tmp_path / "manifest.json").write_text(json.dumps({**m, "base": "base-fy7"}))
    monkeypatch.setattr(srv, "DATA_DIR", str(tmp_path))
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()
    srv._CACHE.clear()
    yield srv
    monkeypatch.undo()
    srv._CACHE.clear()
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()


def _fy7_answers(srv):
    award = "/api/v2/search/spending_by_award/"
    cnt = "/api/v2/search/spending_by_award_count/"
    contracts = ["A", "B", "C", "D"]
    fields = ["Award ID", "Award Amount", "Start Date"]
    # Found by contract number, recipient or NAICS with no window: not in live's award index.
    for f in ({"award_ids": ["FY7ONLY"]}, {"recipient_search_text": ["kappa"]}, {"naics_codes": ["325412"]}):
        a = ask(srv, "POST", award, {"filters": {**f, "award_type_codes": contracts}, "fields": fields})
        assert a["answer"]["results"] == [], f
        assert ask(srv, "POST", cnt, {"filters": f})["answer"]["results"]["contracts"] == 0, f
    # Awards last active on or after 2007-10-01 still count with no window (TO1 began 2007-02-01).
    assert ask(srv, "POST", cnt, {"filters": {"award_ids": ["TO1"]}})["answer"]["results"]["contracts"] == 1
    assert ask(srv, "POST", cnt, {"filters": {"naics_codes": ["5415"]}})["answer"]["results"]["contracts"] == 2
    a = ask(srv, "POST", award, {"filters": {"award_type_codes": contracts, "award_ids": ["TO1"]}, "fields": fields})
    assert [(r["Award ID"], r["Award Amount"]) for r in a["answer"]["results"]] == [("TO1", 150.0)]
    # Transactions and sums with no window start at 2007-10-01: TO1's base (100 on 2007-02-01) and FY7ONLY are out.
    tx = ask(srv, "POST", "/api/v2/search/spending_by_transaction/", {
        "filters": {"award_type_codes": contracts, "naics_codes": ["325412", "541512"]},
        "fields": ["Award ID", "Transaction Amount", "Mod"], "sort": "Transaction Amount", "order": "desc",
        "limit": 10})["answer"]
    assert [(r["Award ID"], r["Transaction Amount"]) for r in tx["results"]] == [("TO1", 50.0)]
    cat = ask(srv, "POST", "/api/v2/search/spending_by_category/recipient/",
              {"filters": {"award_type_codes": contracts}, "limit": 10})["answer"]
    assert {r["name"]: r["amount"] for r in cat["results"]} == {"GAMMA INC": 999.0, "ACME CORP": 50.0,
                                                                "BETA LLC": 35.0}
    cat = ask(srv, "POST", "/api/v2/search/spending_by_category/naics/", {"filters": {}, "limit": 10})["answer"]
    assert [(r["code"], r["amount"]) for r in cat["results"]] == [("541512", 50.0), ("541511", 25.0)]
    # A window the caller gives is unchanged.
    period = [{"start_date": "2007-10-01", "end_date": str(TODAY)}]
    assert ask(srv, "POST", cnt, {"filters": {"recipient_search_text": ["kappa"], "time_period": period}}
               )["answer"]["results"]["contracts"] == 0


def test_no_window_searches_start_where_live_does(fy7_srv):
    _fy7_answers(fy7_srv)


def test_no_window_searches_start_where_live_does_hot(fy7_srv, tmp_path, monkeypatch):
    import build_hot
    out = tmp_path / "hot"
    monkeypatch.setattr(sys, "argv", ["build_hot.py", "--src", str(tmp_path), "--out", str(out), "--base", "base-fy7",
                                      "--threads", "1", "--memory", "256MB"])
    assert build_hot.main() == 0
    monkeypatch.setattr(fy7_srv, "HOT_DIR", str(out))
    fy7_srv._hot_reset()
    fy7_srv._CACHE.clear()
    try:
        assert fy7_srv._keys_ok(fy7_srv._connections()[0])  # the contract-number count reads hot.piid_key
        _fy7_answers(fy7_srv)
    finally:
        fy7_srv._TLS.db.execute("DETACH DATABASE IF EXISTS hot")
        fy7_srv._hot_reset()
        fy7_srv._CACHE.clear()


# Recipient text as live matches it (server._recipient_live): the text anywhere in the name (not a word prefix),
# award answers on the recipient name and raw parent name, transaction answers on each transaction's own recipient and
# parent names. Third-round sweep 2026-12-21: "saic" in FY2025, copy 8 contracts and 5 IDVs, live 52 and 15 (MOSAIC
# ATM and others); "booz allen" IDVs, live 13 more, exactly the awards whose raw parent name is Booz Allen's; NAICS
# 541512 for "booz allen" in FY2025, copy $2,739.19M, live $2,749.24M (per-transaction names).
def _rcp_rows():
    sub = dict(award_id_piid="SUB1", award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER",
               recipient_name="DELTA WORKS LLC", recipient_uei="UEIDELTA0001", recipient_parent_name="DELTA WORKS LLC",
               recipient_parent_name_raw="ACME HOLDINGS", naics_code="541330", naics_description="Engineering Services")
    ren = dict(award_id_piid="REN1", award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER",
               recipient_uei="UEIOMEGA0001", naics_code="541330", naics_description="Engineering Services")
    return [_tx("CONT_AWD_SUB1_4732_-NONE-_-NONE-", "T-SUB1-0", str(RECENT), 70, **sub),
            _tx("CONT_AWD_REN1_4732_-NONE-_-NONE-", "T-REN1-0", "2015-03-01", 300, recipient_name="OMEGA OLD NAME",
                **ren),
            _tx("CONT_AWD_REN1_4732_-NONE-_-NONE-", "T-REN1-1", str(RECENT), 20, mod="P00001",
                recipient_name="NEWCO SERVICES", **ren)]


@pytest.fixture
def rcp_srv(srv, tmp_path, monkeypatch):
    # These rows carry no DUNS (test_recipient_category_duns covers it).
    monkeypatch.setattr(srv, "_fill_recipient_duns", lambda db, rows: rows)
    monkeypatch.setattr(sys.modules[__name__], "_rows", lambda base=_rows: base() + _rcp_rows())
    _build(tmp_path, srv)
    os.rename(tmp_path / "base-test", tmp_path / "base-rcp")
    m = json.loads((tmp_path / "manifest.json").read_text())
    (tmp_path / "manifest.json").write_text(json.dumps({**m, "base": "base-rcp"}))
    monkeypatch.setattr(srv, "DATA_DIR", str(tmp_path))
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()
    srv._CACHE.clear()
    yield srv
    monkeypatch.undo()
    srv._CACHE.clear()
    srv.SNAP.loaded_at, srv.SNAP.mtime = 0, None
    srv.SNAP.refresh()


def _rcp_answers(srv):
    award = "/api/v2/search/spending_by_award/"
    cnt = "/api/v2/search/spending_by_award_count/"
    contracts = ["A", "B", "C", "D"]
    fields = ["Award ID", "Recipient Name"]
    period = [{"start_date": "2007-10-01", "end_date": str(TODAY)}]

    def ids(terms, **more):
        a = ask(srv, "POST", award, {"filters": {"award_type_codes": contracts, "recipient_search_text": terms,
                                                 **more}, "fields": fields, "sort": "Award ID", "limit": 10})
        return sorted(r["Award ID"] for r in a["answer"]["results"])

    def count(terms):
        return ask(srv, "POST", cnt, {"filters": {"recipient_search_text": terms}})["answer"]["results"]
    # Anywhere in the name, not only at a word's start.
    assert ids(["cme corp"]) == ["TO1"] and count(["cme corp"])["idvs"] == 1
    assert ids(["lta works"]) == ["SUB1"]
    assert ids(["acm_"]) == [] and ids(["acm%"]) == []  # LIKE wildcards are text
    # Award answers: the raw parent name too (SUB1's parent as filed is ACME HOLDINGS); not the cleaned parent name
    # (TO1's is ACME HOLDINGS, its raw parent name is empty).
    assert ids(["acme holdings"]) == ["SUB1"] and count(["acme holdings"])["contracts"] == 1
    assert ids(["acme"]) == ["SUB1", "TO1"]
    # An award's latest recipient name (REN1 is NEWCO SERVICES now).
    assert ids(["omega"]) == [] and ids(["newco"]) == ["REN1"]
    # Transaction answers: each transaction's own recipient and parent names.
    tx = "/api/v2/search/spending_by_transaction/"
    body = {"fields": ["Award ID", "Transaction Amount"], "sort": "Transaction Amount", "order": "desc", "limit": 10}
    got = ask(srv, "POST", tx, {**body, "filters": {"award_type_codes": contracts, "recipient_search_text": ["omega"],
                                                    "time_period": period}})["answer"]
    assert [(r["Award ID"], r["Transaction Amount"]) for r in got["results"]] == [("REN1", 300.0)]
    got = ask(srv, "POST", tx, {**body, "filters": {"award_type_codes": contracts,
                                                    "recipient_search_text": ["acme holdings"], "time_period": period}})
    assert [(r["Award ID"], r["Transaction Amount"]) for r in got["answer"]["results"]] == [("TO1", 50.0)]
    cat = ask(srv, "POST", "/api/v2/search/spending_by_category/recipient/",
              {"filters": {"award_type_codes": contracts, "recipient_search_text": ["omega"], "time_period": period},
               "limit": 10})["answer"]
    assert [(r["name"], r["amount"]) for r in cat["results"]] == [("OMEGA OLD NAME", 300.0)]
    for f in ({"award_type_codes": contracts, "recipient_search_text": ["omega"]},
              {"award_type_codes": contracts, "recipient_search_text": ["omega"], "naics_codes": ["541330"]}):
        ot = ask(srv, "POST", "/api/v2/search/spending_over_time/",
                 {"group": "fiscal_year", "filters": {**f, "time_period": period}})["answer"]
        assert sum(r["aggregated_amount"] for r in ot["results"]) == 300.0, f
    # Quoted text, and a short one-word term that reaches a recipient through an id only, pass.
    assert ask(srv, "POST", cnt, {"filters": {"recipient_search_text": ['"acme corp"']}}) == {
        "pass": "recipient_quoted"}
    assert ask(srv, "POST", cnt, {"filters": {"recipient_search_text": ["UEIDELTA"]}}) == {
        "pass": "recipient_id_prefix"}
    assert count(["UEIDELTA0001"])["contracts"] == 1  # a whole UEI
    assert ids(["UEIDELTA0001"]) == ["SUB1"] and ids(["UEIPARENT001"]) == ["TO1"]  # its own or its parent's


def test_recipient_text_matches_as_live(rcp_srv):
    _rcp_answers(rcp_srv)


def _rcp_hot(srv, tmp_path, monkeypatch):
    """Build the hot file for base-rcp and attach it."""
    import build_hot
    out = tmp_path / "hot"
    monkeypatch.setattr(sys, "argv", ["build_hot.py", "--src", str(tmp_path), "--out", str(out), "--base", "base-rcp",
                                      "--threads", "1", "--memory", "256MB"])
    assert build_hot.main() == 0
    monkeypatch.setattr(srv, "HOT_DIR", str(out))
    srv._hot_reset()
    srv._CACHE.clear()
    srv._connections()
    return out


def _rcp_hot_off(srv):
    srv._TLS.db.execute("DETACH DATABASE IF EXISTS hot")
    srv._hot_reset()
    srv._CACHE.clear()


RCP_TABLES = {"rcp_name", "rcp_award", "rcp_id"}


def test_recipient_text_matches_as_live_hot(rcp_srv, tmp_path, monkeypatch):
    _rcp_hot(rcp_srv, tmp_path, monkeypatch)
    try:
        assert rcp_srv._hot("recipient_month")  # recipient trends sum from it
        assert all(rcp_srv._hot(t) for t in RCP_TABLES)  # award answers find recipients through the name tables
        _rcp_answers(rcp_srv)
        # A hot file built before the name tables (the scan of the awards' names, as before) answers the same.
        real = rcp_srv._hot
        monkeypatch.setattr(rcp_srv, "_hot", lambda t: t not in RCP_TABLES and real(t))
        rcp_srv._CACHE.clear()
        _rcp_answers(rcp_srv)
        monkeypatch.setattr(rcp_srv, "_hot", real)
        # Names whose awards are too many to list: the condition itself, same answers.
        monkeypatch.setattr(rcp_srv, "RCP_PAIRS_MAX", 0)
        rcp_srv._CACHE.clear()
        _rcp_answers(rcp_srv)
    finally:
        _rcp_hot_off(rcp_srv)


# Speed (not a bug): the name scan PR #514 brought in read every award's two name columns (77M rows) per question,
# 3-6 s on the full copy; hot.rcp_name (under a million distinct names) and hot.rcp_award (their awards by name_id)
# find the same awards in about 0.05 s. The award ids must be exactly the scan's for any text.
def test_recipient_name_tables_same_awards_as_scan(rcp_srv, tmp_path, monkeypatch):
    import assistance
    import build_hot
    out = _rcp_hot(rcp_srv, tmp_path, monkeypatch)
    srv = rcp_srv
    try:
        db = srv._TLS.db
        names = [r[0] for r in db.execute("SELECT name FROM hot.rcp_name ORDER BY name_id").fetchall()]
        assert names == sorted({r[0] for r in db.execute(
            "SELECT recipient_name FROM awards WHERE recipient_name IS NOT NULL UNION "
            "SELECT recipient_parent_name_raw FROM awards WHERE recipient_parent_name_raw IS NOT NULL").fetchall()})
        terms = [["acme"], ["cme corp"], ["acme holdings"], ["lta works"], ["acm_"], ["acm%"], ["newco"], ["omega"],
                 ["corp"], ["a"], ["s"], ["works llc"], ["zzz nothing"], ["acme", "newco"], ["delta", "omega old"],
                 ["ACME CORP"], ["holdings"]]
        terms += [[n[i:i + 4]] for n in names for i in (0, 2) if n[i:i + 4].strip()]  # pieces of every name
        for t in terms:
            up = assistance.recipient_terms({"recipient_search_text": t})
            sql, args = srv._rcp_match_sql(up, ("a.recipient_name", "a.recipient_parent_name_raw"), ())
            want = {r[0] for r in db.execute("SELECT a.award_rowid FROM awards a WHERE " + sql, args).fetchall()}
            srv._TLS.rcp_key = None
            cond, more = srv._recipient_award_ids(db, up, sql, args, "a.", names_only=True)
            assert (cond, more) == ("a.award_rowid IN (SELECT award_rowid FROM rcp_ids)", [])
            got = [r[0] for r in db.execute("SELECT award_rowid FROM rcp_ids").fetchall()]
            assert len(got) == len(set(got)) and set(got) == want, t
        # An id-like term that starts no id skips the id check's scan (hot.rcp_id); one that does still passes.
        assert db.execute("SELECT count(*) FROM hot.rcp_id WHERE starts_with(id, 'UEIDELTA')").fetchone()[0] == 1
        srv._TLS.rcp_key = None
        assert srv._recipient_live(db, ["acme"], "awards")[0] == "a.award_rowid IN (SELECT award_rowid FROM rcp_ids)"
        with pytest.raises(srv.Pass, match="recipient_id_prefix"):
            srv._recipient_live(db, ["UEIDELTA"], "tx")
    finally:
        _rcp_hot_off(srv)
    ok, report = build_hot.verify(str(tmp_path / "base-rcp" / "copy.duckdb"), str(out / "base-rcp" / "hot.duckdb"),
                                  "base-rcp", None, 0)
    assert ok, report
    con = duckdb.connect(str(out / "base-rcp" / "hot.duckdb"))
    con.execute("DELETE FROM rcp_award WHERE rowid = 0")
    con.close()
    ok, report = build_hot.verify(str(tmp_path / "base-rcp" / "copy.duckdb"), str(out / "base-rcp" / "hot.duckdb"),
                                  "base-rcp", None, 0)
    assert not ok and any("rcp_award" in p for p in report["problems"])