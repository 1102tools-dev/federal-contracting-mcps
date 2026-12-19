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


def test_federal_register_health() -> None:
    assert ch.federal_register_problems({"data_date": "2026-12-18", "disabled": False}, NOW) == []
    assert len(ch.federal_register_problems({"data_date": "2026-12-01", "disabled": True}, NOW)) == 2


def test_federal_register_judged_by_last_refresh_not_newest_issue() -> None:
    # Holiday weekend: newest issue Thu 12-24, checked Sun 12-27; refreshes keep succeeding.
    sunday = dt.datetime(2026, 12, 27, 12, 0, tzinfo=dt.timezone.utc)
    ok = {"data_date": "2026-12-24", "refreshed_at": "2026-12-27T11:26:00Z", "disabled": False}
    assert ch.federal_register_problems(ok, sunday) == []
    stuck = {"data_date": "2026-12-24", "refreshed_at": "2026-12-26T20:00:00Z", "disabled": False}
    problems = ch.federal_register_problems(stuck, sunday)
    assert len(problems) == 1 and "16 hours ago" in problems[0]


def _sam(runs: int, pinned: int = 100, pin_at: str = "2026-12-19T00:55:00Z", **extra) -> dict:
    return {"release_sha": "abc", "pinned_bytes": pinned, "pin_error": None,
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
    for d in ("ecfr-copy", "gsa-perdiem-copy", "bls-oews-copy", "acquisition-gov-copy"):
        (tmp_path / d).mkdir()
    (tmp_path / "ecfr-copy" / "last-ok-refresh").touch()
    (tmp_path / "gsa-perdiem-copy" / "last-ok").touch()
    old = (now - dt.timedelta(days=3)).timestamp()
    os.utime(tmp_path / "gsa-perdiem-copy" / "last-ok", (old, old))
    # No stamp yet: a valid last-refresh.json counts; an empty one (a run died) does not.
    (tmp_path / "bls-oews-copy" / "last-refresh.json").write_text(json.dumps({"status": "unchanged"}))
    (tmp_path / "acquisition-gov-copy" / "last-refresh.json").write_text("")
    problems = ch.stamped_problems(tmp_path, now)
    assert len(problems) == 2
    assert problems[0].startswith("gsa-perdiem copy: last successful refresh")
    assert problems[1] == "acquisition-gov copy: no successful refresh recorded"
    (tmp_path / "ecfr-copy" / "DISABLED").touch()
    assert ch.disabled_files(tmp_path) == ["ecfr-copy: DISABLED file present"]


def test_decide_alerts_on_new_problems_reminds_and_recovers() -> None:
    p = ["usaspending-copy: data from 2026-12-10, 8.0 days old"]
    assert ch.decide(p, {}, NOW) == "alert"
    state = {"problems": p, "alerted_at": NOW.isoformat()}
    # Same problem, older: not a new alert until the reminder is due.
    aged = ["usaspending-copy: data from 2026-12-10, 8.1 days old"]
    assert ch.decide(aged, state, NOW + dt.timedelta(hours=1)) is None
    assert ch.decide(aged, state, NOW + dt.timedelta(hours=13)) == "remind"
    assert ch.decide(aged + ["unit copy-sync@bls-oews.service failed"], state, NOW) == "alert"
    assert ch.decide([], state, NOW) == "recovered"
    assert ch.decide([], {"problems": []}, NOW) is None
