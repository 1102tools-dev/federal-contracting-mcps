#!/usr/bin/env python3
"""Alarm for the origin server's local copies, run by origin-copy-check.timer.

The hosted health check (scripts/check_hosted_health.py) only sees what the
Workers serve, so a copy that quietly stops refreshing, or a sync unit stuck in
"failed", goes unnoticed there: the copy keeps answering with older data. This
check runs on the origin server itself and looks for:

- any failed systemd unit named *copy*, *sync*, sam-history* or mcp-origin-update*
- a copy whose data is more than MAX_AGE_DAYS old: data_date from /health for
  the USAspending copy; refreshed_at (the last successful refresh) for the
  Federal Register copy, older than FR_MAX_REFRESH_HOURS (its newest issue date
  would false-alarm over holiday weekends, when no issue appears for 3-4 days);
  the last successful refresh
  (last-ok stamp written by copy-sync.sh / ecfr-copy-sync.sh) for the eCFR,
  GSA Per Diem, BLS OEWS and Acquisition.gov copies
- a DISABLED file in any copy's data directory (every request passes through)
- USAspending copy: hot_error set, or its warm lists failed
- SAM.gov archive: pin_error set, pinned_bytes 0, warmer error, or warmer or
  pinner stopped (no new run for WARMER_STALL_MINUTES)

It reads aggregate status only (no request records, no addresses). When a
problem appears it emails at once, then every REMIND_HOURS while anything is
still wrong, and once more when everything has recovered. Email goes through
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
# The Federal Register copy refreshes hourly; the nightly full run can hold the
# writer lock (refreshes skip) for a few hours, and its server answers from the
# copy for recent dates only while refreshed_at is under 3 hours old.
FR_MAX_REFRESH_HOURS = 12
UNIT_PATTERNS = ("*copy*", "*sync*", "sam-history*", "mcp-origin-update*")
# Copies refreshed by copy-sync@ / ecfr-copy-sync@: data dir -> success stamp.
STAMPED = {
    "ecfr": ("ecfr-copy", "last-ok-refresh", "last-refresh.json"),
    "gsa-perdiem": ("gsa-perdiem-copy", "last-ok", "last-refresh.json"),
    "bls-oews": ("bls-oews-copy", "last-ok", "last-refresh.json"),
    "acquisition-gov": ("acquisition-gov-copy", "last-ok", "last-refresh.json"),
}
DATA_DIRS = ("usaspending-copy", "federal-register-copy", "ecfr-copy", "gsa-perdiem-copy",
             "bls-oews-copy", "acquisition-gov-copy")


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


def stale(label: str, date: str | None, now: dt.datetime) -> str | None:
    days = age_days(date, now)
    if days is None:
        return f"{label}: no data date"
    if days > MAX_AGE_DAYS:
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


def federal_register_problems(health: dict, now: dt.datetime) -> list[str]:
    refreshed = health.get("refreshed_at")
    days = age_days(refreshed, now) if refreshed else None
    if days is None:  # an older copy without refreshed_at: judge by its newest issue
        out = [stale("federal-register-copy", health.get("data_date"), now)]
    elif days * 24 > FR_MAX_REFRESH_HOURS:
        out = [f"federal-register-copy: last successful refresh {refreshed}, {days * 24:.0f} hours ago"]
    else:
        out = []
    if health.get("disabled"):
        out.append("federal-register-copy: disabled (DISABLED file), every request passes through")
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
    return out, seen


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


def collect(previous: dict, now: dt.datetime) -> tuple[list[str], dict]:
    problems: list[str] = []
    try:
        listing = run(["systemctl", "list-units", "--failed", "--all", "--plain", "--no-legend", "--no-pager"])
        problems += [f"unit {u} failed" for u in failed_units(listing)]
    except Exception as e:  # noqa: BLE001 - report the check's own failure as a problem
        problems.append(f"could not list failed units: {type(e).__name__}")
    memory: dict = {}
    checks = {
        "usaspending-copy": lambda h: usaspending_problems(h, now),
        "federal-register-copy": lambda h: federal_register_problems(h, now),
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
    problems += stamped_problems(VAR, now)
    problems += disabled_files(VAR)
    return problems, memory


def problem_key(problem: str) -> str:
    """The problem without its numbers, so a growing age or a new date is not a new problem."""
    return re.sub(r"\d", "", problem)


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
    return "recovered" if before and state.get("alerted_at") else None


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
    problems, memory = collect(state, now)
    if "--json" in argv:
        print(json.dumps({"checked_at": now.isoformat(), "problems": problems}, indent=2))
    else:
        print("\n".join(problems) if problems else "origin copies: all ok")
    action = decide(problems, state, now)
    status = 0
    if action and "--dry-run" not in argv:
        if action == "recovered":
            subject, body = "Origin copies recovered", "Every origin copy check passes again."
        else:
            n = len(problems)
            subject = f"Origin copies: {problems[0]}" + (f" (+{n - 1} more)" if n > 1 else "")
            body = ("Problems on the origin server's local copies:\n\n" + "\n".join(f"- {p}" for p in problems)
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
