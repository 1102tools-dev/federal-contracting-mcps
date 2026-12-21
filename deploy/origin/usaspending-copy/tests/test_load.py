"""load.py end to end on tiny files: build a base from a full file, then apply changes and FPDS deletions.

    pip install duckdb pytest && python -m pytest deploy/origin/usaspending-copy/tests/test_load.py
"""
from __future__ import annotations

import csv
import io
import json
import os
import sqlite3
import subprocess
import sys
import zipfile

import duckdb

HERE = os.path.dirname(os.path.abspath(__file__))
LOAD = os.path.join(os.path.dirname(HERE), "load.py")
COLS = ["contract_transaction_unique_key", "contract_award_unique_key", "award_id_piid", "parent_award_id_piid",
        "modification_number", "action_date", "action_date_fiscal_year", "last_modified_date",
        "federal_action_obligation", "total_dollars_obligated", "base_and_exercised_options_value",
        "base_and_all_options_value", "period_of_performance_start_date", "transaction_description",
        "prime_award_base_transaction_description", "recipient_name", "recipient_uei", "recipient_duns",
        "recipient_parent_uei", "recipient_parent_duns", "naics_description", "product_or_service_code",
        "product_or_service_code_description"]


def row(tx, award, mod, date, amount, modified="2026-11-01 00:00:00", desc="WORK"):
    return {"contract_transaction_unique_key": tx, "contract_award_unique_key": award, "award_id_piid": award[9:13],
            "modification_number": mod, "action_date": date, "action_date_fiscal_year": "2026",
            "last_modified_date": modified, "federal_action_obligation": str(amount),
            "total_dollars_obligated": "999999", "base_and_exercised_options_value": str(amount),
            "base_and_all_options_value": str(2 * amount), "period_of_performance_start_date": date,
            "transaction_description": desc, "prime_award_base_transaction_description": desc,
            "recipient_name": "ACME CORP", "recipient_uei": "UEIACME00001"}


def write_zip(path, rows, extra_cols=()):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=[*extra_cols, *COLS], lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow(r)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(os.path.basename(path).replace(".zip", ".csv"), buf.getvalue())


def load(*args):
    r = subprocess.run([sys.executable, LOAD, *args], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


def test_base_records_the_day_each_source_file_is_complete_through(tmp_path):
    # Fourth-round sweep 2026-12-21: full files named 2026-12-15 to 12-18 held changes only through 2026-12-03, and
    # the first nightly run, reading the names, fetched changes from 2026-12-10. base.json now records each file's
    # newest last_modified_date for sync.covered_through.
    raw = tmp_path / "raw"
    raw.mkdir()
    write_zip(raw / "FY2026_All_Contracts_Full_20261215.zip", [
        row("T-A-0", "CONT_AWD_AAAA_9700_-NONE-_-NONE-", "0", "2026-01-10", 100, modified="2026-12-03 10:51:18"),
        row("T-B-0", "CONT_AWD_BBBB_9700_-NONE-_-NONE-", "0", "2026-02-10", 70, modified="2026-11-20 00:00:00")])
    load("base", "--raw", str(raw), "--out", str(tmp_path / "base-1"), "--threads", "1", "--memory", "512MB")
    info = json.loads((tmp_path / "base-1" / "base.json").read_text())
    assert info["source_data_through"] == {"FY2026_All_Contracts_Full_20261215.zip": "2026-12-03"}
    staged = tmp_path / "staged"
    load("stage", "--zip", str(raw / "FY2026_All_Contracts_Full_20261215.zip"), "--out", str(staged),
         "--threads", "1", "--memory", "512MB")
    load("base-staged", "--staged", str(staged), "--out", str(tmp_path / "base-2"), "--threads", "1",
         "--memory", "512MB")
    info = json.loads((tmp_path / "base-2" / "base.json").read_text())
    assert info["source_data_through"] == {"FY2026_All_Contracts_Full_20261215.duckdb": "2026-12-03"}


def test_apply_deletes_transactions_and_rebuilds_awards(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    write_zip(raw / "FY2026_All_Contracts_Full_20261101.zip", [
        row("T-A-0", "CONT_AWD_AAAA_9700_-NONE-_-NONE-", "0", "2026-01-10", 100),
        row("T-A-1", "CONT_AWD_AAAA_9700_-NONE-_-NONE-", "P00001", "2026-03-10", 50, desc="SONAR REPAIRS"),
        row("T-B-0", "CONT_AWD_BBBB_9700_-NONE-_-NONE-", "0", "2026-02-10", 70),
        row("T-C-0", "CONT_AWD_CCCC_9700_-NONE-_-NONE-", "0", "2026-02-11", 30),
    ])
    load("base", "--raw", str(raw), "--out", str(tmp_path / "base-1"), "--threads", "1", "--memory", "512MB")
    # A nightly change file (no delete flag) and a delete list made from the monthly Delta file.
    changes = tmp_path / "changes.zip"
    write_zip(changes, [row("T-C-0", "CONT_AWD_CCCC_9700_-NONE-_-NONE-", "0", "2026-02-11", 35,
                            modified="2026-12-02 00:00:00")])
    deletes = tmp_path / "deletes-20261216.csv"
    deletes.write_text("contract_transaction_unique_key,deleted_on\n"
                       "T-A-1,2026-12-16\n"      # deleted: A's total falls to 100, its 'sonar' text goes
                       "T-B-0,2026-12-16\n"      # B's only transaction: the award goes
                       "T-C-0,2026-12-16\n"      # replaced by this run's change file: kept
                       "T-NOT-IN-BASE,2026-12-16\n")
    out = load("apply", "--base", str(tmp_path / "base-1"), "--out", str(tmp_path / "base-2"),
               "--zip", str(changes), "--deletes", str(deletes), "--threads", "1", "--memory", "512MB")
    assert "4 deletions listed, 2 present in the base and deleted" in out
    con = duckdb.connect(str(tmp_path / "base-2" / "copy.duckdb"), read_only=True)
    assert sorted(r[0] for r in con.execute("SELECT contract_transaction_unique_key FROM tx").fetchall()) == [
        "T-A-0", "T-C-0"]
    awards = dict(con.execute("SELECT contract_award_unique_key, award_sum_obligation FROM awards").fetchall())
    assert {k[9:13]: float(v) for k, v in awards.items()} == {"AAAA": 100.0, "CCCC": 35.0}
    rowids = [r[0] for r in con.execute("SELECT award_rowid FROM awards").fetchall()]
    # apply takes the indexes off (they do not fit in memory to change or rebuild); the hot file serves lookups.
    assert con.execute("SELECT count(*) FROM duckdb_indexes()").fetchone()[0] == 0
    con.close()
    fts = sqlite3.connect(str(tmp_path / "base-2" / "fts.sqlite"))
    assert fts.execute("SELECT count(*) FROM award_text").fetchone()[0] == 2
    assert fts.execute("SELECT rowid FROM award_text WHERE award_text MATCH 'sonar'").fetchall() == []
    assert sorted(r[0] for r in fts.execute("SELECT rowid FROM award_text").fetchall()) == sorted(rowids)
    info = json.load(open(tmp_path / "base-2" / "base.json"))
    assert info["changes"][-1]["deleted"] == 2 and info["changes"][-1]["delete_lists"] == ["deletes-20261216.csv"]
    # The live base is never touched.
    con = duckdb.connect(str(tmp_path / "base-1" / "copy.duckdb"), read_only=True)
    assert con.execute("SELECT count(*) FROM tx").fetchone()[0] == 4


def test_deleted_then_reported_again_is_kept(tmp_path):
    raw = tmp_path / "raw"
    raw.mkdir()
    write_zip(raw / "FY2026_All_Contracts_Full_20261101.zip", [
        row("T-A-0", "CONT_AWD_AAAA_9700_-NONE-_-NONE-", "0", "2026-01-10", 100),
        row("T-A-1", "CONT_AWD_AAAA_9700_-NONE-_-NONE-", "P00001", "2026-03-10", 50,
            modified="2026-12-17 08:00:00")])  # modified after the Delta file's date
    load("base", "--raw", str(raw), "--out", str(tmp_path / "base-1"), "--threads", "1", "--memory", "512MB")
    changes = tmp_path / "changes.zip"
    write_zip(changes, [row("T-A-0", "CONT_AWD_AAAA_9700_-NONE-_-NONE-", "0", "2026-01-10", 100)])
    deletes = tmp_path / "deletes-20261216.csv"
    deletes.write_text("contract_transaction_unique_key,deleted_on\nT-A-1,2026-12-16\n")
    load("apply", "--base", str(tmp_path / "base-1"), "--out", str(tmp_path / "base-2"),
         "--zip", str(changes), "--deletes", str(deletes), "--threads", "1", "--memory", "512MB")
    con = duckdb.connect(str(tmp_path / "base-2" / "copy.duckdb"), read_only=True)
    assert con.execute("SELECT count(*) FROM tx").fetchone()[0] == 2


def test_apply_with_delete_flag_column_still_deletes(tmp_path):
    """The monthly Delta file itself (correction_delete_ind 'D') applied as a change file."""
    raw = tmp_path / "raw"
    raw.mkdir()
    write_zip(raw / "FY2026_All_Contracts_Full_20261101.zip", [
        row("T-A-0", "CONT_AWD_AAAA_9700_-NONE-_-NONE-", "0", "2026-01-10", 100),
        row("T-A-1", "CONT_AWD_AAAA_9700_-NONE-_-NONE-", "P00001", "2026-03-10", 50)])
    load("base", "--raw", str(raw), "--out", str(tmp_path / "base-1"), "--threads", "1", "--memory", "512MB")
    delta = tmp_path / "FY(All)_All_Contracts_Delta_20261216.zip"
    write_zip(delta, [{**row("T-A-1", "CONT_AWD_AAAA_9700_-NONE-_-NONE-", "P00001", "2026-03-10", 50,
                             modified="2026-12-10 00:00:00"), "correction_delete_ind": "D", "agency_id": "9700"}],
              extra_cols=("correction_delete_ind", "agency_id"))
    load("apply", "--base", str(tmp_path / "base-1"), "--out", str(tmp_path / "base-2"), "--zip", str(delta),
         "--threads", "1", "--memory", "512MB")
    con = duckdb.connect(str(tmp_path / "base-2" / "copy.duckdb"), read_only=True)
    assert con.execute("SELECT count(*), sum(federal_action_obligation) FROM tx").fetchone() == (1, 100)
