"""Keyword transaction searches on the hot file (server._tx_kw_fast): the walk down the sort order, the short award
lists and the full award lists return the same rows, on a copy with many ties, NULL amounts, name, code and
description matches, and descriptions the pattern matches that the index's query alone does not."""
from __future__ import annotations

import datetime as dt
import importlib
import os
import random
import sys

import pytest

import test_server as ts

KEYWORDS = (["sonar arrays"], ["sonar"], ["body armor"], ["medical supplies"], ["sonar research"],
            ["sonar", "body armor"], ["acme"], ["zzzunmatched"])
SORTS = (("Transaction Amount", "desc"), ("Transaction Amount", "asc"), ("Action Date", "desc"), ("Action Date", "asc"))
DESCRIPTIONS = ("SONAR ARRAY REPAIR", "SONAR-ARRAYS SPARES", "BODY ARMOR VESTS", "ARRAY OF SONAR", "GENERAL SUPPORT",
                "SONAR ARRAYING", "MEDICAL SUPPLY KITS", "MEDICAL SUPPLIES", "MEDICAL SUPPLIESX", "BODIES ARMOR",
                "ÉBODY ARMOR", None, "fixture")


def _many_rows():
    rnd = random.Random(7)
    today = dt.date.today()
    rows = []
    for a in range(60):
        key = f"CONT_AWD_K{a:03d}_4732_-NONE-_-NONE-"
        recipient = rnd.choice(["ACME CORP", "SONAR SYSTEMS INC", "BETA LLC", "GAMMA INC", "BODY ARMOR WORKS"])
        naics = rnd.choice([("541512", "Computer Systems Design Services"), ("334511", "Sonar Array Manufacturing"),
                            ("339113", "Surgical Appliance and Supplies Manufacturing")])
        sub = rnd.choice(["Federal Acquisition Service", "Office of Sonar Research", "Public Buildings Service"])
        for t in range(rnd.randint(1, 9)):
            rows.append(ts._tx(
                key, f"T-K{a:03d}-{t}", str(today - dt.timedelta(days=rnd.choice([3, 5, 5, 9, 20, 20, 40]))),
                rnd.choice([100, 250, 250, 500, 1000, 1000, 75.5, -20, None]), mod=str(t), award_id_piid=f"K{a:03d}",
                award_or_idv_flag="AWARD", award_type_code=rnd.choice(["A", "B", "C", "D"]), award_type="PURCHASE",
                recipient_name=recipient, recipient_uei=f"UEIK{a:08d}", naics_code=naics[0],
                naics_description=naics[1], product_or_service_code="R499",
                product_or_service_code_description="SUPPORT- PROFESSIONAL: OTHER", awarding_sub_agency_name=sub,
                transaction_description=rnd.choice(DESCRIPTIONS)))
    # A vendor renamed between two actions of one award (75F40123F80012: PLANET LABS INC., then PLANET LABS PBC).
    for t, (name, days) in enumerate((("ORBIT PHOTO INC.", 15), ("ORBIT PHOTO PBC", 4))):
        rows.append(ts._tx("CONT_AWD_KREN_4732_-NONE-_-NONE-", f"T-KREN-{t}", str(today - dt.timedelta(days=days)),
                           700 - t, mod=str(t), award_id_piid="KREN", award_or_idv_flag="AWARD", award_type_code="C",
                           award_type="DELIVERY ORDER", recipient_name=name, recipient_uei="UEIKREN00001",
                           naics_code="541370", naics_description="Mapping Services", product_or_service_code="R499",
                           product_or_service_code_description="SUPPORT- PROFESSIONAL: OTHER",
                           awarding_sub_agency_name="Public Buildings Service",
                           transaction_description="ORBITAL PICTURES"))
    return rows


@pytest.fixture(scope="module")
def kwhot(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("kwcopy")
    os.environ["USASPENDING_COPY_DIR"] = str(tmp)
    os.environ["USASPENDING_COPY_WARM"] = "0"
    os.environ["USASPENDING_COPY_THREADS"] = "1"
    os.environ["USASPENDING_COPY_MEMORY"] = "256MB"
    import server
    server = importlib.reload(server)
    ts._build(tmp, server, _many_rows())
    import build_hot
    argv = sys.argv
    sys.argv = ["build_hot.py", "--src", str(tmp), "--out", str(tmp / "hot"), "--base", "base-test", "--threads", "1",
                "--memory", "256MB"]
    try:
        assert build_hot.main() == 0
    finally:
        sys.argv = argv
    server.HOT_DIR = str(tmp / "hot")
    server.SNAP.refresh()
    server._hot_reset()
    return server


def _bodies():
    period = [{"start_date": str(dt.date.today() - dt.timedelta(days=30)), "end_date": str(dt.date.today())}]
    for words in KEYWORDS:
        for sort, order in SORTS:
            for limit, page in ((10, 1), (3, 1), (3, 2), (1, 4), (100, 1)):
                for filters in ({}, {"time_period": period}):
                    yield {"filters": {"award_type_codes": ["A", "B", "C", "D"], "keywords": words, **filters},
                           "fields": ["Award ID", "Transaction Amount", "Action Date", "Mod"], "sort": sort,
                           "order": order, "limit": limit, "page": page}


def _rows_of(srv, monkeypatch, body):
    """The rows the search read (the page with the row before and after it), or its pass."""
    seen = []
    real = srv._tx_page_rows
    monkeypatch.setattr(srv, "_tx_page_rows", lambda rows, *a: seen.append(rows) or real(rows, *a))
    srv._CACHE.clear()
    got = ts.ask(srv, "POST", "/api/v2/search/spending_by_transaction/", body)
    return seen[-1] if seen else got


MODES = {
    "walk": {"_tx_kw_lists": lambda *a: None, "TX_WALK_ROWS": 10_000},
    "walk-small": {"_tx_kw_lists": lambda *a: None, "TX_WALK_ROWS": 10_000, "TX_WALK_STEPS": (1, 2),
                   "TX_WALK_FIRST": 1, "TX_WALK_CHUNK": 2},
    "walk-display": {"_tx_kw_lists": lambda *a: None, "TX_WALK_ROWS": 10_000, "_kw_text": lambda db: False,
                     "TX_WALK_STEPS": (3, 5), "TX_WALK_CHUNK": 4},
    "lists": {"TX_FTS_FIRST_SECONDS": 60.0},
    "lists-small": {"TX_FTS_FIRST_SECONDS": 60.0, "TX_WALK_CHUNK": 1},
    "default": {},
}


@pytest.mark.parametrize("path", ["fast", "sets", "tx_by_award"])
def test_each_action_keeps_its_own_vendor_name(kwhot, monkeypatch, path):
    if path == "sets":
        monkeypatch.setattr(kwhot, "_tx_kw_fast", lambda *a: None)
    if path == "tx_by_award":  # a hot file built before tx_kw
        monkeypatch.setattr(kwhot, "_tx_keyword_rows_kw", lambda *a: None)
    kwhot._CACHE.clear()
    got = ts.ask(kwhot, "POST", "/api/v2/search/spending_by_transaction/", {
        **ts.TX_BODY, "filters": {"award_type_codes": ["A", "B", "C", "D"], "keywords": ["orbital pictures"]},
        "fields": ["Award ID", "Recipient Name", "Mod"]})["answer"]["results"]
    assert [(r["Mod"], r["Recipient Name"]) for r in got] == [("0", "ORBIT PHOTO INC."), ("1", "ORBIT PHOTO PBC")]


@pytest.mark.parametrize("mode", sorted(MODES))
def test_fast_ways_same_rows_as_full_lists(kwhot, monkeypatch, mode):
    bodies = list(_bodies())
    with monkeypatch.context() as m:
        m.setattr(kwhot, "_tx_kw_fast", lambda *a: None)
        want = [_rows_of(kwhot, m, b) for b in bodies]
    assert sum(isinstance(w, list) and len(w) > 3 for w in want) > 100
    fast = []
    real = kwhot._tx_kw_fast
    monkeypatch.setattr(kwhot, "_tx_kw_fast", lambda *a: fast.append((a[2], real(*a))) or fast[-1][1])
    for k, v in MODES[mode].items():
        monkeypatch.setattr(kwhot, k, v)
    kwhot._AWARD_TEXT.clear()
    got = [_rows_of(kwhot, monkeypatch, b) for b in bodies]
    for b, g, w in zip(bodies, got, want):
        assert g == w, (mode, b)
    # The lists settle every search here; the walk leaves one to the full lists only for a description it cannot
    # settle alone ("MEDICAL SUPPLIESX", "ÉBODY ARMOR").
    unsettled = {tuple(words) for words, f in fast if f is None}
    assert len(fast) == len(bodies)
    assert not unsettled if mode.startswith("lists") else unsettled <= {
        ("medical supplies",), ("body armor",), ("sonar", "body armor")}, unsettled
    assert any(f is not None for words, f in fast if words == ["sonar arrays"])


def test_hot_verify_checks_tx_kw_text(kwhot, tmp_path):
    """build_hot --verify accepts a file without tx_kw_text (older builds) and refuses one not lined up with tx_kw."""
    import shutil

    import build_hot
    import duckdb
    src = os.path.join(os.environ["USASPENDING_COPY_DIR"], "base-test", "copy.duckdb")
    hot = os.path.join(kwhot.HOT_DIR, "base-test", "hot.duckdb")
    good, report = build_hot.verify(src, hot, "base-test", None, 0)
    assert good, report["problems"]
    for change, ok in (("DROP TABLE tx_kw_text", True),
                       ("UPDATE tx_kw_text SET award_rowid = award_rowid + 1 WHERE rowid = 3", False),
                       ("DELETE FROM tx_kw_text WHERE rowid = 5", False)):
        copy = str(tmp_path / "hot.duckdb")
        shutil.copy(hot, copy)
        con = duckdb.connect(copy)
        con.execute(change)
        con.close()
        good, report = build_hot.verify(src, copy, "base-test", None, 0)
        assert good is ok, (change, report["problems"])
        assert ok or any("tx_kw_text" in p for p in report["problems"])


def test_fts_list_cap_and_deadline(kwhot):
    import time
    kwhot._connections()
    fts = kwhot._TLS.fts
    every = kwhot._fts_list(fts, "sonar*", 10**6, time.monotonic() + 60)
    assert every and len(every) == len(set(every))
    assert kwhot._fts_list(fts, "sonar*", len(every), time.monotonic() + 60) == every
    with pytest.raises(kwhot._TooMany):
        kwhot._fts_list(fts, "sonar*", len(every) - 1, time.monotonic() + 60)
    # A listing still running at the deadline stops (a small one may finish first: its answer is whole).
    import sqlite3
    big = sqlite3.connect(":memory:")
    big.execute("CREATE VIRTUAL TABLE award_text USING fts5(tx_descriptions)")
    big.executemany("INSERT INTO award_text VALUES (?)", [(f"sonar part {i}",) for i in range(20000)])
    assert kwhot._fts_list(big, "sonar*", 10**6, time.monotonic() - 1) is None
    assert len(kwhot._fts_list(big, "sonar*", 10**6, time.monotonic() + 60)) == 20000  # the handler is cleared
