"""USAspending's database download: dump_tables.py (toc.dat and COPY text), dump_restore.py (inventory, plan,
convert to Parquet), build_dump.py (the query file and its daily delta) and dumpdb.py (the eight tools' answers),
on the synthetic download in tests/fixtures (tests/make_dump_fixture.py). Offline only."""
from __future__ import annotations

import datetime as dt
import gzip
import importlib
import json
import os
import shutil
import sys
import zipfile
from decimal import Decimal

import duckdb
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import award_detail as ad  # noqa: E402
import build_dump  # noqa: E402
import dump_restore  # noqa: E402
import dump_tables as dtab  # noqa: E402

ZIP = os.path.join(HERE, "fixtures", "usaspending-db_20261206.zip")
TODAY = dt.date(2026, 12, 8)  # the dumpdb tests' today: two days after the dump
THROUGH = "2026-12-07"


def h(prefix_value: str) -> str:
    """USAspending's recipient hash (md5 of the upper-cased 'uei-…' / 'duns-…' / 'name-…' text, as a UUID)."""
    import hashlib
    import uuid
    return str(uuid.UUID(hashlib.md5(prefix_value.upper().encode()).hexdigest()))


AAA, PPP, CCC, BBB = h("uei-AAA111111111"), h("uei-PPP111111111"), h("uei-CCC333333333"), h("uei-BBB222222222")


# ---------------------------------------------------------------------------
# toc.dat and COPY text
# ---------------------------------------------------------------------------

def test_read_toc_finds_tables_columns_and_files():
    with zipfile.ZipFile(ZIP) as zf:
        toc = dtab.read_toc(zf.read(dump_restore._toc_member(zf)))
    assert tuple(int(x) for x in toc["version"].split(".")[:2]) >= (1, 14)
    assert toc["compression"] == "gzip"
    data = {(e["namespace"], e["tag"]): e for e in toc["entries"] if e["desc"] == "TABLE DATA"}
    assert ("rpt", "transaction_search") in data and ("raw", "source_procurement_transaction") in data
    e = data[("rpt", "recipient_lookup")]
    assert e["filename"].endswith(".dat")
    cols = dtab.copy_columns(e["copy_stmt"])
    assert cols[:3] == ["id", "recipient_hash", "legal_business_name"]
    types = dtab.table_columns(next(x for x in toc["entries"] if x["desc"] == "TABLE"
                                    and (x["namespace"], x["tag"]) == ("rpt", "recipient_lookup"))["defn"])
    assert types["alternate_names"] == "text[]" and types["update_date"] == "timestamp with time zone"


@pytest.mark.parametrize("text, want", [
    ("{}", []), ("{a,b}", ["a", "b"]), ('{"a b","c,d"}', ["a b", "c,d"]), ('{"x \\"y\\""}', ['x "y"']),
    ("{NULL,a}", [None, "a"]), ('{"NULL"}', ["NULL"]), (None, None),
])
def test_pg_array(text, want):
    assert dtab.pg_array(text) == want


PG_BIN = os.environ.get("USASPENDING_TEST_PG_BIN", "")


@pytest.mark.skipif(not PG_BIN, reason="USASPENDING_TEST_PG_BIN (PostgreSQL 14-17 binaries) not set")
def test_fixture_remakes_and_pg_restore_agrees(tmp_path):
    import make_dump_fixture
    out = make_dump_fixture.make(PG_BIN, str(tmp_path / "usaspending-db_20261206.zip"))
    inv = dump_restore.inventory(out, str(tmp_path / "w"), os.path.join(PG_BIN, "pg_restore"))
    assert inv["pg_restore_check"]["ok"]
    with zipfile.ZipFile(ZIP) as a, zipfile.ZipFile(out) as b:
        assert sorted(a.namelist()) == sorted(b.namelist())


def test_toc_rejects_other_formats():
    with pytest.raises(ValueError):
        dtab.read_toc(b"PGDMP" + bytes([1, 15, 0, 4, 8, 1]) + b"\x00" * 40)  # format 1 (custom) is not a directory dump
    with pytest.raises(ValueError):
        dtab.read_toc(b"NOTPG" + b"\x00" * 40)


# ---------------------------------------------------------------------------
# inventory, plan, convert, build
# ---------------------------------------------------------------------------

def _snapshot(fetched_at: str | None = None) -> dict:
    """USAspending's submission snapshot for the fixture's File C submissions (filec_submissions.json)."""
    wins = [{"submission_fiscal_year": fy, "submission_fiscal_month": 12, "is_quarter": False,
             "submission_due_date": f"{fy}-11-14 00:00:00+00"} for fy in range(2017, 2027)]
    wins.append({"submission_fiscal_year": 2027, "submission_fiscal_month": 1, "is_quarter": False,
                 "submission_due_date": "2026-12-01 00:00:00+00"})
    dates = {str(fy): [{"agency_name": "Department of Defense", "abbreviation": "DOD", "toptier_code": "097",
                        "periods": [{"period": 12, "quarter": 4, "quarterly": False,
                                     "submission_dates": {"publication_date": f"{fy}-11-10 12:00:00+00",
                                                          "certification_date": ""}}]}]
             for fy in range(2017, 2027)}
    dates["2027"] = [{"agency_name": "Department of Defense", "abbreviation": "DOD", "toptier_code": "097",
                      "periods": [{"period": 1, "quarter": 1, "quarterly": False,
                                   "submission_dates": {"publication_date": "2026-11-25 12:00:00+00",
                                                        "certification_date": ""}}]}]
    return {"fetched_at": fetched_at or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "windows": wins, "publish_dates": dates}


FLAG_COLS = [*ad.BIZ_FLAGS.values(), *ad.BIZ_TEXT.values()]


def _copy_db(path: str) -> None:
    """A contracts copy's tx table holding the changes since the dump: T2 changed, a newer AAA action (its flags
    make the business categories), and a recipient the dump does not know."""
    con = duckdb.connect(path)
    flags = ", ".join(f'"{c}" VARCHAR' for c in FLAG_COLS)
    con.execute(f"""CREATE TABLE tx (contract_transaction_unique_key VARCHAR, action_date DATE, award_type_code VARCHAR,
        idv_type_code VARCHAR, recipient_uei VARCHAR, recipient_duns VARCHAR, recipient_name VARCHAR,
        recipient_name_raw VARCHAR, recipient_parent_uei VARCHAR, recipient_parent_duns VARCHAR,
        recipient_parent_name VARCHAR, federal_action_obligation DECIMAL(23,2), last_modified_date TIMESTAMP, {flags})""")
    base = ("AAA111111111", "111111111", "ACME WIDGETS LLC", "Acme Widgets LLC", "PPP111111111", "999999999",
            "ACME HOLDINGS")
    rows = [
        ("T2", "2026-11-20", "C", None, *base, "60.50", "2026-12-05 03:00:00", {}),
        ("T7", "2026-12-03", "C", None, *base, "10.00", "2026-12-04 03:00:00",
         {"woman_owned_business": "t", "for_profit_organization": "t",
          "contracting_officers_determination_of_business_size_code": "S"}),
        ("T8", "2026-12-02", None, "B", "ZZZ888888888", None, "ZETA NEWCO", "ZETA NEWCO", None, None, None, "5.00",
         "2026-12-03 03:00:00", {}),
        ("T0", "2026-03-01", "C", None, *base, "1.00", "2026-01-01 00:00:00", {}),  # older than the cutoff: ignored
    ]
    for r in rows:
        f = r[-1]
        con.execute(f"INSERT INTO tx VALUES ({', '.join(['?'] * (13 + len(FLAG_COLS)))})",
                    [*r[:-1], *[f.get(c) for c in FLAG_COLS]])
    con.close()


def _asst_db(path: str) -> None:
    con = duckdb.connect(path)
    con.execute("""CREATE TABLE atx (assistance_transaction_unique_key VARCHAR, action_date DATE,
        assistance_type_code VARCHAR, recipient_uei VARCHAR, recipient_duns VARCHAR, recipient_name VARCHAR,
        recipient_parent_uei VARCHAR, recipient_parent_duns VARCHAR, federal_action_obligation DECIMAL(23,2),
        original_loan_subsidy_cost DECIMAL(23,2), face_value_of_loan DECIMAL(23,2), last_modified_date TIMESTAMP)""")
    con.execute("INSERT INTO atx VALUES ('A9', '2026-12-01', '04', 'BBB222222222', '222222222', 'BETA TECH INC', "
                "NULL, NULL, 25.00, NULL, NULL, '2026-12-02 00:00:00')")
    con.close()


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("dump")
    work, pq = str(tmp / "work"), str(tmp / "pq")
    assert dump_restore.main(["inventory", ZIP, work]) == 0
    assert dump_restore.main(["plan", work, pq]) == 0
    assert dump_restore.main(["convert", ZIP, work, pq, "--threads", "1", "--memory", "512MB"]) == 0
    out = str(tmp / "dump.duckdb")
    assert build_dump.main(["build", pq, out, "--threads", "1", "--memory", "512MB"]) == 0
    _copy_db(str(tmp / "copy.duckdb"))
    _asst_db(str(tmp / "assistance.duckdb"))
    delta = str(tmp / "delta.duckdb")
    assert build_dump.main(["delta", out, delta, "--copy", str(tmp / "copy.duckdb"), "--assistance",
                            str(tmp / "assistance.duckdb"), "--changes-through", THROUGH, "--checked-through",
                            THROUGH, "--today", TODAY.isoformat(), "--threads", "1", "--memory", "512MB"]) == 0
    ref = tmp / "ref"
    ref.mkdir()
    (ref / "filec_submissions.json").write_text(json.dumps(_snapshot()))
    return {"tmp": tmp, "work": work, "pq": pq, "db": out, "delta": delta, "ref": str(ref)}


def test_inventory_maps_wanted_tables(built):
    inv = json.load(open(os.path.join(built["work"], "inventory.json")))
    assert set(inv["tables"]) == set(dtab.WANTED)
    assert not [t["problem"] for t in inv["tables"].values() if t.get("problem")]
    assert inv["tables"]["transaction_search"]["parts"][0]["member"].endswith(".dat.gz")
    plan = dump_restore.plan(built["work"], built["pq"])
    assert plan["disk_ok"] and not plan["problems"]
    assert {r["table"] for r in plan["order"]} == set(dtab.WANTED)


def test_convert_keeps_text_exactly(built):
    con = duckdb.connect()
    pq = built["pq"]
    rl = con.execute(f"SELECT legal_business_name, address_line_1, alternate_names, business_types_codes, "
                     f"congressional_district, recipient_hash, update_date FROM '{pq}/recipient_lookup/*.parquet' "
                     "ORDER BY id").fetchall()
    assert rl[0][2] == '{"ACME WIDGETS, L.L.C.","ACME\tTAB"}' and dtab.pg_array(rl[0][2])[1] == "ACME\tTAB"
    assert rl[3][1] == "2 SIDE\\RD" and dtab.pg_array(rl[3][2]) == ['BETA "TECH"']
    assert rl[4][0] == "MÜLLER ENGINEERING" and rl[4][2] is None and rl[2][3] is None
    assert rl[0][5] == AAA and rl[0][4] == "11.0"
    assert rl[0][6].astimezone(dt.timezone.utc) == dt.datetime(2026, 11, 1, 10, tzinfo=dt.timezone.utc)
    sub = dict(con.execute(f"SELECT subaward_number, subaward_description FROM '{pq}/subaward_search/*.parquet'")
               .fetchall())
    assert sub["S-1"] == "first\tline\nnext" and sub["S-2"] == "second\\part"
    ts = con.execute(f"SELECT generated_pragmatic_obligation, face_value_loan_guarantee FROM "
                     f"'{pq}/transaction_search/*.parquet' WHERE transaction_unique_id = 'T5'").fetchone()
    assert ts == (Decimal("30.00"), Decimal("5000.00"))


def _rezip(src: str, dst: str, member_end: str, change) -> None:
    with zipfile.ZipFile(src) as zi, zipfile.ZipFile(dst, "w") as zo:
        for info in zi.infolist():
            data = zi.read(info)
            if info.filename.endswith(member_end):
                data = gzip.compress(change(gzip.decompress(data)))
            zo.writestr(info, data)


def _member_of(built, table: str) -> str:
    inv = json.load(open(os.path.join(built["work"], "inventory.json")))
    return inv["tables"][table]["parts"][0]["member"].rsplit("/", 1)[1]


@pytest.mark.parametrize("change, why", [
    (lambda b: b.replace(b"\\.\n", b""), "truncated"),           # no end-of-data line: a cut-off member
    (lambda b: b.replace(b"\tSUB TWO\t", b"\tSUB\tTWO\t"), "fields"),  # one field too many on a line
])
def test_convert_refuses_damaged_members(built, tmp_path, change, why):
    bad = str(tmp_path / "usaspending-db_20261206.zip")
    _rezip(ZIP, bad, _member_of(built, "subaward_search"), change)
    work, out = str(tmp_path / "w"), str(tmp_path / "o")
    assert dump_restore.main(["inventory", bad, work]) == 0
    assert dump_restore.main(["convert", bad, work, out, "--only", "subaward_search", "--threads", "1"]) == 1
    assert not any(n.endswith(".parquet") for _d, _s, fs in os.walk(out) for n in fs)


def test_build_counts_and_verify(built):
    con = duckdb.connect(built["db"], read_only=True)
    meta = build_dump.read_meta(con)
    con.close()
    assert meta["dump_date"] == "2026-12-06" and meta["schema"] == build_dump.SCHEMA
    assert meta["counts"]["ts"] == 5  # the 2005 action is before the index's window
    assert meta["counts"]["rl"] == 6 and meta["counts"]["sub"] == 4 and meta["counts"]["fb"] == 6
    assert build_dump.verify(built["db"], built["pq"]) == []


def test_verify_catches_missing_rows(built, tmp_path):
    bad = str(tmp_path / "bad.duckdb")
    shutil.copy(built["db"], bad)
    con = duckdb.connect(bad)
    con.execute("DELETE FROM sub WHERE subaward_number = 'S-3'")
    con.close()
    assert any(p.startswith("sub:") for p in build_dump.verify(bad, built["pq"]))


def test_delta_tables(built):
    con = duckdb.connect(built["delta"], read_only=True)
    keys = sorted(r[0] for r in con.execute("SELECT transaction_unique_id FROM dtx").fetchall())
    assert keys == ["A9", "T2", "T7", "T8"]
    new = con.execute("SELECT recipient_uei, name FROM rcp_new").fetchall()
    assert new == [("ZZZ888888888", "ZETA NEWCO")]
    biz = con.execute("SELECT business_categories, ambiguous FROM rcp_biz_new WHERE recipient_hash = ?",
                      [AAA]).fetchone()
    assert biz == ("{category_business,small_business,woman_owned_business}", False)
    # AAA (C): T1 100.00 (2026-03-01) + T2 60.50 (changed) + T7 10.00, in both windows
    row = con.execute("SELECT amt_t_total, amt_y_total, amt_t_c, types_t FROM rp_now WHERE recipient_hash = ? AND "
                      "recipient_level = 'C'", [AAA]).fetchone()
    assert row == (Decimal("170.50"), Decimal("170.50"), Decimal("170.50"), ["contract"])
    # PPP (P): its children's 12 months (CCC's 2025 action is older)
    assert con.execute("SELECT amt_t_total FROM rp_now WHERE recipient_hash = ? AND recipient_level = 'P'",
                       [PPP]).fetchone()[0] == Decimal("170.50")
    meta = json.loads(con.execute("SELECT v FROM dmeta").fetchone()[0])
    assert meta["today"] == TODAY.isoformat() and meta["cutoff"] == "2026-11-28"
    con.close()


# ---------------------------------------------------------------------------
# dumpdb answers
# ---------------------------------------------------------------------------

class P(Exception):
    pass


@pytest.fixture()
def dd(built, monkeypatch):
    import dumpdb
    dumpdb = importlib.reload(dumpdb)
    monkeypatch.setattr(dumpdb, "DB_PATH", built["db"])
    monkeypatch.setattr(dumpdb, "DELTA_PATH", built["delta"])
    monkeypatch.setattr(dumpdb, "REF_DIR", built["ref"])
    monkeypatch.setattr(dumpdb, "Pass", P)
    monkeypatch.setattr(dumpdb, "_today", lambda: TODAY)
    dumpdb.begin()
    return dumpdb


def reason(fn, *args) -> str:
    with pytest.raises(P) as e:
        fn(*args)
    return str(e.value)


A1, A2 = "CONT_AWD_A1_9700_-NONE-_-NONE-", "CONT_AWD_A2_9700_-NONE-_-NONE-"


def test_off_and_age_guards(dd, monkeypatch):
    monkeypatch.setattr(dd, "DB_PATH", "")
    assert not dd.enabled() and reason(dd.ready) == "dump_off"
    monkeypatch.setattr(dd, "DB_PATH", "/nonexistent/dump.duckdb")
    assert reason(dd.ready) == "dump_missing"


def test_old_dump_and_stale_delta_pass(built, dd, monkeypatch):
    monkeypatch.setattr(dd, "_today", lambda: dt.date(2027, 3, 1))
    assert reason(dd.recipient_profile, AAA + "-C", {}) == "dump_old"
    monkeypatch.setattr(dd, "_today", lambda: TODAY + dt.timedelta(days=2))  # the delta was made for TODAY
    assert reason(dd.recipient_profile, AAA + "-C", {}) == "dump_delta_stale"
    monkeypatch.setattr(dd, "_today", lambda: TODAY)
    monkeypatch.setattr(dd, "DELTA_PATH", "")
    assert reason(dd.recipient_profile, AAA + "-C", {}) == "dump_no_delta"


def test_search_recipients(dd):
    got = dd.search_recipients({"keyword": "beta", "award_type": "all"})
    assert got == {"page_metadata": {"page": 1, "total": 1, "limit": 50, "next": None, "previous": None,
                                     "hasNext": False, "hasPrevious": False},
                   "results": [{"id": f"{BBB}-R", "duns": "222222222", "uei": "BBB222222222", "name": "BETA TECH, INC.",
                                "recipient_level": "R", "amount": 2055.0}]}  # T4 2000, T5's subsidy cost 30, A9 25
    assert dd.used_data_date() == THROUGH


def test_search_recipients_passes(dd):
    assert reason(dd.search_recipients, {}) == "recipient_new_since_dump"  # ZETA NEWCO: live lists it, the dump not
    assert reason(dd.search_recipients, {"keyword": "zeta"}) == "recipient_new_since_dump"
    assert reason(dd.search_recipients, {"keyword": "acme"}) == "sort_ties"  # AAA-C and PPP-P both 170.50
    assert reason(dd.search_recipients, {"keyword": "acme", "sort": "name"}) == "sort_ties"  # PPP's P and R rows
    assert reason(dd.search_recipients, {"keyword": "beta", "award_type": "bogus"}) == "recipient_award_type"
    assert reason(dd.search_recipients, {"keyword": "beta", "limit": 1001}) == "limit_value"


def test_autocomplete_recipient(dd):
    names = lambda t: [(r["recipient_name"], r["uei"]) for r in dd.autocomplete_recipient({"search_text": t})["results"]]
    # ACME HOLDINGS INC has two index rows (P and R): most rows first, then by name
    assert names("acme") == [("ACME HOLDINGS INC", None), ("ACME SERVICES", None), ("ACME WIDGETS LLC", None)]
    assert names("acme w") == [("ACME WIDGETS LLC", None)]  # a phrase whose last word is partial
    assert names("widgets acme") == [("ACME WIDGETS LLC", None)]  # every word, any order
    assert names("AAA1") == [("ACME WIDGETS LLC", "AAA111111111")]  # inside a UEI
    got = dd.autocomplete_recipient({"search_text": "beta", "limit": 5})
    assert got["count"] == 1 and got["messages"][0].startswith("The response value of 'recipient_level'")
    assert reason(dd.autocomplete_recipient, {"search_text": "zeta"}) == "recipient_new_since_dump"
    assert reason(dd.autocomplete_recipient, {"search_text": "müller"}) == "search_text_form"
    assert reason(dd.autocomplete_recipient, {"search_text": "qqqq"}) == "ac_no_match"


def test_recipient_profile_child(dd):
    got = dd.recipient_profile(AAA + "-C", {})
    assert got["name"] == "ACME WIDGETS LLC" and got["alternate_names"] == ["ACME\tTAB", "ACME WIDGETS, L.L.C."]
    assert got["parents"] == [{"parent_duns": "999999999", "parent_name": "ACME HOLDINGS INC",
                               "parent_id": f"{PPP}-P", "parent_uei": "PPP111111111"}]
    assert got["parent_id"] == f"{PPP}-P"
    # SAM's latest record (2X, A2, QF and entity structure 2L) and the newest transaction (T7, after the dump)
    assert got["business_types"] == ["category_business", "corporate_entity_not_tax_exempt",
                                     "service_disabled_veteran_owned_business", "small_business",
                                     "veteran_owned_business", "woman_owned_business"]
    assert got["location"]["congressional_code"] == "11" and got["location"]["country_name"] == "UNITED STATES"
    # T1 100.00 + T2 60.50 (changed since the dump) + T7 10.00
    assert (got["total_transaction_amount"], got["total_transactions"]) == (170.5, 3)
    assert dd.recipient_profile(AAA + "-C", {"year": "all"})["total_transactions"] == 3  # T6 (2005) is before FY2008
    assert dd.recipient_profile(AAA + "-C", {"year": "2026"})["total_transaction_amount"] == 100.0


def test_recipient_profile_parent_and_location_cleanup(dd):
    got = dd.recipient_profile(PPP + "-P", {})
    assert got["parents"] == [{"parent_id": f"{PPP}-P", "parent_duns": "999999999", "parent_uei": "PPP111111111",
                               "parent_name": "ACME HOLDINGS INC"}]
    assert got["location"]["country_code"] == "USA" and got["location"]["congressional_code"] == "12"
    assert got["total_transaction_amount"] == 170.5
    r = dd.recipient_profile(PPP + "-R", {})
    assert r["parents"] == [] and r["total_transactions"] == 0


def test_recipient_profile_passes(dd):
    # BETA's newest action is an assistance row after the dump: its business categories are not computed here
    assert reason(dd.recipient_profile, BBB + "-R", {}) == "recipient_latest_transaction_unknown"
    assert reason(dd.recipient_profile, h("uei-NOPE00000000") + "-C", {}) == "recipient_not_found"
    assert reason(dd.recipient_profile, "not-an-id", {}) == "recipient_id"
    assert reason(dd.recipient_profile, AAA + "-C", {"year": "1999x"}) == "recipient_year"


def test_recipient_children(dd):
    got = dd.recipient_children("PPP111111111", {})
    assert got == [{"recipient_id": f"{AAA}-C", "name": "ACME WIDGETS LLC", "duns": "111111111", "uei": "AAA111111111",
                    "amount": 170.5, "state_province": "VA"},
                   {"recipient_id": f"{CCC}-C", "name": "ACME SERVICES", "duns": "333333333", "uei": "CCC333333333",
                    "amount": 0, "state_province": "TX"}]  # a child with no action this year, at 0
    every = dd.recipient_children("999999999", {"year": "all"})
    assert [(r["uei"], r["amount"]) for r in every] == [("AAA111111111", 170.5), ("CCC333333333", 1000.0)]
    assert reason(dd.recipient_children, "BAD", {}) == "recipient_children_id"


def test_subawards(dd, monkeypatch):
    got = dd.subawards_search({"award_id": A1, "sort": "amount", "order": "desc"}, None)
    assert [r["subaward_number"] for r in got["results"]] == ["S-2", "S-1", "S-3"]
    assert got["results"][1] == {"id": 6, "subaward_number": "S-1", "description": "first\tline\nnext",
                                 "action_date": "2026-04-01", "amount": 150.0, "recipient_name": "SUB ONE"}
    assert dd.used_data_date() == "2026-12-06"  # the dump's own date: nothing newer vouched for it
    asc = dd.subawards_search({"award_id": A1, "sort": "action_date", "order": "asc", "limit": 1}, None)
    assert asc["results"][0]["subaward_number"] == "S-3"  # NULLS FIRST ascending
    assert asc["page_metadata"] == {"page": 1, "next": 2, "previous": None, "hasNext": True, "hasPrevious": False}
    every = dd.subawards_search({"sort": "subaward_number", "order": "asc"}, None)
    assert [r["subaward_number"] for r in every["results"]] == ["G-1", "S-1", "S-2", "S-3"]
    assert dd.subaward_count(A1, None) == {"subawards": 3}
    assert dd.subaward_detail_fields(A1, None) == {"subaward_count": 3, "total_subaward_amount": 450.25}


def test_subawards_checked_against_the_files(dd, monkeypatch):
    same = [("S-1", Decimal("150.00"), dt.date(2026, 4, 1)), ("S-2", Decimal("200.25"), dt.date(2026, 5, 1)),
            ("S-3", Decimal("100.00"), None)]
    monkeypatch.setattr(dd, "_today", lambda: TODAY + dt.timedelta(days=20))
    monkeypatch.setattr(dd, "DELTA_PATH", "")
    assert dd.subaward_count(A1, lambda k: same) == {"subawards": 3}
    assert dd.used_data_date() is None  # the files copy's date stands
    assert reason(dd.subaward_count, A1, lambda k: same[:2]) == "dump_subawards_changed"

    def cannot(_k):
        raise P("subaward_window_stale")
    assert reason(dd.subaward_count, A1, cannot) == "dump_subawards_old"
    assert reason(dd.subaward_count, A1, None) == "dump_subawards_old"


def test_award_funding(dd):
    got = dd.funding({"award_id": A1, "sort": "reporting_fiscal_date", "order": "desc"}, None,
                     lambda n: n and n.lower().replace(" ", "-"))
    # FY2027 P02's window opens in 2027: its row is not shown yet
    assert [(r["reporting_fiscal_year"], r["reporting_fiscal_month"]) for r in got["results"]] == \
        [(2027, 1), (2026, 12), (2025, 12)]
    r = got["results"][1]
    assert r == {"transaction_obligated_amount": 120.0, "gross_outlay_amount": 80.0, "disaster_emergency_fund_code": "L",
                 "federal_account": "097-0100", "account_title": "Operation and Maintenance, Defense-Wide",
                 "funding_agency_name": "Department of Defense", "funding_agency_id": 10, "funding_toptier_agency_id": 20,
                 "awarding_agency_name": "Department of Defense", "awarding_agency_id": 10,
                 "awarding_toptier_agency_id": 20, "object_class": "25.2", "object_class_name": "Other services",
                 "program_activity_code": "0001", "program_activity_name": "OPERATIONS", "reporting_fiscal_year": 2026,
                 "reporting_fiscal_quarter": 4, "reporting_fiscal_month": 12, "is_quarterly_submission": False,
                 "awarding_agency_slug": "department-of-defense", "funding_agency_slug": "department-of-defense"}
    assert got["page_metadata"] == {"page": 1, "next": None, "previous": None, "hasNext": False, "hasPrevious": False}
    assert reason(dd.funding, {"award_id": A1, "sort": "federal_account"}, None, lambda n: None) == "sort_ties"
    # A2: a File C row with its PIID and no award link could still be linked to it
    assert reason(dd.funding, {"award_id": A2}, None, lambda n: None) == "filec_shared_id"
    changed = lambda _k, _r: {"awarding": "Department of Energy", "funding": "Department of Defense"}
    assert reason(dd.funding, {"award_id": A1}, changed, lambda n: None) == "filec_agency_changed"


def test_award_funding_snapshot_guards(built, dd, tmp_path, monkeypatch):
    ref = tmp_path / "ref"
    ref.mkdir()
    monkeypatch.setattr(dd, "REF_DIR", str(ref))
    assert reason(dd.funding, {"award_id": A1}, None, lambda n: None) == "filec_no_snapshot"
    snap = _snapshot()
    snap["publish_dates"]["2026"][0]["periods"][0]["submission_dates"]["publication_date"] = "2026-12-01 12:00:00+00"
    (ref / "filec_submissions.json").write_text(json.dumps(snap))  # republished after the dump
    assert reason(dd.funding, {"award_id": A1}, None, lambda n: None) == "filec_agency_stale"
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).isoformat(timespec="seconds")
    (ref / "filec_submissions.json").write_text(json.dumps(_snapshot(old)))
    assert reason(dd.funding, {"award_id": A1}, None, lambda n: None) == "filec_snapshot_old"


def test_award_detail_account_fields(dd):
    got = dd.account_details(A1, None)
    # outlays: final submissions only (FY2026 P12: 80 - 5; FY2025 P12: 10 + 1); obligations: every row
    assert got == {"total_account_outlay": 86.0, "total_account_obligation": 249.0,
                   "account_outlays_by_defc": [{"code": "L", "amount": 75.0}, {"code": "Q", "amount": 11.0}],
                   "account_obligations_by_defc": [{"code": "L", "amount": 219.0}, {"code": "Q", "amount": 30.0}],
                   "total_outlay": 86.0}


def test_health(dd):
    got = dd.health()
    assert got["ready"] and got["dump_date"] == "2026-12-06" and got["delta_ready"]


def test_threads_share_the_delta(dd):
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(4) as ex:
        got = list(ex.map(lambda _i: dd.recipient_children("PPP111111111", {})[0]["amount"], range(8)))
    assert got == [170.5] * 8


# ---------------------------------------------------------------------------
# The query service: the eight tools' paths ask the download first, then the handlers they had
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def srv(built, tmp_path_factory):
    import test_server
    tmp = tmp_path_factory.mktemp("copy-dump")
    env = {"USASPENDING_COPY_DIR": str(tmp), "USASPENDING_COPY_WARM": "0", "USASPENDING_COPY_THREADS": "1",
           "USASPENDING_COPY_MEMORY": "256MB", "USASPENDING_SUBAWARDS_DB": "", "USASPENDING_FILEC_DB": "",
           "USASPENDING_COPY_INEXACT": "", "USASPENDING_COPY_TEMP_DIR": str(tmp),
           "USASPENDING_DUMP_DB": built["db"], "USASPENDING_DUMP_DELTA_DB": built["delta"]}
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    import dumpdb
    import server
    importlib.reload(dumpdb)
    server = importlib.reload(server)
    test_server._build(tmp, server)
    shutil.copy(os.path.join(built["ref"], "filec_submissions.json"), tmp / "ref" / "filec_submissions.json")
    server.dd._today = lambda: TODAY
    server.SNAP.refresh()
    yield server
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    importlib.reload(dumpdb)
    importlib.reload(server)


def ask(srv, method, path, body=None, params=None):
    srv.SNAP.loaded_at = 0
    srv._CACHE.clear()
    return srv._answer_sync(method, path, params or {}, body or {})


def test_service_answers_from_the_download(srv):
    got = ask(srv, "POST", "/api/v2/recipient/", {"keyword": "beta"})
    assert got["answer"]["results"][0]["id"] == f"{BBB}-R" and got["data_date"] == THROUGH
    got = ask(srv, "GET", f"/api/v2/recipient/{AAA}-C/", params={"year": "latest"})
    assert got["answer"]["total_transaction_amount"] == 170.5
    got = ask(srv, "GET", "/api/v2/recipient/children/PPP111111111/")
    assert [r["uei"] for r in got["answer"]] == ["AAA111111111", "CCC333333333"]
    got = ask(srv, "POST", "/api/v2/autocomplete/recipient/", {"search_text": "acme w"})
    assert got["answer"]["results"][0]["recipient_name"] == "ACME WIDGETS LLC"
    got = ask(srv, "POST", "/api/v2/subawards/", {"award_id": A1, "sort": "amount", "order": "desc"})
    assert len(got["answer"]["results"]) == 3 and got["data_date"] == "2026-12-06"
    got = ask(srv, "GET", f"/api/v2/awards/count/subaward/{A1}/")
    assert got["answer"] == {"subawards": 3}
    got = ask(srv, "POST", "/api/v2/awards/funding/", {"award_id": A1, "sort": "reporting_fiscal_date"})
    assert len(got["answer"]["results"]) == 3


def test_service_passes_with_the_downloads_reason(srv):
    # the download cannot answer and the contracts copy's own handler passes too: the download's reason is kept
    assert ask(srv, "POST", "/api/v2/recipient/", {"keyword": "zeta"}) == {"pass": "recipient_new_since_dump"}
    assert ask(srv, "POST", "/api/v2/awards/funding/", {"award_id": A2}) == {"pass": "filec_shared_id"}


def test_service_health_reports_the_download(srv):
    import asyncio
    body = json.loads(asyncio.run(srv.health(None)).body)
    assert body["dump"]["ready"] and body["dump"]["dump_date"] == "2026-12-06"


def test_award_detail_prefers_the_download(monkeypatch):
    from types import SimpleNamespace
    calls = []
    fake = SimpleNamespace(
        dd=SimpleNamespace(enabled=lambda: True,
                           account_details=lambda a, info: calls.append("dump") or {"from": "dump"},
                           subaward_detail_fields=lambda a, rows: (_ for _ in ()).throw(P("dump_subawards_old"))),
        fc=SimpleNamespace(enabled=lambda: False, account_details=lambda *a: {"from": "files"}),
        sa=SimpleNamespace(enabled=lambda: True, detail_fields=lambda *a: {"from": "files"}),
        _filec_award=None, _toptier_by_code=dict, _sub_award=None, _sub_files_rows=None)
    monkeypatch.setattr(ad, "srv", fake)
    monkeypatch.setattr(ad, "Pass", P)
    assert ad._account_fields("CONT_AWD_X") == {"from": "dump"}
    assert ad._subaward_fields("CONT_AWD_X") == {"from": "files"}  # the download passed: the subaward copy answers
    fake.sa.enabled = lambda: False
    with pytest.raises(P):
        ad._subaward_fields("CONT_AWD_X")
    fake.dd.enabled = lambda: False
    fake.fc.enabled = lambda: True
    assert ad._account_fields("CONT_AWD_X") == {"from": "files"}
