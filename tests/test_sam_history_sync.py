"""Offline tests for scripts/sync_sam_history_local.py and deploy/origin/sam-history/server.py."""
from __future__ import annotations

import csv
import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import load_sam_opportunities as L  # noqa: E402
import sync_sam_history_local as S  # noqa: E402


def make_csv(rows: list[dict[str, str]]) -> bytes:
    buf = io.StringIO()
    cols = list(L.COLUMNS.keys())
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    for r in rows:
        full = {c: "" for c in cols}
        full["Active"] = "Yes"
        full.update(r)
        w.writerow(full)
    return buf.getvalue().encode("latin-1")


def base_row(nid: str, title: str, sol: str, posted: str, **extra: str) -> dict[str, str]:
    r = {
        "NoticeId": nid,
        "Title": title,
        "Sol#": sol,
        "Department/Ind.Agency": "DEPT OF DEFENSE",
        "Sub-Tier": "DEPT OF THE NAVY",
        "Office": "NAVSEA",
        "PostedDate": f"{posted} 12:00:00",
        "Type": "Solicitation",
        "BaseType": "Solicitation",
        "ArchiveDate": "2027-01-15",
        "SetASideCode": "SBA",
        "SetASide": "Total Small Business Set-Aside",
        "NaicsCode": "541512",
        "ClassificationCode": "D302",
        "State": "VA",
        "Description": f"Description for {title}",
        "Active": "Yes",
    }
    r.update(extra)
    return r


def write_empty_fy_files(csv_dir: Path, overrides: dict[str, list[dict[str, str]]] | None = None) -> None:
    overrides = overrides or {}
    for fname in S.FY_ARCHIVE_FILES:
        (csv_dir / fname).write_bytes(make_csv(overrides.get(fname, [])))


def test_bootstrap_and_incremental_sync_preserves_silent_edits_retention_and_disjointness(tmp_path: Path):
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"

    # Day 1 CSV: 2 active notices (a1, a2) + 1 past-archive notice (p1)
    day1_rows = [
        base_row("a" * 32, "Cloud Migration Alpha", "SOL-100", "2026-12-10", ResponseDeadLine="2027-01-10T17:00:00-05:00"),
        base_row("b" * 32, "Network Support Beta", "SOL-200", "2026-12-11"),
        base_row("c" * 32, "Expired Daily Notice", "SOL-300", "2026-11-01", ArchiveDate="2026-12-01"),
    ]
    (csv_dir / "ContractOpportunitiesFullCSV.csv").write_bytes(make_csv(day1_rows))
    (csv_dir / "manifest.json").write_text(json.dumps([
        {"file": "ContractOpportunitiesFullCSV.csv", "last_modified": "Mon, 14 Dec 2026 04:30:00 GMT"}
    ]))

    # FY archive files:
    # - old_recent_arch: posted 2020-02-04 (>6yr ago!) but archived 2026-06-01 (within 1yr) -> MUST BE KEPT!
    # - old_expired: posted 2019-05-01 and archived 2019-06-01 -> MUST BE EXCLUDED!
    # - earlier_v1: earlier version of SOL-100 (archived) -> is_latest MUST be 0 because active a1 is newer!
    # - year5_keep: posted 2021-03-15 -> MUST BE KEPT in unified 6-year DB!
    write_empty_fy_files(csv_dir, {
        "FY2026_archived_opportunities.csv": [
            base_row("d" * 32, "Long Running 2020 Notice", "SOL-OLD-KEEP", "2020-02-04", ArchiveDate="2026-06-01", Active="No"),
            base_row("e" * 32, "Earlier SOL-100 Version", "SOL-100", "2026-11-15", ArchiveDate="2026-12-01", Active="No"),
        ],
        "FY2021_archived_opportunities.csv": [
            base_row("f" * 32, "Year 5 Archive Notice", "SOL-Y5", "2021-03-15", ArchiveDate="2021-04-15", Active="No"),
            base_row("0" * 32, "Too Old 2019 Notice", "SOL-2019", "2019-05-01", ArchiveDate="2019-06-01", Active="No"),
        ],
    })

    rep = S.bootstrap(csv_dir, db_path, snap_path)
    assert rep["file_date"] == "2026-12-14"
    assert rep["archived_notices"] == 4  # c, d, e, f (0 excluded; a, b active)
    assert rep["latest_versions"] == 3   # c, d, f (e has is_latest=0 because active a is newer)
    assert rep["earliest_posted_date"] == "2020-02-04"

    con = sqlite3.connect(db_path)
    hist_st = {k: json.loads(v) for k, v in con.execute("SELECT key, value FROM history_status").fetchall()}
    assert hist_st["retention_window"] == "6 years rolling"
    assert hist_st["retention_cutoff_posted_date"] == "2020-12-14"
    assert hist_st["explorer_overview_rollup"]["total"] == 3
    assert con.execute("SELECT is_latest FROM archived_opportunities WHERE notice_id = ?", ("e" * 32,)).fetchone()[0] == 0
    # Verify mirror payload matches Worker expectations for single unified 6-year DB
    top50 = S.compute_top50(S.LocalSqlite(con))
    mirror = L.build_active_archive_mirror(hist_st, None, top50)
    assert mirror["archive_history_meta"]["retention_window"] == "6 years rolling"
    assert mirror["archive_history_meta"]["archived_notices"] == 4
    assert mirror["archive_history_meta"]["archived_latest_versions"] == 3
    assert len(mirror["archive_history_meta"]["shard_bounds"]) == 1
    assert mirror["archive_loaded_stamp"][0] is not None
    assert mirror["archive_loaded_stamp"][1] is None
    assert len(mirror["archive_latest_50_rows"]) == 3
    con.close()

    # Day 2 CSV:
    # - a1 edited in-place (ResponseDeadLine slipped + Description updated) -> Silent Edit logged!
    # - b1 removed from active CSV -> archived into archived_opportunities!
    # - c1 re-activated (appears Active=Yes with future ArchiveDate) -> deleted from archived_opportunities (disjointness)!
    day2_csv = tmp_path / "day2.csv"
    day2_rows = [
        base_row(
            "a" * 32, "Cloud Migration Alpha", "SOL-100", "2026-12-10",
            ResponseDeadLine="2027-01-25T17:00:00-05:00",
            Description="Updated description for Cloud Migration Alpha\nAdded zero trust scope.",
        ),
        base_row("c" * 32, "Expired Daily Notice", "SOL-300", "2026-11-01", ArchiveDate="2027-02-01"),
    ]
    day2_csv.write_bytes(make_csv(day2_rows))

    sync_res = S.sync_once(
        db_path, snap_path,
        csv_path=day2_csv, file_date_override="2026-12-15",
        mirror_d1=False, allow_small=True,
    )
    assert sync_res["changes_logged"] == 1
    assert sync_res["disjoint_deleted"] == 1  # c1 removed from archive when re-activated
    assert sync_res["archived_upserted"] == 1  # b1 moved to archive

    con = sqlite3.connect(db_path)
    ids = {r[0] for r in con.execute("SELECT notice_id FROM archived_opportunities").fetchall()}
    assert ids == {"b" * 32, "d" * 32, "e" * 32, "f" * 32}
    # Verify Silent Edit row + FTS5 trigger
    chg = con.execute("SELECT notice_id, changed_fields, old_values, new_values, description_diff FROM opportunity_changes").fetchall()
    assert len(chg) == 1
    assert chg[0][0] == "a" * 32
    changed_fields = json.loads(chg[0][1])
    assert "response_deadline" in changed_fields
    assert "description" in changed_fields
    assert "Added zero trust scope." in chg[0][4]
    fts_hits = con.execute("SELECT rowid FROM opportunity_changes_fts WHERE opportunity_changes_fts MATCH '\"zero trust\"'").fetchall()
    assert len(fts_hits) == 1
    con.close()

    # Running sync again with the exact same Day 2 CSV must be a clean no-op
    noop = S.sync_once(
        db_path, snap_path,
        csv_path=day2_csv, file_date_override="2026-12-15",
        mirror_d1=False, allow_small=True,
    )
    assert noop["skipped"] == "source unchanged"


def test_sam_history_server_authorizer_blocks_writes_and_allows_real_queries(tmp_path: Path, monkeypatch):
    # Create a tiny valid sam-history.sqlite and test deploy/origin/sam-history/server.py directly
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"
    (csv_dir / "ContractOpportunitiesFullCSV.csv").write_bytes(make_csv([
        base_row("a" * 32, "Active Notice", "SOL-1", "2026-12-10"),
    ]))
    write_empty_fy_files(csv_dir, {
        "FY2026_archived_opportunities.csv": [
            base_row("b" * 32, "Zero Trust Cloud Archive", "SOL-2", "2026-01-15", ArchiveDate="2026-03-01", Active="No"),
        ],
    })
    S.bootstrap(csv_dir, db_path, snap_path)

    sys.path.insert(0, str(ROOT / "deploy/origin/sam-history"))
    import server as srv  # noqa: E402

    monkeypatch.setattr(srv, "DB_PATH", str(db_path))
    if hasattr(srv._TLS, "conn"):
        srv._TLS.conn.close()
        delattr(srv._TLS, "conn")

    try:
        # 1. Health succeeds
        h = srv._health_sync()
        assert h["status"] == "ok"
        assert h["archived_notices"] == 1

        # 2. Real FTS5 + bm25 + CTE + INDEXED BY + batch read snapshot all succeed
        out = srv._run_statements_sync([
            ("SELECT value FROM history_status WHERE key = 'loaded_at'", []),
            (
                "WITH cand AS MATERIALIZED ("
                "  SELECT o.rowid AS _rid FROM archived_opportunities_fts "
                "  JOIN archived_opportunities o INDEXED BY arch_rid_facets ON o.rowid = archived_opportunities_fts.rowid "
                "  WHERE archived_opportunities_fts MATCH ? AND o.is_latest = 1"
                ") SELECT o.notice_id, o.title FROM archived_opportunities o JOIN cand ON o.rowid = cand._rid",
                ['"zero trust"'],
            ),
        ], is_batch=True)
        assert len(out) == 2
        assert len(out[1]["results"]) == 1
        assert out[1]["results"][0]["notice_id"] == "b" * 32

        # 3. Security red-team: writes, DDL, PRAGMA, ATTACH, sqlite_master, recursive CTE, multi-statement, client tx
        blocked_queries = [
            "DELETE FROM archived_opportunities",
            "UPDATE archived_opportunities SET title = 'x'",
            "INSERT INTO history_status(key, value) VALUES('a', 'b')",
            "DROP TABLE archived_opportunities",
            "PRAGMA journal_mode = DELETE",
            "ATTACH DATABASE ':memory:' AS m",
            "SELECT name FROM sqlite_master",
            "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM c LIMIT 10) SELECT * FROM c",
            "BEGIN IMMEDIATE",
            "SELECT 1; SELECT 2",
        ]
        for bad_sql in blocked_queries:
            with pytest.raises(srv.ClientQueryError, match=r".+"):
                srv._run_statements_sync([(bad_sql, [])], is_batch=False)

        # 4. Inode swap detection: replacing DB file via atomic rename transparently reopens new DB
        write_empty_fy_files(csv_dir, {
            "FY2026_archived_opportunities.csv": [
                base_row("b" * 32, "Zero Trust Cloud Archive", "SOL-2", "2026-01-15", ArchiveDate="2026-03-01", Active="No"),
                base_row("c" * 32, "Second Archive After Swap", "SOL-3", "2026-02-01", ArchiveDate="2026-03-01", Active="No"),
            ],
        })
        S.bootstrap(csv_dir, db_path, snap_path, force=True)
        h2 = srv._health_sync()
        assert h2["archived_notices"] == 2
    finally:
        if hasattr(srv._TLS, "conn"):
            srv._TLS.conn.close()
            delattr(srv._TLS, "conn")
        if hasattr(srv._TLS, "inode"):
            delattr(srv._TLS, "inode")


def test_mirror_writes_loaded_stamp_last_and_retries_on_partial_failure(tmp_path: Path, monkeypatch):
    written_keys: list[str] = []

    def fake_d1(_db_id: str, sql: str, params=None, **_kw):
        if "INSERT INTO load_status" in sql and params:
            written_keys.append(params[0])
        return []

    monkeypatch.setattr(S, "d1_rest_query", fake_d1)
    S.mirror_archive_status_to_d1({
        "archive_loaded_stamp": ['"2026-12-15T00:00:00Z"', None],
        "archive_history_meta": {"archived_notices": 1},
        "archive_latest_50_rows": [],
    })
    assert written_keys[-1] == "archive_loaded_stamp"

    # Simulate partial mirror catch-up on unchanged CSV
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"
    daily = csv_dir / "ContractOpportunitiesFullCSV.csv"
    daily.write_bytes(make_csv([base_row("a" * 32, "Active Notice", "SOL-1", "2026-12-10")]))
    write_empty_fy_files(csv_dir)
    S.bootstrap(csv_dir, db_path, snap_path, mirror_d1=False)
    written_keys.clear()
    res = S.sync_once(db_path, snap_path, csv_path=daily, file_date_override="2026-12-15", mirror_d1=True, allow_small=True)
    assert res["skipped"] == "source unchanged"
    assert res["mirrored_d1_catchup"] is True
    assert written_keys[-1] == "archive_loaded_stamp"
    # Second run with same CSV skips mirror too since d1_mirrored_sha256 now matches
    written_keys.clear()
    res2 = S.sync_once(db_path, snap_path, csv_path=daily, file_date_override="2026-12-15", mirror_d1=True, allow_small=True)
    assert res2["mirrored_d1_catchup"] is False
    assert written_keys == []
