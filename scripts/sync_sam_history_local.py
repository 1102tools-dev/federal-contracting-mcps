"""Build and incrementally sync SAM.gov's unified 6-year SQLite archive on origin-host.

Reuses load_sam_opportunities.py for CSV parsing, Windows-1252/UTF-8 mojibake
repair, version_key/is_latest ranking, Silent Edits (opportunity_changes) diffs,
Explorer rollups, and active D1 load_status mirror payloads so there is zero
logic drift between active D1 and the local 6-year archive.

Modes:
  --bootstrap   Build sam-history.sqlite + active-snapshot.sqlite from GSA
                FY2021-FY2027 CSVs + daily ContractOpportunitiesFullCSV.csv
                (optionally pulling recent daily-archived rows & changes from D1).
  --sync        Run every 2 hours on origin-host: HEAD-check SAM.gov CSV, diff
                against local active-snapshot.sqlite, record Silent Edits,
                archive removed/expired notices, prune past rolling 6-year
                cutoff (keeping notices archived within the past year), rebuild
                rollups, and mirror 6 compact keys into active D1 load_status.
                With --notices, the same downloaded file also updates the active notices this server
                answers from (sam-notices.sqlite), swapped in as the archive commits, so the two never
                come from different files. D1 loads the file on its own (sam-opportunities-load.yml):
                it is the backup, and must stay fresh while this server is off.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import load_sam_opportunities as L  # noqa: E402

ACCOUNT_ID_DEFAULT = "846d3e41e48446abcd3570c0959f9fb5"
ACTIVE_D1_ID = "8875076f-cbb2-4ce8-9ea1-b152323fbbb0"
HISTORY_D1_ID = "46a77fae-c76d-49cb-83fb-67208c6b448d"
UNIFIED_RETENTION_YEARS = 6
CHANGES_RETENTION_YEARS = 6
RECENT_ARCHIVE_YEARS = 1

FY_ARCHIVE_FILES = [
    "FY2027_archived_opportunities.csv",
    "FY2026_archived_opportunities.csv",
    "FY2025_archived_opportunities.csv",
    "FY2024_archived_opportunities.csv",
    "FY2023_archived_opportunities.csv",
    "FY2022_archived_opportunities.csv",
    "FY2021_archived_opportunities.csv",
]

ARCHIVED_COLUMNS = [*L.FIELDS, "archived_on", "source_file", "row_hash"]
ACTIVE_COLUMNS = [*L.FIELDS, "row_hash"]

ARCH_DEADLINE_INDEX_NAME = "arch_deadline_posted"
ARCH_DEADLINE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS arch_deadline_posted "
    "ON archived_opportunities(is_latest, substr(response_deadline, 1, 10), posted_date DESC, posted_at DESC, "
    "notice_id ASC, department, notice_type, set_aside_code, naics_code, sub_tier, office, psc_code, pop_state, office_state)"
)
ARCH_DEPT_INDEX_NAME = "arch_dept_posted"
ARCH_DEPT_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS arch_dept_posted "
    "ON archived_opportunities(is_latest, department, posted_date DESC, posted_at DESC, "
    "notice_id ASC, notice_type, set_aside_code, naics_code, psc_code, office_state, pop_state, sub_tier, office)"
)
ARCH_RID_FACETS_INDEX_NAME = "arch_rid_facets"
ARCH_RID_FACETS_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS arch_rid_facets "
    "ON archived_opportunities(rowid, is_latest, posted_date, posted_at, notice_id, notice_type, "
    "set_aside_code, naics_code, psc_code, office_state, pop_state, department, sub_tier, office, response_deadline)"
)
ARCH_STATE_INDEX_NAME = "arch_state_posted"
ARCH_STATE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS arch_state_posted "
    "ON archived_opportunities(is_latest, office_state, posted_date DESC, posted_at DESC, "
    "notice_id ASC, department, notice_type, set_aside_code, naics_code, pop_state, psc_code)"
)
ARCH_SUBTIER_INDEX_NAME = "arch_subtier_posted"
ARCH_SUBTIER_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS arch_subtier_posted "
    "ON archived_opportunities(is_latest, sub_tier, posted_date DESC, posted_at DESC, "
    "notice_id ASC, department, office, notice_type, set_aside_code, naics_code, psc_code, office_state, pop_state)"
)
ARCH_POP_STATE_INDEX_NAME = "arch_pop_state_posted"
ARCH_POP_STATE_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS arch_pop_state_posted "
    "ON archived_opportunities(is_latest, pop_state, posted_date DESC, posted_at DESC, "
    "notice_id ASC, department, notice_type, set_aside_code, naics_code, psc_code, office_state)"
)
ARCH_PSC_INDEX_NAME = "arch_psc_posted"
ARCH_PSC_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS arch_psc_posted "
    "ON archived_opportunities(is_latest, psc_code, posted_date DESC, posted_at DESC, "
    "notice_id ASC, department, notice_type, set_aside_code, naics_code, office_state, pop_state)"
)
ARCH_POSTED_FACETS_INDEX_NAME = "arch_posted_facets"
ARCH_POSTED_FACETS_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS arch_posted_facets "
    "ON archived_opportunities(is_latest, posted_date DESC, posted_at DESC, "
    "notice_id ASC, department, notice_type, set_aside_code, naics_code, psc_code, office_state, pop_state)"
)
CHG_DETECTED_INDEX_NAME = "chg_detected"
CHG_DETECTED_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS chg_detected "
    "ON opportunity_changes(detected_date DESC, id DESC, naics_code, department, sub_tier, office)"
)
CHG_DEPT_INDEX_NAME = "chg_dept_detected"
CHG_DEPT_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS chg_dept_detected "
    "ON opportunity_changes(department, detected_date DESC, id DESC, naics_code, sub_tier, office)"
)
CHG_SUBTIER_INDEX_NAME = "chg_subtier_detected"
CHG_SUBTIER_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS chg_subtier_detected "
    "ON opportunity_changes(sub_tier, detected_date DESC, id DESC, naics_code, department, office)"
)
CHG_FTS_COVER_INDEX_NAME = "chg_fts_cover"
CHG_FTS_COVER_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS chg_fts_cover "
    "ON opportunity_changes(id, detected_date DESC, department, sub_tier, office, naics_code)"
)
CHANGES_FTS_SQL = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS opportunity_changes_fts USING fts5("
    "notice_id, solicitation_number, department, sub_tier, office, naics_code, "
    "changed_fields, old_values, new_values, description_diff, "
    "content='opportunity_changes', content_rowid='id', tokenize='porter unicode61')"
)
CHANGES_TRIGGER_SQLS = (
    "CREATE TRIGGER IF NOT EXISTS chg_fts_insert AFTER INSERT ON opportunity_changes BEGIN "
    "INSERT INTO opportunity_changes_fts(rowid, notice_id, solicitation_number, department, sub_tier, office, naics_code, "
    "changed_fields, old_values, new_values, description_diff) "
    "VALUES (new.id, new.notice_id, new.solicitation_number, new.department, new.sub_tier, new.office, new.naics_code, "
    "new.changed_fields, new.old_values, new.new_values, new.description_diff); END;",
    "CREATE TRIGGER IF NOT EXISTS chg_fts_delete AFTER DELETE ON opportunity_changes BEGIN "
    "INSERT INTO opportunity_changes_fts(opportunity_changes_fts, rowid, notice_id, solicitation_number, "
    "department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff) "
    "VALUES ('delete', old.id, old.notice_id, old.solicitation_number, old.department, old.sub_tier, old.office, old.naics_code, "
    "old.changed_fields, old.old_values, old.new_values, old.description_diff); END;",
    "CREATE TRIGGER IF NOT EXISTS chg_fts_update AFTER UPDATE ON opportunity_changes BEGIN "
    "INSERT INTO opportunity_changes_fts(opportunity_changes_fts, rowid, notice_id, solicitation_number, "
    "department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff) "
    "VALUES ('delete', old.id, old.notice_id, old.solicitation_number, old.department, old.sub_tier, old.office, old.naics_code, "
    "old.changed_fields, old.old_values, old.new_values, old.description_diff); "
    "INSERT INTO opportunity_changes_fts(rowid, notice_id, solicitation_number, department, sub_tier, office, naics_code, "
    "changed_fields, old_values, new_values, description_diff) "
    "VALUES (new.id, new.notice_id, new.solicitation_number, new.department, new.sub_tier, new.office, new.naics_code, "
    "new.changed_fields, new.old_values, new.new_values, new.description_diff); END;",
)
AGENCY_ROLLUP_LIMIT = 15
AGENCY_ROLLUP_MAX_BYTES = 80_000


def changes_schema_needs_upgrade(con: sqlite3.Connection) -> bool:
    """True if opportunity_changes is missing sub_tier/office columns, updated FTS5, or covering indexes."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(opportunity_changes)").fetchall()}
    if "sub_tier" not in cols or "office" not in cols:
        return True
    fts_row = con.execute(
        "SELECT COALESCE(sql, '') FROM sqlite_master WHERE type = 'table' AND name = 'opportunity_changes_fts'"
    ).fetchone()
    if not fts_row or "sub_tier" not in fts_row[0] or "office" not in fts_row[0]:
        return True
    idx_rows = dict(
        con.execute(
            "SELECT name, COALESCE(sql, '') FROM sqlite_master WHERE type = 'index' AND name IN (?, ?)",
            (CHG_DETECTED_INDEX_NAME, CHG_FTS_COVER_INDEX_NAME),
        ).fetchall()
    )
    if "sub_tier" not in idx_rows.get(CHG_DETECTED_INDEX_NAME, "") or "office" not in idx_rows.get(CHG_DETECTED_INDEX_NAME, ""):
        return True
    if "sub_tier" not in idx_rows.get(CHG_FTS_COVER_INDEX_NAME, "") or "office" not in idx_rows.get(CHG_FTS_COVER_INDEX_NAME, ""):
        return True
    return False


def ensure_changes_schema(con: sqlite3.Connection, *, rebuild_fts: bool = True) -> bool:
    """Idempotently migrate opportunity_changes columns, FTS5 table/triggers, and covering indexes."""
    if not changes_schema_needs_upgrade(con):
        return False
    started_tx = False
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        cols = {r[1] for r in con.execute("PRAGMA table_info(opportunity_changes)").fetchall()}
        if "sub_tier" not in cols:
            con.execute("ALTER TABLE opportunity_changes ADD COLUMN sub_tier TEXT")
        if "office" not in cols:
            con.execute("ALTER TABLE opportunity_changes ADD COLUMN office TEXT")

        fts_row = con.execute(
            "SELECT COALESCE(sql, '') FROM sqlite_master WHERE type = 'table' AND name = 'opportunity_changes_fts'"
        ).fetchone()
        if not fts_row or "sub_tier" not in fts_row[0] or "office" not in fts_row[0]:
            con.execute("DROP TRIGGER IF EXISTS chg_fts_insert")
            con.execute("DROP TRIGGER IF EXISTS chg_fts_delete")
            con.execute("DROP TRIGGER IF EXISTS chg_fts_update")
            con.execute("DROP TABLE IF EXISTS opportunity_changes_fts")
            con.execute(CHANGES_FTS_SQL)
            for trig_sql in CHANGES_TRIGGER_SQLS:
                con.execute(trig_sql)
            if rebuild_fts:
                con.execute("INSERT INTO opportunity_changes_fts(opportunity_changes_fts) VALUES('rebuild')")

        idx_rows = dict(
            con.execute(
                "SELECT name, COALESCE(sql, '') FROM sqlite_master WHERE type = 'index' AND name IN (?, ?)",
                (CHG_DETECTED_INDEX_NAME, CHG_FTS_COVER_INDEX_NAME),
            ).fetchall()
        )
        if "sub_tier" not in idx_rows.get(CHG_DETECTED_INDEX_NAME, "") or "office" not in idx_rows.get(CHG_DETECTED_INDEX_NAME, ""):
            con.execute(f"DROP INDEX IF EXISTS {CHG_DETECTED_INDEX_NAME}")
            con.execute(CHG_DETECTED_INDEX_SQL)
        if "sub_tier" not in idx_rows.get(CHG_FTS_COVER_INDEX_NAME, "") or "office" not in idx_rows.get(CHG_FTS_COVER_INDEX_NAME, ""):
            con.execute(f"DROP INDEX IF EXISTS {CHG_FTS_COVER_INDEX_NAME}")
            con.execute(CHG_FTS_COVER_INDEX_SQL)

        if started_tx:
            con.execute("COMMIT")
    except Exception:
        if started_tx:
            con.execute("ROLLBACK")
        raise
    return True


def archive_indexes_need_upgrade(con: sqlite3.Connection) -> list[tuple[str, str]]:
    """Return [(index_name, create_sql), ...] for required archive indexes that are missing or outdated."""
    specs = (
        (ARCH_DEADLINE_INDEX_NAME, "sub_tier", ARCH_DEADLINE_INDEX_SQL),
        (ARCH_RID_FACETS_INDEX_NAME, "response_deadline", ARCH_RID_FACETS_INDEX_SQL),
        (ARCH_DEPT_INDEX_NAME, "sub_tier", ARCH_DEPT_INDEX_SQL),
        (ARCH_STATE_INDEX_NAME, "psc_code", ARCH_STATE_INDEX_SQL),
        (ARCH_SUBTIER_INDEX_NAME, "office", ARCH_SUBTIER_INDEX_SQL),
        (ARCH_POP_STATE_INDEX_NAME, "pop_state", ARCH_POP_STATE_INDEX_SQL),
        (ARCH_PSC_INDEX_NAME, "psc_code", ARCH_PSC_INDEX_SQL),
        (ARCH_POSTED_FACETS_INDEX_NAME, "posted_date", ARCH_POSTED_FACETS_INDEX_SQL),
        (CHG_DEPT_INDEX_NAME, "office", CHG_DEPT_INDEX_SQL),
        (CHG_SUBTIER_INDEX_NAME, "sub_tier", CHG_SUBTIER_INDEX_SQL),
    )
    names = tuple(name for name, _, _ in specs)
    placeholders = ", ".join("?" for _ in names)
    rows = dict(
        con.execute(
            f"SELECT name, COALESCE(sql, '') FROM sqlite_master WHERE type = 'index' AND name IN ({placeholders})",
            names,
        ).fetchall()
    )
    to_rebuild: list[tuple[str, str]] = []
    for name, required_token, create_sql in specs:
        existing_sql = rows.get(name, "")
        if not existing_sql or required_token not in existing_sql:
            to_rebuild.append((name, create_sql))
    return to_rebuild


def ensure_archive_indexes(con: sqlite3.Connection) -> bool:
    """Atomically create or upgrade required archive & changes covering indexes. Returns True if any changed."""
    to_rebuild = archive_indexes_need_upgrade(con)
    if not to_rebuild:
        return False
    started_tx = False
    if not con.in_transaction:
        con.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        for name, create_sql in to_rebuild:
            con.execute(f"DROP INDEX IF EXISTS {name}")
            con.execute(create_sql)
        if started_tx:
            con.execute("COMMIT")
    except Exception:
        if started_tx:
            con.execute("ROLLBACK")
        raise
    return True


def warm_archive_cache(con: sqlite3.Connection) -> None:
    """Touch hot covering indexes and FTS docsize B-tree after daily sync so OS page cache stays warm."""
    for sql in (
        "SELECT count(*) FROM archived_opportunities INDEXED BY arch_rid_facets",
        "SELECT count(*) FROM archived_opportunities INDEXED BY arch_dept_posted",
        "SELECT count(*) FROM archived_opportunities INDEXED BY arch_deadline_posted",
        "SELECT count(*) FROM archived_opportunities INDEXED BY arch_subtier_posted",
        "SELECT count(*) FROM archived_opportunities INDEXED BY arch_posted_facets",
        "SELECT count(*) FROM archived_opportunities_fts_docsize",
        "SELECT count(*) FROM opportunity_changes INDEXED BY chg_dept_detected",
        "SELECT count(*) FROM opportunity_changes INDEXED BY chg_subtier_detected",
        "PRAGMA optimize",
    ):
        try:
            con.execute(sql).fetchall()
        except sqlite3.OperationalError:
            pass


# Mirrors CANONICAL_DEPARTMENTS / CANONICAL_SUB_TIERS in deploy/sam-gov/src/tools.ts
# (tests/test_sam_history_sync.py asserts the sets stay identical). The Worker answers
# these with exact `department = ?` / `sub_tier = ?`, so mirrored rollups must too.
CANONICAL_DEPARTMENTS = frozenset({
    "DEPT OF DEFENSE",
    "VETERANS AFFAIRS, DEPARTMENT OF",
    "INTERIOR, DEPARTMENT OF THE",
    "HOMELAND SECURITY, DEPARTMENT OF",
    "AGRICULTURE, DEPARTMENT OF",
    "HEALTH AND HUMAN SERVICES, DEPARTMENT OF",
    "JUSTICE, DEPARTMENT OF",
    "GENERAL SERVICES ADMINISTRATION",
    "STATE, DEPARTMENT OF",
    "COMMERCE, DEPARTMENT OF",
    "ENERGY, DEPARTMENT OF",
    "NATIONAL AERONAUTICS AND SPACE ADMINISTRATION",
    "TRANSPORTATION, DEPARTMENT OF",
    "ENVIRONMENTAL PROTECTION AGENCY",
    "TREASURY, DEPARTMENT OF THE",
    "AGENCY FOR INTERNATIONAL DEVELOPMENT",
    "UNITED STATES GOVERNMENT PUBLISHING OFFICE",
    "POSTAL SERVICE",
    "LABOR, DEPARTMENT OF",
    "SOCIAL SECURITY ADMINISTRATION",
    "HOUSING AND URBAN DEVELOPMENT, DEPARTMENT OF",
    "EDUCATION, DEPARTMENT OF",
    "NUCLEAR REGULATORY COMMISSION",
    "SECURITIES AND EXCHANGE COMMISSION",
    "NATIONAL SCIENCE FOUNDATION",
    "FEDERAL COMMUNICATIONS COMMISSION",
    "OFFICE OF PERSONNEL MANAGEMENT",
    "SMALL BUSINESS ADMINISTRATION",
})
CANONICAL_SUB_TIERS = frozenset({
    "DEPT OF THE ARMY",
    "DEFENSE LOGISTICS AGENCY",
    "DEPT OF THE NAVY",
    "DEPT OF THE AIR FORCE",
    "US COAST GUARD",
    "FEDERAL PRISON SYSTEM / BUREAU OF PRISONS",
    "INDIAN HEALTH SERVICE",
    "NATIONAL INSTITUTES OF HEALTH",
    "NATIONAL OCEANIC AND ATMOSPHERIC ADMINISTRATION",
    "US GEOLOGICAL SURVEY",
    "DEFENSE INFORMATION SYSTEMS AGENCY (DISA)",
    "NATIONAL INSTITUTE OF STANDARDS AND TECHNOLOGY",
    "DEFENSE HEALTH AGENCY (DHA)",
    "CENTERS FOR DISEASE CONTROL AND PREVENTION",
    "US CUSTOMS AND BORDER PROTECTION",
    "FOOD AND DRUG ADMINISTRATION",
    "FEDERAL EMERGENCY MANAGEMENT AGENCY",
    "FEDERAL BUREAU OF INVESTIGATION",
    "DEFENSE ADVANCED RESEARCH PROJECTS AGENCY  (DARPA)",
    "US IMMIGRATION AND CUSTOMS ENFORCEMENT",
    "INTERNAL REVENUE SERVICE",
    "TRANSPORTATION SECURITY ADMINISTRATION",
    "CENTERS FOR MEDICARE AND MEDICAID SERVICES",
})


def agency_predicate(agency: str) -> tuple[str, list[str]]:
    """Match deploy/sam-gov/src/tools.ts agencyPredicate() (unescaped form) for a full agency name.

    Canonical departments use exact `department = ?` and canonical sub-tiers exact
    `sub_tier = ?`, exactly as the Worker's live path; anything else is a 3-column LIKE
    (or instr for patterns over D1's 50-byte LIKE limit).
    """
    upper = agency.strip().upper()
    if upper in CANONICAL_DEPARTMENTS:
        return "department = ?", [upper]
    if upper in CANONICAL_SUB_TIERS:
        return "sub_tier = ?", [upper]
    # % and _ match literally (ESCAPE '\'), exactly as the Worker's agencyPredicate.
    text = agency.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    like = f"%{text}%"
    cols = ("department", "sub_tier", "office")
    if len(like.encode("utf-8")) <= 50:
        sql = "(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in cols) + ")"
        return sql, [like, like, like]
    needle = agency.lower()
    sql = "(" + " OR ".join(f"instr(lower({c}), ?) > 0" for c in cols) + ")"
    return sql, [needle, needle, needle]


def build_agency_rollups(
    conn: sqlite3.Connection,
    overview_rollup: dict[str, Any] | None = None,
    *,
    limit: int = AGENCY_ROLLUP_LIMIT,
    max_bytes: int = AGENCY_ROLLUP_MAX_BYTES,
) -> dict[str, dict[str, Any]]:
    """Pre-compute Explorer ArchiveRollup slices for top departments, staying safely under D1's 100 KB value cap."""
    agencies: list[str] = []
    if isinstance(overview_rollup, dict):
        raw_list = overview_rollup.get("agency") or overview_rollup.get("by_agency") or []
        for item in raw_list:
            val = item.get("value") if isinstance(item, dict) else None
            if isinstance(val, str) and val.strip():
                agencies.append(val.strip())
                if len(agencies) >= limit:
                    break
    else:
        rows = conn.execute(
            "SELECT department AS value, COUNT(*) AS count "
            "FROM archived_opportunities "
            "WHERE is_latest = 1 AND department IS NOT NULL AND department != '' "
            "GROUP BY department ORDER BY count DESC, department ASC LIMIT ?",
            (limit,),
        ).fetchall()
        agencies = [str(r[0]).strip() for r in rows if r[0] and str(r[0]).strip()]

    has_arch_facets = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'arch_facets'"
        ).fetchone()
    )
    from_clause = (
        "archived_opportunities INDEXED BY arch_facets"
        if has_arch_facets
        else "archived_opportunities"
    )
    caps = L.SHALLOW_CAPS
    out: dict[str, dict[str, Any]] = {}
    for dept in agencies:
        key = dept.strip().upper()
        if not key or key in out:
            continue
        pred_sql, pred_params = agency_predicate(dept)
        sql = (
            f"WITH m AS MATERIALIZED ("
            f"  SELECT substr(posted_date, 1, 7) AS ym, department AS dep, notice_type AS nt, "
            f"         set_aside_code AS sa, naics_code AS na "
            f"  FROM {from_clause} "
            f"  WHERE is_latest = 1 AND {pred_sql}"
            f") "
            f"SELECT 'tot' AS k, '' AS value, COUNT(*) AS count FROM m "
            f"UNION ALL "
            f"SELECT * FROM (SELECT 'tl' AS k, ym AS value, COUNT(*) AS count FROM m WHERE ym IS NOT NULL GROUP BY ym ORDER BY ym DESC LIMIT 80) "
            f"UNION ALL "
            f"SELECT * FROM (SELECT 'ag' AS k, dep AS value, COUNT(*) AS count FROM m GROUP BY dep ORDER BY count DESC, dep ASC LIMIT {caps['agency']}) "
            f"UNION ALL "
            f"SELECT * FROM (SELECT 'nt' AS k, nt AS value, COUNT(*) AS count FROM m GROUP BY nt ORDER BY count DESC, nt ASC LIMIT {caps['notice_type']}) "
            f"UNION ALL "
            f"SELECT * FROM (SELECT 'sa' AS k, sa AS value, COUNT(*) AS count FROM m GROUP BY sa ORDER BY count DESC, sa ASC LIMIT {caps['set_aside']}) "
            f"UNION ALL "
            f"SELECT * FROM (SELECT 'na' AS k, na AS value, COUNT(*) AS count FROM m WHERE na IS NOT NULL AND na != '' GROUP BY na ORDER BY count DESC, na ASC LIMIT {caps['naics']}) "
            f"UNION ALL "
            f"SELECT 'na_dist' AS k, '' AS value, COUNT(DISTINCT CASE WHEN na IS NOT NULL AND na != '' THEN na END) AS count FROM m "
            f"UNION ALL "
            f"SELECT 'na_null' AS k, '' AS value, COALESCE(SUM(CASE WHEN na IS NULL OR na = '' THEN 1 ELSE 0 END), 0) AS count FROM m"
        )
        buckets: dict[str, list[dict[str, Any]]] = {"tl": [], "ag": [], "nt": [], "sa": [], "na": []}
        total = 0
        naics_distinct = 0
        naics_null_count = 0
        for k, val, cnt in conn.execute(sql, pred_params).fetchall():
            n = int(cnt or 0)
            if k == "tot":
                total = n
            elif k == "na_dist":
                naics_distinct = n
            elif k == "na_null":
                naics_null_count = n
            elif k in buckets:
                buckets[k].append({"value": val, "count": n})
        rollup = {
            "total": total,
            "timeline": buckets["tl"],
            "agency": buckets["ag"],
            "notice_type": buckets["nt"],
            "set_aside": buckets["sa"],
            "naics": buckets["na"],
            "naics_distinct": naics_distinct,
            "naics_null_count": naics_null_count,
        }
        candidate = {**out, key: rollup}
        encoded = json.dumps(candidate, separators=(",", ":")).encode("utf-8")
        if len(encoded) >= max_bytes:
            break
        out[key] = rollup
    return out


SUMMARY_ROLLUP_DIMENSIONS: tuple[tuple[str, str], ...] = (
    ("sub_tier", "sub_tier"),
    ("office", "office"),
    ("naics", "naics_code"),
    ("psc", "psc_code"),
    ("place_of_performance_state", "pop_state"),
    ("office_state", "office_state"),
)
# Must equal NO_RESPONSE_TYPES in deploy/sam-gov/src/tools.ts (asserted by tests):
# nr_total feeds the Worker's "N of the T matches are award notices or justifications" note.
NO_RESPONSE_TYPES = frozenset({
    "Award Notice",
    "Justification",
    "Justification and Approval (J&A)",
})


def build_summary_rollups(
    conn: sqlite3.Connection,
    overview_rollup: dict[str, Any] | None = None,
    *,
    top_limit: int = 120,
) -> dict[str, Any]:
    """Pre-compute the 6 unfiltered summarize_opportunities dimensions not covered by overview_rollup."""
    has_arch_facets = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'arch_facets'"
        ).fetchone()
    )
    from_clause = (
        "archived_opportunities INDEXED BY arch_facets"
        if has_arch_facets
        else "archived_opportunities"
    )
    dimensions: dict[str, dict[str, Any]] = {}
    total = int(overview_rollup.get("total") or 0) if isinstance(overview_rollup, dict) else 0
    for dim_name, col in SUMMARY_ROLLUP_DIMENSIONS:
        rows = conn.execute(
            f"SELECT {col} AS value, COUNT(*) AS count "
            f"FROM {from_clause} WHERE is_latest = 1 "
            f"GROUP BY value ORDER BY count DESC, value ASC"
        ).fetchall()
        dim_total = sum(int(cnt or 0) for _, cnt in rows)
        if total == 0 and dim_total > 0:
            total = dim_total
        null_count = sum(int(cnt or 0) for val, cnt in rows if val is None)
        dimensions[dim_name] = {
            "distinct": len(rows),
            "null_count": null_count,
            "top": [{"value": val, "count": int(cnt or 0)} for val, cnt in rows[:top_limit]],
        }
    if isinstance(overview_rollup, dict) and isinstance(overview_rollup.get("notice_type"), list):
        nr_total = sum(
            int(r.get("count") or 0)
            for r in overview_rollup["notice_type"]
            if str(r.get("value") or "") in NO_RESPONSE_TYPES
        )
    else:
        placeholders = ", ".join("?" for _ in NO_RESPONSE_TYPES)
        nr_row = conn.execute(
            f"SELECT COUNT(*) FROM {from_clause} WHERE is_latest = 1 AND notice_type IN ({placeholders})",
            tuple(NO_RESPONSE_TYPES),
        ).fetchone()
        nr_total = int(nr_row[0] or 0) if nr_row else 0
    return {
        "total": total,
        "nr_total": nr_total,
        "dimensions": dimensions,
    }


def build_mirror_payload(hist_status: dict[str, Any], top50: list[dict[str, Any]]) -> dict[str, Any]:
    """Build active D1 load_status mirror payload including top-agency and summary archive rollups."""
    payload = L.build_active_archive_mirror(hist_status, None, top50)
    agency_rollups = hist_status.get("explorer_agency_rollups")
    if isinstance(agency_rollups, dict) and agency_rollups:
        payload["archive_explorer_agency_rollups"] = agency_rollups
    summary_rollups = hist_status.get("explorer_summary_rollups")
    if isinstance(summary_rollups, dict) and summary_rollups:
        payload["archive_explorer_summary_rollups"] = summary_rollups
    return payload


def find_history_schema() -> Path:
    for candidate in (
        SCRIPT_DIR / "history-schema.sql",
        SCRIPT_DIR.parent / "deploy/sam-gov/history-schema.sql",
    ):
        if candidate.exists():
            return candidate
    raise FileNotFoundError("Cannot locate history-schema.sql")


def split_history_schema(schema_text: str) -> tuple[str, list[str]]:
    """Split history-schema.sql into (base_tables_sql, post_load_statements)."""
    idx_marker = "CREATE INDEX IF NOT EXISTS arch_solicitation"
    chg_marker = "CREATE TABLE IF NOT EXISTS opportunity_changes"
    fts_marker = "CREATE VIRTUAL TABLE IF NOT EXISTS archived_opportunities_fts"
    status_marker = "CREATE TABLE IF NOT EXISTS history_status"

    base_arch = schema_text[:schema_text.index(idx_marker)]
    arch_indexes = schema_text[schema_text.index(idx_marker):schema_text.index(fts_marker)]
    arch_fts_and_trigs = schema_text[schema_text.index(fts_marker):schema_text.index(chg_marker)]
    tail_tables = schema_text[schema_text.index(chg_marker):schema_text.index(status_marker)]
    status_table = schema_text[schema_text.index(status_marker):]

    base_sql = base_arch + "\n" + tail_tables + "\n" + status_table
    post_sql = [arch_indexes, arch_fts_and_trigs]
    return base_sql, post_sql


def within_unified_retention(row: dict[str, Any], file_date: str, archived_on: str | None = None) -> bool:
    """Keep notices posted within 6 years OR archived within the past 1 year."""
    cutoff_6yr = L.years_ago(file_date, UNIFIED_RETENTION_YEARS)
    cutoff_1yr = L.years_ago(file_date, RECENT_ARCHIVE_YEARS)
    pd = row.get("posted_date")
    if pd and pd >= cutoff_6yr:
        return True
    eff_arch = archived_on or row.get("archive_date")
    if eff_arch and cutoff_1yr <= eff_arch <= file_date:
        return True
    return False


def compute_archived_on(row: dict[str, Any], file_date: str) -> str:
    ad = row.get("archive_date")
    pd = row.get("posted_date")
    if ad and ad <= file_date:
        return ad
    return pd or file_date


def iter_csv_rows(path: Path):
    csv.field_size_limit(sys.maxsize)
    with path.open("r", encoding="latin-1", newline="") as f:
        first = f.read(3)
        if first != "\xef\xbb\xbf":
            f.seek(0)
        reader = csv.DictReader(f)
        if reader.fieldnames != list(L.COLUMNS):
            raise SystemExit(f"{path.name} changed columns: {reader.fieldnames}")
        for source in reader:
            if not source.get("NoticeId"):
                continue
            yield source


class LocalSqlite:
    """Thin adapter exposing load_sam_opportunities' .query(sql) contract on a local connection."""

    target = "local"

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def query(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[dict[str, Any]]:
        cur = self.conn.execute(sql, params)
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        cur.close()
        return rows


def ensure_db_permissions(db_path: Path) -> None:
    """Keep sam-history.sqlite world-readable (0644) for the :ro non-root container."""
    if db_path.exists():
        try:
            os.chmod(db_path, 0o644)
        except OSError:
            pass


def init_snapshot_db(snap_path: Path) -> sqlite3.Connection:
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(snap_path)
    con.execute("PRAGMA journal_mode = WAL;")
    con.execute("PRAGMA synchronous = NORMAL;")
    col_defs = ", ".join(
        f"{c} REAL" if c == "award_amount"
        else f"{c} INTEGER NOT NULL DEFAULT 1" if c == "is_latest"
        else f"{c} TEXT PRIMARY KEY" if c == "notice_id"
        else f"{c} TEXT"
        for c in ACTIVE_COLUMNS
    )
    con.execute(f"CREATE TABLE IF NOT EXISTS active_snapshot ({col_defs})")
    con.execute("CREATE TABLE IF NOT EXISTS snapshot_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.commit()
    return con


def read_snapshot_meta(snap_path: Path) -> dict[str, str]:
    if not snap_path.exists():
        return {}
    con = sqlite3.connect(snap_path)
    try:
        return dict(con.execute("SELECT key, value FROM snapshot_meta").fetchall())
    except sqlite3.Error:
        return {}
    finally:
        con.close()


def set_snapshot_meta(snap_path: Path, key: str, value: str) -> None:
    if not snap_path.exists():
        return
    con = sqlite3.connect(snap_path)
    try:
        with con:
            con.execute("INSERT OR REPLACE INTO snapshot_meta (key, value) VALUES (?, ?)", (key, value))
    finally:
        con.close()


def write_snapshot_rows(
    snap_path: Path,
    active_rows: dict[str, dict[str, Any]],
    file_date: str,
    source_sha: str,
    extra_meta: dict[str, str] | None = None,
) -> None:
    tmp_path = snap_path.with_name(f".{snap_path.name}.tmp")
    for sfx in ("", "-wal", "-shm"):
        p = Path(f"{tmp_path}{sfx}")
        if p.exists():
            p.unlink()
    con = init_snapshot_db(tmp_path)
    con.execute("PRAGMA journal_mode = DELETE;")
    con.execute("PRAGMA synchronous = OFF;")
    sql = f"INSERT INTO active_snapshot ({', '.join(ACTIVE_COLUMNS)}) VALUES ({', '.join('?' for _ in ACTIVE_COLUMNS)})"
    meta_rows = [("file_date", file_date), ("source_sha256", source_sha), ("updated_at", L.utc_now())]
    if extra_meta:
        meta_rows.extend(extra_meta.items())
    with con:
        con.executemany(sql, ([r.get(c) for c in ACTIVE_COLUMNS] for r in active_rows.values()))
        con.executemany("INSERT OR REPLACE INTO snapshot_meta (key, value) VALUES (?, ?)", meta_rows)
    con.close()
    tmp_path.replace(snap_path)


def read_snapshot_hashes(snap_path: Path) -> dict[str, str]:
    if not snap_path.exists():
        return {}
    con = sqlite3.connect(snap_path)
    try:
        return dict(con.execute("SELECT notice_id, row_hash FROM active_snapshot").fetchall())
    finally:
        con.close()


def read_snapshot_latest_by_group(snap_path: Path) -> dict[tuple[Any, ...], str]:
    """Map change_group_key(row) -> newest notice_id for yesterday's is_latest=1 active notices."""
    if not snap_path.exists():
        return {}
    con = sqlite3.connect(snap_path)
    try:
        cols = ("notice_id", "solicitation_number", "department", "sub_tier", "notice_type", "award_number", "awardee", "posted_at")
        best: dict[tuple[Any, ...], tuple[tuple[str, str], str]] = {}
        for raw in con.execute(
            f"SELECT {', '.join(cols)} FROM active_snapshot "
            "WHERE is_latest = 1 AND solicitation_number IS NOT NULL AND TRIM(solicitation_number) != ''"
        ):
            d = dict(zip(cols, raw))
            gkey = L.change_group_key(d)
            if gkey is None:
                continue
            rank = (d.get("posted_at") or "", d["notice_id"])
            if gkey not in best or rank > best[gkey][0]:
                best[gkey] = (rank, d["notice_id"])
        return {k: v[1] for k, v in best.items()}
    finally:
        con.close()


def read_snapshot_rows_by_ids(snap_path: Path, ids: list[str]) -> dict[str, dict[str, Any]]:
    if not ids or not snap_path.exists():
        return {}
    con = sqlite3.connect(snap_path)
    try:
        out: dict[str, dict[str, Any]] = {}
        cols_sql = ", ".join(ACTIVE_COLUMNS)
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            ph = ", ".join("?" for _ in batch)
            cur = con.execute(f"SELECT {cols_sql} FROM active_snapshot WHERE notice_id IN ({ph})", batch)
            for r in cur.fetchall():
                d = dict(zip(ACTIVE_COLUMNS, r))
                out[d["notice_id"]] = d
        return out
    finally:
        con.close()


def d1_rest_query(
    db_id: str,
    sql: str,
    params: list[Any] | None = None,
    *,
    account_id: str | None = None,
    token: str | None = None,
    attempts: int = 3,
) -> list[dict[str, Any]]:
    acct = account_id or os.environ.get("CLOUDFLARE_ACCOUNT_ID") or ACCOUNT_ID_DEFAULT
    tok = token or os.environ.get("CLOUDFLARE_D1_TOKEN") or os.environ.get("CLOUDFLARE_API_TOKEN")
    if not tok:
        raise RuntimeError("Missing CLOUDFLARE_D1_TOKEN / CLOUDFLARE_API_TOKEN")
    url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/d1/database/{db_id}/query"
    payload: dict[str, Any] = {"sql": sql}
    if params is not None:
        payload["params"] = params
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}

    last_err: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not data.get("success"):
                raise RuntimeError(f"D1 API error: {data.get('errors')}")
            return data["result"][0].get("results", [])
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, RuntimeError) as exc:
            last_err = exc
            if attempt >= attempts:
                raise
            time.sleep(2.0 * (2 ** (attempt - 1)))
    raise RuntimeError(f"D1 query failed: {last_err}")


def mirror_archive_status_to_d1(mirror_payload: dict[str, Any], db_id: str = ACTIVE_D1_ID) -> None:
    """Push compact archive rollup & metadata keys into active D1 load_status (1 key per call).

    Writes archive_loaded_stamp LAST so Workers never cache old rollups under the new stamp.
    """
    ordered_keys = [k for k in mirror_payload if k != "archive_loaded_stamp"]
    if "archive_loaded_stamp" in mirror_payload:
        ordered_keys.append("archive_loaded_stamp")
    for key in ordered_keys:
        val_json = json.dumps(mirror_payload[key], separators=(",", ":"))
        d1_rest_query(
            db_id,
            "INSERT INTO load_status (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [key, val_json],
        )
    d1_rest_query(db_id, "DELETE FROM load_status WHERE key = 'archive_loading_started_at'")


def read_notices_status(notices_path: Path) -> dict[str, Any]:
    """The active notices file's source_sha256 and archive_loaded_stamp ({} when there is no file yet)."""
    if not notices_path.exists():
        return {}
    con = sqlite3.connect(f"file:{notices_path}?mode=ro", uri=True)
    try:
        return {k: json.loads(v) for k, v in con.execute(
            "SELECT key, value FROM load_status WHERE key IN ('source_sha256', 'archive_loaded_stamp')")}
    finally:
        con.close()


def stage_notices(notices_path: Path, rows: dict[str, dict[str, Any]], skipped: int, source_sha: str, file_date: str) -> Path:
    """The next version of the active notices file, complete and checked but not yet in use."""
    work = notices_path.with_name("sam-notices.next")
    for leftover in (work, Path(f"{work}-journal")):
        leftover.unlink(missing_ok=True)
    shutil.copyfile(notices_path, work)
    con = sqlite3.connect(work, isolation_level=None)
    try:
        con.execute("PRAGMA synchronous = OFF")  # fsynced below, before it is used
        con.execute("PRAGMA cache_size = -262144")
        con.execute("BEGIN")
        existing = dict(con.execute("SELECT notice_id, row_hash FROM opportunities"))
        statements, counts = L.plan(rows, existing)
        for statement in statements:
            con.execute(statement)
        for statement in L.final_status(LocalSqlite(con), L.load_summary(rows, skipped, counts, source_sha, file_date),
                                        source_sha, rows, file_date):
            con.execute(statement)
        con.execute("DROP TABLE IF EXISTS copy_status")  # from when this file was copied from D1
        con.execute("COMMIT")
        if dict(con.execute("SELECT notice_id, row_hash FROM opportunities")) != {i: r["row_hash"] for i, r in rows.items()}:
            raise RuntimeError("the new active notices file does not match SAM.gov's file")
        con.execute("INSERT INTO opportunities_fts(opportunities_fts, rank) VALUES ('integrity-check', 1)")
        if con.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RuntimeError("the new active notices file failed SQLite's check")
    finally:
        con.close()
    fd = os.open(work, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(work, 0o644)
    return work


def store_archive_status_in_notices(notices_path: Path, payload: dict[str, Any]) -> None:
    """The archive's rollups and stamp, in the active notices' load_status (what D1 gets through the mirror)."""
    con = sqlite3.connect(notices_path, isolation_level=None, timeout=30.0)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.executemany("INSERT INTO load_status (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        [(k, json.dumps(v, separators=(",", ":"))) for k, v in payload.items()])
        con.execute("DELETE FROM load_status WHERE key = 'archive_loading_started_at'")
        con.execute("COMMIT")
    finally:
        con.close()


def confirm_notices(notices_path: Path) -> None:
    """Touches sam-notices.checked: the query server uses the file while this is recent."""
    checked = notices_path.with_suffix(".checked")
    checked.touch()
    os.utime(checked)


def pull_live_d1_daily_delta(
    history_db_id: str = HISTORY_D1_ID,
    tail_window: int = 20_000,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """Pull post-backfill daily-archived rows (at table tail) and opportunity_changes from live D1."""
    arch_cols_sql = ", ".join(ARCHIVED_COLUMNS)
    mx_row = d1_rest_query(history_db_id, "SELECT COALESCE(MAX(rowid), 0) AS mx FROM archived_opportunities")
    max_rid = int(mx_row[0]["mx"]) if mx_row else 0
    last_rid = max(0, max_rid - tail_window)
    delta_rows: list[dict[str, Any]] = []
    while True:
        page = d1_rest_query(
            history_db_id,
            f"SELECT rowid AS _rid, {arch_cols_sql} FROM archived_opportunities "
            f"WHERE rowid > ? AND source_file LIKE 'ContractOpportunitiesFullCSV.csv:%' "
            f"ORDER BY rowid LIMIT 400",
            [last_rid],
        )
        if not page:
            break
        for r in page:
            last_rid = int(r.pop("_rid"))
            delta_rows.append(r)
        if len(page) < 400:
            break

    changes_rows: list[dict[str, Any]] = []
    last_cid = 0
    while True:
        page = d1_rest_query(
            history_db_id,
            "SELECT id, notice_id, solicitation_number, detected_date, detected_at, department, naics_code, "
            "changed_fields, old_values, new_values, description_diff "
            "FROM opportunity_changes WHERE id > ? ORDER BY id LIMIT 500",
            [last_cid],
        )
        if not page:
            break
        for r in page:
            last_cid = int(r["id"])
            changes_rows.append(r)
        if len(page) < 500:
            break

    tracked_since = None
    st = d1_rest_query(history_db_id, "SELECT value FROM history_status WHERE key = 'changes_tracked_since' LIMIT 1")
    if st:
        try:
            tracked_since = json.loads(st[0]["value"])
        except ValueError:
            tracked_since = st[0]["value"]
    return delta_rows, changes_rows, tracked_since


def compute_top50(local_db: LocalSqlite) -> list[dict[str, Any]]:
    return local_db.query(
        "SELECT o.notice_id, o.title, o.solicitation_number, o.notice_type, o.department, o.sub_tier, o.office, "
        "o.posted_date, o.posted_at, o.response_deadline, o.response_deadline_utc, o.archived_on, o.naics_code, o.psc_code, "
        "o.set_aside_code, o.set_aside, o.pop_city, o.pop_state, o.pop_country, "
        "o.office_city, o.office_state, o.award_number, o.award_date, o.award_amount, o.awardee "
        "FROM (SELECT rowid AS _rid FROM archived_opportunities INDEXED BY arch_latest_posted "
        "WHERE is_latest = 1 ORDER BY posted_date DESC, posted_at DESC, notice_id ASC LIMIT 50) top "
        "JOIN archived_opportunities o ON o.rowid = top._rid "
        "ORDER BY o.posted_date DESC, o.posted_at DESC, o.notice_id ASC"
    )


def compute_status_payload(
    con: sqlite3.Connection,
    *,
    file_date: str,
    source_sha: str | None,
    source_last_modified: str | None,
    changes_tracked_since: str,
    last_load: dict[str, Any],
    backfill_sources: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compute history_status rollups + top50 using read-only queries (holds no write lock)."""
    local_db = LocalSqlite(con)
    agg = local_db.query(
        "SELECT COUNT(*) AS n, COALESCE(SUM(is_latest), 0) AS lat, "
        "MIN(posted_date) AS min_p, MAX(posted_date) AS max_p, "
        "(SELECT COUNT(*) FROM opportunity_changes) AS chg FROM archived_opportunities"
    )[0]
    by_type_rows = local_db.query(
        "SELECT COALESCE(notice_type, 'Unknown') AS nt, COUNT(*) AS c "
        "FROM archived_opportunities WHERE is_latest = 1 GROUP BY nt ORDER BY c DESC"
    )
    by_type = {r["nt"]: int(r["c"]) for r in by_type_rows}
    cutoff_6yr = L.years_ago(file_date, UNIFIED_RETENTION_YEARS)
    overview_r = L.overview_rollup(local_db, int(agg["lat"]))
    new_status: dict[str, Any] = {
        "file_date": file_date,
        "loaded_at": L.utc_now(),
        "retention_window": f"{UNIFIED_RETENTION_YEARS} years rolling",
        "retention_cutoff_posted_date": cutoff_6yr,
        "archived_notices": int(agg["n"]),
        "latest_versions": int(agg["lat"]),
        "earliest_posted_date": agg["min_p"],
        "latest_posted_date": agg["max_p"],
        "changes_tracked_since": changes_tracked_since,
        "logged_changes_count": int(agg["chg"]),
        "by_notice_type": by_type,
        "last_load": last_load,
        "explorer_overview_rollup": overview_r,
        "explorer_agency_rollups": build_agency_rollups(con, overview_r),
        "explorer_summary_rollups": build_summary_rollups(con, overview_r),
        **L.build_dropdown_rollups(local_db),
    }
    if source_sha:
        new_status["source_sha256"] = source_sha
    if source_last_modified:
        new_status["source_last_modified"] = source_last_modified
    if backfill_sources is not None:
        new_status["backfill_sources"] = backfill_sources
    top50 = compute_top50(local_db)
    return new_status, top50


def store_status_payload(con: sqlite3.Connection, new_status: dict[str, Any]) -> None:
    for k, v in new_status.items():
        con.execute(
            "INSERT INTO history_status (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (k, json.dumps(v, separators=(",", ":"))),
        )
    con.execute("DELETE FROM history_status WHERE key = ?", (L.LOADING_KEY,))


def compute_and_store_status(
    con: sqlite3.Connection,
    *,
    file_date: str,
    source_sha: str | None,
    source_last_modified: str | None,
    changes_tracked_since: str,
    last_load: dict[str, Any],
    backfill_sources: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    new_status, top50 = compute_status_payload(
        con,
        file_date=file_date,
        source_sha=source_sha,
        source_last_modified=source_last_modified,
        changes_tracked_since=changes_tracked_since,
        last_load=last_load,
        backfill_sources=backfill_sources,
    )
    store_status_payload(con, new_status)
    return new_status, top50


def bootstrap(
    csv_dir: Path,
    db_path: Path,
    snapshot_path: Path,
    *,
    pull_d1_delta: bool = False,
    mirror_d1: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    if db_path.exists() and not force:
        raise SystemExit(f"{db_path} already exists; pass --force to overwrite.")
    t0 = time.time()
    manifest_path = csv_dir / "manifest.json"
    manifest = {m["file"]: m for m in json.loads(manifest_path.read_text())} if manifest_path.exists() else {}
    daily_csv = csv_dir / "ContractOpportunitiesFullCSV.csv"
    if not daily_csv.exists():
        raise SystemExit(f"Missing {daily_csv}")

    daily_meta = manifest.get("ContractOpportunitiesFullCSV.csv", {})
    lm = daily_meta.get("last_modified")
    if lm:
        file_date = dt.datetime.strptime(lm, "%a, %d %b %Y %H:%M:%S %Z").date().isoformat()
    else:
        file_date = dt.datetime.now(dt.timezone.utc).date().isoformat()

    raw_daily = daily_csv.read_bytes()
    daily_sha = daily_meta.get("sha256") or hashlib.sha256(raw_daily).hexdigest()
    active_rows, skipped_past, past_archive_rows = L.parse_all(raw_daily, file_date)
    print(f"[bootstrap] file_date={file_date} active={len(active_rows):,} past_in_daily={len(past_archive_rows):,}", flush=True)

    delta_rows: list[dict[str, Any]] = []
    changes_rows: list[dict[str, Any]] = []
    tracked_since = file_date
    if pull_d1_delta:
        print("[bootstrap] Pulling recent daily-archived rows & opportunity_changes from live D1...", flush=True)
        delta_rows, changes_rows, live_tracked = pull_live_d1_daily_delta()
        if live_tracked:
            tracked_since = live_tracked
        print(f"[bootstrap] Pulled {len(delta_rows):,} daily-archived rows and {len(changes_rows):,} change rows from D1", flush=True)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    staging_path = db_path.with_name(f".{db_path.name}.staging")
    for sfx in ("", "-wal", "-shm"):
        p = Path(f"{staging_path}{sfx}")
        if p.exists():
            p.unlink()

    schema_text = find_history_schema().read_text(encoding="utf-8")
    base_sql, post_sql = split_history_schema(schema_text)

    con = sqlite3.connect(staging_path)
    con.execute("PRAGMA page_size = 4096;")
    con.execute("PRAGMA journal_mode = OFF;")
    con.execute("PRAGMA synchronous = OFF;")
    con.execute("PRAGMA temp_store = MEMORY;")
    con.execute("PRAGMA cache_size = -131072;")  # 128 MiB build cache
    con.executescript(base_sql)

    insert_sql = (
        f"INSERT INTO archived_opportunities ({', '.join(ARCHIVED_COLUMNS)}) "
        f"VALUES ({', '.join('?' for _ in ARCHIVED_COLUMNS)})"
    )
    active_ids = set(active_rows.keys())
    seen_archived: set[str] = set()
    latest_rank: dict[tuple[Any, ...], tuple[str, str]] = {}

    def update_rank(row: dict[str, Any]) -> None:
        key = L.version_key(row)
        if key is not None:
            rank = (row.get("posted_at") or "", row["notice_id"])
            if key not in latest_rank or rank > latest_rank[key]:
                latest_rank[key] = rank

    for r in active_rows.values():
        update_rank(r)

    batch: list[list[Any]] = []
    per_source: dict[str, int] = {}

    def flush_batch() -> None:
        if batch:
            con.executemany(insert_sql, batch)
            batch.clear()

    # 1. Past-archive / inactive rows from today's daily CSV
    con.execute("BEGIN")
    kept_daily = 0
    for nid, row in past_archive_rows.items():
        if nid in active_ids or nid in seen_archived:
            continue
        arch_on = compute_archived_on(row, file_date)
        if not within_unified_retention(row, file_date, archived_on=arch_on):
            continue
        seen_archived.add(nid)
        update_rank(row)
        r_copy = dict(row)
        r_copy["is_latest"] = 1
        r_copy["archived_on"] = arch_on
        r_copy["source_file"] = f"ContractOpportunitiesFullCSV.csv:{file_date}"
        r_copy["row_hash"] = ""
        batch.append([r_copy.get(c) for c in ARCHIVED_COLUMNS])
        kept_daily += 1
        if len(batch) >= 2000:
            flush_batch()
    flush_batch()
    con.commit()
    per_source["ContractOpportunitiesFullCSV.csv"] = kept_daily
    print(f"[bootstrap] daily past-archive kept={kept_daily:,}", flush=True)

    # 2. Post-backfill daily-archived rows pulled from live D1 (preserves notices archived between Dec 9 & today)
    if delta_rows:
        con.execute("BEGIN")
        kept_delta = 0
        for row in delta_rows:
            nid = row["notice_id"]
            if nid in active_ids or nid in seen_archived:
                continue
            arch_on = row.get("archived_on") or compute_archived_on(row, file_date)
            if not within_unified_retention(row, file_date, archived_on=arch_on):
                continue
            seen_archived.add(nid)
            update_rank(row)
            row["is_latest"] = 1
            row["archived_on"] = arch_on
            batch.append([row.get(c) for c in ARCHIVED_COLUMNS])
            kept_delta += 1
            if len(batch) >= 2000:
                flush_batch()
        flush_batch()
        con.commit()
        per_source["d1_daily_delta"] = kept_delta
        print(f"[bootstrap] live D1 daily delta kept={kept_delta:,}", flush=True)

    # 3. GSA FY2027..FY2021 archived CSVs (newest first)
    for fname in FY_ARCHIVE_FILES:
        fpath = csv_dir / fname
        if not fpath.exists():
            raise SystemExit(f"Missing {fpath}")
        kept = 0
        con.execute("BEGIN")
        for src in iter_csv_rows(fpath):
            nid = src["NoticeId"].strip()
            if nid in active_ids or nid in seen_archived:
                continue
            row = L.normalize(src)
            arch_on = compute_archived_on(row, file_date)
            if not within_unified_retention(row, file_date, archived_on=arch_on):
                continue
            seen_archived.add(nid)
            update_rank(row)
            row["is_latest"] = 1
            row["archived_on"] = arch_on
            row["source_file"] = fname
            row["row_hash"] = ""
            batch.append([row.get(c) for c in ARCHIVED_COLUMNS])
            kept += 1
            if len(batch) >= 2000:
                flush_batch()
        flush_batch()
        con.commit()
        per_source[fname] = kept
        print(f"[bootstrap] {fname}: kept={kept:,} (cumulative={len(seen_archived):,})", flush=True)

    # 4. Copy any existing opportunity_changes rows
    if changes_rows:
        con.execute("BEGIN")
        con.executemany(
            "INSERT OR IGNORE INTO opportunity_changes "
            "(notice_id, solicitation_number, detected_date, detected_at, department, sub_tier, office, naics_code, "
            "changed_fields, old_values, new_values, description_diff) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    r["notice_id"], r.get("solicitation_number"), r["detected_date"], L.to_iso_utc(r.get("detected_at")),
                    r.get("department"), r.get("sub_tier"), r.get("office"), r.get("naics_code"),
                    r["changed_fields"], r["old_values"], r["new_values"], r.get("description_diff"),
                )
                for r in changes_rows
            ],
        )
        con.commit()

    # 5. Finalize global is_latest and row_hash across all active + 6-year archived notices
    print("[bootstrap] Finalizing global is_latest and row_hash...", flush=True)
    newest_ids = {rank[1] for rank in latest_rank.values()}
    cur = con.execute(f"SELECT rowid, {', '.join(L.FIELDS)} FROM archived_opportunities")
    updates: list[tuple[int, str, int]] = []
    while True:
        chunk = cur.fetchmany(5000)
        if not chunk:
            break
        for r in chunk:
            rowid = r[0]
            row_dict = dict(zip(L.FIELDS, r[1:]))
            key = L.version_key(row_dict)
            is_lat = 1 if (key is None or row_dict["notice_id"] in newest_ids) else 0
            row_dict["is_latest"] = is_lat
            updates.append((is_lat, L.row_hash(row_dict), rowid))
    con.execute("BEGIN")
    con.executemany("UPDATE archived_opportunities SET is_latest = ?, row_hash = ? WHERE rowid = ?", updates)
    con.commit()
    updates.clear()

    # 6. Build all B-tree covering indexes, FTS5 indexes, triggers, and ANALYZE
    print("[bootstrap] Building B-tree covering indexes...", flush=True)
    con.executescript(post_sql[0])
    ensure_archive_indexes(con)
    print("[bootstrap] Building FTS5 indexes and triggers...", flush=True)
    con.executescript(post_sql[1])
    con.execute("INSERT INTO archived_opportunities_fts(archived_opportunities_fts) VALUES('rebuild');")
    con.execute("INSERT INTO opportunity_changes_fts(opportunity_changes_fts) VALUES('rebuild');")
    con.commit()
    print("[bootstrap] Running ANALYZE...", flush=True)
    con.execute("ANALYZE;")
    con.commit()

    # 7. Pre-compute rollups & history_status
    print("[bootstrap] Computing rollups and history_status...", flush=True)
    backfill_sources = [
        {"file": m["file"], "sha256": m.get("sha256"), "last_modified": m.get("last_modified")}
        for m in manifest.values()
    ]
    con.execute("BEGIN")
    hist_status, top50 = compute_and_store_status(
        con,
        file_date=file_date,
        source_sha=daily_sha,
        source_last_modified=lm,
        changes_tracked_since=tracked_since,
        last_load={"bootstrap": True, "archived_upserted": len(seen_archived), "changes_logged": len(changes_rows)},
        backfill_sources=backfill_sources,
    )
    con.commit()

    # 8. Keep DELETE journal mode so the read-only container mounts /data:ro cleanly
    con.execute("PRAGMA journal_mode = DELETE;")
    con.execute("PRAGMA synchronous = NORMAL;")
    con.close()

    # Clean any stale sidecars before atomic move into live path
    for sfx in ("-wal", "-shm", "-journal"):
        p = Path(f"{db_path}{sfx}")
        if p.exists():
            p.unlink()
    staging_path.replace(db_path)
    for sfx in ("-wal", "-shm", "-journal"):
        sp = Path(f"{staging_path}{sfx}")
        if sp.exists():
            sp.unlink()
    ensure_db_permissions(db_path)

    # Seed active-snapshot.sqlite from the exact same daily CSV
    write_snapshot_rows(snapshot_path, active_rows, file_date, daily_sha)

    if mirror_d1:
        mirror_payload = build_mirror_payload(hist_status, top50)
        mirror_archive_status_to_d1(mirror_payload)
        set_snapshot_meta(snapshot_path, "d1_mirrored_sha256", daily_sha)

    elapsed = round(time.time() - t0, 1)
    report = {
        "file_date": file_date,
        "archived_notices": hist_status["archived_notices"],
        "latest_versions": hist_status["latest_versions"],
        "earliest_posted_date": hist_status["earliest_posted_date"],
        "latest_posted_date": hist_status["latest_posted_date"],
        "logged_changes_count": hist_status["logged_changes_count"],
        "active_snapshot_rows": len(active_rows),
        "db_gb": round(db_path.stat().st_size / 1e9, 3),
        "per_source": per_source,
        "elapsed_seconds": elapsed,
        "mirrored_d1": mirror_d1,
    }
    print(json.dumps(report, indent=2), flush=True)
    return report


def head_last_modified(url: str = L.SOURCE_URL) -> str | None:
    """Fetch Last-Modified without downloading the ~330 MB CSV.

    SAM.gov 302-redirects to an S3 presigned URL signed for GET (HEAD returns 403),
    so request a 1-byte Range GET instead.
    """
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "1102tools-sam-loader", "Range": "bytes=0-0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.headers.get("Last-Modified")
    except Exception:
        return None


def download_with_meta(url: str = L.SOURCE_URL) -> tuple[bytes, str, str | None]:
    req = urllib.request.Request(url, headers={"User-Agent": "1102tools-sam-loader"})
    with urllib.request.urlopen(req, timeout=600) as resp:
        modified = resp.headers.get("Last-Modified")
        raw = resp.read()
    file_date = (
        dt.datetime.strptime(modified, "%a, %d %b %Y %H:%M:%S %Z").date().isoformat()
        if modified else dt.date.today().isoformat()
    )
    return raw, file_date, modified


def sync_once(
    db_path: Path,
    snapshot_path: Path,
    *,
    csv_path: Path | None = None,
    file_date_override: str | None = None,
    mirror_d1: bool = False,
    force: bool = False,
    allow_small: bool = False,
    notices_path: Path | None = None,
) -> dict[str, Any]:
    if not db_path.exists():
        raise SystemExit(f"Missing {db_path}; run --bootstrap first.")
    if notices_path is not None and not notices_path.exists():
        # sam-notices-copy.py makes the first one from D1; the archive must not wait for it.
        print(f"WARN: no {notices_path.name} yet; only the archive is updated", file=sys.stderr)
        notices_path = None

    lock_path = snapshot_path.parent / ".sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as lock_f:
        try:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            res = {"skipped": "another sync is already running"}
            print(json.dumps(res, indent=2))
            return res

        # If an unclean reboot/crash left a hot rollback journal, recover it RW first so ?mode=ro never fails.
        if Path(f"{db_path}-journal").exists():
            rec_con = sqlite3.connect(db_path, timeout=30.0)
            try:
                rec_con.execute("SELECT 1").fetchone()
            finally:
                rec_con.close()
            ensure_db_permissions(db_path)

        # Read existing history_status metadata and check for any missing/outdated indexes
        ro_con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            hist_status = {
                k: json.loads(v)
                for k, v in ro_con.execute("SELECT key, value FROM history_status").fetchall()
            }
            needs_idx_upgrade = bool(archive_indexes_need_upgrade(ro_con))
            needs_chg_upgrade = changes_schema_needs_upgrade(ro_con)
        finally:
            ro_con.close()

        if needs_idx_upgrade or needs_chg_upgrade:
            idx_con = sqlite3.connect(db_path, isolation_level=None, timeout=60.0)
            try:
                idx_con.execute("PRAGMA busy_timeout = 30000;")
                if needs_idx_upgrade:
                    ensure_archive_indexes(idx_con)
                if needs_chg_upgrade:
                    ensure_changes_schema(idx_con, rebuild_fts=True)
            finally:
                idx_con.close()
            ensure_db_permissions(db_path)

        snap_meta = read_snapshot_meta(snapshot_path)
        snapshot_in_sync = (
            bool(hist_status.get("source_sha256"))
            and snap_meta.get("source_sha256") == hist_status.get("source_sha256")
        )
        notices_status = read_notices_status(notices_path) if notices_path else {}
        # Behind only if a run stopped between the archive's commit and the swap: this file is loaded again.
        if notices_path and notices_status.get("source_sha256") != hist_status.get("source_sha256"):
            snapshot_in_sync = False
        pending_mirror = (
            mirror_d1
            and bool(hist_status.get("source_sha256"))
            and snap_meta.get("d1_mirrored_sha256") != hist_status.get("source_sha256")
        )

        def confirm_unchanged() -> None:
            if not notices_path:
                return
            if (notices_status.get("archive_loaded_stamp") or [None])[0] != json.dumps(hist_status.get("loaded_at")):
                n_con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                try:
                    top50_now = compute_top50(LocalSqlite(n_con))
                finally:
                    n_con.close()
                store_archive_status_in_notices(notices_path, build_mirror_payload(hist_status, top50_now))
            confirm_notices(notices_path)

        def maybe_catchup_mirror() -> bool:
            if not pending_mirror:
                return False
            m_con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            try:
                top50_cur = compute_top50(LocalSqlite(m_con))
            finally:
                m_con.close()
            mirror_archive_status_to_d1(build_mirror_payload(hist_status, top50_cur))
            set_snapshot_meta(snapshot_path, "d1_mirrored_sha256", str(hist_status["source_sha256"]))
            return True

        source_lm: str | None = None
        if csv_path is not None:
            raw = csv_path.read_bytes()
            file_date = file_date_override or dt.datetime.now(dt.timezone.utc).date().isoformat()
        else:
            head_lm = head_last_modified()
            if not force and snapshot_in_sync and head_lm and hist_status.get("source_last_modified") == head_lm:
                confirm_unchanged()
                mirrored_catchup = maybe_catchup_mirror()
                res = {
                    "skipped": "last_modified unchanged",
                    "file_date": hist_status.get("file_date"),
                    "last_modified": head_lm,
                    "mirrored_d1_catchup": mirrored_catchup,
                }
                print(json.dumps(res, indent=2))
                return res
            raw, file_date, source_lm = download_with_meta()
            if file_date_override:
                file_date = file_date_override

        source_sha = hashlib.sha256(raw).hexdigest()
        if not force and snapshot_in_sync and hist_status.get("source_sha256") == source_sha:
            if source_lm and hist_status.get("source_last_modified") != source_lm:
                lm_con = sqlite3.connect(db_path, isolation_level=None, timeout=30.0)
                try:
                    lm_con.execute("PRAGMA busy_timeout = 30000;")
                    lm_con.execute("BEGIN IMMEDIATE")
                    lm_con.execute(
                        "INSERT INTO history_status (key, value) VALUES ('source_last_modified', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (json.dumps(source_lm),),
                    )
                    lm_con.execute("COMMIT")
                finally:
                    lm_con.close()
            confirm_unchanged()
            mirrored_catchup = maybe_catchup_mirror()
            res = {
                "skipped": "source unchanged",
                "file_date": hist_status.get("file_date"),
                "mirrored_d1_catchup": mirrored_catchup,
            }
            print(json.dumps(res, indent=2))
            return res

        active_rows, skipped, past_archive_rows = L.parse_all(raw, file_date)
        if len(active_rows) < L.MIN_ROWS and not allow_small:
            raise SystemExit(f"Only {len(active_rows)} active notices in file; refusing to sync.")

        existing_active = read_snapshot_hashes(snapshot_path)
        if existing_active and len(active_rows) < L.MIN_KEEP_RATIO * len(existing_active) and not allow_small:
            raise SystemExit(f"File has {len(active_rows)} notices vs snapshot {len(existing_active)}; refusing to sync.")

        added_ids = [i for i in active_rows if i not in existing_active]
        changed_ids = [i for i, r in active_rows.items() if i in existing_active and existing_active[i] != r["row_hash"]]
        removed_ids = sorted(set(existing_active) - set(active_rows))

        # SAM.gov mints a new NoticeId on every amendment/edit rather than mutating in place.
        # Match newly added is_latest=1 notices against yesterday's is_latest=1 notice in the same change_group_key
        # (agency-scoped solicitation, with Award Notices separated by award_number/awardee).
        prev_latest_by_group = read_snapshot_latest_by_group(snapshot_path) if added_ids else {}
        new_best_by_group: dict[tuple[Any, ...], tuple[tuple[str, str], str]] = {}
        for nid in added_ids:
            new_row = active_rows[nid]
            if not new_row.get("is_latest"):
                continue
            gkey = L.change_group_key(new_row)
            if gkey is None:
                continue
            rank = (new_row.get("posted_at") or "", nid)
            if gkey not in new_best_by_group or rank > new_best_by_group[gkey][0]:
                new_best_by_group[gkey] = (rank, nid)

        version_pairs: list[tuple[str, str]] = []
        for gkey, (_, nid) in new_best_by_group.items():
            old_nid = prev_latest_by_group.get(gkey)
            if old_nid and old_nid != nid:
                version_pairs.append((old_nid, nid))

        fetch_ids = sorted(set(changed_ids) | set(removed_ids) | {old_nid for old_nid, _ in version_pairs})
        old_active = read_snapshot_rows_by_ids(snapshot_path, fetch_ids)

        now_iso = L.utc_now()
        change_stmts: list[str] = []
        # 1a. In-place edits on the same notice_id (detected_date = file_date, detected_at = now UTC)
        for nid in changed_ids:
            old_row = old_active.get(nid)
            if old_row:
                stmt = L.build_change_statement(old_row, active_rows[nid], file_date, now_iso)
                if stmt:
                    change_stmts.append(stmt)
        # 1b. New-version edits (standardized detected_date = posted_date or file_date, detected_at = ISO UTC posted_at)
        for old_nid, new_nid in version_pairs:
            old_row = old_active.get(old_nid)
            new_row = active_rows[new_nid]
            if old_row and not L.is_award_transition(old_row, new_row):
                det_date = new_row.get("posted_date") or (new_row.get("posted_at") or "")[:10] or file_date
                det_at = L.to_iso_utc(new_row.get("posted_at"), now_iso)
                stmt = L.build_change_statement(
                    old_row, new_row, det_date, det_at, exclude_fields=L.VERSION_META_FIELDS
                )
                if stmt:
                    change_stmts.append(stmt)

        # Build archive candidates: removed active notices + past-archive rows from today's CSV
        candidates: dict[str, dict[str, Any]] = {}
        for nid in removed_ids:
            old_row = old_active.get(nid)
            if old_row:
                ad = old_row.get("archive_date")
                arch_on = ad if (ad and ad <= file_date) else file_date
                if within_unified_retention(old_row, file_date, archived_on=arch_on):
                    r = {f: old_row.get(f) for f in L.FIELDS}
                    r["archived_on"] = arch_on
                    r["source_file"] = f"ContractOpportunitiesFullCSV.csv:{file_date}"
                    r["row_hash"] = L.row_hash(r)
                    candidates[nid] = r

        kept_past = {
            nid: r for nid, r in past_archive_rows.items()
            if nid not in active_rows and nid not in candidates and within_unified_retention(r, file_date)
        }

        cutoff_6yr = L.years_ago(file_date, UNIFIED_RETENTION_YEARS)
        cutoff_chg = L.years_ago(file_date, CHANGES_RETENTION_YEARS)
        cutoff_1yr = L.years_ago(file_date, RECENT_ARCHIVE_YEARS)

        next_notices = stage_notices(notices_path, active_rows, skipped, source_sha, file_date) if notices_path else None

        con = sqlite3.connect(db_path, isolation_level=None, timeout=60.0)
        try:
            con.execute("PRAGMA journal_mode = DELETE;")
            con.execute("PRAGMA synchronous = NORMAL;")
            con.execute("PRAGMA busy_timeout = 30000;")
            con.execute("PRAGMA temp_store = MEMORY;")
            con.execute("PRAGMA cache_size = -131072;")  # keep dirty pages in RAM until commit

            # Check existing hashes for kept_past before opening write transaction
            if kept_past:
                already: dict[str, tuple[str, int]] = {}
                past_ids = sorted(kept_past.keys())
                for start in range(0, len(past_ids), 500):
                    b = past_ids[start:start + 500]
                    ph = ", ".join("?" for _ in b)
                    for nid, rh, is_lat in con.execute(
                        f"SELECT notice_id, row_hash, is_latest FROM archived_opportunities WHERE notice_id IN ({ph})", b
                    ):
                        already[nid] = (rh, is_lat)
                for nid, r in kept_past.items():
                    prev = already.get(nid)
                    r_copy = dict(r)
                    r_copy["is_latest"] = prev[1] if prev is not None else 1
                    ad = r_copy.get("archive_date")
                    r_copy["archived_on"] = ad if (ad and ad <= file_date) else (r_copy.get("posted_date") or file_date)
                    r_copy["source_file"] = f"ContractOpportunitiesFullCSV.csv:{file_date}"
                    r_copy["row_hash"] = L.row_hash(r_copy)
                    if prev is None or prev[0] != r_copy["row_hash"]:
                        candidates[nid] = r_copy

            upsert_cols = ARCHIVED_COLUMNS
            upsert_sql = (
                f"INSERT INTO archived_opportunities ({', '.join(upsert_cols)}) "
                f"VALUES ({', '.join('?' for _ in upsert_cols)}) "
                f"ON CONFLICT(notice_id) DO UPDATE SET "
                + ", ".join(f"{c}=excluded.{c}" for c in upsert_cols if c != "notice_id")
            )

            # Phase A: Short atomic write transaction (~0.5s) for daily row mutations.
            # Keeps exclusive lock tiny so :ro readers (5s busy_timeout) never fail.
            changes_inserted = 0
            con.execute("BEGIN IMMEDIATE")
            try:
                # 1. Insert Silent Edits (count actual inserted rows, not ignored dupes)
                for stmt in change_stmts:
                    cur = con.execute(stmt)
                    if cur.rowcount and cur.rowcount > 0:
                        changes_inserted += cur.rowcount

                # 2. Enforce strict active/archive disjointness across ALL active_rows
                con.execute("CREATE TEMP TABLE IF NOT EXISTS _active_ids (notice_id TEXT PRIMARY KEY)")
                con.execute("DELETE FROM _active_ids")
                con.executemany("INSERT OR IGNORE INTO _active_ids (notice_id) VALUES (?)", ((nid,) for nid in active_rows))
                disjoint_del = con.execute(
                    "DELETE FROM archived_opportunities WHERE notice_id IN (SELECT notice_id FROM _active_ids)"
                ).rowcount

                # 3. Upsert newly archived / updated archived rows
                if candidates:
                    con.executemany(upsert_sql, ([r.get(c) for c in upsert_cols] for r in candidates.values()))

                # 4. Rolling 6-year prune (preserving notices archived within the past 1 year)
                pruned_arch = con.execute(
                    "DELETE FROM archived_opportunities "
                    "WHERE (posted_date IS NULL OR posted_date < ?) AND archived_on < ?",
                    (cutoff_6yr, cutoff_1yr),
                ).rowcount
                con.execute("DELETE FROM opportunity_changes WHERE detected_date < ?", (cutoff_chg,))

                # 5. Refresh cross-active+archive is_latest for all touched solicitations
                touched_sols = sorted({
                    (r.get("solicitation_number") or "").upper()
                    for r in [
                        *(active_rows[i] for i in added_ids),
                        *(active_rows[i] for i in changed_ids),
                        *(old_active[i] for i in changed_ids if i in old_active),
                        *candidates.values(),
                    ]
                    if r.get("solicitation_number")
                })
                flips = 0
                if touched_sols:
                    active_by_sol: dict[str, list[dict[str, Any]]] = {}
                    touched_set = set(touched_sols)
                    for r in active_rows.values():
                        sol = (r.get("solicitation_number") or "").upper()
                        if sol in touched_set:
                            active_by_sol.setdefault(sol, []).append(r)

                    all_cols_sql = ", ".join(L.FIELDS)
                    for start in range(0, len(touched_sols), 200):
                        batch_sols = touched_sols[start:start + 200]
                        ph = ", ".join("?" for _ in batch_sols)
                        cur = con.execute(
                            f"SELECT {all_cols_sql} FROM archived_opportunities "
                            f"WHERE solicitation_number COLLATE NOCASE IN ({ph})",
                            batch_sols,
                        )
                        by_sol: dict[str, list[dict[str, Any]]] = {}
                        for raw_row in cur.fetchall():
                            d = dict(zip(L.FIELDS, raw_row))
                            by_sol.setdefault((d.get("solicitation_number") or "").upper(), []).append(d)
                        cur.close()
                        for sol, ar_list in by_sol.items():
                            combined: dict[str, dict[str, Any]] = {}
                            for r in [*ar_list, *active_by_sol.get(sol, [])]:
                                rc = {f: r.get(f) for f in L.FIELDS}
                                combined[rc["notice_id"]] = rc
                            L.mark_latest(combined)
                            for ar in ar_list:
                                new_lat = combined[ar["notice_id"]]["is_latest"]
                                if new_lat != ar["is_latest"]:
                                    ar["is_latest"] = new_lat
                                    new_h = L.row_hash(ar)
                                    con.execute(
                                        "UPDATE archived_opportunities SET is_latest = ?, row_hash = ? WHERE notice_id = ?",
                                        (new_lat, new_h, ar["notice_id"]),
                                    )
                                    flips += 1

                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise

            # A notice that left the active list entered the archive in that commit; swap in the same instant.
            if notices_path and next_notices:
                os.replace(next_notices, notices_path)
                confirm_notices(notices_path)

            # Phase B: Compute Explorer rollups outside any write lock (zero reader contention).
            min_det_row = con.execute("SELECT MIN(detected_date) FROM opportunity_changes").fetchone()
            tracked_since = (
                (min_det_row[0] if min_det_row and min_det_row[0] else None)
                or hist_status.get("changes_tracked_since")
                or file_date
            )
            new_hist_status, top50 = compute_status_payload(
                con,
                file_date=file_date,
                source_sha=source_sha,
                source_last_modified=source_lm or hist_status.get("source_last_modified"),
                changes_tracked_since=tracked_since,
                last_load={
                    "archived_upserted": len(candidates),
                    "changes_logged": changes_inserted,
                    "disjoint_deleted": disjoint_del,
                    "pruned_6yr": pruned_arch,
                    "is_latest_flips": flips,
                },
                backfill_sources=hist_status.get("backfill_sources"),
            )

            # Phase C: Tiny (~5ms) commit of history_status rollups & metadata.
            con.execute("BEGIN IMMEDIATE")
            try:
                store_status_payload(con, new_hist_status)
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise

            # Phase D: Warm hot covering indexes into OS page cache outside any write lock.
            warm_archive_cache(con)
        finally:
            con.close()

        ensure_db_permissions(db_path)

        # Update active-snapshot.sqlite ONLY after sam-history.sqlite committed cleanly
        write_snapshot_rows(
            snapshot_path,
            active_rows,
            file_date,
            source_sha,
            extra_meta={"d1_mirrored_sha256": snap_meta["d1_mirrored_sha256"]} if "d1_mirrored_sha256" in snap_meta else None,
        )

        mirror_payload = build_mirror_payload(new_hist_status, top50)
        if notices_path:
            store_archive_status_in_notices(notices_path, mirror_payload)

        if mirror_d1:
            mirror_archive_status_to_d1(mirror_payload)
            set_snapshot_meta(snapshot_path, "d1_mirrored_sha256", source_sha)

        summary = {
            "file_date": file_date,
            "archived_notices": new_hist_status["archived_notices"],
            "latest_versions": new_hist_status["latest_versions"],
            "archived_upserted": len(candidates),
            "changes_logged": changes_inserted,
            "disjoint_deleted": disjoint_del,
            "pruned_6yr": pruned_arch,
            "is_latest_flips": flips,
            "active_notices": len(active_rows) if notices_path else None,
            "mirrored_d1": mirror_d1,
        }
        print(json.dumps(summary, indent=2), flush=True)
        return summary


def backfill_changes(
    db_path: Path,
    snapshot_path: Path,
    *,
    mirror_d1: bool = False,
) -> dict[str, Any]:
    """Backfill 6 years of historical Silent Edits from multi-version solicitations in a zero-downtime staged copy."""
    t0 = time.monotonic()
    lock_path = snapshot_path.parent / ".sync.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a+") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        if not db_path.exists():
            raise SystemExit(f"DB not found: {db_path}")

        staged_path = db_path.with_name(f".{db_path.name}.backfill-changes.tmp")
        for sfx in ("", "-journal", "-wal", "-shm"):
            p = Path(f"{staged_path}{sfx}")
            if p.exists():
                p.unlink()

        print(f"[backfill-changes] Staging copy of {db_path.name}...", flush=True)
        shutil.copy2(db_path, staged_path)

        # Load active rows from snapshot (if present) keyed by change_group_key
        active_by_group: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
        active_ids_set: set[str] = set()
        if snapshot_path.exists():
            con_snap = sqlite3.connect(f"file:{snapshot_path}?mode=ro", uri=True)
            try:
                cols_sql = ", ".join(ACTIVE_COLUMNS)
                for row in con_snap.execute(f"SELECT {cols_sql} FROM active_snapshot"):
                    d = dict(zip(ACTIVE_COLUMNS, row))
                    active_ids_set.add(d["notice_id"])
                    gkey = L.change_group_key(d)
                    if gkey is not None:
                        active_by_group.setdefault(gkey, []).append(d)
            finally:
                con_snap.close()

        con = sqlite3.connect(staged_path, isolation_level=None, timeout=60.0)
        try:
            con.execute("PRAGMA journal_mode = DELETE;")
            con.execute("PRAGMA synchronous = OFF;")
            con.execute("PRAGMA temp_store = MEMORY;")
            con.execute("PRAGMA cache_size = -262144;")

            ensure_changes_schema(con, rebuild_fts=False)

            hist_status = {k: json.loads(v) for k, v in con.execute("SELECT key, value FROM history_status").fetchall()}
            file_date = str(hist_status.get("file_date") or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"))
            cutoff_chg = L.years_ago(file_date, CHANGES_RETENTION_YEARS)

            # Scan archived rows to find every change_group_key with >=2 versions across archived + active
            print("[backfill-changes] Scanning multi-version change groups...", flush=True)
            arch_ids_by_group: dict[tuple[Any, ...], list[str]] = {}
            scan_cols = ("notice_id", "solicitation_number", "department", "sub_tier", "notice_type", "award_number", "awardee")
            for raw in con.execute(
                f"SELECT {', '.join(scan_cols)} FROM archived_opportunities "
                "WHERE solicitation_number IS NOT NULL AND TRIM(solicitation_number) != ''"
            ):
                d = dict(zip(scan_cols, raw))
                gkey = L.change_group_key(d)
                if gkey is not None:
                    arch_ids_by_group.setdefault(gkey, []).append(d["notice_id"])

            all_groups = set(arch_ids_by_group.keys()) | set(active_by_group.keys())
            multi_groups = sorted(
                g for g in all_groups
                if len(arch_ids_by_group.get(g, ())) + len(active_by_group.get(g, ())) >= 2
            )
            print(
                f"[backfill-changes] Found {len(multi_groups):,} multi-version groups (cutoff={cutoff_chg})",
                flush=True,
            )

            # Drop FTS5 triggers for fast clean rebuild; recreate and rebuild FTS5 at the end
            con.execute("DROP TRIGGER IF EXISTS chg_fts_insert;")
            con.execute("DROP TRIGGER IF EXISTS chg_fts_delete;")
            con.execute("DROP TRIGGER IF EXISTS chg_fts_update;")

            insert_sql = (
                f"INSERT OR IGNORE INTO opportunity_changes ({', '.join(L.CHANGE_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in L.CHANGE_COLUMNS)})"
            )
            diff_cols = ["notice_id"] + list(L.DIFF_FIELDS) + ["posted_date"]
            diff_cols_sql = ", ".join(diff_cols)
            now_iso = L.utc_now()

            inserted_total = 0
            pairs_checked = 0
            group_batch_size = 2500

            con.execute("BEGIN IMMEDIATE")
            try:
                # Rebuild opportunity_changes cleanly from scratch (removes any stale/duplicate rows)
                con.execute("DELETE FROM opportunity_changes;")

                for b_start in range(0, len(multi_groups), group_batch_size):
                    group_batch = multi_groups[b_start:b_start + group_batch_size]
                    arch_nids: list[str] = []
                    for g in group_batch:
                        arch_nids.extend(arch_ids_by_group.get(g, ()))

                    arch_rows_by_group: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
                    for i in range(0, len(arch_nids), 500):
                        sub = arch_nids[i:i + 500]
                        ph = ", ".join("?" for _ in sub)
                        for raw in con.execute(
                            f"SELECT {diff_cols_sql} FROM archived_opportunities WHERE notice_id IN ({ph})",
                            sub,
                        ):
                            d = dict(zip(diff_cols, raw))
                            if d["notice_id"] in active_ids_set:
                                continue
                            gkey = L.change_group_key(d)
                            if gkey is not None:
                                arch_rows_by_group.setdefault(gkey, []).append(d)

                    tuples_batch: list[tuple[Any, ...]] = []
                    for g in group_batch:
                        versions = [*arch_rows_by_group.get(g, ()), *active_by_group.get(g, ())]
                        if len(versions) < 2:
                            continue
                        versions.sort(key=lambda r: (r.get("posted_at") or r.get("posted_date") or "", r["notice_id"]))
                        for idx in range(1, len(versions)):
                            prev_r = versions[idx - 1]
                            curr_r = versions[idx]
                            if prev_r["notice_id"] == curr_r["notice_id"]:
                                continue
                            pairs_checked += 1
                            if L.is_award_transition(prev_r, curr_r):
                                continue
                            det_date = curr_r.get("posted_date") or (curr_r.get("posted_at") or "")[:10] or file_date
                            if det_date < cutoff_chg:
                                continue
                            det_at = L.to_iso_utc(curr_r.get("posted_at"), now_iso)
                            tup = L.build_change_tuple(
                                prev_r, curr_r, det_date, det_at, exclude_fields=L.VERSION_META_FIELDS
                            )
                            if tup is not None:
                                tuples_batch.append(tup)

                    if tuples_batch:
                        con.executemany(insert_sql, tuples_batch)
                        inserted_total += len(tuples_batch)

                    if (b_start // group_batch_size) % 20 == 0 or b_start + group_batch_size >= len(multi_groups):
                        done = min(b_start + group_batch_size, len(multi_groups))
                        print(
                            f"[backfill-changes] {done:,}/{len(multi_groups):,} groups processed; "
                            f"pairs={pairs_checked:,}, diffs={inserted_total:,}",
                            flush=True,
                        )

                con.execute("DELETE FROM opportunity_changes WHERE detected_date < ?", (cutoff_chg,))
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise

            print("[backfill-changes] Rebuilding opportunity_changes_fts, triggers & covering indexes...", flush=True)
            con.execute("BEGIN IMMEDIATE")
            try:
                for trig_sql in CHANGES_TRIGGER_SQLS:
                    con.execute(trig_sql)
                con.execute("INSERT INTO opportunity_changes_fts(opportunity_changes_fts) VALUES('rebuild');")
                con.execute("ANALYZE opportunity_changes;")
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise

            min_det, total_chg = con.execute(
                "SELECT MIN(detected_date), COUNT(*) FROM opportunity_changes"
            ).fetchone()
            tracked_since = min_det or hist_status.get("changes_tracked_since") or file_date

            print(f"[backfill-changes] Recomputing history_status (logged_changes_count={total_chg:,})...", flush=True)
            new_hist_status, top50 = compute_status_payload(
                con,
                file_date=file_date,
                source_sha=hist_status.get("source_sha256", ""),
                source_last_modified=hist_status.get("source_last_modified"),
                changes_tracked_since=tracked_since,
                last_load=hist_status.get("last_load"),
                backfill_sources=hist_status.get("backfill_sources"),
            )
            con.execute("BEGIN IMMEDIATE")
            try:
                store_status_payload(con, new_hist_status)
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
            con.execute("PRAGMA synchronous = NORMAL;")
        finally:
            con.close()

        ensure_db_permissions(staged_path)
        os.replace(staged_path, db_path)
        ensure_db_permissions(db_path)

        if mirror_d1:
            mirror_payload = build_mirror_payload(new_hist_status, top50)
            mirror_archive_status_to_d1(mirror_payload)

        elapsed = round(time.monotonic() - t0, 1)
        summary = {
            "file_date": file_date,
            "cutoff_6yr": cutoff_chg,
            "multi_version_solicitations": len(multi_groups),
            "pairs_checked": pairs_checked,
            "logged_changes_count": int(total_chg),
            "changes_tracked_since": tracked_since,
            "db_gb": round(db_path.stat().st_size / (1024 ** 3), 2),
            "elapsed_seconds": elapsed,
            "mirrored_d1": mirror_d1,
        }
        print(json.dumps(summary, indent=2), flush=True)
        return summary


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="Build and sync SAM.gov unified 6-year local SQLite archive.")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--bootstrap", action="store_true")
    mode.add_argument("--sync", action="store_true")
    mode.add_argument("--backfill-changes", action="store_true")
    p.add_argument("--csv-dir", type=Path, help="Directory with FY2021..FY2027 CSVs and ContractOpportunitiesFullCSV.csv")
    p.add_argument("--csv", type=Path, help="Local ContractOpportunitiesFullCSV.csv for --sync")
    p.add_argument("--file-date", help="Override YYYY-MM-DD file date")
    p.add_argument("--db", type=Path, required=True, help="Path to sam-history.sqlite")
    p.add_argument("--snapshot", type=Path, required=True, help="Path to active-snapshot.sqlite")
    p.add_argument("--notices", type=Path, help="Path to sam-notices.sqlite: --sync also loads the active notices into it")
    p.add_argument("--pull-d1-delta", action="store_true", help="Pull post-backfill daily rows & changes from live D1 during --bootstrap")
    p.add_argument("--mirror-d1", action="store_true", help="Mirror 6 compact rollup/status keys into active D1 load_status")
    p.add_argument("--force", action="store_true", help="Overwrite existing DB (--bootstrap) or ignore unchanged SHA (--sync)")
    p.add_argument("--allow-small", action="store_true", help="Skip MIN_ROWS / MIN_KEEP_RATIO checks (fixtures)")
    args = p.parse_args(argv)

    if args.bootstrap:
        if not args.csv_dir:
            raise SystemExit("--bootstrap requires --csv-dir")
        bootstrap(
            args.csv_dir,
            args.db,
            args.snapshot,
            pull_d1_delta=args.pull_d1_delta,
            mirror_d1=args.mirror_d1,
            force=args.force,
        )
    elif args.backfill_changes:
        backfill_changes(
            args.db,
            args.snapshot,
            mirror_d1=args.mirror_d1,
        )
    else:
        sync_once(
            args.db,
            args.snapshot,
            csv_path=args.csv,
            file_date_override=args.file_date,
            mirror_d1=args.mirror_d1,
            force=args.force,
            allow_small=args.allow_small,
            notices_path=args.notices,
        )


if __name__ == "__main__":
    main()
