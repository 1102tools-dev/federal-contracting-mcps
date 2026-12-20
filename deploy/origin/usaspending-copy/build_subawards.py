"""Build the subaward copy from get_subawards.sh's downloads: one DuckDB file the query service reads (subawards.py).

    build_subawards.py stage DIR STAGE_DIR       each downloaded window -> STAGE_DIR/<label>.{c,a}.parquet + .json
    build_subawards.py build DIR STAGE_DIR OUT.duckdb [--allow-empty]
                                                 stages what is missing, then every window -> one DuckDB file
    build_subawards.py verify OUT.duckdb [--dir DIR] [--recount]
                                                 read-only check (JSON; exit 1 on a problem)

DIR is get_subawards.sh's folder: done.log ("done LABEL ROWS rows FILE MB" / "empty LABEL") names each window and its
zip (DIR/FILE). Labels: FY2011Q1 (fiscal quarter), FY2011P01 (fiscal month, P01 = October), FY2011 (a whole year from
the older script) and TAIL{start}_{end}_{asked} (TAIL=1: the window from the start of the current quarter or month
through 366 days later, asked again on every run; the newest is used). A window's rows are exactly what USAspending
returned for it; a window that ended is never asked again.

Source (usaspending-api): POST /api/v2/bulk_download/awards/ with sub_award_types ["procurement", "grant"] and
date_type action_date is the "elasticsearch_sub_awards" download: the ids come from the subaward search index
(database_scripts/etl/subaward_es_view.sql, rows of rpt.subaward_search whose PRIME award's base action date is on or
after 2007-10-01), the rows from rpt.subaward_search, filtered on sub_action_date between the window's dates
(search/filters/time_period/query_types.py SubawardSearchTimePeriod). Each zip holds
*_Contracts_Subawards_*_1.csv (d1: prime awards from FPDS) and *_Assistance_Subawards_*_1.csv (d2), numbered _2, ...
past a million rows; column lists in download/v2/download_column_historical_lookups.py ("subaward_search").

Every column is kept as published (text). Typed beside them: sa_key (prime_award_unique_key), sa_amount
(subaward_amount), sa_action_date (subaward_action_date), sa_base_date (prime_award_base_action_date). Each CSV is
read strictly and counted twice (DuckDB and Python's csv module); the two counts, the window's done.log row count and
the rows read must agree, every amount and action date must parse and fall inside its window, or the stage stops.

Output tables:
  sub_contract    d1 rows, sorted by sa_key then sa_action_date (sa_window names the window)
  sub_assistance  d2 rows, kept for later use (the query service answers contracts only)
  sub_award       one row per prime award key in sub_contract: rows, amount sum, base action dates
  sub_window      one row per window used: dates, the start actually used (a TAIL's rows already covered by a
                  window fetched since are dropped), zip, generation time, rows
  sub_meta        schema, data date (the oldest window's generation day), coverage, totals
"""
from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import io
import json
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile
from decimal import Decimal, InvalidOperation

import duckdb

SCHEMA = 1
LABEL_RE = re.compile(r"^FY(\d{4})(?:Q([1-4])|P(\d{2}))?$")
TAIL_RE = re.compile(r"^TAIL(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})$")
DONE_RE = re.compile(r"^done (\S+) (\d+) rows (\S+)")
EMPTY_RE = re.compile(r"^empty (\S+)$")
STAMP_RE = re.compile(r"(\d{4}-\d{2}-\d{2})_H(\d{2})M(\d{2})S(\d+)")
CATEGORY_RE = re.compile(r"(Contracts|Assistance)_Subawards")
CATEGORIES = {"Contracts": "c", "Assistance": "a"}
REQUIRED = {"c": ["prime_award_unique_key", "prime_award_base_action_date", "subaward_number", "subaward_amount",
                  "subaward_action_date", "subawardee_name", "subaward_description"],
            "a": ["prime_award_unique_key", "subaward_amount", "subaward_action_date"]}
TABLES = {"c": "sub_contract", "a": "sub_assistance"}


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


def _q(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def window_dates(label: str) -> tuple[dt.date, dt.date, str, str | None]:
    """(start, end, kind "fy" | "tail", asked day for a TAIL) of a done.log label; ValueError if it is none of ours."""
    t = TAIL_RE.match(label)
    if t:
        start, end = dt.date.fromisoformat(t.group(1)), dt.date.fromisoformat(t.group(2))
        if end < start:
            raise ValueError(f"{label}: ends before it starts")
        return start, end, "tail", t.group(3)
    m = LABEL_RE.match(label)
    if not m:
        raise ValueError(f"{label}: not a window label")
    fy = int(m.group(1))
    months = [(fy - 1, mo) for mo in (10, 11, 12)] + [(fy, mo) for mo in range(1, 10)]
    if m.group(2):
        i = (int(m.group(2)) - 1) * 3
        first, last = months[i], months[i + 2]
    elif m.group(3):
        p = int(m.group(3))
        if not 1 <= p <= 12:
            raise ValueError(f"{label}: no period {p}")
        first = last = months[p - 1]
    else:
        first, last = months[0], months[11]
    return (dt.date(first[0], first[1], 1),
            dt.date(last[0], last[1], calendar.monthrange(last[0], last[1])[1]), "fy", None)


def read_done(folder: str) -> dict[str, dict]:
    """{label: {"label", "rows" (None if empty), "file" (path or None), "start", "end", "kind", "asked"}} from
    DIR/done.log; a label listed twice keeps its last line. Lines that are not ours stop (nothing is guessed)."""
    path = os.path.join(folder, "done.log")
    if not os.path.exists(path):
        sys.exit(f"{path}: missing (get_subawards.sh writes it)")
    out: dict[str, dict] = {}
    with open(path) as f:
        for n, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            d, e = DONE_RE.match(line), EMPTY_RE.match(line)
            if not (d or e):
                sys.exit(f"done.log line {n}: not understood: {line[:120]}")
            label = (d or e).group(1)
            try:
                start, end, kind, asked = window_dates(label)
            except ValueError as err:
                sys.exit(f"done.log line {n}: {err}")
            out[label] = {"label": label, "rows": int(d.group(2)) if d else None,
                          "file": os.path.join(folder, d.group(3)) if d else None,
                          "start": start, "end": end, "kind": kind, "asked": asked}
    return out


def pick_windows(done: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    """(windows to load, windows left out with why). Fiscal windows must not overlap (a quarter and one of its months,
    or a year and one of its quarters, both done: stop). Of the TAIL windows only the newest (asked last) is used, from
    the day after the last fiscal window it overlaps (that window was fetched later)."""
    fy = sorted((w for w in done.values() if w["kind"] == "fy"), key=lambda w: (w["start"], w["end"]))
    for a, b in zip(fy, fy[1:]):
        if b["start"] <= a["end"]:
            sys.exit(f"windows {a['label']} and {b['label']} overlap; remove one from done.log")
    for w in fy:
        w["eff_start"] = w["start"]
    tails = sorted((w for w in done.values() if w["kind"] == "tail"), key=lambda w: (w["asked"], w["label"]))
    skipped = [{"label": w["label"], "reason": f"older than {tails[-1]['label']}"} for w in tails[:-1]]
    use = list(fy)
    if tails:
        t = dict(tails[-1])
        covered = [w["end"] for w in fy if w["start"] <= t["end"] and w["end"] >= t["start"]]
        # A window missing between those (a month that failed) stays a gap: the query service checks coverage.
        t["eff_start"] = max([t["start"]] + [e + dt.timedelta(days=1) for e in covered])
        if t["eff_start"] > t["end"]:
            skipped.append({"label": t["label"], "reason": "every day of it is in fiscal windows"})
        else:
            use.append(t)
    return use, skipped


def merge_ranges(ranges: list[tuple[dt.date, dt.date]]) -> list[tuple[dt.date, dt.date]]:
    out: list[list[dt.date]] = []
    for s, e in sorted(ranges):
        if out and s <= out[-1][1] + dt.timedelta(days=1):
            out[-1][1] = max(out[-1][1], e)
        else:
            out.append([s, e])
    return [(s, e) for s, e in out]


def stamp_of(name: str, path: str) -> str:
    """The zip's generation time (UTC, from USAspending's file name), else its file time."""
    m = STAMP_RE.search(name)
    if m:
        return f"{m.group(1)}T{m.group(2)}:{m.group(3)}:{m.group(4)[:2]}"
    return dt.datetime.fromtimestamp(os.path.getmtime(path), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def csv_records(path: str) -> int:
    """Data rows by Python's csv module (quoted line breaks are one record): the independent count."""
    csv.field_size_limit(1 << 30)
    with open(path, newline="", encoding="utf-8-sig") as f:
        n = sum(1 for _ in csv.reader(f))
    return max(n - 1, 0)


def _reader(path: str) -> str:
    return (f"read_csv({_q(path)}, header=true, all_varchar=true, quote='\"', escape='\"', parallel=false, "
            "strict_mode=true, ignore_errors=false, null_padding=false)")


def _typed(src: str, cat: str, label: str) -> str:
    base = ("TRY_CAST(nullif(prime_award_base_action_date, '') AS DATE)" if cat == "c" else "NULL::DATE")
    return (f"SELECT *, nullif(prime_award_unique_key, '') AS sa_key, "
            f"TRY_CAST(nullif(subaward_amount, '') AS DECIMAL(23,2)) AS sa_amount, "
            f"TRY_CAST(nullif(subaward_action_date, '') AS DATE) AS sa_action_date, {base} AS sa_base_date, "
            f"{_q(label)} AS sa_window FROM {src}")


def stage_window(w: dict, stage_dir: str, threads: int = 1, memory: str = "1GB") -> dict:
    """One window's zip -> <label>.c.parquet / .a.parquet and <label>.json (written last: its presence means done).
    A window staged before from the same zip (name and size) is kept."""
    label = w["label"]
    meta_path = os.path.join(stage_dir, label + ".json")
    if w["rows"] is None:
        info = {"label": label, "zip": None, "rows": {"c": 0, "a": 0}, "done_rows": 0, "generated": None,
                "files": []}
        with open(meta_path, "w") as f:
            json.dump(info, f)
        return info
    z = w["file"]
    if not os.path.exists(z):
        sys.exit(f"{label}: {z} is missing")
    size = os.path.getsize(z)
    if os.path.exists(meta_path):
        with open(meta_path) as f:
            old = json.load(f)
        if old.get("zip") == os.path.basename(z) and old.get("zip_size") == size and old.get("schema") == SCHEMA:
            return old
    scratch = tempfile.mkdtemp(prefix="sub-", dir=stage_dir)
    con = duckdb.connect()
    con.execute(f"SET threads={threads}; SET memory_limit='{memory}'; SET preserve_insertion_order=false; "
                f"SET temp_directory={_q(os.path.join(scratch, 'spill'))}")
    files, made = [], {"c": False, "a": False}
    try:
        with zipfile.ZipFile(z) as zf:
            names = sorted(n.filename for n in zf.infolist() if n.filename.lower().endswith(".csv"))
            if not names:
                sys.exit(f"{label}: no CSV in {os.path.basename(z)}")
            for i, name in enumerate(names):
                cm = CATEGORY_RE.search(os.path.basename(name))
                if not cm:
                    sys.exit(f"{label}: {name} is neither a contracts nor an assistance subaward file")
                cat = CATEGORIES[cm.group(1)]
                dest = os.path.join(scratch, f"part{i}.csv")
                with zf.open(name) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst, 16 * 1024 * 1024)
                py_rows = csv_records(dest)
                src_sql = _reader(dest)
                cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src_sql}").fetchall()]
                missing = [c for c in REQUIRED[cat] if c not in cols]
                if missing:
                    sys.exit(f"{label} {name}: missing columns {missing}")
                table = f"st_{cat}"
                if made[cat]:
                    before = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                    con.execute(f"INSERT INTO {table} BY NAME {_typed(src_sql, cat, label)}")
                else:
                    before = 0
                    con.execute(f"CREATE TEMP TABLE {table} AS {_typed(src_sql, cat, label)}")
                    made[cat] = True
                db_rows = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0] - before
                if db_rows != py_rows:
                    sys.exit(f"{label} {name}: DuckDB read {db_rows:,} rows, the csv module counts {py_rows:,}")
                files.append({"csv": os.path.basename(name), "category": cat, "rows": py_rows})
                os.remove(dest)
        rows = {}
        for cat in ("c", "a"):
            table = f"st_{cat}"
            if not made[cat]:
                rows[cat] = 0
                continue
            bad = con.execute(f"""SELECT count(*) FILTER (WHERE sa_amount IS NULL),
                                         count(*) FILTER (WHERE sa_action_date IS NULL),
                                         count(*) FILTER (WHERE sa_action_date < ? OR sa_action_date > ?),
                                         count(*) FILTER (WHERE {'sa_base_date IS NULL' if cat == 'c' else 'false'}),
                                         count(*) FROM {table}""", [w["start"], w["end"]]).fetchone()
            if bad[0] or bad[1]:
                sys.exit(f"{label}: {bad[0]} amounts and {bad[1]} action dates do not parse")
            if bad[2]:
                sys.exit(f"{label}: {bad[2]} rows have an action date outside {w['start']} to {w['end']}")
            if bad[3]:
                sys.exit(f"{label}: {bad[3]} contract rows have no prime award base action date")
            rows[cat] = bad[4]
            out = os.path.join(stage_dir, f"{label}.{cat}.parquet")
            con.execute(f"COPY (SELECT * FROM {table} ORDER BY sa_key, sa_action_date) TO {_q(out + '.part')} "
                        "(FORMAT PARQUET, COMPRESSION ZSTD)")
            os.replace(out + ".part", out)
        if rows["c"] + rows["a"] != w["rows"]:
            sys.exit(f"{label}: done.log says {w['rows']:,} rows, the zip holds {rows['c'] + rows['a']:,}")
    finally:
        con.close()
        shutil.rmtree(scratch, ignore_errors=True)
    info = {"schema": SCHEMA, "label": label, "zip": os.path.basename(z), "zip_size": size,
            "generated": stamp_of(os.path.basename(z), z), "rows": rows, "done_rows": w["rows"], "files": files}
    with open(meta_path + ".part", "w") as f:
        json.dump(info, f)
    os.replace(meta_path + ".part", meta_path)
    return info


def stage(a) -> list[dict]:
    done = read_done(a.dir)
    use, skipped = pick_windows(done)
    for s in skipped:
        log(f"left out {s['label']} ({s['reason']})")
    os.makedirs(a.stage_dir, exist_ok=True)
    empty = [w["label"] for w in use if w["rows"] is None]
    if empty and not getattr(a, "allow_empty", False):
        sys.exit(f"empty windows {empty}: their day is unknown (no zip); fetch them again or pass --allow-empty")
    infos = []
    for w in use:
        info = stage_window(w, a.stage_dir, getattr(a, "threads", 1), getattr(a, "memory", "1GB"))
        infos.append({**w, "info": info})
        log(f"{w['label']}: {info['rows']['c']:,} contract rows, {info['rows']['a']:,} assistance rows")
    return infos


def build(a) -> None:
    infos = stage(a)
    if not infos:
        sys.exit("no windows to build")
    out = os.path.abspath(a.out)
    tmp = out + ".building"
    for p in (tmp, tmp + ".wal"):
        if os.path.exists(p):
            os.remove(p)
    con = duckdb.connect(tmp)
    con.execute(f"SET threads={a.threads}; SET memory_limit='{a.memory}'")
    windows = []
    for w in infos:
        windows.append((w["label"], w["kind"], w["start"], w["end"], w["eff_start"], w.get("asked"), w["info"]["zip"],
                        w["info"]["generated"], w["info"]["rows"]["c"], w["info"]["rows"]["a"], w["info"]["done_rows"]))
    con.execute("""CREATE TABLE sub_window (label VARCHAR, kind VARCHAR, start_date DATE, end_date DATE,
                   eff_start DATE, asked DATE, zip VARCHAR, generated TIMESTAMP, rows_contracts BIGINT,
                   rows_assistance BIGINT, done_rows BIGINT, used_contracts BIGINT, used_assistance BIGINT)""")
    con.executemany("INSERT INTO sub_window VALUES (?,?,?,?,?,?,?,?,?,?,?,NULL,NULL)", windows)
    for cat, table in TABLES.items():
        parts = [os.path.join(a.stage_dir, f"{w['label']}.{cat}.parquet") for w in infos if w["info"]["rows"][cat]]
        if parts:
            src = f"read_parquet([{', '.join(_q(p) for p in parts)}], union_by_name=true)"
            con.execute(f"""CREATE TABLE {table} AS SELECT s.* FROM {src} s JOIN sub_window w ON w.label = s.sa_window
                            WHERE s.sa_action_date >= w.eff_start ORDER BY s.sa_key, s.sa_action_date""")
        else:
            con.execute(f"CREATE TABLE {table} (sa_key VARCHAR, sa_amount DECIMAL(23,2), sa_action_date DATE, "
                        "sa_base_date DATE, sa_window VARCHAR)")
        col = "used_contracts" if cat == "c" else "used_assistance"
        con.execute(f"UPDATE sub_window SET {col} = coalesce((SELECT count(*) FROM {table} t "
                    "WHERE t.sa_window = sub_window.label), 0)")
    con.execute("""CREATE TABLE sub_award AS
                   SELECT sa_key, count(*) AS n, sum(sa_amount) AS total, min(sa_base_date) AS base_min,
                          max(sa_base_date) AS base_max, min(sa_action_date) AS first_action, max(sa_action_date) AS last_action
                   FROM sub_contract WHERE sa_key IS NOT NULL GROUP BY sa_key ORDER BY sa_key""")
    con.execute("CREATE INDEX sub_contract_key ON sub_contract (sa_key)")
    con.execute("CREATE INDEX sub_award_key ON sub_award (sa_key)")
    gens = [w["info"]["generated"] for w in infos if w["info"]["generated"]]
    tail = next((w for w in infos if w["kind"] == "tail"), None)
    cov = merge_ranges([(w["eff_start"], w["end"]) for w in infos])
    tot = con.execute("SELECT count(*), sum(sa_amount)::VARCHAR, count(*) FILTER (WHERE sa_key IS NULL) "
                      "FROM sub_contract").fetchone()
    meta = {"schema": SCHEMA, "built_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "data_date": min(gens)[:10] if gens else None,
            "coverage": [[str(s), str(e)] for s, e in cov],
            "tail": {"label": tail["label"], "start": str(tail["eff_start"]), "end": str(tail["end"]),
                     "asked": tail["asked"]} if tail else None,
            "windows": len(infos), "empty_windows": [w["label"] for w in infos if w["rows"] is None],
            "contract_rows": tot[0], "contract_amount": tot[1] or "0", "contract_rows_without_key": tot[2],
            "assistance_rows": con.execute("SELECT count(*) FROM sub_assistance").fetchone()[0]}
    con.execute("CREATE TABLE sub_meta (k VARCHAR, v VARCHAR)")
    con.executemany("INSERT INTO sub_meta VALUES (?, ?)", [(k, json.dumps(v)) for k, v in meta.items()])
    con.execute("CHECKPOINT")
    con.close()
    report = verify_file(tmp, a.dir, recount=False)
    if report["problems"]:
        sys.exit("verify failed, the live file is unchanged: " + "; ".join(report["problems"][:10]))
    os.replace(tmp, out)
    log(f"built {out}: {meta['contract_rows']:,} contract rows, {meta['assistance_rows']:,} assistance rows, "
        f"data date {meta['data_date']}, coverage {meta['coverage']}")


def read_meta(con) -> dict:
    return {k: json.loads(v) for k, v in con.execute("SELECT k, v FROM sub_meta").fetchall()}


def _recount(path: str, label: str) -> dict[str, list]:
    """{category: [rows, amount sum]} straight from a zip's CSVs with the csv module (amounts as Decimal)."""
    csv.field_size_limit(1 << 30)
    out = {"c": [0, Decimal(0)], "a": [0, Decimal(0)]}
    with zipfile.ZipFile(path) as zf:
        for name in zf.namelist():
            cm = CATEGORY_RE.search(os.path.basename(name))
            if not name.lower().endswith(".csv") or not cm:
                continue
            cat = CATEGORIES[cm.group(1)]
            with zf.open(name) as raw:
                rd = csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig", newline=""))
                for r in rd:
                    out[cat][0] += 1
                    try:
                        out[cat][1] += Decimal(r["subaward_amount"])
                    except (InvalidOperation, TypeError):
                        raise SystemExit(f"{label} {name}: amount {r.get('subaward_amount')!r} does not parse")
    return out


def verify_file(path: str, folder: str | None = None, recount: bool = False) -> dict:
    """Read-only checks; {"ok", "problems", ...}. Rows and amounts per window against the window table (and, with
    DIR, done.log; with recount, the zips themselves read again with the csv module), award sums against the rows,
    sort order, windows that overlap, rows outside their window."""
    problems: list[str] = []
    con = duckdb.connect(path, read_only=True)
    try:
        meta = read_meta(con)
        if meta.get("schema") != SCHEMA:
            problems.append(f"schema {meta.get('schema')} (want {SCHEMA})")
        wins = con.execute("SELECT label, kind, start_date, end_date, eff_start, zip, rows_contracts, rows_assistance, "
                           "done_rows, used_contracts, used_assistance FROM sub_window ORDER BY eff_start").fetchall()
        for a, b in zip(wins, wins[1:]):
            if b[4] <= a[3]:
                problems.append(f"windows {a[0]} and {b[0]} overlap")
        for label, kind, s, e, eff, zname, rc, ra, done_rows, uc, ua in wins:
            if done_rows is not None and rc + ra != done_rows:
                problems.append(f"{label}: {rc + ra} rows staged, done.log said {done_rows}")
            if kind == "fy" and (uc != rc or ua != ra):
                problems.append(f"{label}: {rc}/{ra} rows staged, {uc}/{ua} in the file")
        for cat, table in TABLES.items():
            got = dict(con.execute(f"SELECT sa_window, count(*) FROM {table} GROUP BY 1").fetchall())
            for w in wins:
                want = w[9] if cat == "c" else w[10]
                if got.get(w[0], 0) != want:
                    problems.append(f"{table} {w[0]}: {got.get(w[0], 0)} rows, the window table says {want}")
            extra = set(got) - {w[0] for w in wins}
            if extra:
                problems.append(f"{table}: rows of unknown windows {sorted(extra)}")
            outside = con.execute(f"SELECT count(*) FROM {table} t JOIN sub_window w ON w.label = t.sa_window "
                                  "WHERE t.sa_action_date < w.eff_start OR t.sa_action_date > w.end_date "
                                  "OR t.sa_action_date IS NULL OR t.sa_amount IS NULL").fetchone()[0]
            if outside:
                problems.append(f"{table}: {outside} rows outside their window or without amount or date")
        unsorted = con.execute("""SELECT count(*) FROM (SELECT sa_key, lag(sa_key) OVER (ORDER BY rowid) AS prev
                                  FROM sub_contract) WHERE sa_key < prev""").fetchone()[0]
        if unsorted:
            problems.append(f"sub_contract: {unsorted} rows out of key order")
        rows, amount = con.execute("SELECT count(*), coalesce(sum(sa_amount), 0) FROM sub_contract "
                                   "WHERE sa_key IS NOT NULL").fetchone()
        arows, aamount = con.execute("SELECT coalesce(sum(n), 0), coalesce(sum(total), 0) FROM sub_award").fetchone()
        if (rows, amount) != (arows, aamount):
            problems.append(f"sub_award sums {arows} rows {aamount}, sub_contract {rows} rows {amount}")
        if Decimal(str(meta.get("contract_amount") or "0")) != \
                con.execute("SELECT coalesce(sum(sa_amount), 0) FROM sub_contract").fetchone()[0]:
            problems.append("sub_meta contract_amount differs from the rows")
        if folder:
            done = read_done(folder)
            for label, kind, s, e, eff, zname, rc, ra, done_rows, uc, ua in wins:
                d = done.get(label)
                if d is None:
                    problems.append(f"{label}: not in done.log")
                    continue
                if (d["rows"] or 0) != rc + ra:
                    problems.append(f"{label}: done.log {d['rows']} rows, the file {rc + ra}")
                if recount and d["file"]:
                    rec = _recount(d["file"], label)
                    for cat, table in TABLES.items():
                        n, amt = con.execute(f"SELECT count(*), coalesce(sum(sa_amount), 0) FROM {table} "
                                             "WHERE sa_window = ?", [label]).fetchone()
                        if kind == "fy" and (n, amt) != (rec[cat][0], rec[cat][1]):
                            problems.append(f"{label} {table}: {n} rows {amt} in the file, the zip {rec[cat][0]} "
                                            f"rows {rec[cat][1]}")
                        if kind == "tail" and n > rec[cat][0]:
                            problems.append(f"{label} {table}: more rows than its zip")
        out = {"ok": not problems, "problems": problems, "data_date": meta.get("data_date"),
               "coverage": meta.get("coverage"), "tail": meta.get("tail"), "windows": len(wins),
               "contract_rows": rows, "contract_amount": str(amount), "awards": con.execute(
                   "SELECT count(*) FROM sub_award").fetchone()[0]}
    finally:
        con.close()
    return out


def verify(a) -> int:
    report = verify_file(a.out, a.dir, a.recount)
    print(json.dumps(report, indent=1, default=str))
    return 0 if report["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("stage")
    s.add_argument("dir")
    s.add_argument("stage_dir")
    s.add_argument("--allow-empty", action="store_true")
    s.add_argument("--threads", type=int, default=1)
    s.add_argument("--memory", default="2GB")
    b = sub.add_parser("build")
    b.add_argument("dir")
    b.add_argument("stage_dir")
    b.add_argument("out")
    b.add_argument("--allow-empty", action="store_true")
    b.add_argument("--threads", type=int, default=2)
    b.add_argument("--memory", default="4GB")
    v = sub.add_parser("verify")
    v.add_argument("out")
    v.add_argument("--dir")
    v.add_argument("--recount", action="store_true", help="read every zip again (slow)")
    a = p.parse_args(argv)
    if a.cmd == "stage":
        stage(a)
        return 0
    if a.cmd == "build":
        build(a)
        return 0
    return verify(a)


if __name__ == "__main__":
    sys.exit(main())
