from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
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


def test_attachments_status(tmp_path: Path) -> None:
    status = tmp_path / "status.json"
    problems, warnings = ch.attachments_problems(status, NOW)
    assert problems == [] and "not found" in warnings[0]
    status.write_text(json.dumps({"ok": True, "last_run_at": "2026-12-18T20:30:00+00:00"}))
    assert ch.attachments_problems(status, NOW) == ([], [])
    status.write_text(json.dumps({
        "ok": False, "last_run_at": "2026-12-18T12:30:00+00:00",
        "last_error": "processed 1206 changed notices but uploaded 0 (s3_head_http_403=900); "
                      "newest extracted posted_date 2026-12-16 is 2.0 days behind (limit 1)"}))
    problems, _ = ch.attachments_problems(status, NOW)
    assert problems == [
        "sam-attachments: status ok:false: processed 1206 changed notices but uploaded 0; "
        "newest extracted posted_date 2026-12-16 is 2.0 days behind",
        "sam-attachments: last run 2026-12-18T12:30Z, 12 hours ago"]
    status.write_text("{")
    assert ch.attachments_problems(status, NOW)[0] == ["sam-attachments: status.json unreadable (JSONDecodeError)"]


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


def test_main_mails_warnings_only_with_a_problem(monkeypatch, tmp_path: Path, capsys) -> None:
    sent = []
    monkeypatch.setattr(ch, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(ch, "email", lambda subject, body: sent.append((subject, body)))
    monkeypatch.setattr(ch, "collect", lambda prev, now: ([], {}, ["mcp-origin-update: no success stamp"]))
    assert ch.main([]) == 0 and sent == []
    assert "warning: mcp-origin-update: no success stamp" in capsys.readouterr().out
    monkeypatch.setattr(ch, "collect", lambda prev, now: (["unit x.service failed [exit-code status=1]"], {},
                                                          ["mcp-origin-update: no success stamp"]))
    assert ch.main([]) == 0
    assert sent[0][0] == "Origin copies: unit x.service failed [exit-code status=1]"
    assert "Warnings:\n\n- mcp-origin-update: no success stamp" in sent[0][1]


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
