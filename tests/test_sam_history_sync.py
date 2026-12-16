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
            # Cross-column match: different department, but office contains "DEPT OF DEFENSE" -> agencyPredicate MUST include it!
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

        # Exact agencyPredicate parity: DoD matches rows 1, 2 (department) + row 4 (office), excluding row 3 (is_latest=0)
        dod = rollups["DEPT OF DEFENSE"]
        assert dod["total"] == 3
        assert {r["value"]: r["count"] for r in dod["agency"]} == {
            "DEPT OF DEFENSE": 2,
            "GENERAL SERVICES ADMINISTRATION": 1,
        }
        assert {r["value"]: r["count"] for r in dod["naics"]} == {"541512": 2, "541511": 1}
        assert {r["value"]: r["count"] for r in dod["notice_type"]} == {"Solicitation": 2, "Award Notice": 1}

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


