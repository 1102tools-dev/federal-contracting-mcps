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
