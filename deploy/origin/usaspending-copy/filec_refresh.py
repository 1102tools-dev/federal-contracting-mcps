#!/usr/bin/env python3
"""Monthly File C refresh: the current and the previous fiscal year, one download per agency, then stage, build and
verify (build_filec.py) and rename the new file over the live one.

    filec_refresh.py --dir DIR --out DIR/filec.duckdb            the monthly run (usaspending-copy-filec.timer)
    filec_refresh.py --dir DIR --out DIR/filec.duckdb --dry-run  what it would fetch; no request, no build
    filec_refresh.py --dir DIR --out DIR/filec.duckdb --build-only   stage + build from the zips already there

DIR is the File C folder the agency downloader filled:
  agency_ids.txt            one agency per line: "ID CODE" (USAspending's internal toptier id, its toptier code)
  agency_done.log           the downloader's log; this adds "empty FY{N} CODE" when an agency has no rows
  zips-agency/FY{N}/        CODE_FY{N}Q1-P12_CODE_TAS_AccountBreakdownByAward_*.zip, one per agency
  stage/                    build_filec.py's staged years (filec-FY{N}.parquet + .json); older years staged by hand
                            (FY2017-FY2019 from whole-year zips) stay as they are
  refresh_done.log          this script's record: "FY{N} CODE YYYY-MM ..." per agency fetched in a month's run, so a
                            run that stopped (a block, a stop, the busy wait) resumes without asking again

For each fiscal year and agency: POST /api/v2/download/accounts/ (treasury_account, award_financial, fy N, period 12,
that agency), poll its status until finished, download the zip, check it (zipfile.testzip) and keep it beside the
older one (stage keeps the newest per agency). An agency whose download fails keeps its older zip and the run
carries on (exit 5 at the end). Then, for each year with a new zip, build_filec.py stage on its folder, and one
build_filec.py build (which runs verify with the agency list: a listed agency missing from a year stops it and the
live file stays). Only after a good build do the older zips of the refreshed agencies move to zips-superseded/FY<year>/ (kept, never deleted).

Pacing (USAspending's rules for this client): one request at a time, never parallel; at least --gap seconds (2 at
the least, 3 by default) between any two requests, polls and downloads included; polls 5 s apart for the first
half minute, then 30 s. A 403, a 429 or an "Access Denied" answer stops the run at once (exit 2), never retried.
Before each request it waits while another USAspending job is active (the contracts sync, the compare, the
reference refreshes) or the pause file exists, at most --max-wait-hours in all (then exit 4).

Builders run in the copy's image with no network (as sync.py's), or with this Python (--local). Stdlib only.

Exit codes: 0 done; 2 blocked (stopped); 3 another run holds the lock; 4 waited too long for other jobs;
5 built, but some agencies' downloads failed (their older zips were used); 6 stage or build failed (live file kept).
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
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
UA = "1102tools-filec-refresh/1.0"
MIN_GAP = 2.0
BUSY_UNITS = ["usaspending-copy-sync", "usaspending-copy-compare", "usaspending-ref-toptier", "usaspending-ref-cfda",
              "usaspending-ref-glossary", "usaspending-copy-subawards"]
PAUSE_FILE = "/run/usaspending-pause"
LABEL = "mcp-origin.job=usaspending-copy-filec"
SCRIPTS = os.path.dirname(os.path.realpath(__file__))
ZIP_RE = re.compile(r"^([0-9A-Za-z]+)_FY(\d{4}).*_(\d{4}-\d{2}-\d{2})_H(\d{2})M(\d{2})S(\d+)\.zip$")


class Blocked(Exception):
    """USAspending refused this client (403, 429 or Access Denied): stop, never retry."""


class Failed(Exception):
    """One agency's download failed; its older zip stays."""


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def fiscal_year(day: dt.date) -> int:
    return day.year + 1 if day.month >= 10 else day.year


def default_years(today: dt.date) -> list[int]:
    fy = fiscal_year(today)
    return [fy - 1, fy]


def read_agencies(path: str) -> list[tuple[str, str]]:
    """[(USAspending's toptier id, toptier code)] from agency_ids.txt ("ID CODE" per line; # comments)."""
    out = []
    with open(path) as f:
        for line in f:
            w = line.split("#", 1)[0].split()
            if len(w) >= 2:
                out.append((w[0], w[1]))
    return out


def done_this_month(path: str, month: str) -> set[tuple[int, str]]:
    out = set()
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                w = line.split()
                if len(w) >= 3 and w[0].startswith("FY") and w[2] == month:
                    out.add((int(w[0][2:]), w[1]))
    return out


def append(path: str, line: str) -> None:
    with open(path, "a") as f:
        f.write(line + "\n")


def systemd_busy() -> bool:
    if os.path.exists(PAUSE_FILE):
        return True
    for u in BUSY_UNITS:
        try:
            st = subprocess.run(["systemctl", "show", "-p", "ActiveState", "--value", u], capture_output=True,
                                text=True, timeout=30).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return False
        if st in ("active", "activating", "reloading"):
            return True
    return False


class Client:
    """Every request to USAspending goes through here: one at a time, at least `gap` seconds apart, a block stops."""

    def __init__(self, gap: float, busy=systemd_busy, max_wait_s: float = 12 * 3600, sleep=time.sleep,
                 clock=time.monotonic, opener=urllib.request.urlopen):
        self.gap, self.busy, self.sleep, self.clock, self.opener = max(gap, MIN_GAP), busy, sleep, clock, opener
        self.wait_left = max_wait_s
        self.last = None
        self.requests = 0

    def _pace(self) -> None:
        while self.busy():
            if self.wait_left <= 0:
                raise TimeoutError("other USAspending jobs stayed active past --max-wait-hours")
            log("another USAspending job is active; waiting")
            self.sleep(60)
            self.wait_left -= 60
        if self.last is not None:
            left = self.gap - (self.clock() - self.last)
            if left > 0:
                self.sleep(left)
        self.last = self.clock()
        self.requests += 1

    def _open(self, url: str, body: dict | None, timeout: int):
        self._pace()
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json", "User-Agent": UA})
        try:
            return self.opener(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            text = ""
            try:
                text = e.read(2000).decode("utf-8", "replace")
            except Exception:  # noqa: BLE001 - the body is only for the message
                pass
            if e.code in (403, 429) or "Access Denied" in text:
                raise Blocked(f"HTTP {e.code} from {url.split('?')[0]}") from None
            raise Failed(f"HTTP {e.code}: {text[:160]}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise Failed(f"{type(e).__name__}: {e}") from None

    def json(self, url: str, body: dict | None = None, timeout: int = 120) -> dict:
        with self._open(url, body, timeout) as r:
            raw = r.read().decode("utf-8", "replace")
        if "Access Denied" in raw:
            raise Blocked(f"Access Denied from {url.split('?')[0]}")
        try:
            return json.loads(raw)
        except ValueError:
            raise Failed(f"not JSON: {raw[:160]}") from None

    def download(self, url: str, dest: str) -> None:
        tmp = dest + ".part"
        with self._open(url, None, 600) as r, open(tmp, "wb") as f:
            head = r.read(4096)
            if b"Access Denied" in head:
                raise Blocked(f"Access Denied from {url.split('?')[0]}")
            f.write(head)
            shutil.copyfileobj(r, f, 16 * 1024 * 1024)
        os.replace(tmp, dest)


def request_body(fy: int, agency_id: str) -> dict:
    return {"account_level": "treasury_account",
            "filters": {"submission_types": ["award_financial"], "fy": str(fy), "period": 12, "agency": agency_id},
            "file_format": "csv"}


def zip_ok(path: str) -> bool:
    try:
        with zipfile.ZipFile(path) as z:
            return z.testzip() is None and any(n.lower().endswith(".csv") for n in z.namelist())
    except (zipfile.BadZipFile, OSError):
        return False


def fetch_agency(client: Client, fy: int, agency_id: str, code: str, folder: str, wait_minutes: int) -> tuple:
    """(rows, file name or None when the agency has no rows). Raises Failed or Blocked."""
    r = client.json(API + "/api/v2/download/accounts/", request_body(fy, agency_id))
    status_url = r.get("status_url")
    if not status_url:
        raise Failed(f"no status_url: {json.dumps(r)[:160]}")
    deadline = client.clock() + wait_minutes * 60
    n = 0
    while True:
        n += 1
        client.sleep(5 if n <= 6 else 30)
        st = client.json(status_url)
        if st.get("status") == "finished":
            break
        if st.get("status") == "failed":
            raise Failed(f"generation failed: {str(st.get('message'))[:160]}")
        if client.clock() > deadline:
            raise Failed(f"not finished after {wait_minutes} min")
    rows = st.get("total_rows")
    if rows in (0, "0"):
        return 0, None
    url = st.get("file_url") or ""
    name = f"{code}_{url.rsplit('/', 1)[-1]}"
    if not name.endswith(".zip"):
        raise Failed(f"unexpected file_url {url[:160]}")
    dest = os.path.join(folder, name)
    client.download(url, dest)
    if not zip_ok(dest):
        os.remove(dest)
        raise Failed(f"{name} is not a sound zip")
    return rows, name


def superseded(folder: str) -> list[str]:
    """Zips in folder that a newer zip of the same agency replaces (stage would leave them out)."""
    groups: dict = {}
    for name in os.listdir(folder):
        m = ZIP_RE.match(name)
        if m:
            key = f"{m.group(3)}T{m.group(4)}{m.group(5)}{m.group(6).ljust(8, '0')}"
            groups.setdefault(m.group(1), []).append((key, name))
    out = []
    for items in groups.values():
        out += [n for _, n in sorted(items)[:-1]]
    return sorted(out)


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


def builder(args, script_args: list[str]) -> int:
    """build_filec.py with DIR at /filec and the output folder at /out (in the image, no network), or locally."""
    d, outdir = os.path.realpath(args.dir), os.path.dirname(os.path.realpath(args.out))
    if args.local:
        mapped = [a.replace("/filec", d, 1) if a.startswith("/filec") else
                  a.replace("/out", outdir, 1) if a.startswith("/out") else a for a in script_args]
        cmd = [sys.executable, os.path.join(SCRIPTS, "build_filec.py"), *mapped]
    else:
        uid, gid = os.getuid(), os.getgid()
        cmd = ["docker", "run", "--rm", "--init", "--label", LABEL, "--user", f"{uid}:{gid}", "--network", "none",
               "--memory", args.memory_cap, "--memory-swap", args.memory_cap, "--cpus", "2", "--cpu-shares", "256",
               *small_cores(),
               "-e", "TMPDIR=/filec/stage", "-v", f"{d}:/filec", "-v", f"{outdir}:/out",
               "-v", f"{SCRIPTS}:/scripts:ro", "--entrypoint", "nice", args.image, "-n", "15", "ionice", "-c3",
               "python", "/scripts/build_filec.py", *script_args]
    log("run: build_filec.py " + " ".join(script_args))
    return subprocess.run(cmd).returncode


def stage_and_build(args, years: list[int]) -> bool:
    lists = ["--agencies", "/filec/agency_ids.txt", "--done-log", "/filec/agency_done.log"]
    for fy in years:
        folder = os.path.join(args.dir, "zips-agency", f"FY{fy}")
        if not os.path.isdir(folder) or not any(n.endswith(".zip") for n in os.listdir(folder)):
            log(f"FY{fy}: no agency zips; not staged")
            continue
        if builder(args, ["stage", f"/filec/zips-agency/FY{fy}", "/filec/stage", "--fy", str(fy),
                          "--threads", "2", "--memory", args.memory, *lists]) != 0:
            log(f"ALERT FY{fy}: stage failed; the live file stays")
            return False
    out = "/out/" + os.path.basename(args.out)
    if builder(args, ["build", "/filec/stage", out, "--threads", "2", "--memory", args.memory, *lists]) != 0:
        log("ALERT build or verify failed; the live file stays")
        return False
    return True


def main(argv: list[str] | None = None, client: Client | None = None, today: dt.date | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dir", required=True, help="the File C folder (agency_ids.txt, zips-agency/, stage/)")
    p.add_argument("--out", required=True, help="the built DuckDB file the query service reads (USASPENDING_FILEC_DB)")
    p.add_argument("--years", type=int, nargs="+", help="fiscal years (default: the previous and the current one)")
    p.add_argument("--gap", type=float, default=3.0, help=f"seconds between requests (at least {MIN_GAP:g})")
    p.add_argument("--wait-minutes", type=int, default=60, help="per agency download generation")
    p.add_argument("--max-wait-hours", type=float, default=12, help="total wait for other USAspending jobs")
    p.add_argument("--image", default="mcp-origin/usaspending-copy:live")
    p.add_argument("--memory", default="4GB", help="DuckDB memory limit for stage and build")
    p.add_argument("--memory-cap", default="6g", help="container memory cap")
    p.add_argument("--local", action="store_true", help="run build_filec.py with this Python instead of the image")
    p.add_argument("--dry-run", action="store_true", help="list what would be fetched; no request, no build")
    p.add_argument("--build-only", action="store_true", help="no requests: stage and build from the zips there")
    args = p.parse_args(argv)
    today = today or dt.datetime.now(dt.timezone.utc).date()
    years = args.years or default_years(today)
    month = today.strftime("%Y-%m")
    agencies = read_agencies(os.path.join(args.dir, "agency_ids.txt"))
    done_log = os.path.join(args.dir, "refresh_done.log")
    done = done_this_month(done_log, month)
    todo = [(fy, aid, code) for fy in years for aid, code in agencies if (fy, code) not in done]
    log(f"fiscal years {years}, {len(agencies)} agencies: {len(todo)} downloads to ask for this month ({month}), "
        f"{len(years) * len(agencies) - len(todo)} done already")
    if args.dry_run:
        for fy, aid, code in todo:
            print(f"FY{fy} {code} (agency id {aid})")
        return 0
    lock = open(os.path.join(args.dir, ".refresh.lock"), "w")  # noqa: SIM115 - held for the whole run
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("another refresh holds the lock")
        return 3
    client = client or Client(args.gap, max_wait_s=args.max_wait_hours * 3600)
    failed, fetched_years = [], set()
    if not args.build_only:
        for fy, aid, code in todo:
            folder = os.path.join(args.dir, "zips-agency", f"FY{fy}")
            os.makedirs(folder, exist_ok=True)
            try:
                rows, name = fetch_agency(client, fy, aid, code, folder, args.wait_minutes)
            except Blocked as e:
                log(f"BLOCKED ({e}); stopping. Nothing more is asked; the next run resumes after the block lifts.")
                return 2
            except TimeoutError as e:
                log(f"{e}; stopping (the next run resumes)")
                return 4
            except Failed as e:
                log(f"FY{fy} {code}: {e}; its older zip stays")
                failed.append(f"FY{fy} {code}")
                continue
            if name is None:
                log(f"FY{fy} {code}: no rows")
                if any(n.startswith(f"{code}_") for n in os.listdir(folder)):
                    log(f"WARNING FY{fy} {code}: no rows now, but an older zip has some; it stays")
                else:
                    empties = os.path.join(args.dir, "agency_done.log")
                    line = f"empty FY{fy} {code}"
                    have = []
                    if os.path.exists(empties):
                        with open(empties) as f:
                            have = f.read().splitlines()
                    if line not in have:
                        append(empties, line)
                append(done_log, f"FY{fy} {code} {month} empty")
                continue
            log(f"FY{fy} {code}: {rows} rows -> {name}")
            append(done_log, f"FY{fy} {code} {month} {rows} {name}")
            fetched_years.add(fy)
        log(f"{client.requests} requests to USAspending")
    build_years = sorted(fetched_years) if not args.build_only else years
    if not build_years and not args.build_only:
        log("nothing new downloaded; the live file stays")
        return 5 if failed else 0
    if not stage_and_build(args, build_years):
        return 6
    for fy in build_years:
        folder = os.path.join(args.dir, "zips-agency", f"FY{fy}")
        keep = os.path.join(args.dir, "zips-superseded", f"FY{fy}")
        for name in superseded(folder) if os.path.isdir(folder) else []:
            # Downloaded data is kept, never deleted: an older zip moves out of the build's folder.
            os.makedirs(keep, exist_ok=True)
            os.replace(os.path.join(folder, name), os.path.join(keep, name))
            log(f"moved superseded {name} to zips-superseded/FY{fy}")
    if failed:
        log(f"ALERT {len(failed)} downloads failed (older zips used): {', '.join(failed)}")
        return 5
    log("done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
