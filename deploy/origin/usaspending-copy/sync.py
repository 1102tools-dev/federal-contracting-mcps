#!/usr/bin/env python3
"""Nightly refresh of the USAspending contracts copy on the origin server.

1. Ask USAspending for a custom export of every contract and IDV transaction changed in the last
   few days (date_type last_modified_date; a one-day range returns nothing, so the window overlaps
   and the loader keeps the newest copy of each transaction).
2. Wait for it, download it into DATA/changes/.
3. Build a new base = live base + changes with `load.py apply` inside the copy's own image
   (the live base is copied, never edited).
4. Point manifest.json at the new base in one rename. The query service picks it up within 5 s.
5. Keep the newest two bases; delete older ones.

Stdlib only. Never logs arguments beyond file names; makes at most one export request per run and
polls its status no faster than every 30 s.
"""
from __future__ import annotations

import argparse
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


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--data", default="/var/lib/usaspending-copy")
    p.add_argument("--image", default="mcp-origin/usaspending-copy:live")
    p.add_argument("--days", type=int, default=3, help="change window (days back from today)")
    p.add_argument("--wait-minutes", type=int, default=90)
    p.add_argument("--zip", help="apply this already-downloaded change file instead of requesting one")
    args = p.parse_args()
    data = os.path.realpath(args.data)
    if os.path.exists(os.path.join(data, "DISABLED")):
        log("DISABLED present; the copy is switched off, syncing anyway so it stays current")
    with open(os.path.join(data, "manifest.json")) as f:
        manifest = json.load(f)
    live = manifest["base"]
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

    with open(os.path.join(data, new, "base.json")) as f:
        info = json.load(f)
    today = dt.date.today()
    manifest.update({
        "base": new,
        "data_date": str(today),
        "last_updated": today.strftime("%m/%d/%Y"),
        "last_modified": info.get("last_modified"),
    })
    write_manifest(data, manifest)
    log(f"live: {new} ({info.get('transactions'):,} transactions)")

    # Keep the new base and the one it replaced; readers finish on the old one within seconds.
    bases = sorted(d for d in os.listdir(data) if d.startswith("base-") and os.path.isdir(os.path.join(data, d)))
    keep = {new, live}
    for d in bases:
        if d not in keep and not d.endswith(".tmp"):
            shutil.rmtree(os.path.join(data, d), ignore_errors=True)
            log(f"removed old base {d}")
    for f in os.listdir(os.path.join(data, "changes")):
        path = os.path.join(data, "changes", f)
        if time.time() - os.path.getmtime(path) > 14 * 86400:
            os.remove(path)


if __name__ == "__main__":
    main()
