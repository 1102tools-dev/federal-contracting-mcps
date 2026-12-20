"""Recipient answers from USAspending's recipient tables (recipients.py) and the dump extraction (build_recipients.py),
on tiny fixtures: a recipient file loaded from CSV exports the way the extraction writes them, and a copy with tx and
hot.recipient_month built by build_hot.py's own query."""
from __future__ import annotations

import datetime as dt
import http.server
import json
import os
import sys
import threading
import zipfile
from decimal import Decimal

import duckdb
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import build_hot  # noqa: E402
import build_recipients as br  # noqa: E402
import recipients as rc  # noqa: E402
import usaspending_business_categories as ubc  # noqa: E402

TODAY = dt.date(2026, 12, 19)
DUMP = "usaspending-db_20261206.zip"
H = rc.hash_of
ACME, PARENT, BETA, GAMMA, OMEGA, SIGMA = (H("uei-" + u) for u in ("UEIACME00001", "UEIPARENT001", "UEIBETA00001",
                                                                       "UEIGAMMA0001", "UEIOMEGA0001", "UEISIGMA0001"))
DELTA = H("duns-123456789")
FLAG_COLS = sorted(set(ubc.FPDS_TO_CSV.values()))


def _csv_value(v):
    """One field as Postgres COPY ... CSV writes it: NULL empty, text quoted when needed, arrays as JSON."""
    if v is None:
        return ""
    if isinstance(v, list):
        v = json.dumps(v)
    s = str(v)
    if s == "" or any(c in s for c in ',"\n\r'):
        return '"' + s.replace('"', '""') + '"'
    return s


def _write_csv(path, table, rows):
    cols = [c for c, _t in br.TABLES[table]["cols"]]
    with open(path, "w", newline="") as f:
        f.write(",".join(cols) + "\n")
        for r in rows:
            f.write(",".join(_csv_value(r.get(c)) for c in cols) + "\n")


def _lookup(h, name, uei=None, duns=None, **kw):
    return {"id": abs(hash(h)) % 10 ** 9, "recipient_hash": h, "legal_business_name": name, "uei": uei, "duns": duns,
            "update_date": "2026-12-01 03:00:00.000000", "source": "sam", "alternate_names": kw.pop("alt", []),
            "business_types_codes": kw.pop("codes", []), **kw}


def _profile(h, level, name, uei=None, duns=None, aff=None):
    return {"id": abs(hash((h, level))) % 10 ** 9, "recipient_level": level, "recipient_hash": h,
            "recipient_unique_id": duns, "uei": uei, "recipient_name": name, "recipient_affiliations": aff or [],
            "award_types": ["contract"], "last_12_months": "1.00", "last_12_contracts": "1.00",
            "last_12_grants": "0.00",
            "last_12_direct_payments": "0.00", "last_12_loans": "0.00", "last_12_other": "0.00",
            "last_12_months_count": 1}


LOOKUP = [
    _lookup(ACME, "ACME CORP", "UEIACME00001", "111111111", parent_uei="UEIPARENT001",
            address_line_1="1 MAIN ST\nSUITE 2", city="RESTON", state="VA", zip5="20190", zip4="1234",
            country_code="UNITED STATES", congressional_district="VA11", codes=["LJ"], alt=["ACME CORPORATION"]),
    _lookup(PARENT, "ACME HOLDINGS", "UEIPARENT001", None, state="DE", country_code="USA",
            congressional_district="13.0"),
    _lookup(BETA, "BETA LLC", "UEIBETA00001", None, parent_uei="UEIPARENT001", state="MD"),
    _lookup(GAMMA, "GAMMA INC", "UEIGAMMA0001", None, state="TX"),
    _lookup(OMEGA, "OMEGA SYSTEMS", "UEIOMEGA0001", None, state="CA"),
    _lookup(SIGMA, "SIGMA WORKS", "UEISIGMA0001", None, state="WA"),
    _lookup(DELTA, "DELTA SERVICES", None, "123456789", state="NY", address_line_2=""),
]
PROFILE = [
    _profile(ACME, "C", "ACME CORP", "UEIACME00001", "111111111", ["UEIPARENT001"]),
    _profile(ACME, "R", "ACME CORP", "UEIACME00001", "111111111"),
    _profile(PARENT, "P", "ACME HOLDINGS", "UEIPARENT001", None, ["UEIACME00001", "UEIBETA00001", "UEIOMEGA0001"]),
    _profile(BETA, "C", "BETA LLC", "UEIBETA00001"),
    _profile(GAMMA, "R", "GAMMA INC", "UEIGAMMA0001"),
    _profile(OMEGA, "C", "OMEGA SYSTEMS", "UEIOMEGA0001"),
    _profile(SIGMA, "C", "SIGMA WORKS", "UEISIGMA0001"),
    _profile(DELTA, "R", "DELTA SERVICES", None, "123456789"),
    _profile(H("uei-UEIMULTI00001"), "R", "MULTIPLE RECIPIENTS", "UEIMULTI00001"),
]
DUNS = [{"broker_duns_id": "1", "awardee_or_recipient_uniqu": "111111111", "uei": "UEIACME00001",
         "legal_business_name": "ACME CORP", "business_types_codes": ["LJ"], "entity_structure": None,
         "update_date": "2026-11-01"}]
COUNTRIES = [{"country_code": "USA", "country_name": "UNITED STATES"}] + [
    {"country_code": f"X{i:02d}", "country_name": f"PLACE {i}"} for i in range(5)]


def tx(date, amount, name, uei, puei=None, pname=None, duns=None, raw=None, **flags):
    row = {"action_date": date, "federal_action_obligation": amount, "recipient_name": name, "recipient_uei": uei,
           "recipient_duns": duns, "recipient_parent_uei": puei, "recipient_parent_name": pname,
           "recipient_parent_duns": None, "recipient_name_raw": raw or name, "recipient_parent_name_raw": pname,
           "awarding_agency_code": "097", "awarding_agency_name": "Department of Defense",
           "funding_agency_name": "Department of Defense", "award_type_code": "D", "award_or_idv_flag": "AWARD"}
    row.update({c: "f" for c in FLAG_COLS})
    row.update(flags)
    return row


START = dt.date(2025, 12, 19)  # TODAY - 1 year: the first day 'latest' counts
TXS = [
    # ACME with its parent: both edge days of the year, a whole month inside it, and a day just outside.
    tx(START, "100.00", "ACME CORP", "UEIACME00001", "UEIPARENT001", "ACME HOLDINGS"),
    tx(START - dt.timedelta(days=1), "7.00", "ACME CORP", "UEIACME00001", "UEIPARENT001", "ACME HOLDINGS"),
    tx(dt.date(2026, 3, 10), "200.00", "ACME CORP", "UEIACME00001", "UEIPARENT001", "ACME HOLDINGS"),
    tx(dt.date(2026, 3, 31), "0.00", "ACME CORP", "UEIACME00001", "UEIPARENT001", "ACME HOLDINGS"),
    tx(TODAY, "50.00", "ACME CORP", "UEIACME00001", "UEIPARENT001", "ACME HOLDINGS"),
    # Dated after today: outside every profile window, but the latest action (its business categories count).
    tx(TODAY + dt.timedelta(days=3), "9.00", "ACME CORP", "UEIACME00001", "UEIPARENT001", "ACME HOLDINGS",
       contracting_officers_determination_of_business_size_code="S", veteran_owned_business="t"),
    # ACME without a parent (its R row), in FY2025.
    tx(dt.date(2025, 2, 1), "30.00", "ACME CORP", "UEIACME00001", raw="ACME CORPORATION"),
    # BETA under the same parent; OMEGA and SIGMA only years ago.
    tx(dt.date(2026, 6, 1), "80.00", "BETA LLC", "UEIBETA00001", "UEIPARENT001", "ACME HOLDINGS"),
    tx(dt.date(2015, 6, 1), "5.00", "OMEGA SYSTEMS", "UEIOMEGA0001", "UEIPARENT001", "ACME HOLDINGS"),
    tx(dt.date(2016, 6, 1), "6.00", "SIGMA WORKS", "UEISIGMA0001", "UEIPARENT001", "ACME HOLDINGS"),
    tx(dt.date(2026, 5, 5), "40.00", "GAMMA INC", "UEIGAMMA0001"),
    tx(dt.date(2026, 7, 7), "60.00", "DELTA SERVICES", None, duns="123456789"),
    # Before FY2008: never counted.
    tx(dt.date(2007, 9, 30), "1000.00", "ACME CORP", "UEIACME00001", "UEIPARENT001", "ACME HOLDINGS"),
]
ASSISTANCE_UEIS = {"UEIGAMMA0001"}


@pytest.fixture()
def copy(tmp_path, monkeypatch):
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    for t, rows in (("recipient_lookup", LOOKUP), ("recipient_profile", PROFILE), ("duns", DUNS),
                    ("ref_country_code", COUNTRIES)):
        _write_csv(csv_dir / f"{t}.csv", t, rows)
    out = str(tmp_path / "recipients.duckdb")
    br.load(str(csv_dir), out, DUMP)

    con = duckdb.connect()
    cols = list(dict.fromkeys(list(TXS[0])))
    types = {"action_date": "DATE", "federal_action_obligation": "DECIMAL(18,2)"}
    con.execute("CREATE TABLE tx (" + ", ".join(f'"{c}" {types.get(c, "VARCHAR")}' for c in cols) + ")")
    for r in TXS:
        con.execute(f"INSERT INTO tx VALUES ({', '.join('?' * len(cols))})", [r[c] for c in cols])
    con.execute("ATTACH ':memory:' AS hot")
    con.execute("CREATE TABLE hot.recipient_month AS " + build_hot.RECIPIENT_MONTH.replace("src.tx", "tx"))
    con.execute("CREATE TABLE arcp (recipient_uei VARCHAR, recipient_duns VARCHAR, recipient_name VARCHAR, "
                "recipient_parent_uei VARCHAR, recipient_parent_duns VARCHAR, recipient_parent_name VARCHAR)")
    for u in ASSISTANCE_UEIS:
        con.execute("INSERT INTO arcp (recipient_uei) VALUES (?)", [u])
    tx_cols = {r[0] for r in con.execute("SELECT column_name FROM (DESCRIBE tx)").fetchall()}
    monkeypatch.setattr(rc, "DB_PATH", out)
    monkeypatch.setattr(rc.COPY, "db", lambda: con)
    monkeypatch.setattr(rc.COPY, "hot", lambda table: True)
    monkeypatch.setattr(rc.COPY, "tx_columns", lambda: tx_cols)
    monkeypatch.setattr(rc.COPY, "assistance", lambda where, args: rc._rows(
        con, f"SELECT {', '.join(rc.RCP_COLS)} FROM arcp WHERE {where}", args))
    rc._STATE.update(stat=None, meta=None)
    rc._TLS.__dict__.clear()
    return con


def _sum(rows):
    return round(float(sum(Decimal(r["federal_action_obligation"]) for r in rows)), 2), len(rows)


def _expected(level, who, start, end):
    """Brute force over the fixture transactions: what live's transaction index would sum."""
    rows = [r for r in TXS if start <= r["action_date"] <= end and r["action_date"] >= dt.date(2007, 10, 1)]
    if level == "P":
        rows = [r for r in rows if r["recipient_parent_uei"] == who]
    else:
        rows = [r for r in rows if r["recipient_uei"] == who and (level == "C" or not r["recipient_parent_uei"])]
    return _sum(rows)


def _ask(fn, *args, **kw):
    try:
        return fn(*args, today=TODAY, **kw)
    except rc.Pass as p:
        return {"pass": str(p)}


def test_month_plan_splits_whole_and_part_months():
    full, parts = rc.month_plan(dt.date(2025, 12, 19), dt.date(2026, 12, 19))
    assert full == (rc._ym(dt.date(2026, 1, 1)), rc._ym(dt.date(2026, 11, 30)))
    assert parts == [(dt.date(2025, 12, 19), dt.date(2025, 12, 31)), (dt.date(2026, 12, 1), dt.date(2026, 12, 19))]
    assert rc.month_plan(dt.date(2025, 10, 1), dt.date(2026, 9, 30)) == (
        (2026 * 12 + 1, 2026 * 12 + 12), [])
    assert rc.month_plan(dt.date(2026, 3, 5), dt.date(2026, 3, 20)) == (None, [(dt.date(2026, 3, 5),
                                                                              dt.date(2026, 3, 20))])
    assert rc.window("latest", dt.date(2028, 2, 29)) == (dt.date(2027, 2, 28), dt.date(2028, 2, 29))
    assert rc.window("2025", TODAY) == (dt.date(2024, 10, 1), dt.date(2025, 9, 30))
    with pytest.raises(rc.Pass):
        rc.window("2007", TODAY)


@pytest.mark.parametrize("year", ["latest", "all", "2026", "2025", "2016"])
@pytest.mark.parametrize("rid,level,who", [(ACME + "-C", "C", "UEIACME00001"), (ACME + "-R", "R", "UEIACME00001"),
                                           (PARENT + "-P", "P", "UEIPARENT001")])
def test_profile_totals_match_the_transaction_index(copy, year, rid, level, who):
    a = _ask(rc.profile, rid, {"year": year})
    assert "pass" not in a, a
    start, end = rc.window(year, TODAY)
    amount, count = _expected(level, who, start, end)
    assert (a["total_transaction_amount"], a["total_transactions"]) == (amount if count else 0, count)
    assert a["total_face_value_loan_amount"] == 0 and a["total_face_value_loan_transactions"] == 0


def test_profile_fields(copy):
    a = _ask(rc.profile, ACME + "-C", None)
    assert list(a) == ["name", "alternate_names", "duns", "uei", "recipient_id", "recipient_level", "parent_id",
                       "parent_name", "parent_duns", "parent_uei", "parents", "business_types", "location",
                       "total_transaction_amount", "total_transactions", "total_face_value_loan_amount",
                       "total_face_value_loan_transactions"]
    assert (a["name"], a["duns"], a["uei"], a["recipient_level"]) == ("ACME CORP", "111111111", "UEIACME00001", "C")
    assert a["alternate_names"] == ["ACME CORPORATION"]
    assert a["parents"] == [{"parent_duns": None, "parent_name": "ACME HOLDINGS", "parent_id": PARENT + "-P",
                             "parent_uei": "UEIPARENT001"}]
    assert (a["parent_id"], a["parent_name"], a["parent_uei"]) == (PARENT + "-P", "ACME HOLDINGS", "UEIPARENT001")
    # SAM's LJ (limited liability company) and the latest action's flags (small, veteran owned).
    assert "limited_liability_corporation" in a["business_types"]
    assert {"small_business", "veteran_owned_business"} <= set(a["business_types"])
    assert a["business_types"] == sorted(a["business_types"])
    assert a["location"] == {"address_line1": "1 MAIN ST\nSUITE 2", "address_line2": None, "address_line3": None,
                             "foreign_province": None, "city_name": "RESTON", "county_name": None, "state_code": "VA",
                             "zip": "20190", "zip4": "1234", "foreign_postal_code": None,
                             "country_name": "UNITED STATES", "country_code": "USA", "congressional_code": "11"}
    p = _ask(rc.profile, PARENT + "-P", {"year": "all"})
    assert p["parents"] == [{"parent_id": PARENT + "-P", "parent_duns": None, "parent_uei": "UEIPARENT001",
                             "parent_name": "ACME HOLDINGS"}]
    assert p["location"]["congressional_code"] == "13" and p["business_types"] == []
    d = _ask(rc.profile, DELTA + "-R", {"year": "all"})
    assert (d["total_transaction_amount"], d["total_transactions"]) == (60.0, 1)
    assert d["location"]["address_line2"] == ""  # an empty string stays empty (not NULL)


def test_profile_passes_what_it_cannot_prove(copy):
    assert _ask(rc.profile, GAMMA + "-R", None) == {"pass": "recipient_has_assistance"}
    assert _ask(rc.profile, ACME + "-P", None) == {"pass": "recipient_not_in_file"}  # no such row: live 400
    assert _ask(rc.profile, H("uei-NOBODY000001") + "-R", None) == {"pass": "recipient_not_in_file"}
    assert _ask(rc.profile, ACME + "-C", {"year": "20x6"}) == {"pass": "recipient_year"}
    assert _ask(rc.profile, ACME + "-C", {"year": "2006"}) == {"pass": "recipient_year"}
    assert _ask(rc.profile, ACME + "-C", {"page": "1"}) == {"pass": "params"}
    # A contract action since the file under a name the file does not list.
    copy.execute("INSERT INTO tx (action_date, federal_action_obligation, recipient_name, recipient_uei, "
                 "recipient_name_raw) VALUES (?, 1, 'ACME CORP', 'UEIACME00001', 'ACME CORP NEW NAME')",
                 [dt.date(2026, 12, 10)])
    assert _ask(rc.profile, ACME + "-R", None) == {"pass": "recipient_new_name"}
    # A file older than the limit.
    try:
        rc.profile(ACME + "-R", None, today=dt.date(2027, 3, 1))
    except rc.Pass as p:
        assert str(p) == "recipients_stale"
    else:
        raise AssertionError("an old file answered")


def test_children(copy):
    kids = _ask(rc.children, "UEIPARENT001", {"year": "all"})
    # By transaction count, then by key: ACME has 5 in the window (FY2008 on, to today), the others 1 each.
    assert [k["name"] for k in kids][0] == "ACME CORP"
    rest = sorted([(BETA, "BETA LLC"), (OMEGA, "OMEGA SYSTEMS"), (SIGMA, "SIGMA WORKS")])
    assert [k["name"] for k in kids[1:]] == [n for _h, n in rest]
    acme = kids[0]
    assert acme == {"recipient_id": ACME + "-C", "name": "ACME CORP", "duns": "111111111", "uei": "UEIACME00001",
                    "amount": 357.0, "state_province": "VA"}
    # Latest: OMEGA and SIGMA have nothing in the year; two such children come back in the database's own order.
    assert _ask(rc.children, "UEIPARENT001", None) == {"pass": "recipient_children_order"}
    copy.execute("DELETE FROM tx WHERE recipient_uei = 'UEISIGMA0001'")
    copy.execute("DELETE FROM hot.recipient_month WHERE recipient_uei = 'UEISIGMA0001'")
    kids = _ask(rc.children, "UEIPARENT001", None)
    assert [(k["name"], k["amount"]) for k in kids] == [("ACME CORP", 350.0), ("BETA LLC", 80.0),
                                                        ("OMEGA SYSTEMS", 0)]
    assert kids[-1]["state_province"] == "CA"
    assert _ask(rc.children, "UEIACME00001", None) == {"pass": "recipient_not_a_parent"}
    assert _ask(rc.children, "UEIACME00001", {"year": "all"}) == []
    assert _ask(rc.children, "UEINOBODY001", None) == {"pass": "recipient_not_in_file"}
    assert _ask(rc.children, "bad id", None) == {"pass": "recipient_children_id"}


def test_search(copy):
    def ask(**body):
        return _ask(rc.search, {"limit": 10, "page": 1, "sort": "amount", "order": "desc", **body}, TODAY)
    a = ask(keyword="acme", award_type="contracts")
    # restock window: action dates after data date - 1 year (no upper bound).
    acme_c = sum(Decimal(r["federal_action_obligation"]) for r in TXS if r["recipient_uei"] == "UEIACME00001"
                 and r["recipient_parent_uei"] and r["action_date"] > START)
    parent = acme_c + Decimal("80.00")
    assert [(r["id"], r["amount"]) for r in a["results"]] == [(PARENT + "-P", float(parent)),
                                                              (ACME + "-C", float(acme_c))]
    assert a["page_metadata"]["total"] == 2  # ACME's R row had no contract in the year
    assert set(a["results"][0]) == {"id", "duns", "uei", "name", "recipient_level", "amount"}
    every = ask(keyword="acme")
    assert [r["id"] for r in every["results"]] == [PARENT + "-P", ACME + "-C", ACME + "-R"]
    assert every["results"][-1]["amount"] == 0.0
    assert ask(keyword="acme", page=2, limit=1)["results"][0]["id"] == ACME + "-C"
    assert ask(keyword="UEIBETA")["results"][0]["name"] == "BETA LLC"
    assert ask(keyword="gamma") == {"pass": "recipient_has_assistance"}
    assert ask(keyword="multiple")["page_metadata"]["total"] == 0  # placeholder names are left out
    assert ask() == {"pass": "recipient_no_keyword"}
    assert ask(keyword="acme", sort="name") == {"pass": "recipient_sort"}
    assert ask(keyword="acme", award_type="grants") == {"pass": "recipient_award_type"}
    # Equal amounts have no order upstream.
    assert ask(keyword="s") == {"pass": "recipient_amount_ties"}  # OMEGA and SIGMA: 0 each
    assert [r["name"] for r in ask(keyword="s", award_type="contracts")["results"]] == ["ACME HOLDINGS",
                                                                                       "DELTA SERVICES"]
    # A level new since the file (BETA without a parent: live has made it an R row the file lacks).
    assert ask(keyword="beta llc")["page_metadata"]["total"] == 1
    copy.execute("INSERT INTO hot.recipient_month (recipient_name, recipient_uei, fiscal_year, fiscal_month, "
                 "obligation, tx_count) VALUES ('BETA LLC', 'UEIBETA00001', 2026, 10, 5, 1)")
    assert ask(keyword="beta llc") == {"pass": "recipient_new_since_file"}
    # A recipient new since the file that matches the keyword: a grant recipient (every type) ...
    copy.execute("INSERT INTO arcp (recipient_uei, recipient_name) VALUES ('UEIZETA00001', 'ZETA ACME')")
    assert ask(keyword="acme") == {"pass": "recipient_new_since_file"}
    assert ask(keyword="acme", award_type="contracts")["page_metadata"]["total"] == 2
    # ... or a contractor.
    copy.execute("INSERT INTO hot.recipient_month (recipient_name, recipient_uei, fiscal_year, fiscal_month, "
                 "obligation, tx_count) VALUES ('NEWCO ACME', 'UEINEWCO0001', 2026, 9, 5, 1)")
    assert ask(keyword="acme") == {"pass": "recipient_new_since_file"}


def test_autocomplete(copy):
    def ac(text, limit=10):
        return _ask(rc.autocomplete, {"search_text": text, "limit": limit})
    # "ACME" is also inside a UEI (UEIACME00001): live adds that UEI's bucket with a top-hit name, so it passes.
    assert ac("acme") == {"pass": "recipient_ac_id_match"}
    a = ac("acme ")  # with the space no UEI holds it; the contains field still matches "ACME CORP", "ACME HOLDINGS"
    assert a["results"] == [{"recipient_name": "ACME CORP", "recipient_level": None, "uei": None, "duns": None},
                            {"recipient_name": "ACME HOLDINGS", "recipient_level": None, "uei": None,
                             "duns": None}]
    assert a["count"] == 2 and a["messages"] == rc.AC_MESSAGES
    assert [r["recipient_name"] for r in ac("acme ", limit=1)["results"]] == ["ACME CORP"]  # 2 rows (C, R) first
    assert [r["recipient_name"] for r in ac("corp acme")["results"]] == ["ACME CORP"]  # every word, any order
    assert [r["recipient_name"] for r in ac("me cor")["results"]] == ["ACME CORP"]  # the contains field
    assert ac("zzzz qqqq") == {"count": 0, "results": [], "messages": rc.AC_MESSAGES}
    assert ac("UEIACME") == {"pass": "recipient_ac_id_match"}  # UEI buckets carry a top-hit name
    assert ac("acme-corp") == {"pass": "recipient_ac_chars"}
    assert ac("acme ", limit=501) == {"pass": "limit"}
    # A recipient new since the file (a grant recipient here) whose name matches: live's index may list it.
    copy.execute("INSERT INTO arcp (recipient_uei, recipient_name) VALUES ('UEIZETA00001', 'ACME FOUNDATION')")
    assert ac("acme ") == {"pass": "recipient_new_since_file"}


def test_loader_keeps_nulls_empty_strings_arrays_and_line_breaks(copy):
    con = duckdb.connect(rc.DB_PATH, read_only=True)
    r = con.execute("SELECT address_line_1, address_line_2, alternate_names, business_types_codes, update_date FROM "
                    "recipient_lookup WHERE recipient_hash = ?", [ACME]).fetchone()
    assert r[0] == "1 MAIN ST\nSUITE 2" and r[1] is None and r[2] == ["ACME CORPORATION"] and r[3] == ["LJ"]
    assert r[4] == dt.datetime(2026, 12, 1, 3, 0)
    assert con.execute("SELECT address_line_2 FROM recipient_lookup WHERE recipient_hash = ?",
                       [DELTA]).fetchone()[0] == ""
    meta = rc.read_meta(con)
    assert meta["dump_date"] == "2026-12-06" and meta["schema"] == rc.SCHEMA and meta["rows"]["recipient_lookup"] == 7
    con.close()
    assert br.verify(rc.DB_PATH)["ok"]


def test_loader_refuses_a_bad_export(tmp_path):
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    for t, rows in (("recipient_lookup", LOOKUP + [LOOKUP[0]]), ("recipient_profile", PROFILE), ("duns", DUNS),
                    ("ref_country_code", COUNTRIES)):
        _write_csv(csv_dir / f"{t}.csv", t, rows)
    out = tmp_path / "recipients.duckdb"
    out.write_text("previous")
    with pytest.raises(br.Fail) as e:
        br.load(str(csv_dir), str(out), DUMP)
    assert e.value.code == 7 and "repeated recipient_hash" in str(e.value)
    assert out.read_text() == "previous"  # OUT unchanged


TOC = """;
; Archive created at 2026-12-06 01:00:00 UTC
;     dbname: data_store_api
;     Dumped from database version: 16.4
;     Dumped by pg_dump version: 16.4
;
21; 2615 16390 SCHEMA - rpt postgres
3101; 1259 17001 TABLE rpt recipient_lookup postgres
3102; 1259 17002 TABLE rpt recipient_profile postgres
3103; 1259 17003 TABLE int duns postgres
3104; 1259 17004 TABLE public ref_country_code postgres
3105; 1259 17005 TABLE rpt transaction_search postgres
9001; 0 17001 TABLE DATA rpt recipient_lookup postgres
9002; 0 17002 TABLE DATA rpt recipient_profile postgres
9003; 0 17003 TABLE DATA int duns postgres
9004; 0 17004 TABLE DATA public ref_country_code postgres
9005; 0 17005 TABLE DATA rpt transaction_search postgres
9100; 1259 17010 INDEX rpt recipient_lookup_hash_idx postgres
"""


def test_toc_and_zip_members(tmp_path):
    picked = br.pick_tables(br.parse_toc(TOC))
    assert {t: (s, e["data_id"]) for t, (s, e) in picked.items()} == {
        "recipient_lookup": ("rpt", "9001"), "recipient_profile": ("rpt", "9002"), "duns": ("int", "9003"),
        "ref_country_code": ("public", "9004")}
    with pytest.raises(br.Fail):
        br.pick_tables(br.parse_toc(TOC.replace("rpt recipient_profile", "rpt other_table")))
    z = tmp_path / "usaspending-db_20261206.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("pruned_data_store_api_dump/toc.dat", b"PGDMP-toc")
        for i in ("9001", "9002", "9003", "9004", "9005"):
            zf.writestr(f"pruned_data_store_api_dump/{i}.dat.gz", b"x" * int(i[-1]))
    assert br.zip_layout(str(z)) == ("directory", "pruned_data_store_api_dump")
    dest = tmp_path / "archive"
    br.copy_members(str(z), "pruned_data_store_api_dump", ["toc.dat", "9001.dat.gz"], str(dest))
    assert sorted(os.listdir(dest)) == ["9001.dat.gz", "toc.dat"]
    assert br.data_members(["9001.dat.gz", "toc.dat"], "9001") == "9001.dat.gz"
    sql = br.export_sql("rpt", "recipient_lookup", {c for c, _t in br.TABLES["recipient_lookup"]["cols"]})
    assert "array_to_json(alternate_names)::text" in sql and sql.endswith("WITH (FORMAT csv, HEADER true)")
    with pytest.raises(br.Fail):
        br.export_sql("rpt", "recipient_lookup", {"recipient_hash"})
    assert br.dump_date(DUMP) == "2026-12-06"


class _Files(http.server.BaseHTTPRequestHandler):
    body = b"0123456789" * 1000
    ranges = False

    def log_message(self, *a):
        pass

    def _head(self, status, length, extra=None):
        self.send_response(status)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes" if self.ranges else "none")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()

    def do_HEAD(self):
        self._head(200, len(self.body))

    def do_GET(self):
        rng = self.headers.get("Range")
        if rng and self.ranges:
            start = int(rng.split("=")[1].rstrip("-"))
            self._head(206, len(self.body) - start)
            self.wfile.write(self.body[start:])
        else:
            self._head(200, len(self.body))
            self.wfile.write(self.body)


def _serve(ranges):
    handler = type("H", (_Files,), {"ranges": ranges})
    srv = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_fetch_downloads_resumes_and_never_overwrites(tmp_path, monkeypatch):
    monkeypatch.setattr(br, "wait_for_quiet", lambda hours: None)
    monkeypatch.setattr(br.zipfile, "ZipFile", lambda p: _FakeZip())
    srv = _serve(ranges=False)
    url = f"http://127.0.0.1:{srv.server_port}/usaspending-db_20261206.zip"
    try:
        # A part file the server cannot resume: kept, run stops (exit 3).
        part = tmp_path / (DUMP + ".part")
        part.write_bytes(_Files.body[:100])
        with pytest.raises(br.Fail) as e:
            br.fetch(str(tmp_path), DUMP, url)
        assert e.value.code == 3 and part.read_bytes() == _Files.body[:100]
        part.unlink()
        path = br.fetch(str(tmp_path), DUMP, url)
        assert open(path, "rb").read() == _Files.body
        assert json.load(open(path + ".json"))["size"] == len(_Files.body)
        assert br.fetch(str(tmp_path), DUMP, url) == path  # already there: nothing fetched
    finally:
        srv.shutdown()
    srv = _serve(ranges=True)
    url = f"http://127.0.0.1:{srv.server_port}/usaspending-db_20261206.zip"
    try:
        d = tmp_path / "b"
        d.mkdir()
        (d / (DUMP + ".part")).write_bytes(_Files.body[:4321])
        path = br.fetch(str(d), DUMP, url)
        assert open(path, "rb").read() == _Files.body
    finally:
        srv.shutdown()


class _FakeZip:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def infolist(self):
        return [1]


def test_server_routes_to_recipients_when_on(monkeypatch):
    import server
    monkeypatch.setattr(server.rc, "enabled", lambda: True)
    monkeypatch.setattr(server.rc, "profile", lambda rid, params: {"profile": rid, "params": params})
    monkeypatch.setattr(server.rc, "children", lambda ident, params: [{"child_of": ident}])
    monkeypatch.setattr(server.rc, "autocomplete", lambda body: {"ac": body})
    assert server.recipient_profile("x-P", {"year": "all"}) == {"profile": "x-P", "params": {"year": "all"}}
    assert server.recipient_children("UEIPARENT001", None) == [{"child_of": "UEIPARENT001"}]
    assert server.autocomplete_recipient({"search_text": "a"}) == {"ac": {"search_text": "a"}}
