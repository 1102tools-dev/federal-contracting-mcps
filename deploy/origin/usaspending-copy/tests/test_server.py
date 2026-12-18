"""Copy service tests on a tiny fixture copy (same table and column names as load.py builds).

    pip install duckdb starlette httpx pytest && python -m pytest deploy/origin/usaspending-copy/tests
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import os
import sqlite3
import sys
import time

import duckdb
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

TODAY = dt.date.today()
RECENT = TODAY - dt.timedelta(days=30)

DATE_COLS = {"action_date", "period_of_performance_start_date", "period_of_performance_current_end_date",
             "period_of_performance_potential_end_date", "ordering_period_end_date", "award_first_action_date",
             "award_base_start_date"}
MONEY_COLS = {"federal_action_obligation", "total_dollars_obligated", "total_outlayed_amount_for_overall_award",
              "current_total_value_of_award", "potential_total_value_of_award",
              *(f"highly_compensated_officer_{i}_amount" for i in range(1, 6))}
EXTRA_COLS = ["contract_award_unique_key", "contract_transaction_unique_key", "action_date", "federal_action_obligation",
              "modification_number", "transaction_description", "action_type_code", "action_type",
              "awarding_agency_code", "funding_agency_code", "period_of_performance_start_date"]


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
            potential_total_value_of_award=1000, current_total_value_of_award=500),
        _tx("CONT_AWD_TO1_4732_GS00Q14_4732", "T-TO1-0", "2003-02-01", 100, award_id_piid="TO1",
            award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER", parent_award_id_piid="GS00Q14",
            parent_award_agency_id="4732", recipient_name="ACME CORP", recipient_uei="UEIACME00001",
            recipient_parent_uei="UEIPARENT001", recipient_parent_name="ACME HOLDINGS",
            total_dollars_obligated=150, current_total_value_of_award=200, potential_total_value_of_award=300,
            product_or_service_code="R499", product_or_service_code_description="SUPPORT- PROFESSIONAL: OTHER",
            naics_code="541512", naics_description="Computer Systems Design Services"),
        _tx("CONT_AWD_TO1_4732_GS00Q14_4732", "T-TO1-1", str(RECENT), 50, mod="P00001", award_id_piid="TO1",
            award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER", parent_award_id_piid="GS00Q14",
            parent_award_agency_id="4732", recipient_name="ACME CORP", recipient_uei="UEIACME00001",
            recipient_parent_uei="UEIPARENT001", recipient_parent_name="ACME HOLDINGS",
            total_dollars_obligated=150, current_total_value_of_award=200, potential_total_value_of_award=300,
            product_or_service_code="R499", product_or_service_code_description="SUPPORT- PROFESSIONAL: OTHER",
            naics_code="541512", naics_description="Computer Systems Design Services"),
        _tx("CONT_AWD_TO2_4732_GS00Q14_4732", "T-TO2-0", str(RECENT), 25, award_id_piid="TO2",
            award_or_idv_flag="AWARD", award_type_code="C", award_type="DELIVERY ORDER", parent_award_id_piid="GS00Q14",
            parent_award_agency_id="4732", recipient_name="BETA LLC", recipient_uei="UEIBETA00001",
            total_dollars_obligated=25, current_total_value_of_award=40, potential_total_value_of_award=60,
            product_or_service_code="D302", product_or_service_code_description="IT AND TELECOM- SYSTEMS DEVELOPMENT",
            naics_code="541511", naics_description="Custom Computer Programming Services"),
        _tx("CONT_IDV_BPA1_4732", "T-BPA-0", "2020-01-01", 0, award_id_piid="BPA1", award_or_idv_flag="IDV",
            idv_type_code="E", idv_type="BPA", parent_award_id_piid="GS00Q14", parent_award_agency_id="4732",
            recipient_name="BETA LLC", recipient_uei="UEIBETA00001"),
        _tx("CONT_AWD_CALL1_4732_BPA1_4732", "T-CALL-0", str(RECENT), 10, award_id_piid="CALL1",
            award_or_idv_flag="AWARD", award_type_code="A", award_type="BPA CALL", parent_award_id_piid="BPA1",
            parent_award_agency_id="4732", recipient_name="BETA LLC", recipient_uei="UEIBETA00001",
            total_dollars_obligated=10, current_total_value_of_award=11, potential_total_value_of_award=12),
        # Same PIID under another agency: not a child.
        _tx("CONT_AWD_TO9_9700_GS00Q14_9700", "T-TO9-0", str(RECENT), 999, award_id_piid="TO9",
            award_or_idv_flag="AWARD", award_type_code="C", parent_award_id_piid="GS00Q14",
            parent_award_agency_id="9700", recipient_name="GAMMA INC", recipient_uei="UEIGAMMA0001",
            total_dollars_obligated=999, awarding_agency_name="Department of Defense", awarding_agency_code="097",
            awarding_sub_agency_name="Department of the Army", awarding_sub_agency_code="2100"),
    ]
    return rows


def _build(tmp, server):
    base = tmp / "base-test"
    base.mkdir()
    cols = _columns(server)
    con = duckdb.connect(str(base / "copy.duckdb"))
    con.execute("CREATE TABLE tx (" + ", ".join(f'"{c}" {_type(c)}' for c in cols) + ")")
    for r in _rows():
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
    db = sqlite3.connect(str(base / "fts.sqlite"))
    db.execute("""CREATE VIRTUAL TABLE award_text USING fts5(recipient_name, naics_description, psc_description,
                  psc_code, description, tx_descriptions, recipient_ids, detail=full)""")
    con = duckdb.connect(str(base / "copy.duckdb"), read_only=True)
    for rid, name, uei, puei in con.execute(
            "SELECT award_rowid, recipient_name, recipient_uei, recipient_parent_uei FROM awards").fetchall():
        db.execute("INSERT INTO award_text(rowid, recipient_name, recipient_ids) VALUES (?,?,?)",
                   (rid, name, " ".join(x for x in (uei, puei) if x)))
    con.close()
    db.commit()
    db.close()
    (tmp / "ref").mkdir()
    (tmp / "ref" / "toptier_agencies.json").write_text(json.dumps([
        {"agency_id": 614, "toptier_code": "047", "abbreviation": "GSA", "agency_name": "General Services Administration",
         "agency_slug": "general-services-administration"},
        {"agency_id": 561, "toptier_code": "036", "abbreviation": "VA", "agency_name": "Department of Veterans Affairs",
         "agency_slug": "department-of-veterans-affairs"}]))
    (tmp / "manifest.json").write_text(json.dumps({
        "base": "base-test", "data_date": str(TODAY), "last_updated": TODAY.strftime("%m/%d/%Y"),
        "coverage_start": "2007-10-01", "coverage_end": str(TODAY), "complete": True}))


@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("copy")
    os.environ["USASPENDING_COPY_DIR"] = str(tmp)
    os.environ["USASPENDING_COPY_WARM"] = "0"
    os.environ["USASPENDING_COPY_THREADS"] = "1"
    os.environ["USASPENDING_COPY_MEMORY"] = "256MB"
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
    # Last 12 months only: ACME's 2003 action is outside the window.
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
    warm(srv)
    psc = ask(srv, "POST", "/api/v2/autocomplete/psc/", {"search_text": "professional", "limit": 5})["answer"]
    assert psc == {"results": [{"product_or_service_code": "R499", "psc_description": "SUPPORT- PROFESSIONAL: OTHER"}]}
    assert ask(srv, "POST", "/api/v2/autocomplete/psc/", {"search_text": "d302"})["answer"]["results"][0][
        "product_or_service_code"] == "D302"
    assert ask(srv, "POST", "/api/v2/autocomplete/psc/", {"search_text": "R49"})["answer"] == {"results": []}
    naics = ask(srv, "POST", "/api/v2/autocomplete/naics/", {"search_text": "5415", "limit": 1})["answer"]
    assert naics == {"results": [{"naics": "541511", "naics_description": "Custom Computer Programming Services",
                                  "year_retired": None}]}
    ag = ask(srv, "POST", "/api/v2/autocomplete/awarding_agency/", {"search_text": "army"})["answer"]
    assert [r["subtier_agency"]["name"] for r in ag["results"]] == ["Department of the Army"]
    assert ag["messages"] == srv.AGENCY_AC_MESSAGES
    va = ask(srv, "POST", "/api/v2/autocomplete/funding_agency/", {"search_text": "veterans"})["answer"]
    assert va["results"][0] == {"id": 561, "toptier_flag": True,
                                "toptier_agency": {"toptier_code": "036", "abbreviation": "VA",
                                                   "name": "Department of Veterans Affairs"},
                                "subtier_agency": {"abbreviation": "VA", "name": "Department of Veterans Affairs"}}
    assert ask(srv, "POST", "/api/v2/autocomplete/awarding_agency/", {"search_text": "veterans"})["answer"][
        "results"] == []
    rc = ask(srv, "POST", "/api/v2/autocomplete/recipient/", {"search_text": "acme", "limit": 5})["answer"]
    assert rc["count"] == 1 and rc["results"] == [{"recipient_name": "ACME CORP", "recipient_level": None,
                                                    "uei": None, "duns": None}]
    old = ask(srv, "POST", "/api/v2/autocomplete/recipient/", {"search_text": "gam", "limit": 5})["answer"]
    assert old["results"][0]["recipient_name"] == "GAMMA INC"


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


def test_keyword_match_skips_slow_phrase_prefix():
    from server import _keyword_match
    assert _keyword_match(["drone"]) == '"drone"*'
    assert _keyword_match(["software", "license"]) == '"software license" OR "software licenses"'
    assert _keyword_match(["medical", "supplies"]) == '"medical supplies"'
    assert _keyword_match(["part", "123"]) == '"part 123"'
