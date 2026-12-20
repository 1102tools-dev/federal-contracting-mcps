"""Assistance copy tests: build_assistance.py on tiny fixture files, its Delta apply, and the query service's
grant/loan answers (USASPENDING_ASSISTANCE_DB) beside the contracts fixture copy from test_server.py.

    pip install duckdb starlette httpx pytest && python -m pytest deploy/origin/usaspending-copy/tests
"""
from __future__ import annotations

import csv
import datetime as dt
import importlib
import io
import json
import os
import shutil
import sys
import zipfile

import duckdb
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import build_assistance  # noqa: E402

TODAY = dt.date.today()
RECENT = TODAY - dt.timedelta(days=30)
DATA_DATE = str(TODAY - dt.timedelta(days=1))
CURRENT_FY = TODAY.year + (1 if TODAY.month >= 10 else 0)

COLS = ["assistance_transaction_unique_key", "assistance_award_unique_key", "award_id_fain", "award_id_uri",
        "modification_number", "sai_number", "federal_action_obligation", "total_obligated_amount",
        "total_outlayed_amount_for_overall_award", "indirect_cost_federal_share_amount", "non_federal_funding_amount",
        "face_value_of_loan", "original_loan_subsidy_cost", "total_face_value_of_loan", "total_loan_subsidy_cost",
        "generated_pragmatic_obligations", "action_date", "action_date_fiscal_year", "period_of_performance_start_date",
        "period_of_performance_current_end_date", "awarding_agency_code", "awarding_agency_name",
        "awarding_sub_agency_code", "awarding_sub_agency_name", "funding_agency_code", "funding_agency_name",
        "funding_sub_agency_code", "funding_sub_agency_name", "recipient_uei", "recipient_duns", "recipient_name",
        "recipient_name_raw", "recipient_parent_uei", "recipient_parent_duns", "recipient_parent_name",
        "recipient_parent_name_raw", "primary_place_of_performance_country_code", "cfda_number", "cfda_title",
        "assistance_type_code", "assistance_type_description", "transaction_description",
        "prime_award_base_transaction_description", "last_modified_date"]
ED = ("Department of Education", "091", "Department of Education", "9100")
HHS = ("Department of Health and Human Services", "075", "National Institutes of Health", "7529")
USDA = ("Department of Agriculture", "012", "Rural Housing Service", "12F0")
TYPE_DESC = {"02": "BLOCK GRANT (A)", "03": "FORMULA GRANT (A)", "04": "PROJECT GRANT (B)",
             "05": "COOPERATIVE AGREEMENT (B)", "06": None, "07": "DIRECT LOAN (E)", "10": None, "-1": "NOT SPECIFIED"}


def tx(txkey, award, date, amount, typ="04", mod="0", fain=None, uri=None, agency=ED, rec="ACME UNIVERSITY",
       uei="ABCDEFGH1234", parent="ACME HOLDINGS", cfda="84.063", face="0", subsidy="0", total=None, base_desc=None,
       start=None, end="2030-09-30", country="USA", outlays=None, lm="2026-01-02 03:04:05", desc=None):
    loan = typ in build_assistance.LOAN_TYPES
    d = dt.date.fromisoformat(date)
    fy = d.year + (1 if d.month >= 10 else 0)
    first = base_desc or f"first {award}"
    return dict(zip(COLS, [
        txkey, award, fain, uri, mod, None, str(amount), str(total if total is not None else ""), outlays, None, "0",
        str(face), str(subsidy), str(face) if loan else None, str(subsidy) if loan else None,
        str(subsidy if loan else amount), date, str(fy), start or date, end, agency[1], agency[0], agency[3], agency[2],
        agency[1], agency[0], agency[3], agency[2], uei, "123456789", rec, rec, None, None, parent, parent, country, cfda,
        "Program", typ, TYPE_DESC.get(typ), desc or f"tx {txkey}", first, lm]))


def fixture_rows() -> list[dict]:
    g1 = "ASST_NON_G-FAIN-1_9100"
    g2 = "ASST_NON_G-FAIN-2_7529"
    rows = [
        # A grant with two actions; its first carries the award's base description.
        tx("T-G1-0", g1, "2019-03-01", 100, fain="G-FAIN-1", desc="first ASST_NON_G-FAIN-1_9100", total=150),
        tx("T-G1-1", g1, str(RECENT), 50, mod="1", fain="G-FAIN-1", total=150),
        tx("T-G2-0", g2, "2020-05-01", 300, typ="05", fain="G-FAIN-2", agency=HHS, rec="BETA COLLEGE",
           uei="ZZZZ00000001", parent=None, cfda="93.000", desc="first ASST_NON_G-FAIN-2_7529", total=300),
        # A loan: obligation 0, face value 1000, subsidy cost 30.
        tx("T-L1-0", "ASST_NON_L-FAIN-1_12F0", "2021-02-01", 0, typ="07", fain="L-FAIN-1", agency=USDA, face=1000,
           subsidy=30, rec="GAMMA FARMS", uei="GGGG00000001", parent=None, cfda="10.410",
           desc="first ASST_NON_L-FAIN-1_12F0"),
        # Aggregate direct payments: no FAIN, the URI is the displayed id.
        tx("T-D1-0", "ASST_AGG_URI1_9100", str(RECENT), 70, typ="10", uri="URI1", rec="MULTIPLE RECIPIENTS",
           uei=None, parent=None, desc="first ASST_AGG_URI1_9100", total=70),
        # History before FY2008: the full file's award total (140) is more than the copy's transactions (40).
        tx("T-H1-0", "ASST_NON_H-FAIN-1_9100", "2009-01-01", 40, typ="03", fain="H-FAIN-1", total=140,
           base_desc="awarded in 2006", rec="DELTA SCHOOL", uei="DDDD00000001", parent=None),
        tx("T-X1-0", "ASST_AGG_URIX_9100", "2015-01-01", 5, typ="-1", uri="URIX", rec="EPSILON", uei=None, parent=None,
           desc="first ASST_AGG_URIX_9100", total=5),
        # Type changes: a direct payment first, a project grant last. Spending over time buckets both actions as
        # the award's category (grant); the award type filter reads each transaction's own type.
        tx("T-C1-0", "ASST_NON_C-FAIN-1_9100", "2018-01-01", 10, typ="06", fain="C-FAIN-1", rec="ZETA LABS",
           uei="CCCC00000001", parent=None, desc="first ASST_NON_C-FAIN-1_9100", total=30),
        tx("T-C1-1", "ASST_NON_C-FAIN-1_9100", "2018-06-01", 20, typ="04", mod="1", fain="C-FAIN-1", rec="ZETA LABS",
           uei="CCCC00000001", parent=None, total=30),
    ]
    return rows


def write_parquet(folder, rows: list[dict]) -> None:
    os.makedirs(folder, exist_ok=True)
    con = duckdb.connect()
    con.execute("CREATE TABLE r (" + ", ".join(f'"{c}" VARCHAR' for c in COLS) + ")")
    for r in rows:
        con.execute(f"INSERT INTO r VALUES ({', '.join('?' * len(COLS))})", [r.get(c) for c in COLS])
    for fy in range(2008, CURRENT_FY + 1):
        path = os.path.join(folder, f"FY{fy}_All_Assistance_Full_20261215.parquet")
        con.execute(f"COPY (SELECT * FROM r WHERE action_date_fiscal_year = '{fy}') TO '{path}' (FORMAT parquet)")
    con.close()


def build(tmp, rows=None) -> str:
    pq = os.path.join(tmp, "pq")
    write_parquet(pq, fixture_rows() if rows is None else rows)
    out = os.path.join(tmp, "assistance.duckdb")
    build_assistance.main([pq, out, "--threads", "1", "--memory", "500MB", "--data-date", DATA_DATE])
    return out


def delta_zip(path: str, rows: list[dict], flag_col: str = "correction_delete_indicator") -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([flag_col, *COLS])
    for r in rows:
        w.writerow([r.get(flag_col, "C"), *[r.get(c) if r.get(c) is not None else "" for c in COLS]])
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("FY(All)_All_Assistance_Delta_1.csv", buf.getvalue())
    return path


# ---------------------------------------------------------------------------
# build_assistance.py
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def built(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("asst-build")
    return build(str(tmp))


def q(path, sql, args=None):
    con = duckdb.connect(path, read_only=True)
    try:
        return con.execute(sql, args or []).fetchall()
    finally:
        con.close()


def test_build_awards_follow_usaspending(built):
    v = build_assistance.verify(built)
    assert v["ok"] and v["problems"] == [] and v["data_date"] == DATA_DATE
    rows = dict((r[0], r[1:]) for r in q(built, "SELECT assistance_award_unique_key, award_display_id, award_obligation, "
                                                "award_loan_value, award_subsidy_cost, award_first_action_date, "
                                                "award_gap, award_description, assistance_type_code FROM aawards"))
    assert rows["ASST_NON_G-FAIN-1_9100"][:3] == ("G-FAIN-1", 150, 0)
    assert rows["ASST_NON_L-FAIN-1_12F0"][1:4] == (0, 1000, 30)  # loans: award amount is the subsidy cost
    assert rows["ASST_AGG_URI1_9100"][0] == "URI1"
    assert rows["ASST_AGG_URIX_9100"][0] == "URIX"  # type -1 shows the URI
    h = rows["ASST_NON_H-FAIN-1_9100"]
    assert h[1] == 140 and h[5] is True and h[6] == "awarded in 2006"  # pre-FY2008 history kept from the file
    assert rows["ASST_NON_G-FAIN-1_9100"][6] == "first ASST_NON_G-FAIN-1_9100"
    assert rows["ASST_NON_C-FAIN-1_9100"][7] == "04"  # latest transaction's type
    # Every transaction carries its award's type.
    assert q(built, "SELECT DISTINCT award_type_code FROM atx WHERE assistance_award_unique_key = "
                    "'ASST_NON_C-FAIN-1_9100'") == [("04",)]
    meta = dict(q(built, "SELECT k, v FROM ameta"))
    assert json.loads(meta["complete"]) is True and json.loads(meta["data_date"]) == DATA_DATE
    assert json.loads(meta["gap_awards"]) == 1


def test_latest_transaction_order():
    """Latest = action_date DESC NULLS FIRST, modification_number DESC NULLS FIRST, key DESC (USAspending)."""
    con = duckdb.connect()
    con.execute("CREATE TABLE t (assistance_transaction_unique_key VARCHAR, action_date DATE, modification_number "
                "VARCHAR, v INT)")
    con.execute("INSERT INTO t VALUES ('a', '2020-01-01', '2', 1), ('b', '2020-01-01', '10', 2), ('c', NULL, '0', 3),"
                "('d', '2019-01-01', NULL, 4)")
    latest = con.execute(f"SELECT arg_max(v, {build_assistance.ORDER_KEY}) FROM t").fetchone()[0]
    earliest = con.execute(f"SELECT arg_min(v, {build_assistance.ORDER_KEY}) FROM t").fetchone()[0]
    assert latest == 3 and earliest == 4  # a NULL date is latest; '2' > '10' as text
    ranked = con.execute(f"SELECT v FROM t ORDER BY {build_assistance.LATEST_ORDER}").fetchall()
    assert [r[0] for r in ranked] == [3, 1, 2, 4]  # make_pick: first row latest, last row earliest
    con.execute("DELETE FROM t WHERE v IN (3, 4)")
    assert con.execute(f"SELECT arg_max(v, {build_assistance.ORDER_KEY}) FROM t").fetchone()[0] == 1


def test_apply_delta(built, tmp_path):
    live = str(tmp_path / "live.duckdb")
    shutil.copy(built, live)
    new_day = TODAY - dt.timedelta(days=0)
    z = str(tmp_path / f"FY(All)_All_Assistance_Delta_{new_day:%Y%m%d}.zip")
    changed = tx("T-G2-0", "ASST_NON_G-FAIN-2_7529", "2020-05-01", 350, typ="05", fain="G-FAIN-2", agency=HHS,
                 rec="BETA COLLEGE", uei="ZZZZ00000001", parent=None, cfda="93.000", lm="2026-12-01 00:00:00")
    older = dict(changed, federal_action_obligation="999", last_modified_date="2026-11-01 00:00:00")
    gone = {"assistance_transaction_unique_key": "t-g1-1", "correction_delete_indicator": "D",
            "last_modified_date": "2026-12-02 00:00:00"}
    added = tx("T-N1-0", "ASST_NON_N-FAIN-1_9100", str(RECENT), 12, fain="N-FAIN-1", rec="NEW U", uei="NNNN00000001")
    ancient = tx("T-OLD-0", "ASST_NON_OLD_9100", "2006-01-01", 9, fain="OLD")
    delta_zip(z, [changed, older, gone, added, ancient])
    out = str(tmp_path / "next.duckdb")
    build_assistance.main(["apply", "--db", live, "--out", out, "--zip", z, "--memory", "500MB", "--threads", "1"])
    assert build_assistance.verify(out)["ok"]
    got = dict(q(out, "SELECT assistance_award_unique_key, award_obligation FROM aawards"))
    assert got["ASST_NON_G-FAIN-2_7529"] == 350  # the newest copy of the transaction wins
    assert got["ASST_NON_G-FAIN-1_9100"] == 100  # its later action was deleted
    assert got["ASST_NON_N-FAIN-1_9100"] == 12
    assert "ASST_NON_OLD_9100" not in got  # before FY2008: not held, as in the full files
    assert got["ASST_NON_H-FAIN-1_9100"] == 140  # history gap kept
    meta = {k: json.loads(v) for k, v in q(out, "SELECT k, v FROM ameta")}
    assert meta["data_date"] == str(new_day - dt.timedelta(days=1)) and meta["deltas"][0]["deleted"] == 1
    ids = dict(q(out, "SELECT assistance_award_unique_key, award_rowid FROM aawards"))
    before = dict(q(live, "SELECT assistance_award_unique_key, award_rowid FROM aawards"))
    assert all(ids[k] == v for k, v in before.items())  # rebuilt awards keep their row ids
    assert ids["ASST_NON_N-FAIN-1_9100"] > max(before.values())
    # The live file is never touched; an existing output is never overwritten.
    assert dict(q(live, "SELECT assistance_award_unique_key, award_obligation FROM aawards"))[
        "ASST_NON_G-FAIN-2_7529"] == 300
    with pytest.raises(SystemExit):
        build_assistance.main(["apply", "--db", live, "--out", out, "--zip", z])


def test_apply_follows_award_totals_in_delta_rows(built, tmp_path):
    """A changed row carries USAspending's award totals: a change to an award's history before FY2008 (a row the
    copy leaves out) moves its gap; a change in the copy's years with the same totals leaves it."""
    live = str(tmp_path / "live.duckdb")
    shutil.copy(built, live)
    z = str(tmp_path / f"FY(All)_All_Assistance_Delta_{TODAY:%Y%m%d}.zip")
    old_history = tx("T-H1-OLD", "ASST_NON_H-FAIN-1_9100", "2006-05-01", 160, typ="03", fain="H-FAIN-1", total=200,
                     base_desc="awarded in 2006", rec="DELTA SCHOOL", uei="DDDD00000001", parent=None)
    same_total = tx("T-C1-1", "ASST_NON_C-FAIN-1_9100", "2018-06-01", 25, typ="04", mod="1", fain="C-FAIN-1",
                    rec="ZETA LABS", uei="CCCC00000001", parent=None, total=35, base_desc="first ASST_NON_C-FAIN-1_9100")
    delta_zip(z, [old_history, same_total])
    out = str(tmp_path / "next.duckdb")
    build_assistance.main(["apply", "--db", live, "--out", out, "--zip", z, "--memory", "500MB", "--threads", "1"])
    got = {r[0]: r[1:] for r in q(out, "SELECT assistance_award_unique_key, award_obligation, award_gap FROM aawards")}
    assert got["ASST_NON_H-FAIN-1_9100"] == (200, True)  # 40 held + 160 before FY2008
    assert got["ASST_NON_C-FAIN-1_9100"] == (35, False)
    meta = {k: json.loads(v) for k, v in q(out, "SELECT k, v FROM ameta")}
    assert meta["gap_awards"] == 1


def test_apply_reads_old_delete_column(built, tmp_path):
    live = str(tmp_path / "live.duckdb")
    shutil.copy(built, live)
    z = delta_zip(str(tmp_path / f"FY(All)_All_Assistance_Delta_{TODAY:%Y%m%d}.zip"),
                  [{"assistance_transaction_unique_key": "T-D1-0", "correction_delete_ind": "D"}],
                  flag_col="correction_delete_ind")
    out = str(tmp_path / "next.duckdb")
    build_assistance.main(["apply", "--db", live, "--out", out, "--zip", z, "--memory", "500MB", "--threads", "1"])
    assert "ASST_AGG_URI1_9100" not in dict(q(out, "SELECT assistance_award_unique_key, 1 FROM aawards"))


# ---------------------------------------------------------------------------
# Query service
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def srv(tmp_path_factory, built):
    import test_server
    tmp = tmp_path_factory.mktemp("copy-asst")
    live = str(tmp / "assistance.duckdb")
    shutil.copy(built, live)
    env = {"USASPENDING_COPY_DIR": str(tmp), "USASPENDING_COPY_WARM": "0", "USASPENDING_COPY_THREADS": "1",
           "USASPENDING_COPY_MEMORY": "256MB", "USASPENDING_ASSISTANCE_DB": live,
           "USASPENDING_COPY_TEMP_DIR": str(tmp)}
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    import assistance
    import server
    importlib.reload(assistance)
    server = importlib.reload(server)
    test_server._build(tmp, server)
    server.SNAP.refresh()
    yield server
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    importlib.reload(assistance)
    importlib.reload(server)


def ask(srv, method, path, body=None):
    srv.SNAP.loaded_at = 0
    return srv._answer_sync(method, path, {}, body or {})


GRANTS = ["02", "03", "04", "05"]
LOANS = ["07", "08"]
SOT = "/api/v2/search/spending_over_time/"
CNT = "/api/v2/search/spending_by_award_count/"
SBA = "/api/v2/search/spending_by_award/"
CAT = "/api/v2/search/spending_by_category/"


def test_over_time_buckets_by_award_category(srv):
    a = ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {
        "award_type_codes": GRANTS + ["06", "10"], "time_period": [{"start_date": "2017-10-01",
                                                                     "end_date": "2018-09-30"}]}})
    r = a["answer"]["results"]
    assert len(r) == 1 and r[0]["Grant_Obligations"] == 30 and r[0]["Direct_Obligations"] == 0
    assert r[0]["aggregated_amount"] == 30 and r[0]["Contract_Obligations"] == 0
    # The type filter reads the transaction's own type: only the direct-payment action, still in the grant bucket.
    b = ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {
        "award_type_codes": ["06"], "time_period": [{"start_date": "2017-10-01", "end_date": "2018-09-30"}]}})
    assert b["answer"]["results"][0]["Grant_Obligations"] == 10
    assert a["data_date"] == DATA_DATE  # the older of the two copies' dates


def test_over_time_loans_other_and_months(srv):
    a = ask(srv, "POST", SOT, {"group": "month", "filters": {
        "award_type_codes": LOANS, "time_period": [{"start_date": "2021-02-01", "end_date": "2021-02-28"}]}})
    assert a["answer"]["results"] == [{**a["answer"]["results"][0], "Loan_Obligations": 30.0}]
    assert a["answer"]["results"][0]["time_period"] == {"fiscal_year": "2021", "month": "5"}
    # Type -1 has no award category: in no bucket.
    x = ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {
        "award_type_codes": ["-1"], "time_period": [{"start_date": "2014-10-01", "end_date": "2015-09-30"}]}})
    assert x["answer"]["results"][0]["aggregated_amount"] == 0


def test_over_time_all_types_adds_contracts_without_note(srv):
    period = [{"start_date": str(RECENT), "end_date": str(RECENT)}]
    a = ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {"time_period": period}})["answer"]
    r = a["results"][0]
    assert r["Grant_Obligations"] == 50 and r["Direct_Obligations"] == 70 and r["Contract_Obligations"] > 0
    assert srv.CONTRACTS_ONLY_NOTE not in a["messages"]
    assert r["aggregated_amount"] == round(r["Contract_Obligations"] + r["Idv_Obligations"] + 120, 2)


def test_over_time_filters(srv):
    period = [{"start_date": "2007-10-01", "end_date": str(TODAY)}]
    hhs = {"type": "awarding", "tier": "toptier", "name": HHS[0]}
    a = ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {"award_type_codes": GRANTS, "agencies": [hhs],
                                                                    "time_period": period}})["answer"]
    assert sum(r["Grant_Obligations"] for r in a["results"]) == 300
    p = ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {"award_type_codes": GRANTS,
                                                                    "program_numbers": ["84.063"],
                                                                    "time_period": period}})["answer"]
    assert sum(r["Grant_Obligations"] for r in p["results"]) == 150 + 20 + 40
    r = ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {"award_type_codes": GRANTS,
                                                                    "recipient_search_text": ["acme univ"],
                                                                    "time_period": period}})["answer"]
    assert sum(x["Grant_Obligations"] for x in r["results"]) == 150
    # A short id prefix that matches recipients only through their UEI: live expands it unpredictably.
    assert ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {
        "award_type_codes": GRANTS, "recipient_search_text": ["ZZZZ"], "time_period": period}}) == {
        "pass": "recipient_id_prefix"}
    full = ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {
        "award_type_codes": GRANTS, "recipient_search_text": ["ZZZZ00000001"], "time_period": period}})["answer"]
    assert sum(x["Grant_Obligations"] for x in full["results"]) == 300
    assert ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {
        "award_type_codes": GRANTS, "recipient_search_text": ['"ACME UNIVERSITY"'], "time_period": period}}) == {
        "pass": "recipient_quoted"}
    assert ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {
        "award_type_codes": GRANTS, "place_of_performance_locations": [{"country": "USA", "state": "VA"}],
        "time_period": period}}) == {"pass": "assistance_pop_location"}
    # Contract-only filters: no grant can match.
    n = ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {"award_type_codes": GRANTS, "naics_codes": ["5415"],
                                                                    "time_period": period}})["answer"]
    assert all(x["aggregated_amount"] == 0 for x in n["results"])


def test_window_rules(srv):
    assert ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {
        "award_type_codes": GRANTS, "time_period": [{"start_date": "2005-10-01", "end_date": "2010-09-30"}]}}) == {
        "pass": "window_before_copy"}


def test_categories(srv):
    period = [{"start_date": "2007-10-01", "end_date": str(TODAY)}]
    a = ask(srv, "POST", CAT + "awarding_agency/", {"filters": {"award_type_codes": GRANTS, "time_period": period},
                                                     "limit": 10, "page": 1})["answer"]
    assert [(r["name"], r["amount"]) for r in a["results"]] == [(HHS[0], 300.0), (ED[0], 210.0)]
    s = ask(srv, "POST", CAT + "awarding_subagency/", {"filters": {"award_type_codes": GRANTS, "time_period": period},
                                                        "limit": 1, "page": 1})["answer"]
    assert s["results"][0]["name"] == HHS[2] and s["page_metadata"]["hasNext"] is True
    # Everything: contracts and assistance together, one list, no contracts-only note.
    allr = ask(srv, "POST", CAT + "awarding_agency/", {"filters": {"time_period": period}})["answer"]
    names = [r["name"] for r in allr["results"]]
    assert HHS[0] in names and "General Services Administration" in names
    assert srv.CONTRACTS_ONLY_NOTE not in allr["messages"]
    assert ask(srv, "POST", CAT + "psc/", {"filters": {"award_type_codes": GRANTS, "time_period": period}})[
        "answer"]["results"] == []
    assert ask(srv, "POST", CAT + "recipient/", {"filters": {"award_type_codes": GRANTS, "time_period": period}}) == {
        "pass": "assistance_category_recipient"}


def test_counts(srv):
    a = ask(srv, "POST", CNT, {"filters": {"time_period": [{"start_date": "2007-10-01", "end_date": str(TODAY)}]}})
    r = a["answer"]["results"]
    assert (r["grants"], r["loans"], r["direct_payments"], r["other"]) == (4, 1, 1, 1)
    assert r["contracts"] >= 1 and srv.CONTRACTS_ONLY_NOTE not in a["answer"]["messages"]
    # The default window: latest action on or after the start, first action on or before the end.
    w = ask(srv, "POST", CNT, {"filters": {"time_period": [{"start_date": "2019-10-01", "end_date": "2020-12-31"}]}})
    assert w["answer"]["results"]["grants"] == 2  # G1 (latest action recent) and G2
    ids = ask(srv, "POST", CNT, {"filters": {"award_ids": ["G-FAIN-1", "URI1"]}})["answer"]["results"]
    assert (ids["grants"], ids["direct_payments"], ids["contracts"]) == (1, 1, 0)
    lower = ask(srv, "POST", CNT, {"filters": {"award_ids": ["g-fain-1"]}})["answer"]["results"]
    assert lower["grants"] == 0  # USAspending matches the displayed id case-sensitively
    # An award with history before FY2008 may carry the program on an older action: pass while one could match.
    assert ask(srv, "POST", CNT, {"filters": {"program_numbers": ["93.000"]}}) == {"pass": "assistance_program_history"}
    recent = [{"start_date": "2019-10-01", "end_date": str(TODAY)}]
    p = ask(srv, "POST", CNT, {"filters": {"program_numbers": ["93.000"], "time_period": recent}})["answer"]["results"]
    assert (p["grants"], p["contracts"], p["idvs"]) == (1, 0, 0)


def test_search_grants(srv):
    body = {"subawards": False, "limit": 2, "page": 1, "sort": "Award Amount", "order": "desc",
            "filters": {"award_type_codes": GRANTS, "time_period": [{"start_date": "2017-10-01",
                                                                      "end_date": str(TODAY)}]},
            "fields": ["Award ID", "Recipient Name", "Award Amount", "Award Type", "Awarding Agency", "Description",
                       "Start Date", "End Date", "CFDA Number", "generated_internal_id", "Last Date to Order"]}
    a = ask(srv, "POST", SBA, body)["answer"]
    r = a["results"]
    assert [x["Award ID"] for x in r] == ["G-FAIN-2", "G-FAIN-1"]
    assert r[0]["Award Amount"] == 300.0 and r[0]["Award Type"] == "COOPERATIVE AGREEMENT (B)"
    assert r[0]["generated_internal_id"] == "ASST_NON_G-FAIN-2_7529" and r[0]["Last Date to Order"] is None
    assert r[1]["Description"] == "first ASST_NON_G-FAIN-1_9100" and r[1]["Start Date"] == "2019-03-01"
    assert a["page_metadata"]["hasNext"] is True and a["page_metadata"]["last_record_sort_value"] == "15000"
    assert "awarding_agency_id" in r[0]
    # Total Outlays: USAspending's index computes it differently from the files.
    assert ask(srv, "POST", SBA, {**body, "fields": ["Award ID", "Total Outlays"]}) == {
        "pass": "assistance_total_outlays"}
    # An award with history before FY2008 has an unknown start date.
    old = {**body, "filters": {"award_type_codes": GRANTS, "time_period": [{"start_date": "2008-10-01",
                                                                              "end_date": "2009-09-30"}]}}
    assert ask(srv, "POST", SBA, old) == {"pass": "assistance_start_date_history"}
    no_start = ask(srv, "POST", SBA, {**old, "fields": ["Award ID", "Award Amount"]})["answer"]
    assert no_start["results"][0]["Award Amount"] == 140.0


def test_search_loans_and_rules(srv):
    body = {"limit": 10, "page": 1, "sort": "Loan Value", "order": "desc",
            "filters": {"award_type_codes": LOANS},
            "fields": ["Award ID", "Loan Value", "Subsidy Cost", "Issued Date", "Award Amount"]}
    r = ask(srv, "POST", SBA, body)["answer"]["results"]
    assert r == [{"internal_id": None, "Award ID": "L-FAIN-1", "Loan Value": 1000.0, "Subsidy Cost": 30.0,
                  "Issued Date": "2021-02-01", "Award Amount": None, "generated_internal_id": "ASST_NON_L-FAIN-1_12F0"}]
    assert ask(srv, "POST", SBA, {**body, "sort": "Award Amount"}) == {"pass": "sort_Award Amount"}
    assert ask(srv, "POST", SBA, {**body, "filters": {"award_type_codes": ["07", "02"]}}) == {
        "pass": "award_type_mix"}
    assert ask(srv, "POST", SBA, {**body, "filters": {"award_type_codes": ["07", "A"]}}) == {"pass": "award_type_mix"}
    kw = {**body, "filters": {"award_type_codes": LOANS, "keywords": ["farm"]}}
    assert ask(srv, "POST", SBA, kw) == {"pass": "filter_keywords"}


def test_search_ties_pass(srv):
    body = {"limit": 1, "page": 1, "sort": "Awarding Agency", "order": "asc",
            "filters": {"award_type_codes": GRANTS}, "fields": ["Award ID", "Awarding Agency"]}
    assert ask(srv, "POST", SBA, body) == {"pass": "sort_tie"}


def test_transactions_of_assistance_pass(srv):
    assert ask(srv, "POST", "/api/v2/transactions/", {"award_id": "ASST_NON_G-FAIN-1_9100"}) == {
        "pass": "assistance_transactions"}


def test_stale_or_missing_copy(srv, monkeypatch):
    import assistance
    monkeypatch.setattr(assistance, "MAX_AGE_DAYS", -1)
    srv._CACHE.clear()
    body = {"group": "fiscal_year", "filters": {"award_type_codes": GRANTS,
                                                "time_period": [{"start_date": "2018-10-01", "end_date": "2019-09-30"}]}}
    assert ask(srv, "POST", SOT, body) == {"pass": "assistance_stale"}
    # Contracts asked for too: answered as without the assistance copy (contracts only, said in messages).
    mixed = ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {
        "time_period": [{"start_date": str(RECENT), "end_date": str(RECENT)}]}})["answer"]
    assert srv.CONTRACTS_ONLY_NOTE in mixed["messages"]


def test_file_swap_is_picked_up(srv, tmp_path, monkeypatch):
    import assistance
    monkeypatch.setattr(assistance, "RECHECK_SECONDS", 0.0)
    body = {"group": "fiscal_year", "filters": {"award_type_codes": GRANTS,
                                                "time_period": [{"start_date": "2019-10-01", "end_date": "2020-09-30"}]}}
    assert ask(srv, "POST", SOT, body)["answer"]["results"][0]["Grant_Obligations"] == 300
    rows = [r for r in fixture_rows() if r["assistance_transaction_unique_key"] != "T-G2-0"]
    new = build(str(tmp_path), rows)
    tmp_live = assistance.DB_PATH + ".new"
    shutil.copy(new, tmp_live)
    os.replace(tmp_live, assistance.DB_PATH)
    assert ask(srv, "POST", SOT, body)["answer"]["results"][0]["Grant_Obligations"] == 0
    # Put the module fixture's file back for the other tests.
    srv_build = os.path.join(os.path.dirname(assistance.DB_PATH), "restore.duckdb")
    write_parquet(str(tmp_path / "pq2"), fixture_rows())
    build_assistance.main([str(tmp_path / "pq2"), srv_build, "--threads", "1", "--memory", "500MB",
                           "--data-date", DATA_DATE])
    os.replace(srv_build, assistance.DB_PATH)
    assert ask(srv, "POST", SOT, body)["answer"]["results"][0]["Grant_Obligations"] == 300


def test_health_reports_assistance(srv):
    import assistance
    h = assistance.health()
    assert h["enabled"] and h["present"] and h["data_date"] == DATA_DATE


# ---------------------------------------------------------------------------
# sync.py --assistance
# ---------------------------------------------------------------------------

@pytest.fixture
def asst_dir(built, tmp_path):
    d = tmp_path / "asst"
    d.mkdir()
    shutil.copy(built, d / "assistance.duckdb")
    return d


def _sync(d, *extra):
    import sync
    return sync.main(["--data", str(d), "--hot", str(d), "--local", "--assistance", str(d), "--assistance-only",
                      *extra])


def test_sync_applies_new_delta_files_in_order(asst_dir, tmp_path, monkeypatch):
    import sync
    day1, day2 = TODAY - dt.timedelta(days=0), TODAY + dt.timedelta(days=1)
    src = tmp_path / "src"
    src.mkdir()
    z1 = delta_zip(str(src / f"FY(All)_All_Assistance_Delta_{day1:%Y%m%d}.zip"),
                   [tx("T-N1-0", "ASST_NON_N-FAIN-1_9100", str(RECENT), 12, fain="N-FAIN-1")])
    z2 = delta_zip(str(src / f"FY(All)_All_Assistance_Delta_{day2:%Y%m%d}.zip"),
                   [{"assistance_transaction_unique_key": "T-N1-0", "correction_delete_indicator": "D",
                     "last_modified_date": "2027-01-01 00:00:00"}])
    old = tmp_path / "src" / "FY(All)_All_Assistance_Delta_20200101.zip"  # older than the copy: never applied
    listed = [{"name": os.path.basename(p), "url": "https://files.usaspending.gov/x/" + os.path.basename(p),
               "date": dt.datetime.strptime(p[-12:-4], "%Y%m%d").date()} for p in (str(old), z1, z2)]
    monkeypatch.setattr(sync, "assistance_delta_files", lambda today: listed)
    fetched = []
    monkeypatch.setattr(sync, "download", lambda url, dest: (fetched.append(os.path.basename(dest)),
                                                             shutil.copy(src / os.path.basename(dest), dest)))
    before = os.stat(asst_dir / "assistance.duckdb").st_ino
    assert _sync(asst_dir) == 0
    assert fetched == [os.path.basename(z1), os.path.basename(z2)]
    live = str(asst_dir / "assistance.duckdb")
    assert os.stat(live).st_ino != before and os.stat(asst_dir / "assistance.prev.duckdb").st_ino == before
    assert "ASST_NON_N-FAIN-1_9100" not in dict(q(live, "SELECT assistance_award_unique_key, 1 FROM aawards"))
    meta = {k: json.loads(v) for k, v in q(live, "SELECT k, v FROM ameta")}
    assert meta["data_date"] == str(day2 - dt.timedelta(days=1)) and len(meta["deltas"]) == 2
    state = json.loads((asst_dir / "assistance-state.json").read_text())
    assert state["through"] == str(day2) and not os.listdir(asst_dir / "changes")
    # Nothing new on the next run.
    fetched.clear()
    assert _sync(asst_dir) == 0 and fetched == []


def test_sync_failure_keeps_the_live_copy(asst_dir, tmp_path, monkeypatch, capsys):
    import sync
    bad = tmp_path / f"FY(All)_All_Assistance_Delta_{TODAY:%Y%m%d}.zip"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("x.csv", "no,useful,columns\n1,2,3\n")
    before = os.stat(asst_dir / "assistance.duckdb").st_ino
    assert _sync(asst_dir, "--assistance-zip", str(bad)) == 8
    assert os.stat(asst_dir / "assistance.duckdb").st_ino == before
    assert not (asst_dir / "assistance.next.duckdb").exists()
    assert "ALERT" in capsys.readouterr().out
    monkeypatch.setattr(sync, "assistance_delta_files", lambda today: (_ for _ in ()).throw(OSError("blocked")))
    assert _sync(asst_dir) == 8


def test_sync_assistance_docker_command_has_no_network():
    import sync
    cmd = sync.assistance_cmd("/srv/asst", "img", ["verify", "/asst/assistance.duckdb"], "2g", local=False)
    assert cmd[:3] == ["docker", "run", "--rm"] and "--network" in cmd and cmd[cmd.index("--network") + 1] == "none"
    assert "/srv/asst:/asst" in cmd and cmd[-2:] == ["verify", "/asst/assistance.duckdb"]
