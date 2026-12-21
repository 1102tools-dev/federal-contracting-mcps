#!/usr/bin/env python3
"""Take the copy's tables out of USAspending's database download, one at a time, into Parquet. No Postgres needed.

    dump_restore.py inventory ZIP WORK [--pg-restore CMD]   read toc.dat from the zip: which wanted tables are there,
                                                            their columns, data files and sizes -> WORK/inventory.json
    dump_restore.py plan WORK OUT                           order, size and time estimates, and a disk check
    dump_restore.py convert ZIP WORK OUT [--only a,b] [--threads 2] [--memory 2GB]
                                                            each wanted table's data -> OUT/<table>/part-<id>.parquet

The zip is only read: nothing is extracted to disk. Each table's data file is read from the zip, decompressed in this
process and passed through a named pipe to DuckDB, which splits each COPY line on tabs, keeps the wanted columns,
decodes the escapes, casts the types and writes Parquet. Every line must have exactly the table's column count (a
wrongly split line stops the run), the data must end with the COPY terminator, and the Parquet row count must equal
the data's line count (counted separately while decompressing). zipfile checks each member's CRC and gzip its own.

A table already converted from the same zip (same name, size and dump id in its .json) is skipped, so a stopped run
is simply started again. Nothing outside WORK and OUT is written; nothing is deleted except this run's own unfinished
.tmp files.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from typing import Any

import dump_tables as dt

SUFFIXES = {"gzip": ".gz", "none": "", "lz4": ".lz4", "zstd": ".zst"}
CHUNK = 4 << 20


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), msg, flush=True)


def _zip_id(path: str) -> dict[str, Any]:
    st = os.stat(path)
    return {"zip": os.path.basename(path), "zip_size": st.st_size, "zip_mtime": int(st.st_mtime)}


def _toc_member(zf: zipfile.ZipFile) -> str:
    tocs = [i.filename for i in zf.infolist() if i.filename.rsplit("/", 1)[-1] == "toc.dat"]
    if len(tocs) != 1:
        raise SystemExit(f"expected one toc.dat in the zip, found {len(tocs)}")
    return tocs[0]


def _attached(entries: list[dict[str, Any]]) -> dict[tuple[str, str], tuple[str, str]]:
    """{(schema, partition): (schema, parent)} from TABLE ATTACH entries."""
    import re
    out = {}
    for e in entries:
        if e["desc"] != "TABLE ATTACH":
            continue
        m = re.search(r"ALTER\s+TABLE\s+(?:ONLY\s+)?(\S+)\s+ATTACH\s+PARTITION\s+(\S+)", e["defn"] or "", re.I)
        if m:
            parent = m.group(1).replace('"', "").split(".")
            child = m.group(2).replace('"', "").split(".")
            if len(parent) == 2 and len(child) == 2:
                out[(child[0], child[1])] = (parent[0], parent[1])
    return out


def _root(key: tuple[str, str], attached: dict) -> tuple[str, str]:
    seen = set()
    while key in attached and key not in seen:
        seen.add(key)
        key = attached[key]
    return key


def inventory(zip_path: str, work: str, pg_restore: str | None = None) -> dict[str, Any]:
    os.makedirs(work, exist_ok=True)
    with zipfile.ZipFile(zip_path) as zf:
        toc_name = _toc_member(zf)
        prefix = toc_name[: -len("toc.dat")]
        toc_bytes = zf.read(toc_name)
        members = {i.filename: i for i in zf.infolist()}
    toc = dt.read_toc(toc_bytes)
    with open(os.path.join(work, "toc.dat"), "wb") as f:
        f.write(toc_bytes)
    entries = toc["entries"]
    encoding = next(((e["defn"] or "").split("'")[1] for e in entries if e["desc"] == "ENCODING" and "'" in
                     (e["defn"] or "")), None)
    attached = _attached(entries)
    tables = {(e["namespace"], e["tag"]): e for e in entries if e["desc"] == "TABLE"}
    data = [e for e in entries if e["desc"] == "TABLE DATA"]
    suffix = SUFFIXES.get(toc["compression"], "")
    out_tables: dict[str, Any] = {}
    for name, spec in dt.WANTED.items():
        schema = next((s for s in spec["schemas"] if (s, name) in tables), None)
        if schema is None:
            out_tables[name] = {"present": False, "problem": "no such table in the dump", "tools": spec["tools"]}
            continue
        types = dt.table_columns(tables[(schema, name)]["defn"])
        parts = []
        for e in data:
            if _root((e["namespace"], e["tag"]), attached) != (schema, name):
                continue
            if not e["filename"]:
                continue
            member = prefix + e["filename"] + suffix
            if member not in members:
                alt = [m for m in (prefix + e["filename"] + s for s in SUFFIXES.values()) if m in members]
                member = alt[0] if alt else member
            info = members.get(member)
            part_types = dt.table_columns(tables.get((e["namespace"], e["tag"]), {}).get("defn") or "") or types
            cols = dt.copy_columns(e["copy_stmt"])
            parts.append({"dump_id": e["dump_id"], "table": f"{e['namespace']}.{e['tag']}", "member": member,
                          "compressed_bytes": info.file_size if info else None,
                          "zip_compress_type": info.compress_type if info else None,
                          "columns": cols, "types": {c: part_types.get(c, "text") for c in cols}})
        all_cols = parts[0]["columns"] if parts else list(types)
        keep = [c for c in (spec["keep"] or all_cols) if c in all_cols]
        missing_need = [c for c in spec["need"] if c not in all_cols]
        problem = None
        if not parts:
            problem = "no data entry (empty or excluded from the dump)"
        elif any(p["compressed_bytes"] is None for p in parts):
            problem = "a data file named in toc.dat is not in the zip"
        elif missing_need:
            problem = "columns the copy needs are missing: " + ", ".join(missing_need)
        out_tables[name] = {"present": True, "schema": schema, "tools": spec["tools"], "parts": parts,
                            "keep": keep, "columns_total": len(all_cols), "missing_need": missing_need,
                            "compressed_bytes": sum(p["compressed_bytes"] or 0 for p in parts), "problem": problem}
    inv = {"created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **_zip_id(zip_path),
           "archive_version": toc["version"], "compression": toc["compression"], "encoding": encoding,
           "server_version": toc["server_version"], "pg_dump_version": toc["pg_dump_version"],
           "dbname": toc["dbname"], "entries": len(entries), "data_entries": len(data),
           "data_bytes_total": sum((members[prefix + e["filename"] + suffix].file_size
                                    for e in data if e["filename"] and prefix + e["filename"] + suffix in members), 0),
           "tables": out_tables}
    if pg_restore:
        inv["pg_restore_check"] = _pg_restore_check(pg_restore, work, entries)
    with open(os.path.join(work, "inventory.json"), "w") as f:
        json.dump(inv, f, indent=1, sort_keys=True)
    return inv


def _pg_restore_check(cmd: str, work: str, entries: list[dict[str, Any]]) -> dict[str, Any]:
    """pg_restore --list on the saved toc.dat: the same TABLE DATA dump ids as this parser found."""
    try:
        out = subprocess.run(cmd.split() + ["--list", work], capture_output=True, text=True, timeout=600).stdout
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": type(e).__name__}
    ids = set()
    for line in out.splitlines():
        if " TABLE DATA " in line and not line.startswith(";"):
            ids.add(int(line.split(";", 1)[0]))
    mine = {e["dump_id"] for e in entries if e["desc"] == "TABLE DATA"}
    return {"ok": ids == mine, "pg_restore_table_data": len(ids), "parsed_table_data": len(mine)}


def _load_inventory(work: str) -> dict[str, Any]:
    with open(os.path.join(work, "inventory.json")) as f:
        return json.load(f)


def order(inv: dict[str, Any]) -> list[str]:
    """Small tables first (a problem shows early), the biggest last."""
    names = [n for n, t in inv["tables"].items() if t.get("present") and not t.get("problem")]
    return sorted(names, key=lambda n: inv["tables"][n]["compressed_bytes"])


def estimate(t: dict[str, Any]) -> dict[str, float]:
    gb = t["compressed_bytes"] / 1e9
    raw_gb = gb * dt.GZIP_RATIO
    share = len(t["keep"]) / max(1, t["columns_total"])
    return {"compressed_gb": round(gb, 2), "raw_gb_est": round(raw_gb, 1),
            "parquet_gb_est": round(raw_gb * share * dt.PARQUET_RATIO, 1) + 0.01,
            "minutes_est": round(raw_gb * 1000 / dt.PARSE_MB_PER_SECOND / 60, 1)}


def plan(work: str, out: str) -> dict[str, Any]:
    inv = _load_inventory(work)
    rows = []
    for name in order(inv):
        rows.append({"table": name, **estimate(inv["tables"][name])})
    problems = {n: t.get("problem") for n, t in inv["tables"].items() if t.get("problem")}
    need_gb = sum(r["parquet_gb_est"] for r in rows) * 1.5 + 5  # margin; DuckDB temp files go to WORK
    os.makedirs(out, exist_ok=True)
    free_out = shutil.disk_usage(out).free / 1e9
    free_work = shutil.disk_usage(work).free / 1e9
    return {"order": rows, "problems": problems, "parquet_gb_est_total": round(sum(r["parquet_gb_est"] for r in rows), 1),
            "minutes_est_total": round(sum(r["minutes_est"] for r in rows), 1), "out_free_gb": round(free_out, 1),
            "work_free_gb": round(free_work, 1), "disk_ok": free_out >= need_gb and free_work >= 10,
            "assumptions": {"gzip_ratio": dt.GZIP_RATIO, "parquet_ratio": dt.PARQUET_RATIO,
                            "parse_mb_per_second": dt.PARSE_MB_PER_SECOND}}


class _Feeder(threading.Thread):
    """Reads one data member from the zip, decompresses it and writes it to the pipe; counts lines and checks the end."""

    def __init__(self, zip_path: str, member: str, compression: str, fifo: str):
        super().__init__(daemon=True)
        self.zip_path, self.member, self.compression, self.fifo = zip_path, member, compression, fifo
        self.lines = 0
        self.bytes = 0
        self.tail = b""
        self.error: BaseException | None = None
        self.done = False

    def run(self) -> None:
        try:
            with zipfile.ZipFile(self.zip_path) as zf, zf.open(self.member) as raw:
                if self.compression == "gzip":
                    src: Any = gzip.GzipFile(fileobj=raw)
                elif self.compression == "none":
                    src = raw
                else:
                    raise RuntimeError(f"{self.compression} data files: decompress with pg_restore instead")
                with open(self.fifo, "wb") as dst:
                    while True:
                        b = src.read(CHUNK)
                        if not b:
                            break
                        self.lines += b.count(b"\n")
                        self.bytes += len(b)
                        self.tail = (self.tail + b)[-65536:]
                        dst.write(b)
            self.done = True
        except BaseException as e:  # reported by the caller
            self.error = e

    def rows(self) -> int:
        """Data rows: every newline before the COPY terminator line `\\.`."""
        body = self.tail.rstrip(b"\n")
        if not (body == b"\\." or body.endswith(b"\n\\.")):
            raise RuntimeError("data does not end with the COPY terminator (truncated?)")
        trailing = len(self.tail) - len(body)
        return self.lines - trailing


def convert_part(con: Any, zip_path: str, compression: str, encoding: str | None, part: dict[str, Any],
                 keep: list[str], dest: str, work: str) -> dict[str, Any]:
    cols = part["columns"]
    n = len(cols)
    sel = ", ".join(f'{dt.field_sql(cols.index(c) + 1, part["types"][c])} AS "{c}"' for c in keep)
    fifo_dir = os.path.join(work, "pipes")
    os.makedirs(fifo_dir, exist_ok=True)
    fifo = os.path.join(fifo_dir, f"{part['dump_id']}.pipe")
    if os.path.exists(fifo):
        os.unlink(fifo)
    os.mkfifo(fifo)
    tmp = dest + ".tmp"
    if os.path.exists(tmp):
        os.unlink(tmp)
    feeder = _Feeder(zip_path, part["member"], compression, fifo)
    feeder.start()
    enc = "" if (encoding or "UTF8").upper() in ("UTF8", "UTF-8") else ", encoding='latin-1'"
    sql = (f"COPY (SELECT {sel} FROM (SELECT string_split(line, chr(9)) AS f, line FROM read_csv(?, "
           "columns={'line': 'VARCHAR'}, delim=?, quote='', escape='', header=false, compression='none', "
           f"auto_detect=false, strict_mode=true, new_line='\\n', nullstr='\x01\x01'{enc}) WHERE line <> '\\.') "
           f"WHERE CASE WHEN len(f) = {n} THEN true ELSE error('line with ' || len(f) || ' fields, expected {n}') END"
           ") TO '" + tmp.replace("'", "''") + "' (FORMAT parquet, COMPRESSION zstd)")
    t0 = time.monotonic()
    try:
        con.execute(sql, [fifo, "\x00"])
    finally:
        if feeder.is_alive():  # DuckDB stopped early: unblock the writer (EPIPE) and let it finish
            try:
                fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
                os.close(fd)
            except OSError:
                pass
            feeder.join(60)
        os.unlink(fifo)
    if feeder.error is not None or not feeder.done:
        raise RuntimeError(f"reading {part['member']} failed: {feeder.error!r}")
    rows = feeder.rows()
    got = con.execute("SELECT count(*) FROM read_parquet(?)", [tmp]).fetchone()[0]
    if got != rows:
        raise RuntimeError(f"{part['table']}: {got} rows written, {rows} lines in the data")
    os.replace(tmp, dest)
    return {"rows": rows, "uncompressed_bytes": feeder.bytes, "seconds": round(time.monotonic() - t0, 1)}


def convert(zip_path: str, work: str, out: str, only: list[str] | None, threads: int, memory: str) -> int:
    import duckdb
    inv = _load_inventory(work)
    zid = _zip_id(zip_path)
    if (zid["zip"], zid["zip_size"]) != (inv["zip"], inv["zip_size"]):
        raise SystemExit("the inventory was made from another zip; run inventory again")
    temp = os.path.join(work, "duckdb_tmp")
    os.makedirs(temp, exist_ok=True)
    con = duckdb.connect(config={"threads": threads, "memory_limit": memory, "temp_directory": temp,
                                 "preserve_insertion_order": False})
    names = order(inv)
    if only:
        unknown = [n for n in only if n not in inv["tables"]]
        if unknown:
            raise SystemExit("not in the inventory: " + ", ".join(unknown))
        names = [n for n in names if n in only]
    failed = 0
    for name in names:
        t = inv["tables"][name]
        tdir = os.path.join(out, name)
        os.makedirs(tdir, exist_ok=True)
        for part in t["parts"]:
            dest = os.path.join(tdir, f"part-{part['dump_id']}.parquet")
            side = dest[: -len(".parquet")] + ".json"
            want = {**zid, "dump_id": part["dump_id"], "member": part["member"], "keep": t["keep"]}
            if os.path.exists(dest) and os.path.exists(side):
                with open(side) as f:
                    have = json.load(f)
                if all(have.get(k) == v for k, v in want.items()):
                    log(f"{name} {part['table']}: already converted ({have.get('rows')} rows)")
                    continue
            log(f"{name} {part['table']}: converting {part['member']} ({(part['compressed_bytes'] or 0) / 1e9:.2f} GB)")
            try:
                res = convert_part(con, zip_path, inv["compression"], inv.get("encoding"), part, t["keep"], dest, work)
            except Exception as e:  # noqa: BLE001  (logged; the run goes on to the next table)
                failed += 1
                log(f"ALERT {name} {part['table']}: {type(e).__name__}: {e}")
                continue
            with open(side + ".tmp", "w") as f:
                json.dump({**want, **res, "converted_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                           "table": part["table"], "types": {c: part["types"][c] for c in t["keep"]}}, f, indent=1)
            os.replace(side + ".tmp", side)
            log(f"{name} {part['table']}: {res['rows']} rows in {res['seconds']} s")
    con.close()
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("inventory")
    s.add_argument("zip")
    s.add_argument("work")
    s.add_argument("--pg-restore", help="pg_restore command for a cross-check of toc.dat (optional)")
    s = sub.add_parser("plan")
    s.add_argument("work")
    s.add_argument("out")
    s = sub.add_parser("convert")
    s.add_argument("zip")
    s.add_argument("work")
    s.add_argument("out")
    s.add_argument("--only", help="comma list of tables")
    s.add_argument("--threads", type=int, default=2)
    s.add_argument("--memory", default="2GB")
    a = ap.parse_args(argv)
    if a.cmd == "inventory":
        inv = inventory(a.zip, a.work, a.pg_restore)
        summary = {n: (t.get("problem") or f"{t['compressed_bytes'] / 1e9:.2f} GB, {len(t['keep'])} of "
                       f"{t['columns_total']} columns") for n, t in inv["tables"].items()}
        print(json.dumps({"pg_dump_version": inv["pg_dump_version"], "compression": inv["compression"],
                          "encoding": inv["encoding"], "tables": summary,
                          "pg_restore_check": inv.get("pg_restore_check")}, indent=1))
        return 1 if any(t.get("problem") for t in inv["tables"].values()) else 0
    if a.cmd == "plan":
        p = plan(a.work, a.out)
        print(json.dumps(p, indent=1))
        return 0 if p["disk_ok"] else 1
    return convert(a.zip, a.work, a.out, a.only.split(",") if a.only else None, a.threads, a.memory)


if __name__ == "__main__":
    sys.exit(main())
