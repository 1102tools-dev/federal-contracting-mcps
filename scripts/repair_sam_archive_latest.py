#!/usr/bin/env python3
"""One-time repair: recompute is_latest across live + history + older archive.

The older-archive backfill flagged is_latest from the older database's rows
only, so a solicitation with versions in both archive databases can have a
superseded row still flagged latest. This applies the loader's mark_latest
rule (step 5 of sync_history) to every solicitation number in the archives,
using live, history and older rows together, and flips archive rows only
(the loader owns live flags).

Dry run by default: prints counts. Pass --apply to write. Reads are paged by
rowid so each query is indexed.
"""

import argparse, json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import load_sam_opportunities as L  # noqa: E402

LITE = ("notice_id, solicitation_number, notice_type, sub_tier, award_number, awardee, posted_at, is_latest")
PAGE = 25000


def page_rows(db, table):
    last = 0
    while True:
        page = db.query(
            f"SELECT rowid, {LITE} FROM {table} WHERE rowid > {last} ORDER BY rowid LIMIT {PAGE}")
        for r in page:
            if r.get("solicitation_number"):
                yield r
        print(f"  {db.database}: through rowid {page[-1]['rowid'] if page else last}", file=sys.stderr, flush=True)
        if len(page) < PAGE:
            return
        last = page[-1]["rowid"]


def compute_flips(live_rows, shard_rows):
    """shard_rows: list (per archive shard) of lite rows. Returns per-shard {notice_id: new_is_latest}
    and the set of solicitation numbers that had a latest row in the last shard (older)."""
    by_sol = {}
    for r in live_rows:
        by_sol.setdefault(r["solicitation_number"].upper(), []).append((None, r))
    for idx, rows in enumerate(shard_rows):
        for r in rows:
            by_sol.setdefault(r["solicitation_number"].upper(), []).append((idx, r))
    flips = [dict() for _ in shard_rows]
    for sol, items in by_sol.items():
        if all(idx is None for idx, _ in items):
            continue
        combined = {}
        for _, r in items:
            rc = {f: r.get(f) for f in L.FIELDS}
            combined[rc["notice_id"]] = rc
        L.mark_latest(combined)
        for idx, r in items:
            if idx is None:
                continue
            new_lat = combined[r["notice_id"]]["is_latest"]
            if new_lat != r["is_latest"]:
                flips[idx][r["notice_id"]] = new_lat
    return flips


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--target", default="remote", choices=["remote", "local"])
    ap.add_argument("--cache", type=Path, help="JSON file to save/load the scanned rows")
    ap.add_argument("--rollups-only", action="store_true", help="skip the scan; rebuild the Explorer rollups")
    args = ap.parse_args()

    db = L.D1(args.target)
    shards = [db.history_db(), db.history_older_db()]
    if args.rollups_only:
        rebuild_rollups(db, shards)
        return
    if args.cache and args.cache.exists():
        data = json.loads(args.cache.read_text())
    else:
        data = {
            "live": list(page_rows(db, "opportunities")),
            "shards": [list(page_rows(s, "archived_opportunities")) for s in shards],
        }
        if args.cache:
            args.cache.write_text(json.dumps(data))
    flips = compute_flips(data["live"], data["shards"])
    report = {
        "rows_scanned": {"live": len(data["live"]), "history": len(data["shards"][0]), "older": len(data["shards"][1])},
        "flips": {
            name: {"to_0": sum(1 for v in f.values() if v == 0), "to_1": sum(1 for v in f.values() if v == 1)}
            for name, f in zip(("history", "older"), flips)
        },
    }
    print(json.dumps(report, indent=2))
    if not args.apply:
        return
    for shard, f in zip(shards, flips):
        if not f:
            continue
        full = shard.fetch_rows_by_ids("archived_opportunities", f.keys(), ", ".join(L.FIELDS))
        stmts = []
        for nid, new_lat in f.items():
            row = full.get(nid)
            if not row:
                continue
            row["is_latest"] = new_lat
            stmts.append(f"UPDATE archived_opportunities SET is_latest={new_lat}, row_hash={L.quote(L.row_hash(row))} "
                         f"WHERE notice_id={L.quote(nid)};")
        for chunk in L.chunks(stmts):
            shard.execute_file(chunk)
        print(f"{shard.database}: {len(stmts)} rows updated", flush=True)
    rebuild_rollups(db, shards)


def rebuild_rollups(db, shards):
    """Recount latest versions and rebuild the Explorer rollups the loader keeps,
    without waiting for the next SAM.gov file."""
    statuses = []
    for shard in shards:
        agg = shard.query("SELECT COUNT(*) AS n, COALESCE(SUM(is_latest), 0) AS lat FROM archived_opportunities")[0]
        update = {"archived_notices": agg["n"], "latest_versions": agg["lat"],
                  "explorer_overview_rollup": L.overview_rollup(shard, agg["lat"])}
        update.update(L.build_dropdown_rollups(shard))
        shard.execute_file(L.status_sql(update, table="history_status"))
        st = {r["key"]: json.loads(r["value"]) for r in shard.query("SELECT key, value FROM history_status")}
        statuses.append(st)
        print(f"{shard.database}: rollups rebuilt, {agg['lat']} latest of {agg['n']}", flush=True)
    mirror = L.build_active_archive_mirror(statuses[0], statuses[1], None)
    db.execute_file(L.status_sql(mirror, table="load_status"))
    print("load_status mirror rebuilt", flush=True)


if __name__ == "__main__":
    main()
