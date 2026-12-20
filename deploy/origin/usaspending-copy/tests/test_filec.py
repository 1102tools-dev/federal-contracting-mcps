"""File C copy tests: build_filec.py on rows from a real FY2019 download (tests/fixtures) and on synthetic rows, and the
query service's /awards/funding/ and award detail account sums (USASPENDING_FILEC_DB) beside the contracts fixture
copy from test_server.py. Offline only.
"""
from __future__ import annotations

import csv
import datetime as dt
import importlib
import json
import os
import shutil
import sys
import zipfile
from types import SimpleNamespace

import duckdb
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import build_filec  # noqa: E402

FIX = os.path.join(HERE, "fixtures")
SAMPLE_CONTRACTS = os.path.join(FIX, "filec_fy2019_contracts_sample.csv")
SAMPLE_UNLINKED = os.path.join(FIX, "filec_fy2019_unlinked_sample.csv")
with open(SAMPLE_CONTRACTS, newline="", encoding="utf-8") as _f:
    HEADER = next(csv.reader(_f))
STAMP = "2026-12-18_H10M11S12"
GSA, VA = "General Services Administration", "Department of Veterans Affairs"
TO1, TO2 = "CONT_AWD_TO1_4732_GS00Q14_4732", "CONT_AWD_TO2_4732_GS00Q14_4732"
FUND = "/api/v2/awards/funding/"


def write_csv(path: str, rows: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, HEADER)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in HEADER})


def make_zip(folder, fy: int, parts: dict[str, str]) -> str:
    """parts: {category: csv path}; named as USAspending names the download's files."""
    prefix = f"FY{fy}Q1-P12_All_TAS"
    path = os.path.join(str(folder), f"{prefix}_AccountBreakdownByAward_{STAMP}.zip")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for cat, src in parts.items():
            z.write(src, f"{prefix}_{cat}_AccountBreakdownByAward_{STAMP}_1.csv")
    return path


def stage(zip_path: str, stage_dir: str) -> None:
    build_filec.stage(SimpleNamespace(zip=zip_path, stage_dir=stage_dir, fy=None, scratch=None, threads=1,
                                      memory="256MB"))


def build(stage_dir: str, out: str) -> None:
    build_filec.build(SimpleNamespace(stage_dir=stage_dir, out=out, threads=1, memory="256MB"))


def row(key, agency, period, toa, outlay="0.00", defc="", piid="", parent="", fain="", uri="", fa="047-4534",
        fa_name="Acquisition Services Fund", oc="25.2", oc_name="Other services from non-Federal sources",
        pa="0001", pa_name="ACQUISITION SERVICES", lmd="2019-10-20", awarding="047", funding="036", a487="0.00",
        a497="0.00", desc="SERVICES"):
    return {"reporting_agency_name": agency, "owning_agency_name": agency, "submission_period": period,
            "agency_identifier_code": fa[:3], "main_account_code": fa[4:], "federal_account_symbol": fa,
            "federal_account_name": fa_name, "program_activity_code": pa, "program_activity_name": pa_name,
            "object_class_code": oc, "object_class_name": oc_name, "disaster_emergency_fund_code": defc,
            "disaster_emergency_fund_name": f"Name of {defc}" if defc else "",
            "transaction_obligated_amount": toa, "gross_outlay_amount_FYB_to_period_end": outlay,
            "USSGL487200_downward_adj_prior_year_prepaid_undeliv_order_oblig": a487,
            "USSGL497200_downward_adj_of_prior_year_paid_deliv_orders_oblig": a497, "award_unique_key": key,
            "award_id_piid": piid, "parent_award_id_piid": parent, "award_id_fain": fain, "award_id_uri": uri,
            "awarding_agency_code": awarding if key else "", "funding_agency_code": funding if key else "",
            "prime_award_base_transaction_description": desc, "last_modified_date": lmd}


# ---------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------

def test_stage_and_build_from_the_real_sample(tmp_path):
    """Rows of the FY2019 download (DoD contracts, quarterly that year; unlinked USDA rows): every row kept, linked
    rows sorted by award, submissions and ids listed."""
    z = make_zip(tmp_path, 2019, {"Contracts": SAMPLE_CONTRACTS, "Unlinked": SAMPLE_UNLINKED})
    stage(z, str(tmp_path / "st"))
    info = json.loads((tmp_path / "st" / "filec-FY2019.json").read_text())
    assert (info["rows"], info["linked"], info["unlinked"]) == (40, 30, 10)
    assert info["generated"] == "2026-12-18T10:11:12" and [c["category"] for c in info["csvs"]] == ["Contracts",
                                                                                                   "Unlinked"]
    out = str(tmp_path / "fc.duckdb")
    build(str(tmp_path / "st"), out)
    assert build_filec.verify(out)["ok"]
    con = duckdb.connect(out, read_only=True)
    rows = con.execute("SELECT reporting_fiscal_year, reporting_fiscal_period, reporting_fiscal_quarter, quarterly, "
                       "transaction_obligated_amount, federal_account_symbol, object_class_code, last_modified_date "
                       "FROM fc WHERE award_unique_key = 'CONT_AWD_M6785416C0006_9700_-NONE-_-NONE-' "
                       "ORDER BY reporting_fiscal_period").fetchall()
    assert len(rows) == 2 and all(r[0] == 2019 and r[3] is True and r[1] == r[2] * 3 for r in rows)
    subs = con.execute("SELECT reporting_agency_name, reporting_fiscal_period, last_modified_date, linked "
                       "FROM fc_sub WHERE reporting_agency_name = 'Department of Defense' ORDER BY 2").fetchall()
    assert [s[1] for s in subs] == sorted({s[1] for s in subs}) and all(s[1] in (3, 6, 9, 12) for s in subs)
    unlinked = con.execute("SELECT id FROM fc_ids WHERE kind = 'piid' AND award_unique_key IS NULL").fetchall()
    assert {"12619719F0239", "12552219M5013", "12453B19A0065"} <= {u[0] for u in unlinked}
    con.close()


def test_stage_keeps_quoted_line_breaks_and_counts_twice(tmp_path):
    p = str(tmp_path / "c.csv")
    write_csv(p, [row(TO1, GSA, "FY2019P09", "1.00", desc="LINE ONE\nLINE \"TWO\", WITH COMMA\r\nTHREE"),
                  row(TO2, GSA, "FY2019P09", "2.00")])
    stage(make_zip(tmp_path, 2019, {"Contracts": p}), str(tmp_path / "st"))
    info = json.loads((tmp_path / "st" / "filec-FY2019.json").read_text())
    assert info["rows"] == 2 and build_filec.csv_records(p) == 2


@pytest.mark.parametrize("bad", [{"transaction_obligated_amount": "12,00x"}, {"last_modified_date": "yesterday"},
                                 {"submission_period": "FY2019M09"}, {"submission_period": "FY2018P09"}])
def test_stage_stops_on_values_that_do_not_parse(tmp_path, bad):
    p = str(tmp_path / "c.csv")
    write_csv(p, [{**row(TO1, GSA, "FY2019P09", "1.00"), **bad}])
    with pytest.raises(SystemExit):
        stage(make_zip(tmp_path, 2019, {"Contracts": p}), str(tmp_path / "st"))
    assert not (tmp_path / "st" / "filec-FY2019.json").exists()


def test_stage_stops_on_a_malformed_row(tmp_path):
    p = str(tmp_path / "c.csv")
    write_csv(p, [row(TO1, GSA, "FY2019P09", "1.00")])
    with open(p, "a", encoding="utf-8") as f:
        f.write('"unterminated,quote\n')
    with pytest.raises((SystemExit, duckdb.Error, csv.Error)):
        stage(make_zip(tmp_path, 2019, {"Contracts": p}), str(tmp_path / "st"))


def test_verify_finds_a_broken_file(tmp_path):
    p = str(tmp_path / "c.csv")
    write_csv(p, [row(TO1, GSA, "FY2019P09", "1.00"), row(TO2, GSA, "FY2019P09", "2.00")])
    stage(make_zip(tmp_path, 2019, {"Contracts": p}), str(tmp_path / "st"))
    out = str(tmp_path / "fc.duckdb")
    build(str(tmp_path / "st"), out)
    con = duckdb.connect(out)
    con.execute("DELETE FROM fc WHERE award_unique_key = ?", [TO2])
    con.close()
    res = build_filec.verify(out)
    assert not res["ok"] and any("fc holds" in p for p in res["problems"])


# ---------------------------------------------------------------------------
# One zip per agency (FY2020 on: USAspending cannot generate the whole-year file)
# ---------------------------------------------------------------------------

def agency_zip(folder, fy: int, code: str, parts: dict[str, str], stamp: str = STAMP) -> str:
    """Named as the agency downloader saves USAspending's one-agency download: CODE_ + the generated name."""
    prefix = f"FY{fy}Q1-P12_{code}_TAS"
    os.makedirs(str(folder), exist_ok=True)
    path = os.path.join(str(folder), f"{code}_{prefix}_AccountBreakdownByAward_{stamp}.zip")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for cat, src in parts.items():
            z.write(src, f"{prefix}_{cat}_AccountBreakdownByAward_{stamp}_1.csv")
    return path


def stage_many(srcs, stage_dir, **kw) -> None:
    build_filec.stage(SimpleNamespace(srcs=list(srcs), stage_dir=stage_dir, fy=kw.get("fy"), scratch=None, threads=1,
                                      memory="256MB", agencies=kw.get("agencies"), done_log=kw.get("done_log")))


def agency_csvs(tmp_path):
    """GSA (047) and VA (036) rows of FY2021, as their two one-agency downloads would hold them."""
    g, v = str(tmp_path / "g.csv"), str(tmp_path / "v.csv")
    write_csv(g, [row(TO1, GSA, "FY2021P03", "1.00", lmd="2021-01-20"),
                  row(TO2, GSA, "FY2021P03", "2.00", lmd="2021-01-20")])
    write_csv(v, [row(TO1, VA, "FY2021P03", "4.00", fa="036-0160", lmd="2021-01-21"),
                  row("", VA, "FY2021P03", "8.00", piid="CALL9", fa="036-0160", lmd="2021-01-21")])
    return g, v


def test_stage_takes_a_folder_of_agency_zips(tmp_path):
    g, v = agency_csvs(tmp_path)
    d = tmp_path / "zips-agency" / "FY2021"
    agency_zip(d, 2021, "047", {"Contracts": g})
    agency_zip(d, 2021, "036", {"Contracts": v})
    stage_many([str(d)], str(tmp_path / "st"))
    info = json.loads((tmp_path / "st" / "filec-FY2021.json").read_text())
    assert info["source"] == "agency" and info["agencies"] == ["036", "047"] and info["rows"] == 4
    assert {z["agency"]: (z["rows"], z["reporting_agencies"]) for z in info["zips"]} == {"036": (2, [VA]),
                                                                                        "047": (2, [GSA])}
    out = str(tmp_path / "fc.duckdb")
    build(str(tmp_path / "st"), out)
    res = build_filec.verify(out)
    assert res["ok"] and res["agencies_by_fy"] == {"2021": ["036", "047"]} and res["rows"] == 4


def test_stage_takes_a_glob_and_keeps_the_newest_zip_per_agency(tmp_path):
    g, v = agency_csvs(tmp_path)
    d = tmp_path / "z"
    old = str(tmp_path / "old.csv")
    write_csv(old, [row(TO1, GSA, "FY2021P03", "999.00", lmd="2021-01-20")])
    agency_zip(d, 2021, "047", {"Contracts": old}, stamp="2026-12-01_H01M00S00123456")
    agency_zip(d, 2021, "047", {"Contracts": g}, stamp="2026-12-20_H11M44S13718084")
    agency_zip(d, 2021, "036", {"Contracts": v})
    stage_many([str(d / "*.zip"), str(d / "036_*.zip")], str(tmp_path / "st"))  # 036 named twice: once
    info = json.loads((tmp_path / "st" / "filec-FY2021.json").read_text())
    assert info["rows"] == 4 and [s["agency"] for s in info["skipped"]] == ["047"]
    assert info["generated"] == "2026-12-20T11:44:13"
    con = duckdb.connect()
    total = con.execute(f"SELECT sum(transaction_obligated_amount) FROM "
                        f"'{tmp_path / 'st' / 'filec-FY2021.parquet'}'").fetchone()[0]
    assert float(total) == 15.0


def test_stage_refuses_whole_year_and_agency_zips_together(tmp_path):
    g, v = agency_csvs(tmp_path)
    d = tmp_path / "z"
    agency_zip(d, 2021, "047", {"Contracts": g})
    whole = make_zip(d, 2021, {"Contracts": g})
    with pytest.raises(SystemExit, match="same rows"):
        stage_many([str(d)], str(tmp_path / "st"))
    with pytest.raises(SystemExit, match="more than one fiscal year"):
        stage_many([whole, agency_zip(tmp_path / "y", 2022, "036", {"Contracts": v})], str(tmp_path / "st"))
    assert not (tmp_path / "st" / "filec-FY2021.json").exists()


def test_stage_stops_on_a_row_in_two_agency_zips(tmp_path):
    g, _ = agency_csvs(tmp_path)
    d = tmp_path / "z"
    agency_zip(d, 2021, "047", {"Contracts": g})
    agency_zip(d, 2021, "036", {"Contracts": g})  # the same rows under another agency's name
    with pytest.raises(SystemExit, match="more than one zip"):
        stage_many([str(d)], str(tmp_path / "st"))


def test_verify_names_missing_agencies(tmp_path, capsys):
    g, v = agency_csvs(tmp_path)
    d = tmp_path / "z"
    agency_zip(d, 2021, "047", {"Contracts": g})
    agency_zip(d, 2021, "036", {"Contracts": v})
    lst = tmp_path / "agency_ids.txt"
    lst.write_text("1 036\n2 047\n3 012\n4 089\n")
    done = tmp_path / "agency_done.log"
    done.write_text("done FY2021 047 2 rows 1 MB\nempty FY2021 089\nempty FY2020 012\n")
    stage_many([str(d)], str(tmp_path / "st"), agencies=str(lst), done_log=str(done))
    assert "listed agencies have no zip: 012" in capsys.readouterr().out
    # An older whole-year FY2019 file beside it is "all" and not checked against the list.
    p = str(tmp_path / "c19.csv")
    write_csv(p, [row(TO1, GSA, "FY2019P09", "1.00")])
    stage(make_zip(tmp_path, 2019, {"Contracts": p}), str(tmp_path / "st"))
    write_csv(p, [row(TO1, GSA, "FY2020P09", "1.00")])
    stage(make_zip(tmp_path, 2020, {"Contracts": p}), str(tmp_path / "st"))
    out = str(tmp_path / "fc.duckdb")
    build(str(tmp_path / "st"), out)
    res = build_filec.verify(out, str(lst), str(done))
    assert not res["ok"] and res["missing_agencies"] == {"2021": ["012"]}
    assert res["agencies_by_fy"] == {"2019": "all", "2020": "all", "2021": ["036", "047"]}
    assert build_filec.verify(out, str(lst), str(done), allow_missing=True)["ok"]
    capsys.readouterr()
    assert build_filec.main(["verify", out, "--agencies", str(lst), "--done-log", str(done)]) == 1
    assert "012" in json.loads(capsys.readouterr().out)["problems"][0]
    with pytest.raises(SystemExit, match="verify failed"):
        build_filec.build(SimpleNamespace(stage_dir=str(tmp_path / "st"), out=out, threads=1, memory="256MB",
                                          agencies=str(lst), done_log=str(done)))


def test_zip_names(tmp_path):
    names = {"FY2017_FY2017Q1-P12_All_TAS_AccountBreakdownByAward_2026-12-18_H10M11S12.zip": (2017, "All"),
             "FY2019Q1-P12_All_TAS_AccountBreakdownByAward_2026-12-18_H10M11S12.zip": (2019, "All"),
             "012_FY2020Q1-P12_012_TAS_AccountBreakdownByAward_2026-12-20_H11M44S13718084.zip": (2020, "012"),
             "FY2018.zip": (2018, "All")}
    for n, want in names.items():
        (tmp_path / n).write_bytes(b"")
        info = build_filec.zip_info(str(tmp_path / n))
        assert (info["fy"], info["agency"]) == want
    (tmp_path / "012_FY2020Q1-P12_013_TAS_AccountBreakdownByAward_x.zip").write_bytes(b"")
    with pytest.raises(SystemExit, match="differ"):
        build_filec.zip_info(str(tmp_path / "012_FY2020Q1-P12_013_TAS_AccountBreakdownByAward_x.zip"))


def test_agency_zip_columns_match_the_whole_year_zip(tmp_path):
    """A one-agency download is the same generator with an agency filter: the same header (the real FY2019 sample's)
    staged either way gives the same rows."""
    whole = make_zip(tmp_path, 2019, {"Contracts": SAMPLE_CONTRACTS, "Unlinked": SAMPLE_UNLINKED})
    stage(whole, str(tmp_path / "a"))
    one = agency_zip(tmp_path / "g", 2019, "097", {"Contracts": SAMPLE_CONTRACTS, "Unlinked": SAMPLE_UNLINKED})
    stage_many([one], str(tmp_path / "b"))
    con = duckdb.connect()
    q = "SELECT * FROM '{}' ORDER BY ALL"
    assert con.execute(q.format(tmp_path / "a" / "filec-FY2019.parquet")).fetchall() == \
        con.execute(q.format(tmp_path / "b" / "filec-FY2019.parquet")).fetchall()


# ---------------------------------------------------------------------------
# Freshness against USAspending's submission records
# ---------------------------------------------------------------------------

def window(fy, month, quarter=False, due=None):
    return {"submission_fiscal_year": fy, "submission_fiscal_month": month, "is_quarter": quarter,
            "submission_fiscal_quarter": (month + 2) // 3,
            "submission_due_date": due or f"{fy - (1 if month <= 3 else 0)}-{(month % 12) + 1:02d}-15T00:00:00Z",
            "submission_reveal_date": "2019-01-01T00:00:00Z"}


WINDOWS = ([window(2017, m, True) for m in (6, 9, 12)] + [window(2018, m, True) for m in (3, 6, 9, 12)]
           + [window(2019, 3, True), window(2019, 6, True, due="2019-07-30T00:00:00Z")]
           + [window(2019, m, False, due=f"2019-{m + 1:02d}-30T00:00:00Z") for m in (6, 7, 8, 9)])
# Every agency's revealed submissions: (fy, period, quarterly) -> publication day.
SUBS = {GSA: {(2017, 12, True): "2017-11-15", (2018, 12, True): "2018-11-15", (2019, 6, False): "2019-07-20",
              (2019, 9, False): "2019-10-20"},
        VA: {(2017, 12, True): "2017-11-16", (2018, 12, True): "2018-11-16", (2019, 9, False): "2019-10-21"}}


def snapshot(subs=None, wins=None, fetched_at=None) -> dict:
    subs = SUBS if subs is None else subs
    dates: dict = {}
    for agency, s in subs.items():
        for (fy, period, quarterly), day in s.items():
            rows = dates.setdefault(str(fy), [])
            r = next((x for x in rows if x["agency_name"] == agency), None)
            if r is None:
                r = {"agency_name": agency, "abbreviation": "", "toptier_code": "", "periods": []}
                rows.append(r)
            r["periods"].append({"period": period, "quarter": (period + 2) // 3, "quarterly": quarterly,
                                 "submission_dates": {"publication_date": f"{day} 12:00:00+00",
                                                      "certification_date": ""}})
    return {"fetched_at": fetched_at or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "windows": WINDOWS if wins is None else wins, "publish_dates": dates}


def fixture_rows() -> dict[int, list[dict]]:
    """FY -> rows. TO1: GSA FY2019 P06 and P09 (its final), VA FY2018 Q4; TO2: two GSA rows of one period."""
    gsa17 = row("", GSA, "FY2017Q4", "5.00", piid="OTHER1", lmd="2017-11-15")
    va17 = row("", VA, "FY2017Q4", "5.00", piid="OTHER2", lmd="2017-11-16")
    gsa18 = row("", GSA, "FY2018Q4", "5.00", piid="OTHER3", lmd="2018-11-15")
    return {
        2017: [gsa17, va17],
        2018: [gsa18, row(TO1, VA, "FY2018Q4", "7.00", fa="036-0160", fa_name="General Operating Expenses",
                          lmd="2018-11-16", piid="TO1", parent="GS00Q14", oc="25.1", oc_name="Advisory")],
        2019: [row(TO1, GSA, "FY2019P06", "100.00", outlay="10.00", defc="Q", lmd="2019-07-20", piid="TO1",
                   parent="GS00Q14"),
               row(TO1, GSA, "FY2019P09", "50.00", outlay="30.00", a487="-1.00", defc="L", piid="TO1",
                   parent="GS00Q14", oc="", oc_name="", pa="", pa_name=""),
               row(TO2, GSA, "FY2019P09", "20.00", piid="TO2", parent="GS00Q14", fa="047-4535", fa_name="B Fund"),
               row(TO2, GSA, "FY2019P09", "30.00", outlay="", piid="TO2", parent="GS00Q14", fa="047-4536",
                   fa_name="A Fund"),
               row("", VA, "FY2019P09", "9.00", piid="CALL1", lmd="2019-10-21")],  # unlinked: CALL1 may link later
    }


def build_fixture(folder, rows_by_fy=None) -> str:
    rows_by_fy = rows_by_fy or fixture_rows()
    os.makedirs(folder, exist_ok=True)
    for fy, rows in rows_by_fy.items():
        p = os.path.join(str(folder), f"c{fy}.csv")
        write_csv(p, rows)
        stage(make_zip(folder, fy, {"Contracts": p}), os.path.join(str(folder), "st"))
    out = os.path.join(str(folder), "filec.duckdb")
    build(os.path.join(str(folder), "st"), out)
    return out


def test_status_finals_stale_and_missing_years(tmp_path):
    out = build_fixture(tmp_path)
    con = duckdb.connect(out, read_only=True)
    fsubs = build_filec.file_subs(con.execute("SELECT * FROM fc_sub").fetchall())
    con.close()
    st = build_filec.status(fsubs, snapshot(), [2017, 2018, 2019])
    assert st["stale"] == {} and st["missing_fys"] == [] and st["newest_fy"] == 2019
    g, v = build_filec.norm(GSA), build_filec.norm(VA)
    # The latest revealed FY2019 windows: monthly P09 (due 2019-10-30) beats quarterly Q2 (due 2019-07-30).
    assert st["finals"][(g, 2019)] == (9, False) and st["finals"][(v, 2018)] == (12, True)
    republished = {**SUBS, GSA: {**SUBS[GSA], (2019, 6, False): "2019-12-01"}}
    st = build_filec.status(fsubs, snapshot(republished), [2017, 2018, 2019])
    assert list(st["stale"]) == [g] and st["refetch_fys"] == [2019]
    new_period = {**SUBS, VA: {**SUBS[VA], (2019, 10, False): "2019-11-20"}}
    st = build_filec.status(fsubs, snapshot(new_period, WINDOWS + [window(2019, 10)]), [2017, 2018, 2019])
    assert list(st["stale"]) == [v]
    st = build_filec.status(fsubs, snapshot(wins=WINDOWS + [window(2020, 3, True)]), [2017, 2018, 2019])
    assert st["missing_fys"] == [2020] and 2020 in st["refetch_fys"]


def test_stale_command_names_years_to_fetch(tmp_path, capsys):
    out = build_fixture(tmp_path)
    snap = tmp_path / "snap.json"
    snap.write_text(json.dumps(snapshot({**SUBS, GSA: {**SUBS[GSA], (2018, 12, True): "2019-03-01"}})))
    capsys.readouterr()
    assert build_filec.main(["stale", out, str(snap)]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["refetch_fys"] == [2018] and list(rep["stale_agencies"]) == [build_filec.norm(GSA)]


# ---------------------------------------------------------------------------
# Query service
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    import test_server
    tmp = tmp_path_factory.mktemp("copy-filec")
    db = build_fixture(tmp / "filec")
    env = {"USASPENDING_COPY_DIR": str(tmp), "USASPENDING_COPY_WARM": "0", "USASPENDING_COPY_THREADS": "1",
           "USASPENDING_COPY_MEMORY": "256MB", "USASPENDING_FILEC_DB": db, "USASPENDING_COPY_INEXACT": "",
           "USASPENDING_COPY_TEMP_DIR": str(tmp)}
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    import filec
    import server
    importlib.reload(filec)
    server = importlib.reload(server)
    test_server._build(tmp, server)
    (tmp / "ref" / "filec_submissions.json").write_text(json.dumps(snapshot()))
    server.SNAP.refresh()
    yield server
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    importlib.reload(filec)
    importlib.reload(server)


def ask(srv, method, path, body=None):
    srv.SNAP.loaded_at = 0
    srv._CACHE.clear()
    return srv._answer_sync(method, path, {}, body or {})


def fund(srv, award=TO1, **kw):
    body = {"award_id": award, "limit": 50, "page": 1, "sort": "reporting_fiscal_date", "order": "desc", **kw}
    return ask(srv, "POST", FUND, body)


@pytest.fixture
def snap_file(srv):
    path = os.path.join(srv.DATA_DIR, "ref", "filec_submissions.json")
    yield path
    with open(path, "w") as f:
        json.dump(snapshot(), f)
    srv.fc._STATE["key"] = None


def put_snapshot(srv, path, snap) -> None:
    with open(path, "w") as f:
        json.dump(snap, f)
    srv.fc._STATE["key"] = None


def test_funding_answers_like_live(srv):
    a = fund(srv)["answer"]
    assert a["page_metadata"] == {"page": 1, "next": None, "previous": None, "hasNext": False, "hasPrevious": False}
    r = a["results"]
    assert [(x["reporting_fiscal_year"], x["reporting_fiscal_month"]) for x in r] == [(2019, 9), (2019, 6), (2018, 12)]
    assert list(r[0]) == ["transaction_obligated_amount", "gross_outlay_amount", "disaster_emergency_fund_code",
                          "federal_account", "account_title", "funding_agency_name", "funding_agency_id",
                          "funding_toptier_agency_id", "awarding_agency_name", "awarding_agency_id",
                          "awarding_toptier_agency_id", "object_class", "object_class_name", "program_activity_code",
                          "program_activity_name", "reporting_fiscal_year", "reporting_fiscal_quarter",
                          "reporting_fiscal_month", "is_quarterly_submission", "awarding_agency_slug",
                          "funding_agency_slug"]
    assert r[0] == {"transaction_obligated_amount": 50.0, "gross_outlay_amount": 30.0,
                    "disaster_emergency_fund_code": "L", "federal_account": "047-4534",
                    "account_title": "Acquisition Services Fund", "funding_agency_name": VA, "funding_agency_id": None,
                    "funding_toptier_agency_id": None, "awarding_agency_name": GSA, "awarding_agency_id": None,
                    "awarding_toptier_agency_id": None, "object_class": None, "object_class_name": None,
                    "program_activity_code": None, "program_activity_name": None, "reporting_fiscal_year": 2019,
                    "reporting_fiscal_quarter": 3, "reporting_fiscal_month": 9, "is_quarterly_submission": False,
                    "awarding_agency_slug": "general-services-administration",
                    "funding_agency_slug": "department-of-veterans-affairs"}
    assert (r[2]["is_quarterly_submission"], r[2]["reporting_fiscal_quarter"], r[2]["federal_account"]) == (
        True, 4, "036-0160")


def test_funding_sorts_and_pages(srv):
    asc = fund(srv, sort="transaction_obligated_amount", order="asc", limit=1, page=2)["answer"]
    assert [x["transaction_obligated_amount"] for x in asc["results"]] == [50.0]
    assert asc["page_metadata"] == {"page": 2, "next": 3, "previous": 1, "hasNext": True, "hasPrevious": True}
    # NULLs first descending (Postgres): TO1's P09 row has no object class.
    assert [x["object_class"] for x in fund(srv, sort="object_class")["answer"]["results"]] == [None, "25.2", "25.1"]
    past = fund(srv, page=9, limit=1)["answer"]
    assert past["results"] == [] and past["page_metadata"]["hasNext"] is False


def test_funding_passes_on_ties(srv):
    # TO2's two rows share a period (the default sort) and its agencies: live orders them as its plan happens to.
    assert fund(srv, TO2) == {"pass": "sort_ties"}
    assert fund(srv, TO2, sort="awarding_agency_name") == {"pass": "sort_ties"}
    by_amount = fund(srv, TO2, sort="transaction_obligated_amount")["answer"]["results"]
    assert [x["transaction_obligated_amount"] for x in by_amount] == [30.0, 20.0]
    assert by_amount[0]["gross_outlay_amount"] is None
    # A tie across the page's edge passes too.
    assert fund(srv, TO2, limit=1) == {"pass": "sort_ties"}


def test_funding_request_shapes_that_pass(srv):
    for body in ({"award_id": 123}, {"award_id": TO1, "limit": 101}, {"award_id": TO1, "limit": True},
                 {"award_id": TO1, "sort": "Award Amount"}, {"award_id": TO1, "order": "up"},
                 {"award_id": TO1, "extra": 1}, {"award_id": "not an id"}):
        assert "pass" in ask(srv, "POST", FUND, body), body
    # Defaults: sort federal_account desc, limit 10.
    a = ask(srv, "POST", FUND, {"award_id": TO1})
    assert a == {"pass": "sort_ties"}  # TO1 has two rows of account 047-4534


def test_funding_guards(srv):
    assert fund(srv, "CONT_AWD_CALL1_4732_BPA1_4732") == {"pass": "filec_shared_id"}  # an unlinked CALL1 row
    assert fund(srv, "CONT_AWD_TO9_9700_GS00Q14_9700") == {"pass": "filec_no_rows"}
    assert fund(srv, "CONT_AWD_NOPE_4732_-NONE-_-NONE-") == {"pass": "award_not_in_copy"}
    assert fund(srv, "ASST_NON_X_1234") == {"pass": "award_type_not_copied"}  # no assistance copy here


def test_funding_answers_empty_when_told(srv, monkeypatch):
    monkeypatch.setattr(srv.fc, "ANSWER_EMPTY", True)
    a = fund(srv, "CONT_AWD_TO9_9700_GS00Q14_9700")
    assert a["answer"]["results"] == [] and a["answer"]["page_metadata"]["hasNext"] is False


def test_funding_passes_when_agencies_differ(srv, monkeypatch):
    real = srv._filec_award

    def moved(award_id, rows):
        return {**real(award_id, rows), "funding": "Department of Defense"}
    monkeypatch.setattr(srv, "_filec_award", moved)
    assert fund(srv) == {"pass": "filec_agency_changed"}


def test_funding_freshness(srv, snap_file):
    put_snapshot(srv, snap_file, snapshot({**SUBS, GSA: {**SUBS[GSA], (2019, 9, False): "2019-12-02"}}))
    assert fund(srv) == {"pass": "filec_agency_stale"}
    # VA alone republished: TO1 has VA rows (and VA funds it), so it passes too.
    put_snapshot(srv, snap_file, snapshot({**SUBS, VA: {**SUBS[VA], (2017, 12, True): "2020-01-01"}}))
    assert fund(srv) == {"pass": "filec_agency_stale"}
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=30)).isoformat(timespec="seconds")
    put_snapshot(srv, snap_file, snapshot(fetched_at=old))
    assert fund(srv) == {"pass": "filec_snapshot_old"}
    put_snapshot(srv, snap_file, snapshot(wins=WINDOWS + [window(2020, 3, True)]))
    assert fund(srv) == {"pass": "filec_missing_fy"}
    os.remove(snap_file)
    srv.fc._STATE["key"] = None
    assert fund(srv) == {"pass": "filec_no_snapshot"}


def test_funding_hides_unrevealed_submissions(srv, snap_file):
    # The FY2019 P09 window not revealed yet (the download can hold a submission published before its reveal date).
    wins = [w for w in WINDOWS if not (w["submission_fiscal_year"] == 2019 and w["submission_fiscal_month"] == 9)]
    subs = {a: {k: v for k, v in s.items() if k != (2019, 9, False)} for a, s in SUBS.items()}
    put_snapshot(srv, snap_file, snapshot(subs, wins))
    assert fund(srv) == {"pass": "filec_unrevealed_rows"}


def test_filec_off_or_missing(srv, monkeypatch):
    monkeypatch.setattr(srv.fc, "DB_PATH", "")
    assert fund(srv) == {"pass": "filec_off"}
    monkeypatch.setattr(srv.fc, "DB_PATH", os.path.join(srv.DATA_DIR, "nope.duckdb"))
    assert fund(srv) == {"pass": "filec_missing"}


def test_award_detail_account_sums(srv, monkeypatch):
    assert ask(srv, "GET", f"/api/v2/awards/{TO1}/") == {"pass": "award_detail_needs_subawards"}
    monkeypatch.setattr(srv, "INEXACT", {"award_detail"})
    d = ask(srv, "GET", f"/api/v2/awards/{TO1}/")["answer"]
    # By disaster code, largest obligation first; outlays only from GSA's final FY2019 submission (P09): 30 - 1.
    assert d["account_obligations_by_defc"] == [{"code": "Q", "amount": 100.0}, {"code": "L", "amount": 50.0}]
    assert d["account_outlays_by_defc"] == [{"code": "Q", "amount": 0.0}, {"code": "L", "amount": 29.0}]
    assert (d["total_account_obligation"], d["total_account_outlay"], d["total_outlay"]) == (150.0, 29.0, 29.0)
    assert srv.fc.account_details(TO2, srv._filec_award, srv._toptier_by_code()) == {
        "total_account_outlay": 0, "total_account_obligation": 0, "account_outlays_by_defc": [],
        "account_obligations_by_defc": [], "total_outlay": None}


def test_award_detail_total_outlay_rules(srv, tmp_path):
    """fetch_total_outlays: null when the final submissions' outlays sum to zero; otherwise only rows with a gross
    outlay count (an adjustment alone on a row without one is left out)."""
    import filec
    rows = [{"reporting_agency_name": GSA, "reporting_fiscal_year": 2019, "reporting_fiscal_period": 9,
             "quarterly": False, "disaster_emergency_fund_code": None, "disaster_emergency_fund_name": None,
             "transaction_obligated_amount": None, "gross_outlay_amount": g, "ussgl487200": a, "ussgl497200": None}
            for g, a in ((None, srv.fc.Decimal("-2.00")), (srv.fc.Decimal("5.00"), srv.fc.Decimal("1.00")))]
    st = {"finals": {(build_filec.norm(GSA), 2019): (9, False)}, "ambiguous": set()}
    orig = filec.award_rows
    try:
        filec.award_rows = lambda *a: (rows, {}, st)
        assert filec.account_details(TO1, None, {})["total_outlay"] == 6.0
        filec.award_rows = lambda *a: (rows[:1] + [{**rows[1], "ussgl487200": srv.fc.Decimal("-3.00")}], {}, st)
        assert filec.account_details(TO1, None, {})["total_outlay"] is None  # -2 + 5 - 3 = 0
    finally:
        filec.award_rows = orig


def test_health_reports_filec(srv):
    from starlette.testclient import TestClient
    h = TestClient(srv.app).get("/health").json()
    assert h["filec"]["enabled"] is True and h["filec"]["ready"] is True and h["filec"]["fiscal_years"] == [
        2017, 2018, 2019]


def test_file_swap_is_picked_up(srv, tmp_path):
    rows = fixture_rows()
    # TO1's P06 row unlinked (the submission itself stays in the file).
    rows[2019] = [{**r, "award_unique_key": "", "award_id_piid": "OTHER9"} if r["submission_period"] == "FY2019P06"
                  else r for r in rows[2019]]
    new = build_fixture(tmp_path / "b", rows)
    live = srv.fc.DB_PATH
    keep = live + ".keep"
    shutil.copy(live, keep)
    try:
        os.replace(new, live)
        srv.fc._STATE["key"] = None
        assert [x["reporting_fiscal_month"] for x in fund(srv)["answer"]["results"]] == [9, 12]
    finally:
        os.replace(keep, live)
        srv.fc._STATE["key"] = None


def test_collation_rule():
    import filec
    assert filec.collation_safe("047-4534", "047-4535") and filec.collation_safe("A FUND", "B FUND")
    assert not filec.collation_safe("A-FUND", "A FUND") and not filec.collation_safe("a Fund", "B Fund")
    assert not filec.collation_safe("Fund", "FUND")


# ---------------------------------------------------------------------------
# compare_live and ref_snapshot
# ---------------------------------------------------------------------------

def test_compare_live_asks_funding_and_skips_internal_ids():
    import compare_live as cl
    qs = [q for q in cl.queries(dt.date(2026, 12, 20)) if q["tool"] == "get_award_funding"]
    assert len(qs) >= 10 and all(q["path"] == FUND and q["kind"] == "funding" for q in qs)
    assert any(q["body"]["award_id"] == "CONT_AWD_M6785416C0006_9700_-NONE-_-NONE-" for q in qs)
    live = {"results": [{"federal_account": "047-4534", "awarding_agency_id": 1, "transaction_obligated_amount": 5.0}],
            "page_metadata": {"hasNext": False}}
    copy = {"results": [{"federal_account": "047-4534", "awarding_agency_id": None, "transaction_obligated_amount": 5.0}],
            "page_metadata": {"hasNext": False}}
    assert cl.cmp_funding(live, copy) == []
    assert cl.cmp_funding(live, {**copy, "results": [{**copy["results"][0], "transaction_obligated_amount": 6.0}]})


def test_ref_snapshot_filec(tmp_path):
    import ref_snapshot as rs

    class FakeHttp:
        def __init__(self, fail=False):
            self.fail, self.calls = fail, []

        def _key(self, method, path, body):
            return str(tmp_path / "none")

        def get(self, path):
            self.calls.append(path)
            if path == rs.SUBMISSION_PERIODS_PATH:
                return {"available_periods": WINDOWS}
            if self.fail and "fiscal_year=2018" in path:
                return None
            fy = int(path.split("fiscal_year=")[1].split("&")[0])
            page = int(path.split("page=")[1].split("&")[0])
            rows = snapshot()["publish_dates"].get(str(fy), [])
            return {"results": rows if page == 1 else [], "page_metadata": {"hasNext": page == 1 and fy == 2019}}

    http = FakeHttp()
    gaps: list = []
    snap = rs.snap_filec(http, str(tmp_path), 2019, gaps)
    saved = json.loads((tmp_path / "filec_submissions.json").read_text())
    assert snap == saved and sorted(saved["publish_dates"]) == ["2017", "2018", "2019"] and gaps == []
    assert sum(1 for c in http.calls if "fiscal_year=2019" in c) == 2  # followed the second page
    os.remove(tmp_path / "filec_submissions.json")
    assert rs.snap_filec(FakeHttp(fail=True), str(tmp_path), 2019, gaps) is None
    assert not (tmp_path / "filec_submissions.json").exists() and gaps
