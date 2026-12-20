"""Build the File C (award financial) copy: the agency accounting rows that tie awards to Treasury accounts.

    build_filec.py stage ZIP|DIR|GLOB... STAGE_DIR [--fy N] [--agencies LIST]
                                                      one fiscal year's zips -> STAGE_DIR/filec-FY{N}.parquet + .json
    build_filec.py build STAGE_DIR OUT.duckdb [--threads N --memory 8GB --agencies LIST --done-log LOG]
                                                      every staged year -> one DuckDB file
    build_filec.py verify OUT.duckdb [--agencies LIST --done-log LOG]
                                                      read-only consistency check (JSON, exit 1 on a problem)
    build_filec.py stale OUT.duckdb SNAPSHOT.json     which fiscal years to download again (JSON)

Source: USAspending's custom account download, one per fiscal year (POST /api/v2/download/accounts/ with
account_level "treasury_account", submission_types ["award_financial"], fy N, period 12, agency "all"). USAspending
fails to generate the whole-year file for FY2020 on, so those years come as one download per toptier agency (agency
= its internal id): the same columns (the agency filter only narrows the rows), named
CODE_FY{N}Q1-P12_CODE_TAS_AccountBreakdownByAward_*.zip. stage takes either kind for a year, never both, and keeps
the newest zip per agency; a row found in two agencies' zips stops it. Its zip holds
*_Contracts_AccountBreakdownByAward_*.csv, *_Assistance_..._*.csv and *_Unlinked_..._*.csv (numbered _1, _2, ...
when large). From usaspending-api (download/delta_downloads/award_financial.py, delta_models/award_financial_download.py):

- fy N, period 12 holds every submission of fiscal year N: monthly periods 1-12 and quarters 1-4. Each row is one
  financial_accounts_by_awards row of one submission (transaction_obligated_amount is that period's activity,
  gross_outlay_amount_FYB_to_period_end the row's own cumulative outlay).
- Rows whose obligation, outlay and both USSGL 4872/4972 adjustments are all zero or empty are left out of the
  download. USAspending's /awards/funding/ still lists such rows (see filec.py: an award with none in the file passes).
- award_unique_key is the generated_unique_award_id of the award the row is linked to; empty when unlinked.
- last_modified_date is the submission's publication date; submission_period is FY{yyyy}Q{q} or FY{yyyy}P{pp}.

Rows are read single-threaded (descriptions hold quoted line breaks) and counted twice: by DuckDB and by Python's csv
module, which must agree exactly; amounts and dates that do not parse stop the stage. Nothing is skipped.

Output tables:
  fc      linked rows, sorted by award_unique_key (zone maps make an award's lookup a few row groups)
  fc_ids  every PIID (+ parent PIID), FAIN and URI seen, linked or not, with the award key it is linked to
  fc_sub  one row per submission in the file: reporting agency, fiscal year, period, quarterly, publication date, rows
  fc_meta schema, fiscal years, files and row counts
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import glob
import json
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile

import duckdb

SCHEMA = 1
FIRST_FY = 2017  # DATA Act submissions (File C) start in FY2017
NAME_RE = re.compile(r"FY(\d{4})")
STAMP_RE = re.compile(r"(\d{4}-\d{2}-\d{2})_H(\d{2})M(\d{2})S(\d+)")
# Whole-year downloads are FY{N}Q1-P12_All_TAS_..., one-agency ones FY{N}Q1-P12_{toptier code}_TAS_...
SCOPE_RE = re.compile(r"FY\d{4}Q\d-P\d{2}_([^_]+)_TAS_AccountBreakdownByAward")
LEAD_RE = re.compile(r"^(?!FY\d{4}_)([0-9A-Za-z]+)_FY\d{4}")  # not a FY2017_ prefix (whole-year zips)
EMPTY_RE = re.compile(r"^empty FY(\d{4}) (\S+)$")
CATEGORY_RE = re.compile(r"_(Contracts|Assistance|Unlinked)_AccountBreakdownByAward")
REQUIRED = [
    "reporting_agency_name", "submission_period", "agency_identifier_code", "main_account_code",
    "federal_account_symbol", "federal_account_name", "program_activity_code", "program_activity_name",
    "object_class_code", "object_class_name", "disaster_emergency_fund_code", "disaster_emergency_fund_name",
    "transaction_obligated_amount", "gross_outlay_amount_FYB_to_period_end",
    "USSGL487200_downward_adj_prior_year_prepaid_undeliv_order_oblig",
    "USSGL497200_downward_adj_of_prior_year_paid_deliv_orders_oblig", "award_unique_key", "award_id_piid",
    "parent_award_id_piid", "award_id_fain", "award_id_uri", "awarding_agency_code", "funding_agency_code",
    "last_modified_date",
]
MONEY = {"transaction_obligated_amount": "transaction_obligated_amount",
         "gross_outlay_amount_FYB_to_period_end": "gross_outlay_amount",
         "USSGL487200_downward_adj_prior_year_prepaid_undeliv_order_oblig": "ussgl487200",
         "USSGL497200_downward_adj_of_prior_year_paid_deliv_orders_oblig": "ussgl497200"}
TEXT = ["award_unique_key", "award_id_piid", "parent_award_id_piid", "award_id_fain", "award_id_uri",
        "reporting_agency_name", "submission_period", "agency_identifier_code", "main_account_code",
        "federal_account_symbol", "federal_account_name", "program_activity_code", "program_activity_name",
        "object_class_code", "object_class_name", "disaster_emergency_fund_code", "disaster_emergency_fund_name",
        "awarding_agency_code", "funding_agency_code"]
PERIOD_SQL = r"'^FY(\d{4})([QP])(\d{1,2})$'"


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


def _q(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def csv_records(path: str) -> int:
    """Data rows by Python's csv module (quoted line breaks are one record): the independent count."""
    csv.field_size_limit(1 << 30)
    with open(path, newline="", encoding="utf-8-sig") as f:
        n = sum(1 for _ in csv.reader(f))
    return max(n - 1, 0)


def _select(src: str, fy: int, category: str, src_zip: int = 0) -> str:
    """Typed columns from one CSV (text exactly as published; empty text is NULL)."""
    cols = [f'nullif("{c}", \'\') AS {c}' for c in TEXT]
    cols += [f'TRY_CAST(nullif("{c}", \'\') AS DECIMAL(23,2)) AS {out}' for c, out in MONEY.items()]
    cols += ["TRY_CAST(nullif(last_modified_date, '') AS DATE) AS last_modified_date"]
    return (f"SELECT {fy} AS file_fy, {_q(category)} AS category, {src_zip} AS src_zip, {', '.join(cols)}, "
            # The raw text of values that must parse, kept to count failures before they are dropped.
            + ", ".join(f'"{c}" AS raw_{out}' for c, out in MONEY.items())
            + f", last_modified_date AS raw_last_modified_date FROM {src}")


def _stamp(name: str) -> tuple[str | None, str]:
    """(generated as YYYY-MM-DDTHH:MM:SS or None, a key that sorts zips by generation time, sub-second included)."""
    st = STAMP_RE.search(name)
    if not st:
        return None, ""
    return f"{st.group(1)}T{st.group(2)}:{st.group(3)}:{st.group(4)[:2]}", \
        f"{st.group(1)}T{st.group(2)}{st.group(3)}{st.group(4).ljust(8, '0')}"


def zip_info(path: str) -> dict:
    """What a download's file name says: fiscal year, scope ("All" = the whole-year file, else the toptier code of a
    one-agency file) and generation time. The agency downloader prefixes the code: CODE_FY2020Q1-P12_CODE_TAS_..."""
    name = os.path.basename(path)
    m = NAME_RE.search(name)
    sc = SCOPE_RE.search(name)
    lead = LEAD_RE.match(name)
    scope = sc.group(1) if sc else (lead.group(1) if lead else "All")
    if lead and sc and lead.group(1) != sc.group(1):
        sys.exit(f"{name}: its prefix {lead.group(1)} and its agency {sc.group(1)} differ")
    generated, key = _stamp(name)
    return {"path": path, "zip": name, "fy": int(m.group(1)) if m else None, "agency": scope,
            "generated": generated, "key": key, "mtime": os.path.getmtime(path)}


def expand_sources(srcs: list[str]) -> list[str]:
    """Zips from the arguments: a zip, a folder (every *.zip directly in it) or a glob pattern. Each zip once."""
    out, seen = [], set()
    for s in srcs:
        if os.path.isdir(s):
            found = sorted(glob.glob(os.path.join(s, "*.zip")))
        elif os.path.isfile(s):
            found = [s]
        elif glob.has_magic(s):
            found = sorted(glob.glob(s))
        else:
            sys.exit(f"{s}: no such file or folder")
        if not found:
            sys.exit(f"{s}: no zip there")
        for f in found:
            r = os.path.realpath(f)
            if r not in seen:
                seen.add(r)
                out.append(f)
    return out


def select_zips(paths: list[str], fy_arg: int | None) -> tuple[int, list[dict], list[dict]]:
    """(fiscal year, the zips to stage, the zips left out with why). One fiscal year only. Whole-year and one-agency
    zips of a year hold the same rows, so a mix stops; of two zips with the same scope (an agency fetched again) the
    newest by generation time (then file time) is kept."""
    infos = [zip_info(p) for p in paths]
    fys = {i["fy"] for i in infos if i["fy"] is not None}
    if fy_arg:
        if fys - {fy_arg}:
            sys.exit(f"--fy {fy_arg}, but the zips name fiscal years {sorted(fys)}")
        fy = fy_arg
    elif len(fys) == 1 and all(i["fy"] for i in infos):
        fy = fys.pop()
    elif not fys:
        sys.exit(f"{infos[0]['zip']}: no fiscal year in the name; pass --fy")
    else:
        sys.exit(f"zips of more than one fiscal year ({sorted(fys)}); stage one year at a time")
    whole = [i["zip"] for i in infos if i["agency"] == "All"]
    agency = [i["zip"] for i in infos if i["agency"] != "All"]
    if whole and agency:
        sys.exit(f"FY{fy}: a whole-year zip ({', '.join(whole)}) and {len(agency)} one-agency zips hold the same rows; "
                 f"stage one kind only")
    groups: dict = {}
    for i in infos:
        groups.setdefault(i["agency"], []).append(i)
    chosen, skipped = [], []
    for scope in sorted(groups):
        g = sorted(groups[scope], key=lambda i: (i["key"], i["mtime"]), reverse=True)
        chosen.append(g[0])
        skipped += [{"zip": i["zip"], "agency": scope, "reason": f"older than {g[0]['zip']}"} for i in g[1:]]
    return fy, chosen, skipped


def read_agency_list(path: str) -> list[str]:
    """Toptier codes from the downloader's agency list: one agency per line, "ID CODE" or "CODE" (last word)."""
    codes = []
    with open(path) as f:
        for line in f:
            w = line.split("#", 1)[0].split()
            if w and w[-1] not in codes:
                codes.append(w[-1])
    return codes


def read_empty(path: str | None) -> dict:
    """{fy: {codes}} of "empty FY{N} CODE" lines (the downloader's agency_done.log: the agency had no rows)."""
    out: dict = {}
    if path and os.path.exists(path):
        with open(path) as f:
            for line in f:
                m = EMPTY_RE.match(line.strip())
                if m:
                    out.setdefault(int(m.group(1)), set()).add(m.group(2))
    return out


def missing_agencies(fy: int, present, listed: list[str], empty: dict) -> list[str]:
    return [c for c in listed if c not in set(present) and c not in empty.get(fy, set())]


def stage(a) -> None:
    """One fiscal year's zips -> filec-FY{N}.parquet and filec-FY{N}.json (written last: its presence means done).
    The zips are the whole-year download or one download per agency (see select_zips); together they are the year."""
    srcs = getattr(a, "srcs", None) or [a.zip]
    fy, chosen, skipped = select_zips(expand_sources(srcs), a.fy)
    for s in skipped:
        log(f"FY{fy}: left out {s['zip']} ({s['reason']})")
    source = "whole-year" if chosen[0]["agency"] == "All" else "agency"
    os.makedirs(a.stage_dir, exist_ok=True)
    out = os.path.join(a.stage_dir, f"filec-FY{fy}.parquet")
    scratch = tempfile.mkdtemp(prefix="filec-", dir=getattr(a, "scratch", None) or a.stage_dir)
    con = duckdb.connect()
    con.execute(f"SET threads={a.threads}; SET memory_limit='{a.memory}'; SET preserve_insertion_order=false; "
                f"SET temp_directory={_q(os.path.join(scratch, 'spill'))}")
    files = []
    i = 0
    try:
        for zi, z in enumerate(chosen):
            with zipfile.ZipFile(z["path"]) as zf:
                names = sorted(n.filename for n in zf.infolist() if n.filename.lower().endswith(".csv"))
                if not names:
                    sys.exit(f"{z['zip']}: no CSV inside")
                for name in names:
                    cm = CATEGORY_RE.search(os.path.basename(name))
                    category = cm.group(1) if cm else ""
                    dest = os.path.join(scratch, f"part{i}.csv")
                    with zf.open(name) as src, open(dest, "wb") as dst:
                        shutil.copyfileobj(src, dst, 16 * 1024 * 1024)
                    py_rows = csv_records(dest)
                    # Single-threaded, strict: a malformed row stops the stage instead of being skipped.
                    src_sql = (f"read_csv({_q(dest)}, header=true, all_varchar=true, quote='\"', escape='\"', "
                               f"parallel=false, strict_mode=true, ignore_errors=false, null_padding=false)")
                    cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {src_sql}").fetchall()]
                    missing = [c for c in REQUIRED if c not in cols]
                    if missing:
                        sys.exit(f"{z['zip']} {name}: missing columns {missing}")
                    verb = "CREATE TEMP TABLE st AS" if i == 0 else "INSERT INTO st"
                    con.execute(f"{verb} {_select(src_sql, fy, category, zi)}")
                    db_rows = con.execute("SELECT count(*) FROM st WHERE category = ?", [category]).fetchone()[0] \
                        - sum(f["rows"] for f in files if f["category"] == category)
                    if db_rows != py_rows:
                        sys.exit(f"{name}: DuckDB read {db_rows:,} rows, the csv module counts {py_rows:,}; stopped")
                    files.append({"csv": os.path.basename(name), "category": category, "rows": py_rows,
                                  "zip": z["zip"]})
                    log(f"FY{fy} {os.path.basename(name)}: {py_rows:,} rows")
                    os.remove(dest)
                    i += 1
        bad = {}
        for c, out_col in MONEY.items():
            n = con.execute(f"SELECT count(*) FROM st WHERE raw_{out_col} <> '' AND {out_col} IS NULL").fetchone()[0]
            if n:
                bad[c] = n
        n = con.execute("SELECT count(*) FROM st WHERE raw_last_modified_date <> '' AND last_modified_date IS NULL"
                        ).fetchone()[0]
        if n:
            bad["last_modified_date"] = n
        n = con.execute(f"SELECT count(*) FROM st WHERE NOT regexp_matches(coalesce(submission_period, ''), "
                        f"{PERIOD_SQL})").fetchone()[0]
        if n:
            bad["submission_period"] = n
        if bad:
            sys.exit(f"FY{fy}: values that do not parse (rows): {bad}; stopped")
        if len(chosen) > 1:
            # Each agency's download holds only its own accounts' rows. A row that is identical in every kept column
            # in two agencies' zips means the downloads overlap (or one zip was renamed): staging both would count
            # it twice.
            keep = ", ".join(["category"] + TEXT + list(MONEY.values()) + ["last_modified_date"])
            con.execute(f"CREATE TEMP TABLE dup AS SELECT list(DISTINCT src_zip) AS zs FROM st GROUP BY {keep} "
                        f"HAVING count(DISTINCT src_zip) > 1")
            dup = con.execute("SELECT (SELECT count(*) FROM dup), (SELECT list(DISTINCT z ORDER BY z) FROM "
                              "(SELECT unnest(zs) AS z FROM dup))").fetchone()
            if dup[0]:
                zs = ", ".join(chosen[k]["zip"] for k in sorted(dup[1]))
                sys.exit(f"FY{fy}: {dup[0]:,} rows appear in more than one zip ({zs}); stopped")
        per_zip = {r[0]: r[1:] for r in con.execute(
            "SELECT src_zip, count(*), count(award_unique_key), list(DISTINCT reporting_agency_name ORDER BY "
            "reporting_agency_name) FROM st GROUP BY 1").fetchall()}
        con.execute(f"""CREATE TEMP TABLE typed AS SELECT * EXCLUDE (raw_transaction_obligated_amount,
                raw_gross_outlay_amount, raw_ussgl487200, raw_ussgl497200, raw_last_modified_date, src_zip),
            CAST(regexp_extract(submission_period, {PERIOD_SQL}, 1) AS INTEGER) AS reporting_fiscal_year,
            regexp_extract(submission_period, {PERIOD_SQL}, 2) = 'Q' AS quarterly,
            CAST(regexp_extract(submission_period, {PERIOD_SQL}, 3) AS INTEGER) AS n FROM st""")
        con.execute("DROP TABLE st")
        other = con.execute("SELECT count(*) FROM typed WHERE reporting_fiscal_year <> file_fy").fetchone()[0]
        if other:
            sys.exit(f"FY{fy}: {other:,} rows from another fiscal year; is this the FY{fy} download?")
        tmp = out + ".tmp"
        # Quarterly submissions report period = the quarter's last month (USAspending's submission_attributes);
        # monthly ones report quarter = the period's quarter.
        con.execute(f"""COPY (SELECT * EXCLUDE (n),
                CASE WHEN quarterly THEN n * 3 ELSE n END AS reporting_fiscal_period,
                CASE WHEN quarterly THEN n ELSE (n + 2) // 3 END AS reporting_fiscal_quarter
            FROM typed ORDER BY award_unique_key NULLS LAST) TO {_q(tmp)} (FORMAT parquet, COMPRESSION zstd)""")
        rows, linked = con.execute("SELECT count(*), count(award_unique_key) FROM typed").fetchone()
        periods = [list(r) for r in con.execute(
            "SELECT reporting_fiscal_year, quarterly, n, count(*) FROM typed GROUP BY ALL ORDER BY ALL").fetchall()]
        if rows != sum(f["rows"] for f in files):
            sys.exit(f"FY{fy}: {rows:,} rows staged, the CSVs hold {sum(f['rows'] for f in files):,}; stopped")
        zips = []
        for zi, z in enumerate(chosen):
            n_rows, n_linked, names = per_zip.get(zi, (0, 0, []))
            zips.append({"zip": z["zip"], "agency": z["agency"], "generated": z["generated"],
                         "zip_bytes": os.path.getsize(z["path"]), "rows": n_rows, "linked": n_linked,
                         "reporting_agencies": names})
        listed = read_agency_list(a.agencies) if getattr(a, "agencies", None) else None
        if listed and source == "agency":
            miss = missing_agencies(fy, [z["agency"] for z in chosen], listed, read_empty(getattr(a, "done_log", None)))
            if miss:
                log(f"WARNING FY{fy}: {len(miss)} listed agencies have no zip: {' '.join(miss)}")
        os.replace(tmp, out)
        info = {"fy": fy, "source": source,
                "zip": chosen[0]["zip"] if len(chosen) == 1 else f"{len(chosen)} agency zips",
                "zip_bytes": sum(z["zip_bytes"] for z in zips),
                "generated": max((z["generated"] for z in zips if z["generated"]), default=None),
                "agencies": [z["agency"] for z in chosen], "zips": zips, "skipped": skipped,
                "csvs": files, "rows": rows, "linked": linked, "unlinked": rows - linked, "periods": periods,
                "staged_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
        write_json(os.path.join(a.stage_dir, f"filec-FY{fy}.json"), info)
        log(f"FY{fy}: {rows:,} rows ({linked:,} linked) from {len(chosen)} zip(s) -> {out}")
    finally:
        con.close()
        shutil.rmtree(scratch, ignore_errors=True)


def write_json(path: str, obj) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)


def staged(stage_dir: str) -> list[dict]:
    out = []
    for j in sorted(glob.glob(os.path.join(stage_dir, "filec-FY*.json"))):
        with open(j) as f:
            info = json.load(f)
        info["parquet"] = j[:-5] + ".parquet"
        if not os.path.exists(info["parquet"]):
            sys.exit(f"{j}: its parquet file is missing")
        out.append(info)
    return out


def build(a) -> None:
    years = staged(a.stage_dir)
    if not years:
        sys.exit("nothing staged")
    tmp = a.out + ".tmp"
    for p in (tmp, tmp + ".wal"):
        if os.path.exists(p):
            os.remove(p)
    con = duckdb.connect(tmp)
    con.execute(f"SET threads={a.threads}; SET memory_limit='{a.memory}'; SET preserve_insertion_order=true; "
                f"SET temp_directory={_q(a.out + '.spill')}")
    src = "read_parquet([" + ",".join(_q(y["parquet"]) for y in years) + "])"
    want_rows, want_linked = sum(y["rows"] for y in years), sum(y["linked"] for y in years)
    got = con.execute(f"SELECT count(*), count(award_unique_key) FROM {src}").fetchone()
    if got != (want_rows, want_linked):
        sys.exit(f"staged files hold {got}, their records say {(want_rows, want_linked)}; stopped")
    log(f"{len(years)} fiscal years, {want_rows:,} rows, {want_linked:,} linked")
    con.execute(f"""CREATE TABLE fc AS SELECT * EXCLUDE (category) FROM {src} WHERE award_unique_key IS NOT NULL
                    ORDER BY award_unique_key, reporting_fiscal_year, reporting_fiscal_period""")
    con.execute(f"""CREATE TABLE fc_ids AS
        SELECT DISTINCT * FROM (
            SELECT 'piid' AS kind, award_id_piid AS id, parent_award_id_piid AS parent, award_unique_key FROM {src}
                WHERE award_id_piid IS NOT NULL
            UNION ALL SELECT 'fain', award_id_fain, NULL, award_unique_key FROM {src} WHERE award_id_fain IS NOT NULL
            UNION ALL SELECT 'uri', award_id_uri, NULL, award_unique_key FROM {src} WHERE award_id_uri IS NOT NULL)
        ORDER BY kind, id""")
    con.execute(f"""CREATE TABLE fc_sub AS SELECT reporting_agency_name, reporting_fiscal_year, reporting_fiscal_period,
            quarterly, last_modified_date, count(*) AS rows, count(award_unique_key) AS linked
        FROM {src} GROUP BY ALL ORDER BY ALL""")
    meta = {"schema": SCHEMA, "built_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "fiscal_years": sorted(y["fy"] for y in years), "rows": want_rows, "linked": want_linked,
            "files": [{**{k: y[k] for k in ("fy", "zip", "generated", "csvs", "rows", "linked", "unlinked")},
                       # Years staged before one-agency zips were accepted came from one whole-year zip.
                       "source": y.get("source", "whole-year"), "agencies": y.get("agencies", ["All"]),
                       "zips": [{k: z.get(k) for k in ("zip", "agency", "generated", "rows", "linked",
                                                        "reporting_agencies")} for z in y.get("zips") or []]}
                      for y in years]}
    con.execute("CREATE TABLE fc_meta (k VARCHAR, v VARCHAR)")
    con.executemany("INSERT INTO fc_meta VALUES (?, ?)", [(k, json.dumps(v)) for k, v in meta.items()])
    con.execute("CHECKPOINT")
    con.close()
    shutil.rmtree(a.out + ".spill", ignore_errors=True)
    res = verify(tmp, getattr(a, "agencies", None), getattr(a, "done_log", None))
    if not res["ok"]:
        sys.exit("verify failed: " + "; ".join(res["problems"]))
    os.replace(tmp, a.out)
    log(f"built {a.out}: {json.dumps({k: res[k] for k in ('fiscal_years', 'rows', 'linked')})}")


def read_meta(con) -> dict:
    return {k: json.loads(v) for k, v in con.execute("SELECT k, v FROM fc_meta").fetchall()}


def verify(path: str, agency_list: str | None = None, done_log: str | None = None,
           allow_missing: bool = False) -> dict:
    """Read-only check of a built file: {"ok": bool, "problems": [...], "warnings": [...], ...}.
    agencies_by_fy names each year's source: "all" (the whole-year zip) or the toptier codes of its one-agency zips.
    With agency_list (the downloader's agency list), an agency-split year lacking a listed agency is a problem
    (a warning with allow_missing), unless done_log records it as empty for that year."""
    problems: list[str] = []
    warnings: list[str] = []
    meta: dict = {}
    by_fy: dict = {}
    missing: dict = {}
    try:
        con = duckdb.connect(path, read_only=True)
    except duckdb.Error as e:
        return {"ok": False, "problems": [f"{type(e).__name__}: {e}"]}
    try:
        meta = read_meta(con)
        if meta.get("schema") != SCHEMA:
            problems.append(f"schema {meta.get('schema')} != {SCHEMA}")
        n_fc = con.execute("SELECT count(*) FROM fc").fetchone()[0]
        if n_fc != meta.get("linked"):
            problems.append(f"fc holds {n_fc:,} rows, fc_meta says {meta.get('linked')}")
        n_sub, n_sub_linked = con.execute("SELECT sum(rows), sum(linked) FROM fc_sub").fetchone()
        if (n_sub, n_sub_linked) != (meta.get("rows"), meta.get("linked")):
            problems.append(f"fc_sub counts {n_sub}/{n_sub_linked} differ from fc_meta {meta.get('rows')}/"
                            f"{meta.get('linked')}")
        if sum(f.get("rows", 0) for f in meta.get("files") or []) != meta.get("rows"):
            problems.append("fc_meta files do not add up to its row count")
        listed = read_agency_list(agency_list) if agency_list else None
        empty = read_empty(done_log)
        for f in meta.get("files") or []:
            fy = f.get("fy")
            if sum(c["rows"] for c in f.get("csvs") or []) != f.get("rows"):
                problems.append(f"FY{fy}: CSV row counts do not add up")
            if f.get("source", "whole-year") == "whole-year":
                by_fy[str(fy)] = "all"
                continue
            codes = f.get("agencies") or []
            by_fy[str(fy)] = sorted(codes)
            if len(set(codes)) != len(codes):
                problems.append(f"FY{fy}: an agency's zip was staged twice")
            zips = f.get("zips") or []
            if zips and sum(z.get("rows") or 0 for z in zips) != f.get("rows"):
                problems.append(f"FY{fy}: the agency zips' row counts do not add up")
            if listed is not None:
                miss = missing_agencies(fy, codes, listed, empty)
                if miss:
                    missing[str(fy)] = miss
                    (warnings if allow_missing else problems).append(
                        f"FY{fy}: {len(miss)} listed agencies missing: {' '.join(miss)}")
                extra = [c for c in codes if c not in listed]
                if extra:
                    warnings.append(f"FY{fy}: agencies not in the list: {' '.join(extra)}")
        unsorted = con.execute("SELECT count(*) FROM (SELECT award_unique_key AS k, lag(award_unique_key) OVER "
                               "(ORDER BY rowid) AS p FROM fc) WHERE p > k").fetchone()[0]
        if unsorted:
            problems.append(f"fc not sorted by award key ({unsorted} breaks)")
        dup = con.execute("SELECT count(*) FROM (SELECT reporting_agency_name, reporting_fiscal_year, "
                          "reporting_fiscal_period, quarterly FROM fc_sub GROUP BY ALL HAVING count(*) > 1)").fetchone()[0]
        if dup:
            problems.append(f"{dup} submissions carry more than one publication date")
        fys = meta.get("fiscal_years") or []
        if fys and fys != list(range(min(fys), max(fys) + 1)):
            problems.append(f"fiscal years not contiguous: {fys}")
    except duckdb.Error as e:
        problems.append(f"{type(e).__name__}: {e}")
    finally:
        con.close()
    return {"ok": not problems, "problems": problems, "warnings": warnings,
            **{k: meta.get(k) for k in ("fiscal_years", "rows", "linked", "built_at")},
            "agencies_by_fy": by_fy, "missing_agencies": missing}


# ---------------------------------------------------------------------------
# Freshness against USAspending's submission records (ref_snapshot.py --only filec writes the snapshot):
#   windows        GET /api/v2/references/submission_periods/ (revealed submission windows only)
#   publish_dates  {fy: GET /api/v2/reporting/agencies/publish_dates/?fiscal_year=fy rows}: each agency's revealed
#                  submissions with their latest publication time
# Shared with filec.py (the query service), which answers only for awards no stale agency could touch.
# ---------------------------------------------------------------------------

def norm(name) -> str:
    return " ".join(str(name or "").split()).casefold()


def windows(snapshot: dict) -> dict:
    """{(fy, month, is_quarter): due date} of every revealed submission window."""
    out = {}
    for w in snapshot.get("windows") or []:
        try:
            out[(int(w["submission_fiscal_year"]), int(w["submission_fiscal_month"]), bool(w["is_quarter"]))] = \
                str(w.get("submission_due_date") or "")
        except (KeyError, TypeError, ValueError):
            continue
    return out


def snapshot_subs(snapshot: dict) -> dict:
    """{agency (normalized name): {(fy, period, quarterly): publication day}} from publish_dates."""
    out: dict = {}
    for fy, rows in (snapshot.get("publish_dates") or {}).items():
        for r in rows or []:
            subs = out.setdefault(norm(r.get("agency_name")), {})
            for p in r.get("periods") or []:
                pub = str(((p.get("submission_dates") or {}).get("publication_date")) or "")
                if pub:
                    subs[(int(fy), int(p["period"]), bool(p.get("quarterly")))] = pub[:10]
    return out


def file_subs(rows) -> dict:
    """{agency (normalized): {(fy, period, quarterly): publication day}} from fc_sub rows
    (reporting_agency_name, fy, period, quarterly, last_modified_date)."""
    out: dict = {}
    for name, fy, period, quarterly, day, *_ in rows:
        out.setdefault(norm(name), {})[(int(fy), int(period), bool(quarterly))] = str(day)[:10] if day else ""
    return out


def status(fsubs: dict, snapshot: dict, file_fys) -> dict:
    """What the file lacks against USAspending's revealed submissions:
      stale        {agency: [reasons]}: a revealed submission missing from the file or republished since (its
                   publication day differs), a submission in the file that live no longer shows, or an agency name
                   the snapshot does not know
      missing_fys  fiscal years from FIRST_FY to the newest revealed one that the file lacks
      refetch_fys  fiscal years to download again (missing, or holding a stale agency's submissions)
      finals       {(agency, fy): (period, quarterly)}: each agency's submission in its fiscal year's latest revealed
                   window (USAspending's is_final_balances_for_fy; populate_is_final_balances_for_fy.py)
      ambiguous    agencies whose final submission cannot be told (a monthly and a quarterly one due the same day)
    """
    wins = windows(snapshot)
    ssubs = snapshot_subs(snapshot)
    stale: dict = {}
    refetch = set()

    def mark(agency, fy, why):
        stale.setdefault(agency, []).append(f"FY{fy}: {why}")
        refetch.add(fy)

    for agency, subs in ssubs.items():
        have = fsubs.get(agency, {})
        for key, day in subs.items():
            if key not in have:
                mark(agency, key[0], f"P{key[1]:02d}{' (quarterly)' if key[2] else ''} not in the file")
            elif have[key] != day:
                mark(agency, key[0], f"P{key[1]:02d} published {day}, file has {have[key]}")
    for agency, subs in fsubs.items():
        if agency not in ssubs:
            stale.setdefault(agency, []).append("not in USAspending's publish dates")
            refetch.update(k[0] for k in subs)
            continue
        for key in subs:
            if (key[0], key[1], key[2]) in wins and key not in ssubs[agency]:
                mark(agency, key[0], f"P{key[1]:02d} in the file, not on live")
    newest = max((k[0] for k in wins), default=None)
    have_fys = set(file_fys or [])
    missing = [fy for fy in range(FIRST_FY, (newest or FIRST_FY - 1) + 1) if fy not in have_fys]
    latest: dict = {}
    for (fy, month, is_q), due in wins.items():
        if (fy, is_q) not in latest or month > latest[(fy, is_q)][0]:
            latest[(fy, is_q)] = (month, due)
    finals, ambiguous = {}, set()
    for agency, subs in ssubs.items():
        for fy in {k[0] for k in subs}:
            cands = []
            for is_q in (False, True):
                if (fy, is_q) in latest:
                    month, due = latest[(fy, is_q)]
                    if (fy, month, is_q) in subs:
                        cands.append((due, month, is_q))
            if not cands:
                continue
            cands.sort()
            if len(cands) > 1 and cands[-1][0] == cands[-2][0]:
                ambiguous.add(agency)
            finals[(agency, fy)] = (cands[-1][1], cands[-1][2])
    return {"stale": stale, "missing_fys": missing, "refetch_fys": sorted(refetch | set(missing)),
            "finals": finals, "ambiguous": ambiguous, "windows": wins, "newest_fy": newest}


def stale_report(path: str, snapshot_path: str) -> dict:
    with open(snapshot_path) as f:
        snapshot = json.load(f)
    con = duckdb.connect(path, read_only=True)
    try:
        meta = read_meta(con)
        st = status(file_subs(con.execute("SELECT * FROM fc_sub").fetchall()), snapshot, meta.get("fiscal_years"))
    finally:
        con.close()
    return {"fetched_at": snapshot.get("fetched_at"), "newest_fy": st["newest_fy"], "missing_fys": st["missing_fys"],
            "refetch_fys": st["refetch_fys"], "stale_agencies": st["stale"], "ambiguous": sorted(st["ambiguous"])}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("stage")
    s.add_argument("srcs", nargs="+", metavar="ZIP|DIR|GLOB",
                   help="one fiscal year's zips: the whole-year zip, or one-agency zips (files, folders or globs)")
    s.add_argument("stage_dir")
    s.add_argument("--agencies", help="the agency list (ID CODE per line): warn about listed agencies without a zip")
    s.add_argument("--done-log", help="the downloader's agency_done.log (its 'empty FY{N} CODE' lines)")
    s.add_argument("--fy", type=int)
    s.add_argument("--scratch", help="folder for the unzipped CSVs (default: STAGE_DIR)")
    s.add_argument("--threads", type=int, default=2)
    s.add_argument("--memory", default="4GB")
    b = sub.add_parser("build")
    b.add_argument("stage_dir")
    b.add_argument("out")
    b.add_argument("--threads", type=int, default=4)
    b.add_argument("--memory", default="8GB")
    b.add_argument("--agencies", help="as verify --agencies: a listed agency missing from a year stops the build")
    b.add_argument("--done-log")
    v = sub.add_parser("verify")
    v.add_argument("db")
    v.add_argument("--agencies", help="the agency list (ID CODE per line): a year split by agency must hold each")
    v.add_argument("--done-log", help="the downloader's agency_done.log: 'empty FY{N} CODE' lines are not missing")
    v.add_argument("--allow-missing", action="store_true", help="report missing agencies as warnings, exit 0")
    t = sub.add_parser("stale")
    t.add_argument("db")
    t.add_argument("snapshot")
    a = ap.parse_args(argv)
    if a.cmd == "stage":
        stage(a)
    elif a.cmd == "build":
        build(a)
    elif a.cmd == "verify":
        res = verify(a.db, a.agencies, a.done_log, a.allow_missing)
        print(json.dumps(res, indent=1))
        return 0 if res["ok"] else 1
    else:
        print(json.dumps(stale_report(a.db, a.snapshot), indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
