#!/usr/bin/env python3
"""Alarm for the origin server's local copies, run by origin-copy-check.timer.

The hosted health check (scripts/check_hosted_health.py) only sees what the
Workers serve, so a copy that quietly stops refreshing, or a sync unit stuck in
"failed", goes unnoticed there: the copy keeps answering with older data. This
check runs on the origin server itself and looks for:

- any failed systemd unit named *copy*, *sync*, sam-history* or mcp-origin-update*,
  with how it failed (Result and exit status), so a second failure of the same
  unit for another reason alerts again
- a copy whose data is more than MAX_AGE_DAYS old: data_date from /health for
  the USAspending copy; the last successful refresh
  (last-ok stamp written by copy-sync.sh / ecfr-copy-sync.sh) for the eCFR
  and Acquisition.gov copies
- eCFR saved lists (find_recent_changes, get_corrections): the last-ok-lists
  stamp ecfr-copy-sync.sh writes after a successful lists run older than
  ECFR_LISTS_MAX_AGE_HOURS, the age past which the server quietly sends both
  tools to eCFR live (a missing stamp is a warning)
- a DISABLED file in any copy's data directory (every request passes through)
- USAspending copy: hot_error set, or its warm lists failed
- SAM.gov archive: pin_error set, pinned_bytes 0, warmer error, or warmer or
  pinner stopped (no new run for WARMER_STALL_MINUTES); its newest daily file
  (file_date) more than SAM_ARCHIVE_MAX_AGE_DAYS old
- USAspending copy answers, from the USAspending server's /health copy counters
  since the last check: errors, timeouts and error passes (the copy failed and
  the live API answered) or passes taking over most calls
- SAM attachments job (sam-attachments-sync.service): status.json ok:false, or
  no run for ATTACHMENTS_MAX_RUN_AGE_HOURS
- mcp-origin-update: its success stamp ($ROOT/.applied-config/last-ok-run, rewritten by every run that exits 0 or 3) older than
  UPDATE_STALE_MINUTES (a hung or failing updater stops all deploys); a missing
  stamp is a warning

Warnings are printed and included in an alert email, but never send one alone.

It reads aggregate status only (no request records, no addresses). When a
problem appears it emails at once (a problem is new when its text differs from
last run's ignoring numbers, except numbers in [brackets], such as an exit status), then every REMIND_HOURS while anything is
still wrong. It never emails a recovery or all-clear (failures only). Email goes through
Resend, configured by RESEND_API_KEY, ALERT_FROM and ALERT_TO in the unit's
EnvironmentFile. Usage: copy-health.py [--dry-run] [--json]
"""
from __future__ import annotations

import datetime as dt
import fnmatch
import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(os.environ.get("MCP_ORIGIN_ROOT", "/opt/mcp-origin"))
VAR = Path(os.environ.get("COPY_CHECK_VAR", "/var/lib"))
STATE = Path(os.environ.get("COPY_CHECK_STATE", "/var/lib/origin-copy-check/state.json"))
MAX_AGE_DAYS = 2
REMIND_HOURS = 12
WARMER_STALL_MINUTES = 30
# The archive loads SAM's daily file every two hours; a file date covers its whole day, so with 1
# the 18th's file must be followed by the 19th's before the 20th 00:00 UTC.
SAM_ARCHIVE_MAX_AGE_DAYS = 1
# Copy answers between two checks: alarm when at least COPY_BAD_MIN calls failed on the copy
# (error, timeout, or a pass whose reason starts with "error") and they are COPY_BAD_SHARE of all
# calls; or when passes are COPY_PASS_SHARE of at least COPY_PASS_MIN calls.
COPY_BAD_MIN = 5
COPY_BAD_SHARE = 0.2
COPY_PASS_MIN = 20
COPY_PASS_SHARE = 0.9
ATTACHMENTS_STATUS = Path(os.environ.get("SAM_ATTACHMENTS_STATUS", str(VAR / "sam-attachments" / "status.json")))
ATTACHMENTS_MAX_RUN_AGE_HOURS = 9  # runs every 4 hours
UPDATE_STAMP = Path(os.environ.get("UPDATE_OK_STAMP", str(ROOT / ".applied-config" / "last-ok-run")))
UPDATE_STALE_MINUTES = 60  # mcp-origin-update runs every minute
UNIT_PATTERNS = ("*copy*", "*sync*", "sam-history*", "mcp-origin-update*")
# Copies refreshed by copy-sync@ / ecfr-copy-sync@: data dir -> success stamp.
STAMPED = {
    "ecfr": ("ecfr-copy", "last-ok-refresh", "last-refresh.json"),
    "acquisition-gov": ("acquisition-gov-copy", "last-ok", "last-refresh.json"),
}
DATA_DIRS = ("usaspending-copy", "ecfr-copy", "acquisition-gov-copy")
# The eCFR server answers from saved lists younger than this (deploy/ecfr/src/lists.ts LISTS_MAX_AGE_HOURS).
ECFR_LISTS_MAX_AGE_HOURS = 26


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def parse_time(value: str) -> dt.datetime:
    if len(value) == 10:
        return dt.datetime.fromisoformat(value).replace(tzinfo=dt.timezone.utc)
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def age_days(value: str | None, now: dt.datetime) -> float | None:
    if not value:
        return None
    try:
        when = parse_time(value)
    except ValueError:
        return None
    if len(value) == 10:  # a data date covers that whole day
        when += dt.timedelta(days=1)
    return (now - when).total_seconds() / 86400


def failed_units(listing: str) -> list[str]:
    """Names from `systemctl list-units --failed --plain --no-legend` matching UNIT_PATTERNS."""
    names = []
    for line in listing.splitlines():
        parts = line.split()
        if parts and parts[0] == "●":
            parts = parts[1:]
        if parts and any(fnmatch.fnmatch(parts[0], p) for p in UNIT_PATTERNS):
            names.append(parts[0])
    return names


def unit_causes(names: list[str]) -> list[str]:
    """'unit X failed [Result status=N]' for each failed unit, so the cause is part of the problem."""
    out = []
    for name in names:
        try:
            props = dict(line.split("=", 1) for line in run(
                ["systemctl", "show", "-p", "Result", "-p", "ExecMainStatus", name]).splitlines() if "=" in line)
            out.append(f"unit {name} failed [{props.get('Result', '?')} status={props.get('ExecMainStatus', '?')}]")
        except Exception:  # noqa: BLE001 - the failure itself is the news
            out.append(f"unit {name} failed")
    return out


def stale(label: str, date: str | None, now: dt.datetime, max_days: float = MAX_AGE_DAYS) -> str | None:
    days = age_days(date, now)
    if days is None:
        return f"{label}: no data date"
    if days > max_days:
        return f"{label}: data from {date}, {days:.1f} days old"
    return None


def usaspending_problems(health: dict, now: dt.datetime) -> list[str]:
    out = [stale("usaspending-copy", health.get("data_date"), now)]
    if health.get("disabled"):
        out.append("usaspending-copy: disabled (DISABLED file), every request passes through")
    if health.get("hot_error"):
        out.append(f"usaspending-copy: hot_error {health['hot_error']}")
    warm = health.get("warm") or {}
    if warm.get("state") == "failed" or warm.get("error"):
        out.append(f"usaspending-copy: warm lists failed ({warm.get('error')})")
    return [p for p in out if p]


def sam_history_problems(health: dict, previous: dict, now: dt.datetime) -> tuple[list[str], dict]:
    """Problems, and what to remember for the next run's warmer-stall check."""
    out = []
    pinner = health.get("pinner") or {}
    pin_error = health.get("pin_error") or pinner.get("pin_error")
    if pin_error:
        out.append(f"sam-history: pin_error {pin_error}")
    if not health.get("pinned_bytes"):
        out.append("sam-history: pinned_bytes 0 (search index not pinned in memory)")
    warmer = health.get("warmer") or {}
    if warmer.get("last_error"):
        out.append(f"sam-history: warmer error {warmer['last_error']}")
    pin_age = age_days(pinner.get("last_pin_at"), now)
    if pin_age is not None and pin_age * 1440 > WARMER_STALL_MINUTES:
        out.append(f"sam-history: pinner stopped (last pin {pinner['last_pin_at']})")
    seen = {"release_sha": health.get("release_sha"), "runs": warmer.get("runs"),
            "since": now.isoformat()}
    prev = previous.get("sam_warmer") or {}
    if (prev.get("release_sha") == seen["release_sha"] and prev.get("runs") == seen["runs"]
            and seen["runs"] is not None):
        seen["since"] = prev.get("since", seen["since"])  # unchanged: keep when it last moved
        if (now - parse_time(seen["since"])).total_seconds() > WARMER_STALL_MINUTES * 60:
            out.append(f"sam-history: warmer stopped (no run since {seen['since']})")
    archive = stale("sam-history archive", health.get("file_date"), now, SAM_ARCHIVE_MAX_AGE_DAYS)
    if archive:
        out.append(archive + (f" (loaded {health['loaded_at']})" if health.get("loaded_at") else ""))
    return out, seen


COPY_COUNTERS = ("answered", "passed", "timeout", "error", "error_passes")


def copy_totals(copy: dict) -> dict:
    """Sum the USAspending server's per-tool copy counters."""
    totals = dict.fromkeys(COPY_COUNTERS, 0)
    for counts in (copy.get("counts") or {}).values():
        for key in COPY_COUNTERS[:-1]:
            totals[key] += int(counts.get(key) or 0)
        totals["error_passes"] += sum(int(n or 0) for reason, n in (counts.get("pass_reasons") or {}).items()
                                      if str(reason).startswith("error"))
    return totals


def usaspending_copy_counter_problems(health: dict, previous: dict) -> tuple[list[str], list[str], dict]:
    """(problems, warnings, memory) from the copy counters since the previous check."""
    copy = health.get("copy")
    if not isinstance(copy, dict):
        return [], ["usaspending: copy not configured (no copy counters in /health); every call goes live"], {}
    if copy.get("mode") == "off":
        return [], ["usaspending: copy mode off; every call goes live"], {}
    totals = copy_totals(copy)
    seen = {"release_sha": health.get("release_sha"), "totals": totals}
    prev = previous.get("usaspending_copy") or {}
    if not prev:
        return [], [], seen  # first check: counters since the server started are no measure of now
    before = prev.get("totals") or {}
    if prev.get("release_sha") != seen["release_sha"] or any(totals[k] < int(before.get(k) or 0) for k in totals):
        before = {}  # restarted: the counters began again at zero
    delta = {k: totals[k] - int(before.get(k) or 0) for k in totals}
    calls = delta["answered"] + delta["passed"] + delta["timeout"] + delta["error"]
    bad = delta["timeout"] + delta["error"] + delta["error_passes"]
    out = []
    if calls and bad >= COPY_BAD_MIN and bad / calls >= COPY_BAD_SHARE:
        out.append(f"usaspending-copy: {bad} of {calls} copy calls failed since the last check "
                   f"({delta['error']} errors, {delta['timeout']} timeouts, {delta['error_passes']} error passes); "
                   "the live API answered them")
    elif calls >= COPY_PASS_MIN and delta["passed"] / calls >= COPY_PASS_SHARE:
        out.append(f"usaspending-copy: passed {delta['passed']} of {calls} calls to the live API since the last check")
    return out, [], seen


def attachments_problems(path: Path, now: dt.datetime) -> tuple[list[str], list[str]]:
    """(problems, warnings) from the SAM attachments job's status.json."""
    if not path.exists():
        return [], [f"sam-attachments: {path} not found (job not moved to sam-attachments-sync.timer yet?)"]
    try:
        status = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        return [f"sam-attachments: status.json unreadable ({type(e).__name__})"], []
    out = []
    if not status.get("ok"):
        # Each problem up to its first "(": the detail in brackets varies from run to run.
        causes = [c.split(" (", 1)[0] for c in str(status.get("last_error") or "no error given").split("; ")]
        out.append(f"sam-attachments: status ok:false: {'; '.join(causes)[:200]}")
    days = age_days(status.get("last_run_at"), now)
    if days is None:
        out.append("sam-attachments: status.json has no last_run_at")
    elif days * 24 > ATTACHMENTS_MAX_RUN_AGE_HOURS:
        out.append(f"sam-attachments: last run {status['last_run_at'][:16]}Z, {days * 24:.0f} hours ago")
    return out, []


def updater_problems(stamp: Path, now: dt.datetime) -> tuple[list[str], list[str]]:
    """(problems, warnings) from the stamp mcp-origin-update writes after each successful run."""
    try:
        when = dt.datetime.fromtimestamp(stamp.stat().st_mtime, dt.timezone.utc)
    except FileNotFoundError:
        return [], [f"mcp-origin-update: no success stamp at {stamp} yet"]
    except OSError as e:
        return [f"mcp-origin-update: success stamp unreadable ({type(e).__name__})"], []
    minutes = (now - when).total_seconds() / 60
    if minutes > UPDATE_STALE_MINUTES:
        return [f"mcp-origin-update: last successful run {when:%Y-%m-%d %H:%M}Z, {minutes:.0f} minutes ago "
                "(hung or failing: releases and config changes are not deployed)"], []
    # Exit 3 ("needs a look") counts as success for the unit, so what needs a
    # look is only in the attention file next to the stamp.
    attention = stamp.with_name("attention")
    try:
        lines = [line.strip() for line in attention.read_text(encoding="utf-8").splitlines() if line.strip()]
    except FileNotFoundError:
        return [], []
    except OSError as e:
        return [f"mcp-origin-update: attention file unreadable ({type(e).__name__})"], []
    return [f"mcp-origin-update needs a look: {line[:200]}" for line in lines[:10]], []


def stamped_problems(var: Path, now: dt.datetime) -> list[str]:
    out = []
    for slug, (data_dir, stamp, fallback) in STAMPED.items():
        base = var / data_dir
        if not base.is_dir():
            continue
        when = None
        if (base / stamp).exists():
            when = (base / stamp).stat().st_mtime
        elif (base / fallback).exists():  # before the first run that writes the stamp
            try:
                json.loads((base / fallback).read_text())
                when = (base / fallback).stat().st_mtime
            except (OSError, ValueError):
                when = None
        if when is None:
            out.append(f"{slug} copy: no successful refresh recorded")
            continue
        last = dt.datetime.fromtimestamp(when, dt.timezone.utc)
        days = (now - last).total_seconds() / 86400
        if days > MAX_AGE_DAYS:
            out.append(f"{slug} copy: last successful refresh {last:%Y-%m-%d %H:%M}Z, {days:.1f} days ago")
    return out


def ecfr_lists_problems(var: Path, now: dt.datetime) -> tuple[list[str], list[str]]:
    """(problems, warnings) from the stamp a successful eCFR lists run writes."""
    base = var / "ecfr-copy"
    if not base.is_dir():
        return [], []
    try:
        when = dt.datetime.fromtimestamp((base / "last-ok-lists").stat().st_mtime, dt.timezone.utc)
    except FileNotFoundError:
        return [], ["ecfr saved lists: no successful lists run recorded yet"]
    except OSError as e:
        return [f"ecfr saved lists: success stamp unreadable ({type(e).__name__})"], []
    hours = (now - when).total_seconds() / 3600
    if hours > ECFR_LISTS_MAX_AGE_HOURS:
        return [f"ecfr saved lists: last successful lists run {when:%Y-%m-%d %H:%M}Z, {hours:.0f} hours ago "
                "(find_recent_changes and get_corrections are going to eCFR live)"], []
    return [], []


def disabled_files(var: Path) -> list[str]:
    return [f"{d}: DISABLED file present" for d in DATA_DIRS if (var / d / "DISABLED").exists()]


def run(cmd: list[str]) -> str:
    return subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=60).stdout


def container_health(service: str) -> dict:
    """/health of a compose service, read inside its container (the copies sit on internal networks)."""
    cid = run(["docker", "compose", "-f", str(ROOT / "compose.yaml"), "ps", "-q", service]).strip()
    if not cid:
        raise RuntimeError("container not running")
    body = run(["docker", "exec", cid, "python", "-c",
                "import urllib.request; print(urllib.request.urlopen("
                "'http://127.0.0.1:8080/health', timeout=10).read().decode())"])
    return json.loads(body)


def collect(previous: dict, now: dt.datetime) -> tuple[list[str], dict, list[str]]:
    """(problems, memory for the next run, warnings)."""
    problems: list[str] = []
    warnings: list[str] = []
    try:
        listing = run(["systemctl", "list-units", "--failed", "--all", "--plain", "--no-legend", "--no-pager"])
        problems += unit_causes(failed_units(listing))
    except Exception as e:  # noqa: BLE001 - report the check's own failure as a problem
        problems.append(f"could not list failed units: {type(e).__name__}")
    memory: dict = {}
    checks = {
        "usaspending-copy": lambda h: usaspending_problems(h, now),
    }
    for service, judge in checks.items():
        try:
            problems += judge(container_health(service))
        except Exception as e:  # noqa: BLE001
            problems.append(f"{service}: /health unreadable ({type(e).__name__}: {str(e)[:120]})")
    try:
        sam, memory["sam_warmer"] = sam_history_problems(container_health("sam-history"), previous, now)
        problems += sam
    except Exception as e:  # noqa: BLE001
        problems.append(f"sam-history: /health unreadable ({type(e).__name__}: {str(e)[:120]})")
    try:
        copy_problems, copy_warnings, memory["usaspending_copy"] = usaspending_copy_counter_problems(
            container_health("usaspending"), previous)
        problems += copy_problems
        warnings += copy_warnings
    except Exception as e:  # noqa: BLE001
        problems.append(f"usaspending: /health unreadable ({type(e).__name__}: {str(e)[:120]})")
    problems += stamped_problems(VAR, now)
    problems += disabled_files(VAR)
    for found, warned in (attachments_problems(ATTACHMENTS_STATUS, now), updater_problems(UPDATE_STAMP, now),
                          ecfr_lists_problems(VAR, now)):
        problems += found
        warnings += warned
    return problems, memory, warnings


def problem_key(problem: str) -> str:
    """The problem without its numbers, so a growing age or a new date is not a new problem.

    Numbers in [brackets] stay: they say how something failed (an exit status), so the same
    unit failing for another reason is a new problem and alerts again."""
    return "".join(part if part.startswith("[") else re.sub(r"\d", "", part)
                   for part in re.split(r"(\[[^\]]*\])", problem))


def decide(problems: list[str], state: dict, now: dt.datetime) -> str | None:
    """'alert', 'remind', 'recovered' or None, given last run's state."""
    before = {problem_key(p) for p in state.get("problems", [])}
    if problems:
        if {problem_key(p) for p in problems} - before:
            return "alert"
        last = state.get("alerted_at")
        if not last or (now - parse_time(last)).total_seconds() >= REMIND_HOURS * 3600:
            return "remind"
        return None
    # Failures only: no recovery or all-clear email. Clearing alerted_at lets the next problem alert at once.
    return "cleared" if before and state.get("alerted_at") else None


def email(subject: str, text: str) -> None:
    key, sender, to = (os.environ.get(k, "") for k in ("RESEND_API_KEY", "ALERT_FROM", "ALERT_TO"))
    if not (key and sender and to):
        raise RuntimeError("RESEND_API_KEY, ALERT_FROM and ALERT_TO must be set")
    payload = {"from": sender, "to": [a.strip() for a in to.split(",") if a.strip()],
               "subject": subject, "text": text}
    req = urllib.request.Request("https://api.resend.com/emails", data=json.dumps(payload).encode(),
                                 method="POST", headers={"Authorization": "Bearer " + key,
                                                         "Content-Type": "application/json",
                                                         "User-Agent": "origin-copy-check"})
    urllib.request.urlopen(req, timeout=30).close()


def main(argv: list[str]) -> int:
    now = now_utc()
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    problems, memory, warnings = collect(state, now)
    if "--json" in argv:
        print(json.dumps({"checked_at": now.isoformat(), "problems": problems, "warnings": warnings}, indent=2))
    else:
        print("\n".join(problems) if problems else "origin copies: all ok")
        for w in warnings:
            print(f"warning: {w}")
    action = decide(problems, state, now)
    status = 0
    if action == "cleared" and "--dry-run" not in argv:
        state["alerted_at"] = None
        action = None
    if action and "--dry-run" not in argv:
        if action == "recovered":
            subject, body = "Origin copies recovered", "Every origin copy check passes again."
        else:
            n = len(problems)
            subject = f"Origin copies: {problems[0]}" + (f" (+{n - 1} more)" if n > 1 else "")
            body = ("Problems on the origin server's local copies:\n\n" + "\n".join(f"- {p}" for p in problems)
                    + ("\n\nWarnings:\n\n" + "\n".join(f"- {w}" for w in warnings) if warnings else "")
                    + "\n\nCheck: systemctl --failed; journalctl -u <unit>; systemctl reset-failed <unit> "
                      "after fixing, then start it once.")
        try:
            email(subject, body)
            print(f"emailed: {subject}")
            state["alerted_at"] = now.isoformat() if action != "recovered" else None
        except Exception as e:  # noqa: BLE001 - leave state so the next run tries again
            print(f"alert email failed: {type(e).__name__}: {e}", file=sys.stderr)
            status = 1
            problems = list(state.get("problems", []))  # resend the alert next run
    if "--dry-run" not in argv:
        state.update(memory)
        state["problems"] = problems
        state["checked_at"] = now.isoformat()
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(STATE)
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
