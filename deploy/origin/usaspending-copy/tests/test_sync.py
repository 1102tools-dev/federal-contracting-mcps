"""sync.py's derived-file stage: a new base goes live only once fts-slim.sqlite and hot.duckdb are built and
checked; any failure keeps the old base live. Builders run for real (LocalRunner) on the tiny fixture copy."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys

import duckdb
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import sync  # noqa: E402


@pytest.fixture(scope="module")
def fixture_copy(tmp_path_factory):
    import server
    import test_server
    root = tmp_path_factory.mktemp("synccopy")
    data = root / "data"
    data.mkdir()
    test_server._build(data, server)
    con = duckdb.connect(str(data / "base-test" / "copy.duckdb"), read_only=True)
    tx, awards = con.execute("SELECT (SELECT count(*) FROM tx), (SELECT count(*) FROM awards)").fetchone()
    con.close()
    (data / "base-test" / "base.json").write_text(json.dumps({"transactions": tx, "awards": awards,
                                                              "last_modified": "2026-01-01"}))
    return data


@pytest.fixture
def copy(fixture_copy, tmp_path):
    """A fresh copy per test: data/ (live base-test, plus base-new waiting) and an empty fast disk hot/."""
    data = tmp_path / "data"
    shutil.copytree(fixture_copy, data)
    shutil.copytree(data / "base-test", data / "base-new")
    hot = tmp_path / "hot"
    hot.mkdir()
    return data, hot


def manifest(data):
    return json.loads((data / "manifest.json").read_text())


def run(data, hot, *extra, runner=None):
    return sync.main(["--data", str(data), "--hot", str(hot), "--local", "--min-free-gb", "0", *extra], runner=runner)


def test_promote_builds_checks_then_swaps(copy, monkeypatch):
    data, hot = copy
    (hot / "base-gone").mkdir()  # derived files of a base that is neither live nor new: deleted
    (hot / "base-gone" / "hot.duckdb").write_bytes(b"x")
    before = manifest(data)
    assert run(data, hot, "--promote", "base-new", "--data-date", before["data_date"]) == 0
    m = manifest(data)
    assert m["base"] == "base-new" and m["data_date"] == before["data_date"]
    assert m["coverage_start"] == before["coverage_start"]  # the rest of the manifest is kept
    assert (hot / "base-new" / "fts-slim.sqlite").is_file() and (hot / "base-new" / "hot.duckdb").is_file()
    assert sorted(os.listdir(hot / "base-new")) == ["fts-slim.sqlite", "hot.duckdb"]  # no temp leftovers
    assert not (hot / "base-gone").exists()

    # The query service accepts both files for the new base.
    import server
    monkeypatch.setattr(server, "DATA_DIR", str(data))
    monkeypatch.setattr(server, "HOT_DIR", str(hot))
    assert server._fts_path("base-new") == (str(hot / "base-new" / "fts-slim.sqlite"), "slim")
    con = duckdb.connect(str(hot / "base-new" / "hot.duckdb"), read_only=True)
    assert con.execute("SELECT base FROM meta").fetchone()[0] == "base-new"
    con.close()

    # Slim answers the same rowids as the full index.
    full = sqlite3.connect(str(data / "base-new" / "fts.sqlite"))
    slim = sqlite3.connect(str(hot / "base-new" / "fts-slim.sqlite"))
    for name, in full.execute("SELECT recipient_name FROM award_text").fetchall():
        q = '"' + name.split()[0] + '"*'
        sel = "SELECT rowid FROM award_text WHERE award_text MATCH ?"
        assert full.execute(sel, (q,)).fetchall() == slim.execute(sel, (q,)).fetchall()

    # Check mode on the now-live base: both valid, nothing to rebuild, nothing changed.
    assert run(data, hot, "--check") == 0
    # A second promote of the same base rebuilds nothing.
    calls = []

    class Counting(sync.LocalRunner):
        def __call__(self, script, args, memory, base, capture=False):
            calls.append((script, "--verify" in args or "--verify-only" in args))
            return super().__call__(script, args, memory, base, capture)

    assert run(data, hot, "--promote", "base-new", "--data-date", before["data_date"],
               runner=Counting(str(data), str(hot))) == 0
    assert calls and all(v for _, v in calls)


@pytest.mark.parametrize("fail", ["build_slim_fts.py", "build_hot.py"])
def test_failed_build_keeps_old_base_live(copy, capsys, fail):
    data, hot = copy
    live_hot = hot / "base-test"
    live_hot.mkdir()
    (live_hot / "hot.duckdb").write_bytes(b"live file")  # the live base's derived files are never touched
    before = manifest(data)

    class Failing(sync.LocalRunner):
        def __call__(self, script, args, memory, base, capture=False):
            verifying = "--verify" in args or "--verify-only" in args
            if script == fail and not verifying:
                os.makedirs(os.path.join(str(hot), base), exist_ok=True)
                open(os.path.join(str(hot), base, "hot.duckdb.tmp"), "w").write("partial")
                return type("R", (), {"returncode": 1, "stdout": ""})()
            return super().__call__(script, args, memory, base, capture)

    assert run(data, hot, "--promote", "base-new", runner=Failing(str(data), str(hot))) == 2
    assert manifest(data) == before
    assert (live_hot / "hot.duckdb").read_bytes() == b"live file"
    assert not any(f.endswith(".tmp") or f == ".tmp" for f in os.listdir(hot / "base-new"))
    err = capsys.readouterr().err
    assert "ALERT" in err and "base-new NOT made live" in err


def test_failed_check_keeps_old_base_live(copy, monkeypatch, capsys):
    data, hot = copy
    before = manifest(data)
    real = sync.verify_derived

    def bad(runner, hot_, kind, base, data_date):
        st = real(runner, hot_, kind, base, data_date)
        if kind == sync.SLIM and st["present"]:
            return {**st, "valid": False, "report": {"problems": ["sample query differs"]}}
        return st

    monkeypatch.setattr(sync, "verify_derived", bad)
    assert run(data, hot, "--promote", "base-new") == 2
    assert manifest(data) == before
    assert "failed its check" in capsys.readouterr().err


def test_short_disk_keeps_old_base_live(copy, monkeypatch, capsys):
    data, hot = copy
    before = manifest(data)
    monkeypatch.setattr(sync, "free_bytes", lambda path: 10 * 10**9)
    assert sync.main(["--data", str(data), "--hot", str(hot), "--local", "--min-free-gb", "40",
                      "--promote", "base-new"]) == 2
    assert manifest(data) == before
    assert "fast disk has 10 GB free" in capsys.readouterr().err
    assert not (hot / "base-new" / "hot.duckdb").exists()


def test_stale_slim_is_rebuilt(copy):
    data, hot = copy
    assert run(data, hot, "--promote", "base-test") == 0  # live base: builds both
    slim = hot / "base-test" / "fts-slim.sqlite"
    db = sqlite3.connect(str(slim))
    db.execute("UPDATE slim_meta SET src_rows = src_rows + 1")
    db.commit()
    db.close()
    assert run(data, hot, "--check") == 1  # seen as invalid
    assert run(data, hot, "--promote", "base-test") == 0
    db = sqlite3.connect(str(slim))
    n = db.execute("SELECT src_rows FROM slim_meta").fetchone()[0]
    db.close()
    assert n == json.loads((data / "base-test" / "base.json").read_text())["awards"]
    assert run(data, hot, "--check") == 0


def test_hot_verify_rejects_other_base_and_date(copy):
    data, hot = copy
    assert run(data, hot, "--promote", "base-test") == 0
    shutil.copytree(hot / "base-test", hot / "base-new")  # files built for another base
    local = sync.LocalRunner(str(data), str(hot))
    st = sync.verify_derived(local, str(hot), sync.HOT, "base-new", manifest(data)["data_date"])
    assert st["present"] and not st["valid"] and any("meta.base" in p for p in st["report"]["problems"])
    st = sync.verify_derived(local, str(hot), sync.SLIM, "base-new", manifest(data)["data_date"])
    assert st["present"] and not st["valid"]
    st = sync.verify_derived(local, str(hot), sync.HOT, "base-test", "2001-01-01")  # 12-month window for another date
    assert not st["valid"] and any("recipient_12m_end" in p for p in st["report"]["problems"])


def test_hot_verify_needs_tx_kw(copy):
    """A hot file built before tx_kw (or with a broken one) is rebuilt: the keyword transaction search needs it."""
    import duckdb
    data, hot = copy
    assert run(data, hot, "--promote", "base-test") == 0
    local = sync.LocalRunner(str(data), str(hot))
    date = manifest(data)["data_date"]
    assert sync.verify_derived(local, str(hot), sync.HOT, "base-test", date)["valid"]
    con = duckdb.connect(str(hot / "base-test" / "hot.duckdb"))
    con.execute("UPDATE tx_kw SET award_rowid = NULL WHERE rowid = 0")
    con.close()
    st = sync.verify_derived(local, str(hot), sync.HOT, "base-test", date)
    assert not st["valid"] and any("without an award_rowid" in p for p in st["report"]["problems"])
    con = duckdb.connect(str(hot / "base-test" / "hot.duckdb"))
    con.execute("DROP TABLE tx_kw")
    con.close()
    st = sync.verify_derived(local, str(hot), sync.HOT, "base-test", date)
    assert not st["valid"] and any("tx_kw" in p for p in st["report"]["problems"])
    assert run(data, hot, "--check") == 1


def test_clean_hot_never_deletes_live(copy):
    data, hot = copy
    for b in ("base-test", "base-new", "base-old"):
        (hot / b).mkdir()
    (hot / "notabase").mkdir()
    assert sync.clean_hot(str(data), str(hot), {"base-new"}, dry_run=True) == ["base-old"]
    assert sync.clean_hot(str(data), str(hot), set()) == ["base-new", "base-old"]
    assert sorted(os.listdir(hot)) == ["base-test", "notabase"]


def test_lock_blocks_a_second_run(copy):
    import fcntl
    data, hot = copy
    with open(data / ".sync.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert run(data, hot, "--promote", "base-new") == 3
    assert manifest(data)["base"] == "base-test"


# --- change windows: catch up from the last good run, DoD's late releases, gap limit -------------------------

D = sync.dt.date
REAL_FETCH = sync.fetch_export


def test_covered_through_prefers_manifest_then_source_files(tmp_path):
    (tmp_path / "base-a").mkdir()
    (tmp_path / "base-a" / "base.json").write_text(json.dumps({"source_files": [
        "All_PrimeTransactions_2026-12-18_H15M47S44341011.duckdb", "FY2007_All_Contracts_Full_20261215.duckdb",
        "FY2023_All_Contracts_Full_20261218.duckdb"]}))
    m = {"base": "base-a", "data_date": "2026-12-18"}
    # Fourth-round sweep 2026-12-21: a full file's name is the day it was written; the 2026-12-15..18 files held
    # changes only through 2026-12-03, so reading the names (12-15, less the margin: changes from 12-10) lost every
    # FY2007-FY2023 change of 12-04..12-09. Without a recorded day, a full file counts FULL_FILE_LAG_DAYS earlier.
    assert sync.covered_through(str(tmp_path), m) == D(2026, 11, 24)  # the oldest full file, 21 days back
    assert sync.covered_through(str(tmp_path), {**m, "changes_through": "2026-12-20"}) == D(2026, 12, 20)
    # load.py records the day each file's data is complete through (its newest last_modified_date): that wins.
    (tmp_path / "base-a" / "base.json").write_text(json.dumps({
        "source_files": ["All_PrimeTransactions_2026-12-18_H15M47S44341011.duckdb",
                         "FY2007_All_Contracts_Full_20261215.duckdb", "FY2023_All_Contracts_Full_20261218.duckdb"],
        "source_data_through": {"FY2007_All_Contracts_Full_20261215.duckdb": "2026-12-03",
                                "FY2023_All_Contracts_Full_20261218.duckdb": "2026-12-09",
                                "All_PrimeTransactions_2026-12-18_H15M47S44341011.duckdb": "2026-12-17"}}))
    assert sync.covered_through(str(tmp_path), m) == D(2026, 12, 3)
    assert sync.change_windows(D(2026, 12, 19), D(2026, 12, 3), 30)["modified"][0] == D(2026, 11, 28)
    (tmp_path / "base-a" / "base.json").write_text("{}")
    assert sync.covered_through(str(tmp_path), m) == D(2026, 12, 18)


def test_change_windows_daily_and_after_a_gap():
    w = sync.change_windows(D(2026, 12, 19), D(2026, 12, 18), 30)
    assert w["modified"] == (D(2026, 12, 13), D(2026, 12, 20))  # 5-day margin: the newest days load late
    # DoD actions released (signed + 84..96 days) on any day from the window start through today.
    assert w["dod_actions"] == (D(2026, 9, 8), D(2026, 9, 26))
    w = sync.change_windows(D(2026, 12, 29), D(2026, 12, 18), 30)  # ten days offline: the gap is fetched
    assert w["modified"][0] == D(2026, 12, 13) and w["dod_actions"] == (D(2026, 9, 8), D(2026, 10, 6))
    with pytest.raises(sync.GapError):
        sync.change_windows(D(2027, 2, 1), D(2026, 12, 18), 30)
    assert sync.change_windows(D(2027, 2, 1), D(2026, 12, 18), 30, since=D(2026, 12, 1))["modified"][0] == D(2026, 12, 1)


@pytest.fixture
def nightly(copy, monkeypatch):
    """A nightly run with the exports and the apply container faked (apply = copy the live base)."""
    data, hot = copy
    shutil.rmtree(data / "base-new")
    asked = []

    def fake_fetch(data_dir, label, date_type, window, agency, wait, min_rows=0):
        asked.append((date_type, window, agency["name"]))
        name = f"{date_type}.zip"
        open(os.path.join(data_dir, "changes", name), "w").write("x")
        return name

    real_run = sync.subprocess.run
    applied = []

    def fake_run(cmd, *a, **k):
        if cmd[0] != "docker":
            return real_run(cmd, *a, **k)
        applied.append(cmd)
        new = cmd[cmd.index("--out") + 1].rsplit("/", 1)[1]
        shutil.copytree(data / "base-test", data / new)
        return type("R", (), {"returncode": 0})()

    monkeypatch.setattr(sync, "fetch_export", fake_fetch)
    monkeypatch.setattr(sync.subprocess, "run", fake_run)
    monkeypatch.setattr(sync, "usaspending_last_updated", lambda: D.today())
    return data, hot, asked, applied


def test_nightly_fetches_from_last_good_run_and_records_it(nightly):
    data, hot, asked, applied = nightly
    m = manifest(data)
    m["changes_through"] = str(D.today() - sync.dt.timedelta(days=5))
    (data / "manifest.json").write_text(json.dumps(m))
    assert run(data, hot) == 0
    start = D.today() - sync.dt.timedelta(days=10)
    assert asked == [("last_modified_date", (start, D.today() + sync.dt.timedelta(days=1)), "All"),
                     ("action_date", (start - sync.dt.timedelta(days=96), D.today() - sync.dt.timedelta(days=84)),
                      "Department of Defense")]
    cmd = applied[0]
    assert cmd[cmd.index("--zip") + 1:cmd.index("--zip") + 3] == ["/data/changes/last_modified_date.zip",
                                                                   "/data/changes/action_date.zip"]
    after = manifest(data)
    assert after["base"].startswith("base-2") and after["changes_through"] == str(D.today())
    assert after["data_date"] == str(D.today())


def test_nightly_refuses_a_gap_too_long_to_fetch(nightly, capsys):
    data, hot, asked, applied = nightly
    m = manifest(data)
    m["changes_through"] = "2020-01-01"
    (data / "manifest.json").write_text(json.dumps(m))
    assert run(data, hot) == 4
    assert asked == [] and applied == [] and manifest(data) == m
    assert "ALERT" in capsys.readouterr().err


def test_failed_export_changes_nothing(nightly, monkeypatch, capsys):
    data, hot, asked, applied = nightly
    before = manifest(data)

    def refused(*a, **k):
        sys.exit("export status refused (HTTP 403); stopping")

    monkeypatch.setattr(sync, "fetch_export", refused)
    assert run(data, hot) == 5
    assert applied == [] and manifest(data) == before
    assert "HTTP 403" in capsys.readouterr().err


def test_failed_apply_keeps_old_base_and_cleans_up(nightly, monkeypatch):
    data, hot, asked, applied = nightly
    before = manifest(data)
    real_run = sync.subprocess.run

    def failing(cmd, *a, **k):
        if cmd[0] != "docker":
            return real_run(cmd, *a, **k)
        new = cmd[cmd.index("--out") + 1].rsplit("/", 1)[1]
        os.makedirs(data / (new + ".tmp"))
        return type("R", (), {"returncode": 137})()

    monkeypatch.setattr(sync.subprocess, "run", failing)
    assert run(data, hot) == 2
    assert manifest(data) == before
    assert not [d for d in os.listdir(data) if d.endswith(".tmp")]


def test_wait_for_stops_on_a_block(monkeypatch):
    import urllib.error
    calls = []

    def blocked(url, body=None, timeout=60):
        calls.append(url)
        raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(sync, "http_json", blocked)
    monkeypatch.setattr(sync.time, "sleep", lambda s: None)
    with pytest.raises(SystemExit, match="403"):
        sync.wait_for("https://example.invalid/status", 90)
    assert len(calls) == 1


def test_clean_stale_removes_failed_run_leftovers(copy):
    data, hot = copy
    (data / "base-20261201-1130.tmp").mkdir()
    (data / "scratch" / "apply-x").mkdir(parents=True)
    (data / "changes").mkdir()
    (data / "changes" / "a.zip.part").write_text("x")
    (data / "changes" / "b.zip").write_text("x")
    shutil.copytree(data / "base-new", data / "base-older")
    os.utime(data / "base-older", (1, 1))  # older than base-new
    (hot / "base-new" / ".tmp").mkdir(parents=True)
    sync.clean_stale(str(data), str(hot), "base-test")
    assert sorted(d for d in os.listdir(data) if d.startswith("base-")) == ["base-new", "base-test"]
    assert os.listdir(data / "scratch") == [] and os.listdir(data / "changes") == ["b.zip"]
    assert os.listdir(hot / "base-new") == []


def test_builders_get_init_label_and_no_swap(monkeypatch):
    seen = []
    monkeypatch.setattr(sync.subprocess, "run", lambda cmd, **k: seen.append(cmd))
    sync.DockerRunner("/d", "/h", "img")("build_hot.py", [], "5g", "base-x")
    cmd = seen[0]
    assert "--init" in cmd and cmd[cmd.index("--label") + 1] == sync.LABEL
    assert cmd[cmd.index("--memory") + 1] == cmd[cmd.index("--memory-swap") + 1] == "5g"
    cmd = sync.apply_cmd("/d", "img", "base-a", "base-b", ["x.zip"], "5g")
    assert "--init" in cmd and cmd[cmd.index("--memory-swap") + 1] == "5g" and sync.LABEL in cmd


def test_nightly_caps_the_data_date_at_usaspendings_last_update(nightly, monkeypatch, capsys):
    """changes_through never claims a day USAspending has not finished loading."""
    data, hot, asked, applied = nightly
    lag = D.today() - sync.dt.timedelta(days=2)
    monkeypatch.setattr(sync, "usaspending_last_updated", lambda: lag)
    assert run(data, hot) == 0
    after = manifest(data)
    assert after["changes_through"] == str(lag) and after["data_date"] == str(lag)
    assert "capped there" in capsys.readouterr().out


def test_reused_export_file_does_not_claim_a_later_update(nightly, monkeypatch, capsys):
    """USAspending hands back a file it made earlier for the same request; that file may predate the update."""
    data, hot, asked, applied = nightly
    made = D.today()
    old_name = f"All_PrimeTransactions_{made}_H00M00S01000000.zip"

    def fake_fetch(data_dir, label, date_type, window, agency, wait, min_rows=0):
        open(os.path.join(data_dir, "changes", old_name), "w").write("x")
        return old_name

    monkeypatch.setattr(sync, "fetch_export", fake_fetch)
    assert run(data, hot) == 0
    after = manifest(data)
    assert after["data_date"] == after["changes_through"] == str(made - sync.dt.timedelta(days=1))
    assert "USAspending reused it" in capsys.readouterr().out


def test_export_made_at_reads_the_file_name():
    t = sync.export_made_at("All_PrimeTransactions_2026-12-19_H11M30S42497617.zip")
    assert (t.date(), t.hour, t.minute, t.second) == (D(2026, 12, 19), 11, 30, 42)
    assert sync.export_made_at("deletes-20261216.csv") is None
    later = sync.dt.datetime(2026, 12, 19, 15, 6, tzinfo=sync.dt.timezone.utc)
    assert sync.stale_export_cap(["All_PrimeTransactions_2026-12-19_H11M30S42497617.zip"], later) == D(2026, 12, 18)
    assert sync.stale_export_cap(["All_PrimeTransactions_2026-12-19_H15M30S00000000.zip"], later) is None


@pytest.mark.parametrize("rows", [0, 50])
def test_empty_or_tiny_export_changes_nothing(nightly, monkeypatch, capsys, rows):
    data, hot, asked, applied = nightly
    before = manifest(data)
    monkeypatch.setattr(sync, "request_export", lambda *a, **k: "https://api.usaspending.gov/status")
    monkeypatch.setattr(sync, "wait_for", lambda url, m: {"status": "finished", "total_rows": rows,
                                                          "file_url": "https://files.usaspending.gov/x/y.zip"})
    monkeypatch.setattr(sync, "download", lambda url, dest: pytest.fail("downloaded a broken export"))
    monkeypatch.setattr(sync, "fetch_export", REAL_FETCH)
    assert run(data, hot) == 6
    assert applied == [] and manifest(data) == before
    assert "ALERT" in capsys.readouterr().err


def test_check_rows():
    w = (D(2026, 12, 13), D(2026, 12, 20))
    sync.check_rows("x", 50_000, w, 300)
    sync.check_rows("x", None, w, 300)  # not reported: not checked
    with pytest.raises(sync.SmallExportError):
        sync.check_rows("x", 0, w, 0)
    with pytest.raises(sync.SmallExportError):
        sync.check_rows("x", 2_000, w, 300)


def test_extract_deletes_reads_delta_d_rows(tmp_path):
    import zipfile
    z = tmp_path / "FY(All)_All_Contracts_Delta_20261216.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("part1.csv", 'correction_delete_ind,agency_id,contract_transaction_unique_key,transaction_description\n'
                                'D,9700,T-1,"a quoted\nline break"\n,9700,T-2,changed\nd,9700,T-3,x\nD,9700,,no key\n')
    out = tmp_path / "deletes.csv"
    assert sync.extract_deletes(str(z), str(out), D(2026, 12, 16)) == 2
    assert out.read_text().splitlines() == ["contract_transaction_unique_key,deleted_on", "T-1,2026-12-16",
                                            "T-3,2026-12-16"]


def test_deletes_are_off_by_default(nightly, monkeypatch):
    data, hot, asked, applied = nightly
    monkeypatch.setattr(sync, "delta_file", lambda today: pytest.fail("Delta file asked for without the flag"))
    assert run(data, hot) == 0
    assert "--deletes" not in applied[0] and "deletes_from" not in manifest(data)


def test_deletes_passed_to_apply_when_on(nightly, monkeypatch):
    data, hot, asked, applied = nightly

    def fake_deletes(d, m, today):
        open(os.path.join(d, "changes", "deletes-20261216.csv"), "w").write("contract_transaction_unique_key,deleted_on\n")
        return ["deletes-20261216.csv"], "FY(All)_All_Contracts_Delta_20261216.zip"
    monkeypatch.setattr(sync, "fetch_deletes", fake_deletes)
    assert run(data, hot, "--apply-deletes") == 0
    cmd = applied[-1]
    assert cmd[cmd.index("--deletes") + 1] == "/data/changes/deletes-20261216.csv"
    assert manifest(data)["deletes_from"] == "FY(All)_All_Contracts_Delta_20261216.zip"


def test_failed_delete_list_still_applies_changes_and_flags_it(nightly, monkeypatch, capsys):
    data, hot, asked, applied = nightly
    monkeypatch.setattr(sync, "fetch_deletes", lambda *a: (_ for _ in ()).throw(OSError("403")))
    assert run(data, hot, "--apply-deletes") == 7
    assert "--deletes" not in applied[-1] and manifest(data)["base"].startswith("base-2")
    assert "delete list failed" in capsys.readouterr().err


def test_refetch_days_are_fetched_applied_and_cleared(nightly):
    """Days compare_live.py found off from live are re-fetched by action date, then dropped from the file."""
    data, hot, asked, applied = nightly
    d = D.today() - sync.dt.timedelta(days=40)
    days = [d, d + sync.dt.timedelta(days=1), d + sync.dt.timedelta(days=5)]
    (data / sync.REFETCH_FILE).write_text(json.dumps([str(x) for x in days]))
    assert run(data, hot) == 0
    assert ("action_date", (days[0], days[1]), "All") in asked and ("action_date", (days[2], days[2]), "All") in asked
    assert not (data / sync.REFETCH_FILE).exists()


def test_refetch_failure_keeps_the_days(nightly, monkeypatch):
    data, hot, asked, applied = nightly
    day = str(D.today() - sync.dt.timedelta(days=40))
    (data / sync.REFETCH_FILE).write_text(json.dumps([day]))
    real = sync.fetch_export

    def flaky(data_dir, label, *a, **k):
        if label.startswith("re-fetch"):
            raise OSError("boom")
        return real(data_dir, label, *a, **k)

    monkeypatch.setattr(sync, "fetch_export", flaky)
    assert run(data, hot) == 0
    assert json.loads((data / sync.REFETCH_FILE).read_text()) == [day]


def test_refetch_ranges_unreadable_file_is_no_days(tmp_path):
    (tmp_path / sync.REFETCH_FILE).write_text("not json")
    assert sync.refetch_ranges(str(tmp_path)) == ([], [])


def test_builds_stay_on_the_small_cores_when_the_processor_has_them(monkeypatch, tmp_path):
    cpus = tmp_path / "cpus"
    assert sync.small_cores(str(cpus)) == []  # a processor without them: no limit
    cpus.write_text("\n")
    assert sync.small_cores(str(cpus)) == []
    cpus.write_text("12-19\n")
    assert sync.small_cores(str(cpus)) == ["--cpuset-cpus", "12-19"]

    monkeypatch.setattr(sync, "small_cores", lambda: ["--cpuset-cpus", "12-19"])
    seen = []
    monkeypatch.setattr(sync.subprocess, "run", lambda cmd, **kw: seen.append(cmd))
    sync.DockerRunner("/d", "/h", "img")("build_slim_fts.py", ["--x"], "2g", "base-a")
    seen.append(sync.apply_cmd("/d", "img", "base-a", "base-b", ["x.zip"], "5g"))
    seen.append(sync.assistance_cmd("/a", "img", ["verify", "/asst/x"], "2g", local=False))
    for cmd in seen:
        at = cmd.index("--cpuset-cpus")
        assert cmd[at + 1] == "12-19" and at < cmd.index("img")
