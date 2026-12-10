"""Prepare, rehearse locally, and bulk-load Years 4-6 (older 3-year shard) SAM.gov opportunities into D1.

Keeps sam-gov-opportunities-history-older strictly disjoint from sam-gov-opportunities-history:
  - HISTORY_DB (Years 1-3):       posted_date >= 2023-12-09 (or archive_date >= 2025-12-09)
  - HISTORY_DB_OLDER (Years 4-6): 2020-12-10 <= posted_date < 2023-12-09 AND NOT (archive_date >= 2025-12-09)

Also pre-computes history_status.explorer_overview_rollup so /api/explorer/overview stays fast.
"""
import argparse, datetime as dt, json, os, sqlite3, subprocess, sys, tempfile, time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import load_sam_opportunities as active_loader
import backfill_sam_history as base_bf

OLDER_DB_NAME = "sam-gov-opportunities-history-older"
OLDER_FILES = [
    "FY2024_archived_opportunities.csv",
    "FY2023_archived_opportunities.csv",
    "FY2022_archived_opportunities.csv",
    "FY2021_archived_opportunities.csv",
]
MIN_POSTED = "2020-12-10"
MAX_POSTED_EXCL = "2023-12-09"  # strictly less than HISTORY_DB's 3-year cutoff
RECENT_ARCHIVE_CUTOFF = "2025-12-09"  # notices with archive_date >= this live in HISTORY_DB


def in_older_window(row: dict, file_date: str) -> bool:
    pd = row.get("posted_date")
    if not pd or pd < MIN_POSTED or pd >= MAX_POSTED_EXCL:
        return False
    ad = row.get("archive_date")
    if ad and RECENT_ARCHIVE_CUTOFF <= ad <= file_date:
        return False
    return True


def rehearse(csv_dir: Path, sqlite_path: Path, reference_date: str = "2026-12-10"):
    t_start = time.time()
    manifest_path = csv_dir / "manifest.json"
    manifest = {m["file"]: m for m in json.loads(manifest_path.read_text())} if manifest_path.exists() else {}
    file_date = reference_date
    print(f"Rehearsing older shard: {MIN_POSTED} <= posted_date < {MAX_POSTED_EXCL} (ref={file_date})", flush=True)

    if sqlite_path.exists():
        sqlite_path.unlink()
    con = sqlite3.connect(sqlite_path)
    con.execute("PRAGMA page_size = 4096;")
    con.execute("PRAGMA journal_mode = OFF;")
    con.execute("PRAGMA synchronous = OFF;")
    con.executescript(base_bf.base_tables_sql())

    insert_cols = base_bf.ARCHIVED_COLUMNS
    insert_sql = (
        f"INSERT INTO archived_opportunities ({', '.join(insert_cols)}) "
        f"VALUES ({', '.join('?' for _ in insert_cols)})"
    )

    seen: set[str] = set()
    latest_rank: dict[tuple, tuple[str, str]] = {}
    per_source: dict[str, dict[str, int]] = {}
    batch = []

    for fname in OLDER_FILES:
        fpath = csv_dir / fname
        if not fpath.exists():
            raise SystemExit(f"Missing {fpath}")
        stats = {"kept": 0, "outside_window": 0, "duplicate": 0}
        con.execute("BEGIN")
        for src in base_bf.iter_csv_rows(fpath):
            nid = src["NoticeId"].strip()
            if nid in seen:
                stats["duplicate"] += 1
                continue
            row = active_loader.normalize(src)
            if not in_older_window(row, file_date):
                stats["outside_window"] += 1
                continue
            seen.add(nid)
            key = active_loader.version_key(row)
            if key is not None:
                rank = (row["posted_at"] or "", nid)
                if key not in latest_rank or rank > latest_rank[key]:
                    latest_rank[key] = rank
            row["is_latest"] = 1
            row["archived_on"] = base_bf.compute_archived_on(row, file_date)
            row["source_file"] = fname
            row["row_hash"] = ""
            batch.append([row[c] for c in insert_cols])
            stats["kept"] += 1
            if len(batch) >= 2000:
                con.executemany(insert_sql, batch)
                batch.clear()
        if batch:
            con.executemany(insert_sql, batch)
            batch.clear()
        con.commit()
        per_source[fname] = stats
        print(f"  {fname}: {stats}", flush=True)

    print("Finalizing is_latest and row_hash...", flush=True)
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
            updates.append((is_lat, base_bf.row_hash_for(row_dict), rowid))
            if is_lat:
                latest_count += 1
                nt = row_dict["notice_type"] or "Unknown"
                by_type[nt] = by_type.get(nt, 0) + 1
    con.execute("BEGIN")
    con.executemany("UPDATE archived_opportunities SET is_latest = ?, row_hash = ? WHERE rowid = ?", updates)
    con.commit()
    updates.clear()

    total_rows = len(seen)
    base_bytes = sqlite_path.stat().st_size
    print(f"Base table: {total_rows:,} rows ({latest_count:,} latest), {base_bytes/1e9:.3f} GB", flush=True)

    post_stmts = base_bf.post_bulk_index_and_fts_sql()
    for stmt in post_stmts[:3]:
        con.execute(stmt)
    con.commit()
    after_btree_bytes = sqlite_path.stat().st_size
    print(f"After B-tree indexes: {after_btree_bytes/1e9:.3f} GB", flush=True)

    con.execute(post_stmts[3])
    before_fts = con.total_changes
    con.execute(post_stmts[4])
    con.commit()
    fts_writes = con.total_changes - before_fts
    for trig in post_stmts[5:]:
        con.execute(trig)
    con.commit()
    final_bytes = sqlite_path.stat().st_size
    print(f"After FTS5 + triggers: {final_bytes/1e9:.3f} GB (fts_writes={fts_writes:,})", flush=True)

    # Pre-compute explorer_overview_rollup for instant 6-year dashboard landing
    def q_rows(sql):
        return [{"value": r[0], "count": r[1]} for r in con.execute(sql).fetchall()]

    rollup = {
        "total": latest_count,
        "timeline": q_rows("SELECT substr(posted_date, 1, 7) AS value, COUNT(*) AS count FROM archived_opportunities WHERE is_latest = 1 AND posted_date IS NOT NULL GROUP BY value ORDER BY value DESC LIMIT 40"),
        "agency": q_rows("SELECT department AS value, COUNT(*) AS count FROM archived_opportunities WHERE is_latest = 1 GROUP BY value ORDER BY count DESC LIMIT 15"),
        "notice_type": q_rows("SELECT notice_type AS value, COUNT(*) AS count FROM archived_opportunities WHERE is_latest = 1 GROUP BY value ORDER BY count DESC LIMIT 20"),
        "set_aside": q_rows("SELECT set_aside_code AS value, COUNT(*) AS count FROM archived_opportunities WHERE is_latest = 1 GROUP BY value ORDER BY count DESC LIMIT 15"),
        "naics": q_rows("SELECT naics_code AS value, COUNT(*) AS count FROM archived_opportunities WHERE is_latest = 1 AND naics_code IS NOT NULL AND naics_code != '' GROUP BY value ORDER BY count DESC LIMIT 15"),
    }

    min_max = con.execute("SELECT MIN(posted_date), MAX(posted_date) FROM archived_opportunities").fetchone()
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    status_payload = {
        "file_date": file_date,
        "loaded_at": now_iso,
        "retention_window": "Years 4-6 archive shard",
        "retention_cutoff_posted_date": MIN_POSTED,
        "archived_notices": total_rows,
        "latest_versions": latest_count,
        "earliest_posted_date": min_max[0],
        "latest_posted_date": min_max[1],
        "by_notice_type": dict(sorted(by_type.items(), key=lambda kv: -kv[1])),
        "explorer_overview_rollup": rollup,
    }
    con.execute("BEGIN")
    for k, v in status_payload.items():
        con.execute("INSERT OR REPLACE INTO history_status (key, value) VALUES (?, ?)", (k, json.dumps(v, separators=(",", ":"))))
    con.commit()
    con.close()

    report = {
        "window": f"{MIN_POSTED} <= posted_date < {MAX_POSTED_EXCL}",
        "total_rows": total_rows,
        "latest_rows": latest_count,
        "earliest_posted_date": min_max[0],
        "latest_posted_date": min_max[1],
        "per_source": per_source,
        "final_gb": round(final_bytes / 1e9, 3),
        "final_gib": round(final_bytes / (1024 ** 3), 3),
        "monthly_storage_usd": round((final_bytes / 1e9) * 0.75, 2),
        "elapsed_seconds": round(time.time() - t_start, 1),
    }
    sqlite_path.with_name("rehearsal-report.json").write_text(json.dumps(report, indent=2) + "\n")
    print("\n=== OLDER SHARD REHEARSAL REPORT ===")
    print(json.dumps(report, indent=2), flush=True)


def upload_remote(sqlite_path: Path, state_dir: Path):
    base_bf.HISTORY_DB_NAME = OLDER_DB_NAME
    base_bf.upload_remote(sqlite_path, state_dir)


def main():
    p = argparse.ArgumentParser()
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--rehearse", action="store_true")
    mode.add_argument("--upload-remote", action="store_true")
    p.add_argument("--csv-dir", type=Path)
    p.add_argument("--sqlite", type=Path, required=True)
    p.add_argument("--state-dir", type=Path)
    args = p.parse_args()
    if args.rehearse:
        rehearse(args.csv_dir, args.sqlite)
    else:
        upload_remote(args.sqlite, args.state_dir)


if __name__ == "__main__":
    main()
