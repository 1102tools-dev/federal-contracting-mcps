#!/usr/bin/env python3
"""Nightly refresh of the USAspending contracts copy on the origin server.

1. Ask USAspending for a custom export of every contract and IDV transaction changed in the last
   few days (date_type last_modified_date; a one-day range returns nothing, so the window overlaps
   and the loader keeps the newest copy of each transaction).
2. Wait for it, download it into DATA/changes/.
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

  sync.py --check            check the live base's derived files (read-only; builds and deletes nothing)
  sync.py --promote BASE     build/check derived files for an existing base folder (e.g. a full rebuild
                             from load.py base), then make it live the same way

Builders run in the copy's own image (same DuckDB and SQLite as the query service), from the scripts beside
this file, at low priority (nice 15, idle I/O class, 2 CPUs, a memory cap) with temp files on the fast disk.

Stdlib only. Never logs arguments beyond file names; makes at most one export request per run and
polls its status no faster than every 30 s.
"""
from __future__ import annotations

import argparse
import fcntl
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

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


def request_export(days: int) -> str:
    today = dt.date.today()
    body = {
        "filters": {
            "prime_award_types": TYPES,
            "date_type": "last_modified_date",
            "date_range": {"start_date": str(today - dt.timedelta(days=days)), "end_date": str(today + dt.timedelta(days=1))},
            "agencies": [{"type": "awarding", "tier": "toptier", "name": "All"}],
        },
        "file_format": "csv",
    }
    return http_json(API + "/api/v2/bulk_download/awards/", body)["status_url"]


def wait_for(status_url: str, max_minutes: int) -> dict:
    deadline = time.time() + max_minutes * 60
    while time.time() < deadline:
        time.sleep(30)
        try:
            s = http_json(status_url, timeout=60)
        except (urllib.error.URLError, TimeoutError) as e:
            log(f"status check failed ({e}); retrying")
            continue
        if s.get("status") == "finished":
            return s
        if s.get("status") == "failed":
            sys.exit(f"export failed: {s.get('message')}")
    sys.exit("export did not finish in time")


def download(url: str, dest: str) -> None:
    tmp = dest + ".part"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f, 16 * 1024 * 1024)
    os.replace(tmp, dest)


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
        cmd = ["docker", "run", "--rm", "--user", f"{uid}:{gid}", "--network", "none",
               "--memory", memory, "--memory-swap", memory, "--cpus", self.cpus, "--cpu-shares", "256",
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


def make_live(data: str, manifest: dict, new: str, data_date: str) -> dict:
    with open(os.path.join(data, new, "base.json")) as f:
        info = json.load(f)
    d = dt.date.fromisoformat(data_date)
    manifest.update({"base": new, "data_date": data_date, "last_updated": d.strftime("%m/%d/%Y"),
                     "last_modified": info.get("last_modified")})
    write_manifest(data, manifest)
    log(f"live: {new} ({info.get('transactions'):,} transactions)")
    return info


def main(argv: list[str] | None = None, runner=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data", default="/var/lib/usaspending-copy")
    p.add_argument("--hot", default="/var/lib/usaspending-copy-hot", help="fast disk for derived files")
    p.add_argument("--image", default="mcp-origin/usaspending-copy:live")
    p.add_argument("--days", type=int, default=3, help="change window (days back from today)")
    p.add_argument("--wait-minutes", type=int, default=90)
    p.add_argument("--zip", help="apply this already-downloaded change file instead of requesting one")
    p.add_argument("--check", action="store_true", help="check the live base's derived files; change nothing")
    p.add_argument("--promote", metavar="BASE", help="make this existing base folder live (derived files first)")
    p.add_argument("--data-date", help="with --promote: the data date to publish (default today)")
    p.add_argument("--min-free-gb", type=float, default=40, help="free space the fast disk needs before a build")
    p.add_argument("--hot-memory", default="4g", help="memory cap for the hot.duckdb build")
    p.add_argument("--slim-memory", default="2g", help="memory cap for the slim index build")
    p.add_argument("--local", action="store_true", help="run builders with this Python instead of the image")
    args = p.parse_args(argv)
    data = os.path.realpath(args.data)
    hot = os.path.realpath(args.hot)
    if runner is None:
        runner = LocalRunner(data, hot) if args.local else DockerRunner(data, hot, args.image)
    if args.check:
        return check(runner, data, hot, args.min_free_gb)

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

    if args.promote:
        new = args.promote
        if not os.path.isfile(os.path.join(data, new, "base.json")) or new.endswith(".tmp"):
            alert(f"{new} is not a finished base folder")
            return 2
        data_date = args.data_date or str(dt.date.today())
    else:
        os.makedirs(os.path.join(data, "changes"), exist_ok=True)
        if args.zip:
            name = os.path.basename(args.zip)
            if os.path.dirname(os.path.realpath(args.zip)) != os.path.join(data, "changes"):
                shutil.copy(args.zip, os.path.join(data, "changes", name))
        else:
            status_url = request_export(args.days)
            log("export requested")
            s = wait_for(status_url, args.wait_minutes)
            name = s["file_url"].rsplit("/", 1)[1]
            log(f"export finished: {s.get('total_rows')} rows; downloading {name}")
            download(s["file_url"], os.path.join(data, "changes", name))

        stamp = time.strftime("%Y%m%d-%H%M")
        new = f"base-{stamp}"
        uid, gid = os.getuid(), os.getgid()
        cmd = ["docker", "run", "--rm", "--user", f"{uid}:{gid}", "--network", "none",
               "--memory", "5g", "--cpus", "2", "--cpu-shares", "256",
               "-v", f"{data}:/data", "--entrypoint", "python", args.image, "load.py", "apply",
               "--base", f"/data/{live}", "--out", f"/data/{new}", "--zip", f"/data/changes/{name}",
               "--scratch", "/data/scratch", "--memory", "3GB", "--threads", "2"]
        os.makedirs(os.path.join(data, "scratch"), exist_ok=True)
        log(f"applying changes: {live} -> {new}")
        subprocess.run(cmd, check=True)
        data_date = str(dt.date.today())

    # The new base goes live only with both derived files built and checked; otherwise the old base stays live.
    try:
        ensure_derived(runner, data, hot, new, data_date, min_free_gb=args.min_free_gb,
                       slim_memory=args.slim_memory, hot_memory=args.hot_memory)
    except DerivedError as e:
        clean_tmp(hot, new)
        alert(f"{e}")
        alert(f"{new} NOT made live; {live} stays live (data date {manifest.get('data_date')}). "
              f"Fix, then: sync.py --promote {new}")
        return 2

    make_live(data, manifest, new, data_date)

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
    return 0


if __name__ == "__main__":
    sys.exit(main())
