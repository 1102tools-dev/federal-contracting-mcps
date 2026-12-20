#!/usr/bin/env python3
"""USAspending's recipient tables, out of its monthly database download, into one DuckDB file for recipients.py.

    build_recipients.py fetch   --dir DIR [--name usaspending-db_YYYYMMDD.zip]       download the dump (resumable)
    build_recipients.py extract --dir DIR --name NAME --work WORK --out OUT.duckdb  dump -> scratch Postgres -> DuckDB
    build_recipients.py run     --dir DIR --work WORK --out OUT.duckdb              fetch, then extract
    build_recipients.py load    --csv-dir CSVDIR --out OUT.duckdb --dump-file NAME  CSV export -> DuckDB (extract's
                                                                                     last step, on its own)
    build_recipients.py verify  OUT.duckdb                                          read-only check (JSON)

The dump (files.usaspending.gov/database_download/usaspending-db_YYYYMMDD.zip; its name comes from
GET /api/v2/bulk_download/list_database_downloads/) is the whole USAspending Postgres database as a pg_dump archive
inside a zip: about 190 GB (usaspending-db_20261206.zip: 189,551,380,234 bytes). Only four tables are taken from it:

  rpt.recipient_lookup     one row per recipient hash: SAM legal name (else the latest transaction's), UEI / DUNS,
                           SAM parent, address, SAM business type codes, alternate names
  rpt.recipient_profile    one row per recipient hash and level (P / C / R): name, UEI / DUNS, affiliations, the
                           award categories and amounts of the last 12 months (as of the dump)
  int.duns                 SAM's entity records (business type codes and entity structure for business categories)
  public.ref_country_code  country names for the profile's location

How: the zip is downloaded whole (the server answers "accept-ranges: none", so a part file can only be resumed if it
starts taking ranges; otherwise a part file is left for the operator, never deleted or overwritten). A directory-
format archive (toc.dat plus one <id>.dat.gz per table) lets just the four tables' members be copied out of the zip;
a single custom-format member is streamed into pg_restore instead. pg_restore runs in a throwaway Postgres container
(docker, --pg-image) restoring only those tables' definitions and data (no indexes, constraints or grants); each
table is exported with COPY ... TO STDOUT (CSV; arrays as JSON) and loaded into a new DuckDB file, checked, and renamed
over OUT. Every step records itself in WORK/state.json for this dump, so a run picks up where the last one stopped.
Nothing downloaded is deleted: the zip, the members copied out and the CSV exports stay (WORK/<dump>/...); the
scratch database's folder (WORK/<dump>/pgdata, owned by the container's user) stays too.

Disk: the zip, plus about 40 GB in WORK (members, scratch database, CSV) and a few GB for OUT. Time: the download at
the rate files.usaspending.gov allows (2.6 MB/s seen: about 20 h for 190 GB), then roughly an hour for the rest.

Runs on the host with docker and Python 3 (stdlib); the DuckDB steps (load, verify) use the duckdb module when this
Python has it, else run in the copy's image (--image, no network).

Exit codes: 0 done; 2 blocked by USAspending (403 / 429 / Access Denied); 3 another run holds the lock, or a part
file exists that cannot be resumed; 4 not enough free disk; 5 the archive or a table is not what this expects (layout,
columns, too few rows); 6 docker / pg_restore / psql failed; 7 the DuckDB file failed its checks (OUT unchanged).
"""
from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

try:
    import duckdb  # the load and verify steps; without it (the host) they run in the copy's image (--image)
except ImportError:  # pragma: no cover
    duckdb = None

SCHEMA = 1  # recipients.SCHEMA
API = "https://api.usaspending.gov"
FILES = "https://files.usaspending.gov/database_download/"
UA = "1102tools-recipients/1.0"
NAME_RE = re.compile(r"^usaspending-db_(\d{8})\.zip$")
CHUNK = 8 * 1024 * 1024
DISK_MARGIN = 2 * 1024 ** 3
BUSY_UNITS = ["usaspending-copy-sync", "usaspending-copy-compare", "usaspending-copy-filec"]
PAUSE_FILE = "/run/usaspending-pause"

# Each table: where the dump keeps it, and the columns taken (name, DuckDB type). Arrays travel as JSON text.
TABLES: dict[str, dict] = {
    "recipient_lookup": {"schema": "rpt", "order": "recipient_hash", "min_rows": 1_000_000, "cols": [
        ("id", "BIGINT"), ("recipient_hash", "VARCHAR"), ("legal_business_name", "VARCHAR"), ("duns", "VARCHAR"),
        ("uei", "VARCHAR"), ("parent_uei", "VARCHAR"), ("parent_duns", "VARCHAR"),
        ("parent_legal_business_name", "VARCHAR"), ("address_line_1", "VARCHAR"), ("address_line_2", "VARCHAR"),
        ("city", "VARCHAR"), ("state", "VARCHAR"), ("zip5", "VARCHAR"), ("zip4", "VARCHAR"),
        ("country_code", "VARCHAR"), ("congressional_district", "VARCHAR"), ("business_types_codes", "VARCHAR[]"),
        ("update_date", "TIMESTAMP"), ("source", "VARCHAR"), ("alternate_names", "VARCHAR[]")]},
    "recipient_profile": {"schema": "rpt", "order": "recipient_hash, recipient_level", "min_rows": 1_000_000, "cols": [
        ("id", "BIGINT"), ("recipient_level", "VARCHAR"), ("recipient_hash", "VARCHAR"),
        ("recipient_unique_id", "VARCHAR"), ("uei", "VARCHAR"), ("parent_uei", "VARCHAR"),
        ("recipient_name", "VARCHAR"), ("recipient_affiliations", "VARCHAR[]"), ("award_types", "VARCHAR[]"),
        ("last_12_months", "DECIMAL(23,2)"), ("last_12_contracts", "DECIMAL(23,2)"),
        ("last_12_grants", "DECIMAL(23,2)"), ("last_12_direct_payments", "DECIMAL(23,2)"),
        ("last_12_loans", "DECIMAL(23,2)"), ("last_12_other", "DECIMAL(23,2)"), ("last_12_months_count", "INTEGER")]},
    "duns": {"schema": "int", "order": "legal_business_name, uei", "min_rows": 100_000, "cols": [
        ("broker_duns_id", "VARCHAR"), ("awardee_or_recipient_uniqu", "VARCHAR"), ("uei", "VARCHAR"),
        ("legal_business_name", "VARCHAR"), ("ultimate_parent_uei", "VARCHAR"),
        ("ultimate_parent_unique_ide", "VARCHAR"), ("ultimate_parent_legal_enti", "VARCHAR"),
        ("business_types_codes", "VARCHAR[]"), ("entity_structure", "VARCHAR"), ("update_date", "DATE")]},
    "ref_country_code": {"schema": "public", "order": "country_code", "min_rows": 100, "cols": [
        ("country_code", "VARCHAR"), ("country_name", "VARCHAR")]},
}


class Fail(Exception):
    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code


def log(msg: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def dump_date(name: str) -> str:
    m = NAME_RE.match(name)
    if not m:
        raise Fail(5, f"not a database download name: {name!r}")
    d = m.group(1)
    return f"{d[:4]}-{d[4:6]}-{d[6:]}"


def lock(path: str):
    f = open(path, "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Fail(3, f"another run holds {path}")
    return f


# ---------------------------------------------------------------------------
# fetch
# ---------------------------------------------------------------------------

def _request(url: str, method: str = "GET", headers: dict | None = None, timeout: int = 300):
    req = urllib.request.Request(url, method=method, headers={"User-Agent": UA, **(headers or {})})
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        body = e.read(2000).decode("utf-8", "replace") if e.fp else ""
        if e.code in (403, 429) or "Access Denied" in body:
            raise Fail(2, f"{method} {url}: HTTP {e.code} (blocked; not retried)")
        raise


def latest_name(api: str = API) -> tuple[str, str]:
    """(file name, url) of the newest full database download."""
    with _request(api + "/api/v2/bulk_download/list_database_downloads/", timeout=60) as r:
        data = json.load(r)
    full = data.get("full_download_file") or {}
    name, url = full.get("file_name"), full.get("url")
    if not name or not NAME_RE.match(name):
        raise Fail(5, f"list_database_downloads gave no full download: {data!r}")
    return name, url or FILES + name


def wait_for_quiet(max_hours: float) -> None:
    """Before the download: wait while another USAspending job runs, or the pause file exists (one stream)."""
    deadline = time.time() + max_hours * 3600
    while True:
        busy = os.path.exists(PAUSE_FILE)
        if not busy and shutil.which("systemctl"):
            for u in BUSY_UNITS:
                if subprocess.run(["systemctl", "is-active", "--quiet", u]).returncode == 0:
                    busy = True
                    break
        if not busy:
            return
        if time.time() > deadline:
            raise Fail(3, "other USAspending jobs kept running; try later")
        log("another USAspending job is running; waiting")
        time.sleep(60)


def free_bytes(path: str) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def fetch(dir_: str, name: str | None, url: str | None = None, api: str = API, wait_hours: float = 12.0) -> str:
    """Download the dump into DIR (resuming a part file only when the server takes ranges). Returns its path."""
    os.makedirs(dir_, exist_ok=True)
    held = lock(os.path.join(dir_, ".fetch.lock"))
    try:
        if not name:
            name, url = latest_name(api)
        dump_date(name)
        url = url or FILES + name
        path = os.path.join(dir_, name)
        part = path + ".part"
        record = path + ".json"
        with _request(url, "HEAD", timeout=60) as r:
            size = int(r.headers.get("Content-Length") or 0)
            ranges = (r.headers.get("Accept-Ranges") or "").lower() == "bytes"
            info = {"name": name, "url": url, "size": size, "etag": r.headers.get("ETag"),
                    "last_modified": r.headers.get("Last-Modified"), "accept_ranges": r.headers.get("Accept-Ranges")}
        if size <= 0:
            raise Fail(5, f"{url}: no Content-Length")
        if os.path.exists(path):
            have = os.path.getsize(path)
            if have != size:
                raise Fail(5, f"{path} holds {have} bytes, the server {size}: a newer file under the same name? "
                              "Move it away by hand to fetch again.")
            log(f"{name}: already downloaded ({size:,} bytes)")
            return path
        have = os.path.getsize(part) if os.path.exists(part) else 0
        if have > size:
            raise Fail(3, f"{part} is larger than the file ({have} > {size}); move it away by hand")
        if have and not ranges:
            raise Fail(3, f"{part} holds {have:,} of {size:,} bytes and the server does not take ranges, so it cannot "
                          "be resumed; it is kept. Move it away by hand to start over.")
        if free_bytes(dir_) < size - have + DISK_MARGIN:
            raise Fail(4, f"{dir_}: {free_bytes(dir_):,} bytes free, {size - have + DISK_MARGIN:,} needed")
        wait_for_quiet(wait_hours)
        with open(record, "w") as f:
            json.dump({**info, "started_at": dt.datetime.now().isoformat(timespec="seconds")}, f, indent=1)
        log(f"{name}: {size:,} bytes" + (f", resuming at {have:,}" if have else ""))
        headers = {"Range": f"bytes={have}-"} if have else {}
        t0, done, next_log = time.time(), have, have + 10 * 1024 ** 3
        with _request(url, headers=headers, timeout=300) as r, open(part, "ab" if have else "wb") as f:
            if have and r.status != 206:
                raise Fail(3, f"asked for bytes {have}- but got HTTP {r.status}; {part} kept")
            while True:
                chunk = r.read(CHUNK)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if done >= next_log:
                    rate = (done - have) / max(1.0, time.time() - t0)
                    log(f"  {done / 1e9:,.1f} of {size / 1e9:,.1f} GB, {rate / 1e6:.1f} MB/s, "
                        f"{(size - done) / max(rate, 1) / 3600:.1f} h left")
                    next_log += 10 * 1024 ** 3
        if os.path.getsize(part) != size:
            raise Fail(5, f"{part}: {os.path.getsize(part):,} of {size:,} bytes; run again to resume (if ranges work)")
        with zipfile.ZipFile(part) as z:  # the central directory reads; members are checked when copied out
            n = len(z.infolist())
        os.rename(part, path)
        with open(record, "w") as f:
            json.dump({**info, "members": n, "completed_at": dt.datetime.now().isoformat(timespec="seconds")}, f,
                      indent=1)
        log(f"{name}: done, {n} members")
        return path
    finally:
        held.close()


# ---------------------------------------------------------------------------
# extract
# ---------------------------------------------------------------------------

TOC_LINE = re.compile(r"^(\d+); (\d+) (\d+) (TABLE DATA|TABLE) (\S+) (\S+) (\S+)")


def parse_toc(listing: str) -> dict[tuple[str, str], dict[str, str]]:
    """pg_restore -l output -> {(schema, table): {"table": toc line, "data": toc line, "data_id": dump id}}."""
    out: dict[tuple[str, str], dict[str, str]] = {}
    for line in listing.splitlines():
        m = TOC_LINE.match(line)
        if not m:
            continue
        kind, schema, table = m.group(4), m.group(5), m.group(6)
        e = out.setdefault((schema, table), {})
        if kind == "TABLE":
            e["table"] = line
        else:
            e["data"] = line
            e["data_id"] = m.group(1)
    return out


def pick_tables(toc: dict[tuple[str, str], dict[str, str]]) -> dict[str, tuple[str, dict[str, str]]]:
    """{table: (schema, entry)} for each wanted table: its usual schema, else the one schema holding that name."""
    got = {}
    for name, spec in TABLES.items():
        e = toc.get((spec["schema"], name))
        if not e:
            others = [(s, t) for (s, t) in toc if t == name]
            if len(others) != 1:
                raise Fail(5, f"{spec['schema']}.{name} not in the archive (found {others})")
            e = toc[others[0]]
            spec = {**spec, "schema": others[0][0]}
        if "table" not in e or "data" not in e:
            raise Fail(5, f"{name}: the archive lacks its definition or data ({e})")
        got[name] = (spec["schema"], e)
    return got


def zip_layout(zpath: str) -> tuple[str, str]:
    """("directory", prefix of toc.dat) or ("custom", member name) for the archive inside the zip."""
    with zipfile.ZipFile(zpath) as z:
        names = [i for i in z.infolist() if not i.is_dir()]
        tocs = [i.filename for i in names if os.path.basename(i.filename) == "toc.dat"]
        if len(tocs) == 1:
            return "directory", os.path.dirname(tocs[0])
        if len(tocs) > 1:
            raise Fail(5, f"several toc.dat in the zip: {tocs[:5]}")
        big = sorted(names, key=lambda i: -i.file_size)
        if big:
            with z.open(big[0]) as f:
                if f.read(5) == b"PGDMP":
                    return "custom", big[0].filename
    raise Fail(5, "the zip holds neither a directory-format archive (toc.dat) nor a custom-format dump")


def copy_members(zpath: str, prefix: str, wanted: list[str], dest: str) -> None:
    """Copy toc.dat and the wanted data files out of the zip into dest (already complete ones are skipped)."""
    os.makedirs(dest, exist_ok=True)
    with zipfile.ZipFile(zpath) as z:
        by_base = {os.path.basename(i.filename): i for i in z.infolist()
                   if os.path.dirname(i.filename) == prefix and not i.is_dir()}
        for base in wanted:
            info = by_base.get(base)
            if info is None:
                raise Fail(5, f"{base} is not in the zip under {prefix!r}")
            out = os.path.join(dest, base)
            if os.path.exists(out) and os.path.getsize(out) == info.file_size:
                continue
            if free_bytes(dest) < info.file_size + DISK_MARGIN:
                raise Fail(4, f"{dest}: not enough free disk for {base} ({info.file_size:,} bytes)")
            log(f"copy {base} ({info.file_size / 1e9:,.2f} GB) out of the zip")
            with z.open(info) as src, open(out + ".tmp", "wb") as dst:  # CRC checked by zipfile on read
                shutil.copyfileobj(src, dst, CHUNK)
            os.rename(out + ".tmp", out)


def data_members(dest_names: list[str], data_id: str) -> str:
    for ext in (".dat.gz", ".dat", ".dat.lz4", ".dat.zst"):
        if data_id + ext in dest_names:
            return data_id + ext
    raise Fail(5, f"no data file for dump id {data_id}")


def sh(cmd: list[str], *, stdin=None, stdout=None, check: bool = True, timeout: float | None = None) -> str:
    p = subprocess.run(cmd, stdin=stdin, stdout=stdout if stdout is not None else subprocess.PIPE,
                       stderr=subprocess.PIPE, timeout=timeout)
    if check and p.returncode != 0:
        raise Fail(6, f"{' '.join(cmd[:6])}...: exit {p.returncode}: {p.stderr.decode('utf-8', 'replace')[-2000:]}")
    return p.stdout.decode("utf-8", "replace") if stdout is None else ""


def export_sql(schema: str, table: str, have: set[str]) -> str:
    cols = TABLES[table]["cols"]
    missing = [c for c, _t in cols if c not in have]
    if missing:
        raise Fail(5, f"{schema}.{table} lacks columns {missing}")
    sel = []
    for c, t in cols:
        if t.endswith("[]"):
            sel.append(f"array_to_json({c})::text AS {c}")
        elif t == "TIMESTAMP":
            sel.append(f"to_char({c} AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI:SS.US') AS {c}")
        else:
            sel.append(f"{c}::text AS {c}")
    return f"COPY (SELECT {', '.join(sel)} FROM {schema}.{table}) TO STDOUT WITH (FORMAT csv, HEADER true)"


class Scratch:
    """A throwaway Postgres container holding the restored tables (data folder kept on disk)."""

    def __init__(self, name: str, image: str, pgdata: str, mounts: list[tuple[str, str]]):
        self.name, self.image, self.pgdata, self.mounts = name, image, pgdata, mounts

    def start(self) -> None:
        sh(["docker", "rm", "-f", self.name], check=False)
        os.makedirs(self.pgdata, exist_ok=True)
        cmd = ["docker", "run", "-d", "--name", self.name, "--shm-size", "1g", "--network", "none",
               "-e", f"POSTGRES_PASSWORD={secrets.token_hex(16)}", "-e", "POSTGRES_DB=recipients",
               "-e", "PGDATA=/scratch/data", "-v", f"{self.pgdata}:/scratch"]
        for host, inside in self.mounts:
            cmd += ["-v", f"{host}:{inside}:ro"]
        cmd += [self.image, "-c", "fsync=off", "-c", "synchronous_commit=off", "-c", "full_page_writes=off",
                "-c", "max_wal_size=8GB", "-c", "maintenance_work_mem=512MB"]
        sh(cmd)
        for _ in range(120):
            if subprocess.run(["docker", "exec", self.name, "pg_isready", "-U", "postgres", "-d", "recipients"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                time.sleep(2)
                return
            time.sleep(1)
        raise Fail(6, "the scratch Postgres did not start")

    def psql(self, sql: str) -> str:
        return sh(["docker", "exec", self.name, "psql", "-U", "postgres", "-d", "recipients", "-v", "ON_ERROR_STOP=1",
                   "-At", "-c", sql])

    def copy_out(self, sql: str, path: str) -> None:
        with open(path + ".tmp", "wb") as f:
            sh(["docker", "exec", self.name, "psql", "-U", "postgres", "-d", "recipients", "-v", "ON_ERROR_STOP=1",
                "-c", sql], stdout=f)
        os.rename(path + ".tmp", path)

    def stop(self) -> None:
        sh(["docker", "rm", "-f", self.name], check=False)


def _state(work: str) -> dict:
    try:
        with open(os.path.join(work, "state.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_state(work: str, state: dict) -> None:
    tmp = os.path.join(work, "state.json.tmp")
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)
    os.replace(tmp, os.path.join(work, "state.json"))


def extract(dir_: str, name: str, work: str, out: str, image: str = "postgres:17", jobs: int = 2,
            copy_image: str = "mcp-origin/usaspending-copy:live") -> None:
    zpath = os.path.join(dir_, name)
    if not os.path.exists(zpath):
        raise Fail(5, f"{zpath} not downloaded")
    os.makedirs(work, exist_ok=True)
    held = lock(os.path.join(work, ".extract.lock"))
    try:
        state = _state(work)
        if state.get("dump") != name:
            state = {"dump": name, "steps": {}}
        steps = state["steps"]
        base = os.path.join(work, name[:-4])
        archive, lists, csv_dir = (os.path.join(base, d) for d in ("archive", "lists", "csv"))
        for d in (archive, lists, csv_dir):
            os.makedirs(d, exist_ok=True)
        layout, where = zip_layout(zpath)
        log(f"{name}: {layout}-format archive")
        pg = Scratch("usaspending-recipients-pg", image, os.path.join(base, "pgdata"),
                     [(archive, "/archive"), (lists, "/lists")])
        try:
            if "listed" not in steps:
                if layout == "directory":
                    copy_members(zpath, where, ["toc.dat"], archive)
                    listing = sh(["docker", "run", "--rm", "--network", "none", "-v", f"{archive}:/archive:ro", image,
                                  "pg_restore", "-l", "/archive"])
                else:
                    listing = _custom_listing(zpath, where, image)
                with open(os.path.join(lists, "toc.txt"), "w") as f:
                    f.write(listing)
                steps["listed"] = time.time()
                _save_state(work, state)
            with open(os.path.join(lists, "toc.txt")) as f:
                listing = f.read()
            picked = pick_tables(parse_toc(listing))
            m = re.search(r"Dumped by pg_dump version: (\S+)", listing)
            state["pg_dump_version"] = m.group(1) if m else None
            with open(os.path.join(lists, "restore.list"), "w") as f:
                for _t, (_s, e) in picked.items():
                    f.write(e["table"] + "\n" + e["data"] + "\n")
            if layout == "directory" and "members" not in steps:
                with zipfile.ZipFile(zpath) as z:
                    have = sorted(os.path.basename(i.filename) for i in z.infolist()
                                  if os.path.dirname(i.filename) == where)
                wanted = [data_members(have, e["data_id"]) for _t, (_s, e) in picked.items()]
                copy_members(zpath, where, wanted, archive)
                steps["members"] = time.time()
                _save_state(work, state)
            if "exported" not in steps:
                pg.start()
            if "restored" not in steps:
                schemas = sorted({s for s, _e in picked.values()} - {"public"})
                pg.psql("; ".join(f"DROP TABLE IF EXISTS {s}.{t}" for t, (s, _e) in picked.items()) + "; " +
                        "; ".join(f"CREATE SCHEMA IF NOT EXISTS {s}" for s in schemas))
                log("pg_restore: " + ", ".join(f"{s}.{t}" for t, (s, _e) in picked.items()))
                restore = ["pg_restore", "-U", "postgres", "-d", "recipients", "--no-owner", "--no-privileges",
                           "--no-tablespaces", "--exit-on-error", "-L", "/lists/restore.list"]
                if layout == "directory":
                    sh(["docker", "exec", pg.name, *restore, "-j", str(jobs), "/archive"])
                else:
                    _custom_restore(zpath, where, pg.name, restore)
                steps["restored"] = time.time()
                _save_state(work, state)
            counts = {}
            if "exported" not in steps:
                for t, (s, _e) in picked.items():
                    have = set(pg.psql(f"SELECT column_name FROM information_schema.columns WHERE table_schema = '{s}' "
                                       f"AND table_name = '{t}'").split())
                    counts[t] = int(pg.psql(f"SELECT count(*) FROM {s}.{t}"))
                    if counts[t] < TABLES[t]["min_rows"]:
                        raise Fail(5, f"{s}.{t}: {counts[t]:,} rows (at least {TABLES[t]['min_rows']:,} expected)")
                    log(f"export {s}.{t}: {counts[t]:,} rows")
                    pg.copy_out(export_sql(s, t, have), os.path.join(csv_dir, t + ".csv"))
                with open(os.path.join(csv_dir, "counts.json"), "w") as f:
                    json.dump(counts, f)
                steps["exported"] = time.time()
                _save_state(work, state)
        finally:
            pg.stop()
        if duckdb is not None:
            load(csv_dir, out, name, pg_dump_version=state.get("pg_dump_version"))
        else:  # the host has no DuckDB: the same step in the copy's image, no network
            out_dir = os.path.dirname(os.path.abspath(out))
            sh(["docker", "run", "--rm", "--init", "--network", "none", "--user", f"{os.getuid()}:{os.getgid()}",
                "-v", f"{csv_dir}:/csv:ro", "-v", f"{out_dir}:/out", copy_image, "python", "build_recipients.py",
                "load", "--csv-dir", "/csv", "--out", "/out/" + os.path.basename(out), "--dump-file", name,
                "--pg-dump-version", str(state.get("pg_dump_version") or "")])
        steps["built"] = time.time()
        _save_state(work, state)
    finally:
        held.close()


def _custom_listing(zpath: str, member: str, image: str) -> str:
    with zipfile.ZipFile(zpath) as z, z.open(member) as src:
        p = subprocess.Popen(["docker", "run", "--rm", "-i", "--network", "none", image, "pg_restore", "-l"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            while True:  # the TOC is at the start; pg_restore stops reading after it
                chunk = src.read(CHUNK)
                if not chunk:
                    break
                p.stdin.write(chunk)
        except BrokenPipeError:
            pass
        out, err = p.communicate()
    if p.returncode != 0:
        raise Fail(6, f"pg_restore -l: {err.decode('utf-8', 'replace')[-2000:]}")
    return out.decode("utf-8", "replace")


def _custom_restore(zpath: str, member: str, container: str, restore: list[str]) -> None:
    """A custom-format dump is not seekable inside the zip: stream the whole member through pg_restore (it skips
    the data of tables not in the list as it reads)."""
    with zipfile.ZipFile(zpath) as z, z.open(member) as src:
        p = subprocess.Popen(["docker", "exec", "-i", container, *restore], stdin=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        try:
            shutil.copyfileobj(src, p.stdin, CHUNK)
            p.stdin.close()
        except BrokenPipeError:
            pass
        err = p.stderr.read()
        p.wait()
    if p.returncode != 0:
        raise Fail(6, f"pg_restore: {err.decode('utf-8', 'replace')[-2000:]}")


# ---------------------------------------------------------------------------
# load (CSV -> DuckDB) and verify
# ---------------------------------------------------------------------------

def _q(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def load(csv_dir: str, out: str, dump_file: str, pg_dump_version: str | None = None) -> dict:
    """Build OUT from the four CSV exports (COPY ... CSV HEADER; arrays as JSON), check it, then rename it over OUT."""
    made = dump_date(dump_file)
    tmp = out + ".tmp"
    for p in (tmp, tmp + ".wal"):
        if os.path.exists(p):
            os.remove(p)  # a half-built file from a failed run (derived, not downloaded)
    try:
        with open(os.path.join(csv_dir, "counts.json")) as f:
            expected = json.load(f)
    except (OSError, ValueError):
        expected = None
    con = duckdb.connect(tmp)
    try:
        rows = {}
        for t, spec in TABLES.items():
            path = os.path.join(csv_dir, t + ".csv")
            cols = ", ".join(f"{_q(c)}: 'VARCHAR'" for c, _ty in spec["cols"])
            sel = []
            for c, ty in spec["cols"]:
                if ty.endswith("[]"):
                    sel.append(f"from_json({c}, '[\"VARCHAR\"]') AS {c}")
                else:
                    sel.append(f"CAST({c} AS {ty}) AS {c}")
            con.execute(f"CREATE TABLE {t} AS SELECT {', '.join(sel)} FROM read_csv({_q(path)}, header = true, "
                        f"columns = {{{cols}}}, quote = '\"', escape = '\"', delim = ',', allow_quoted_nulls = false, "
                        f"strict_mode = true) ORDER BY {spec['order']}")
            rows[t] = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            log(f"load {t}: {rows[t]:,} rows")
        meta = {"schema": SCHEMA, "dump_file": dump_file, "dump_date": made, "pg_dump_version": pg_dump_version,
                "built_at": dt.datetime.now().isoformat(timespec="seconds"), "rows": rows}
        con.execute("CREATE TABLE meta (k VARCHAR, v VARCHAR)")
        con.executemany("INSERT INTO meta VALUES (?, ?)", [(k, json.dumps(v)) for k, v in meta.items()])
        con.execute("CHECKPOINT")
    finally:
        con.close()
    problems = verify(tmp, expected)["problems"]
    if problems:
        raise Fail(7, f"{tmp} failed its checks (OUT unchanged): {problems}")
    os.replace(tmp, out)
    log(f"{out}: built from {dump_file}")
    return meta


def verify(path: str, expected: dict | None = None) -> dict:
    con = duckdb.connect(path, read_only=True)
    problems = []
    try:
        meta = {k: json.loads(v) for k, v in con.execute("SELECT k, v FROM meta").fetchall()}
        if meta.get("schema") != SCHEMA:
            problems.append(f"schema {meta.get('schema')} != {SCHEMA}")
        rows = {}
        for t, spec in TABLES.items():
            have = [r[0] for r in con.execute(f"SELECT column_name FROM (DESCRIBE {t})").fetchall()]
            if have != [c for c, _ty in spec["cols"]]:
                problems.append(f"{t} columns {have}")
            rows[t] = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            if expected and expected.get(t) != rows[t]:
                problems.append(f"{t}: {rows[t]} rows, the dump {expected.get(t)}")
        dup = con.execute("SELECT count(*) - count(DISTINCT recipient_hash) FROM recipient_lookup").fetchone()[0]
        if dup:
            problems.append(f"recipient_lookup: {dup} repeated recipient_hash")
        dup = con.execute("SELECT count(*) FROM (SELECT recipient_hash, recipient_level FROM recipient_profile "
                          "GROUP BY ALL HAVING count(*) > 1)").fetchone()[0]
        if dup:
            problems.append(f"recipient_profile: {dup} repeated (recipient_hash, recipient_level)")
        bad = con.execute("SELECT count(*) FROM recipient_profile WHERE recipient_level NOT IN ('P', 'C', 'R') OR NOT "
                          "regexp_matches(recipient_hash, '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-"
                          "[0-9a-f]{12}$')").fetchone()[0]
        if bad:
            problems.append(f"recipient_profile: {bad} rows with an odd level or hash")
    except duckdb.Error as e:
        problems.append(f"{type(e).__name__}: {e}")
        meta, rows = {}, {}
    finally:
        con.close()
    return {"ok": not problems, "problems": problems, "meta": meta, "rows": rows}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--dir", required=True)
    f.add_argument("--name")
    f.add_argument("--wait-hours", type=float, default=12.0)
    for nm in ("extract", "run"):
        e = sub.add_parser(nm)
        e.add_argument("--dir", required=True)
        e.add_argument("--work", required=True)
        e.add_argument("--out", required=True)
        e.add_argument("--name", required=(nm == "extract"))
        e.add_argument("--pg-image", default="postgres:17")
        e.add_argument("--jobs", type=int, default=2)
        e.add_argument("--wait-hours", type=float, default=12.0)
        e.add_argument("--image", default="mcp-origin/usaspending-copy:live",
                       help="the copy's image, for the load step when this Python has no DuckDB")
    ld = sub.add_parser("load")
    ld.add_argument("--csv-dir", required=True)
    ld.add_argument("--out", required=True)
    ld.add_argument("--dump-file", required=True)
    ld.add_argument("--pg-dump-version")
    v = sub.add_parser("verify")
    v.add_argument("path")
    v.add_argument("--image", default="mcp-origin/usaspending-copy:live",
                   help="the copy's image, used when this Python has no DuckDB")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "fetch":
            fetch(a.dir, a.name, wait_hours=a.wait_hours)
        elif a.cmd == "extract":
            extract(a.dir, a.name, a.work, a.out, a.pg_image, a.jobs, a.image)
        elif a.cmd == "run":
            path = fetch(a.dir, a.name, wait_hours=a.wait_hours)
            extract(a.dir, os.path.basename(path), a.work, a.out, a.pg_image, a.jobs, a.image)
        elif a.cmd == "load":
            load(a.csv_dir, a.out, a.dump_file, a.pg_dump_version or None)
        elif duckdb is None:  # the host: the same check in the copy's image, no network, read-only
            d = os.path.dirname(os.path.abspath(a.path))
            return subprocess.run(["docker", "run", "--rm", "--init", "--network", "none", "-v", f"{d}:/in:ro",
                                   a.image, "python", "build_recipients.py", "verify",
                                   "/in/" + os.path.basename(a.path)]).returncode
        else:
            r = verify(a.path)
            print(json.dumps(r, indent=1, default=str))
            return 0 if r["ok"] else 7
    except Fail as e:
        log(f"ALERT {e}")
        return e.code
    return 0


if __name__ == "__main__":
    sys.exit(main())
