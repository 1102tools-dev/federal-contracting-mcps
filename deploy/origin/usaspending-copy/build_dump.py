#!/usr/bin/env python3
"""Build the copy's dump file (dump.duckdb) from dump_restore.py's Parquet, and its small daily delta file.

    build_dump.py build PARQUET_DIR OUT.duckdb [--threads 2 --memory 3GB --temp DIR]
    build_dump.py verify FILE.duckdb [--parquet PARQUET_DIR]          read-only check (JSON; exit 1 on a problem)
    build_dump.py delta DUMP.duckdb OUT.duckdb --copy COPY.duckdb [--assistance ASSISTANCE.duckdb]
                  [--changes-through D] [--checked-through D] [--today D]

The file holds USAspending's own tables as of the dump (recipients, slim transactions, awards, subawards, File C rows
with their submissions) for the query paths in dumpdb.py; nothing else reads it. `build` writes OUT.duckdb.tmp and
renames it only after `verify` passes, so a failed build never replaces a good file.

The dump is a snapshot (its file date). `delta` writes a separate small file each night from the contracts copy (and
the assistance copy, when given): every transaction modified since the dump's newest change (less a margin), with the
recipient hash, level and amounts computed by USAspending's rules, the recipient profile amounts recomputed for the
two possible restock windows (live restocks once a night; which night is current is not known), recipients new since
the dump, and recipients whose name in the newer data differs from the dump's (the daily exports carry the current
recipient lookup's name). README "USAspending database download" has the rules.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import re
import sys
import time
from typing import Any

import duckdb

SCHEMA = 1
SEARCH_START = "2007-10-01"  # USAspending's transaction index and the restock read action dates from here
MARGIN_DAYS = 3  # changes this many days before the dump's newest one are taken from the copy again
CONTRACT_TYPES = ("A", "B", "C", "D")
LOAN_TYPES = ("07", "08", "F003", "F004")


def log(msg: str) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), msg, flush=True)


def _glob(pq: str, table: str) -> str:
    files = sorted(glob.glob(os.path.join(pq, table, "part-*.parquet")))
    if not files:
        raise SystemExit(f"no Parquet for {table} in {pq}")
    return "[" + ", ".join("'" + f.replace("'", "''") + "'" for f in files) + "]"


def _has(pq: str, table: str) -> bool:
    return bool(glob.glob(os.path.join(pq, table, "part-*.parquet")))


def _sources(pq: str) -> dict[str, Any]:
    out = {}
    for side in sorted(glob.glob(os.path.join(pq, "*", "part-*.json"))):
        with open(side) as f:
            j = json.load(f)
        t = os.path.basename(os.path.dirname(side))
        s = out.setdefault(t, {"rows": 0, "parts": 0, "zip": j.get("zip"), "zip_size": j.get("zip_size")})
        s["rows"] += int(j.get("rows") or 0)
        s["parts"] += 1
    return out


def dump_date(zip_name: str | None) -> str | None:
    m = re.search(r"(\d{8})", zip_name or "")
    if not m:
        return None
    return dt.datetime.strptime(m.group(1), "%Y%m%d").date().isoformat()


def hash_sql(uei: str, duns: str, name: str) -> str:
    """USAspending's recipient hash (abstract_search.hash_col over generated_recipient_hash): MD5 of the upper-cased
    'uei-' / 'duns-' / 'name-' text, written as a UUID."""
    inner = (f"upper(CASE WHEN {uei} IS NOT NULL THEN 'uei-' || {uei} WHEN {duns} IS NOT NULL THEN 'duns-' || {duns} "
             f"ELSE 'name-' || coalesce({name}, '') END)")
    h = f"md5({inner})"
    return (f"(substr({h}, 1, 8) || '-' || substr({h}, 9, 4) || '-' || substr({h}, 13, 4) || '-' || "
            f"substr({h}, 17, 4) || '-' || substr({h}, 21, 12))")


CATEGORY_SQL = """CASE WHEN {t} IN ('A', 'B', 'C', 'D') OR {t} LIKE 'IDV%' THEN 'contract'
    WHEN {t} IN ('02', '03', '04', '05', 'F001', 'F002') THEN 'grant'
    WHEN {t} IN ('06', '10', 'F006', 'F007') THEN 'direct payment'
    WHEN {t} IN ('07', '08', 'F003', 'F004') THEN 'loans'
    WHEN {t} IN ('09', '11', 'F005', 'F008', 'F009', 'F010') THEN 'other' ELSE NULL END"""


def build(pq: str, out: str, threads: int, memory: str, temp: str | None) -> int:
    tmp = out + ".tmp"
    if os.path.exists(tmp):
        os.unlink(tmp)
    con = duckdb.connect(tmp, config={"threads": threads, "memory_limit": memory,
                                      "preserve_insertion_order": False,
                                      **({"temp_directory": temp} if temp else {})})
    src = _sources(pq)
    zips = {(s["zip"], s["zip_size"]) for s in src.values()}
    if len(zips) != 1:
        raise SystemExit(f"Parquet from more than one zip: {sorted(zips)}")
    zip_name = next(iter(zips))[0]

    def step(name: str, sql: str) -> None:
        t0 = time.monotonic()
        con.execute(sql)
        log(f"{name}: {time.monotonic() - t0:.0f} s")

    # Recipients (rpt.recipient_lookup / rpt.recipient_profile; arrays stay as Postgres array text).
    step("rl", f"CREATE TABLE rl AS SELECT * FROM read_parquet({_glob(pq, 'recipient_lookup')}) ORDER BY recipient_hash")
    step("rp", f"CREATE TABLE rp AS SELECT * FROM read_parquet({_glob(pq, 'recipient_profile')}) "
               "ORDER BY recipient_hash, recipient_level")
    # SAM business types: only rows for a (name, UEI) pair some lookup row has (what extract_business_categories asks).
    step("dn", f"""CREATE TABLE dn AS SELECT d.legal_business_name, d.uei, d.update_date, d.business_types_codes,
                   d.entity_structure FROM read_parquet({_glob(pq, 'duns')}) d
                   SEMI JOIN rl ON rl.legal_business_name = d.legal_business_name AND rl.uei = d.uei
                   ORDER BY d.uei""")
    # Transactions, slim: the index's window only. Sorted by recipient hash (profile totals, latest business
    # categories); ts_parent holds the rows with a parent hash, sorted by it (parent totals and children).
    step("ts", f"""CREATE TABLE ts AS SELECT *, {CATEGORY_SQL.format(t='type')} AS restock_category
                   FROM read_parquet({_glob(pq, 'transaction_search')}) WHERE action_date >= DATE '{SEARCH_START}'
                   ORDER BY recipient_hash, action_date""")
    step("ts_parent", "CREATE TABLE ts_parent AS SELECT transaction_unique_id, action_date, type, recipient_hash, "
                      "recipient_levels, parent_recipient_hash, generated_pragmatic_obligation, face_value_loan_guarantee "
                      "FROM ts WHERE parent_recipient_hash IS NOT NULL ORDER BY parent_recipient_hash, action_date")
    step("rcp_biz", "CREATE TABLE rcp_biz AS SELECT recipient_hash, arg_max(business_categories, (action_date, "
                    "transaction_id)) AS business_categories, max(action_date) AS latest_action_date, "
                    "arg_max(upper(recipient_name_raw), (action_date, transaction_id)) AS latest_name_raw "
                    "FROM ts WHERE recipient_hash IS NOT NULL GROUP BY 1 ORDER BY 1")
    # Awards (rpt.award_search), subawards (rpt.subaward_search).
    step("aw", f"CREATE TABLE aw AS SELECT * FROM read_parquet({_glob(pq, 'award_search')}) "
               "ORDER BY generated_unique_award_id")
    step("sub", f"CREATE TABLE sub AS SELECT * FROM read_parquet({_glob(pq, 'subaward_search')}) "
                "ORDER BY unique_award_key, broker_subaward_id")
    # File C: financial_accounts_by_awards with what /awards/funding/ joins (funding.py FUNDING_SQL), per award id.
    for t in ("submission_attributes", "dabs_submission_window_schedule", "treasury_appropriation_account",
              "federal_account", "object_class", "ref_program_activity", "disaster_emergency_fund_code", "agency",
              "toptier_agency", "subtier_agency", "ref_country_code", "external_data_load_date", "external_data_type"):
        if _has(pq, t):
            step(t, f"CREATE TABLE {t} AS SELECT * FROM read_parquet({_glob(pq, t)})")
    step("fb", f"""CREATE TABLE fb AS
        SELECT faba.financial_accounts_by_awards_id AS faba_id, faba.award_id, faba.submission_id,
               faba.transaction_obligated_amount, faba.gross_outlay_amount_by_award_cpe AS gross_outlay_amount,
               faba.ussgl487200_down_adj_pri_ppaid_undel_orders_oblig_refund_cpe AS ussgl487200,
               faba.ussgl497200_down_adj_pri_paid_deliv_orders_oblig_refund_cpe AS ussgl497200,
               faba.disaster_emergency_fund_code, fa.federal_account_code AS federal_account, fa.account_title,
               oc.object_class, oc.object_class_name, pa.program_activity_code, pa.program_activity_name,
               sa.reporting_fiscal_year, sa.reporting_fiscal_quarter, sa.reporting_fiscal_period AS reporting_fiscal_month,
               sa.quarter_format_flag AS is_quarterly_submission, sa.is_final_balances_for_fy, sa.reporting_agency_name,
               sa.toptier_code AS reporting_toptier_code, dabs.submission_reveal_date,
               faba.piid, faba.parent_award_id, faba.fain, faba.uri
        FROM read_parquet({_glob(pq, 'financial_accounts_by_awards')}) faba
        LEFT JOIN treasury_appropriation_account taa ON taa.treasury_account_identifier = faba.treasury_account_id
        LEFT JOIN federal_account fa ON fa.id = taa.federal_account_id
        LEFT JOIN object_class oc ON oc.id = faba.object_class_id
        LEFT JOIN ref_program_activity pa ON pa.id = faba.program_activity_id
        JOIN submission_attributes sa ON sa.submission_id = faba.submission_id
        JOIN dabs_submission_window_schedule dabs ON dabs.id = sa.submission_window_id
        ORDER BY faba.award_id""")
    step("fb_ids", "CREATE TABLE fb_ids AS SELECT DISTINCT 'piid' AS kind, piid AS id, parent_award_id AS parent, "
                   "award_id FROM fb WHERE piid IS NOT NULL UNION ALL SELECT DISTINCT 'fain', fain, NULL, award_id FROM fb "
                   "WHERE fain IS NOT NULL UNION ALL SELECT DISTINCT 'uri', uri, NULL, award_id FROM fb WHERE uri IS NOT NULL "
                   "ORDER BY 1, 2")
    stats = con.execute("SELECT max(last_modified_date), max(action_date), count(*) FROM ts").fetchone()
    meta = {"schema": SCHEMA, "zip": zip_name, "dump_date": dump_date(zip_name),
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "ts_max_last_modified": str(stats[0]) if stats[0] is not None else None,
            "ts_max_action_date": str(stats[1]) if stats[1] is not None else None, "sources": src,
            "counts": {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                       for t in ("rl", "rp", "dn", "ts", "ts_parent", "rcp_biz", "aw", "sub", "fb", "fb_ids")}}
    con.execute("CREATE TABLE meta (k VARCHAR, v VARCHAR)")
    con.execute("INSERT INTO meta VALUES ('meta', ?)", [json.dumps(meta, sort_keys=True, default=str)])
    con.close()
    problems = verify(tmp, pq)
    if problems:
        for p in problems:
            log(f"ALERT verify: {p}")
        return 2
    os.replace(tmp, out)
    log(f"built {out}: {json.dumps(meta['counts'])}")
    return 0


def read_meta(con: Any, table: str = "meta") -> dict[str, Any]:
    row = con.execute(f"SELECT v FROM {table} WHERE k = 'meta'").fetchone()
    if not row:
        raise ValueError("no meta row")
    return json.loads(row[0])


def verify(path: str, pq: str | None = None) -> list[str]:
    problems = []
    con = duckdb.connect(path, read_only=True, config={"threads": 1})
    try:
        meta = read_meta(con)
        if meta.get("schema") != SCHEMA:
            problems.append(f"schema {meta.get('schema')} (expected {SCHEMA})")
        src = meta.get("sources") or {}
        for table, want in (meta.get("counts") or {}).items():
            have = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            if have != want:
                problems.append(f"{table}: {have} rows, the build counted {want}")
        # Every source row is in the file, except transactions before the index's window (counted separately).
        for table, name in (("rl", "recipient_lookup"), ("rp", "recipient_profile"), ("aw", "award_search"),
                            ("sub", "subaward_search")):
            want = (src.get(name) or {}).get("rows")
            have = meta["counts"].get(table)
            if want is not None and want != have:
                problems.append(f"{table}: {have} rows, the dump's {name} has {want}")
        fb_src = (src.get("financial_accounts_by_awards") or {}).get("rows")
        if fb_src is not None and meta["counts"]["fb"] > fb_src:
            problems.append(f"fb: {meta['counts']['fb']} rows, more than the dump's {fb_src}")
        if pq:
            before = con.execute(f"SELECT count(*) FROM read_parquet({_glob(pq, 'transaction_search')}) "
                                 f"WHERE action_date < DATE '{SEARCH_START}' OR action_date IS NULL").fetchone()[0]
            want = (src.get("transaction_search") or {}).get("rows")
            if want is not None and meta["counts"]["ts"] + before != want:
                problems.append(f"ts: {meta['counts']['ts']} + {before} before {SEARCH_START} != {want}")
            lost = con.execute(f"SELECT count(*) FROM read_parquet({_glob(pq, 'financial_accounts_by_awards')}) f "
                               "ANTI JOIN fb ON fb.faba_id = f.financial_accounts_by_awards_id").fetchone()[0]
            if lost:
                # rows whose submission or window is missing: live's inner joins drop them too; reported, not fatal
                log(f"note: {lost} File C rows have no submission or window row (left out, as live's joins do)")
        dup = con.execute("SELECT count(*) FROM (SELECT recipient_hash, recipient_level FROM rp GROUP BY ALL "
                          "HAVING count(*) > 1)").fetchone()[0]
        if dup:
            problems.append(f"rp: {dup} duplicate (hash, level) rows")
        dup = con.execute("SELECT count(*) FROM (SELECT recipient_hash FROM rl WHERE recipient_hash IS NOT NULL "
                          "GROUP BY 1 HAVING count(*) > 1)").fetchone()[0]
        if dup:
            problems.append(f"rl: {dup} duplicate hashes")
        bad = con.execute("SELECT count(*) FROM ts WHERE transaction_unique_id IS NULL").fetchone()[0]
        if bad:
            problems.append(f"ts: {bad} rows without a transaction key")
        if not meta.get("dump_date"):
            problems.append("no dump date in the zip name")
    except (duckdb.Error, ValueError, KeyError) as e:
        problems.append(f"unreadable: {type(e).__name__}: {e}")
    finally:
        con.close()
    return problems


# ---------------------------------------------------------------------------
# Daily delta
# ---------------------------------------------------------------------------

def _cols(con: Any, table: str) -> set[str]:
    return {r[0] for r in con.execute(f"SELECT column_name FROM (DESCRIBE {table})").fetchall()}


def _first(have: set[str], *names: str) -> str:
    for n in names:
        if n in have:
            return n
    return "NULL"


def _src_contracts(con: Any) -> str:
    have = _cols(con, "cp.tx")
    typ = (f"CASE WHEN {_first(have, 'award_type_code')} IS NOT NULL THEN {_first(have, 'award_type_code')} "
           f"ELSE 'IDV_' || {_first(have, 'idv_type_code')} END")
    return f"""SELECT contract_transaction_unique_key AS transaction_unique_id, action_date, {typ} AS type,
        recipient_uei, recipient_duns AS recipient_unique_id, {_first(have, 'recipient_name_raw', 'recipient_name')}
        AS recipient_name_raw, {_first(have, 'recipient_name')} AS recipient_name, recipient_parent_uei AS parent_uei,
        recipient_parent_duns AS parent_recipient_unique_id,
        {_first(have, 'recipient_parent_name_raw', 'recipient_parent_name')} AS parent_recipient_name_raw,
        CAST(coalesce(federal_action_obligation, 0) AS DECIMAL(23,2)) AS generated_pragmatic_obligation,
        CAST(0 AS DECIMAL(23,2)) AS face_value_loan_guarantee, last_modified_date, 'contracts' AS source
        FROM cp.tx WHERE last_modified_date >= ?"""


def _src_assistance(con: Any) -> str:
    have = _cols(con, "asst.atx")
    loan = "('07', '08', 'F003', 'F004')"
    return f"""SELECT assistance_transaction_unique_key AS transaction_unique_id, action_date,
        assistance_type_code AS type, recipient_uei, {_first(have, 'recipient_duns')} AS recipient_unique_id,
        {_first(have, 'recipient_name_raw', 'recipient_name')} AS recipient_name_raw,
        {_first(have, 'recipient_name')} AS recipient_name, recipient_parent_uei AS parent_uei,
        {_first(have, 'recipient_parent_duns')} AS parent_recipient_unique_id,
        {_first(have, 'recipient_parent_name_raw', 'recipient_parent_name')} AS parent_recipient_name_raw,
        CAST(coalesce(CASE WHEN assistance_type_code IN {loan} THEN original_loan_subsidy_cost
                      ELSE federal_action_obligation END, 0) AS DECIMAL(23,2)) AS generated_pragmatic_obligation,
        CAST(CASE WHEN assistance_type_code IN {loan} THEN coalesce(face_value_of_loan, 0) ELSE 0 END AS DECIMAL(23,2))
        AS face_value_loan_guarantee, last_modified_date, 'assistance' AS source
        FROM asst.atx WHERE last_modified_date >= ?"""


def _biz_new(con: Any) -> None:
    """rcp_biz_new: recipients whose latest transaction (live: action_date DESC, transaction_id DESC) may now be a
    newer one: its business categories, or ambiguous when the newest day has more than one candidate or the newest
    is an assistance row (FABS categories are not computed here)."""
    import award_detail as ad
    rows = con.execute("""
        WITH cand AS (SELECT recipient_hash, max(action_date) AS d FROM dtx GROUP BY 1)
        SELECT c.recipient_hash, c.d, b.latest_action_date,
               (SELECT list(transaction_unique_id) FROM dtx x WHERE x.recipient_hash = c.recipient_hash
                AND x.action_date = c.d) AS keys,
               (SELECT list(source) FROM dtx x WHERE x.recipient_hash = c.recipient_hash AND x.action_date = c.d) AS srcs
        FROM cand c LEFT JOIN d.rcp_biz b ON b.recipient_hash = c.recipient_hash""").fetchall()
    flag_cols = [*ad.BIZ_FLAGS.values(), *ad.BIZ_TEXT.values()]
    have = _cols(con, "cp.tx")
    sel = ", ".join(f'"{c}"' if c in have else f'NULL AS "{c}"' for c in flag_cols)
    out = []
    for h, d, dump_d, keys, srcs in rows:
        if dump_d is not None and dump_d > d:
            continue  # the dump's latest is still the latest
        if len(keys) != 1 or (dump_d is not None and dump_d == d) or srcs[0] != "contracts":
            out.append((h, None, True))
            continue
        r = con.execute(f"SELECT {sel} FROM cp.tx WHERE action_date = ? AND contract_transaction_unique_key = ?",
                        [d, keys[0]]).fetchone()
        if r is None:
            out.append((h, None, True))
            continue
        slugs = ad.business_category_slugs(dict(zip(flag_cols, r)))
        out.append((h, "{" + ",".join(slugs) + "}", False))
    con.execute("CREATE TABLE rcp_biz_new (recipient_hash VARCHAR, business_categories VARCHAR, ambiguous BOOLEAN)")
    if out:
        con.executemany("INSERT INTO rcp_biz_new VALUES (?, ?, ?)", out)


def windows(today: dt.date) -> tuple[dt.date, dt.date]:
    """The two restock windows' first excluded day: live's restock keeps action_date >= now() - 1 year, which for a
    restock run during day D (not exactly at midnight) keeps action dates after D less one year. D is today or
    yesterday (the nightly restock may not have run yet)."""
    def minus_year(d: dt.date) -> dt.date:
        try:
            return d.replace(year=d.year - 1)
        except ValueError:  # 29 February
            return d.replace(year=d.year - 1, day=28)
    return minus_year(today), minus_year(today - dt.timedelta(days=1))


def delta(dump_path: str, out: str, copy_path: str, asst_path: str | None, changes_through: str | None,
          checked_through: str | None, today: dt.date, memory: str, threads: int) -> int:
    tmp = out + ".tmp"
    if os.path.exists(tmp):
        os.unlink(tmp)
    con = duckdb.connect(tmp, config={"threads": threads, "memory_limit": memory})
    con.execute(f"ATTACH '{dump_path}' AS d (READ_ONLY)")
    con.execute(f"ATTACH '{copy_path}' AS cp (READ_ONLY)")
    meta = read_meta(con, "d.meta")
    newest = meta.get("ts_max_last_modified")
    if not newest:
        raise SystemExit("the dump file has no newest change date")
    cutoff = dt.date.fromisoformat(newest[:10]) - dt.timedelta(days=MARGIN_DAYS)
    parts = [_src_contracts(con)]
    args: list[Any] = [cutoff]
    if asst_path:
        con.execute(f"ATTACH '{asst_path}' AS asst (READ_ONLY)")
        parts.append(_src_assistance(con))
        args.append(cutoff)
    h = hash_sql("s.recipient_uei", "s.recipient_unique_id", "s.recipient_name_raw")
    ph = hash_sql("s.parent_uei", "s.parent_recipient_unique_id", "s.parent_recipient_name_raw")
    con.execute(f"""CREATE TABLE dtx AS
        SELECT s.*, {h} AS recipient_hash,
               CASE WHEN EXISTS (SELECT 1 FROM d.rl WHERE rl.recipient_hash = {ph}) THEN {ph} END AS parent_recipient_hash,
               {CATEGORY_SQL.format(t='s.type')} AS restock_category
        FROM ({' UNION ALL '.join(parts)}) s WHERE s.action_date >= DATE '{SEARCH_START}'""", args)
    # levels: the recipient's profile levels as Postgres array text, like transaction_search.recipient_levels
    con.execute("""CREATE TABLE dtx2 AS SELECT x.*, '{' || coalesce((SELECT string_agg(recipient_level, ',' ORDER BY
                   recipient_level) FROM d.rp WHERE rp.recipient_hash = x.recipient_hash), '') || '}' AS levels
                   FROM dtx x""")
    con.execute("DROP TABLE dtx")
    con.execute("ALTER TABLE dtx2 RENAME TO dtx")
    # Recipient profile amounts by the restock rule (restock_recipient_profile.sql steps 3-4) over the dump's
    # transactions not replaced since, plus the newer ones, for both windows.
    edge_today, edge_yday = windows(today)
    con.execute(f"""CREATE TEMP VIEW tx_all AS
        SELECT transaction_unique_id, action_date, type, restock_category, recipient_uei, recipient_unique_id,
               recipient_name_raw, parent_uei, generated_pragmatic_obligation FROM d.ts
        WHERE action_date > DATE '{edge_yday}' AND transaction_unique_id NOT IN (SELECT transaction_unique_id FROM dtx)
        UNION ALL
        SELECT transaction_unique_id, action_date, type, restock_category, recipient_uei, recipient_unique_id,
               recipient_name_raw, parent_uei, generated_pragmatic_obligation FROM dtx
        WHERE action_date > DATE '{edge_yday}'""")
    rh = hash_sql("recipient_uei", "recipient_unique_id", "recipient_name_raw")
    amounts = """sum(CASE WHEN cat = 'contract' THEN amt ELSE 0 END) AS c, sum(CASE WHEN cat = 'grant' THEN amt ELSE 0 END)
        AS g, sum(CASE WHEN cat = 'direct payment' THEN amt ELSE 0 END) AS dp, sum(CASE WHEN cat = 'loans' THEN amt ELSE 0 END)
        AS l, sum(CASE WHEN cat NOT IN ('contract', 'grant', 'direct payment', 'loans') OR cat IS NULL THEN amt ELSE 0 END)
        AS o, sum(amt) AS total, count(*) AS n, list(DISTINCT coalesce(cat, 'other')) AS types"""
    con.execute(f"""CREATE TABLE rp_amt AS
        WITH t AS (SELECT {rh} AS h, CASE WHEN parent_uei IS NOT NULL THEN 'C' ELSE 'R' END AS lvl, parent_uei,
                          restock_category AS cat, coalesce(generated_pragmatic_obligation, 0) AS amt,
                          action_date > DATE '{edge_today}' AS in_today
                   FROM tx_all WHERE type IS NOT NULL)
        SELECT h AS recipient_hash, lvl AS recipient_level, 'today' AS win, {amounts} FROM t WHERE in_today GROUP BY 1, 2
        UNION ALL SELECT h, lvl, 'yesterday', {amounts} FROM t GROUP BY 1, 2
        UNION ALL SELECT NULL, 'P:' || parent_uei, 'today', {amounts} FROM t WHERE in_today AND parent_uei IS NOT NULL
                  GROUP BY parent_uei
        UNION ALL SELECT NULL, 'P:' || parent_uei, 'yesterday', {amounts} FROM t WHERE parent_uei IS NOT NULL
                  GROUP BY parent_uei""")
    # The profile rows with both windows' amounts (search_recipients reads this one table).
    cols = ("c", "g", "dp", "l", "o", "total", "n")

    def amt_cols(w: str, alias: str) -> str:
        return ", ".join(f"coalesce({alias}.{c}, 0) AS amt_{w}_{c}" for c in cols) + \
            f", coalesce({alias}.types, []) AS types_{w}"
    con.execute("""CREATE TEMP VIEW rp_amt_k AS SELECT *, CASE WHEN recipient_hash IS NULL THEN recipient_level
                   ELSE recipient_hash || '/' || recipient_level END AS k FROM rp_amt""")
    con.execute(f"""CREATE TABLE rp_now AS
        WITH r AS (SELECT recipient_hash, recipient_level, recipient_unique_id, uei, recipient_name,
                          CASE WHEN recipient_level = 'P' THEN 'P:' || uei
                               ELSE CAST(recipient_hash AS VARCHAR) || '/' || recipient_level END AS k FROM d.rp)
        SELECT r.recipient_hash, r.recipient_level, r.recipient_unique_id, r.uei, r.recipient_name,
               {amt_cols('t', 'wt')}, {amt_cols('y', 'wy')}
        FROM r LEFT JOIN (SELECT * FROM rp_amt_k WHERE win = 'today') wt ON wt.k = r.k
        LEFT JOIN (SELECT * FROM rp_amt_k WHERE win = 'yesterday') wy ON wy.k = r.k""")
    # Recipients the dump does not know (new since, or a level the dump's profile lacks), and names the newer data
    # gives differently.
    con.execute(f"""CREATE TABLE rcp_new AS
        SELECT DISTINCT recipient_hash, recipient_uei, recipient_unique_id, upper(recipient_name) AS name FROM dtx
        WHERE NOT EXISTS (SELECT 1 FROM d.rp WHERE rp.recipient_hash = dtx.recipient_hash AND rp.recipient_level =
                          CASE WHEN dtx.parent_uei IS NOT NULL THEN 'C' ELSE 'R' END)
        UNION SELECT DISTINCT NULL, parent_uei, parent_recipient_unique_id, upper(parent_recipient_name_raw) FROM dtx
        WHERE parent_uei IS NOT NULL AND NOT EXISTS (SELECT 1 FROM d.rp WHERE rp.uei = dtx.parent_uei AND
                                                     rp.recipient_level = 'P')""")
    _biz_new(con)
    # A newer transaction whose raw name is neither the dump's latest raw name for the recipient nor its lookup name
    # may rename the recipient at USAspending's next lookup rebuild: answers that show it pass.
    con.execute("""CREATE TABLE rcp_renamed AS SELECT DISTINCT x.recipient_hash, upper(x.recipient_name_raw) AS name
                   FROM dtx x JOIN d.rl ON rl.recipient_hash = x.recipient_hash
                   LEFT JOIN d.rcp_biz b ON b.recipient_hash = x.recipient_hash
                   WHERE x.recipient_name_raw IS NOT NULL
                     AND upper(x.recipient_name_raw) IS DISTINCT FROM b.latest_name_raw
                     AND upper(x.recipient_name_raw) IS DISTINCT FROM upper(rl.legal_business_name)""")
    counts = {t: con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
              for t in ("dtx", "rp_amt", "rp_now", "rcp_new", "rcp_renamed", "rcp_biz_new")}
    dmeta = {"schema": SCHEMA, "dump_zip": meta.get("zip"), "dump_built_at": meta.get("built_at"),
             "cutoff": cutoff.isoformat(), "today": today.isoformat(),
             "window_after": {"today": edge_today.isoformat(), "yesterday": edge_yday.isoformat()},
             "contracts_changes_through": changes_through, "assistance": bool(asst_path),
             "assistance_checked_through": checked_through,
             "built_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "counts": counts}
    con.execute("CREATE TABLE dmeta (k VARCHAR, v VARCHAR)")
    con.execute("INSERT INTO dmeta VALUES ('meta', ?)", [json.dumps(dmeta, sort_keys=True)])
    con.execute("DETACH d")
    con.execute("DETACH cp")
    if asst_path:
        con.execute("DETACH asst")
    con.close()
    os.replace(tmp, out)
    log(f"delta {out}: {json.dumps(counts)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("build")
    s.add_argument("parquet")
    s.add_argument("out")
    s.add_argument("--threads", type=int, default=2)
    s.add_argument("--memory", default="3GB")
    s.add_argument("--temp")
    s = sub.add_parser("verify")
    s.add_argument("file")
    s.add_argument("--parquet")
    s = sub.add_parser("delta")
    s.add_argument("dump")
    s.add_argument("out")
    s.add_argument("--copy", required=True)
    s.add_argument("--assistance")
    s.add_argument("--changes-through")
    s.add_argument("--checked-through")
    s.add_argument("--today", help="YYYY-MM-DD (default: today, UTC)")
    s.add_argument("--threads", type=int, default=2)
    s.add_argument("--memory", default="2GB")
    a = ap.parse_args(argv)
    if a.cmd == "build":
        return build(a.parquet, a.out, a.threads, a.memory, a.temp)
    if a.cmd == "verify":
        problems = verify(a.file, a.parquet)
        print(json.dumps({"ok": not problems, "problems": problems}, indent=1))
        return 1 if problems else 0
    today = dt.date.fromisoformat(a.today) if a.today else dt.datetime.now(dt.timezone.utc).date()
    return delta(a.dump, a.out, a.copy, a.assistance, a.changes_through, a.checked_through, today, a.memory,
                 a.threads)


if __name__ == "__main__":
    sys.exit(main())
