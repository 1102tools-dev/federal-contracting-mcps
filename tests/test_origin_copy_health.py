from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("copy_health", ROOT / "deploy" / "origin" / "copy-health.py")
ch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ch)

NOW = dt.datetime(2026, 12, 19, 1, 0, tzinfo=dt.timezone.utc)


def test_failed_units_keeps_only_copy_and_sync_units() -> None:
    listing = (
        "● copy-sync@bls-oews.service loaded failed failed Refresh\n"
        "ecfr-copy-sync@refresh.service loaded failed failed Update\n"
        "sam-history-sync.service loaded failed failed Sync\n"
        "mcp-origin-update.service loaded failed failed Rebuild\n"
        "nginx.service loaded failed failed Web\n"
    )
    assert ch.failed_units(listing) == [
        "copy-sync@bls-oews.service", "ecfr-copy-sync@refresh.service",
        "sam-history-sync.service", "mcp-origin-update.service"]


def test_usaspending_health() -> None:
    ok = {"data_date": "2026-12-18", "disabled": False, "hot_error": None, "warm": {"state": "ready"}}
    assert ch.usaspending_problems(ok, NOW) == []
    bad = {"data_date": "2026-12-10", "disabled": True, "hot_error": "missing table",
           "warm": {"state": "failed", "error": "OperationalError"}}
    problems = ch.usaspending_problems(bad, NOW)
    assert len(problems) == 4
    assert "8.0 days old" in problems[0]
    assert ch.usaspending_problems({}, NOW) == ["usaspending-copy: no data date"]


def test_data_date_covers_its_whole_day() -> None:
    # Data dated the 16th is complete through the end of the 16th: 2.04 days old at 01:00 on the 19th.
    assert ch.stale("x", "2026-12-17", NOW) is None
    assert ch.stale("x", "2026-12-16", NOW) is not None


def _sam(runs: int, pinned: int = 100, pin_at: str = "2026-12-19T00:55:00Z", **extra) -> dict:
    return {"release_sha": "abc", "pinned_bytes": pinned, "pin_error": None, "file_date": "2026-12-18",
            "warmer": {"runs": runs, "last_error": None},
            "pinner": {"last_pin_at": pin_at, "pin_error": None}, **extra}


def test_sam_history_pin_and_warmer() -> None:
    problems, seen = ch.sam_history_problems(_sam(5), {}, NOW)
    assert problems == [] and seen["runs"] == 5
    problems, _ = ch.sam_history_problems(_sam(5, pinned=0, pin_error="ENOMEM"), {}, NOW)
    assert any("pin_error" in p for p in problems) and any("pinned_bytes 0" in p for p in problems)
    problems, _ = ch.sam_history_problems(_sam(5, pin_at="2026-12-18T22:00:00Z"), {}, NOW)
    assert any("pinner stopped" in p for p in problems)


def test_sam_history_warmer_stall_needs_no_runs_for_a_while() -> None:
    _, seen = ch.sam_history_problems(_sam(5), {}, NOW)
    later = NOW + dt.timedelta(minutes=15)
    problems, seen = ch.sam_history_problems(_sam(5, pin_at=later.isoformat()), {"sam_warmer": seen}, later)
    assert problems == []
    later = NOW + dt.timedelta(minutes=45)
    problems, _ = ch.sam_history_problems(_sam(5, pin_at=later.isoformat()), {"sam_warmer": seen}, later)
    assert any("warmer stopped" in p for p in problems)
    # A restarted container (new release) resets the count without alarming.
    problems, _ = ch.sam_history_problems(
        {**_sam(1, pin_at=later.isoformat()), "release_sha": "new"}, {"sam_warmer": seen}, later)
    assert problems == []


def test_stamped_copies_and_disabled_files(tmp_path: Path) -> None:
    now = dt.datetime.now(dt.timezone.utc)
    for d in ("ecfr-copy", "acquisition-gov-copy"):
        (tmp_path / d).mkdir()
    # No stamp yet: a valid last-refresh.json counts.
    (tmp_path / "ecfr-copy" / "last-refresh.json").write_text(json.dumps({"status": "unchanged"}))
    (tmp_path / "acquisition-gov-copy" / "last-ok").touch()
    old = (now - dt.timedelta(days=3)).timestamp()
    os.utime(tmp_path / "acquisition-gov-copy" / "last-ok", (old, old))
    problems = ch.stamped_problems(tmp_path, now)
    assert len(problems) == 1
    assert problems[0].startswith("acquisition-gov copy: last successful refresh")
    # An empty last-refresh.json (a run died) does not count.
    (tmp_path / "ecfr-copy" / "last-refresh.json").write_text("")
    assert ch.stamped_problems(tmp_path, now)[0] == "ecfr copy: no successful refresh recorded"
    (tmp_path / "ecfr-copy" / "DISABLED").touch()
    assert ch.disabled_files(tmp_path) == ["ecfr-copy: DISABLED file present"]


def test_grants_gov_file_older_than_three_days(tmp_path: Path) -> None:
    now = dt.datetime(2026, 12, 29, 12, tzinfo=dt.timezone.utc)
    assert ch.grants_gov_problems(tmp_path, now) == []  # not loaded yet
    path = tmp_path / "grants-gov-copy" / "db" / "grants-gov.sqlite"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"not a database, long enough to be read as one" * 20)
    assert ch.grants_gov_problems(tmp_path, now) == ["grants-gov copy: unreadable (DatabaseError)"]
    path.unlink()
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID")
    con.commit()
    assert ch.grants_gov_problems(tmp_path, now) == ["grants-gov copy: no data date"]
    con.execute("INSERT INTO meta VALUES ('file_date', '2026-12-26')")
    con.commit()
    assert ch.grants_gov_problems(tmp_path, now) == []
    con.execute("UPDATE meta SET value = '2026-12-25'")
    con.commit()
    con.close()
    problems = ch.grants_gov_problems(tmp_path, now)
    assert problems == ["grants-gov copy: data from 2026-12-25, 3.5 days old"]
    assert ch.area(problems[0])[0] == ch.area("unit grants-gov-sync.service failed")[0] == "Grants.gov data update"


def test_grants_gov_d1_backup_more_than_a_day_behind(tmp_path: Path) -> None:
    now = dt.datetime(2026, 12, 29, 12, tzinfo=dt.timezone.utc)
    path = tmp_path / "grants-gov-copy" / "db" / "grants-gov.sqlite"
    path.parent.mkdir(parents=True)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID")
    con.execute("INSERT INTO meta VALUES ('file_date', '2026-12-29')")
    con.commit()
    con.close()
    assert ch.grants_gov_problems(tmp_path, now) == []  # D1 not set up yet
    status = tmp_path / "grants-gov-copy" / "d1-status.json"
    for held, problems in (("2026-12-29", []), ("2026-12-28", []),
                           ("2026-12-27", ["grants-gov D1 backup: holds the 2026-12-27 file, 2 days behind this server's copy"]),
                           (None, ["grants-gov D1 backup: never matched this server's copy"])):
        status.write_text(json.dumps({"ok": held is not None, "file_date": held}))
        assert ch.grants_gov_problems(tmp_path, now) == problems
    assert ch.area("grants-gov D1 backup: holds")[0] == "Grants.gov backup on Cloudflare"
    status.write_text("{")
    assert ch.grants_gov_problems(tmp_path, now) == ["grants-gov D1 backup: status unreadable (JSONDecodeError)"]


def test_grants_gov_attachments_job_failed_or_stopped(tmp_path: Path) -> None:
    now = dt.datetime(2026, 12, 31, 12, tzinfo=dt.timezone.utc)
    assert ch.grants_gov_attachments_problems(tmp_path, now) == []  # before its first run
    status = tmp_path / "grants-gov-copy" / "attachments" / "status.json"
    status.parent.mkdir(parents=True)
    for held, problems in (
            ({"ok": True, "last_ok_at": "2026-12-30T11:20:00Z"}, []),
            ({"ok": True, "last_ok_at": "2026-12-29T09:00:00Z"}, ["grants-gov-attachments: last good run 2026-12-29T09:00:00Z"]),
            ({"ok": False, "last_ok_at": "2026-12-30T11:20:00Z", "problems": ["Stop: HTTP 429"]},
             ["grants-gov-attachments: last run failed: Stop: HTTP 429"]),
            # Going now; then the same status once no run can still be going: it was killed.
            ({"ok": False, "last_ok_at": "2026-12-30T11:20:00Z", "running_since": "2026-12-31T11:00:00Z", "problems": ["the run did not finish"]}, []),
            ({"ok": False, "last_ok_at": "2026-12-28T11:20:00Z", "running_since": "2026-12-31T11:00:00Z", "problems": ["the run did not finish"]},
             ["grants-gov-attachments: last good run 2026-12-28T11:20:00Z"]),
            ({"ok": False, "last_ok_at": "2026-12-30T17:20:00Z", "running_since": "2026-12-31T07:00:00Z", "problems": ["the run did not finish"]},
             ["grants-gov-attachments: last run failed: the run did not finish"]),
            # One opportunity failing now and then is not reported; the same one run after run is.
            ({"ok": True, "last_ok_at": "2026-12-31T11:20:00Z", "failing": [
                {"opportunity": 7, "runs": 4, "error": "ValueError: bad", "since": "2026-12-29T11:00:00Z"},
                {"opportunity": 8, "runs": 3, "error": "x", "since": "2026-12-30T11:00:00Z"}]},
             ["grants-gov-attachments: opportunity 7 keeps failing (since 2026-12-29): ValueError: bad"])):
        status.write_text(json.dumps(held))
        assert ch.grants_gov_attachments_problems(tmp_path, now) == problems
    status.write_text("{")
    problems = ch.grants_gov_attachments_problems(tmp_path, now)
    assert problems == ["grants-gov-attachments: status.json unreadable (JSONDecodeError)"]
    assert ch.area(problems[0])[0] == ch.area("unit grants-gov-attachments-sync.service failed")[0] == "Grants.gov attachments"
    assert ch.area("unit grants-gov-attachments-copy-check.service failed")[0] == "Grants.gov attachments backup"


def test_grants_gov_attachments_d1_backup_behind_or_not_updated(tmp_path: Path) -> None:
    now = dt.datetime(2026, 12, 31, 12, tzinfo=dt.timezone.utc)
    folder = tmp_path / "grants-gov-copy"
    path, status = folder / "db" / "grants-gov-attachments.sqlite", folder / "attachments" / "d1-status.json"
    for one in (path, status):
        one.parent.mkdir(parents=True)
    (status.parent / "status.json").write_text(json.dumps({"ok": True, "last_ok_at": "2026-12-31T11:00:00Z"}))
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("INSERT INTO meta VALUES ('last_run_at', '2026-12-31T11:00:00Z')")
    con.commit()
    con.close()
    assert ch.grants_gov_attachments_problems(tmp_path, now) == []  # D1 not set up yet
    for note, problems in (
            ({"ok": True, "last_run_at": "2026-12-31T11:00:00Z"}, []),
            ({"ok": True, "last_run_at": "2026-12-30T11:00:00Z"}, []),
            ({"ok": False, "last_run_at": "2026-12-30T11:00:00Z", "why": "D1Error: HTTP 503"}, ["last update failed: D1Error: HTTP 503"]),
            ({"ok": False, "last_run_at": "2026-12-29T11:00:00Z", "why": "D1Error: HTTP 503"}, ["holds the texts read 2026-12-29T11:00:00Z, 48 hours behind this server's file"]),
            ({"ok": False, "last_run_at": None, "why": "Refused"}, ["never matched this server's file"]),
            ({"ok": True, "last_run_at": "soon"}, ["status unreadable (ValueError)"])):
        status.write_text(json.dumps(note))
        assert ch.grants_gov_attachments_problems(tmp_path, now) == [f"grants-gov-attachments D1 backup: {problem}" for problem in problems]
    assert ch.area("grants-gov-attachments D1 backup: holds")[0] == "Grants.gov attachments backup"
    path.write_bytes(b"not a database, long enough to be read as one" * 20)
    assert ch.grants_gov_attachments_problems(tmp_path, now) == ["grants-gov-attachments: served file unreadable (DatabaseError)"]


def test_decide_alerts_on_new_problems_reminds_and_clears_quietly() -> None:
    p = ["usaspending-copy: data from 2026-12-10, 8.0 days old"]
    assert ch.decide(p, {}, NOW) == "alert"
    state = {"problems": p, "alerted_at": NOW.isoformat()}
    # Same problem, older: not a new alert until the reminder is due.
    aged = ["usaspending-copy: data from 2026-12-10, 8.1 days old"]
    assert ch.decide(aged, state, NOW + dt.timedelta(hours=1)) is None
    assert ch.decide(aged, state, NOW + dt.timedelta(hours=13)) == "remind"
    assert ch.decide(aged + ["unit copy-sync@bls-oews.service failed"], state, NOW) == "alert"
    assert ch.decide([], state, NOW) == "cleared"  # failures only: no recovery email
    assert ch.decide([], {"problems": []}, NOW) is None


def test_failed_unit_cause_makes_a_different_failure_a_new_problem(monkeypatch) -> None:
    shown = {"mcp-origin-update.service": "Result=exit-code\nExecMainStatus=3\n"}
    monkeypatch.setattr(ch, "run", lambda cmd: shown[cmd[-1]])
    first = ch.unit_causes(["mcp-origin-update.service"])
    assert first == ["unit mcp-origin-update.service failed [exit-code status=3]"]
    state = {"problems": first, "alerted_at": NOW.isoformat()}
    assert ch.decide(first, state, NOW + dt.timedelta(minutes=15)) is None
    # Same unit, another way of failing: a new problem, so it alerts again.
    shown["mcp-origin-update.service"] = "Result=exit-code\nExecMainStatus=128\n"
    assert ch.decide(ch.unit_causes(["mcp-origin-update.service"]), state, NOW) == "alert"
    shown["mcp-origin-update.service"] = "Result=timeout\nExecMainStatus=0\n"
    assert ch.decide(ch.unit_causes(["mcp-origin-update.service"]), state, NOW) == "alert"
    # Numbers outside brackets still do not count.
    assert ch.problem_key("a 3.1 days [x=1]") == ch.problem_key("a 4.2 days [x=1]") != ch.problem_key("a [x=2]")


def test_sam_archive_file_date_must_be_recent() -> None:
    problems, _ = ch.sam_history_problems(_sam(5, file_date="2026-12-18", loaded_at="2026-12-18T06:21:20Z"), {}, NOW)
    assert problems == []
    problems, _ = ch.sam_history_problems(_sam(5, file_date="2026-12-17", loaded_at="2026-12-17T06:21:20Z"), {}, NOW)
    assert problems == ["sam-history archive: data from 2026-12-17, 1.0 days old (loaded 2026-12-17T06:21:20Z)"]
    problems, _ = ch.sam_history_problems(_sam(5, file_date=None), {}, NOW)
    assert problems == ["sam-history archive: no data date"]


def _copy_health(release="r1", **per_tool) -> dict:
    counts = {tool: {"answered": 0, "cached": 0, "passed": 0, "timeout": 0, "error": 0, "pass_reasons": {}, **c}
              for tool, c in per_tool.items()}
    return {"release_sha": release, "copy": {"mode": "on", "tools": 13, "counts": counts}}


def test_usaspending_copy_counters_alarm_on_errors_timeouts_and_error_passes() -> None:
    base = _copy_health(lookup_piid={"answered": 100}, search_awards={"answered": 50})
    # First look only records the counters.
    problems, warnings, seen = ch.usaspending_copy_counter_problems(base, {})
    assert problems == [] and warnings == [] and seen["totals"]["answered"] == 150
    healthy = _copy_health(lookup_piid={"answered": 140, "passed": 2, "pass_reasons": {"unsupported_filter": 2}},
                           search_awards={"answered": 60, "timeout": 1})
    assert ch.usaspending_copy_counter_problems(healthy, {"usaspending_copy": seen})[0] == []
    broken = _copy_health(lookup_piid={"answered": 105, "error": 3, "passed": 4, "pass_reasons": {"error_duckdb": 4}},
                          search_awards={"answered": 52, "timeout": 2})
    problems, _, _ = ch.usaspending_copy_counter_problems(broken, {"usaspending_copy": seen})
    assert problems == ["usaspending-copy: 9 of 16 copy calls failed since the last check "
                        "(3 errors, 2 timeouts, 4 error passes); the live API answered them"]
    passing = _copy_health(lookup_piid={"answered": 101, "passed": 30, "pass_reasons": {"no_copy_table": 30}},
                           search_awards={"answered": 50})
    problems, _, _ = ch.usaspending_copy_counter_problems(passing, {"usaspending_copy": seen})
    assert problems == ["usaspending-copy: passed 30 of 31 calls to the live API since the last check"]
    # A restart (new release, or counters that went down) starts again from zero.
    restarted = _copy_health("r2", lookup_piid={"answered": 3, "error": 1})
    assert ch.usaspending_copy_counter_problems(restarted, {"usaspending_copy": seen})[0] == []
    assert ch.usaspending_copy_counter_problems({"release_sha": "r1"}, {})[1][0].startswith("usaspending: copy not configured")


def test_entities_status(tmp_path: Path) -> None:
    # The SAM entity copy (daily SAM.gov Entity Management API updates): silent until set up, then
    # alarms on a failed run, no recent run, or updates that stopped.
    status = tmp_path / "status.json"
    assert ch.entities_problems(status, NOW) == ([], [])
    status.write_text(json.dumps({"ok": True, "finished_at": "2026-12-18T22:50:00Z", "updates_through": "2026-12-17"}))
    assert ch.entities_problems(status, NOW) == ([], [])
    status.write_text(json.dumps({"ok": False, "finished_at": "2026-12-18T12:50:00Z", "error": "SAM.gov API HTTP 429 (x)", "updates_through": "2026-12-15"}))
    assert ch.entities_problems(status, NOW)[0] == [
        "sam-entities: status ok:false: SAM.gov API HTTP 429",
        "sam-entities: last run 2026-12-18T12:50Z, 12 hours ago",
        "sam-entities: entity updates only through 2026-12-15"]
    # Exclusions come from the same copy with no D1 fallback: an old exclusions file alarms too.
    status.write_text(json.dumps({"ok": True, "finished_at": "2026-12-18T22:50:00Z", "updates_through": "2026-12-17",
                                  "exclusions_file_date": "2026-12-18"}))
    assert ch.entities_problems(status, NOW) == ([], [])
    status.write_text(json.dumps({"ok": True, "finished_at": "2026-12-18T22:50:00Z", "updates_through": "2026-12-17",
                                  "exclusions_file_date": "2026-12-17"}))
    assert ch.entities_problems(status, NOW)[0] == ["sam-entities: exclusions file only from 2026-12-17"]


def test_attachments_status(tmp_path: Path) -> None:
    status = tmp_path / "status.json"
    problems, warnings = ch.attachments_problems(status, NOW)
    assert problems == [] and "not found" in warnings[0]
    index = {"serving": True, "last_updated": "2026-12-18T12:20:00+00:00", "notices_left": 0}
    status.write_text(json.dumps({"ok": True, "last_run_at": "2026-12-18T20:30:00+00:00", "index": index}))
    assert ch.attachments_problems(status, NOW) == ([], [])
    status.write_text(json.dumps({
        "ok": False, "last_run_at": "2026-12-18T12:30:00+00:00", "index": index,
        "last_error": "processed 1206 changed notices but uploaded 0 (s3_head_http_403=900); "
                      "newest extracted posted_date 2026-12-16 is 2.0 days behind (limit 1)"}))
    problems, _ = ch.attachments_problems(status, NOW)
    assert problems == [
        "sam-attachments: status ok:false: processed 1206 changed notices but uploaded 0; "
        "newest extracted posted_date 2026-12-16 is 2.0 days behind",
        "sam-attachments: last run 2026-12-18T12:30Z, 12 hours ago"]
    status.write_text("{")
    assert ch.attachments_problems(status, NOW)[0] == ["sam-attachments: status.json unreadable (JSONDecodeError)"]


def test_attachments_index_a_day_behind_its_job(tmp_path: Path) -> None:
    path = tmp_path / "status.json"

    def found(last_run_at: str | None = "2026-12-18T23:00:00+00:00", **status) -> list[str]:
        path.write_text(json.dumps({"ok": True, "last_run_at": last_run_at, **status}))
        problems, warnings = ch.attachments_problems(path, NOW)
        assert warnings == []
        return problems

    def index(updated: str | None, left: int | None = 5, **more) -> dict:
        return {"mode": "on", "serving": True, "last_updated": updated, "notices_left": left, **more}

    assert found(index=index("2026-12-18T22:59:00+00:00")) == []
    assert found(index=index("2026-12-17T23:00:00+00:00")) == []  # a day, and no more
    behind = found(index=index("2026-12-17T22:00:00+00:00"))
    assert behind == ["sam-attachments: search index last updated 2026-12-17T22:00Z, 25 hours before the job's last run"]
    assert found(index=index("2026-12-17T22:00:00+00:00", None)) == behind
    # Nothing to index in all that time: in step, though its time is old.
    assert found(index=index("2026-12-17T22:00:00+00:00", 0)) == []

    missing = found(index=index(None, 9, serving=False))
    assert missing == ["sam-attachments: search index missing, unreadable or not built yet"]
    assert found(index=index("2026-12-18T22:59:00+00:00", 9, serving=False)) == missing  # being built: not searched yet
    for updated in (None, "soon"):
        assert found(index=index(updated)) == ["sam-attachments: search index has no update time"]
    assert found() == ["sam-attachments: status.json says nothing about the search index"]
    assert found(index={"mode": "on", "error": "DatabaseError: file is not a database"}) == [
        "sam-attachments: search index unreadable (DatabaseError)"]
    assert found(index={"mode": "on", "error": "OperationalError: database is locked"}) == []  # no verdict

    # Without the job's last run there is nothing to compare with.
    assert found(None, index=index(None, serving=False)) == ["sam-attachments: status.json has no last_run_at"]
    # A job that stopped is reported once, as that.
    assert found("2026-12-18T12:30:00+00:00", index=index("2026-12-18T12:29:00+00:00")) == [
        "sam-attachments: last run 2026-12-18T12:30Z, 12 hours ago"]

    # Still the same problem at later runs, and on the card of the job's other problems.
    later = found("2026-12-19T00:30:00+00:00", index=index("2026-12-17T22:00:00+00:00"))
    assert later != behind and ch.problem_key(later[0]) == ch.problem_key(behind[0])
    assert {ch.area(p)[0] for p in behind + missing} == {"SAM.gov attachments"}


def test_attachments_index_status_as_the_job_writes_it(tmp_path: Path) -> None:
    """The fields read here are the ones sam_attachments_index.py status() gives."""
    source = importlib.util.spec_from_file_location("sam_attachments_index", ROOT / "deploy" / "origin" / "sam_attachments_index.py")
    job = importlib.util.module_from_spec(source)
    source.loader.exec_module(job)
    bundles = tmp_path / "sam-attachments.sqlite"
    with sqlite3.connect(bundles) as db:
        db.execute("CREATE TABLE objects (key TEXT PRIMARY KEY, body BLOB, updated_at TEXT)")
    db.close()

    def found(hours: float) -> list[str]:
        ran = (ch.now_utc() + dt.timedelta(hours=hours)).isoformat()
        return ch.attachments_index_problems({"last_run_at": ran, "index": job.status(bundles)})

    assert found(0) == ["sam-attachments: search index missing, unreadable or not built yet"]
    job.update(bundles, budget_s=60)
    assert found(0) == found(30) == []  # no notice waits
    with sqlite3.connect(bundles) as db:
        db.execute("INSERT INTO objects VALUES (?, x'00', '2026-12-18T00:00:00+00:00')", (f"notices/{'a' * 32}.json.gz",))
    db.close()
    assert found(0) == []
    assert len(found(30)) == 1 and "search index last updated" in found(30)[0]
    bundles.with_name("sam-attachments-index.sqlite").write_bytes(b"not a database" * 100)
    assert found(0) == ["sam-attachments: search index missing, unreadable or not built yet"]


def test_updater_stamp(tmp_path: Path) -> None:
    now = dt.datetime.now(dt.timezone.utc)
    stamp = tmp_path / "last-update-ok"
    problems, warnings = ch.updater_problems(stamp, now)
    assert problems == [] and warnings == [f"mcp-origin-update: no success stamp at {stamp} yet"]
    stamp.touch()
    assert ch.updater_problems(stamp, now) == ([], [])
    old = (now - dt.timedelta(hours=2)).timestamp()
    os.utime(stamp, (old, old))
    problems, _ = ch.updater_problems(stamp, now)
    assert len(problems) == 1 and "120 minutes ago" in problems[0]


def test_main_prints_warnings_and_never_mails_them(monkeypatch, tmp_path: Path, capsys) -> None:
    sent = []
    monkeypatch.setattr(ch, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(ch, "email", lambda subject, text, page: sent.append((subject, text, page)))
    monkeypatch.setattr(ch, "collect", lambda prev, now: ([], {}, ["mcp-origin-update: no success stamp"]))
    assert ch.main([]) == 0 and sent == []
    assert "warning: mcp-origin-update: no success stamp" in capsys.readouterr().out
    monkeypatch.setattr(ch, "collect", lambda prev, now: (["unit x.service failed [exit-code status=1]"], {},
                                                          ["mcp-origin-update: no success stamp"]))
    assert ch.main([]) == 0
    subject, text, page = sent[0]
    assert subject == "1102tools: Server check: problem"
    assert "unit x.service failed [exit-code status=1]" in text and "unit x.service failed" in page
    assert "no success stamp" not in text + page


def test_updater_attention_file_is_reported(tmp_path):
    import datetime as dt
    stamp = tmp_path / "last-ok-run"
    stamp.write_text("2026-12-19T07:17:50Z exit=3 main=abc\n")
    now = dt.datetime.fromtimestamp(stamp.stat().st_mtime, dt.timezone.utc)
    assert ch.updater_problems(stamp, now) == ([], [])
    (tmp_path / "attention").write_text("ecfr: waiting for the Worker to deploy 1234567\n\n")
    problems, warnings = ch.updater_problems(stamp, now)
    assert problems == ["mcp-origin-update needs a look: ecfr: waiting for the Worker to deploy 1234567"]
    assert warnings == []


def test_ecfr_saved_lists_stamp(tmp_path: Path) -> None:
    now = dt.datetime.now(dt.timezone.utc)
    assert ch.ecfr_lists_problems(tmp_path, now) == ([], []), "no eCFR copy here: nothing to check"
    (tmp_path / "ecfr-copy").mkdir()
    assert ch.ecfr_lists_problems(tmp_path, now) == ([], ["ecfr saved lists: no successful lists run recorded yet"])
    stamp = tmp_path / "ecfr-copy" / "last-ok-lists"
    stamp.touch()
    old = (now - dt.timedelta(hours=25)).timestamp()
    os.utime(stamp, (old, old))
    assert ch.ecfr_lists_problems(tmp_path, now) == ([], [])
    old = (now - dt.timedelta(hours=27)).timestamp()
    os.utime(stamp, (old, old))
    problems, warnings = ch.ecfr_lists_problems(tmp_path, now)
    assert warnings == [] and len(problems) == 1
    assert "27 hours ago" in problems[0] and "going to eCFR live" in problems[0]


# --- Group 1 alarm fixes (owner-requested, 2026-12-21) ---------------------------


def test_failed_usaspending_ref_and_job_units_are_watched() -> None:
    listing = (
        "usaspending-ref-cfda.service loaded failed failed Refresh CFDA\n"
        "usaspending-ref-psc.service loaded failed failed Refresh PSC\n"
        "usaspending-copy-filec.service loaded failed failed File C\n"
        "nginx.service loaded failed failed Web\n"
    )
    assert ch.failed_units(listing) == [
        "usaspending-ref-cfda.service", "usaspending-ref-psc.service", "usaspending-copy-filec.service"]


def _compare_result(tmp_path: Path, **result) -> None:
    (tmp_path / "usaspending-copy").mkdir(exist_ok=True)
    (tmp_path / "usaspending-copy" / "compare-last.json").write_text(json.dumps(
        {"finished_at": "2026-12-18T21:20:00+00:00", "exit": 1, "mismatches": [], "copy_errors": 0, **result}))


def test_a_new_compare_mismatch_alerts_while_a_known_one_is_open(tmp_path: Path) -> None:
    assert ch.compare_problems(tmp_path, NOW) == []
    _compare_result(tmp_path, mismatches=["day total 2026-10-14"])
    known = ch.compare_problems(tmp_path, NOW)
    assert known == ["usaspending-copy-compare: MISMATCH [day total 2026-10-14]"]
    unit = "unit usaspending-copy-compare.service failed [exit-code status=1]"
    state = {"problems": [unit] + known, "alerted_at": NOW.isoformat()}
    assert ch.decide([unit] + known, state, NOW + dt.timedelta(hours=1)) is None
    # The same unit line, the same exit status: before, nothing told a new mismatch apart.
    _compare_result(tmp_path, mismatches=["day total 2026-10-14", "spending_by_category awarding_subagency, DoD, FY"])
    later = [unit] + ch.compare_problems(tmp_path, NOW)
    assert ch.decide(later, state, NOW + dt.timedelta(hours=1)) == "alert"
    assert ch.new_problems(later, state, NOW + dt.timedelta(hours=1)) == [
        "usaspending-copy-compare: MISMATCH [spending_by_category awarding_subagency, DoD, FY]"]
    # A different day is a different question, so a different problem.
    assert ch.problem_key(known[0]) != ch.problem_key("usaspending-copy-compare: MISMATCH [day total 2026-10-15]")
    # Checks that could not run are a problem; a restart mid-run says so.
    _compare_result(tmp_path, copy_errors=11)
    assert ch.compare_problems(tmp_path, NOW) == ["usaspending-copy-compare: 11 checks could not run (copy errors)"]
    _compare_result(tmp_path, copy_errors=11, copy_restarted=True)
    assert "restarted during the run" in ch.compare_problems(tmp_path, NOW)[0]
    # An old result is not read.
    _compare_result(tmp_path, finished_at="2026-12-10T21:20:00+00:00", mismatches=["x"])
    assert ch.compare_problems(tmp_path, NOW) == []


def test_main_subject_leads_with_the_new_problem(monkeypatch, tmp_path: Path) -> None:
    sent = []
    monkeypatch.setattr(ch, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(ch, "email", lambda subject, text, page: sent.append((subject, text, page)))
    old = ["unit usaspending-copy-compare.service failed [exit-code status=1]",
           "usaspending-copy-compare: MISMATCH [day total 2026-10-14]"]
    monkeypatch.setattr(ch, "collect", lambda prev, now: (list(old), {}, []))
    ch.main([])
    # Both lines are about one thing, so the email has one card.
    assert sent[-1][0] == "1102tools: USAspending accuracy check: problem"
    assert sent[-1][1].count("NEW: ") == 1
    new = old + ["unit sam-attachments-sync.service failed [exit-code status=3]",
                 "sam-attachments: status ok:false: <b>uploaded 0</b>"]
    monkeypatch.setattr(ch, "collect", lambda prev, now: (list(new), {}, []))
    ch.main([])
    subject, text, page = sent[-1]
    assert subject == "1102tools: SAM.gov attachments: problem (+1 more)"
    assert "NEW: SAM.gov attachments" in text and "STILL OPEN: USAspending accuracy check" in text
    assert all(line in text for line in new)
    assert "&lt;b&gt;uploaded 0" in page and "<b>uploaded" not in page
    assert len(sent) == 2


def test_reminder_email_and_usaspending_note() -> None:
    unit = "unit usaspending-copy-sync.service failed [exit-code status=8]"
    subject, text, page = ch.compose([unit], [], ["usaspending: copy mode off; every call goes live"], NOW)
    assert subject == "1102tools: USAspending data update: still broken"
    assert ch.USASPENDING_LIVE in text and ch.USASPENDING_LIVE in page
    assert ch.USASPENDING_LIVE not in ch.compose([unit], [unit], [], NOW)[1]


def test_a_problem_that_flaps_does_not_alert_each_time_it_comes_back(monkeypatch, tmp_path: Path) -> None:
    sent = []
    clock = [NOW]
    monkeypatch.setattr(ch, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(ch, "now_utc", lambda: clock[0])
    monkeypatch.setattr(ch, "email", lambda subject, text, page: sent.append(subject))
    flappy = "usaspending-copy: 11 of 16 copy calls failed since the last check (0 errors, 11 timeouts, 0 error passes)"
    for minutes, problems in ((0, [flappy]), (15, []), (30, [flappy.replace("11", "7")]), (45, []), (60, [flappy])):
        clock[0] = NOW + dt.timedelta(minutes=minutes)
        monkeypatch.setattr(ch, "collect", lambda prev, now, p=problems: (list(p), {}, []))
        ch.main([])
    assert len(sent) == 1, sent
    # Gone for longer than REMIND_HOURS, then back: new again.
    clock[0] = NOW + dt.timedelta(hours=14)
    monkeypatch.setattr(ch, "collect", lambda prev, now: ([], {}, []))
    ch.main([])
    clock[0] = NOW + dt.timedelta(hours=14, minutes=15)
    monkeypatch.setattr(ch, "collect", lambda prev, now: ([flappy], {}, []))
    ch.main([])
    assert len(sent) == 2 and sent[-1] == "1102tools: USAspending data update: problem"


def test_unreadable_health_during_a_deploy_is_a_warning_first(monkeypatch) -> None:
    def broken(service):
        raise RuntimeError("container not running")

    monkeypatch.setattr(ch, "container_health", broken)
    monkeypatch.setattr(ch, "run", lambda cmd: "")
    monkeypatch.setattr(ch, "VAR", Path("/nonexistent-var"))
    monkeypatch.setattr(ch, "ATTACHMENTS_STATUS", Path("/nonexistent-var/status.json"))
    monkeypatch.setattr(ch, "UPDATE_STAMP", Path("/nonexistent-var/last-ok-run"))
    problems, memory, warnings = ch.collect({}, NOW)
    assert not any("/health unreadable" in p for p in problems), problems
    assert sum("/health unreadable" in w for w in warnings) == 3
    # Still unreadable at the next check (15 minutes on): now a problem.
    problems, memory2, _ = ch.collect(memory, NOW + dt.timedelta(minutes=15))
    assert sum("/health unreadable" in p for p in problems) == 3
    assert memory2["unreadable"]["usaspending-copy"] == NOW.isoformat()
    # Readable again: forgotten, so the next blip is a warning again.
    monkeypatch.setattr(ch, "container_health", lambda service: {"data_date": "2026-12-18"})
    _, memory3, _ = ch.collect(memory2, NOW + dt.timedelta(minutes=30))
    assert "usaspending-copy" not in memory3["unreadable"]


def test_ecfr_refresh_that_keeps_skipping_and_a_stale_verify_alarm(tmp_path: Path) -> None:
    now = dt.datetime.now(dt.timezone.utc)
    (tmp_path / "ecfr-copy").mkdir()
    stamp = tmp_path / "ecfr-copy" / "last-ok-refresh"
    stamp.touch()
    old = (now - dt.timedelta(hours=9)).timestamp()
    os.utime(stamp, (old, old))
    # A refresh skipped (lock held) exits 0 without the stamp: 9 hours of that is a problem, not 2 days.
    assert ch.stamped_problems(tmp_path, now) == [
        f"ecfr copy: last successful refresh {dt.datetime.fromtimestamp(old, dt.timezone.utc):%Y-%m-%d %H:%M}Z, 9 hours ago"]
    assert ch.ecfr_verify_problems(tmp_path, now) == ([], ["ecfr verify: no successful verify recorded yet"])
    verify = tmp_path / "ecfr-copy" / "last-ok-verify"
    verify.touch()
    assert ch.ecfr_verify_problems(tmp_path, now) == ([], [])
    old = (now - dt.timedelta(hours=51)).timestamp()
    os.utime(verify, (old, old))
    problems, _ = ch.ecfr_verify_problems(tmp_path, now)
    assert len(problems) == 1 and "51 hours ago" in problems[0]


def test_ecfr_title_dates_compared_with_ecfr_gov(tmp_path: Path) -> None:
    (tmp_path / "ecfr-copy" / "db").mkdir(parents=True)
    (tmp_path / "ecfr-copy" / "db" / "ecfr.sqlite").touch()
    row = {"number": 48, "latest_amended_on": "2026-12-01", "latest_issue_date": "2026-12-15",
           "up_to_date_as_of": "2026-12-18", "reserved": False}
    live = {"titles": [dict(row), {"number": 35, "reserved": True}], "meta": {"import_in_progress": False}}
    calls = []

    def fetch(url):
        calls.append(url)
        return live

    copy = {48: dict(row)}
    problems, warnings, memory = ch.ecfr_dates_problems(tmp_path, {}, NOW, fetch, lambda var: copy)
    assert (problems, warnings, memory["behind"]) == ([], [], {})
    # ecfr.gov moves title 48 on; the copy does not follow.
    live["titles"][0].update(latest_issue_date="2026-12-18", up_to_date_as_of="2026-12-19")
    later = NOW + dt.timedelta(hours=1)
    problems, _, memory = ch.ecfr_dates_problems(tmp_path, {"ecfr_dates": memory}, later, fetch, lambda var: copy)
    assert problems == [] and memory["behind"]["48"]["since"] == later.isoformat()
    # Read at most hourly: 30 minutes on, no request; the age still grows.
    n = len(calls)
    problems, _, memory = ch.ecfr_dates_problems(tmp_path, {"ecfr_dates": memory}, later + dt.timedelta(minutes=30),
                                                 fetch, lambda var: copy)
    assert len(calls) == n and problems == []
    much_later = later + dt.timedelta(hours=7)
    problems, _, memory = ch.ecfr_dates_problems(tmp_path, {"ecfr_dates": memory}, much_later, fetch, lambda var: copy)
    assert problems == ["ecfr copy: title [48] differs from ecfr.gov for 7 hours (latest_issue_date, up_to_date_as_of; "
                        "copy up to date as of 2026-12-18, ecfr.gov 2026-12-19): the hourly refresh is not catching up"]
    # Caught up: gone.
    copy[48] = dict(live["titles"][0])
    caught = much_later + dt.timedelta(hours=1)
    problems, _, memory = ch.ecfr_dates_problems(tmp_path, {"ecfr_dates": memory}, caught, fetch, lambda var: copy)
    assert problems == [] and memory["behind"] == {}
    # ecfr.gov unreachable: a warning, never a problem; importing: not compared.
    def down(url):
        raise OSError("timed out")
    problems, warnings, _ = ch.ecfr_dates_problems(tmp_path, {}, NOW, down, lambda var: copy)
    assert problems == [] and warnings[0].startswith("ecfr dates: not compared (OSError")
    live["meta"]["import_in_progress"] = True
    copy[48]["up_to_date_as_of"] = "2026-01-01"
    assert ch.ecfr_dates_problems(tmp_path, {}, NOW, fetch, lambda var: copy)[0] == []


def test_ecfr_copy_titles_reads_the_copy_read_only(tmp_path: Path) -> None:
    import sqlite3
    db = tmp_path / "ecfr-copy" / "db" / "ecfr.sqlite"
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE titles (number INTEGER PRIMARY KEY, json TEXT, hash TEXT)")
    con.execute("INSERT INTO titles VALUES (48, ?, 'h')", (json.dumps({"number": 48, "up_to_date_as_of": "2026-12-18"}),))
    con.commit()
    con.close()
    assert ch.ecfr_copy_titles(tmp_path) == {48: {"number": 48, "up_to_date_as_of": "2026-12-18"}}


def test_sam_api_key_expiry_alarms_30_days_ahead(tmp_path: Path, monkeypatch) -> None:
    # Wave 1 (group 9): the SAM.gov API key behind the entity (vendor) updates and the attachments job
    # expires on a set date and nothing on the origin server warned ahead. The date comes from the jobs'
    # status.json (key_expires, read from SAM_API_KEY_EXPIRES beside the key) or this check's environment.
    attachments, entities = tmp_path / "attachments.json", tmp_path / "entities.json"
    paths = (attachments, entities)
    assert ch.sam_key_problems(paths, NOW, env={}) == ([], [])  # neither job set up: silent
    attachments.write_text(json.dumps({"ok": True, "key_expires": None}))
    problems, warnings = ch.sam_key_problems(paths, NOW, env={})
    assert problems == [] and "expiry unknown" in warnings[0]
    attachments.write_text(json.dumps({"ok": True, "key_expires": "2027-02-28"}))
    assert ch.sam_key_problems(paths, NOW, env={}) == ([], [])  # 71 days left
    jan29 = dt.datetime(2027, 1, 29, 12, 0, tzinfo=dt.timezone.utc)
    [problem], _ = ch.sam_key_problems(paths, jan29, env={})
    assert problem.startswith("SAM.gov API key expires 2027-02-28 (in 30 days): entity (vendor) updates and SAM attachments")
    assert ch.sam_key_problems(paths, jan29 - dt.timedelta(days=1), env={}) == ([], [])
    # One problem key while the days count down: it alerts once, then rides the reminders.
    assert ch.problem_key(problem) == ch.problem_key(ch.sam_key_problems(paths, jan29 + dt.timedelta(days=10), env={})[0][0])
    # The earliest date of the two jobs counts; the check's own environment overrides both.
    entities.write_text(json.dumps({"ok": True, "key_expires": "2027-01-31"}))
    assert "expires 2027-01-31 (in 2 days)" in ch.sam_key_problems(paths, jan29, env={})[0][0]
    assert ch.sam_key_problems(paths, jan29, env={"SAM_API_KEY_EXPIRES": "2027-06-30"}) == ([], [])
    [expired], _ = ch.sam_key_problems(paths, dt.datetime(2027, 3, 1, tzinfo=dt.timezone.utc), env={})
    assert expired.startswith("SAM.gov API key expired 2027-01-31")
    # collect() runs it.
    monkeypatch.setattr(ch, "container_health", lambda service: {})
    monkeypatch.setattr(ch, "run", lambda cmd: "")
    monkeypatch.setattr(ch, "VAR", tmp_path / "var")
    monkeypatch.setattr(ch, "ATTACHMENTS_STATUS", attachments)
    monkeypatch.setattr(ch, "ENTITIES_STATUS", entities)
    monkeypatch.setattr(ch, "UPDATE_STAMP", tmp_path / "last-ok-run")
    monkeypatch.delenv("SAM_API_KEY_EXPIRES", raising=False)
    problems, _, _ = ch.collect({}, jan29)
    assert any(p.startswith("SAM.gov API key expires 2027-01-31") for p in problems), problems
