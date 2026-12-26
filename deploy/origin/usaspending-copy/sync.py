#!/usr/bin/env python3
"""Nightly refresh of the USAspending contracts copy on the origin server.

1. Ask USAspending for two custom exports of contract and IDV transactions (see change_windows):
   a. every transaction whose last_modified_date is on or after the day the last good run covered, less a
      5-day margin (a one-day range returns nothing, so windows overlap and the loader keeps the newest copy
      of each transaction). After a failed run or a few days offline, the next run fetches the whole gap.
      A gap longer than --max-gap-days is refused (ALERT, exit 4, nothing changed; the copy goes stale and
      passes through to the live API) rather than silently skipped; `--since DATE` forces a window.
   b. Department of Defense transactions by action_date, for the action dates DoD released in the same days.
      DoD contract actions reach USAspending about 90 days after they are signed, carrying their original
      last_modified_date (usually 0-50 days after the action), so window (a) never sees them.
   The manifest records `changes_through`, the day both exports covered; data_date advances only with it.
2. Wait for each, download it into DATA/changes/.
3. Build a new base = live base + changes with `load.py apply` inside the copy's own image
   (the live base is copied, never edited).
4. Build the new base's two derived files on the fast disk (HOT/<base>/), each checked before it counts:
   fts-slim.sqlite (build_slim_fts.py) and hot.duckdb (build_hot.py). Every run makes a new base folder, and
   the query service only uses derived files whose metadata names its base, so they are rebuilt every run.
   Derived files of bases that are neither live nor being built are deleted first; the live base's never.
5. Only when both are present and valid: point manifest.json at the new base in one rename (the query service
   picks it up within 5 s). If a derived build or its check fails, or the fast disk is short of space, the
   old base stays live (fast), the run logs ALERT lines and exits 2 (the unit shows failed). The copy keeps
   answering from the old base until its data date is more than MAX_AGE_DAYS old, then passes through.
6. Keep the newest two bases (and their derived files); delete older ones.

Each run first removes what an earlier failed run left (base-*.tmp, scratch, partial downloads, builder temp
folders, failed bases beyond the newest one), under the run lock.

  sync.py --check            check the live base's derived files (read-only; builds and deletes nothing)
  sync.py --promote BASE     build/check derived files for an existing base folder (e.g. a full rebuild
                             from load.py base), then make it live the same way

Builders run in the copy's own image (same DuckDB and SQLite as the query service), from the scripts beside
this file, at low priority (nice 15, idle I/O class, 2 CPUs, a memory cap with no swap, an init process so a
stop signal reaches them, and a label the unit's ExecStopPost uses to kill any left running) with temp files
on the fast disk.

Exit codes: 0 done; 2 the old base stayed live (apply or a derived build failed, or a disk was short); 3 another run
holds the lock; 4 the gap is too long to fetch; 5 an export failed; 6 an export was empty or abnormally small
(nothing applied); 7 applied, but the delete list (--apply-deletes) failed; 8 the assistance copy's update
(--assistance DIR) failed and it stays as it was.

  sync.py --assistance DIR             after the contracts run: apply new assistance Delta files, then the daily
                                       check of changed assistance transactions (see sync_assistance)
  sync.py --assistance DIR --assistance-only   the assistance step alone
  sync.py --assistance DIR --assistance-only --assistance-since YYYY-MM-DD
                                       repair: one export of every assistance transaction modified from that day
                                       through today (every type, F codes included), applied as changes;
                                       checked_through is then exactly the day the export covers (see README)

Stdlib only. Never logs arguments beyond file names; makes at most two contract export requests per run (plus any
re-fetch days) and one assistance export request, polls their
status no faster than every 30 s, and stops polling on a 4xx answer (a block is not retried).
"""
from __future__ import annotations

import argparse
import csv
import fcntl
import datetime as dt
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

API = "https://api.usaspending.gov"
UA = "1102tools-copy-sync/1.0"
TYPES = ["A", "B", "C", "D", "IDV_A", "IDV_B", "IDV_B_A", "IDV_B_B", "IDV_B_C", "IDV_C", "IDV_D", "IDV_E"]


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def http_json(url: str, body: dict | None = None, timeout: int = 60) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


# Change windows (see the docstring). DoD actions are released about 90 days after signing; the action-date
# band covers releases 84-96 days after signing for every day the last-modified window covers.
# Days re-fetched before the last good run's changes_through: USAspending loads a day's changes over more than one
# night (the newest day in an export is often partial), and the loader keeps the newest copy of each transaction.
MARGIN_DAYS = 5
# An export smaller than this many rows per day of its window is treated as broken (nothing applied, exit 6). The
# smallest week seen (2026-11-26..12-02, Thanksgiving) averaged ~7,100 changed rows a day; single days go to ~450.
MIN_ROWS_PER_DAY = 300
DOD_LAG_DAYS = (84, 96)
DOD = {"type": "awarding", "tier": "toptier", "name": "Department of Defense"}
ALL = {"type": "awarding", "tier": "toptier", "name": "All"}
LABEL = "mcp-origin.job=usaspending-copy-sync"


class GapError(Exception):
    pass


class SmallExportError(Exception):
    pass


def usaspending_last_updated() -> dt.date:
    """The day USAspending says its award data was last updated (GET /api/v2/awards/last_updated/, MM/DD/YYYY)."""
    raw = http_json(API + "/api/v2/awards/last_updated/")["last_updated"]
    return dt.datetime.strptime(str(raw), "%m/%d/%Y").date()


def check_rows(label: str, rows, window: tuple, min_per_day: int) -> None:
    """Raise SmallExportError for a zero-row export or one far below the usual volume for its window."""
    if rows is None:
        log(f"export {label}: no row count reported; size not checked")
        return
    try:
        rows = int(rows)
    except (TypeError, ValueError):
        log(f"export {label}: row count {rows!r} unreadable; size not checked")
        return
    days = max(1, (window[1] - window[0]).days)
    if rows == 0:
        raise SmallExportError(f"{label} export has 0 rows for {window[0]} to {window[1]}")
    if rows < min_per_day * days:
        raise SmallExportError(f"{label} export has {rows:,} rows for {days} days ({window[0]} to {window[1]}); "
                               f"expected at least {min_per_day * days:,} ({min_per_day}/day)")


def request_export(date_type: str, start: dt.date, end: dt.date, agency: dict = ALL, types: list[str] = TYPES) -> str:
    body = {
        "filters": {
            "prime_award_types": types,
            "date_type": date_type,
            "date_range": {"start_date": str(start), "end_date": str(end)},
            "agencies": [agency],
        },
        "file_format": "csv",
    }
    return http_json(API + "/api/v2/bulk_download/awards/", body)["status_url"]


# A full file's name carries the day USAspending wrote it, not the day its data is complete through: the FY2007 to
# FY2023 full files named 2026-12-15 to 2026-12-18 hold changes only through 2026-12-03. The first nightly run after
# the 2026-12-18 rebuild read the names (2026-12-15, less the 5-day margin) and fetched changes from 2026-12-10, so
# every FY2007-FY2023 transaction changed or first loaded on 2026-12-04 to 12-09 was missing or stale (fourth-round
# sweep 2026-12-21: about 1,000 such transactions a working day; DHS awards last modified on 2026-12-09, live 337,
# the copy 292). load.py now records each source file's newest last_modified_date (base.json
# "source_data_through"); for a base without it, a full file counts as complete through its name's day less this.
FULL_FILE_LAG_DAYS = 21


def covered_through(data: str, manifest: dict) -> dt.date:
    """The last day the live base's changes are known complete: the manifest's changes_through, else (a base
    built from full files) the oldest day its source files are complete through (each file's newest
    last_modified_date as base.json records it, else its name's day; a full file's less FULL_FILE_LAG_DAYS), else
    its data date."""
    if manifest.get("changes_through"):
        return dt.date.fromisoformat(str(manifest["changes_through"]))
    try:
        with open(os.path.join(data, manifest["base"], "base.json")) as f:
            info = json.load(f)
        names = info.get("source_files") or []
        through = info.get("source_data_through") or {}
    except (OSError, ValueError, KeyError, AttributeError):
        names, through = [], {}
    days = []
    for n in names:
        if through.get(n):
            try:
                days.append(dt.date.fromisoformat(str(through[n])[:10]))
                continue
            except ValueError:
                pass
        m = re.search(r"_(\d{4})-?(\d{2})-?(\d{2})(?:[._]|_H)", n)
        if m:
            try:
                day = dt.date(int(m[1]), int(m[2]), int(m[3]))
            except ValueError:
                continue
            days.append(day - dt.timedelta(days=FULL_FILE_LAG_DAYS) if "_Full_" in n else day)
    if days:
        return min(days)
    return dt.date.fromisoformat(str(manifest["data_date"]))


def change_windows(today: dt.date, through: dt.date, max_gap_days: int, since: dt.date | None = None) -> dict:
    """{"modified": (start, end), "dod_actions": (start, end)} for a run on `today` after a good run through
    `through`. Raises GapError when the window would start more than max_gap_days back (unless `since`)."""
    start = since or (through - dt.timedelta(days=MARGIN_DAYS))
    if since is None and (today - start).days > max_gap_days:
        raise GapError(f"changes are known complete only through {through}; fetching {(today - start).days} days "
                       f"of changes exceeds --max-gap-days {max_gap_days}")
    lo, hi = DOD_LAG_DAYS
    return {"modified": (start, today + dt.timedelta(days=1)),
            "dod_actions": (start - dt.timedelta(days=hi), today - dt.timedelta(days=lo))}


def wait_for(status_url: str, max_minutes: int, max_errors: int = 10) -> dict:
    deadline = time.time() + max_minutes * 60
    errors = 0
    while time.time() < deadline:
        time.sleep(30)
        try:
            s = http_json(status_url, timeout=60)
        except urllib.error.HTTPError as e:
            if 400 <= e.code < 500:  # a refusal or a block: polling on only prolongs it
                sys.exit(f"export status refused (HTTP {e.code}); stopping")
            errors += 1
            log(f"status check failed (HTTP {e.code}); retrying")
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            errors += 1
            log(f"status check failed ({e}); retrying")
        else:
            errors = 0
            if s.get("status") == "finished":
                return s
            if s.get("status") == "failed":
                sys.exit(f"export failed: {s.get('message')}")
        if errors >= max_errors:
            sys.exit(f"export status failed {errors} times in a row; stopping")
    sys.exit("export did not finish in time")


def fetch_export(data: str, label: str, date_type: str, window: tuple, agency: dict, wait_minutes: int,
                 min_rows_per_day: int = 0) -> str:
    """Request one export, wait for it, check its size, download it into DATA/changes/; returns the file name.
    Raises SmallExportError (before downloading) when it is empty or abnormally small."""
    status_url = request_export(date_type, window[0], window[1], agency)
    log(f"export requested: {label} ({date_type} {window[0]} to {window[1]})")
    s = wait_for(status_url, wait_minutes)
    name = s["file_url"].rsplit("/", 1)[1]
    check_rows(label, s.get("total_rows"), window, min_rows_per_day)
    log(f"export finished: {label}, {s.get('total_rows')} rows; downloading {name}")
    download(s["file_url"], os.path.join(data, "changes", name))
    return name


REFETCH_FILE = "refetch_days.json"  # in DATA; compare_live.py adds days whose totals are off from live
MAX_REFETCH_RANGES = 6


def refetch_ranges(data: str, cap: int = MAX_REFETCH_RANGES) -> tuple[list[str], list[tuple[dt.date, dt.date]]]:
    """(the days listed in DATA/refetch_days.json, those days as at most MAX_REFETCH_RANGES (first, last) runs of
    consecutive days, oldest first). A missing or unreadable file is no days."""
    try:
        with open(os.path.join(data, REFETCH_FILE)) as f:
            days = sorted({dt.date.fromisoformat(str(d)) for d in json.load(f)})
    except (OSError, ValueError, TypeError):
        return [], []
    ranges: list[list[dt.date]] = []
    for d in days:
        if ranges and (d - ranges[-1][1]).days <= 1:
            ranges[-1][1] = d
        else:
            ranges.append([d, d])
    return [str(d) for d in days], [(a, b) for a, b in ranges[:cap]]


def clear_refetch(data: str, done: list[tuple[dt.date, dt.date]]) -> None:
    """Drop the re-fetched days from DATA/refetch_days.json (days added meanwhile stay)."""
    path = os.path.join(data, REFETCH_FILE)
    listed, _ = refetch_ranges(data)
    left = [d for d in listed if not any(a <= dt.date.fromisoformat(d) <= b for a, b in done)]
    if left:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(left, f)
        os.replace(tmp, path)
    elif os.path.exists(path):
        os.remove(path)


def export_made_at(name: str) -> dt.datetime | None:
    """When USAspending made an export file, from its name (All_PrimeTransactions_2026-12-19_H11M30S42497617.zip,
    UTC), or None when the name carries no time."""
    m = re.search(r"_(\d{4})-(\d{2})-(\d{2})_H(\d{2})M(\d{2})S(\d{2})", name)
    if not m:
        return None
    return dt.datetime(*(int(x) for x in m.groups()), tzinfo=dt.timezone.utc)


def stale_export_cap(names: list[str], checked_at: dt.datetime) -> dt.date | None:
    """USAspending answers a repeated export request with the file it already made. A file made before this run
    read USAspending's last-updated date may predate that update, so the changes are known complete only
    through the day before it was made. Returns that day for the oldest such file, else None."""
    made = [t for t in (export_made_at(n) for n in names) if t is not None and t < checked_at]
    return min(t.date() for t in made) - dt.timedelta(days=1) if made else None


def download(url: str, dest: str) -> None:
    tmp = dest + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f, 16 * 1024 * 1024)
    os.replace(tmp, dest)


# Deletions (off unless --apply-deletes). The custom exports above carry no delete flag, so a transaction FPDS
# deletes would stay in the copy for good. USAspending's monthly Delta file (FY(All)_All_Contracts_Delta_YYYYMMDD.zip,
# listed by list_monthly_files) marks them: correction_delete_ind = 'D'. When a newer Delta file than the one last
# applied is listed, its 'D' rows become a small delete list (transaction key + the file's date) that load.py apply
# removes from the new base; transactions modified on or after that date are newer than the deletion and are kept.
DELTA_RE = re.compile(r"_Contracts_Delta_(\d{8})\.zip$")


def delta_file(today: dt.date) -> dict | None:
    """{"name", "url", "date"} of the newest contracts Delta file USAspending lists, or None."""
    fy = today.year + (1 if today.month >= 10 else 0)
    listed = http_json(API + "/api/v2/bulk_download/list_monthly_files/",
                       {"agency": "all", "fiscal_year": fy, "type": "contracts"}).get("monthly_files") or []
    found = []
    for f in listed:
        m = DELTA_RE.search(str(f.get("file_name") or ""))
        if m and str(f.get("url") or "").startswith("https://files.usaspending.gov/"):
            found.append({"name": f["file_name"], "url": f["url"],
                          "date": dt.datetime.strptime(m.group(1), "%Y%m%d").date()})
    return max(found, key=lambda f: f["date"]) if found else None


def extract_deletes(zip_path: str, out_csv: str, deleted_on: dt.date) -> int:
    """Write the transaction keys of a Delta zip's 'D' rows to out_csv (contract_transaction_unique_key,deleted_on).
    Reads the CSVs as a stream with the csv module (descriptions hold quoted line breaks)."""
    csv.field_size_limit(1 << 30)
    n = 0
    tmp = out_csv + ".part"
    with zipfile.ZipFile(zip_path) as zf, open(tmp, "w", newline="") as out:
        w = csv.writer(out)
        w.writerow(["contract_transaction_unique_key", "deleted_on"])
        for name in [i.filename for i in zf.infolist() if i.filename.endswith(".csv")]:
            with zf.open(name) as raw:
                rows = csv.reader(io.TextIOWrapper(raw, encoding="utf-8", newline=""))
                header = next(rows, None) or []
                try:
                    flag, key = header.index("correction_delete_ind"), header.index("contract_transaction_unique_key")
                except ValueError:
                    raise ValueError(f"{name}: no correction_delete_ind / contract_transaction_unique_key column")
                for r in rows:
                    if len(r) > max(flag, key) and r[flag].strip().upper() == "D" and r[key].strip():
                        w.writerow([r[key].strip(), str(deleted_on)])
                        n += 1
    os.replace(tmp, out_csv)
    return n


def fetch_deletes(data: str, manifest: dict, today: dt.date) -> tuple[list[str], str | None]:
    """([delete list file names in DATA/changes], Delta file name) for a Delta file not applied yet; ([], None)
    when there is none or the newest one was already applied (manifest deletes_from)."""
    f = delta_file(today)
    if f is None:
        log("deletes: no Delta file listed")
        return [], None
    if manifest.get("deletes_from") == f["name"]:
        log(f"deletes: {f['name']} already applied")
        return [], None
    changes = os.path.join(data, "changes")
    zip_path = os.path.join(changes, f["name"])
    out = f"deletes-{f['date']:%Y%m%d}.csv"
    log(f"deletes: downloading {f['name']}")
    download(f["url"], zip_path)
    try:
        n = extract_deletes(zip_path, os.path.join(changes, out), f["date"])
    finally:
        os.remove(zip_path)  # ~1.2 GB; only the delete list is kept
    log(f"deletes: {n:,} deleted transactions listed in {f['name']}")
    return [out], f["name"]


# Assistance copy (grants, loans, direct payments, other; build_assistance.py), off unless --assistance DIR.
# DIR holds assistance.duckdb (the file the query service reads, USASPENDING_ASSISTANCE_DB), assistance.checked.json
# (the daily check record the query service reads), assistance-state.json (which Delta files are in it) and changes/.
# Each run, under its own lock:
#  1. Monthly Delta files (FY(All)_All_Assistance_Delta_YYYYMMDD.zip, list_monthly_files type "assistance"): new and
#     corrected transactions plus deletions flagged 'D' (the only source of deletions). Each one dated after the
#     copy's data date and not applied yet is applied in date order.
#  2. Daily check: one custom export of every assistance transaction whose last_modified_date is from the copy's
#     checked_through less ASSIST_OVERLAP_DAYS to today, applied as changes; checked_through becomes the day the
#     export covers (today, or less when USAspending handed back a file made before this run). A window longer
#     than one day always holds rows (thousands a day): 0 rows is a broken export, as for contracts (check_rows),
#     and nothing moves. (2026-12-20: the export left out the F001-F010 codes, came back with 0 rows, and was taken
#     for a quiet day; the copy missed every change after 2026-12-04.) Only a one-day window may be empty: then
#     checked_through is recorded in assistance.checked.json (bound to the live file's copy_id), no rebuild.
# A change is applied by building a new file from the live one (never edited), checking it, then renaming it over the
# live one; the previous file stays as assistance.prev.duckdb (a hard link, no copy) for a rollback by hand. Neither
# step can roll a transaction back (build_assistance.py apply skips rows older than the copy's). Any failure leaves
# the live file and checked_through as they were: once checked_through is more than the query service's
# USASPENDING_ASSISTANCE_MAX_AGE_DAYS old, assistance answers pass to live.
ASSIST_DELTA_RE = re.compile(r"_Assistance_Delta_(\d{8})\.zip$")
ASSIST_DB, ASSIST_NEXT, ASSIST_PREV = "assistance.duckdb", "assistance.next.duckdb", "assistance.prev.duckdb"
ASSIST_STATE = "assistance-state.json"
ASSIST_CHECKED = "assistance.checked.json"  # = USASPENDING_ASSISTANCE_DB without .duckdb, plus .checked.json
ASSIST_DUCKDB_MEMORY = "3GB"
# DuckDB takes 80% of the container. With 2g the check's distinct counts over 98 million awards ran out of
# memory on some runs and marked a good copy as failed (2026-12-26).
ASSIST_VERIFY_MEMORY = "6g"
# Every assistance award type code (bulk download's prime_award_types; "-1" is Not Specified), F001-F010 included:
# USAspending files most grant and loan transactions under them now. The same codes as assistance.py's GROUPS (a test
# holds the two equal; sync.py runs on the host without duckdb, so it cannot import assistance.py).
ASSIST_TYPES = ["02", "03", "04", "05", "F001", "F002",   # grants
                "06", "10", "F006", "F007",               # direct payments
                "07", "08", "F003", "F004",               # loans
                "09", "11", "-1", "F005", "F008", "F009", "F010"]  # other (insurance and the rest)
ASSIST_OVERLAP_DAYS = 2  # re-checked before checked_through: a day's changes can load over more than one night


class AssistanceError(Exception):
    pass


def assistance_delta_files(today: dt.date) -> list[dict]:
    """[{"name", "url", "date"}] of every assistance Delta file USAspending lists for this fiscal year, oldest first."""
    fy = today.year + (1 if today.month >= 10 else 0)
    listed = http_json(API + "/api/v2/bulk_download/list_monthly_files/",
                       {"agency": "all", "fiscal_year": fy, "type": "assistance"}).get("monthly_files") or []
    found = []
    for f in listed:
        m = ASSIST_DELTA_RE.search(str(f.get("file_name") or ""))
        if m and str(f.get("url") or "").startswith("https://files.usaspending.gov/"):
            found.append({"name": f["file_name"], "url": f["url"],
                          "date": dt.datetime.strptime(m.group(1), "%Y%m%d").date()})
    return sorted(found, key=lambda f: f["date"])


def read_assistance_state(asst: str) -> dict:
    try:
        with open(os.path.join(asst, ASSIST_STATE)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def write_assistance_state(asst: str, state: dict) -> None:
    tmp = os.path.join(asst, "." + ASSIST_STATE + ".tmp")
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, os.path.join(asst, ASSIST_STATE))


def write_assistance_checked(asst: str, copy_id: str, checked_through: dt.date, **extra) -> None:
    """Record a clean daily check for the live file (the query service reads it; readable by its user)."""
    tmp = os.path.join(asst, "." + ASSIST_CHECKED + ".tmp")
    with open(tmp, "w") as f:
        json.dump({"copy_id": copy_id, "checked_through": str(checked_through),
                   "written_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **extra}, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, os.path.join(asst, ASSIST_CHECKED))


SMALL_CORES = "/sys/devices/cpu_atom/cpus"


def small_cores(path: str = SMALL_CORES) -> list[str]:
    """docker run arguments that keep a build on the processor's efficiency cores, so it runs cooler and leaves the
    fast cores to the servers; none on a machine without them."""
    try:
        with open(path) as f:
            cpus = f.read().strip()
    except OSError:
        return []
    return ["--cpuset-cpus", cpus] if cpus else []


def assistance_cmd(asst: str, image: str, args: list[str], memory: str, local: bool) -> list[str]:
    """build_assistance.py inside the copy's image (DIR mounted at /asst, no network), or with this Python (--local)."""
    if local:
        return [sys.executable, os.path.join(SCRIPTS, "build_assistance.py"),
                *[a.replace("/asst", asst, 1) if a.startswith("/asst") else a for a in args]]
    uid, gid = os.getuid(), os.getgid()
    return ["docker", "run", "--rm", "--init", "--label", LABEL, "--user", f"{uid}:{gid}", "--network", "none",
            "--memory", memory, "--memory-swap", memory, "--cpus", "2", "--cpu-shares", "256", *small_cores(),
            "-v", f"{asst}:/asst", "--entrypoint", "nice", image, "-n", "15", "ionice", "-c3",
            "python", "build_assistance.py", *args]


def verify_assistance(asst: str, image: str, name: str, local: bool) -> dict:
    """build_assistance.py verify on DIR/name: {"ok", "problems", "data_date", "checked_through", "copy_id", ...}
    ({"ok": False} if unreadable)."""
    v = subprocess.run(assistance_cmd(asst, image, ["verify", f"/asst/{name}"], ASSIST_VERIFY_MEMORY, local),
                       stdout=subprocess.PIPE, text=True)
    for line in reversed((v.stdout or "").strip().splitlines()):
        try:
            report = json.loads(line)
        except ValueError:
            continue
        return {**report, "ok": bool(report.get("ok")) and v.returncode == 0}
    return {"ok": False, "problems": [f"verify exit {v.returncode}"]}


def _assistance_live_meta(asst: str, image: str, local: bool) -> dict:
    """The live file's verify report (its checked_through includes the daily check record beside it)."""
    meta = verify_assistance(asst, image, ASSIST_DB, local)
    if not meta.get("ok"):
        raise AssistanceError(f"the live {ASSIST_DB} fails its check ({meta.get('problems')}); not updated")
    return meta


def _apply_assistance(asst: str, image: str, memory: str, local: bool, change_args: list[str], label: str) -> dict:
    """build_assistance.py apply live + change files -> next, check it, rename it over the live file; returns the
    new file's verify report. Raises AssistanceError (the live file unchanged) on any failure."""
    log(f"assistance: applying {label}")
    # The previous file is only a fallback: drop it before writing the next one, so the disk never holds three
    # full copies at once (live, previous and next).
    prev = os.path.join(asst, ASSIST_PREV)
    if os.path.exists(prev):
        os.remove(prev)
    r = subprocess.run(assistance_cmd(asst, image, ["apply", "--db", f"/asst/{ASSIST_DB}", "--out",
                                                    f"/asst/{ASSIST_NEXT}", *change_args,
                                                    "--scratch", "/asst", "--memory", ASSIST_DUCKDB_MEMORY,
                                                    "--threads", "2"], memory, local))
    nxt = os.path.join(asst, ASSIST_NEXT)
    if r.returncode != 0 or not os.path.isfile(nxt):
        if os.path.exists(nxt):
            os.remove(nxt)
        raise AssistanceError(f"build_assistance.py apply failed for {label} (exit {r.returncode}); "
                              f"{ASSIST_DB} unchanged")
    report = verify_assistance(asst, image, ASSIST_NEXT, local)
    if not report.get("ok"):
        os.remove(nxt)
        raise AssistanceError(f"the new assistance copy ({label}) failed its check ({(report or {}).get('problems')}); "
                              f"{ASSIST_DB} unchanged")
    live = os.path.join(asst, ASSIST_DB)
    if os.path.exists(prev):
        os.remove(prev)
    os.link(live, prev)
    os.replace(nxt, live)  # the query service picks the new file up within seconds; running queries finish on the old
    return report


def assistance_deltas(asst: str, image: str, today: dt.date, memory: str, local: bool, live_meta: dict,
                      zips: list[str] | None = None) -> str:
    """Apply every assistance Delta file newer than the copy (or the given zips). Returns a one-line summary;
    raises AssistanceError when something failed (the live file is then unchanged)."""
    state = read_assistance_state(asst)
    changes = os.path.join(asst, "changes")
    if zips:
        todo = []
        for z in zips:
            m = ASSIST_DELTA_RE.search(os.path.basename(z))
            if not m:
                raise AssistanceError(f"{os.path.basename(z)} is not an assistance Delta file")
            dest = os.path.join(changes, os.path.basename(z))
            if os.path.realpath(z) != os.path.realpath(dest):
                shutil.copy(z, dest)
            todo.append({"name": os.path.basename(z), "url": None,
                         "date": dt.datetime.strptime(m.group(1), "%Y%m%d").date()})
    else:
        try:
            listed = assistance_delta_files(today)
        except (OSError, ValueError, KeyError) as e:
            raise AssistanceError(f"listing assistance Delta files failed ({type(e).__name__}: {e})")
        # The copy holds Delta changes through its data date (a Delta file dated D holds those before D): every
        # listed file dated after that day, oldest first.
        held = dt.date.fromisoformat(str(live_meta["data_date"]))
        applied = set(state.get("applied") or [])
        todo = [f for f in listed if f["date"] > held and f["name"] not in applied]
        if not todo:
            return f"assistance: no new Delta file ({len(listed)} listed; copy holds Delta data through {held})"
        try:
            for f in todo:
                log(f"assistance: downloading {f['name']}")
                download(f["url"], os.path.join(changes, f["name"]))
        except (OSError, ValueError) as e:
            raise AssistanceError(f"downloading assistance Delta files failed ({type(e).__name__}: {e})")
    names = [f["name"] for f in todo]
    _apply_assistance(asst, image, memory, local, ["--zip", *(f"/asst/changes/{n}" for n in names)], ", ".join(names))
    through = max(f["date"] for f in todo)
    state = read_assistance_state(asst)
    state.update({"through": str(through), "applied": sorted(set(state.get("applied") or []) | set(names))[-50:],
                  "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    write_assistance_state(asst, state)
    for n in names:
        if os.path.exists(os.path.join(changes, n)):
            os.remove(os.path.join(changes, n))
    return f"assistance: applied {', '.join(names)}; Delta data through {through - dt.timedelta(days=1)}"


def assistance_daily(asst: str, image: str, today: dt.date, memory: str, local: bool, live_meta: dict,
                     wait_minutes: int, max_gap_days: int, since: dt.date | None = None) -> str:
    """The daily check: one export of assistance transactions modified since the copy's checked_through (less the
    overlap), or since `since` (the repair: --assistance-since). Returns a one-line summary; raises AssistanceError
    (nothing changed) on any failure."""
    held = dt.date.fromisoformat(str(live_meta.get("checked_through") or live_meta["data_date"]))
    start = since if since is not None else held - dt.timedelta(days=ASSIST_OVERLAP_DAYS)
    if since is not None and since > held:
        raise AssistanceError(f"--assistance-since {since} is after the copy's checked_through {held}: the days "
                              f"between would never be checked; nothing fetched")
    if (today - start).days > max_gap_days:
        raise AssistanceError(f"the assistance copy is checked only through {held}; fetching {(today - start).days} "
                              f"days of changes exceeds --assistance-max-gap-days {max_gap_days}. Rebuild from full "
                              f"files, or raise the limit for one run")
    window = (start, today + dt.timedelta(days=1))
    checked_at = dt.datetime.now(dt.timezone.utc)
    try:
        status_url = request_export("last_modified_date", window[0], window[1], ALL, ASSIST_TYPES)
        log(f"assistance: export requested (last_modified_date {window[0]} to {window[1]})")
        s = wait_for(status_url, wait_minutes)
    except (SystemExit, OSError, ValueError, KeyError) as e:  # URLError/HTTPError are OSErrors
        raise AssistanceError(f"assistance change export failed ({e}); checked_through stays {held}")
    name = str(s.get("file_url") or "").rsplit("/", 1)[-1]
    # Through today, unless USAspending handed back a file it made earlier (it may predate today's load).
    claim = today
    stale = stale_export_cap([name], checked_at) if name else None
    if stale is not None and stale < claim:
        claim = stale
        log(f"assistance: export file made before this run (reused); checked through {stale} only")
    try:
        rows = int(s.get("total_rows"))
    except (TypeError, ValueError):
        rows = None  # unknown: download it and let apply read what is there
    state = read_assistance_state(asst)
    if rows == 0:
        days = (window[1] - window[0]).days
        if days > 1:
            # Thousands of assistance transactions change every day: an empty multi-day export is a broken one.
            raise AssistanceError(f"assistance export has 0 rows for {days} days ({window[0]} to {window[1]}); "
                                  f"treated as broken, nothing applied; checked_through stays {held}")
        if claim > held:
            write_assistance_checked(asst, live_meta["copy_id"], claim, export=name, rows=0)
        state.update({"checked_through": str(max(claim, held)), "checked_at": checked_at.isoformat(timespec="seconds")})
        write_assistance_state(asst, state)
        return f"assistance: no changed transactions {window[0]} to {window[1]}; checked through {max(claim, held)}"
    if not name or not str(s.get("file_url")).startswith("https://files.usaspending.gov/"):
        raise AssistanceError(f"assistance export finished without a file to download; checked_through stays {held}")
    changes = os.path.join(asst, "changes")
    dest = os.path.join(changes, name)
    try:
        log(f"assistance: export finished, {rows if rows is not None else 'unknown'} rows; downloading {name}")
        download(s["file_url"], dest)
    except (OSError, ValueError) as e:
        raise AssistanceError(f"downloading the assistance export failed ({type(e).__name__}: {e}); "
                              f"checked_through stays {held}")
    try:
        report = _apply_assistance(asst, image, memory, local,
                                   ["--export", f"/asst/changes/{name}", "--since", str(start),
                                    "--checked-through", str(claim)], name)
    finally:
        if os.path.exists(dest):
            os.remove(dest)
    write_assistance_checked(asst, report["copy_id"], dt.date.fromisoformat(str(report["checked_through"])),
                             export=name, rows=rows)
    state.update({"checked_through": str(report["checked_through"]),
                  "checked_at": checked_at.isoformat(timespec="seconds")})
    write_assistance_state(asst, state)
    n = rows if rows is not None else "the"
    return f"assistance: applied {n} changed transactions ({name}); checked through {report['checked_through']}"


def sync_assistance(asst: str, image: str, today: dt.date, memory: str, local: bool,
                    zips: list[str] | None = None, daily: bool = True, wait_minutes: int = 90,
                    max_gap_days: int = 30, since: dt.date | None = None) -> str:
    """Delta files (new ones, or the given zips), then the daily check (unless zips are given or daily is off).
    Each step runs even when the other failed. Returns the summary lines; raises AssistanceError naming every step
    that failed (each failed step left the copy as it was)."""
    live = os.path.join(asst, ASSIST_DB)
    if not os.path.isfile(live):
        raise AssistanceError(f"no {ASSIST_DB} in the assistance folder; build one from full files first")
    live_meta = _assistance_live_meta(asst, image, local)
    changes = os.path.join(asst, "changes")
    os.makedirs(changes, exist_ok=True)
    for f in os.listdir(changes):
        path = os.path.join(changes, f)
        if f.endswith(".part") or time.time() - os.path.getmtime(path) > 14 * 86400:
            os.remove(path)
    for p in (ASSIST_NEXT, ASSIST_NEXT + ".tmp", ASSIST_NEXT + ".tmp.wal"):
        if os.path.exists(os.path.join(asst, p)):
            os.remove(os.path.join(asst, p))
    done, failed = [], []
    try:
        done.append(assistance_deltas(asst, image, today, memory, local, live_meta, zips))
        live_meta = _assistance_live_meta(asst, image, local)
    except AssistanceError as e:
        failed.append(str(e))
    if daily and not zips:
        try:
            done.append(assistance_daily(asst, image, today, memory, local, live_meta, wait_minutes, max_gap_days,
                                         since))
        except AssistanceError as e:
            failed.append(str(e))
    for line in done:
        log(line)
    if failed:
        raise AssistanceError("; ".join(failed))
    return "assistance: up to date"


def write_manifest(data: str, manifest: dict) -> None:
    tmp = os.path.join(data, ".manifest.json.tmp")
    with open(tmp, "w") as f:
        json.dump(manifest, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, os.path.join(data, "manifest.json"))


SCRIPTS = os.path.dirname(os.path.realpath(__file__))
SLIM, HOT = "fts-slim.sqlite", "hot.duckdb"
BUILDERS = {SLIM: "build_slim_fts.py", HOT: "build_hot.py"}
# Sizes to plan for when no earlier copy of a derived file is on the fast disk to measure.
DEFAULT_BYTES = {SLIM: 15e9, HOT: 30e9}


class DerivedError(Exception):
    pass


def alert(msg: str) -> None:
    line = f"ALERT: {msg}"
    print(time.strftime("%H:%M:%S"), line, flush=True)
    print(line, file=sys.stderr, flush=True)


class DockerRunner:
    """Runs a builder script inside the copy's image: data read-only, the fast disk writable, no network."""

    data_path, hot_path = "/data", "/hot"

    def __init__(self, data: str, hot: str, image: str, cpus: str = "2"):
        self.data, self.hot, self.image, self.cpus = data, hot, image, cpus

    def __call__(self, script: str, args: list[str], memory: str, base: str, capture: bool = False):
        uid, gid = os.getuid(), os.getgid()
        tmp = f"{self.hot_path}/{base}/.tmp"
        cmd = ["docker", "run", "--rm", "--init", "--label", LABEL, "--user", f"{uid}:{gid}", "--network", "none",
               "--memory", memory, "--memory-swap", memory, "--cpus", self.cpus, "--cpu-shares", "256", *small_cores(),
               "-e", f"SQLITE_TMPDIR={tmp}", "-e", f"TMPDIR={tmp}", "-e", "PYTHONUNBUFFERED=1",
               "-v", f"{self.data}:{self.data_path}:ro", "-v", f"{self.hot}:{self.hot_path}",
               "-v", f"{SCRIPTS}:/scripts:ro", "--entrypoint", "nice", self.image,
               "-n", "15", "ionice", "-c3", "python", f"/scripts/{script}", *args]
        return subprocess.run(cmd, stdout=subprocess.PIPE if capture else None, text=True)


class LocalRunner:
    """Runs a builder with this Python, for tests and for hosts with duckdb installed."""

    def __init__(self, data: str, hot: str):
        self.data_path, self.hot_path = data, hot

    def __call__(self, script: str, args: list[str], memory: str, base: str, capture: bool = False):
        tmp = os.path.join(self.hot_path, base, ".tmp")
        env = {**os.environ, "SQLITE_TMPDIR": tmp, "TMPDIR": tmp}
        return subprocess.run([sys.executable, os.path.join(SCRIPTS, script), *args],
                              stdout=subprocess.PIPE if capture else None, text=True, env=env)


def builder_args(runner, kind: str, base: str, data_date: str, verify: bool) -> list[str]:
    if kind == SLIM:
        args = ["--data", runner.data_path, "--hot", runner.hot_path, "--base", base]
        return args + (["--verify-only"] if verify else [])
    args = ["--src", runner.data_path, "--out", runner.hot_path, "--base", base, "--data-date", data_date,
            "--threads", "2", "--memory", "3GB"]
    return args + (["--verify"] if verify else [])


def verify_derived(runner, hot: str, kind: str, base: str, data_date: str) -> dict:
    """{"present", "valid", "report"} for one derived file of `base`, checked by its own builder."""
    path = os.path.join(hot, base, kind)
    if not os.path.isfile(path):
        return {"present": False, "valid": False, "report": None}
    r = runner(BUILDERS[kind], builder_args(runner, kind, base, data_date, verify=True), "2g", base, capture=True)
    report = None
    for line in reversed((r.stdout or "").strip().splitlines()):
        try:
            report = json.loads(line)
            break
        except ValueError:
            continue
    return {"present": True, "valid": r.returncode == 0 and bool(report and report.get("ok")), "report": report}


def base_dirs(path: str) -> list[str]:
    try:
        return sorted(d for d in os.listdir(path) if d.startswith("base-") and os.path.isdir(os.path.join(path, d)))
    except FileNotFoundError:
        return []


def live_base(data: str) -> str | None:
    try:
        with open(os.path.join(data, "manifest.json")) as f:
            return json.load(f).get("base")
    except (OSError, ValueError):
        return None


def clean_hot(data: str, hot: str, keep: set[str], dry_run: bool = False) -> list[str]:
    """Delete derived folders of bases not in `keep`. The live base (re-read from the manifest now) is always kept."""
    keep = set(keep) | {live_base(data)}
    gone = []
    for d in base_dirs(hot):
        if d in keep:
            continue
        gone.append(d)
        if not dry_run:
            shutil.rmtree(os.path.join(hot, d), ignore_errors=True)
            log(f"removed derived files of {d}")
    return gone


def clean_tmp(hot: str, base: str) -> None:
    folder = os.path.join(hot, base)
    if not os.path.isdir(folder):
        return
    for f in os.listdir(folder):
        p = os.path.join(folder, f)
        if f in (".tmp", ".spill"):
            shutil.rmtree(p, ignore_errors=True)
        elif f.endswith((".tmp", ".tmp.wal", ".tmp-journal")):
            os.remove(p)


def clean_stale(data: str, hot: str, live: str) -> None:
    """Remove what an earlier failed run left: unfinished bases (base-*.tmp), apply scratch, partial downloads,
    builder temp folders, and finished bases that never went live beyond the newest one (kept for --promote).
    Called only while holding the run lock, so no other run is using any of it."""
    for d in os.listdir(data):
        p = os.path.join(data, d)
        if d.startswith("base-") and d.endswith(".tmp") and os.path.isdir(p):
            shutil.rmtree(p, ignore_errors=True)
            log(f"removed unfinished base {d}")
    scratch = os.path.join(data, "scratch")
    if os.path.isdir(scratch):
        for f in os.listdir(scratch):
            p = os.path.join(scratch, f)
            shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else os.remove(p)
            log(f"removed leftover scratch {f}")
    changes = os.path.join(data, "changes")
    if os.path.isdir(changes):
        for f in os.listdir(changes):
            if f.endswith(".part"):
                os.remove(os.path.join(changes, f))
                log(f"removed partial download {f}")
    others = sorted((d for d in base_dirs(data) if d != live and not d.endswith(".tmp")),
                    key=lambda d: os.path.getmtime(os.path.join(data, d)))
    for d in others[:-1]:
        shutil.rmtree(os.path.join(data, d), ignore_errors=True)
        log(f"removed old base {d}")
    for d in base_dirs(hot):
        clean_tmp(hot, d)


def dir_bytes(path: str) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def free_bytes(path: str) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def needed_bytes(hot: str, live: str | None, kinds: list[str], min_free_gb: float) -> int:
    est = 0.0
    for k in kinds:
        p = os.path.join(hot, live or "", k)
        est += 1.15 * (os.path.getsize(p) if live and os.path.isfile(p) else DEFAULT_BYTES[k])
    return int(max(min_free_gb * 1e9, est)) if kinds else 0


def ensure_derived(runner, data: str, hot: str, base: str, data_date: str, *, min_free_gb: float = 40,
                   slim_memory: str = "2g", hot_memory: str = "4g") -> None:
    """Make HOT/<base>/fts-slim.sqlite and hot.duckdb present and valid for `base`, or raise DerivedError."""
    live = live_base(data)
    todo = []
    for kind in (SLIM, HOT):
        st = verify_derived(runner, hot, kind, base, data_date)
        if st["valid"]:
            log(f"{kind} for {base}: present and valid, kept")
        else:
            if st["present"]:
                log(f"{kind} for {base}: present but not valid ({(st['report'] or {}).get('problems')}); rebuilding")
            todo.append(kind)
    if not todo:
        return
    clean_hot(data, hot, {live, base} - {None})
    need, free = needed_bytes(hot, live, todo, min_free_gb), free_bytes(hot)
    if free < need:
        raise DerivedError(f"fast disk has {free / 1e9:.0f} GB free, building {', '.join(todo)} needs "
                           f"{need / 1e9:.0f} GB")
    log(f"fast disk: {free / 1e9:.0f} GB free, about {need / 1e9:.0f} GB needed")
    for kind in todo:
        os.makedirs(os.path.join(hot, base, ".tmp"), exist_ok=True)
        t = time.time()
        log(f"building {kind} for {base}")
        mem = slim_memory if kind == SLIM else hot_memory
        r = runner(BUILDERS[kind], builder_args(runner, kind, base, data_date, verify=False), mem, base)
        if r.returncode != 0:
            raise DerivedError(f"{BUILDERS[kind]} failed for {base} (exit {r.returncode})")
        st = verify_derived(runner, hot, kind, base, data_date)
        if not st["valid"]:
            raise DerivedError(f"{kind} for {base} failed its check: {(st['report'] or {}).get('problems')}")
        log(f"{kind} for {base}: built and checked in {(time.time() - t) / 60:.0f} min")
        clean_tmp(hot, base)


def check(runner, data: str, hot: str, min_free_gb: float) -> int:
    """Read-only: are the live base's derived files present and valid; what would a run delete or rebuild."""
    with open(os.path.join(data, "manifest.json")) as f:
        m = json.load(f)
    base, data_date = m["base"], str(m.get("data_date"))
    out = {"live_base": base, "data_date": data_date}
    todo = []
    for kind in (SLIM, HOT):
        st = verify_derived(runner, hot, kind, base, data_date)
        out[kind] = st
        if not st["valid"]:
            todo.append(kind)
    out["would_rebuild"] = todo
    out["derived_folders"] = base_dirs(hot)
    out["would_delete_before_next_build"] = clean_hot(data, hot, {base}, dry_run=True)
    out["fast_disk_free_gb"] = round(free_bytes(hot) / 1e9, 1)
    out["next_build_needs_gb"] = round(needed_bytes(hot, base, [SLIM, HOT], min_free_gb) / 1e9, 1)
    print(json.dumps(out, indent=1, default=str), flush=True)
    return 0 if not todo else 1


def make_live(data: str, manifest: dict, new: str, data_date: str, changes_through: str | None) -> dict:
    """Point the manifest at `new`. changes_through: the day its changes are known complete (None: unknown,
    e.g. a full rebuild, so the next run works it out from the base's own files)."""
    with open(os.path.join(data, new, "base.json")) as f:
        info = json.load(f)
    d = dt.date.fromisoformat(data_date)
    manifest.update({"base": new, "data_date": data_date, "last_updated": d.strftime("%m/%d/%Y"),
                     "last_modified": info.get("last_modified")})
    if changes_through:
        manifest["changes_through"] = changes_through
    else:
        manifest.pop("changes_through", None)
    write_manifest(data, manifest)
    log(f"live: {new} ({info.get('transactions'):,} transactions, changes through {changes_through or 'unknown'})")
    return info


# DuckDB's own limit inside the apply container's cap (--apply-memory, 6g): 2026-12-19's 312,491 changes failed
# at 3GB.
APPLY_DUCKDB_MEMORY = "4GB"


def apply_cmd(data: str, image: str, live: str, new: str, names: list[str], memory: str,
              deletes: list[str] | None = None) -> list[str]:
    uid, gid = os.getuid(), os.getgid()
    zips = ["--zip", *(f"/data/changes/{n}" for n in names)]  # load.py takes them all after one --zip
    if deletes:
        zips += ["--deletes", *(f"/data/changes/{n}" for n in deletes)]
    return ["docker", "run", "--rm", "--init", "--label", LABEL, "--user", f"{uid}:{gid}", "--network", "none",
            "--memory", memory, "--memory-swap", memory, "--cpus", "2", "--cpu-shares", "256", *small_cores(),
            "-v", f"{data}:/data", "--entrypoint", "python", image, "load.py", "apply",
            "--base", f"/data/{live}", "--out", f"/data/{new}", *zips,
            "--scratch", "/data/scratch", "--memory", APPLY_DUCKDB_MEMORY, "--threads", "2"]


def main(argv: list[str] | None = None, runner=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data", default="/var/lib/usaspending-copy")
    p.add_argument("--hot", default="/var/lib/usaspending-copy-hot", help="fast disk for derived files")
    p.add_argument("--image", default="mcp-origin/usaspending-copy:live")
    p.add_argument("--max-gap-days", type=int, default=30,
                   help="refuse (exit 4) when the changes to fetch go back further than this; see --since")
    p.add_argument("--since", type=dt.date.fromisoformat, metavar="YYYY-MM-DD",
                   help="fetch changes from this day instead of the last good run's (no gap limit)")
    p.add_argument("--wait-minutes", type=int, default=90, help="per export")
    p.add_argument("--max-refetch-ranges", type=int, default=MAX_REFETCH_RANGES,
                   help="re-fetch at most this many runs of listed days this run (one export each; for a catch-up run)")
    p.add_argument("--min-rows-per-day", type=int, default=MIN_ROWS_PER_DAY,
                   help="refuse (exit 6) a changed-records export with fewer rows per day of its window")
    p.add_argument("--zip", help="apply this already-downloaded change file instead of requesting one")
    p.add_argument("--check", action="store_true", help="check the live base's derived files; change nothing")
    p.add_argument("--promote", metavar="BASE", help="make this existing base folder live (derived files first)")
    p.add_argument("--data-date", help="with --promote: the data date to publish (default today)")
    p.add_argument("--changes-through", help="with --promote: the day the base's changes are complete "
                   "(default: worked out from its base.json by the next run)")
    p.add_argument("--apply-deletes", action="store_true",
                   help="also apply FPDS deletions from USAspending's newest Delta file when it was not applied yet "
                        "(downloads ~1.2 GB once per Delta file); off by default")
    p.add_argument("--min-free-gb", type=float, default=40, help="free space the fast disk needs before a build")
    p.add_argument("--hot-memory", default="5g", help="memory cap for the hot.duckdb build (DuckDB itself: 3GB)")
    p.add_argument("--apply-memory", default="6g", help="memory cap for load.py apply (DuckDB itself: 4GB)")
    p.add_argument("--slim-memory", default="2g", help="memory cap for the slim index build")
    p.add_argument("--local", action="store_true", help="run builders with this Python instead of the image")
    p.add_argument("--assistance", metavar="DIR",
                   help="also bring the assistance copy in DIR up to date: new assistance Delta files, then a daily "
                        "export of changed assistance transactions (after the contracts run; a failure there exits 8 "
                        "and leaves it unchanged)")
    p.add_argument("--assistance-only", action="store_true", help="with --assistance: skip the contracts run")
    p.add_argument("--assistance-zip", nargs="+", help="with --assistance: apply these Delta files instead of "
                                                       "listing USAspending's")
    p.add_argument("--assistance-memory", default="5g", help="memory cap for the assistance apply (DuckDB: 3GB)")
    p.add_argument("--assistance-max-gap-days", type=int, default=30,
                   help="refuse (exit 8) a daily assistance check reaching back further than this")
    p.add_argument("--assistance-no-daily", action="store_true",
                   help="with --assistance: Delta files only, no daily export check")
    p.add_argument("--assistance-since", type=dt.date.fromisoformat, metavar="YYYY-MM-DD",
                   help="with --assistance: the repair. The daily export starts on this day instead of the copy's "
                        "checked_through (still within --assistance-max-gap-days), and checked_through becomes "
                        "exactly the day it covers, even when that is earlier than the copy claimed")
    args = p.parse_args(argv)
    if args.assistance_since and (args.assistance_no_daily or args.assistance_zip or not args.assistance):
        p.error("--assistance-since needs --assistance DIR and the daily export (not --assistance-no-daily or "
                "--assistance-zip)")
    data = os.path.realpath(args.data)
    hot = os.path.realpath(args.hot)
    if runner is None:
        runner = LocalRunner(data, hot) if args.local else DockerRunner(data, hot, args.image)
    if args.check:
        return check(runner, data, hot, args.min_free_gb)
    if args.assistance_only:
        if not args.assistance:
            p.error("--assistance-only needs --assistance DIR")
        return run_assistance(args)
    code = run_contracts(args, data, hot, runner)
    if args.assistance:  # independent of the contracts result: its own files, lock and exit code
        a = run_assistance(args)
        return code if code != 0 else a
    return code


def run_assistance(args) -> int:
    """The assistance step under its own lock: 0 done (or nothing new), 3 locked, 8 failed (copy unchanged)."""
    asst = os.path.realpath(args.assistance)
    lock = open(os.path.join(asst, ".sync.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        alert("another assistance sync is running; nothing done")
        return 3
    try:
        log(sync_assistance(asst, args.image, dt.date.today(), args.assistance_memory, args.local,
                            args.assistance_zip, daily=not args.assistance_no_daily, wait_minutes=args.wait_minutes,
                            max_gap_days=args.assistance_max_gap_days, since=args.assistance_since))
    except AssistanceError as e:
        alert(str(e))
        return 8
    return 0


def run_contracts(args, data: str, hot: str, runner) -> int:
    lock = open(os.path.join(data, ".sync.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        alert("another sync is running; nothing done")
        return 3
    if os.path.exists(os.path.join(data, "DISABLED")):
        log("DISABLED present; the copy is switched off, syncing anyway so it stays current")
    with open(os.path.join(data, "manifest.json")) as f:
        manifest = json.load(f)
    live = manifest["base"]
    os.makedirs(hot, exist_ok=True)
    clean_stale(data, hot, live)

    deletes: list[str] = []
    deletes_from = None
    deletes_failed = False
    refetched: list[tuple[dt.date, dt.date]] = []
    if args.promote:
        new = args.promote
        if not os.path.isfile(os.path.join(data, new, "base.json")) or new.endswith(".tmp"):
            alert(f"{new} is not a finished base folder")
            return 2
        data_date = args.data_date or str(dt.date.today())
        changes_through = args.changes_through
    else:
        os.makedirs(os.path.join(data, "changes"), exist_ok=True)
        if args.zip:
            # A hand-picked change file covers no known window: the data date and changes_through stay as they are.
            names = [os.path.basename(args.zip)]
            if os.path.dirname(os.path.realpath(args.zip)) != os.path.join(data, "changes"):
                shutil.copy(args.zip, os.path.join(data, "changes", names[0]))
            data_date = str(manifest.get("data_date"))
            changes_through = manifest.get("changes_through")
        else:
            today = dt.date.today()
            through = covered_through(data, manifest)
            try:
                win = change_windows(today, through, args.max_gap_days, args.since)
            except GapError as e:
                alert(f"{e}. Nothing fetched; {live} stays live with data date {manifest.get('data_date')} and "
                      f"the copy passes through to the live API once that is too old. Either rebuild the base "
                      f"from full files, or fetch the gap in one export: sync.py --since YYYY-MM-DD")
                return 4
            try:
                # Changes are complete only through the day USAspending says it last updated (never later than
                # today): the data date and changes_through never claim a day USAspending has not finished loading.
                checked_at = dt.datetime.now(dt.timezone.utc)
                upstream = usaspending_last_updated()
                names = [fetch_export(data, "changed records", "last_modified_date", win["modified"], ALL,
                                      args.wait_minutes, args.min_rows_per_day),
                         fetch_export(data, "DoD released records", "action_date", win["dod_actions"], DOD,
                                      args.wait_minutes, 1)]
                for a, b in refetch_ranges(data, args.max_refetch_ranges)[1]:
                    # Days whose totals were off from live: re-fetch them whole (rows replace by transaction key).
                    try:
                        names.append(fetch_export(data, f"re-fetch {a} to {b}", "action_date", (a, b), ALL,
                                                  args.wait_minutes))
                        refetched.append((a, b))
                    except (SystemExit, OSError, ValueError, KeyError) as e:
                        alert(f"re-fetch of {a} to {b} failed ({e}); left for the next run")
            except SmallExportError as e:
                alert(f"{e}. Treated as an incomplete export: nothing applied; {live} stays live with data date "
                      f"{manifest.get('data_date')}; the next run fetches from {win['modified'][0]} again")
                return 6
            except (SystemExit, OSError, ValueError, KeyError) as e:  # URLError/HTTPError are OSErrors
                alert(f"change export failed: {e}. Nothing applied; {live} stays live with data date "
                      f"{manifest.get('data_date')}; the next run fetches from {win['modified'][0]} again")
                return 5
            claim = min(today, upstream)
            if upstream < today:
                log(f"USAspending last updated {upstream}: data date and changes_through capped there")
            stale = stale_export_cap(names, checked_at)
            if stale is not None and stale < claim:
                # 2026-12-19: a rerun got the 11:30 file back after USAspending's 12-19 update and claimed 12-19.
                claim = stale
                log(f"an export file was made before this run (USAspending reused it): data date and "
                    f"changes_through capped at {stale}; the next run fetches from there")
            data_date = changes_through = str(claim)
            if args.apply_deletes:
                try:
                    deletes, deletes_from = fetch_deletes(data, manifest, today)
                except (OSError, ValueError, KeyError, zipfile.BadZipFile) as e:
                    deletes_failed = True
                    alert(f"delete list failed ({type(e).__name__}: {e}); changes applied without deletions, "
                          f"the next run tries again")

        need = 1.1 * dir_bytes(os.path.join(data, live)) + 20e9
        if free_bytes(data) < need:
            alert(f"{data} has {free_bytes(data) / 1e9:.0f} GB free, a new base needs about {need / 1e9:.0f} GB; "
                  f"{live} stays live")
            return 2
        new = f"base-{time.strftime('%Y%m%d-%H%M')}"
        os.makedirs(os.path.join(data, "scratch"), exist_ok=True)
        log(f"applying changes: {live} -> {new}")
        r = subprocess.run(apply_cmd(data, args.image, live, new, names, args.apply_memory, deletes))
        if r.returncode != 0:
            shutil.rmtree(os.path.join(data, new + ".tmp"), ignore_errors=True)
            alert(f"load.py apply failed (exit {r.returncode}); {live} stays live (data date "
                  f"{manifest.get('data_date')})")
            return 2

    # The new base goes live only with both derived files built and checked; otherwise the old base stays live.
    try:
        ensure_derived(runner, data, hot, new, data_date, min_free_gb=args.min_free_gb,
                       slim_memory=args.slim_memory, hot_memory=args.hot_memory)
    except DerivedError as e:
        clean_tmp(hot, new)
        alert(f"{e}")
        alert(f"{new} NOT made live; {live} stays live (data date {manifest.get('data_date')}). "
              f"Fix, then: sync.py --promote {new} --data-date {data_date}"
              + (f" --changes-through {changes_through}" if changes_through else ""))
        return 2

    if deletes_from:
        manifest["deletes_from"] = deletes_from
    make_live(data, manifest, new, data_date, changes_through)
    if refetched:
        clear_refetch(data, refetched)
        log(f"re-fetched days applied: {', '.join(f'{a} to {b}' for a, b in refetched)}")

    # Keep the new base and the one it replaced; readers finish on the old one within seconds.
    keep = {new, live}
    for d in base_dirs(data):
        if d not in keep and not d.endswith(".tmp"):
            shutil.rmtree(os.path.join(data, d), ignore_errors=True)
            log(f"removed old base {d}")
    clean_hot(data, hot, keep)
    changes = os.path.join(data, "changes")
    if os.path.isdir(changes):
        for f in os.listdir(changes):
            path = os.path.join(changes, f)
            if time.time() - os.path.getmtime(path) > 14 * 86400:
                os.remove(path)
    return 7 if deletes_failed else 0


if __name__ == "__main__":
    sys.exit(main())
