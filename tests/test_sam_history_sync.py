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


def test_sync_recovers_hot_rollback_journal_before_ro_open(tmp_path: Path):
    import shutil

    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"
    daily = csv_dir / "ContractOpportunitiesFullCSV.csv"
    daily.write_bytes(make_csv([base_row("a" * 32, "Active Notice", "SOL-1", "2026-12-10")]))
    write_empty_fy_files(csv_dir)
    S.bootstrap(csv_dir, db_path, snap_path)

    # Create a genuine hot rollback journal by forcing a cache spill in DELETE mode
    # so SQLite writes original pages to -journal and dirty pages to the DB before commit,
    # then snapshotting both files (simulating power loss mid-commit).
    hot_db = tmp_path / "hot-sam-history.sqlite"
    hot_journal = Path(f"{hot_db}-journal")
    writer = sqlite3.connect(db_path, isolation_level=None)
    try:
        writer.execute("PRAGMA journal_mode = DELETE;")
        writer.execute("PRAGMA cache_size = 1;")
        writer.execute("BEGIN EXCLUSIVE")
        for i in range(25):
            writer.execute(
                "INSERT INTO history_status (key, value) VALUES (?, ?)",
                (f"uncommitted_marker_{i}", json.dumps("x" * 2048)),
            )
        src_journal = Path(f"{db_path}-journal")
        assert src_journal.exists() and src_journal.stat().st_size > 0
        shutil.copyfile(db_path, hot_db)
        shutil.copyfile(src_journal, hot_journal)
        writer.execute("ROLLBACK")
    finally:
        writer.close()

    # Confirm ?mode=ro fails against the hot rollback journal before recovery.
    ro = sqlite3.connect(f"file:{hot_db}?mode=ro", uri=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("SELECT key, value FROM history_status").fetchall()
    finally:
        ro.close()

    # sync_once must recover the hot journal RW before opening ?mode=ro.
    res = S.sync_once(hot_db, snap_path, csv_path=daily, file_date_override="2026-12-15", mirror_d1=False, allow_small=True)
    assert res["skipped"] == "source unchanged"
    assert not hot_journal.exists()

    # Subsequent ?mode=ro reads succeed and the uncommitted writes were rolled back.
    ro2 = sqlite3.connect(f"file:{hot_db}?mode=ro", uri=True)
    try:
        keys = {r[0] for r in ro2.execute("SELECT key FROM history_status").fetchall()}
        assert "uncommitted_marker_0" not in keys
        assert "loaded_at" in keys
    finally:
        ro2.close()

    # Verify boot-time recovery unit orders before docker.service.
    unit = (ROOT / "deploy/origin/sam-history-recovery.service").read_text()
    assert "After=local-fs.target" in unit
    assert "Before=docker.service" in unit
    assert "ConditionPathExists=/var/lib/sam-history/db/sam-history.sqlite-journal" in unit
    assert "User=origin" in unit and "Group=origin" in unit


def test_sync_does_not_skip_when_active_snapshot_is_stale(tmp_path: Path, monkeypatch):
    import hashlib
    import shutil

    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"
    day1_csv = csv_dir / "ContractOpportunitiesFullCSV.csv"
    day1_csv.write_bytes(make_csv([
        base_row("a" * 32, "Alpha Notice", "SOL-10", "2026-12-10", ResponseDeadLine="2027-01-10T17:00:00-05:00"),
        base_row("b" * 32, "Beta Notice", "SOL-20", "2026-12-11"),
    ]))
    write_empty_fy_files(csv_dir)
    S.bootstrap(csv_dir, db_path, snap_path)
    day1_snap_backup = tmp_path / "day1-snapshot.sqlite"
    shutil.copyfile(snap_path, day1_snap_backup)

    day2_bytes = make_csv([
        base_row("a" * 32, "Alpha Notice", "SOL-10", "2026-12-10", ResponseDeadLine="2027-01-20T17:00:00-05:00"),
    ])
    day2_sha = hashlib.sha256(day2_bytes).hexdigest()
    day2_csv = tmp_path / "day2.csv"
    day2_csv.write_bytes(day2_bytes)
    day2_lm = "Tue, 15 Dec 2026 04:30:00 GMT"

    # Run Day 2 sync via HEAD/download path so source_last_modified is recorded.
    monkeypatch.setattr(S, "head_last_modified", lambda: day2_lm)
    monkeypatch.setattr(S, "download_with_meta", lambda: (day2_bytes, "2026-12-15", day2_lm))
    res1 = S.sync_once(db_path, snap_path, mirror_d1=False, allow_small=True)
    assert res1["changes_logged"] == 1
    assert res1["archived_upserted"] == 1
    assert S.read_snapshot_meta(snap_path)["source_sha256"] == day2_sha

    # Simulate crash between Phase C commit and write_snapshot_rows by reverting active-snapshot.sqlite to Day 1.
    shutil.copyfile(day1_snap_backup, snap_path)
    assert S.read_snapshot_meta(snap_path)["source_sha256"] != day2_sha

    # 1. HEAD Last-Modified matches, but stale snapshot must prevent early skip and repair active-snapshot.sqlite.
    res_head = S.sync_once(db_path, snap_path, mirror_d1=False, allow_small=True)
    assert "skipped" not in res_head
    assert S.read_snapshot_meta(snap_path)["source_sha256"] == day2_sha

    # 2. Local --csv path with matching SHA must also not skip when snapshot is stale.
    shutil.copyfile(day1_snap_backup, snap_path)
    res_csv = S.sync_once(db_path, snap_path, csv_path=day2_csv, file_date_override="2026-12-15", mirror_d1=False, allow_small=True)
    assert "skipped" not in res_csv
    assert S.read_snapshot_meta(snap_path)["source_sha256"] == day2_sha

    # Verify idempotency: no duplicate opportunity_changes rows created across re-runs.
    con = sqlite3.connect(db_path)
    try:
        assert con.execute("SELECT COUNT(*) FROM opportunity_changes").fetchone()[0] == 1
    finally:
        con.close()

    # Now that snapshot matches history_status, the next run skips cleanly.
    res_skip = S.sync_once(db_path, snap_path, csv_path=day2_csv, file_date_override="2026-12-15", mirror_d1=False, allow_small=True)
    assert res_skip["skipped"] == "source unchanged"


def test_arch_deadline_posted_index_and_authorizer_compat(tmp_path: Path, monkeypatch):
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"
    daily = csv_dir / "ContractOpportunitiesFullCSV.csv"
    daily.write_bytes(make_csv([
        base_row("a" * 32, "Active Notice", "SOL-1", "2026-12-10"),
    ]))
    write_empty_fy_files(csv_dir, {
        "FY2025_archived_opportunities.csv": [
            base_row(
                "b" * 32, "Deadline Match 2024", "SOL-2", "2024-06-01",
                ResponseDeadLine="2024-07-15T17:00:00-04:00", ArchiveDate="2024-08-01", Active="No",
            ),
            base_row(
                "c" * 32, "Deadline Out Of Range 2025", "SOL-3", "2025-02-01",
                ResponseDeadLine="2025-03-10T17:00:00-05:00", ArchiveDate="2025-04-01", Active="No",
            ),
        ],
    })
    S.bootstrap(csv_dir, db_path, snap_path)

    # 1. Index exists after bootstrap; dropping it and running sync_once recreates it idempotently.
    con = sqlite3.connect(db_path)
    try:
        idx = con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'arch_deadline_posted'"
        ).fetchone()
        assert idx is not None
        con.execute("DROP INDEX arch_deadline_posted")
        con.commit()
    finally:
        con.close()

    S.sync_once(db_path, snap_path, csv_path=daily, file_date_override="2026-12-15", mirror_d1=False, allow_small=True)
    con = sqlite3.connect(db_path)
    try:
        idx2 = con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'arch_deadline_posted'"
        ).fetchone()
        assert idx2 is not None
    finally:
        con.close()

    # 2. Expression index works cleanly through server.py's set_authorizer() + PRAGMA trusted_schema = OFF.
    sys.path.insert(0, str(ROOT / "deploy/origin/sam-history"))
    import server as srv  # noqa: E402

    assert srv.QUERY_TIMEOUT_SECONDS == 10.0
    gw = (ROOT / "deploy/origin/gateway.conf.template").read_text(encoding="utf-8")
    assert "server_name sam-history-origin.1102tools.com;" in gw
    assert "proxy_read_timeout 20s;" in gw.split("server_name sam-history-origin.1102tools.com;", 1)[1]

    monkeypatch.setattr(srv, "DB_PATH", str(db_path))
    if hasattr(srv._TLS, "conn"):
        srv._TLS.conn.close()
        delattr(srv._TLS, "conn")
    try:
        out = srv._run_statements_sync([
            (
                "SELECT notice_id, response_deadline FROM archived_opportunities "
                "INDEXED BY arch_deadline_posted "
                "WHERE is_latest = 1 AND substr(response_deadline, 1, 10) >= ? "
                "AND substr(response_deadline, 1, 10) <= ? "
                "ORDER BY posted_date DESC, posted_at DESC, notice_id ASC",
                ["2024-01-01", "2024-12-31"],
            ),
        ], is_batch=False)
        assert len(out) == 1
        assert [r["notice_id"] for r in out[0]["results"]] == ["b" * 32]
    finally:
        if hasattr(srv._TLS, "conn"):
            srv._TLS.conn.close()
            delattr(srv._TLS, "conn")
        if hasattr(srv._TLS, "inode"):
            delattr(srv._TLS, "inode")


def test_build_agency_rollups_matches_agency_predicate_and_stays_under_80kb(tmp_path: Path):
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"
    long_dept = "HEALTH AND HUMAN SERVICES, DEPARTMENT OF SPECIAL PROGRAMS DIVISION"
    assert len(f"%{long_dept}%".encode("utf-8")) > 50  # exercises instr(lower(...)) branch

    (csv_dir / "ContractOpportunitiesFullCSV.csv").write_bytes(make_csv([
        base_row("a" * 32, "Active Notice", "SOL-ACT", "2026-12-10"),
    ]))
    write_empty_fy_files(csv_dir, {
        "FY2026_archived_opportunities.csv": [
            base_row(
                "1" * 32, "DoD Direct 1", "SOL-D1", "2026-03-10",
                **{"Department/Ind.Agency": "DEPT OF DEFENSE", "NaicsCode": "541512", "Active": "No", "ArchiveDate": "2026-04-01"},
            ),
            base_row(
                "2" * 32, "DoD Direct 2", "SOL-D2", "2026-04-12",
                **{"Department/Ind.Agency": "DEPT OF DEFENSE", "NaicsCode": "541511", "Type": "Award Notice", "Active": "No", "ArchiveDate": "2026-05-01"},
            ),
            # Earlier version of SOL-D1 (is_latest=0) must NOT be counted
            base_row(
                "3" * 32, "DoD Earlier Version", "SOL-D1", "2026-02-01",
                **{"Department/Ind.Agency": "DEPT OF DEFENSE", "Active": "No", "ArchiveDate": "2026-04-01"},
            ),
            # Cross-column text: office contains "DEPT OF DEFENSE" under GSA. The Worker's live agencyPredicate
            # answers canonical departments with exact `department = ?`, so the mirrored rollup MUST exclude it.
            base_row(
                "4" * 32, "GSA For DoD", "SOL-G1", "2026-05-01",
                **{
                    "Department/Ind.Agency": "GENERAL SERVICES ADMINISTRATION",
                    "Sub-Tier": "FAS",
                    "Office": "DEPT OF DEFENSE LIAISON OFFICE",
                    "NaicsCode": "541512",
                    "Active": "No",
                    "ArchiveDate": "2026-06-01",
                },
            ),
            # Long department name (>50 bytes) exercising instr(lower(...), ?) > 0 branch
            base_row(
                "5" * 32, "Long Dept Notice", "SOL-L1", "2026-05-15",
                **{"Department/Ind.Agency": long_dept, "NaicsCode": "621111", "Active": "No", "ArchiveDate": "2026-06-15"},
            ),
        ],
    })
    S.bootstrap(csv_dir, db_path, snap_path)

    con = sqlite3.connect(db_path)
    try:
        hist_st = {k: json.loads(v) for k, v in con.execute("SELECT key, value FROM history_status").fetchall()}
        rollups = hist_st["explorer_agency_rollups"]
        assert "DEPT OF DEFENSE" in rollups
        assert long_dept.upper() in rollups
        assert "GENERAL SERVICES ADMINISTRATION" in rollups

        # Exact Worker agencyPredicate parity: canonical DoD uses `department = ?` -> rows 1, 2 only
        # (row 3 is is_latest=0; row 4 is GSA with "DEPT OF DEFENSE" only in its office name).
        dod = rollups["DEPT OF DEFENSE"]
        assert dod["total"] == 2
        assert {r["value"]: r["count"] for r in dod["agency"]} == {
            "DEPT OF DEFENSE": 2,
        }
        assert {r["value"]: r["count"] for r in dod["naics"]} == {"541512": 1, "541511": 1}
        assert {r["value"]: r["count"] for r in dod["notice_type"]} == {"Solicitation": 1, "Award Notice": 1}
        assert rollups["GENERAL SERVICES ADMINISTRATION"]["total"] == 1

        # Long department name (>50 UTF-8 bytes) matched cleanly via instr(lower(...))
        assert rollups[long_dept.upper()]["total"] == 1

        # Payload stored in history_status and mirrored to D1 stays strictly <80 KB
        raw_bytes = json.dumps(rollups, separators=(",", ":")).encode("utf-8")
        assert len(raw_bytes) < 80_000
        top50 = S.compute_top50(S.LocalSqlite(con))
        mirror = S.build_mirror_payload(hist_st, top50)
        assert mirror["archive_explorer_agency_rollups"] == rollups

        # Direct call build_agency_rollups(con) without overview_rollup produces identical output
        assert S.build_agency_rollups(con) == rollups

        # Trimming guard: tight max_bytes drops lowest-volume agencies rather than exceeding limit
        trimmed = S.build_agency_rollups(con, max_bytes=len(raw_bytes) - 10)
        assert len(trimmed) < len(rollups)
        assert "DEPT OF DEFENSE" in trimmed
        assert len(json.dumps(trimmed, separators=(",", ":")).encode("utf-8")) < len(raw_bytes) - 10
    finally:
        con.close()


def test_ensure_archive_indexes_upgrades_old_definitions_and_passes_authorizer(tmp_path: Path, monkeypatch):
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"
    daily = csv_dir / "ContractOpportunitiesFullCSV.csv"
    daily.write_bytes(make_csv([
        base_row("a" * 32, "Active Notice", "SOL-ACT", "2026-12-10"),
    ]))
    write_empty_fy_files(csv_dir, {
        "FY2025_archived_opportunities.csv": [
            base_row(
                "b" * 32, "Cloud Migration Archived 2024", "SOL-CLD", "2024-06-01",
                ResponseDeadLine="2024-07-15T17:00:00-04:00", ArchiveDate="2024-08-01", Active="No",
            ),
        ],
    })
    S.bootstrap(csv_dir, db_path, snap_path)

    # Simulate legacy origin-host DB with older non-covering definitions of both indexes
    con = sqlite3.connect(db_path, isolation_level=None)
    try:
        con.execute("DROP INDEX IF EXISTS arch_deadline_posted")
        con.execute(
            "CREATE INDEX arch_deadline_posted ON archived_opportunities("
            "is_latest, substr(response_deadline, 1, 10), posted_date DESC, posted_at DESC, notice_id ASC)"
        )
        con.execute("DROP INDEX IF EXISTS arch_rid_facets")
        con.execute(
            "CREATE INDEX arch_rid_facets ON archived_opportunities("
            "rowid, is_latest, posted_date, posted_at, notice_id, notice_type, "
            "set_aside_code, naics_code, psc_code, office_state, pop_state, department, sub_tier, office)"
        )
        assert len(S.archive_indexes_need_upgrade(con)) == 2
        assert S.ensure_archive_indexes(con) is True
        # Second call must be a clean no-op
        assert S.archive_indexes_need_upgrade(con) == []
        assert S.ensure_archive_indexes(con) is False

        idx_sql = dict(
            con.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' "
                "AND name IN ('arch_deadline_posted', 'arch_rid_facets')"
            ).fetchall()
        )
        assert "notice_type" in idx_sql["arch_deadline_posted"]
        assert "response_deadline" in idx_sql["arch_rid_facets"]

        # Verify EXPLAIN QUERY PLAN uses COVERING INDEX on both paths
        plan_dl = " ".join(
            str(r[-1]) for r in con.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(*) AS n, "
                "COALESCE(SUM(CASE WHEN o.notice_type = 'Award Notice' THEN 1 ELSE 0 END), 0) AS nr "
                "FROM archived_opportunities o INDEXED BY arch_deadline_posted "
                "WHERE o.is_latest = 1 AND substr(o.response_deadline, 1, 10) >= '2024-01-01' "
                "AND substr(o.response_deadline, 1, 10) <= '2024-12-31'"
            ).fetchall()
        )
        assert "COVERING INDEX arch_deadline_posted" in plan_dl

        plan_fts = " ".join(
            str(r[-1]) for r in con.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(*) AS n "
                "FROM archived_opportunities_fts "
                "JOIN archived_opportunities o INDEXED BY arch_rid_facets ON o.rowid = archived_opportunities_fts.rowid "
                "WHERE archived_opportunities_fts MATCH 'cloud' AND o.is_latest = 1 "
                "AND substr(o.response_deadline, 1, 10) >= '2024-01-01' "
                "AND substr(o.response_deadline, 1, 10) <= '2024-12-31'"
            ).fetchall()
        )
        assert "COVERING INDEX arch_rid_facets" in plan_fts
    finally:
        con.close()

    # Verify both upgraded indexes execute cleanly through server.py's set_authorizer()
    sys.path.insert(0, str(ROOT / "deploy/origin/sam-history"))
    import server as srv  # noqa: E402

    monkeypatch.setattr(srv, "DB_PATH", str(db_path))
    if hasattr(srv._TLS, "conn"):
        srv._TLS.conn.close()
        delattr(srv._TLS, "conn")
    try:
        out = srv._run_statements_sync([
            (
                "SELECT COUNT(*) AS n, "
                "COALESCE(SUM(CASE WHEN o.notice_type = 'Award Notice' THEN 1 ELSE 0 END), 0) AS nr "
                "FROM archived_opportunities o INDEXED BY arch_deadline_posted "
                "WHERE o.is_latest = 1 AND substr(o.response_deadline, 1, 10) >= ? "
                "AND substr(o.response_deadline, 1, 10) <= ?",
                ["2024-01-01", "2024-12-31"],
            ),
            (
                "SELECT o.notice_id FROM archived_opportunities_fts "
                "JOIN archived_opportunities o INDEXED BY arch_rid_facets ON o.rowid = archived_opportunities_fts.rowid "
                "WHERE archived_opportunities_fts MATCH ? AND o.is_latest = 1 "
                "AND substr(o.response_deadline, 1, 10) >= ? AND substr(o.response_deadline, 1, 10) <= ?",
                ['"cloud"', "2024-01-01", "2024-12-31"],
            ),
        ], is_batch=True)
        assert out[0]["results"] == [{"n": 1, "nr": 0}]
        assert out[1]["results"] == [{"notice_id": "b" * 32}]
    finally:
        if hasattr(srv._TLS, "conn"):
            srv._TLS.conn.close()
            delattr(srv._TLS, "conn")


def test_wave6_dept_indexes_and_warm_cache(tmp_path: Path, monkeypatch):
    """Wave 6: arch_dept_posted & chg_dept_detected upgrade cleanly, pass authorizer, and warm_archive_cache succeeds."""
    csv_dir = tmp_path / "csvs"
    csv_dir.mkdir()
    daily = csv_dir / "ContractOpportunitiesFullCSV.csv"
    daily.write_bytes(make_csv([
        base_row("d" * 32, "Active Notice", "SOL-ACT-D", "2026-12-10"),
    ]))
    write_empty_fy_files(csv_dir, {
        "FY2024_archived_opportunities.csv": [
            base_row(
                "c" * 32, "VA Clinic", "SOL-VA-C", "2024-05-01",
                **{"Department/Ind.Agency": "VETERANS AFFAIRS, DEPARTMENT OF"},
                ArchiveDate="2024-06-01", Active="No",
            ),
        ],
    })
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"
    S.bootstrap(csv_dir, db_path, snap_path, mirror_d1=False)

    con = sqlite3.connect(db_path, isolation_level=None)
    try:
        con.execute("DROP INDEX IF EXISTS arch_dept_posted")
        con.execute("DROP INDEX IF EXISTS chg_dept_detected")
        missing = [name for name, _ in S.archive_indexes_need_upgrade(con)]
        assert "arch_dept_posted" in missing
        assert "chg_dept_detected" in missing
        assert S.ensure_archive_indexes(con) is True
        assert S.archive_indexes_need_upgrade(con) == []
        S.warm_archive_cache(con)

        plan_arch = " ".join(
            str(r[-1]) for r in con.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM archived_opportunities o INDEXED BY arch_dept_posted "
                "WHERE o.is_latest = 1 AND o.department = 'VETERANS AFFAIRS, DEPARTMENT OF' AND o.posted_date >= '2021-01-01'"
            ).fetchall()
        )
        assert "COVERING INDEX arch_dept_posted" in plan_arch

        plan_chg = " ".join(
            str(r[-1]) for r in con.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM opportunity_changes c INDEXED BY chg_dept_detected "
                "WHERE c.department = 'VETERANS AFFAIRS, DEPARTMENT OF'"
            ).fetchall()
        )
        assert "COVERING INDEX chg_dept_detected" in plan_chg
    finally:
        con.close()

    sys.path.insert(0, str(ROOT / "deploy/origin/sam-history"))
    import server as srv  # noqa: E402

    monkeypatch.setattr(srv, "DB_PATH", str(db_path))
    if hasattr(srv._TLS, "conn"):
        srv._TLS.conn.close()
        delattr(srv._TLS, "conn")
    try:
        out = srv._run_statements_sync([
            (
                "SELECT COUNT(*) AS n FROM archived_opportunities o INDEXED BY arch_dept_posted "
                "WHERE o.is_latest = 1 AND o.department = ?",
                ["VETERANS AFFAIRS, DEPARTMENT OF"],
            ),
            (
                "SELECT COUNT(*) AS n FROM opportunity_changes c INDEXED BY chg_dept_detected "
                "WHERE c.department = ?",
                ["VETERANS AFFAIRS, DEPARTMENT OF"],
            ),
            (
                "WITH cand AS MATERIALIZED ("
                "  SELECT o.rowid AS _rid, COALESCE(o.posted_date, '') AS _pd "
                "  FROM archived_opportunities o INDEXED BY arch_facets WHERE o.is_latest = 1"
                "), totals AS (SELECT COUNT(_rid) AS _n FROM cand), "
                "cutoff AS (SELECT _pd FROM cand ORDER BY _pd DESC LIMIT 1 OFFSET ?), "
                "top_rows AS ("
                "  SELECT o.notice_id, o.posted_date, o.posted_at FROM archived_opportunities o "
                "  JOIN (SELECT _rid FROM cand WHERE _pd >= COALESCE((SELECT _pd FROM cutoff), '')) top ON o.rowid = top._rid "
                "  ORDER BY o.posted_date DESC, o.posted_at DESC, o.notice_id ASC LIMIT ?"
                ") "
                "SELECT o.*, totals._n AS _cand_total FROM totals LEFT JOIN top_rows o ON 1 = 1 "
                "ORDER BY o.posted_date DESC, o.posted_at DESC, o.notice_id ASC",
                [0, 5],
            ),
        ], is_batch=True)
        assert out[0]["results"] == [{"n": 1}]
        assert out[1]["results"] == [{"n": 0}]
        assert out[2]["results"][0]["_cand_total"] == 1
    finally:
        if hasattr(srv._TLS, "conn"):
            srv._TLS.conn.close()
            delattr(srv._TLS, "conn")
        if hasattr(srv._TLS, "inode"):
            delattr(srv._TLS, "inode")


def test_sync_detects_new_version_silent_edits_and_filters_noise(tmp_path: Path):
    """SAM.gov mints a new NoticeId on every amendment; sync must diff latest-by-solicitation."""
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"

    day1_rows = [
        # 1. Solicitation whose deadline + set-aside + description will change under a NEW NoticeId
        base_row(
            "1" * 32, "Cyber Support RFP", "SOL-EDIT-1", "2026-12-10",
            Type="Solicitation", SetASideCode="SBA", SetASide="Total Small Business Set-Aside",
            ResponseDeadLine="2026-12-20T17:00:00-05:00",
            Description="Original scope line.",
        ),
        # 2. Solicitation that advances to an Award Notice (should NOT log as a silent edit)
        base_row(
            "2" * 32, "Widget Procurement", "SOL-AWARD-2", "2026-12-01",
            Type="Solicitation", ResponseDeadLine="2026-12-14T17:00:00-05:00",
        ),
        # 3. Solicitation with a posted_at-only new NoticeId (no substantive change -> skip)
        base_row(
            "3" * 32, "Attachment Bump Notice", "SOL-NOOP-3", "2026-12-05",
            Type="Solicitation", ResponseDeadLine="2026-12-30T17:00:00-05:00",
        ),
        # 4. Existing Award Notice whose award amount gets corrected under a new NoticeId (SHOULD log)
        base_row(
            "4" * 32, "Award Correction Notice", "SOL-AWDEDIT-4", "2026-12-10",
            Type="Award Notice", **{"Award$": "100000", "Awardee": "ACME CORP"},
        ),
    ]
    (csv_dir / "ContractOpportunitiesFullCSV.csv").write_bytes(make_csv(day1_rows))
    write_empty_fy_files(csv_dir)
    S.bootstrap(csv_dir, db_path, snap_path)

    day2_csv = tmp_path / "day2.csv"
    day2_rows = [
        *day1_rows,
        # New NoticeId for SOL-EDIT-1 (amendment)
        base_row(
            "a" * 32, "Cyber Support RFP", "SOL-EDIT-1", "2026-12-16",
            Type="Solicitation", SetASideCode="8A", SetASide="8(a) Set-Aside",
            ResponseDeadLine="2026-12-28T17:00:00-05:00",
            Description="Original scope line.\nExtended deadline and switched to 8(a).",
        ),
        # New NoticeId for SOL-AWARD-2 (Solicitation -> Award Notice transition -> excluded)
        base_row(
            "b" * 32, "Widget Procurement", "SOL-AWARD-2", "2026-12-16",
            Type="Award Notice", **{"Award$": "250000", "Awardee": "WIDGET INC"},
        ),
        # New NoticeId for SOL-NOOP-3 (posted_at-only -> excluded)
        base_row(
            "c" * 32, "Attachment Bump Notice", "SOL-NOOP-3", "2026-12-16",
            Type="Solicitation", ResponseDeadLine="2026-12-30T17:00:00-05:00",
        ),
        # New NoticeId for SOL-AWDEDIT-4 (Award Notice -> Award Notice with changed Award$ -> included)
        base_row(
            "d" * 32, "Award Correction Notice", "SOL-AWDEDIT-4", "2026-12-16",
            Type="Award Notice", **{"Award$": "150000", "Awardee": "ACME CORP"},
        ),
    ]
    day2_csv.write_bytes(make_csv(day2_rows))

    res = S.sync_once(
        db_path, snap_path,
        csv_path=day2_csv, file_date_override="2026-12-16",
        mirror_d1=False, allow_small=True,
    )
    assert res["changes_logged"] == 2

    con = sqlite3.connect(db_path)
    try:
        rows = con.execute(
            "SELECT notice_id, solicitation_number, changed_fields, old_values, new_values, description_diff "
            "FROM opportunity_changes ORDER BY solicitation_number"
        ).fetchall()
        assert len(rows) == 2

        by_sol = {r[1]: r for r in rows}
        assert set(by_sol.keys()) == {"SOL-EDIT-1", "SOL-AWDEDIT-4"}

        # SOL-EDIT-1: logged on new NoticeId, no posted_at noise, no duplicate set_aside
        nid1, _, cf1_raw, old1_raw, new1_raw, diff1 = by_sol["SOL-EDIT-1"]
        assert nid1 == "a" * 32
        cf1 = json.loads(cf1_raw)
        assert "posted_at" not in cf1
        assert "set_aside" not in cf1  # deduplicated in favor of set_aside_code
        assert set(cf1) == {"set_aside_code", "response_deadline", "description"}
        assert json.loads(old1_raw)["set_aside_code"] == "SBA"
        assert json.loads(new1_raw)["set_aside_code"] == "8A"
        assert "Extended deadline and switched to 8(a)." in diff1

        # SOL-AWDEDIT-4: award correction logged on new NoticeId
        nid4, _, cf4_raw, old4_raw, new4_raw, _ = by_sol["SOL-AWDEDIT-4"]
        assert nid4 == "d" * 32
        assert json.loads(cf4_raw) == ["award_amount"]
        assert json.loads(old4_raw)["award_amount"] == 100000.0
        assert json.loads(new4_raw)["award_amount"] == 150000.0
    finally:
        con.close()


def test_backfill_changes_builds_6yr_history_and_rebuilds_fts(tmp_path: Path):
    """backfill_changes diffs archived + active versions chronologically, filters awards, and rebuilds FTS5."""
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"

    # Active latest version of SOL-SPAN (its prior version is in FY2026 archive)
    (csv_dir / "ContractOpportunitiesFullCSV.csv").write_bytes(make_csv([
        base_row(
            "3" * 32, "Spanning RFP", "SOL-SPAN", "2026-12-10",
            ResponseDeadLine="2027-01-15T17:00:00-05:00",
            Description="Active version with quantum networking requirement.",
        ),
    ]))
    write_empty_fy_files(csv_dir, {
        "FY2022_archived_opportunities.csv": [
            base_row(
                "1" * 32, "Old Archive RFP", "SOL-OLD-5YR", "2022-03-01",
                ArchiveDate="2022-04-01", Active="No",
                ResponseDeadLine="2022-03-20T17:00:00-05:00",
                Description="Original 5-year-old scope.",
            ),
            base_row(
                "2" * 32, "Old Archive RFP", "SOL-OLD-5YR", "2022-03-10",
                ArchiveDate="2022-04-10", Active="No",
                ResponseDeadLine="2022-03-28T17:00:00-05:00",
                Description="Amended 5-year-old scope with deadline extension.",
            ),
            # Solicitation -> Award Notice in archive should be skipped
            base_row(
                "4" * 32, "Awarded RFP", "SOL-AWD", "2022-05-01",
                Type="Solicitation", ArchiveDate="2022-06-01", Active="No",
            ),
            base_row(
                "5" * 32, "Awarded RFP", "SOL-AWD", "2022-05-20",
                Type="Award Notice", ArchiveDate="2022-06-20", Active="No",
                **{"Award$": "500000", "Awardee": "BETA LLC"},
            ),
        ],
        "FY2026_archived_opportunities.csv": [
            base_row(
                "6" * 32, "Spanning RFP", "SOL-SPAN", "2026-11-01",
                ArchiveDate="2026-12-01", Active="No",
                ResponseDeadLine="2026-12-20T17:00:00-05:00",
                Description="Prior archived version.",
            ),
        ],
    })

    S.bootstrap(csv_dir, db_path, snap_path)
    res = S.backfill_changes(db_path, snap_path, mirror_d1=False)
    assert res["logged_changes_count"] == 2
    assert res["changes_tracked_since"] == "2022-03-10"

    con = sqlite3.connect(db_path)
    try:
        rows = con.execute(
            "SELECT notice_id, solicitation_number, detected_date, changed_fields FROM opportunity_changes ORDER BY detected_date"
        ).fetchall()
        assert len(rows) == 2
        assert rows[0][0] == "2" * 32 and rows[0][1] == "SOL-OLD-5YR" and rows[0][2] == "2022-03-10"
        assert rows[1][0] == "3" * 32 and rows[1][1] == "SOL-SPAN" and rows[1][2] == "2026-12-10"

        # FTS5 rebuilt cleanly
        hits = con.execute(
            "SELECT rowid FROM opportunity_changes_fts WHERE opportunity_changes_fts MATCH '\"quantum networking\"'"
        ).fetchall()
        assert len(hits) == 1
    finally:
        con.close()


def test_changes_schema_migration_covering_index_and_grouping_filters_noise(tmp_path: Path, monkeypatch):
    """Verify sub_tier/office migration, chg_fts_cover index, agency-scoped/award-separated grouping,
    placeholder filtering, sync-vs-backfill dedup, ISO UTC timestamps, and Range GET."""
    import re

    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"

    # Day 1 active notices:
    # - GSA MAS 47QSMD20R0001 award #1 (KORYENTE)
    # - Valid solicitation SOL-SYNC-1 (Army)
    # - Placeholder sol "(blank)" (DoD)
    # - Shared sol "SOL-SHARED-99" (DoD/Army)
    day1_rows = [
        base_row(
            "1" * 32, "MAS Award 1", "47QSMD20R0001", "2026-12-10",
            **{"Department/Ind.Agency": "GENERAL SERVICES ADMINISTRATION", "Sub-Tier": "FEDERAL ACQUISITION SERVICE",
               "Office": "GSA FAS", "Type": "Award Notice", "AwardNumber": "47QSHA22D000C", "Awardee": "KORYENTE LLC",
               "Award$": "100000"},
        ),
        base_row(
            "2" * 32, "Army Cloud RFP", "SOL-SYNC-1", "2026-12-10",
            **{"Department/Ind.Agency": "DEPT OF DEFENSE", "Sub-Tier": "DEPT OF THE ARMY", "Office": "ACC-APG",
               "ResponseDeadLine": "2027-01-10T17:00:00-05:00"},
        ),
        base_row(
            "3" * 32, "DoD Blank Sol", "(blank)", "2026-12-10",
            **{"Department/Ind.Agency": "DEPT OF DEFENSE", "Sub-Tier": "DEPT OF THE ARMY"},
        ),
        base_row(
            "4" * 32, "Army Shared Sol", "SOL-SHARED-99", "2026-12-10",
            **{"Department/Ind.Agency": "DEPT OF DEFENSE", "Sub-Tier": "DEPT OF THE ARMY"},
        ),
    ]
    (csv_dir / "ContractOpportunitiesFullCSV.csv").write_bytes(make_csv(day1_rows))
    write_empty_fy_files(csv_dir, {
        "FY2025_archived_opportunities.csv": [
            # Distinct MAS awards in archive -> must produce ZERO diffs
            base_row(
                "a" * 32, "MAS Archive Award A", "47QSMD20R0001", "2025-02-01",
                **{"Department/Ind.Agency": "GENERAL SERVICES ADMINISTRATION", "Sub-Tier": "FEDERAL ACQUISITION SERVICE",
                   "Type": "Award Notice", "AwardNumber": "47QTCA21D0036", "Awardee": "MYTHICS INC",
                   "ArchiveDate": "2025-03-01", "Active": "No"},
            ),
            base_row(
                "b" * 32, "MAS Archive Award B", "47QSMD20R0001", "2025-02-02",
                **{"Department/Ind.Agency": "GENERAL SERVICES ADMINISTRATION", "Sub-Tier": "FEDERAL ACQUISITION SERVICE",
                   "Type": "Award Notice", "AwardNumber": "47QTCA21D0037", "Awardee": "ALTAGROVE LLC",
                   "ArchiveDate": "2025-03-02", "Active": "No"},
            ),
            # Placeholder sol "8675309" across two departments -> must produce ZERO diffs
            base_row(
                "c" * 32, "VA Notice", "8675309", "2025-04-01",
                **{"Department/Ind.Agency": "VETERANS AFFAIRS, DEPARTMENT OF", "Sub-Tier": "VHA",
                   "ArchiveDate": "2025-05-01", "Active": "No"},
            ),
            base_row(
                "d" * 32, "DOJ Notice", "8675309", "2025-04-02",
                **{"Department/Ind.Agency": "JUSTICE, DEPARTMENT OF", "Sub-Tier": "BOP",
                   "ArchiveDate": "2025-05-02", "Active": "No"},
            ),
        ],
    })
    S.bootstrap(csv_dir, db_path, snap_path)

    # Simulate legacy schema (drop sub_tier/office from opportunity_changes & chg_fts_cover) and verify auto-migration
    con = sqlite3.connect(db_path, isolation_level=None)
    try:
        con.execute("DROP TRIGGER IF EXISTS chg_fts_insert")
        con.execute("DROP TRIGGER IF EXISTS chg_fts_delete")
        con.execute("DROP TRIGGER IF EXISTS chg_fts_update")
        con.execute("DROP TABLE IF EXISTS opportunity_changes_fts")
        con.execute("DROP TABLE IF EXISTS opportunity_changes")
        con.execute(
            "CREATE TABLE opportunity_changes ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, notice_id TEXT NOT NULL, solicitation_number TEXT, "
            "detected_date TEXT NOT NULL, detected_at TEXT NOT NULL, department TEXT, naics_code TEXT, "
            "changed_fields TEXT NOT NULL, old_values TEXT NOT NULL, new_values TEXT NOT NULL, "
            "description_diff TEXT, UNIQUE(notice_id, detected_date, changed_fields))"
        )
        con.execute(
            "CREATE VIRTUAL TABLE opportunity_changes_fts USING fts5("
            "notice_id, solicitation_number, department, naics_code, changed_fields, old_values, new_values, description_diff, "
            "content='opportunity_changes', content_rowid='id', tokenize='porter unicode61')"
        )
        assert S.changes_schema_needs_upgrade(con) is True
        assert S.ensure_changes_schema(con, rebuild_fts=True) is True
        assert S.changes_schema_needs_upgrade(con) is False
    finally:
        con.close()

    # Day 2 active CSV:
    # - New MAS award #2 (INDIPRO TOOLS CORP, different award_number/awardee) -> MUST NOT diff against KORYENTE!
    # - New version of SOL-SYNC-1 posted 2026-12-15 (deadline slip) -> MUST log with detected_date=2026-12-15 & sub_tier/office!
    # - New notice with placeholder "(blank)" from NASA -> MUST NOT diff against DoD!
    # - New notice with "SOL-SHARED-99" from State Dept -> MUST NOT diff against Army!
    day2_csv = tmp_path / "day2.csv"
    day2_rows = [
        *day1_rows,
        base_row(
            "5" * 32, "MAS Award 2", "47QSMD20R0001", "2026-12-15",
            **{"Department/Ind.Agency": "GENERAL SERVICES ADMINISTRATION", "Sub-Tier": "FEDERAL ACQUISITION SERVICE",
               "Office": "GSA FAS", "Type": "Award Notice", "AwardNumber": "47QSMS27D0072", "Awardee": "INDIPRO TOOLS CORP.",
               "Award$": "250000"},
        ),
        base_row(
            "6" * 32, "Army Cloud RFP", "SOL-SYNC-1", "2026-12-15",
            **{"Department/Ind.Agency": "DEPT OF DEFENSE", "Sub-Tier": "DEPT OF THE ARMY", "Office": "ACC-APG",
               "ResponseDeadLine": "2027-01-25T17:00:00-05:00"},
        ),
        base_row(
            "7" * 32, "NASA Blank Sol", "(blank)", "2026-12-15",
            **{"Department/Ind.Agency": "NATIONAL AERONAUTICS AND SPACE ADMINISTRATION", "Sub-Tier": "NASA"},
        ),
        base_row(
            "8" * 32, "State Shared Sol", "SOL-SHARED-99", "2026-12-15",
            **{"Department/Ind.Agency": "STATE, DEPARTMENT OF", "Sub-Tier": "DEPT OF STATE"},
        ),
    ]
    day2_csv.write_bytes(make_csv(day2_rows))

    res_sync = S.sync_once(
        db_path, snap_path, csv_path=day2_csv, file_date_override="2026-12-16", mirror_d1=False, allow_small=True
    )
    assert res_sync["changes_logged"] == 1

    # Running backfill_changes after sync_once MUST produce the exact same single row (zero duplicates!)
    res_bf = S.backfill_changes(db_path, snap_path, mirror_d1=False)
    assert res_bf["logged_changes_count"] == 1

    con = sqlite3.connect(db_path)
    try:
        rows = con.execute(
            "SELECT notice_id, solicitation_number, detected_date, detected_at, department, sub_tier, office "
            "FROM opportunity_changes"
        ).fetchall()
        assert len(rows) == 1
        nid, sol, det_date, det_at, dept, sub_tier, office = rows[0]
        assert nid == "6" * 32
        assert sol == "SOL-SYNC-1"
        assert det_date == "2026-12-15"  # posted_date, not file_date!
        assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", det_at)
        assert dept == "DEPT OF DEFENSE"
        assert sub_tier == "DEPT OF THE ARMY"
        assert office == "ACC-APG"

        # Verify FTS5 indexes sub_tier/office and EXPLAIN QUERY PLAN uses COVERING INDEX chg_fts_cover
        fts_army = con.execute(
            "SELECT rowid FROM opportunity_changes_fts WHERE opportunity_changes_fts MATCH '\"DEPT OF THE ARMY\"'"
        ).fetchall()
        assert len(fts_army) == 1

        plan = " ".join(
            str(r[-1]) for r in con.execute(
                "EXPLAIN QUERY PLAN SELECT c.id FROM opportunity_changes_fts "
                "JOIN opportunity_changes c INDEXED BY chg_fts_cover ON c.id = opportunity_changes_fts.rowid "
                "WHERE opportunity_changes_fts MATCH '\"ACC\"' AND c.detected_date >= '2026-01-01' "
                "ORDER BY c.detected_date DESC, c.id DESC LIMIT 25"
            ).fetchall()
        )
        assert "COVERING INDEX chg_fts_cover" in plan
    finally:
        con.close()

    # Verify head_last_modified uses Range GET (not HEAD)
    seen_req = {}

    class FakeResp:
        headers = {"Last-Modified": "Wed, 16 Dec 2026 04:30:22 GMT"}
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=30):
        seen_req["method"] = req.get_method()
        seen_req["range"] = req.get_header("Range")
        return FakeResp()

    monkeypatch.setattr(S.urllib.request, "urlopen", fake_urlopen)
    assert S.head_last_modified("https://example.test/sam.csv") == "Wed, 16 Dec 2026 04:30:22 GMT"
    assert seen_req == {"method": "GET", "range": "bytes=0-0"}


def test_wave7_archive_index_upgrade_and_covering_plans(tmp_path: Path):
    """Upgraded arch_dept_posted and arch_deadline_posted cover sub_tier/office/psc/pop_state/office_state."""
    db_path = tmp_path / "wave7-idx.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.executescript((ROOT / "deploy" / "sam-gov" / "history-schema.sql").read_text())
        # Downgrade both indexes to pre-Wave-7 definitions
        con.execute("DROP INDEX arch_dept_posted")
        con.execute(
            "CREATE INDEX arch_dept_posted ON archived_opportunities("
            "is_latest, department, posted_date DESC, posted_at DESC, notice_id ASC, "
            "notice_type, set_aside_code, naics_code, psc_code, office_state, pop_state)"
        )
        con.execute("DROP INDEX arch_deadline_posted")
        con.execute(
            "CREATE INDEX arch_deadline_posted ON archived_opportunities("
            "is_latest, substr(response_deadline, 1, 10), posted_date DESC, posted_at DESC, "
            "notice_id ASC, department, notice_type, set_aside_code, naics_code)"
        )
        needed = [name for name, _ in S.archive_indexes_need_upgrade(con)]
        assert "arch_dept_posted" in needed
        assert "arch_deadline_posted" in needed

        assert S.ensure_archive_indexes(con) is True
        assert S.archive_indexes_need_upgrade(con) == []
        assert S.ensure_archive_indexes(con) is False

        # Verify EXPLAIN QUERY PLAN uses COVERING INDEX for sub_tier/office GROUP BY on arch_dept_posted
        plan_dept = " ".join(
            str(r[-1]) for r in con.execute(
                "EXPLAIN QUERY PLAN SELECT sub_tier, office, COUNT(*) "
                "FROM archived_opportunities INDEXED BY arch_dept_posted "
                "WHERE is_latest = 1 AND department = 'DEPT OF DEFENSE' GROUP BY sub_tier, office"
            ).fetchall()
        )
        assert "COVERING INDEX arch_dept_posted" in plan_dept

        # Verify EXPLAIN QUERY PLAN uses COVERING INDEX for deadline + sub_tier/psc/pop_state/office_state
        plan_dl = " ".join(
            str(r[-1]) for r in con.execute(
                "EXPLAIN QUERY PLAN SELECT rowid "
                "FROM archived_opportunities INDEXED BY arch_deadline_posted "
                "WHERE is_latest = 1 AND substr(response_deadline, 1, 10) >= '2024-01-01' "
                "AND (sub_tier LIKE '%NAVFAC%' OR office LIKE '%NAVFAC%') "
                "AND psc_code = 'D302' AND pop_state = 'VA' AND office_state = 'VA'"
            ).fetchall()
        )
        assert "COVERING INDEX arch_deadline_posted" in plan_dl
    finally:
        con.close()


def test_wave7_server_authorizer_fts_cte_and_lane_routing(tmp_path: Path, monkeypatch):
    """Verify server.py C-authorizer on single-pass fts_hits CTE (COUNT(_rid) ok, COUNT(*) denied),
    PRAGMA mmap_size enabled, and fast-vs-heavy concurrency lane routing."""
    import importlib.util

    server_path = ROOT / "deploy" / "origin" / "sam-history" / "server.py"
    spec = importlib.util.spec_from_file_location("sam_history_server_wave7", server_path)
    assert spec and spec.loader
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)

    # 1. Fast-vs-heavy lane classification
    assert srv._is_fast_query([
        ("SELECT * FROM archived_opportunities WHERE notice_id = ?", ["a" * 32]),
        ("SELECT * FROM opportunity_changes WHERE notice_id = ? ORDER BY detected_date DESC LIMIT 50", ["a" * 32]),
    ]) is True
    assert srv._is_fast_query([
        ("SELECT notice_id FROM archived_opportunities WHERE solicitation_number = ? COLLATE NOCASE LIMIT 20", ["SOL-1"]),
    ]) is True
    assert srv._is_fast_query([
        ("SELECT key, value FROM history_status WHERE key = 'loaded_at'", []),
    ]) is True
    assert srv._is_fast_query([
        ("SELECT notice_id FROM archived_opportunities INDEXED BY arch_latest_posted WHERE is_latest = 1 LIMIT 1", []),
    ]) is True
    # Heavy scans MUST stay on the heavy lane
    assert srv._is_fast_query([
        ("WITH fts_hits AS MATERIALIZED (SELECT o.rowid AS _rid FROM archived_opportunities_fts JOIN archived_opportunities o INDEXED BY arch_rid_facets ON o.rowid = archived_opportunities_fts.rowid WHERE archived_opportunities_fts MATCH ?) SELECT COUNT(_rid) FROM fts_hits", ["cyber"]),
    ]) is False
    assert srv._is_fast_query([
        ("SELECT department, COUNT(*) FROM archived_opportunities INDEXED BY arch_facets WHERE is_latest = 1 GROUP BY department", []),
    ]) is False
    assert srv._is_fast_query([
        ("SELECT rowid FROM archived_opportunities WHERE is_latest = 1 AND sub_tier LIKE ?", ["%NAVFAC%"]),
    ]) is False
    # Mixed batch (one fast + one heavy) MUST route to heavy lane
    assert srv._is_fast_query([
        ("SELECT value FROM history_status WHERE key = 'loaded_at'", []),
        ("SELECT COUNT(*) FROM archived_opportunities INDEXED BY arch_dept_posted WHERE is_latest = 1 AND department = ?", ["DOD"]),
    ]) is False

    # 2. C-authorizer + PRAGMA mmap_size against a real temp SQLite DB
    db_path = tmp_path / "sam-history-srv.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.executescript((ROOT / "deploy" / "sam-gov" / "history-schema.sql").read_text())
        con.execute(
            "INSERT INTO archived_opportunities (notice_id, title, solicitation_number, department, sub_tier, office, "
            "posted_date, posted_at, notice_type, archived_on, is_latest, source_file, row_hash, description) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'FY2026.csv', 'h1', ?)",
            ("a" * 32, "Cybersecurity Firewall Upgrade", "SOL-99", "DEPT OF DEFENSE", "DEPT OF THE NAVY", "NAVFAC",
             "2026-01-15", "2026-01-15 10:00:00", "Solicitation", "2026-02-01", "Zero trust firewall deployment"),
        )
        con.commit()
    finally:
        con.close()

    monkeypatch.setattr(srv, "DB_PATH", str(db_path))
    srv._TLS.conn = None
    srv._TLS.inode = None

    try:
        # Single-pass fts_hits CTE using COUNT(_rid) MUST succeed under C-authorizer
        ok_sql = (
            "WITH fts_hits AS MATERIALIZED ("
            "  SELECT o.rowid AS _rid, o.notice_type AS _nt "
            "  FROM archived_opportunities_fts "
            "  JOIN archived_opportunities o INDEXED BY arch_rid_facets ON o.rowid = archived_opportunities_fts.rowid "
            "  WHERE archived_opportunities_fts MATCH ? AND o.is_latest = 1"
            ") SELECT COUNT(_rid) AS n FROM fts_hits"
        )
        out = srv._run_statements_sync([(ok_sql, ["cybersecurity"])], is_batch=False)
        assert out[0]["results"] == [{"n": 1}]

        # COUNT(*) on a CTE MUST be rejected by C-authorizer (locks in why COUNT(_rid) is required)
        bad_sql = (
            "WITH fts_hits AS MATERIALIZED ("
            "  SELECT o.rowid AS _rid FROM archived_opportunities WHERE is_latest = 1"
            ") SELECT COUNT(*) AS n FROM fts_hits"
        )
        with pytest.raises(srv.ClientQueryError):
            srv._run_statements_sync([(bad_sql, [])], is_batch=False)
    finally:
        if getattr(srv._TLS, "conn", None) is not None:
            srv._TLS.conn.close()
            srv._TLS.conn = None
            srv._TLS.inode = None


def test_wave8_indexes_summary_rollups_and_heavy_lane_routing(tmp_path: Path):
    """Verify all 6 Wave 8 indexes, covering plans, explorer_summary_rollups + naics_distinct,
    mirror payload, and server.py heavy-lane routing for the new index names."""
    import importlib.util

    db_path = tmp_path / "wave8.sqlite"
    con = sqlite3.connect(db_path)
    try:
        con.executescript((ROOT / "deploy" / "sam-gov" / "history-schema.sql").read_text())
        # Downgrade arch_state_posted and drop the 5 new Wave 8 indexes
        con.execute("DROP INDEX arch_state_posted")
        con.execute(
            "CREATE INDEX arch_state_posted ON archived_opportunities("
            "is_latest, office_state, posted_date DESC, posted_at DESC, notice_id ASC, "
            "department, notice_type, set_aside_code, naics_code)"
        )
        for idx in (
            "arch_subtier_posted",
            "arch_pop_state_posted",
            "arch_psc_posted",
            "arch_posted_facets",
            "chg_subtier_detected",
        ):
            con.execute(f"DROP INDEX IF EXISTS {idx}")

        needed = {name for name, _ in S.archive_indexes_need_upgrade(con)}
        assert {
            "arch_state_posted",
            "arch_subtier_posted",
            "arch_pop_state_posted",
            "arch_psc_posted",
            "arch_posted_facets",
            "chg_subtier_detected",
        }.issubset(needed)

        assert S.ensure_archive_indexes(con) is True
        assert S.archive_indexes_need_upgrade(con) == []

        # Seed sample rows and verify COVERING INDEX plans + rollup contracts
        con.execute(
            "INSERT INTO archived_opportunities (notice_id, title, solicitation_number, department, sub_tier, office, "
            "posted_date, posted_at, notice_type, set_aside_code, naics_code, psc_code, pop_state, office_state, "
            "archived_on, is_latest, source_file, row_hash, description) VALUES "
            "(?, 'Cyber A', 'S1', 'DEPT OF DEFENSE', 'DEPT OF THE NAVY', 'NAVFAC', '2026-01-15', '2026-01-15 10:00:00', "
            "'Solicitation', 'SBA', '541511', 'D302', 'VA', 'MD', '2026-02-01', 1, 'FY2026.csv', 'h1', 'desc1'),"
            "(?, 'Award B', 'S2', 'DEPT OF DEFENSE', 'DEPT OF THE NAVY', 'NAVFAC', '2026-01-10', '2026-01-10 10:00:00', "
            "'Award Notice', '', NULL, 'D307', 'CA', 'VA', '2026-02-01', 1, 'FY2026.csv', 'h2', 'desc2')",
            ("a" * 32, "b" * 32),
        )
        con.execute(
            "INSERT INTO opportunity_changes (notice_id, solicitation_number, detected_date, detected_at, "
            "department, sub_tier, office, naics_code, changed_fields, old_values, new_values) VALUES "
            "(?, 'S1', '2026-01-16', '2026-01-16T00:00:00Z', 'DEPT OF DEFENSE', 'DEPT OF THE NAVY', 'NAVFAC', '541511', '[\"title\"]', '{}', '{}')",
            ("a" * 32,),
        )
        con.commit()

        for label, sql, expected_idx in [
            ("subtier", "SELECT rowid FROM archived_opportunities INDEXED BY arch_subtier_posted WHERE is_latest=1 AND sub_tier='DEPT OF THE NAVY' AND office LIKE '%NAVFAC%'", "COVERING INDEX arch_subtier_posted"),
            ("pop_state", "SELECT rowid FROM archived_opportunities INDEXED BY arch_pop_state_posted WHERE is_latest=1 AND pop_state='VA'", "COVERING INDEX arch_pop_state_posted"),
            ("state", "SELECT COUNT(*) FROM archived_opportunities INDEXED BY arch_state_posted WHERE is_latest=1 AND office_state='VA' AND pop_state IS NULL", "COVERING INDEX arch_state_posted"),
            ("psc", "SELECT rowid FROM archived_opportunities INDEXED BY arch_psc_posted WHERE is_latest=1 AND psc_code='D302'", "COVERING INDEX arch_psc_posted"),
            ("posted", "SELECT rowid FROM archived_opportunities INDEXED BY arch_posted_facets WHERE is_latest=1 AND posted_date>='2026-01-01'", "COVERING INDEX arch_posted_facets"),
            ("chg_subtier", "SELECT id FROM opportunity_changes INDEXED BY chg_subtier_detected WHERE sub_tier='DEPT OF THE NAVY' ORDER BY detected_date DESC, id DESC LIMIT 10", "COVERING INDEX chg_subtier_detected"),
        ]:
            plan = " ".join(str(r[-1]) for r in con.execute(f"EXPLAIN QUERY PLAN {sql}").fetchall())
            assert expected_idx in plan, f"{label}: {plan}"

        local_db = S.LocalSqlite(con)
        overview_r = L.overview_rollup(local_db, 2)
        assert overview_r["naics_distinct"] == 1
        assert overview_r["naics_null_count"] == 1

        agency_r = S.build_agency_rollups(con, overview_r)
        assert agency_r["DEPT OF DEFENSE"]["naics_distinct"] == 1
        assert agency_r["DEPT OF DEFENSE"]["naics_null_count"] == 1

        dd = L.build_dropdown_rollups(local_db)
        assert dd["explorer_nt_rollups"]["Solicitation"]["naics_distinct"] == 1
        assert dd["explorer_nt_rollups"]["Award Notice"]["naics_distinct"] == 0
        assert dd["explorer_nt_rollups"]["Award Notice"]["naics_null_count"] == 1

        summary_r = S.build_summary_rollups(con, overview_r)
        assert summary_r["total"] == 2
        assert summary_r["nr_total"] == 1
        assert set(summary_r["dimensions"].keys()) == {
            "sub_tier", "office", "naics", "psc", "place_of_performance_state", "office_state"
        }
        assert summary_r["dimensions"]["naics"]["distinct"] == 2  # '541511' + NULL
        assert summary_r["dimensions"]["naics"]["null_count"] == 1
        assert summary_r["dimensions"]["sub_tier"]["top"] == [{"value": "DEPT OF THE NAVY", "count": 2}]

        mirror = S.build_mirror_payload(
            {
                "loaded_at": "2026-12-17T00:00:00Z",
                "archived_notices": 2,
                "latest_versions": 2,
                "explorer_overview_rollup": overview_r,
                "explorer_agency_rollups": agency_r,
                "explorer_summary_rollups": summary_r,
                **dd,
            },
            [],
        )
        assert mirror["archive_explorer_summary_rollups"] == summary_r
        assert mirror["archive_explorer_agency_rollups"]["DEPT OF DEFENSE"]["naics_distinct"] == 1
        S.warm_archive_cache(con)
    finally:
        con.close()

    # Verify server.py routes all new Wave 8 indexes to heavy lane
    server_path = ROOT / "deploy" / "origin" / "sam-history" / "server.py"
    spec = importlib.util.spec_from_file_location("sam_history_server_wave8", server_path)
    assert spec and spec.loader
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)
    for idx in ("arch_subtier_posted", "arch_pop_state_posted", "arch_psc_posted", "arch_posted_facets", "chg_subtier_detected"):
        assert srv._is_fast_query([(f"SELECT rowid FROM archived_opportunities INDEXED BY {idx} WHERE is_latest = 1", [])]) is False







def _ts_string_set(name: str) -> set[str]:
    """Parse a `const NAME = new Set<string>([...])` or `const NAME = [...]` string list out of tools.ts."""
    import re
    src = (ROOT / "deploy" / "sam-gov" / "src" / "tools.ts").read_text(encoding="utf-8")
    m = re.search(rf"const {name} = (?:new Set<string>\()?\[(.*?)\]", src, re.S)
    assert m, f"{name} not found in tools.ts"
    return set(re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(1)))


def test_python_rollup_constants_match_worker_tools_ts():
    """Mirrored rollups must use the exact sets the Worker uses for live queries (no silent drift)."""
    assert set(S.NO_RESPONSE_TYPES) == _ts_string_set("NO_RESPONSE_TYPES")
    assert set(S.CANONICAL_DEPARTMENTS) == _ts_string_set("CANONICAL_DEPARTMENTS")
    assert set(S.CANONICAL_SUB_TIERS) == _ts_string_set("CANONICAL_SUB_TIERS")


def test_agency_predicate_uses_worker_exact_equality_for_canonical_names():
    assert S.agency_predicate("DEPT OF DEFENSE") == ("department = ?", ["DEPT OF DEFENSE"])
    assert S.agency_predicate(" general services administration ") == ("department = ?", ["GENERAL SERVICES ADMINISTRATION"])
    assert S.agency_predicate("DEPT OF THE NAVY") == ("sub_tier = ?", ["DEPT OF THE NAVY"])
    sql, params = S.agency_predicate("SOME OTHER AGENCY")
    assert sql == "(department LIKE ? ESCAPE '\\' OR sub_tier LIKE ? ESCAPE '\\' OR office LIKE ? ESCAPE '\\')"
    assert params == ["%SOME OTHER AGENCY%"] * 3
    # % and _ are literal, matching the Worker (no silent stripping)
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE t (department TEXT, sub_tier TEXT, office TEXT)")
        con.executemany("INSERT INTO t VALUES (?, ?, ?)", [("A_B OFFICE", "", ""), ("AXB OFFICE", "", ""), ("AB OFFICE", "", "")])
        sql, params = S.agency_predicate("A_B")
        assert [r[0] for r in con.execute(f"SELECT department FROM t WHERE {sql}", params)] == ["A_B OFFICE"]
    finally:
        con.close()


def test_summary_rollup_nr_total_counts_only_worker_no_response_types():
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE TABLE archived_opportunities (is_latest INTEGER, notice_type TEXT, sub_tier TEXT, office TEXT, "
                    "naics_code TEXT, psc_code TEXT, pop_state TEXT, office_state TEXT)")
        for nt in ("Award Notice", "Justification", "Justification and Approval (J&A)", "Special Notice",
                   "Sale of Surplus Property", "Consolidate/(Substantially) Bundle", "Solicitation"):
            con.execute("INSERT INTO archived_opportunities VALUES (1, ?, 'X', 'Y', '541511', 'D302', 'VA', 'VA')", (nt,))
        # Direct SQL fallback path (no overview rollup)
        assert S.build_summary_rollups(con)["nr_total"] == 3
        # Overview-rollup path
        overview = {"total": 7, "notice_type": [{"value": r[0], "count": 1} for r in con.execute("SELECT notice_type FROM archived_opportunities")]}
        assert S.build_summary_rollups(con, overview)["nr_total"] == 3
    finally:
        con.close()


def test_server_answer_cache_and_warmer(tmp_path: Path):
    """Identical requests are answered from memory until a commit changes the data version;
    the warmer walks the keyword-search B-trees without error."""
    import importlib.util

    TestClient = pytest.importorskip("starlette.testclient").TestClient

    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db_path = tmp_path / "sam-history.sqlite"
    snap_path = tmp_path / "active-snapshot.sqlite"
    (csv_dir / "ContractOpportunitiesFullCSV.csv").write_bytes(make_csv([
        base_row("a" * 32, "Active Notice", "SOL-1", "2026-12-10"),
    ]))
    write_empty_fy_files(csv_dir, {
        "FY2026_archived_opportunities.csv": [
            base_row("b" * 32, "Software Archive", "SOL-2", "2026-01-15", ArchiveDate="2026-03-01", Active="No"),
        ],
    })
    S.bootstrap(csv_dir, db_path, snap_path)

    server_path = ROOT / "deploy" / "origin" / "sam-history" / "server.py"
    spec = importlib.util.spec_from_file_location("sam_history_server_cache", server_path)
    assert spec and spec.loader
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)
    srv.DB_PATH = str(db_path)
    srv.WARM_SECONDS = 0  # no background thread in tests

    assert srv._warm_once() >= 0

    body = {"sql": (
        "SELECT o.notice_id FROM archived_opportunities_fts "
        "JOIN archived_opportunities o INDEXED BY arch_rid_facets ON o.rowid = archived_opportunities_fts.rowid "
        "WHERE archived_opportunities_fts MATCH ? AND o.is_latest = 1"
    ), "params": ['"software"']}
    with TestClient(srv.app) as client:
        r1 = client.post("/query", json=body)
        r2 = client.post("/query", json=body)
        assert r1.status_code == r2.status_code == 200
        assert r1.headers["x-answer-cache"] == "miss"
        assert r2.headers["x-answer-cache"] == "hit"
        assert r1.json() == r2.json() and r1.json()["results"][0]["notice_id"] == "b" * 32
        # Different params are a different answer.
        r3 = client.post("/query", json={**body, "params": ['"nothing"']})
        assert r3.headers["x-answer-cache"] == "miss" and r3.json()["results"] == []
        # Errors are never cached.
        bad = {"sql": "DELETE FROM archived_opportunities"}
        assert client.post("/query", json=bad).status_code == 400
        assert client.post("/query", json=bad).status_code == 400

        # A commit to the file (as the sync does in place) changes the version and drops old answers.
        before = srv._data_version()
        con = sqlite3.connect(db_path)
        con.execute("UPDATE archived_opportunities SET is_latest = 0")
        con.commit()
        con.close()
        assert srv._data_version() != before
        r4 = client.post("/query", json=body)
        assert r4.headers["x-answer-cache"] == "miss"
        assert r4.json()["results"] == []

        health = client.get("/health").json()
        assert health["answer_cache"]["hits"] >= 1


def test_server_answer_cache_is_byte_bounded():
    import importlib.util

    server_path = ROOT / "deploy" / "origin" / "sam-history" / "server.py"
    spec = importlib.util.spec_from_file_location("sam_history_server_lru", server_path)
    assert spec and spec.loader
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)
    srv.ANSWER_CACHE_ENTRY_OVERHEAD = 0  # count only the 1-byte keys and the bodies here
    cache = srv._AnswerCache(max_entries=3, max_bytes=10)
    v = (1, b"\x00\x00\x00\x01")
    cache.put(v, "a", b"1234")
    cache.put(v, "b", b"1234")
    cache.put(v, "c", b"1234")  # 12 bytes > 10: evicts "a"
    assert cache.get(v, "a") is None and cache.get(v, "c") == b"1234"
    cache.put(v, "big", b"x" * 11)  # larger than the whole budget: not stored
    assert cache.get(v, "big") is None
    assert cache.get((1, b"\x00\x00\x00\x02"), "c") is None  # new version clears
    assert len(cache) == 0


def test_server_answer_cache_is_sized_by_bytes_not_2048_entries():
    """Wave 1 (group 9): the archive's answer cache sat full at 2,048 of 2,048 entries (43% hits) with most
    answers a few KB, so the entry cap, not memory, decided what was kept. Bytes decide now, and a request's
    key (its SQL, up to 128 KB) counts toward them as well as its answer."""
    import importlib.util

    server_path = ROOT / "deploy" / "origin" / "sam-history" / "server.py"
    spec = importlib.util.spec_from_file_location("sam_history_server_bytes", server_path)
    assert spec and spec.loader
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)
    v = (1, b"\x00\x00\x00\x01")
    cache = srv._AnswerCache(srv.ANSWER_CACHE_ENTRIES, srv.ANSWER_CACHE_BYTES)
    for i in range(10_000):
        cache.put(v, f'["select {i}"]', b'{"results":[{"n":1}]}')
    assert len(cache) == 10_000
    assert srv.ANSWER_CACHE_BYTES >= 128 * 1024 * 1024
    # A big request key costs its bytes: two 60 KB keys do not fit a 100 KB budget.
    small = srv._AnswerCache(max_entries=1000, max_bytes=100_000)
    small.put(v, "a" * 60_000, b"1")
    small.put(v, "b" * 60_000, b"1")
    assert small.get(v, "a" * 60_000) is None and small.get(v, "b" * 60_000) == b"1"
    assert small._bytes == 60_000 + 1 + srv.ANSWER_CACHE_ENTRY_OVERHEAD


def _pin_fixture(tmp_path: Path) -> Path:
    db_path = tmp_path / "pin.sqlite"
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA page_size = 4096")
    con.execute("CREATE TABLE filler (x)")
    con.execute("CREATE TABLE t (rid INTEGER PRIMARY KEY, a TEXT, b TEXT)")
    con.execute("CREATE INDEX t_ab ON t (a, b)")
    for i in range(3000):
        con.execute("INSERT INTO t (a, b) VALUES (?, ?)", (f"a{i:05d}" * 4, f"b{i}"))
        con.execute("INSERT INTO filler VALUES (?)", ("z" * 200,))
    con.commit()
    con.close()
    return db_path


def _import_sam_history_server():
    sys.path.insert(0, str(ROOT / "deploy/origin/sam-history"))
    import server as srv  # noqa: E402
    return srv


class _FakeLibc:
    def __init__(self, fail_with: int = 0, fail_after: int = 0) -> None:
        self.fail_with, self.fail_after = fail_with, fail_after
        self.locked: set[tuple[int, int]] = set()
        self.maps: list[tuple[int, int]] = []
        self.unmapped: list[int] = []
        self.calls = 0

    def map(self, fd: int, length: int) -> int:
        addr = 0x10000000 * (len(self.maps) + 1)
        self.maps.append((addr, length))
        return addr

    def unmap(self, addr: int, length: int) -> int:
        self.unmapped.append(addr)
        self.locked = {r for r in self.locked if not (addr <= r[0] < addr + length)}
        return 0

    def lock(self, addr: int, length: int) -> int:
        self.calls += 1
        if self.fail_with and self.calls > self.fail_after:
            return self.fail_with
        self.locked.add((addr, length))
        return 0

    def unlock(self, addr: int, length: int) -> int:
        self.locked.discard((addr, length))
        return 0


def test_pinner_coalesces_page_runs_and_aligns_byte_ranges():
    srv = _import_sam_history_server()
    assert srv._coalesce_pages([7, 3, 4, 5, 9, 10, 4]) == [(3, 3), (7, 1), (9, 2)]
    assert srv._coalesce_pages([]) == []
    # 4 KiB SQLite pages on 4 KiB OS pages: exact, adjacent runs merge, clipped to the file.
    assert srv._byte_ranges([(3, 3), (7, 1), (8, 2)], 4096, 40 * 4096, 4096) == [(8192, 12288), (24576, 12288)]
    assert srv._byte_ranges([(10, 5)], 4096, 12 * 4096, 4096) == [(36864, 12288)]
    # 1 KiB SQLite pages widen to whole OS pages, and runs that share an OS page merge.
    assert srv._byte_ranges([(2, 1), (4, 1), (9, 1)], 1024, 100 * 1024, 4096) == [(0, 4096), (8192, 4096)]


def test_pinner_discovers_exact_btree_pages(tmp_path: Path):
    srv = _import_sam_history_server()
    db_path = _pin_fixture(tmp_path)
    con = sqlite3.connect(db_path)
    expect = {r[0] for r in con.execute("SELECT pageno FROM dbstat WHERE name = 't_ab'")}
    filler = {r[0] for r in con.execute("SELECT pageno FROM dbstat WHERE name = 'filler'")}
    con.close()
    assert len(expect) > 5
    found = srv._discover_pages(str(db_path), ("t_ab",), 1 << 30)
    assert set(found["pages"]) == expect and not (set(found["pages"]) & filler)
    assert found["page_size"] == 4096 and found["wanted_bytes"] == len(expect) * 4096 and not found["capped"]
    # Cap keeps objects in order: the first object's pages come first.
    capped = srv._discover_pages(str(db_path), ("t_ab", "t"), 3 * 4096)
    assert capped["capped"] and len(capped["pages"]) == 3 and set(capped["pages"]) <= expect


def test_pinner_locks_new_pages_and_unlocks_dropped_ones(tmp_path: Path):
    srv = _import_sam_history_server()
    db_path = _pin_fixture(tmp_path)
    libc = _FakeLibc()
    pinner = srv._Pinner(str(db_path), ("t_ab",), 1 << 30, libc=libc)
    first = pinner.sync()
    # Equal on 4 KiB OS pages (the origin server); larger OS pages round each range up.
    assert first["pin_error"] is None and first["pinned_bytes"] >= first["wanted_bytes"] > 0
    assert first["pinned_ranges"] == len(libc.locked) >= 1
    assert len(libc.maps) == 1

    # Same file size: an in-place change re-diffs on the existing mapping.
    pinner.objects = ("t",)
    second = pinner.sync()
    addr = libc.maps[0][0]
    t_ranges = {(addr + o, n) for o, n in pinner._locked}
    assert libc.locked == t_ranges and len(libc.maps) == 1
    assert second["pinned_bytes"] == sum(n for _, n in t_ranges)

    # File grows: a new mapping is locked before the old one is dropped.
    con = sqlite3.connect(db_path)
    for i in range(2000):
        con.execute("INSERT INTO t (a, b) VALUES (?, ?)", (f"new{i:05d}" * 4, "x"))
    con.commit()
    con.close()
    third = pinner.sync()
    assert len(libc.maps) == 2 and libc.unmapped == [addr]
    assert third["pin_error"] is None and third["pinned_bytes"] >= third["wanted_bytes"] > 0
    assert libc.locked == {(libc.maps[1][0] + o, n) for o, n in pinner._locked}


def test_pinner_reports_eperm_without_raising_and_health_exposes_fields(tmp_path: Path, monkeypatch):
    srv = _import_sam_history_server()
    db_path = _pin_fixture(tmp_path)
    pinner = srv._Pinner(str(db_path), ("t_ab",), 1 << 30, libc=_FakeLibc(fail_with=1, fail_after=0))  # EPERM
    out = pinner.sync()
    assert out["pinned_bytes"] == 0 and out["pin_error"].startswith("EPERM")
    assert pinner.sync()["pin_error"].startswith("EPERM")  # still no exception on the next round

    sam_db = tmp_path / "sam-history.sqlite"
    con = sqlite3.connect(sam_db)
    con.execute("CREATE TABLE history_status (key TEXT PRIMARY KEY, value TEXT)")
    con.execute("INSERT INTO history_status VALUES ('loaded_at', '\"2026-12-18T00:00:00Z\"')")
    con.commit()
    con.close()
    monkeypatch.setattr(srv, "DB_PATH", str(sam_db))
    if hasattr(srv._TLS, "conn"):
        srv._TLS.conn.close()
        delattr(srv._TLS, "conn")
    monkeypatch.setitem(srv._PIN_STATE, "pin_error", out["pin_error"])
    monkeypatch.setitem(srv._PIN_STATE, "pinned_bytes", 0)
    try:
        info = srv._health_sync()
    finally:
        if hasattr(srv._TLS, "conn"):
            srv._TLS.conn.close()
            delattr(srv._TLS, "conn")
        if hasattr(srv._TLS, "inode"):
            delattr(srv._TLS, "inode")
    for key in ("pinned_bytes", "pinned_ranges", "last_pin_seconds", "pin_error"):
        assert key in info
    assert info["pin_error"].startswith("EPERM") and info["status"] == "ok"


def test_server_logs_one_line_per_query_without_addresses_or_sql(tmp_path: Path, capsys):
    """Wave 1 (group 9): the archive container kept no request log (uvicorn runs with --no-access-log, the
    server printed nothing per request), so a slow or failing archive call could not be followed past the
    gateway. One JSON line per /query now, at the gateway's detail: no address, SQL or answer text."""
    import importlib.util

    TestClient = pytest.importorskip("starlette.testclient").TestClient
    db_path = tmp_path / "sam-history.sqlite"
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE history_status (key TEXT PRIMARY KEY, value TEXT)")
    con.execute("INSERT INTO history_status VALUES ('loaded_at', '\"2026-12-21T00:00:00Z\"')")
    con.commit()
    con.close()
    server_path = ROOT / "deploy" / "origin" / "sam-history" / "server.py"
    spec = importlib.util.spec_from_file_location("sam_history_server_log", server_path)
    assert spec and spec.loader
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)
    srv.DB_PATH = str(db_path)
    srv.WARM_SECONDS = 0  # no background threads in tests
    srv.PIN_SECONDS = 0
    body = {"sql": "SELECT value FROM history_status WHERE key = ?", "params": ["loaded_at"]}
    capsys.readouterr()
    with TestClient(srv.app, client=("203.0.113.9", 1234)) as client:
        headers = {"X-1102tools-Request-Id": "0e157dfe5503541ce9791935"}
        assert client.post("/query", json=body, headers=headers).status_code == 200
        assert client.post("/query", json=body, headers=headers).headers["x-answer-cache"] == "hit"
        assert client.post("/query", json={"sql": "DELETE FROM history_status"},
                           headers={"X-1102tools-Request-Id": "bad id\nforged"}).status_code == 400
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines() if line.startswith('{"event":"query"')]
    assert [(r["status"], r["answer_cache"], r["rid"]) for r in lines] == [
        (200, "miss", "0e157dfe5503541ce9791935"), (200, "hit", "0e157dfe5503541ce9791935"), (400, "-", "")]
    assert lines[0]["lane"] == "fast" and lines[0]["statements"] == 1 and lines[0]["bytes"] > 0
    assert all(isinstance(r["ms"], int) for r in lines)
    assert "203.0.113.9" not in out and "history_status" not in out and "loaded_at" not in out


def notices_file(path: Path, d1_schema: str, rows: list[dict], sha: str = "old") -> None:
    con = sqlite3.connect(path)
    con.executescript(d1_schema)
    con.execute("CREATE TABLE copy_status (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("INSERT INTO load_status VALUES ('source_sha256', ?), ('loaded_at', '\"old\"')", (json.dumps(sha),))
    con.commit()
    con.close()


def test_one_load_updates_the_notices_and_the_archive_from_the_same_file(tmp_path: Path, monkeypatch):
    csv_dir = tmp_path / "csv"
    csv_dir.mkdir()
    db, snap, notices = tmp_path / "sam-history.sqlite", tmp_path / "active-snapshot.sqlite", tmp_path / "sam-notices.sqlite"
    a, b, c = (x * 32 for x in "abc")
    day1 = [base_row(a, "Pump Alpha", "SOL-1", "2026-12-10"), base_row(b, "Pump Beta", "SOL-2", "2026-12-11")]
    (csv_dir / "ContractOpportunitiesFullCSV.csv").write_bytes(make_csv(day1))
    (csv_dir / "manifest.json").write_text(json.dumps([
        {"file": "ContractOpportunitiesFullCSV.csv", "last_modified": "Mon, 14 Dec 2026 04:30:00 GMT"}]))
    write_empty_fy_files(csv_dir)
    S.bootstrap(csv_dir, db, snap)
    notices_file(notices, (Path(__file__).resolve().parents[1] / "deploy/sam-gov/schema.sql").read_text(), [])

    def active():
        con = sqlite3.connect(notices)
        ids = {r[0] for r in con.execute("SELECT notice_id FROM opportunities")}
        assert {r[0] for r in con.execute(
            "SELECT notice_id FROM opportunities WHERE rowid IN (SELECT rowid FROM opportunities_fts WHERE opportunities_fts MATCH 'pump')")} == ids
        status = {k: json.loads(v) for k, v in con.execute("SELECT key, value FROM load_status")}
        con.close()
        return ids, status

    def archived():
        con = sqlite3.connect(db)
        rows = {r[0] for r in con.execute("SELECT notice_id FROM archived_opportunities")}
        status = {k: json.loads(v) for k, v in con.execute("SELECT key, value FROM history_status")}
        con.close()
        return rows, status

    # At the swap the archive already holds what left the active list: no instant with a notice in neither place.
    replace, seen = S.os.replace, []

    def watched(src, dst):
        if Path(dst) == notices:
            seen.append((archived()[0], active()[0]))
        replace(src, dst)
    monkeypatch.setattr(S.os, "replace", watched)

    day2 = tmp_path / "day2.csv"
    day2.write_bytes(make_csv([base_row(a, "Pump Alpha", "SOL-1", "2026-12-10"), base_row(c, "Pump Gamma", "SOL-3", "2026-12-14")]))
    # The notices file is behind (its source is "old"), so it is brought to the archive's file and past it in one run.
    out = S.sync_once(db, snap, csv_path=day2, file_date_override="2026-12-15", allow_small=True, notices_path=notices)
    assert out["active_notices"] == 2
    assert b in seen[0][0]
    ids, status = active()
    rows, hist = archived()
    assert ids == {a, c} and rows == {b}
    assert status["source_sha256"] == hist["source_sha256"] and status["notices"] == 2
    assert status["archive_loaded_stamp"][0] == json.dumps(hist["loaded_at"])
    assert status["active_overview_rollup"]["source_sha256"] == hist["source_sha256"]
    assert not {"loading_started_at", "load_incomplete", "archive_loading_started_at"} & set(status)
    assert sqlite3.connect(notices).execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'copy_status'").fetchone()[0] == 0

    # The same file again: nothing is loaded, the copy is confirmed, and a stamp lost to a crash is put back.
    checked, inode = notices.with_suffix(".checked"), notices.stat().st_ino
    checked.unlink()
    con = sqlite3.connect(notices)
    con.execute("UPDATE load_status SET value = '[null,null]' WHERE key = 'archive_loaded_stamp'")
    con.commit()
    con.close()
    out = S.sync_once(db, snap, csv_path=day2, file_date_override="2026-12-15", allow_small=True, notices_path=notices)
    assert out["skipped"] == "source unchanged" and checked.exists() and notices.stat().st_ino == inode
    assert active()[1]["archive_loaded_stamp"][0] == json.dumps(hist["loaded_at"])

    # A run that stopped between the archive's commit and the swap: the same file is loaded again.
    con = sqlite3.connect(notices)
    con.execute("UPDATE load_status SET value = '\"old\"' WHERE key = 'source_sha256'")
    con.execute("DELETE FROM opportunities WHERE notice_id = ?", (c,))
    con.commit()
    con.close()
    assert "skipped" not in S.sync_once(db, snap, csv_path=day2, file_date_override="2026-12-15", allow_small=True, notices_path=notices)
    assert active()[0] == {a, c} and archived()[0] == {b}
