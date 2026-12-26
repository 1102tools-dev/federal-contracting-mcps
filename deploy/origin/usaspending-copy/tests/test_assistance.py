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


def test_build_data_date_comes_from_the_data(tmp_path):
    """2026-12: full files named 12-15 whose rows ended on 12-04 made a copy claim 12-14. The data date is the day of
    the newest last_modified_date, never later than the day before the oldest file."""
    rows = fixture_rows()
    pq = str(tmp_path / "pq")
    write_parquet(pq, rows)
    out = str(tmp_path / "a.duckdb")
    build_assistance.main([pq, out, "--threads", "1", "--memory", "500MB"])
    newest = max(r["last_modified_date"] for r in rows if r.get("last_modified_date"))
    m = {k: json.loads(v) for k, v in q(out, "SELECT k, v FROM ameta")}
    assert m["data_date"] == min(newest[:10], "2026-12-14") and m["checked_through"] == m["data_date"]
    assert m["newest_last_modified"][:19] == newest[:19]
    assert build_assistance.verify(out)["newest_last_modified"] == m["newest_last_modified"]


def test_delta_data_date_comes_from_its_rows_and_caps_checked_through(built, tmp_path):
    """A Delta file moves the data date to its rows' newest change (at most the day before its date), and
    checked_through to that day: an old claim (here a record of a later check) is never carried past it."""
    live = str(tmp_path / "live.duckdb")
    shutil.copy(built, live)
    with open(str(tmp_path / "live.checked.json"), "w") as f:
        json.dump({"copy_id": build_assistance.copy_id(meta_of(live)),
                   "checked_through": str(TODAY + dt.timedelta(days=20))}, f)
    assert build_assistance.verify(live)["checked_through"] == str(TODAY + dt.timedelta(days=20))
    rows_end = TODAY + dt.timedelta(days=2)
    z = delta_zip(str(tmp_path / f"FY(All)_All_Assistance_Delta_{TODAY + dt.timedelta(days=10):%Y%m%d}.zip"),
                  [tx("T-N9-0", "ASST_NON_N-FAIN-9_9100", str(TODAY), 9, fain="N-FAIN-9", lm=f"{rows_end} 08:00:00")])
    out = str(tmp_path / "next.duckdb")
    build_assistance.main(["apply", "--db", live, "--out", out, "--zip", z, "--memory", "500MB", "--threads", "1"])
    m = meta_of(out)
    assert m["data_date"] == str(rows_end) and m["checked_through"] == str(rows_end)
    assert m["newest_last_modified"].startswith(f"{rows_end} 08:00:00")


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
    env["USASPENDING_COPY_INEXACT"] = "contracts_only"  # production passes those; what they would say is checked here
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
    # Sub-agency rows: live's code is the sub-tier abbreviation (RUS, SBA, FEMA ...) from its agency tables, with ids
    # and slugs; the copy answered code None (compare_live 2026-12-20). The assistance copy still passes them; every
    # type together is then answered as contracts only (said in messages), here passing on the fixture's reference,
    # which has no verified top-tier table ids.
    for sub in ("awarding_subagency", "funding_subagency"):
        for codes, why in ((GRANTS, "assistance_category_" + sub), (None, "no_subagency_reference")):
            f = {"time_period": period, **({"award_type_codes": codes} if codes else {})}
            assert ask(srv, "POST", CAT + sub + "/", {"filters": f, "limit": 1, "page": 1}) == {"pass": why}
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
    # Fourth-round sweep 2026-12-21: a count reads the window with its date_type (it read the default rule: DHS on
    # 2026-12-01 by action_date, 236 grants against live's 15). By action date only G2's latest action is inside.
    win = {"start_date": "2019-10-01", "end_date": "2020-12-31", "date_type": "action_date"}
    a = ask(srv, "POST", CNT, {"filters": {"time_period": [win]}})["answer"]
    assert a["results"]["grants"] == 1 and srv.CONTRACTS_ONLY_NOTE not in a["messages"]
    # A date_type the assistance copy cannot read: contracts and IDVs only, said in messages (not the default rule).
    lm = ask(srv, "POST", CNT, {"filters": {"time_period": [{**win, "date_type": "last_modified_date"}]}})["answer"]
    assert (lm["results"]["grants"], lm["results"]["direct_payments"]) == (0, 0)
    assert srv.CONTRACTS_ONLY_NOTE in lm["messages"]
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


def test_current_fiscal_year_without_its_full_file_goes_live(srv, monkeypatch):
    # Fifth-round sweep 2026-12-21: the copy held full files for FY2008-FY2026 only, with data dated 2026-12-14
    # (FY2027). FY2027 actions changed before the daily checks began (Oct 1 to mid-November) are in no file it read,
    # yet it counted itself complete. Grants in October 2026: copy $62.4B, live $258.5B; NASA grants with an action
    # in FY2027 Q1: copy 503, live 995; Johns Hopkins grants by action date in FY2026: copy 2,368, live 2,345 (their
    # FY2027 action, missing, is their latest). Until that year's full file is in, the answers it can change go live.
    import assistance
    real = assistance.effective
    held = build_assistance.fiscal_year(DATA_DATE) - 1
    monkeypatch.setattr(assistance, "effective", lambda m: {**real(m), "full_fys_through": held})
    srv._CACHE.clear()
    gap = assistance.GAP_REASON
    gap_start = f"{held}-10-01"
    # Award-level answers read each award's latest action, from any year: every window goes live, whole.
    for body in ({"filters": {"time_period": [{"start_date": "2019-10-01", "end_date": "2020-12-31"}]}},
                 {"filters": {"time_period": [{"start_date": "2019-10-01", "end_date": "2020-12-31",
                                               "date_type": "action_date"}]}},
                 {"filters": {"award_ids": ["G-FAIN-1"]}}):
        assert ask(srv, "POST", CNT, body) == {"pass": gap}, body
    assert ask(srv, "POST", SBA, {"subawards": False, "limit": 2, "page": 1, "sort": "Award Amount", "order": "desc",
                                  "filters": {"award_type_codes": GRANTS, "time_period": [
                                      {"start_date": "2017-10-01", "end_date": str(TODAY)}]},
                                  "fields": ["Award ID", "Award Amount"]}) == {"pass": gap}
    # Transaction sums: a window reaching into that year goes live (with contracts asked for too, not contracts-only).
    recent = [{"start_date": gap_start, "end_date": str(TODAY)}]
    assert ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {"award_type_codes": GRANTS,
                                                                      "time_period": recent}}) == {"pass": gap}
    assert ask(srv, "POST", SOT, {"group": "fiscal_year", "filters": {"time_period": recent}}) == {"pass": gap}
    assert ask(srv, "POST", CAT + "awarding_agency/", {"filters": {"time_period": recent}}) == {"pass": gap}
    # A contracts-only filter counts no assistance award: still answered from the copy.
    naics = ask(srv, "POST", CNT, {"filters": {"naics_codes": ["541512"]}})["answer"]["results"]
    assert naics["grants"] == 0 and naics["contracts"] >= 1
    # Spending by PSC or NAICS: assistance adds no rows, so the copy still answers.
    assert ask(srv, "POST", CAT + "naics/", {"filters": {"time_period": recent}})["answer"]["results"]
    # A window that ends before that year is still answered from the copy.
    old = {"group": "fiscal_year", "filters": {"award_type_codes": GRANTS, "time_period": [
        {"start_date": "2018-10-01", "end_date": "2019-09-30"}]}}
    assert ask(srv, "POST", SOT, old)["answer"]["results"][0]["Grant_Obligations"] == 100
    # With that year's full file held, nothing changes.
    monkeypatch.setattr(assistance, "effective", real)
    srv._CACHE.clear()
    assert "answer" in ask(srv, "POST", CNT, {"filters": {"award_ids": ["G-FAIN-1"]}})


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
    assert _sync(asst_dir, "--assistance-no-daily") == 0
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
    assert _sync(asst_dir, "--assistance-no-daily") == 0 and fetched == []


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
    assert _sync(asst_dir, "--assistance-no-daily") == 8


def test_sync_assistance_docker_command_has_no_network():
    import sync
    cmd = sync.assistance_cmd("/srv/asst", "img", ["verify", "/asst/assistance.duckdb"], sync.ASSIST_VERIFY_MEMORY, local=False)
    assert cmd[:3] == ["docker", "run", "--rm"] and "--network" in cmd and cmd[cmd.index("--network") + 1] == "none"
    assert "/srv/asst:/asst" in cmd and cmd[-2:] == ["verify", "/asst/assistance.duckdb"]


# ---------------------------------------------------------------------------
# Daily check: custom exports of assistance transactions by last_modified_date
# ---------------------------------------------------------------------------

# The header of a real export (POST /api/v2/bulk_download/awards/, every assistance type, date_type
# last_modified_date): All_Assistance_PrimeTransactions_<stamp>_1.csv, 116 columns.
EXPORT_HEADER = ["assistance_transaction_unique_key", "assistance_award_unique_key", "award_id_fain",
    "modification_number", "award_id_uri", "sai_number", "federal_action_obligation", "total_obligated_amount",
    "total_outlayed_amount_for_overall_award", "indirect_cost_federal_share_amount", "non_federal_funding_amount",
    "total_non_federal_funding_amount", "face_value_of_loan", "original_loan_subsidy_cost",
    "total_face_value_of_loan", "total_loan_subsidy_cost", "generated_pragmatic_obligations",
    "disaster_emergency_fund_codes_for_overall_award",
    "outlayed_amount_from_COVID-19_supplementals_for_overall_award",
    "obligated_amount_from_COVID-19_supplementals_for_overall_award",
    "outlayed_amount_from_IIJA_supplemental_for_overall_award",
    "obligated_amount_from_IIJA_supplemental_for_overall_award", "action_date", "action_date_fiscal_year",
    "period_of_performance_start_date", "period_of_performance_current_end_date", "awarding_agency_code",
    "awarding_agency_name", "awarding_sub_agency_code", "awarding_sub_agency_name", "awarding_office_code",
    "awarding_office_name", "funding_agency_code", "funding_agency_name", "funding_sub_agency_code",
    "funding_sub_agency_name", "funding_office_code", "funding_office_name", "treasury_accounts_funding_this_award",
    "federal_accounts_funding_this_award", "object_classes_funding_this_award",
    "program_activities_funding_this_award", "recipient_uei", "recipient_duns", "recipient_name",
    "recipient_name_raw", "recipient_parent_uei", "recipient_parent_duns", "recipient_parent_name",
    "recipient_parent_name_raw", "recipient_country_code", "recipient_country_name", "recipient_address_line_1",
    "recipient_address_line_2", "recipient_city_code", "recipient_city_name",
    "prime_award_transaction_recipient_county_fips_code", "recipient_county_name",
    "prime_award_transaction_recipient_state_fips_code", "recipient_state_code", "recipient_state_name",
    "recipient_zip_code", "recipient_zip_last_4_code", "prime_award_transaction_recipient_cd_original",
    "prime_award_transaction_recipient_cd_current", "recipient_foreign_city_name",
    "recipient_foreign_province_name", "recipient_foreign_postal_code", "primary_place_of_performance_scope",
    "primary_place_of_performance_country_code", "primary_place_of_performance_country_name",
    "primary_place_of_performance_code", "primary_place_of_performance_city_name",
    "prime_award_transaction_place_of_performance_county_fips_code", "primary_place_of_performance_county_name",
    "prime_award_transaction_place_of_performance_state_fips_code", "primary_place_of_performance_state_name",
    "primary_place_of_performance_zip_4", "prime_award_transaction_place_of_performance_cd_original",
    "prime_award_transaction_place_of_performance_cd_current", "primary_place_of_performance_foreign_location",
    "cfda_number", "cfda_title", "funding_opportunity_number", "funding_opportunity_goals_text",
    "assistance_type_code", "assistance_type_description", "award_amount_basis_code", "award_amount_basis_name",
    "award_recipient_basis_code", "award_recipient_basis_name", "transaction_description",
    "prime_award_base_transaction_description", "business_funds_indicator_code",
    "business_funds_indicator_description", "business_types_code", "business_types_description",
    "correction_delete_indicator_code", "correction_delete_indicator_description", "action_type_code",
    "action_type_description", "record_type_code", "record_type_description", "highly_compensated_officer_1_name",
    "highly_compensated_officer_1_amount", "highly_compensated_officer_2_name",
    "highly_compensated_officer_2_amount", "highly_compensated_officer_3_name",
    "highly_compensated_officer_3_amount", "highly_compensated_officer_4_name",
    "highly_compensated_officer_4_amount", "highly_compensated_officer_5_name",
    "highly_compensated_officer_5_amount", "usaspending_permalink", "initial_report_date", "last_modified_date"]


def export_zip(path: str, rows: list[dict], header: list[str] = EXPORT_HEADER) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow([r.get(c) if r.get(c) is not None else "" for c in header])
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("All_Assistance_PrimeTransactions_2026-12-20_H12M00S00000000_1.csv", buf.getvalue())
    return path


def meta_of(path) -> dict:
    return {k: json.loads(v) for k, v in q(str(path), "SELECT k, v FROM ameta")}


def apply_export(live, out, z, since, through):
    build_assistance.main(["apply", "--db", live, "--out", out, "--export", z, "--since", since,
                           "--checked-through", through, "--memory", "500MB", "--threads", "1"])


def test_export_header_holds_every_column_the_copy_reads():
    assert len(EXPORT_HEADER) == 116 and set(COLS) <= set(EXPORT_HEADER)
    for c in (build_assistance.KEY, build_assistance.TXKEY, *build_assistance.MONEY_COLS,
              *build_assistance.DATE_COLS, *build_assistance.TIMESTAMP_COLS, *build_assistance.INT_COLS,
              *build_assistance.AWARD_RCP_COLS, *build_assistance.TX_RCP_COLS):
        assert c in EXPORT_HEADER, c
    # No delete flag the Delta reader would take: an export never deletes.
    with pytest.raises(ValueError):
        build_assistance.delete_flag_column(EXPORT_HEADER)


def test_coverage_complete_without_a_full_file_for_an_empty_new_year():
    fys = list(range(2008, 2027))
    c = build_assistance.coverage(fys, "2026-12-14", "2026-12-20")
    assert c["complete"] and c["coverage_end"] == "2026-12-20" and c["full_fys_through"] == 2026
    assert c["checked_through"] == "2026-12-20"
    # A missing year, or full files stopping before last fiscal year: incomplete.
    assert not build_assistance.coverage([y for y in fys if y != 2015], "2026-12-14")["complete"]
    stale = build_assistance.coverage(list(range(2008, 2026)), "2026-12-14", "2026-12-20")
    assert not stale["complete"] and stale["coverage_end"] == "2025-09-30"
    # checked_through never reads earlier than the data date.
    assert build_assistance.coverage(fys, "2026-12-14", "2026-12-01")["checked_through"] == "2026-12-14"
    # A last full year asserted beyond what is held is incomplete.
    assert not build_assistance.coverage(fys, "2026-12-14", None, 2027)["complete"]


def test_apply_export(built, tmp_path):
    live = str(tmp_path / "live.duckdb")
    shutil.copy(built, live)
    held = meta_of(live)
    assert held["checked_through"] == DATA_DATE and held["copy_id"]
    changed = tx("T-G2-0", "ASST_NON_G-FAIN-2_7529", "2020-05-01", 375, typ="05", fain="G-FAIN-2", agency=HHS,
                 rec="BETA COLLEGE", uei="ZZZZ00000001", parent=None, cfda="93.000", total=375,
                 base_desc="first ASST_NON_G-FAIN-2_7529", lm=f"{TODAY} 01:00:00")
    added = tx("T-N2-0", "ASST_NON_N-FAIN-2_9100", str(TODAY), 44, fain="N-FAIN-2", rec="NEW COLLEGE",
               uei="NNNN00000002", lm=f"{TODAY} 02:00:00")
    # Held at 2026-01-02: an export row from before then (cannot happen live, but never applied) is skipped.
    older = tx("T-D1-0", "ASST_AGG_URI1_9100", str(RECENT), 1, typ="10", uri="URI1", lm="2025-01-01 00:00:00")
    z = export_zip(str(tmp_path / "All_Assistance_PrimeTransactions_2026-12-20_H12M00S00000000.zip"),
                   [changed, added, older])
    out = str(tmp_path / "next.duckdb")
    since = str(dt.date.fromisoformat(DATA_DATE) - dt.timedelta(days=2))
    apply_export(live, out, z, since, str(TODAY))
    assert build_assistance.verify(out)["ok"]
    got = dict(q(out, "SELECT assistance_award_unique_key, award_obligation FROM aawards"))
    assert got["ASST_NON_G-FAIN-2_7529"] == 375 and got["ASST_NON_N-FAIN-2_9100"] == 44
    assert got["ASST_AGG_URI1_9100"] == 70  # not rolled back
    assert got["ASST_NON_H-FAIN-1_9100"] == 140 and len(got) == len(dict(q(live, "SELECT assistance_award_unique_key, "
                                                                                "1 FROM aawards"))) + 1
    m = meta_of(out)
    assert m["data_date"] == DATA_DATE and m["checked_through"] == str(TODAY) and m["coverage_end"] == str(TODAY)
    assert m["complete"] and m["copy_id"] != held["copy_id"] and m["deltas"] == []
    assert m["exports"][0]["changed"] == 2 and m["exports"][0]["skipped_older"] == 1
    assert m["exports"][0]["since"] == since


def test_apply_export_refuses_a_gap_or_missing_columns(built, tmp_path):
    live = str(tmp_path / "live.duckdb")
    shutil.copy(built, live)
    z = export_zip(str(tmp_path / "exp.zip"), [tx("T-N2-0", "ASST_NON_N-FAIN-2_9100", str(TODAY), 44, fain="N-2")])
    after = str(dt.date.fromisoformat(DATA_DATE) + dt.timedelta(days=1))
    with pytest.raises(SystemExit):  # starts after checked_through: the days between were never checked
        apply_export(live, str(tmp_path / "a.duckdb"), z, after, str(TODAY))
    assert not os.path.exists(tmp_path / "a.duckdb")
    short = export_zip(str(tmp_path / "short.zip"), [tx("T-N2-0", "ASST_NON_N-FAIN-2_9100", str(TODAY), 44)],
                       header=[c for c in EXPORT_HEADER if c != "cfda_title"])
    with pytest.raises(SystemExit):
        apply_export(live, str(tmp_path / "b.duckdb"), short, DATA_DATE, str(TODAY))
    assert not os.path.exists(tmp_path / "b.duckdb")
    # A clean empty export (header only) still moves checked_through.
    empty = export_zip(str(tmp_path / "empty.zip"), [])
    apply_export(live, str(tmp_path / "c.duckdb"), empty, DATA_DATE, str(TODAY))
    assert meta_of(tmp_path / "c.duckdb")["checked_through"] == str(TODAY)


def test_an_older_delta_file_cannot_roll_back_daily_changes(built, tmp_path):
    """A daily export already applied a newer version; the monthly Delta file arriving later (made before it)
    carries the older version and a deletion of a row re-modified since: neither is applied."""
    live = str(tmp_path / "live.duckdb")
    shutil.copy(built, live)
    newer = tx("T-G2-0", "ASST_NON_G-FAIN-2_7529", "2020-05-01", 400, typ="05", fain="G-FAIN-2", agency=HHS,
               rec="BETA COLLEGE", uei="ZZZZ00000001", parent=None, cfda="93.000", total=400,
               base_desc="first ASST_NON_G-FAIN-2_7529", lm=f"{TODAY} 05:00:00")
    remodified = tx("T-D1-0", "ASST_AGG_URI1_9100", str(RECENT), 80, typ="10", uri="URI1", rec="MULTIPLE RECIPIENTS",
                    uei=None, parent=None, desc="first ASST_AGG_URI1_9100", total=80, lm=f"{TODAY} 06:00:00")
    z = export_zip(str(tmp_path / "exp.zip"), [newer, remodified])
    mid = str(tmp_path / "mid.duckdb")
    apply_export(live, mid, z, DATA_DATE, str(TODAY))
    delta_day = dt.date.fromisoformat(DATA_DATE)  # older than the export: made before its rows were modified
    stale = dict(newer, federal_action_obligation="350", total_obligated_amount="350",
                 last_modified_date=f"{delta_day - dt.timedelta(days=3)} 00:00:00")
    delete_undated = {"assistance_transaction_unique_key": "t-d1-0", "correction_delete_indicator": "D"}
    delete_real = {"assistance_transaction_unique_key": "t-l1-0", "correction_delete_indicator": "D"}
    dz = delta_zip(str(tmp_path / f"FY(All)_All_Assistance_Delta_{delta_day:%Y%m%d}.zip"),
                   [stale, delete_undated, delete_real])
    out = str(tmp_path / "out.duckdb")
    build_assistance.main(["apply", "--db", mid, "--out", out, "--zip", dz, "--memory", "500MB", "--threads", "1"])
    got = dict(q(out, "SELECT assistance_award_unique_key, award_obligation FROM aawards"))
    assert got["ASST_NON_G-FAIN-2_7529"] == 400  # the newer version stays
    assert got["ASST_AGG_URI1_9100"] == 80  # modified after the Delta file was made: not deleted
    assert "ASST_NON_L-FAIN-1_12F0" not in got  # an ordinary deletion still applies
    m = meta_of(out)
    # The data date never moves back; checked_through goes to it (a Delta file proves nothing about later days; the
    # next daily check re-fetches from there).
    assert m["data_date"] == DATA_DATE and m["checked_through"] == DATA_DATE
    assert m["deltas"][0]["skipped_older"] == 2


@pytest.fixture
def fake_usaspending(monkeypatch, tmp_path):
    """Stands in for USAspending's bulk download: request_export / wait_for / download, no network. Set
    .rows and .zip (a local export zip) before running; .requests lists each request."""
    import sync

    class Fake:
        rows: int | None = 0
        zip: str | None = None
        fail: str | None = None
        name = "All_Assistance_PrimeTransactions_2099-01-01_H00M00S00000000.zip"  # made after the run starts
        requests: list = []

    fake = Fake()
    fake.requests = []

    def request_export(date_type, start, end, agency=sync.ALL, types=sync.TYPES):
        fake.requests.append({"date_type": date_type, "start": start, "end": end, "types": types})
        if fake.fail == "request":
            raise OSError("refused")
        return "https://api.usaspending.gov/api/v2/download/status?file_name=x"

    def wait_for(url, minutes, max_errors=10):
        if fake.fail == "export":
            sys.exit("export failed: An error occurred")
        return {"status": "finished", "total_rows": fake.rows,
                "file_url": "https://files.usaspending.gov/generated_downloads/" + fake.name}

    def download(url, dest):
        if fake.fail == "download":
            raise OSError("reset")
        shutil.copy(fake.zip, dest)

    monkeypatch.setattr(sync, "request_export", request_export)
    monkeypatch.setattr(sync, "wait_for", wait_for)
    monkeypatch.setattr(sync, "download", download)
    monkeypatch.setattr(sync, "assistance_delta_files", lambda today: [])
    return fake


def test_assistance_type_lists_match_the_query_services_groups():
    """sync.py and compare_live.py cannot import assistance.py (host Python, no duckdb): their lists must equal it."""
    import assistance
    import compare_live
    import sync
    every = [c for codes in assistance.GROUPS.values() for c in codes]
    assert sorted(sync.ASSIST_TYPES) == sorted(every) and len(set(sync.ASSIST_TYPES)) == len(sync.ASSIST_TYPES)
    assert {f"F{i:03d}" for i in range(1, 11)} <= set(sync.ASSIST_TYPES)
    assert compare_live.GRANTS == assistance.GRANTS and compare_live.LOANS == assistance.LOANS
    assert compare_live.DIRECT == assistance.DIRECT


def test_daily_check_with_zero_rows_over_days_is_a_broken_export(asst_dir, fake_usaspending, capsys):
    """2026-12-20: the export (without the F codes) came back with 0 rows and was taken for a quiet day; the copy then
    claimed to be current while missing every change after 12-04. 0 rows over more than a day changes nothing now."""
    import sync
    live = asst_dir / "assistance.duckdb"
    before = os.stat(live)
    assert _sync(asst_dir) == 8
    r = fake_usaspending.requests
    assert len(r) == 1 and r[0]["date_type"] == "last_modified_date" and r[0]["types"] == sync.ASSIST_TYPES
    assert "F001" in r[0]["types"] and "F003" in r[0]["types"]
    assert r[0]["start"] == dt.date.fromisoformat(DATA_DATE) - dt.timedelta(days=2)
    assert r[0]["end"] == TODAY + dt.timedelta(days=1)
    after = os.stat(live)
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)  # no rebuild
    assert not (asst_dir / "assistance.checked.json").exists()
    state = asst_dir / "assistance-state.json"
    assert "checked_through" not in (json.loads(state.read_text()) if state.exists() else {})
    assert "0 rows" in capsys.readouterr().out
    assert build_assistance.verify(str(live))["checked_through"] == DATA_DATE
    # The next run asks from the same day again.
    assert _sync(asst_dir) == 8 and r[1]["start"] == r[0]["start"]


def test_a_one_day_window_may_be_empty(asst_dir, fake_usaspending):
    # A repair may not start after checked_through (the days between would never be checked) ...
    assert _sync(asst_dir, "--assistance-since", str(TODAY)) == 8 and fake_usaspending.requests == []
    # ... but from it, a one-day window with no rows is a quiet day.
    live = asst_dir / "assistance.duckdb"
    with open(asst_dir / "assistance.checked.json", "w") as f:
        json.dump({"copy_id": meta_of(live)["copy_id"], "checked_through": str(TODAY)}, f)
    assert _sync(asst_dir, "--assistance-since", str(TODAY)) == 0
    assert fake_usaspending.requests[0]["start"] == TODAY
    side = json.loads((asst_dir / "assistance.checked.json").read_text())
    assert side["checked_through"] == str(TODAY)


def test_reused_export_caps_checked_through_below_the_old_value(asst_dir, fake_usaspending, monkeypatch, tmp_path):
    """A file USAspending made before this run is complete only through the day before it was made: that is what
    the copy is checked through afterwards, even when it claimed a later day before."""
    import sync
    live = asst_dir / "assistance.duckdb"
    later = (TODAY + dt.timedelta(days=1)).isoformat()
    with open(asst_dir / "assistance.checked.json", "w") as f:
        json.dump({"copy_id": meta_of(live)["copy_id"], "checked_through": later}, f)
    made = TODAY - dt.timedelta(days=1)
    fake_usaspending.name = f"All_Assistance_PrimeTransactions_{made}_H00M00S00000000.zip"
    fake_usaspending.rows = 1
    fake_usaspending.zip = export_zip(str(tmp_path / "x.zip"), [
        tx("T-N6-0", "ASST_NON_N-FAIN-6_9100", str(TODAY), 6, fain="N-FAIN-6", lm=f"{made} 00:00:00")])
    seen = []

    def fake_apply(asst, image, memory, local, change_args, label):
        seen.append(change_args)
        return {"copy_id": "x", "checked_through": change_args[change_args.index("--checked-through") + 1]}
    monkeypatch.setattr(sync, "_apply_assistance", fake_apply)
    assert _sync(asst_dir) == 0
    cap = str(made - dt.timedelta(days=1))
    assert seen[0][seen[0].index("--checked-through") + 1] == cap
    assert json.loads((asst_dir / "assistance-state.json").read_text())["checked_through"] == cap


def test_repair_resets_checked_through_from_a_given_day(asst_dir, fake_usaspending, tmp_path):
    """--assistance-since: one export of every type from that day through today, applied; checked_through is then
    exactly today even though the copy claimed later (the 2026-12-20 repair)."""
    import sync
    live = asst_dir / "assistance.duckdb"
    claimed = (TODAY + dt.timedelta(days=5)).isoformat()
    with open(asst_dir / "assistance.checked.json", "w") as f:
        json.dump({"copy_id": meta_of(live)["copy_id"], "checked_through": claimed}, f)
    since = TODAY - dt.timedelta(days=3)
    fake_usaspending.rows = 1
    fake_usaspending.zip = export_zip(str(tmp_path / "x.zip"), [
        tx("T-N7-0", "ASST_NON_N-FAIN-7_9100", str(TODAY), 7, fain="N-FAIN-7", typ="04", lm=f"{TODAY} 03:00:00")])
    assert _sync(asst_dir, "--assistance-since", str(since)) == 0
    r = fake_usaspending.requests
    assert len(r) == 1 and r[0]["start"] == since and r[0]["types"] == sync.ASSIST_TYPES
    m = meta_of(live)
    assert m["checked_through"] == str(TODAY) and m["exports"][-1]["since"] == str(since)
    assert build_assistance.verify(str(live))["checked_through"] == str(TODAY)
    assert dict(q(str(live), "SELECT assistance_award_unique_key, 1 FROM aawards"))["ASST_NON_N-FAIN-7_9100"] == 1
    # Still within the gap limit, and only with the daily export.
    assert _sync(asst_dir, "--assistance-since", str(TODAY - dt.timedelta(days=40))) == 8
    with pytest.raises(SystemExit):
        _sync(asst_dir, "--assistance-since", str(since), "--assistance-no-daily")


def test_daily_check_applies_changed_rows(asst_dir, fake_usaspending, tmp_path):
    live = asst_dir / "assistance.duckdb"
    before = os.stat(live).st_ino
    fake_usaspending.rows = 1
    fake_usaspending.zip = export_zip(str(tmp_path / "x.zip"), [
        tx("T-N3-0", "ASST_NON_N-FAIN-3_9100", str(TODAY), 9, fain="N-FAIN-3", lm=f"{TODAY} 03:00:00")])
    assert _sync(asst_dir) == 0
    assert os.stat(live).st_ino != before and os.stat(asst_dir / "assistance.prev.duckdb").st_ino == before
    m = meta_of(live)
    assert m["checked_through"] == str(TODAY) and m["data_date"] == DATA_DATE and m["complete"]
    assert dict(q(str(live), "SELECT assistance_award_unique_key, award_obligation FROM aawards"))[
        "ASST_NON_N-FAIN-3_9100"] == 9
    side = json.loads((asst_dir / "assistance.checked.json").read_text())
    assert side["copy_id"] == m["copy_id"] and side["checked_through"] == str(TODAY)
    assert not os.listdir(asst_dir / "changes") and not (asst_dir / "assistance.next.duckdb").exists()


def test_changes_after_quiet_days_apply_from_the_recorded_day(asst_dir, fake_usaspending, tmp_path):
    """Quiet days move checked_through in the record only; the next day's changes start from there (no gap)."""
    live = asst_dir / "assistance.duckdb"
    later = TODAY.isoformat()
    with open(asst_dir / "assistance.checked.json", "w") as f:
        json.dump({"copy_id": meta_of(live)["copy_id"], "checked_through": later}, f)
    assert build_assistance.verify(str(live))["checked_through"] == later
    fake_usaspending.rows = 1
    fake_usaspending.zip = export_zip(str(tmp_path / "x.zip"), [
        tx("T-N5-0", "ASST_NON_N-FAIN-5_9100", str(TODAY), 5, fain="N-FAIN-5", lm=f"{TODAY} 03:00:00")])
    assert _sync(asst_dir) == 0
    assert fake_usaspending.requests[0]["start"] == dt.date.fromisoformat(later) - dt.timedelta(days=2)
    m = meta_of(live)
    assert m["checked_through"] == str(TODAY) and m["exports"][0]["since"] == str(dt.date.fromisoformat(later)
                                                                                  - dt.timedelta(days=2))


@pytest.mark.parametrize("fail", ["request", "export", "download", "apply"])
def test_daily_check_failure_changes_nothing(asst_dir, fake_usaspending, tmp_path, capsys, fail):
    live = asst_dir / "assistance.duckdb"
    before = os.stat(live)
    fake_usaspending.fail = None if fail == "apply" else fail
    fake_usaspending.rows = 5
    # "apply": an export missing a column the copy holds is refused by build_assistance.py apply.
    fake_usaspending.zip = export_zip(str(tmp_path / "x.zip"), [tx("T-N4-0", "ASST_NON_N4_9100", str(TODAY), 1)],
                                      header=[c for c in EXPORT_HEADER if c != "cfda_title"])
    assert _sync(asst_dir) == 8
    after = os.stat(live)
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert not (asst_dir / "assistance.checked.json").exists()
    assert "checked_through" not in json.loads((asst_dir / "assistance-state.json").read_text()
                                               if (asst_dir / "assistance-state.json").exists() else "{}")
    assert not (asst_dir / "assistance.next.duckdb").exists() and not os.listdir(asst_dir / "changes")
    assert "ALERT" in capsys.readouterr().out


def test_daily_check_refuses_a_long_gap(asst_dir, fake_usaspending):
    assert _sync(asst_dir, "--assistance-max-gap-days", "1") == 8
    assert fake_usaspending.requests == [] and not (asst_dir / "assistance.checked.json").exists()


def test_a_failed_delta_step_does_not_stop_the_daily_check(asst_dir, fake_usaspending, monkeypatch, tmp_path):
    import sync
    monkeypatch.setattr(sync, "assistance_delta_files", lambda today: (_ for _ in ()).throw(OSError("blocked")))
    fake_usaspending.rows = 1
    fake_usaspending.zip = export_zip(str(tmp_path / "x.zip"), [
        tx("T-N8-0", "ASST_NON_N-FAIN-8_9100", str(TODAY), 8, fain="N-FAIN-8", lm=f"{TODAY} 03:00:00")])
    assert _sync(asst_dir) == 8  # the Delta step failed ...
    side = json.loads((asst_dir / "assistance.checked.json").read_text())
    assert side["checked_through"] == str(TODAY)  # ... the daily check still ran


def test_query_service_goes_by_checked_through(srv, monkeypatch):
    import assistance
    body = {"group": "fiscal_year", "filters": {"award_type_codes": GRANTS,
                                                "time_period": [{"start_date": "2018-10-01", "end_date": "2019-09-30"}]}}
    side = assistance.CHECKED_PATH
    assert side.endswith("assistance.checked.json")
    meta = meta_of(assistance.DB_PATH)
    # The file's own checked_through (its data date, yesterday) is more than 0 days old: stale.
    monkeypatch.setattr(assistance, "MAX_AGE_DAYS", 0)
    srv._CACHE.clear()
    assert ask(srv, "POST", SOT, body) == {"pass": "assistance_stale"}
    try:
        # A record of today's clean check for this very file: current, and answers carry that day.
        with open(side, "w") as f:
            json.dump({"copy_id": meta["copy_id"], "checked_through": str(TODAY)}, f)
        got = ask(srv, "POST", SOT, body)
        assert got["answer"]["results"][0]["Grant_Obligations"] == 100
        assert assistance.health()["checked_through"] == str(TODAY) and assistance.health()["complete"]
        # A record for another file counts for nothing.
        with open(side, "w") as f:
            json.dump({"copy_id": "another-file", "checked_through": str(TODAY + dt.timedelta(days=1))}, f)
        assert ask(srv, "POST", SOT, body) == {"pass": "assistance_stale"}
    finally:
        if os.path.exists(side):
            os.remove(side)
        srv._CACHE.clear()


def test_recipient_id_reach_leaves_out_ids_no_term_starts():
    """Speed (not a bug): a cheap LIMIT 1 probe says which id-like terms start any id; the id check's name scan and
    the match's id comparisons are skipped for the rest, with the same rows matched."""
    import assistance
    db = duckdb.connect()
    db.execute("CREATE TABLE r AS SELECT * FROM (VALUES ('ACME UNIVERSITY', NULL, 'ZZZZ00000001', NULL, NULL, NULL), "
               "('SAIC INC', 'SAIC', 'AB12CD34EF56', NULL, NULL, NULL)) t(recipient_name, recipient_parent_name_raw, "
               "recipient_uei, recipient_duns, recipient_parent_uei, recipient_parent_duns)")
    names, ids = ("recipient_name", "recipient_parent_name_raw"), assistance.ID_COLS
    assert assistance.id_reach(db, "r", ["SAIC", "ZZZZ", "ZZZZ00000001", "ACME UNIV"], ids) == {"ZZZZ", "ZZZZ00000001"}
    with pytest.raises(assistance.Pass, match="recipient_id_prefix"):
        assistance.check_id_prefix(db, "r", ["ZZZZ"], names, ids)
    assert assistance.check_id_prefix(db, "r", ["SAIC", "ZZZZ00000001"], names, ids) == {"ZZZZ00000001"}
    for terms in (["SAIC"], ["ACME"], ["ZZZZ00000001"], ["AB12"], ["SAIC", "ZZZZ00000001"], ["NONE"]):
        reach = assistance.id_reach(db, "r", terms, ids)
        full, fargs = assistance.recipient_match_sql(terms, names, ids)
        short, sargs = assistance.recipient_match_sql(terms, names, ids, reach)
        assert sorted(db.execute(f"SELECT recipient_name FROM r WHERE {full}", fargs).fetchall()) == \
            sorted(db.execute(f"SELECT recipient_name FROM r WHERE {short}", sargs).fetchall()), terms
    assert "starts_with" not in assistance.recipient_match_sql(["SAIC"], names, ids, set())[0]
