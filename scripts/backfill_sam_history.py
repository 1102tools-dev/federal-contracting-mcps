"""Prepare, rehearse locally, and bulk-load 3-year historical SAM.gov opportunities into D1.

Phase 1 (100% local, zero Cloudflare calls):
    python scripts/backfill_sam_history.py --rehearse \
        --csv-dir /Users/jamesjenrette/Workspace/Scratch/sam-backfill \
        --sqlite /Users/jamesjenrette/Workspace/Scratch/sam-backfill/rehearsal.sqlite

Phase 2 (only after reviewing the rehearsal report; enforces GraphQL rowsWritten circuit breaker):
    python scripts/backfill_sam_history.py --upload-remote \
        --sqlite /Users/jamesjenrette/Workspace/Scratch/sam-backfill/rehearsal.sqlite \
        --state-dir /Users/jamesjenrette/Workspace/Scratch/sam-backfill/upload-state
"""
import argparse, csv, datetime as dt, hashlib, io, json, os, sqlite3, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import load_sam_opportunities as active_loader

ROOT = SCRIPT_DIR.parents[0]
WORKER_DIR = ROOT / "deploy/sam-gov"
HISTORY_DB_NAME = "sam-gov-opportunities-history"
HISTORY_SCHEMA = WORKER_DIR / "history-schema.sql"
ACCOUNT_ID = "846d3e41e48446abcd3570c0959f9fb5"
MONTHLY_WRITE_ABORT_CAP = 35_000_000  # 15M below the 50M free monthly cap
SQL_CHUNK_BYTES = 16_000_000
MAX_STMT_BYTES = 75_000  # D1 import enforces 100 KB max per single SQL statement
FTS_BATCH_ROWS = 50_000  # ~2s per batch, well below D1's 30s per-query timeout

ARCHIVE_FILES = [
    "FY2027_archived_opportunities.csv",
    "FY2026_archived_opportunities.csv",
    "FY2025_archived_opportunities.csv",
    "FY2024_archived_opportunities.csv",
]

ARCHIVED_COLUMNS = [
    *active_loader.FIELDS,  # includes posted_date, response_deadline_utc, is_latest
    "archived_on",
    "source_file",
    "row_hash",
]


def years_ago(iso_date: str, years: int) -> str:
    d = dt.date.fromisoformat(iso_date)
    try:
        return d.replace(year=d.year - years).isoformat()
    except ValueError:
        # Feb 29 -> Feb 28
        return d.replace(year=d.year - years, day=28).isoformat()


def base_tables_sql() -> str:
    """Return CREATE TABLE statements only (no secondary indexes, FTS, or triggers) for fast bulk load."""
    full = HISTORY_SCHEMA.read_text(encoding="utf-8")
    cut = full.index("CREATE INDEX IF NOT EXISTS arch_solicitation")
    tail = full[full.index("CREATE TABLE IF NOT EXISTS opportunity_changes"):]
    # Strip opportunity_changes secondary indexes for cleanliness or keep them (table is empty on backfill)
    return full[:cut] + "\n" + tail


def post_bulk_index_and_fts_sql() -> list[str]:
    """Statements run once after all base rows are inserted."""
    return [
        "CREATE INDEX IF NOT EXISTS arch_solicitation ON archived_opportunities(solicitation_number COLLATE NOCASE, is_latest DESC, posted_at DESC);",
        "CREATE INDEX IF NOT EXISTS arch_posted ON archived_opportunities(posted_date DESC, posted_at DESC);",
        "CREATE INDEX IF NOT EXISTS arch_facets ON archived_opportunities(is_latest, notice_type, posted_date, department, sub_tier, office, naics_code, psc_code, set_aside_code, pop_state, office_state);",
        "CREATE VIRTUAL TABLE IF NOT EXISTS archived_opportunities_fts USING fts5(title, description, content='archived_opportunities', content_rowid='rowid', tokenize='porter unicode61');",
        "INSERT INTO archived_opportunities_fts(archived_opportunities_fts) VALUES('rebuild');",
        """CREATE TRIGGER IF NOT EXISTS arch_fts_insert AFTER INSERT ON archived_opportunities BEGIN
  INSERT INTO archived_opportunities_fts(rowid, title, description) VALUES (new.rowid, new.title, new.description);
END;""",
        """CREATE TRIGGER IF NOT EXISTS arch_fts_delete AFTER DELETE ON archived_opportunities BEGIN
  INSERT INTO archived_opportunities_fts(archived_opportunities_fts, rowid, title, description) VALUES ('delete', old.rowid, old.title, old.description);
END;""",
        """CREATE TRIGGER IF NOT EXISTS arch_fts_update AFTER UPDATE ON archived_opportunities BEGIN
  INSERT INTO archived_opportunities_fts(archived_opportunities_fts, rowid, title, description) VALUES ('delete', old.rowid, old.title, old.description);
  INSERT INTO archived_opportunities_fts(rowid, title, description) VALUES (new.rowid, new.title, new.description);
END;""",
    ]


def iter_csv_rows(path: Path):
    """Stream a SAM CSV file from disk using latin-1 raw byte preservation."""
    csv.field_size_limit(sys.maxsize)
    with path.open("r", encoding="latin-1", newline="") as f:
        first = f.read(3)
        if first != "\xef\xbb\xbf":
            f.seek(0)
        reader = csv.DictReader(f)
        if reader.fieldnames != list(active_loader.COLUMNS):
            raise SystemExit(f"{path.name} changed columns: {reader.fieldnames}")
        for source in reader:
            if not source.get("NoticeId"):
                continue
            yield source


def compute_archived_on(row: dict, file_date: str) -> str:
    ad = row.get("archive_date")
    pd = row.get("posted_date")
    if ad and ad <= file_date:
        return ad
    return pd or file_date


def within_retention(row: dict, cutoff_3yr: str, cutoff_1yr: str, file_date: str) -> bool:
    pd = row.get("posted_date")
    if pd and pd >= cutoff_3yr:
        return True
    # Keep long-running notices posted >3 yrs ago if their real archive_date was within the past year
    ad = row.get("archive_date")
    if ad and cutoff_1yr <= ad <= file_date:
        return True
    return False


def row_hash_for(row: dict) -> str:
    return hashlib.sha256(json.dumps([row[f] for f in active_loader.FIELDS]).encode()).hexdigest()


def rehearse(csv_dir: Path, sqlite_path: Path, reference_date: str | None = None):
    t_start = time.time()
    manifest_path = csv_dir / "manifest.json"
    manifest = {m["file"]: m for m in json.loads(manifest_path.read_text())} if manifest_path.exists() else {}

    daily_csv = csv_dir / "ContractOpportunitiesFullCSV.csv"
    if not daily_csv.exists():
        raise SystemExit(f"Missing {daily_csv}")

    # Determine file_date from manifest Last-Modified of daily CSV, or today UTC
    if reference_date:
        file_date = reference_date
    elif "ContractOpportunitiesFullCSV.csv" in manifest and manifest["ContractOpportunitiesFullCSV.csv"].get("last_modified"):
        lm = manifest["ContractOpportunitiesFullCSV.csv"]["last_modified"]
        file_date = dt.datetime.strptime(lm, "%a, %d %b %Y %H:%M:%S %Z").date().isoformat()
    else:
        file_date = dt.datetime.now(dt.timezone.utc).date().isoformat()

    cutoff_3yr = years_ago(file_date, 3)
    cutoff_1yr = years_ago(file_date, 1)
    print(f"Rehearsal reference file_date={file_date}, cutoff_3yr={cutoff_3yr}, cutoff_1yr={cutoff_1yr}", flush=True)

    if sqlite_path.exists():
        sqlite_path.unlink()
    con = sqlite3.connect(sqlite_path)
    con.execute("PRAGMA page_size = 4096;")
    con.execute("PRAGMA journal_mode = OFF;")
    con.execute("PRAGMA synchronous = OFF;")
    con.executescript(base_tables_sql())

    # 1. Scan daily ContractOpportunitiesFullCSV.csv:
    #    - record active notice_ids + active version_key highest ranks so history stays disjoint & version-aware
    #    - capture past-archive / inactive rows from the daily file into archived_opportunities
    active_ids: set[str] = set()
    latest_rank: dict[tuple, tuple[str, str]] = {}  # version_key -> (posted_at, notice_id)
    seen_archived: set[str] = set()
    per_source_counts: dict[str, dict[str, int]] = {}

    insert_cols = ARCHIVED_COLUMNS
    insert_sql = (
        f"INSERT INTO archived_opportunities ({', '.join(insert_cols)}) "
        f"VALUES ({', '.join('?' for _ in insert_cols)})"
    )

    def update_rank(row: dict):
        key = active_loader.version_key(row)
        if key is not None:
            rank = (row["posted_at"] or "", row["notice_id"])
            if key not in latest_rank or rank > latest_rank[key]:
                latest_rank[key] = rank

    daily_stats = {"active_excluded": 0, "archived_kept": 0, "outside_cutoff": 0, "duplicate": 0}
    batch = []
    con.execute("BEGIN")
    for src in iter_csv_rows(daily_csv):
        row = active_loader.normalize(src)
        nid = row["notice_id"]
        is_active = src["Active"] == "Yes" and not (row["archive_date"] and row["archive_date"] < file_date)
        if is_active:
            active_ids.add(nid)
            update_rank(row)
            daily_stats["active_excluded"] += 1
            continue
        if nid in seen_archived:
            daily_stats["duplicate"] += 1
            continue
        if not within_retention(row, cutoff_3yr, cutoff_1yr, file_date):
            daily_stats["outside_cutoff"] += 1
            continue
        seen_archived.add(nid)
        update_rank(row)
        row["is_latest"] = 1
        row["archived_on"] = compute_archived_on(row, file_date)
        row["source_file"] = f"ContractOpportunitiesFullCSV.csv:{file_date}"
        row["row_hash"] = ""
        batch.append([row[c] for c in insert_cols])
        daily_stats["archived_kept"] += 1
        if len(batch) >= 2000:
            con.executemany(insert_sql, batch)
            batch.clear()
    if batch:
        con.executemany(insert_sql, batch)
        batch.clear()
    con.commit()
    per_source_counts["ContractOpportunitiesFullCSV.csv"] = daily_stats
    print(f"  Daily CSV: {daily_stats}", flush=True)

    # 2. Stream FY2027 -> FY2024 archived CSVs (newest first)
    for fname in ARCHIVE_FILES:
        fpath = csv_dir / fname
        if not fpath.exists():
            raise SystemExit(f"Missing {fpath}")
        stats = {"active_excluded": 0, "archived_kept": 0, "outside_cutoff": 0, "duplicate": 0}
        con.execute("BEGIN")
        for src in iter_csv_rows(fpath):
            nid = src["NoticeId"].strip()
            if nid in active_ids:
                stats["active_excluded"] += 1
                continue
            if nid in seen_archived:
                stats["duplicate"] += 1
                continue
            row = active_loader.normalize(src)
            if not within_retention(row, cutoff_3yr, cutoff_1yr, file_date):
                stats["outside_cutoff"] += 1
                continue
            seen_archived.add(nid)
            update_rank(row)
            row["is_latest"] = 1
            row["archived_on"] = compute_archived_on(row, file_date)
            row["source_file"] = fname
            row["row_hash"] = ""
            batch.append([row[c] for c in insert_cols])
            stats["archived_kept"] += 1
            if len(batch) >= 2000:
                con.executemany(insert_sql, batch)
                batch.clear()
        if batch:
            con.executemany(insert_sql, batch)
            batch.clear()
        con.commit()
        per_source_counts[fname] = stats
        print(f"  {fname}: {stats}", flush=True)

    # 3. Finalize is_latest and row_hash across all kept archived rows (comparing against active + archived latest_rank)
    print("Computing cross-corpus is_latest and row_hash...", flush=True)
    newest_ids = {rank[1] for rank in latest_rank.values()}
    cur = con.execute(f"SELECT rowid, {', '.join(active_loader.FIELDS)} FROM archived_opportunities")
    updates = []
    latest_count = 0
    by_type: dict[str, int] = {}
    while True:
        chunk = cur.fetchmany(5000)
        if not chunk:
            break
        for r in chunk:
            rowid = r[0]
            row_dict = dict(zip(active_loader.FIELDS, r[1:]))
            key = active_loader.version_key(row_dict)
            is_lat = 1 if (key is None or row_dict["notice_id"] in newest_ids) else 0
            row_dict["is_latest"] = is_lat
            rhash = row_hash_for(row_dict)
            updates.append((is_lat, rhash, rowid))
            if is_lat:
                latest_count += 1
                nt = row_dict["notice_type"] or "Unknown"
                by_type[nt] = by_type.get(nt, 0) + 1
    con.execute("BEGIN")
    con.executemany("UPDATE archived_opportunities SET is_latest = ?, row_hash = ? WHERE rowid = ?", updates)
    con.commit()
    updates.clear()

    total_archived = len(seen_archived)
    base_bytes = sqlite_path.stat().st_size
    print(f"Base table populated: {total_archived:,} rows, {base_bytes/1e6:,.1f} MB", flush=True)

    # 4. Build secondary B-tree indexes and measure size
    t_idx = time.time()
    post_stmts = post_bulk_index_and_fts_sql()
    for stmt in post_stmts[:3]:
        con.execute(stmt)
    con.commit()
    after_btree_bytes = sqlite_path.stat().st_size
    print(f"After 3 secondary B-tree indexes (+unique notice_id = 4 total): {after_btree_bytes/1e6:,.1f} MB ({time.time()-t_idx:.1f}s)", flush=True)

    # 5. Build FTS5 virtual table via one-pass 'rebuild' and measure exact FTS shadow row writes + size
    t_fts = time.time()
    con.execute(post_stmts[3])
    before_fts_changes = con.total_changes
    con.execute(post_stmts[4])
    con.commit()
    fts_shadow_writes = con.total_changes - before_fts_changes
    for trig in post_stmts[5:]:
        con.execute(trig)
    con.commit()
    after_fts_bytes = sqlite_path.stat().st_size
    print(f"After FTS5 'rebuild' + triggers: {after_fts_bytes/1e6:,.1f} MB (fts_shadow_writes={fts_shadow_writes:,}, {time.time()-t_fts:.1f}s)", flush=True)

    # 6. Populate history_status metadata
    min_max = con.execute("SELECT MIN(posted_date), MAX(posted_date), MIN(archived_on), MAX(archived_on) FROM archived_opportunities").fetchone()
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    backfill_files_meta = [
        {
            "file": fn,
            "sha256": manifest.get(fn, {}).get("sha256"),
            "last_modified": manifest.get(fn, {}).get("last_modified"),
            "kept_rows": per_source_counts[fn]["archived_kept"],
        }
        for fn in ["ContractOpportunitiesFullCSV.csv", *ARCHIVE_FILES]
    ]
    status_payload = {
        "file_date": file_date,
        "loaded_at": now_iso,
        "retention_window": "3 years rolling",
        "retention_cutoff_posted_date": cutoff_3yr,
        "archived_notices": total_archived,
        "latest_versions": latest_count,
        "earliest_posted_date": min_max[0],
        "latest_posted_date": min_max[1],
        "by_notice_type": dict(sorted(by_type.items(), key=lambda kv: -kv[1])),
        "changes_tracked_since": file_date,
        "logged_changes_count": 0,
        "backfill_sources": backfill_files_meta,
    }
    con.execute("BEGIN")
    for k, v in status_payload.items():
        con.execute("INSERT OR REPLACE INTO history_status (key, value) VALUES (?, ?)", (k, json.dumps(v)))
    con.commit()

    # Exact conservative D1 rowsWritten projection for remote upload:
    # Step A: Bulk INSERT base rows (1 table row + 1 unique notice_id index entry = 2 writes/row)
    # Step B: 3 CREATE INDEX statements (3 * total_archived index entries)
    # Step C: FTS5 'rebuild' (fts_shadow_writes shadow-table rows written)
    # Step D: DDL + history_status (~50 writes)
    fts_shadow_rows = sum(
        con.execute(f"SELECT COUNT(*) FROM archived_opportunities_fts_{suffix}").fetchone()[0]
        for suffix in ("data", "idx", "docsize", "config")
    )
    projected_d1_writes = {
        "base_insert_ plus_unique_idx": total_archived * 2,
        "three_secondary_btree_indexes": total_archived * 3,
        "fts5_rebuild_shadow_rows": max(fts_shadow_writes, fts_shadow_rows),
        "status_and_ddl": 100,
    }
    projected_total_writes = sum(projected_d1_writes.values())

    final_bytes = sqlite_path.stat().st_size
    con.close()

    report = {
        "reference_file_date": file_date,
        "cutoff_3yr_posted_date": cutoff_3yr,
        "cutoff_1yr_archive_date": cutoff_1yr,
        "active_notices_excluded": len(active_ids),
        "total_archived_rows": total_archived,
        "latest_version_archived_rows": latest_count,
        "earliest_posted_date": min_max[0],
        "latest_posted_date": min_max[1],
        "per_source_counts": per_source_counts,
        "by_notice_type": status_payload["by_notice_type"],
        "sqlite_sizes": {
            "base_table_bytes": base_bytes,
            "base_table_gb": round(base_bytes / 1e9, 3),
            "after_btree_indexes_bytes": after_btree_bytes,
            "after_btree_indexes_gb": round(after_btree_bytes / 1e9, 3),
            "final_with_fts5_bytes": final_bytes,
            "final_with_fts5_gb": round(final_bytes / 1e9, 3),
            "final_with_fts5_gib": round(final_bytes / (1024 ** 3), 3),
        },
        "d1_cost_projection": {
            "write_breakdown": projected_d1_writes,
            "projected_backfill_rows_written": projected_total_writes,
            "monthly_free_writes_included": 50_000_000,
            "estimated_one_time_write_cost_usd": 0.0 if projected_total_writes < 45_000_000 else round((projected_total_writes - 45_000_000) / 1e6, 2),
            "extra_storage_monthly_cost_usd": round((final_bytes / 1e9) * 0.75, 2),
        },
        "elapsed_seconds": round(time.time() - t_start, 1),
    }
    report_path = sqlite_path.with_name("rehearsal-report.json")
    report_path.write_text(json.dumps(report, indent=2) + "\n")
    print("\n=== REHEARSAL REPORT ===")
    print(json.dumps(report, indent=2))


def account_monthly_writes_30d() -> int:
    token = os.environ.get("CLOUDFLARE_API_TOKEN")
    if not token:
        raise SystemExit("CLOUDFLARE_API_TOKEN required for remote upload GraphQL safety check.")
    end = dt.date.today().isoformat()
    start = (dt.date.today() - dt.timedelta(days=30)).isoformat()
    q = """
    query($acct: String!, $start: Date!, $end: Date!) {
      viewer {
        accounts(filter: {accountTag: $acct}) {
          d1AnalyticsAdaptiveGroups(limit: 1000, filter: {date_geq: $start, date_leq: $end}) {
            sum { rowsWritten }
          }
        }
      }
    }"""
    req = urllib.request.Request(
        "https://api.cloudflare.com/client/v4/graphql",
        data=json.dumps({"query": q, "variables": {"acct": ACCOUNT_ID, "start": start, "end": end}}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        groups = json.loads(r.read())["data"]["viewer"]["accounts"][0]["d1AnalyticsAdaptiveGroups"]
    return sum(g["sum"]["rowsWritten"] for g in groups)


def wrangler_exec(statements: list[str], target: str = "remote"):
    with tempfile.NamedTemporaryFile("w", suffix=".sql", encoding="utf-8") as f:
        f.write("\n".join(statements))
        f.flush()
        cmd = ["npx", "--no-install", "wrangler", "d1", "execute", HISTORY_DB_NAME, f"--{target}", "--yes", "--file", f.name]
        subprocess.run(cmd, cwd=WORKER_DIR, check=True)


def upload_remote(sqlite_path: Path, state_dir: Path):
    if not sqlite_path.exists():
        raise SystemExit(f"Rehearsal SQLite file not found: {sqlite_path}")
    state_dir.mkdir(parents=True, exist_ok=True)
    progress_file = state_dir / "progress.json"
    progress = json.loads(progress_file.read_text()) if progress_file.exists() else {
        "last_rowid": 0, "schema_init": False, "btree_indexed": False, "fts_init": False,
        "last_fts_rowid": 0, "finalized": False,
    }

    writes_now = account_monthly_writes_30d()
    print(f"Pre-flight 30d account rowsWritten: {writes_now:,} (abort cap: {MONTHLY_WRITE_ABORT_CAP:,})", flush=True)
    if writes_now >= MONTHLY_WRITE_ABORT_CAP:
        raise SystemExit(f"Aborting: account writes {writes_now:,} >= safety cap {MONTHLY_WRITE_ABORT_CAP:,}")

    con = sqlite3.connect(sqlite_path)
    total, max_rowid = con.execute("SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM archived_opportunities").fetchone()

    if not progress["schema_init"]:
        wrangler_exec([
            base_tables_sql(),
            f"INSERT OR REPLACE INTO history_status (key, value) VALUES ('loading_started_at', '\"{active_loader.utc_now()}\"');",
        ])
        progress["schema_init"] = True
        progress_file.write_text(json.dumps(progress, indent=2))

    cols_with_rowid = ["rowid", *ARCHIVED_COLUMNS]
    cols_csv = ", ".join(cols_with_rowid)
    insert_prefix = f"INSERT OR IGNORE INTO archived_opportunities ({cols_csv}) VALUES\n"
    last_rowid = progress["last_rowid"]
    chunks_since_check = 0

    while True:
        rows = con.execute(
            f"SELECT {cols_csv} FROM archived_opportunities WHERE rowid > ? ORDER BY rowid LIMIT 25000",
            (last_rowid,),
        ).fetchall()
        if not rows:
            break
        file_stmts: list[str] = []
        file_bytes = 0
        tuple_buf: list[str] = []
        stmt_bytes = len(insert_prefix) + 2

        def flush_stmt():
            nonlocal file_bytes, stmt_bytes
            if not tuple_buf:
                return
            stmt = insert_prefix + ",\n".join(tuple_buf) + ";"
            tuple_buf.clear()
            stmt_bytes = len(insert_prefix) + 2
            if file_stmts and file_bytes + len(stmt) > SQL_CHUNK_BYTES:
                wrangler_exec(file_stmts)
                file_stmts.clear()
                file_bytes = 0
            file_stmts.append(stmt)
            file_bytes += len(stmt) + 1

        for r in rows:
            tup = "(" + ", ".join(str(r[0]) if idx == 0 else active_loader.quote(v) for idx, v in enumerate(r)) + ")"
            tup_bytes = len(tup.encode("utf-8")) + 2
            if tuple_buf and stmt_bytes + tup_bytes > MAX_STMT_BYTES:
                flush_stmt()
            tuple_buf.append(tup)
            stmt_bytes += tup_bytes
        flush_stmt()
        if file_stmts:
            wrangler_exec(file_stmts)

        last_rowid = rows[-1][0]
        progress["last_rowid"] = last_rowid
        progress_file.write_text(json.dumps(progress, indent=2))
        chunks_since_check += 1
        print(f"Uploaded base rows through rowid {last_rowid:,} / {total:,}", flush=True)
        if chunks_since_check >= 6:
            chunks_since_check = 0
            w = account_monthly_writes_30d()
            print(f"  GraphQL 30d rowsWritten check: {w:,}", flush=True)
            if w >= MONTHLY_WRITE_ABORT_CAP:
                raise SystemExit(f"Circuit breaker tripped at {w:,} rowsWritten!")

    post_stmts = post_bulk_index_and_fts_sql()

    if not progress["btree_indexed"]:
        print("Building 3 remote secondary B-tree indexes...", flush=True)
        for stmt in post_stmts[:3]:
            wrangler_exec([stmt])
        progress["btree_indexed"] = True
        progress_file.write_text(json.dumps(progress, indent=2))
        w = account_monthly_writes_30d()
        print(f"  After B-tree indexes GraphQL 30d rowsWritten: {w:,}", flush=True)
        if w >= MONTHLY_WRITE_ABORT_CAP:
            raise SystemExit(f"Circuit breaker tripped at {w:,} rowsWritten!")

    if not progress["fts_init"]:
        print("Creating remote FTS5 virtual table...", flush=True)
        wrangler_exec([post_stmts[3]])
        progress["fts_init"] = True
        progress_file.write_text(json.dumps(progress, indent=2))

    fts_cursor = progress["last_fts_rowid"]
    fts_batches_since_check = 0
    while fts_cursor < max_rowid:
        upper = min(fts_cursor + FTS_BATCH_ROWS, max_rowid)
        wrangler_exec([
            f"INSERT INTO archived_opportunities_fts(rowid, title, description) "
            f"SELECT rowid, title, description FROM archived_opportunities WHERE rowid > {fts_cursor} AND rowid <= {upper};"
        ])
        fts_cursor = upper
        progress["last_fts_rowid"] = fts_cursor
        progress_file.write_text(json.dumps(progress, indent=2))
        fts_batches_since_check += 1
        print(f"Populated FTS5 through rowid {fts_cursor:,} / {max_rowid:,}", flush=True)
        if fts_batches_since_check >= 6:
            fts_batches_since_check = 0
            w = account_monthly_writes_30d()
            print(f"  FTS5 GraphQL 30d rowsWritten check: {w:,}", flush=True)
            if w >= MONTHLY_WRITE_ABORT_CAP:
                raise SystemExit(f"Circuit breaker tripped at {w:,} rowsWritten!")

    if not progress["finalized"]:
        print("Merging FTS5 segments, installing triggers, and writing history_status...", flush=True)
        wrangler_exec(["INSERT INTO archived_opportunities_fts(archived_opportunities_fts, rank) VALUES('merge', 1000);"])
        wrangler_exec(["INSERT INTO archived_opportunities_fts(archived_opportunities_fts, rank) VALUES('merge', 1000);"])
        for trig in post_stmts[5:]:
            wrangler_exec([trig])
        status_rows = con.execute("SELECT key, value FROM history_status").fetchall()
        status_stmts = [
            f"INSERT OR REPLACE INTO history_status (key, value) VALUES ({active_loader.quote(k)}, {active_loader.quote(v)});"
            for k, v in status_rows
        ]
        status_stmts.append("DELETE FROM history_status WHERE key = 'loading_started_at';")
        wrangler_exec(status_stmts)
        progress["finalized"] = True
        progress_file.write_text(json.dumps(progress, indent=2))

    con.close()
    final_w = account_monthly_writes_30d()
    print(f"Remote backfill complete! Current 30d account rowsWritten: {final_w:,}", flush=True)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--rehearse", action="store_true", help="Build local rehearsal SQLite DB and cost report (no remote calls)")
    mode.add_argument("--upload-remote", action="store_true", help="Upload rehearsed SQLite DB to remote Cloudflare D1")
    p.add_argument("--csv-dir", type=Path, help="Directory with downloaded SAM CSVs (for --rehearse)")
    p.add_argument("--sqlite", type=Path, required=True, help="Path to rehearsal SQLite database")
    p.add_argument("--reference-date", help="Optional YYYY-MM-DD override for rehearsal")
    p.add_argument("--state-dir", type=Path, help="Directory for resumable remote upload state")
    args = p.parse_args(argv)
    if args.rehearse:
        if not args.csv_dir:
            raise SystemExit("--rehearse requires --csv-dir")
        rehearse(args.csv_dir, args.sqlite, args.reference_date)
    else:
        if not args.state_dir:
            raise SystemExit("--upload-remote requires --state-dir")
        upload_remote(args.sqlite, args.state_dir)


if __name__ == "__main__":
    main()
