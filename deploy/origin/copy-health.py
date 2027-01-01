#!/usr/bin/env python3
"""Alarm for the origin server's local copies, run by origin-copy-check.timer.

The hosted health check (scripts/check_hosted_health.py) only sees what the
Workers serve, so a copy that quietly stops refreshing, or a sync unit stuck in
"failed", goes unnoticed there: the copy keeps answering with older data. This
check runs on the origin server itself and looks for:

- any failed systemd unit named *copy*, *sync*, usaspending-* (the copy's
  ref-*, compare, subawards and File C jobs), sam-history* or mcp-origin-update*,
  with how it failed (Result and exit status), so a second failure of the same
  unit for another reason alerts again
- USAspending copy compare (usaspending-copy-compare, compare_live.py): each
  mismatch its last run wrote to compare-last.json is its own problem, so a new
  mismatch alerts even while known ones are still open; checks that could not
  run (copy errors, the copy restarted mid-run) are a problem too
- a copy whose data is more than MAX_AGE_DAYS old: data_date from /health for
  the USAspending copy; the last successful refresh
  (last-ok stamp written by copy-sync.sh / ecfr-copy-sync.sh) for the eCFR
  copy (ECFR_REFRESH_MAX_AGE_HOURS: it runs hourly, and a refresh skipped
  because another eCFR command holds the lock exits 0 without the stamp) and
  the Acquisition.gov copy; the eCFR daily verify's stamp
  (ECFR_VERIFY_MAX_AGE_HOURS)
- eCFR copy against ecfr.gov: each title whose dates in the copy's titles table
  differ from ecfr.gov's titles.json for more than ECFR_BEHIND_HOURS (read at
  most hourly; skipped while eCFR imports; ecfr.gov unreachable is a warning)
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
- SAM attachment search index, from the same status.json: last updated more than
  ATTACHMENTS_INDEX_MAX_BEHIND_HOURS before the job's last run with notices still to
  index, not there to be searched (missing, unreadable or not built yet), or with no update time
- SAM entity copy (sam-entities-sync.service), once set up: status.json ok:false, no
  successful run for ENTITIES_MAX_RUN_AGE_HOURS, entity updates more than
  ENTITIES_MAX_UPDATE_AGE_DAYS behind, or an exclusions file older than
  EXCLUSIONS_MAX_FILE_AGE_DAYS
- Grants.gov copy, once loaded: its daily file (meta file_date) more than
  GRANTS_GOV_MAX_FILE_AGE_DAYS old, or its D1 backup (d1-status.json, written by
  load_grants_gov.py) more than GRANTS_GOV_D1_MAX_LAG_DAYS behind it
- Grants.gov attachments job (grants-gov-attachments-sync.service), after its first run:
  status.json ok:false (a run still going is given GRANTS_GOV_ATTACHMENTS_RUN_HOURS), no good run
  for GRANTS_GOV_ATTACHMENTS_MAX_AGE_HOURS, or one opportunity that failed
  GRANTS_GOV_ATTACHMENTS_FAILING_RUNS runs in a row; or its D1 backup (d1-status.json, written by the same
  job) not brought up to date by its last run, or more than GRANTS_GOV_ATTACHMENTS_D1_MAX_LAG_HOURS behind the
  texts served here. Its daily comparison with the copies on Cloudflare
  (grants-gov-attachments-copy-check.service) shows here as a failed unit
- SAM.gov API key (shared by the entity updates and the attachments job): expiring within
  SAM_KEY_WARN_DAYS days, or expired. The date is SAM_API_KEY_EXPIRES from this check's
  environment, else key_expires from either job's status.json (each reads it from the
  key's env file); none known is a warning
- mcp-origin-update: its success stamp ($ROOT/.applied-config/last-ok-run, rewritten by every run that exits 0 or 3) older than
  UPDATE_STALE_MINUTES (a hung or failing updater stops all deploys); a missing
  stamp is a warning

Warnings are printed, never emailed.
A /health that cannot be read is a warning the first time and a problem only when
it is still unreadable UNREADABLE_GRACE_MINUTES later: a deploy recreating a
container makes it unreadable for a minute or two.

It reads aggregate status only (no request records, no addresses). When a
problem appears it emails at once (a problem is new when its text, ignoring
numbers except numbers in [brackets] such as an exit status, was not seen in the
last REMIND_HOURS, so a problem that comes and goes does not alert each time it
comes back), then every REMIND_HOURS while anything is still wrong ("Still
broken"). It never emails a recovery or all-clear (failures only). The email
(alert_email.py) has one card per part of the service (AREAS), new ones first,
with the raw problem lines under it. Email goes through Resend, configured by RESEND_API_KEY, ALERT_FROM and ALERT_TO in the unit's
EnvironmentFile. Usage: copy-health.py [--dry-run] [--json]
"""
from __future__ import annotations

import contextlib
import datetime as dt
import fnmatch
import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import alert_email  # noqa: E402 - beside this script; python -I leaves its folder off the path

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
ATTACHMENTS_INDEX_MAX_BEHIND_HOURS = 24  # each run ends by updating the search index
ENTITIES_STATUS = Path(os.environ.get("SAM_ENTITIES_STATUS", str(VAR / "sam-entities" / "status.json")))
ENTITIES_MAX_RUN_AGE_HOURS = 7  # runs every 2 hours
ENTITIES_MAX_UPDATE_AGE_DAYS = 2  # updates_through is the last finished SAM.gov day; normally 1 behind
# SAM.gov posts the exclusions file dated D at about 12:15-16:15 UTC on D, and a date counts from the end of
# its day, so the loaded file is normally under 1 day old. Past this the hosted exclusion search is stale too.
EXCLUSIONS_MAX_FILE_AGE_DAYS = 1
GRANTS_GOV_MAX_FILE_AGE_DAYS = 3  # posted daily about 09:40 UTC; a date counts from the end of its day
GRANTS_GOV_D1_MAX_LAG_DAYS = 1
GRANTS_GOV_ATTACHMENTS_MAX_AGE_HOURS = 50  # one good run a day, after the daily file
GRANTS_GOV_ATTACHMENTS_RUN_HOURS = 4.5  # its unit ends a run after 4
GRANTS_GOV_ATTACHMENTS_FAILING_RUNS = 4  # two days of runs
GRANTS_GOV_ATTACHMENTS_D1_MAX_LAG_HOURS = 36  # each run ends by bringing it up to date
# Both jobs stop when the SAM.gov API key expires; SAM.gov sends no reminder, so warn this far ahead.
SAM_KEY_WARN_DAYS = 30
UPDATE_STAMP = Path(os.environ.get("UPDATE_OK_STAMP", str(ROOT / ".applied-config" / "last-ok-run")))
UPDATE_STALE_MINUTES = 60  # mcp-origin-update runs every minute
# usaspending-*: the copy's ref-* snapshots, compare, subawards and File C jobs (usaspending-ref-cfda
# sat failed for a day in December 2026 with no alert: no pattern matched it).
UNIT_PATTERNS = ("*copy*", "*sync*", "usaspending-*", "sam-history*", "mcp-origin-update*")
# Copies refreshed by copy-sync@ / ecfr-copy-sync@: data dir -> success stamp, fallback, max age in hours.
# The eCFR refresh runs hourly; one skipped because verify or audit holds the lock exits 0 without the
# stamp, so its age is what shows a refresh that keeps skipping or failing.
ECFR_REFRESH_MAX_AGE_HOURS = 8
STAMPED = {
    "ecfr": ("ecfr-copy", "last-ok-refresh", "last-refresh.json", ECFR_REFRESH_MAX_AGE_HOURS),
    "acquisition-gov": ("acquisition-gov-copy", "last-ok", "last-refresh.json", MAX_AGE_DAYS * 24),
}
# The eCFR daily verify (09:50 UTC) writes last-ok-verify only after a run with no failed title.
ECFR_VERIFY_MAX_AGE_HOURS = 50
# eCFR copy against ecfr.gov's titles.json: a title whose dates differ this long is behind.
ECFR_TITLES_URL = "https://www.ecfr.gov/api/versioner/v1/titles.json"
ECFR_DATE_FIELDS = ("latest_amended_on", "latest_issue_date", "up_to_date_as_of")
ECFR_BEHIND_HOURS = 6
ECFR_DATES_EVERY_MINUTES = 55
# A /health unreadable this long (two checks in a row) is a problem; once is a warning (a deploy).
UNREADABLE_GRACE_MINUTES = 10
# compare_live.py's result file (in the copy's data folder); older than this it is not read.
COMPARE_RESULT = "compare-last.json"
COMPARE_MAX_AGE_HOURS = 50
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
    return out + attachments_index_problems(status), []


def attachments_index_problems(status: dict) -> list[str]:
    """The attachment search index against the job's last run, from the `index` block of its status.json
    (sam_attachments_index.py status(), read from the index itself after the run's index step)."""
    ran = status.get("last_run_at")
    if age_days(ran, now_utc()) is None:
        return []  # attachments_problems reports it
    index = status.get("index")
    if not isinstance(index, dict):
        return ["sam-attachments: status.json says nothing about the search index"]
    if index.get("error"):
        if re.search(r"\b(locked|busy)\b", str(index["error"])):
            return []  # in use when the job looked: no verdict until its next run
        return [f"sam-attachments: search index unreadable ({str(index['error']).split(':', 1)[0][:60]})"]
    if not index.get("serving"):
        return ["sam-attachments: search index missing, unreadable or not built yet"]
    updated = index.get("last_updated")
    if age_days(updated, now_utc()) is None:
        return ["sam-attachments: search index has no update time"]
    hours = (parse_time(ran) - parse_time(updated)).total_seconds() / 3600
    # A run that finds nothing to index leaves the time as it was: an index with no notices left is in step.
    if hours > ATTACHMENTS_INDEX_MAX_BEHIND_HOURS and index.get("notices_left") != 0:
        return [f"sam-attachments: search index last updated {updated[:16]}Z, {hours:.0f} hours before the job's last run"]
    return []


def entities_problems(path: Path, now: dt.datetime) -> tuple[list[str], list[str]]:
    """(problems, warnings) from the SAM entity copy's status.json; nothing before the copy is set up."""
    if not path.exists():
        return [], []
    try:
        status = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        return [f"sam-entities: status.json unreadable ({type(e).__name__})"], []
    out = []
    if not status.get("ok"):
        out.append(f"sam-entities: status ok:false: {str(status.get('error') or 'no error given').split(' (', 1)[0][:200]}")
    hours = age_days(status.get("finished_at"), now)
    if hours is None:
        out.append("sam-entities: status.json has no finished_at")
    elif hours * 24 > ENTITIES_MAX_RUN_AGE_HOURS:
        out.append(f"sam-entities: last run {status['finished_at'][:16]}Z, {hours * 24:.0f} hours ago")
    through = status.get("updates_through")
    behind = age_days(through, now) if through else None
    if behind is not None and behind > ENTITIES_MAX_UPDATE_AGE_DAYS:
        out.append(f"sam-entities: entity updates only through {through}")
    excl = status.get("exclusions_file_date")
    excl_age = age_days(excl, now) if excl else None
    if excl_age is not None and excl_age > EXCLUSIONS_MAX_FILE_AGE_DAYS:
        out.append(f"sam-entities: exclusions file only from {excl}")
    return out, []


def sam_key_problems(status_paths: tuple[Path, ...], now: dt.datetime,
                     env: dict | None = None) -> tuple[list[str], list[str]]:
    """(problems, warnings): the SAM.gov API key expiring within SAM_KEY_WARN_DAYS, or expired."""
    env = os.environ if env is None else env
    dates = set()
    if (env.get("SAM_API_KEY_EXPIRES") or "").strip():
        dates.add(env["SAM_API_KEY_EXPIRES"].strip())
    else:
        for path in status_paths:
            try:
                value = json.loads(path.read_text()).get("key_expires")
            except (OSError, ValueError, AttributeError):
                continue
            if value:
                dates.add(str(value).strip())
    if not dates:
        if any(path.exists() for path in status_paths):
            return [], ["SAM.gov API key expiry unknown: set SAM_API_KEY_EXPIRES (YYYY-MM-DD) beside SAM_API_KEY"]
        return [], []
    try:
        expires = min(dt.date.fromisoformat(d) for d in dates)
    except ValueError:
        return [], [f"SAM.gov API key expiry unreadable: {sorted(dates)[0][:40]}"]
    days = (expires - now.date()).days
    stops = "entity (vendor) updates and SAM attachments stop"
    if days < 0:
        return [f"SAM.gov API key expired {expires}: {stops} until it is renewed on SAM.gov"], []
    if days <= SAM_KEY_WARN_DAYS:
        return [f"SAM.gov API key expires {expires} (in {days} days): {stops} then; renew it on SAM.gov "
                "and update SAM_API_KEY and SAM_API_KEY_EXPIRES"], []
    return [], []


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
    for slug, (data_dir, stamp, fallback, max_hours) in STAMPED.items():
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
        hours = (now - last).total_seconds() / 3600
        if hours > max_hours:
            ago = f"{hours / 24:.1f} days ago" if hours >= 48 else f"{hours:.0f} hours ago"
            out.append(f"{slug} copy: last successful refresh {last:%Y-%m-%d %H:%M}Z, {ago}")
    return out


def ecfr_verify_problems(var: Path, now: dt.datetime) -> tuple[list[str], list[str]]:
    """(problems, warnings) from the stamp a successful eCFR verify writes."""
    base = var / "ecfr-copy"
    if not base.is_dir():
        return [], []
    try:
        when = dt.datetime.fromtimestamp((base / "last-ok-verify").stat().st_mtime, dt.timezone.utc)
    except FileNotFoundError:
        return [], ["ecfr verify: no successful verify recorded yet"]
    except OSError as e:
        return [f"ecfr verify: success stamp unreadable ({type(e).__name__})"], []
    hours = (now - when).total_seconds() / 3600
    if hours > ECFR_VERIFY_MAX_AGE_HOURS:
        return [f"ecfr verify: last successful verify {when:%Y-%m-%d %H:%M}Z, {hours:.0f} hours ago "
                "(the daily safety net is failing or not running)"], []
    return [], []


def ecfr_copy_titles(var: Path) -> dict[int, dict]:
    """The eCFR copy's titles rows (number -> titles.json row), read-only."""
    path = var / "ecfr-copy" / "db" / "ecfr.sqlite"
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    try:
        return {int(n): json.loads(text) for n, text in con.execute("SELECT number, json FROM titles")}
    finally:
        con.close()


def fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "origin-copy-check (+https://1102tools.com)",
                                               "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def ecfr_dates_problems(var: Path, previous: dict, now: dt.datetime,
                        fetch=fetch_json, copy_titles=ecfr_copy_titles) -> tuple[list[str], list[str], dict]:
    """(problems, warnings, memory): titles whose dates in the copy differ from ecfr.gov's for more than
    ECFR_BEHIND_HOURS. ecfr.gov is read at most every ECFR_DATES_EVERY_MINUTES; between reads the last
    read's list stands (its ages keep growing)."""
    if not (var / "ecfr-copy" / "db" / "ecfr.sqlite").exists():
        return [], [], {}
    prev = previous.get("ecfr_dates") or {}
    behind: dict = dict(prev.get("behind") or {})
    memory = {"checked_at": prev.get("checked_at"), "behind": behind}
    warnings: list[str] = []
    last = prev.get("checked_at")
    due = not last or (now - parse_time(last)).total_seconds() >= ECFR_DATES_EVERY_MINUTES * 60
    if due:
        try:
            live = fetch(ECFR_TITLES_URL)
            if (live.get("meta") or {}).get("import_in_progress"):
                return [], [], memory  # eCFR is importing: dates move under the refresh; look again later
            copy = copy_titles(var)
        except Exception as e:  # noqa: BLE001 - ecfr.gov or the copy unreadable: not proof the copy is behind
            return [], [f"ecfr dates: not compared ({type(e).__name__}: {str(e)[:120]})"], memory
        found = {}
        for row in live.get("titles") or []:
            n = row.get("number")
            if not isinstance(n, int) or row.get("reserved"):
                continue
            mine = copy.get(n) or {}
            moved = [f for f in ECFR_DATE_FIELDS if mine.get(f) != row.get(f)]
            if moved:
                old = behind.get(str(n)) or {}
                found[str(n)] = {"since": old.get("since") or now.isoformat(),
                                 "copy": mine.get("up_to_date_as_of"), "live": row.get("up_to_date_as_of"),
                                 "fields": moved}
        behind = found
        memory = {"checked_at": now.isoformat(), "behind": behind}
    problems = []
    for n, info in sorted(behind.items(), key=lambda kv: int(kv[0])):
        hours = (now - parse_time(info["since"])).total_seconds() / 3600
        if hours > ECFR_BEHIND_HOURS:
            problems.append(f"ecfr copy: title [{n}] differs from ecfr.gov for {hours:.0f} hours "
                            f"({', '.join(info.get('fields') or [])}; copy up to date as of {info.get('copy')}, "
                            f"ecfr.gov {info.get('live')}): the hourly refresh is not catching up")
    return problems, warnings, memory


def compare_problems(var: Path, now: dt.datetime) -> list[str]:
    """Each mismatch in the USAspending copy compare's last result, as its own problem (the question in
    brackets), so a new mismatch is a new problem while known ones stay open; and checks that could not run."""
    path = var / "usaspending-copy" / COMPARE_RESULT
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        return [f"usaspending-copy-compare: {COMPARE_RESULT} unreadable ({type(e).__name__})"]
    days = age_days(result.get("finished_at"), now)
    if days is None or days * 24 > COMPARE_MAX_AGE_HOURS:
        return []  # an old result: the unit's own state (and its timer) say more
    out = [f"usaspending-copy-compare: MISMATCH [{str(name)[:160]}]" for name in result.get("mismatches") or []]
    errors = int(result.get("copy_errors") or 0)
    if result.get("copy_restarted"):
        out.append(f"usaspending-copy-compare: the copy restarted during the run; {errors} checks could not run")
    elif errors:
        out.append(f"usaspending-copy-compare: {errors} checks could not run (copy errors)")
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


def grants_gov_problems(var: Path, now: dt.datetime) -> list[str]:
    """The Grants.gov copy's file date, and how far its D1 backup is behind; nothing before the first load."""
    path = var / "grants-gov-copy" / "db" / "grants-gov.sqlite"
    if not path.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
        try:
            row = con.execute("SELECT value FROM meta WHERE key = 'file_date'").fetchone()
        finally:
            con.close()
    except sqlite3.Error as e:
        return [f"grants-gov copy: unreadable ({type(e).__name__})"]
    problem = stale("grants-gov copy", row[0] if row else None, now, GRANTS_GOV_MAX_FILE_AGE_DAYS)
    problems = [problem] if problem else []
    status = var / "grants-gov-copy" / "d1-status.json"
    if row and status.exists():  # none before the first run that writes D1
        try:
            held = json.loads(status.read_text()).get("file_date")
            lag = (dt.date.fromisoformat(row[0]) - dt.date.fromisoformat(held)).days if held else None
        except (OSError, ValueError, TypeError, AttributeError) as e:
            return [*problems, f"grants-gov D1 backup: status unreadable ({type(e).__name__})"]
        if lag is None:
            problems.append("grants-gov D1 backup: never matched this server's copy")
        elif lag > GRANTS_GOV_D1_MAX_LAG_DAYS:
            problems.append(f"grants-gov D1 backup: holds the {held} file, {lag} days behind this server's copy")
    return problems


def grants_gov_attachments_problems(var: Path, now: dt.datetime) -> list[str]:
    """The Grants.gov attachments job's last run; nothing before its first one."""
    path = var / "grants-gov-copy" / "attachments" / "status.json"
    if not path.exists():
        return []
    try:
        status = json.loads(path.read_text())
        days = age_days(status.get("last_ok_at"), now)
        why = "; ".join(str(problem)[:200] for problem in status.get("problems") or [])
        failing = [one for one in status.get("failing") or [] if one.get("runs", 0) >= GRANTS_GOV_ATTACHMENTS_FAILING_RUNS]
    except (OSError, ValueError, TypeError, AttributeError) as e:
        return [f"grants-gov-attachments: status.json unreadable ({type(e).__name__})"]
    out = []
    for one in failing:
        out.append(f"grants-gov-attachments: opportunity {one.get('opportunity')} keeps failing "
                   f"(since {str(one.get('since'))[:10]}): {str(one.get('error'))[:160]}")
    going = age_days(status.get("running_since"), now)
    if status.get("ok") is not True and (going is None or going * 24 > GRANTS_GOV_ATTACHMENTS_RUN_HOURS):
        out.insert(0, f"grants-gov-attachments: last run failed: {why or 'no reason given'}")
    elif days is None or days * 24 > GRANTS_GOV_ATTACHMENTS_MAX_AGE_HOURS:
        out.insert(0, f"grants-gov-attachments: last good run {status.get('last_ok_at') or 'unknown'}")
    return out + grants_gov_attachments_d1_problems(var)


def grants_gov_attachments_d1_problems(var: Path) -> list[str]:
    """How far the D1 copy of the attachments is behind the served file; nothing before the first run that writes it."""
    path, status = var / "grants-gov-copy" / "db" / "grants-gov-attachments.sqlite", var / "grants-gov-copy" / "attachments" / "d1-status.json"
    if not (path.exists() and status.exists()):
        return []
    try:
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)) as con:
            row = con.execute("SELECT value FROM meta WHERE key = 'last_run_at'").fetchone()
    except sqlite3.Error as e:
        return [f"grants-gov-attachments: served file unreadable ({type(e).__name__})"]
    try:
        note = json.loads(status.read_text())
        held = note.get("last_run_at")
        lag = (parse_time(row[0]) - parse_time(held)).total_seconds() / 3600 if row and held else None
    except (OSError, ValueError, TypeError, AttributeError) as e:
        return [f"grants-gov-attachments D1 backup: status unreadable ({type(e).__name__})"]
    if lag is None:
        return ["grants-gov-attachments D1 backup: never matched this server's file"]
    if lag > GRANTS_GOV_ATTACHMENTS_D1_MAX_LAG_HOURS:
        return [f"grants-gov-attachments D1 backup: holds the texts read {held}, {lag:.0f} hours behind this server's file"]
    if note.get("ok") is not True:
        # A sync that was cut off also leaves it unsearchable until the next one.
        return [f"grants-gov-attachments D1 backup: last update failed: {str(note.get('why') or 'no reason given')[:200]}"]
    return []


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


def unreadable(service: str, error: Exception, previous: dict, memory: dict, now: dt.datetime
               ) -> tuple[list[str], list[str]]:
    """(problems, warnings) for a /health that could not be read: a warning until it has been unreadable
    for UNREADABLE_GRACE_MINUTES (a deploy recreating the container takes a minute or two)."""
    text = f"{service}: /health unreadable ({type(error).__name__}: {str(error)[:120]})"
    since = (previous.get("unreadable") or {}).get(service) or now.isoformat()
    memory.setdefault("unreadable", {})[service] = since
    if (now - parse_time(since)).total_seconds() >= UNREADABLE_GRACE_MINUTES * 60:
        return [text], []
    return [], [text + "; a problem if still unreadable at the next check"]


def collect(previous: dict, now: dt.datetime) -> tuple[list[str], dict, list[str]]:
    """(problems, memory for the next run, warnings)."""
    problems: list[str] = []
    warnings: list[str] = []
    try:
        listing = run(["systemctl", "list-units", "--failed", "--all", "--plain", "--no-legend", "--no-pager"])
        problems += unit_causes(failed_units(listing))
    except Exception as e:  # noqa: BLE001 - report the check's own failure as a problem
        problems.append(f"could not list failed units: {type(e).__name__}")
    memory: dict = {"unreadable": {}}
    checks = {
        "usaspending-copy": lambda h: usaspending_problems(h, now),
    }
    for service, judge in checks.items():
        try:
            problems += judge(container_health(service))
        except Exception as e:  # noqa: BLE001
            found, warned = unreadable(service, e, previous, memory, now)
            problems += found
            warnings += warned
    try:
        sam, memory["sam_warmer"] = sam_history_problems(container_health("sam-history"), previous, now)
        problems += sam
    except Exception as e:  # noqa: BLE001
        memory["sam_warmer"] = previous.get("sam_warmer") or {}
        found, warned = unreadable("sam-history", e, previous, memory, now)
        problems += found
        warnings += warned
    try:
        copy_problems, copy_warnings, memory["usaspending_copy"] = usaspending_copy_counter_problems(
            container_health("usaspending"), previous)
        problems += copy_problems
        warnings += copy_warnings
    except Exception as e:  # noqa: BLE001
        memory["usaspending_copy"] = previous.get("usaspending_copy") or {}
        found, warned = unreadable("usaspending", e, previous, memory, now)
        problems += found
        warnings += warned
    problems += stamped_problems(VAR, now)
    problems += grants_gov_problems(VAR, now)
    problems += grants_gov_attachments_problems(VAR, now)
    problems += disabled_files(VAR)
    problems += compare_problems(VAR, now)
    for found, warned in (attachments_problems(ATTACHMENTS_STATUS, now), entities_problems(ENTITIES_STATUS, now),
                          sam_key_problems((ATTACHMENTS_STATUS, ENTITIES_STATUS), now),
                          updater_problems(UPDATE_STAMP, now),
                          ecfr_lists_problems(VAR, now), ecfr_verify_problems(VAR, now)):
        problems += found
        warnings += warned
    try:
        found, warned, memory["ecfr_dates"] = ecfr_dates_problems(VAR, previous, now)
        problems += found
        warnings += warned
    except Exception as e:  # noqa: BLE001
        warnings.append(f"ecfr dates: check failed ({type(e).__name__}: {str(e)[:120]})")
    return problems, memory, warnings


def problem_key(problem: str) -> str:
    """The problem without its numbers, so a growing age or a new date is not a new problem.

    Numbers in [brackets] stay: they say how something failed (an exit status), so the same
    unit failing for another reason is a new problem and alerts again."""
    return "".join(part if part.startswith("[") else re.sub(r"\d", "", part)
                   for part in re.split(r"(\[[^\]]*\])", problem))


def recently_seen(state: dict, now: dt.datetime) -> set[str]:
    """Problem keys present last run or at any check in the last REMIND_HOURS."""
    keys = {problem_key(p) for p in state.get("problems", [])}
    for key, when in (state.get("seen") or {}).items():
        try:
            if (now - parse_time(when)).total_seconds() < REMIND_HOURS * 3600:
                keys.add(key)
        except (TypeError, ValueError):
            continue
    return keys


def new_problems(problems: list[str], state: dict, now: dt.datetime) -> list[str]:
    """The problems not seen in the last REMIND_HOURS (a problem that went away and came back within
    that time is not new: no alert each time it flaps)."""
    before = recently_seen(state, now)
    return [p for p in problems if problem_key(p) not in before]


def remember_seen(problems: list[str], state: dict, now: dt.datetime) -> dict:
    """state["seen"] updated: each current problem's key at now; keys older than REMIND_HOURS dropped."""
    seen = {}
    for key, when in (state.get("seen") or {}).items():
        try:
            if (now - parse_time(when)).total_seconds() < REMIND_HOURS * 3600:
                seen[key] = when
        except (TypeError, ValueError):
            continue
    for p in problems:
        seen[problem_key(p)] = now.isoformat()
    return seen


def decide(problems: list[str], state: dict, now: dt.datetime) -> str | None:
    """'alert', 'remind', 'cleared' or None, given last run's state."""
    before = {problem_key(p) for p in state.get("problems", [])}
    if problems:
        if new_problems(problems, state, now):
            return "alert"
        last = state.get("alerted_at")
        if not last or (now - parse_time(last)).total_seconds() >= REMIND_HOURS * 3600:
            return "remind"
        return None
    # Failures only: no recovery or all-clear email. alerted_at stays, so a problem that comes back
    # within REMIND_HOURS waits for the reminder; a new one alerts at once (new_problems).
    return "cleared" if before and state.get("alerted_at") else None


# Which part of the service a problem line is about: (what it contains, name, what people using it notice).
# The first match wins.
ATTACHMENTS_NOTE = "Searches still work. Files from the newest notices may be missing until the next good run."
AREAS = (
    ("sam-copy-match", "SAM.gov backup on Cloudflare", "Nobody is affected: the server is answering. Its Cloudflare backup "
                                                       "has not matched it for hours; the Architecture tab says why."),
    ("sam-attachments", "SAM.gov attachments", ATTACHMENTS_NOTE),
    ("sam-entities", "SAM.gov vendors and exclusions", "Lookups still answer, from the last good copy."),
    ("sam-history", "SAM.gov 6-year archive", "The archive may be slow or missing the newest notices."),
    ("SAM.gov API key", "SAM.gov API key", "Vendor and attachment updates stop when it expires."),
    ("usaspending-copy-compare", "USAspending accuracy check", "The saved copy and the live site gave different answers, "
                                                               "or the check could not finish."),
    ("usaspending", "USAspending data update", "The last good copy stays in place."),
    ("ecfr", "eCFR data update", "Answers can fall back to eCFR.gov."),
    ("acquisition-gov", "Acquisition.gov data update", "Lookups still answer, from the last good copy."),
    ("grants-gov D1 backup", "Grants.gov backup on Cloudflare", "Nobody is affected: the server is answering. If it went down now, "
                                                               "answers would come from older data or not at all."),
    ("grants-gov-attachments-copy-check", "Grants.gov attachments backup", "Nobody is affected: the server is answering. The copy on "
                                          "Cloudflare that stands in for it does not match."),
    ("grants-gov-attachments D1 backup", "Grants.gov attachments backup", "Nobody is affected: the server is answering. If it went down "
                                         "now, attachment searches would answer from older texts or not at all."),
    ("grants-gov-attachments", "Grants.gov attachments", "Searches still work. New or changed attachments may be missing until the next good run."),
    ("grants-gov", "Grants.gov data update", "Lookups still answer, from the last good copy."),
    ("mcp-origin-update", "Automatic server updates", "New releases may not be going live."),
)
USASPENDING_LIVE = "Nobody using it is affected: answers are coming straight from USAspending.gov."


def area(problem: str) -> tuple[str, str]:
    for key, name, note in AREAS:
        if key in problem:
            return name, note
    return "Server check", ""


def compose(problems: list[str], fresh: list[str], warnings: list[str], now: dt.datetime) -> tuple[str, str, str]:
    """(subject, text, html): one card per area, areas with a new problem first."""
    cards: dict[str, dict] = {}
    for p in fresh + [p for p in problems if p not in fresh]:
        name, note = area(p)
        if name == "USAspending data update" and any("copy mode off" in w for w in warnings):
            note = USASPENDING_LIVE
        card = cards.setdefault(name, {"title": name, "note": note, "details": [],
                                       "label": "New" if p in fresh else "Still open"})
        card["details"].append(p)
    names = list(cards)
    more = f" (+{len(names) - 1} more)" if len(names) > 1 else ""
    if fresh:
        headline, summary = f"{names[0]}: problem{more}", "A check on the server just found this."
    else:
        headline, summary = f"{names[0]}: still broken{more}", "Already reported, and not fixed yet."
    page, text = alert_email.alert(headline, summary, list(cards.values()), now,
                                   f"Repeats every {REMIND_HOURS} hours until it is fixed.")
    return f"1102tools: {headline}", text, page


def email(subject: str, text: str, page: str) -> None:
    key, sender, to = (os.environ.get(k, "") for k in ("RESEND_API_KEY", "ALERT_FROM", "ALERT_TO"))
    if not (key and sender and to):
        raise RuntimeError("RESEND_API_KEY, ALERT_FROM and ALERT_TO must be set")
    alert_email.send(key, [a.strip() for a in to.split(",") if a.strip()], subject, text, page, sender)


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
    if action == "cleared":
        action = None
    if action and "--dry-run" not in argv:
        fresh = new_problems(problems, state, now) if action == "alert" else []
        subject, text, page = compose(problems, fresh, warnings, now)
        try:
            email(subject, text, page)
            print(f"emailed: {subject}")
            state["alerted_at"] = now.isoformat()
        except Exception as e:  # noqa: BLE001 - leave state so the next run tries again
            print(f"alert email failed: {type(e).__name__}: {e}", file=sys.stderr)
            status = 1
            problems = list(state.get("problems", []))  # resend the alert next run (unsent ones stay unseen)
    if "--dry-run" not in argv:
        state.update(memory)
        state["seen"] = remember_seen(problems, state, now)
        state["problems"] = problems
        state["checked_at"] = now.isoformat()
        STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        tmp.replace(STATE)
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
