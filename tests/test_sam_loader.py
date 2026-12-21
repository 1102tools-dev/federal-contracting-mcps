"""Offline cases for the hosted SAM.gov opportunities loader (no wrangler, no network)."""
import csv
import datetime as dt
import importlib.util
import io
import json
import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("loader", ROOT / "scripts/load_sam_opportunities.py")
loader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loader)

TODAY = dt.datetime.now(dt.timezone.utc).date()
FUTURE = (TODAY + dt.timedelta(days=30)).isoformat()
PAST = (TODAY - dt.timedelta(days=3)).isoformat()


def notice(notice_id, **fields):
    row = {column: "" for column in loader.COLUMNS}
    row.update({"NoticeId": notice_id, "Title": f"Notice {notice_id}", "Active": "Yes",
                "PostedDate": "2026-09-01 10:00:00", "Type": "Solicitation", "ArchiveDate": FUTURE})
    row.update(fields)
    return row


def csv_bytes(rows, header=None):
    """Encode like SAM.gov: Windows-1252 text, with raw bytes allowed per field."""
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(header or list(loader.COLUMNS))
    for row in rows:
        writer.writerow([row[c] for c in loader.COLUMNS])
    # Fields are built as latin-1 strings holding the exact source bytes.
    return out.getvalue().encode("latin-1")


class SqliteD1(loader.D1):
    """The loader's D1 interface over an in-memory sqlite3 database."""

    def __init__(self):
        super().__init__("local")
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row

    def query(self, sql):
        return [dict(r) for r in self.db.execute(sql)]

    def execute_file(self, statements):
        self.db.executescript("\n".join(statements))
        self.db.commit()


@pytest.fixture
def d1(monkeypatch):
    db = SqliteD1()
    monkeypatch.setattr(loader, "D1", lambda target: db)
    return db


def load(tmp_path, rows, *args):
    path = tmp_path / "opps.csv"
    path.write_bytes(csv_bytes(rows))
    loader.main(["--local", "--csv", str(path), "--file-date", "2026-09-26", *args])


def status(db):
    return {r["key"]: json.loads(r["value"]) for r in db.query("SELECT key, value FROM load_status")}


def test_text_decoding_mixes_windows_1252_utf8_and_repairs_mojibake():
    assert loader.fix_text("plain") == "plain"
    assert loader.fix_text("Contractor\x92s") == "Contractor’s"  # cp1252 byte
    assert loader.fix_text("Caf\xc3\xa9 \x96 bar") == "Café – bar"  # UTF-8 sequence beside cp1252
    assert loader.fix_text("\xe2\x80\x9cquoted\xe2\x80\x9d") == "“quoted”"
    assert loader.fix_text("don\xc3\xa2\xe2\x82\xac\xe2\x84\xa2t") == "don’t"  # garbled upstream
    assert loader.fix_text("\x81") == "\x81"  # byte undefined in cp1252 falls back to latin-1


def test_set_aside_codes_and_amounts_normalize():
    assert loader.set_aside_code('["SBA"]') == "SBA"
    assert loader.set_aside_code('[""]') is None
    assert loader.set_aside_code("[bad") is None
    assert loader.set_aside_code("8A") == "8A"
    assert loader.set_aside_code("") is None
    assert loader.amount("$1,250,000.50") == 1250000.5
    assert loader.amount("n/a") is None


def test_deadlines_convert_to_utc_with_eastern_default():
    assert loader.utc_deadline("2026-10-01T14:00:00-04:00") == "2026-10-01T18:00:00Z"
    assert loader.utc_deadline("2026-12-31T12:00:00+01:00") == "2026-12-31T11:00:00Z"
    assert loader.utc_deadline("2026-10-01T14:00:00") == "2026-10-01T18:00:00Z"  # EDT
    assert loader.utc_deadline("2026-12-01T14:00:00") == "2026-12-01T19:00:00Z"  # EST
    assert loader.utc_deadline("2026-10-01") == "2026-10-02T03:59:59Z"  # end of day Eastern
    assert loader.utc_deadline("") is None
    assert loader.utc_deadline("TBD") is None


def test_deadlines_without_an_offset_use_the_contracting_office_time_zone():
    # HC101326QA336 (DISA, Scott AFB IL): sam.gov's API gives responseTz America/Chicago.
    rows = [notice("1d5b93726acd4b6ab971f09a16948a67", ResponseDeadLine="2026-10-12T16:00:00", State="IL"),
            notice("449ef17b" + "0" * 24, ResponseDeadLine="2026-10-16T08:00:00", State="CA"),
            notice("fccafe1a" + "0" * 24, ResponseDeadLine="2026-11-05T10:00:00", State="AE"),
            notice("df1edaa1" + "0" * 24, ResponseDeadLine="2026-11-21T21:00:00", State="PA"),
            notice("e" * 32, ResponseDeadLine="2026-10-12T16:00:00", State=""),
            notice("f" * 32, ResponseDeadLine="2026-10-12T16:00:00-04:00", State="IL")]
    parsed, _ = loader.parse(csv_bytes(rows), TODAY.isoformat())
    utc = {i[:8]: r["response_deadline_utc"] for i, r in parsed.items()}
    assert utc == {"1d5b9372": "2026-10-12T21:00:00Z", "449ef17b": "2026-10-16T15:00:00Z",
                   "fccafe1a": "2026-11-05T09:00:00Z", "df1edaa1": "2026-11-22T02:00:00Z",
                   "e" * 8: "2026-10-12T20:00:00Z", "f" * 8: "2026-10-12T20:00:00Z"}


def test_parse_skips_inactive_blank_and_past_archive_notices():
    rows = [
        notice("a" * 32, SetASideCode='["SBA"]', ResponseDeadLine="2026-10-01"),
        notice("b" * 32, Active="No"),
        notice(""),
        notice("c" * 32, ArchiveDate=PAST),
        notice("d" * 32, ArchiveDate=""),
    ]
    parsed, skipped = loader.parse(b"\xef\xbb\xbf" + csv_bytes(rows), TODAY.isoformat())
    assert sorted(parsed) == ["a" * 32, "d" * 32]
    assert skipped == 1
    assert parsed["a" * 32]["set_aside_code"] == "SBA"
    assert parsed["a" * 32]["posted_date"] == "2026-09-01"
    assert parsed["a" * 32]["response_deadline_utc"] == "2026-10-02T03:59:59Z"


def test_earlier_versions_are_flagged_but_separate_awards_are_not():
    rows = [
        notice("a" * 32, **{"Sol#": "W91-26-R-0001", "Sub-Tier": "ARMY", "PostedDate": "2026-08-01 09:00:00"}),
        notice("b" * 32, **{"Sol#": "w91-26-r-0001", "Sub-Tier": "ARMY", "PostedDate": "2026-09-01 09:00:00"}),
        notice("c" * 32, **{"Sol#": "W91-26-R-0001", "Sub-Tier": "NAVY", "PostedDate": "2026-07-01 09:00:00"}),
        notice("d" * 32, **{"Sol#": "47QSMD20R0001", "Type": "Award Notice", "Awardee": "Acme"}),
        notice("e" * 32, **{"Sol#": "47QSMD20R0001", "Type": "Award Notice", "Awardee": "Beta"}),
        notice("f" * 32, **{"Sol#": "47QSMD20R0001", "Type": "Award Notice", "Awardee": "Beta", "PostedDate": "2026-09-02 10:00:00"}),
        notice("1" * 32, **{"Sol#": "47QSMD20R0001", "Type": "Award Notice"}),
        notice("2" * 32, **{"Sol#": "47QSMD20R0001", "Type": "Award Notice"}),
        notice("3" * 32),
        notice("4" * 32),
    ]
    parsed, _ = loader.parse(csv_bytes(rows), TODAY.isoformat())
    stale = sorted(i[0] for i, r in parsed.items() if not r["is_latest"])
    assert stale == ["a", "e"]


def test_separate_notices_of_other_types_sharing_a_solicitation_number_stay_latest():
    # Real cases from the 2026-10-10 file, all latest: true on sam.gov's API.
    tomah = {"Sol#": "36C25227Q0035", "Sub-Tier": "VETERANS AFFAIRS, DEPARTMENT OF", "Office": "252-NETWORK CONTRACT OFFICE 12"}
    wilmington = {"Sol#": "W912PM27BA002", "Sub-Tier": "DEPT OF THE ARMY", "Office": "W074 ENDIST WILMINGTON"}
    rows = [
        # The Tomah solicitation, then a separate presolicitation chain 25-29 minutes later.
        notice("b3bbb65fa234403598d9cceb8f2dfb24", **tomah, Type="Solicitation", BaseType="Solicitation", PostedDate="2026-10-08 09:08:00"),
        notice("7bd34e5ed23844f2aa2487540e9960de", **tomah, Type="Presolicitation", BaseType="Presolicitation", PostedDate="2026-10-08 09:33:30"),
        notice("304e92aa89ac4dbd94107bfe42e95101", **tomah, Type="Presolicitation", BaseType="Presolicitation", PostedDate="2026-10-08 09:37:16"),
        # A consolidation notice, then a presolicitation under the same number.
        notice("60c3f2a8dc834bfb972cf0e1c54536b6", **wilmington, Type="Special Notice", BaseType="Special Notice", PostedDate="2026-10-05 14:21:00"),
        notice("5b2b99c1e01246e4ac13b25f808c66cd", **wilmington, Type="Presolicitation", BaseType="Special Notice", PostedDate="2026-10-05 14:52:19"),
    ]
    parsed, _ = loader.parse(csv_bytes(rows), TODAY.isoformat())
    latest = {i[:8] for i, r in parsed.items() if r["is_latest"]}
    assert latest == {"b3bbb65f", "304e92aa", "60c3f2a8", "5b2b99c1"}  # 7bd34e5e is the earlier presolicitation


def test_new_amendment_flips_the_previous_version(tmp_path, d1):
    original = notice("a" * 32, **{"Sol#": "SOL-9", "PostedDate": "2026-08-01 09:00:00"})
    load(tmp_path, [original], "--allow-small")
    amended = notice("b" * 32, **{"Sol#": "SOL-9", "PostedDate": "2026-09-01 09:00:00"})
    load(tmp_path, [original, amended], "--allow-small")
    s = status(d1)
    assert {k: s[k] for k in ("added", "updated", "latest_versions", "notices")} == {"added": 1, "updated": 1, "latest_versions": 1, "notices": 2}
    assert d1.query("SELECT notice_id, is_latest FROM opportunities ORDER BY notice_id") == [
        {"notice_id": "a" * 32, "is_latest": 0}, {"notice_id": "b" * 32, "is_latest": 1}]


def test_parse_refuses_changed_columns():
    header = list(loader.COLUMNS)
    header[1] = "NoticeTitle"
    with pytest.raises(SystemExit, match="changed the file's columns"):
        loader.parse(csv_bytes([notice("a" * 32)], header=header), TODAY.isoformat())


def test_load_mirrors_file_adds_updates_and_deletes(tmp_path, d1):
    first = [notice("a" * 32, Description="zero trust architecture"), notice("b" * 32), notice("c" * 32)]
    load(tmp_path, first, "--allow-small")
    assert status(d1)["added"] == 3
    assert d1.query("SELECT notice_id FROM opportunities_fts JOIN opportunities o ON o.rowid = opportunities_fts.rowid "
                    "WHERE opportunities_fts MATCH '\"zero trust\"'") == [{"notice_id": "a" * 32}]

    previous_status = status(d1)
    previous_changes = d1.db.total_changes
    load(tmp_path, first, "--allow-small")
    assert status(d1) == previous_status
    assert d1.db.total_changes == previous_changes

    second = [notice("a" * 32, Description="cloud migration"), notice("b" * 32), notice("d" * 32)]
    load(tmp_path, second, "--allow-small")
    s = status(d1)
    assert {k: s[k] for k in ("added", "updated", "removed", "notices")} == {"added": 1, "updated": 1, "removed": 1, "notices": 3}
    assert s["file_date"] == "2026-09-26"
    assert sorted(r["notice_id"] for r in d1.query("SELECT notice_id FROM opportunities")) == ["a" * 32, "b" * 32, "d" * 32]
    # The FTS index follows updates and deletes.
    match = lambda q: d1.query(f"SELECT rowid FROM opportunities_fts WHERE opportunities_fts MATCH '{q}'")
    assert match('"zero trust"') == []
    assert len(match('"cloud migration"')) == 1
    assert d1.query("SELECT COUNT(*) AS n FROM opportunities_fts")[0]["n"] == 3


def test_load_refuses_small_or_shrunken_files(tmp_path, d1, monkeypatch):
    with pytest.raises(SystemExit, match="refusing to load"):
        load(tmp_path, [notice("a" * 32)])
    monkeypatch.setattr(loader, "MIN_ROWS", 1)
    load(tmp_path, [notice(f"{i:032x}") for i in range(10)])
    with pytest.raises(SystemExit, match="database has 10"):
        load(tmp_path, [notice(f"{i:032x}") for i in range(5)])
    assert d1.query("SELECT COUNT(*) AS n FROM opportunities")[0]["n"] == 10


def test_chunks_split_statements_by_size(monkeypatch):
    monkeypatch.setattr(loader, "SQL_CHUNK_BYTES", 10)
    assert list(loader.chunks(["aaaa", "bbbb", "cccc"])) == [["aaaa", "bbbb"], ["cccc"]]
    assert list(loader.chunks([])) == []


def test_same_file_without_legacy_source_hash_writes_zero(tmp_path, d1):
    rows = [notice("a" * 32)]
    load(tmp_path, rows, "--allow-small")
    d1.db.execute("DELETE FROM load_status WHERE key='source_sha256'")
    d1.db.commit()
    before = d1.db.total_changes
    load(tmp_path, rows, "--allow-small")
    assert d1.db.total_changes == before


def test_changed_load_marks_itself_in_progress_until_the_final_status_write(tmp_path, d1, monkeypatch):
    seen = []
    write = d1.execute_file

    def recording(statements):
        write(statements)
        if d1.query("SELECT name FROM sqlite_master WHERE name='load_status'"):
            seen.append((statements, status(d1).get(loader.LOADING_KEY)))

    monkeypatch.setattr(d1, "execute_file", recording)
    load(tmp_path, [notice("a" * 32), notice("b" * 32)], "--allow-small")
    marker = seen[1][1]
    assert dt.datetime.strptime(marker, "%Y-%m-%dT%H:%M:%SZ")  # UTC ISO, the Worker parses it
    assert seen[1][0] == loader.status_sql({loader.LOADING_KEY: marker})
    # Set before the data rows are written, kept while they are, gone with the final status write.
    assert seen[2][1] == marker and any("INSERT INTO opportunities" in s for s in seen[2][0])
    assert seen[-1][1] is None and any("DELETE FROM load_status" in s for s in seen[-1][0])
    assert loader.LOADING_KEY not in status(d1)

    seen.clear()
    load(tmp_path, [notice("a" * 32, Title="Changed")], "--allow-small")
    assert seen[0][1] is not None and seen[0][0] == loader.status_sql({loader.LOADING_KEY: seen[0][1]})
    assert seen[-1][1] is None
    assert status(d1)["updated"] == 1 and status(d1)["removed"] == 1


def test_unchanged_reload_never_sets_the_loading_marker(tmp_path, d1, monkeypatch):
    rows = [notice("a" * 32)]
    load(tmp_path, rows, "--allow-small")
    writes = []
    monkeypatch.setattr(d1, "execute_file", writes.append)
    load(tmp_path, rows, "--allow-small")
    d1.db.execute("DELETE FROM load_status WHERE key='source_sha256'")
    load(tmp_path, rows, "--allow-small")
    assert writes == []


def test_history_logs_silent_edits_ignores_is_latest_flips_and_archives_removed_rows(tmp_path, d1):
    d1.history = SqliteD1()
    first = [
        notice("a" * 32, **{"Sol#": "SOL-HIST-1", "Sub-Tier": "ARMY", "PostedDate": "2026-08-01 09:00:00",
                            "ResponseDeadLine": "2026-10-10T14:00:00-04:00", "SetASideCode": "SBA",
                            "Description": "Line one\nOld PWS scope\nLine three"}),
        notice("b" * 32, **{"Sol#": "SOL-DROP", "PostedDate": "2026-08-15 09:00:00", "Description": "Archived sources sought."}),
        notice("c" * 32, **{"Sol#": "SOL- SIBLING", "Sub-Tier": "ARMY", "PostedDate": "2026-08-05 09:00:00"}),
    ]
    path = tmp_path / "day1.csv"
    path.write_bytes(csv_bytes(first))
    loader.main(["--local", "--csv", str(path), "--file-date", "2026-09-25", "--allow-small"])
    assert d1.history.query("SELECT COUNT(*) AS n FROM archived_opportunities")[0]["n"] == 0
    assert d1.history.query("SELECT COUNT(*) AS n FROM opportunity_changes")[0]["n"] == 0

    # Day 2:
    # - 'a' edited in place (deadline pushed, set-aside dropped, description updated)
    # - 'b' dropped from active CSV (should move to archived_opportunities + FTS)
    # - 'c' untouched, but new sibling amendment 'd' flips 'c'.is_latest 1 -> 0 (must NOT log a fake change!)
    # - 'e' arrives already past archive_date in the CSV (should route directly to archived_opportunities)
    second = [
        notice("a" * 32, **{"Sol#": "SOL-HIST-1", "Sub-Tier": "ARMY", "PostedDate": "2026-08-01 09:00:00",
                            "ResponseDeadLine": "2026-11-15T14:00:00-05:00", "SetASideCode": "",
                            "Description": "Line one\nNew AI PWS scope\nLine three"}),
        notice("c" * 32, **{"Sol#": "SOL- SIBLING", "Sub-Tier": "ARMY", "PostedDate": "2026-08-05 09:00:00"}),
        notice("d" * 32, **{"Sol#": "SOL- SIBLING", "Sub-Tier": "ARMY", "PostedDate": "2026-09-26 09:00:00"}),
        notice("e" * 32, **{"Sol#": "SOL-EXPIRED", "PostedDate": "2026-07-01 09:00:00", "ArchiveDate": "2026-09-20",
                            "Description": "ServiceNow sole source J&A"}),
    ]
    path2 = tmp_path / "day2.csv"
    path2.write_bytes(csv_bytes(second))
    loader.main(["--local", "--csv", str(path2), "--file-date", "2026-09-26", "--allow-small"])

    changes = d1.history.query("SELECT * FROM opportunity_changes")
    assert len(changes) == 1
    chg = changes[0]
    assert chg["notice_id"] == "a" * 32
    assert set(json.loads(chg["changed_fields"])) == {"response_deadline", "set_aside_code", "description"}
    assert json.loads(chg["old_values"])["set_aside_code"] == "SBA"
    assert json.loads(chg["new_values"])["set_aside_code"] is None
    assert "-Old PWS scope" in chg["description_diff"] and "+New AI PWS scope" in chg["description_diff"]

    archived = {r["notice_id"]: r for r in d1.history.query("SELECT * FROM archived_opportunities")}
    assert sorted(archived) == ["b" * 32, "e" * 32]
    assert archived["b" * 32]["archived_on"] == "2026-09-26"
    assert archived["e" * 32]["archived_on"] == "2026-09-20"
    fts_hits = d1.history.query(
        "SELECT o.notice_id FROM archived_opportunities_fts JOIN archived_opportunities o "
        "ON o.rowid = archived_opportunities_fts.rowid WHERE archived_opportunities_fts MATCH '\"ServiceNow\"'"
    )
    assert fts_hits == [{"notice_id": "e" * 32}]

    # Day 3:
    # - 'b' re-activates in active CSV -> removed from archived_opportunities (strict disjointness)
    # - new active amendment 'f' under SOL-EXPIRED supersedes archived 'e' -> archived 'e'.is_latest flips to 0
    third = [
        *second[:3],
        notice("b" * 32, **{"Sol#": "SOL-DROP", "PostedDate": "2026-08-15 09:00:00", "Description": "Re-opened."}),
        notice("f" * 32, **{"Sol#": "SOL-EXPIRED", "PostedDate": "2026-09-27 09:00:00"}),
    ]
    path3 = tmp_path / "day3.csv"
    path3.write_bytes(csv_bytes(third))
    loader.main(["--local", "--csv", str(path3), "--file-date", "2026-09-27", "--allow-small"])
    archived3 = {r["notice_id"]: r for r in d1.history.query("SELECT notice_id, is_latest FROM archived_opportunities")}
    assert sorted(archived3) == ["e" * 32]
    assert archived3["e" * 32]["is_latest"] == 0


def test_history_rolling_three_year_age_off_keeps_recently_closed_long_notices(tmp_path, d1):
    d1.history = SqliteD1()
    # Seed initial load on 2026-09-25 with:
    # - '1': old notice posted >3 yrs ago (2023-05-01) that closes today -> kept because archived_on >= 1yr cutoff
    # - '2': current notice
    day1 = [
        notice("1" * 32, PostedDate="2023-05-01 09:00:00", ArchiveDate="2026-12-01"),
        notice("2" * 32, PostedDate="2026-09-01 09:00:00", ArchiveDate="2026-12-01"),
    ]
    p1 = tmp_path / "r1.csv"
    p1.write_bytes(csv_bytes(day1))
    loader.main(["--local", "--csv", str(p1), "--file-date", "2026-09-25", "--allow-small"])

    # Also pre-insert an aged-out archived row (posted 2023-09-20, archived_on 2023-10-05) and an old change event
    old_arch = dict(d1.query(f"SELECT * FROM opportunities WHERE notice_id = '{'2'*32}'")[0])
    old_arch.update({"notice_id": "9" * 32, "posted_date": "2023-09-20", "posted_at": "2023-09-20 09:00:00",
                     "archive_date": "2023-10-05", "archived_on": "2023-10-05", "source_file": "FY2023.csv"})
    d1.history.execute_file([
        loader.archived_upsert_sql(old_arch),
        "INSERT INTO opportunity_changes (notice_id, solicitation_number, detected_date, detected_at, changed_fields, old_values, new_values) "
        f"VALUES ('{'9'*32}', 'OLD', '2023-09-20', '2023-09-20T00:00:00Z', '[\"title\"]', '{{}}', '{{}}');",
    ])

    # Next day (2026-09-26): '1' drops off active CSV -> moves to history and SURVIVES 3-yr cutoff via 1-yr recent archive grace;
    # '9' (posted 2023-09-20 < 2023-09-26, archived_on 2023-10-05 < 2025-09-26) AGES OFF along with its old change row.
    p2 = tmp_path / "r2.csv"
    p2.write_bytes(csv_bytes([day1[1]]))
    loader.main(["--local", "--csv", str(p2), "--file-date", "2026-09-26", "--allow-small"])

    remaining = [r["notice_id"] for r in d1.history.query("SELECT notice_id FROM archived_opportunities")]
    assert remaining == ["1" * 32]
    assert d1.history.query("SELECT COUNT(*) AS n FROM opportunity_changes")[0]["n"] == 0


def test_six_year_conveyor_rolls_to_older_shard_prunes_beyond_six_years_and_heals_crash_overlap(tmp_path, d1):
    d1.history = SqliteD1()
    d1.history_older = SqliteD1()

    day1 = [
        notice("1" * 32, **{"Sol#": "SOL-6YR", "Sub-Tier": "ARMY", "PostedDate": "2026-09-01 09:00:00", "ArchiveDate": "2026-12-01"}),
    ]
    p1 = tmp_path / "s1.csv"
    p1.write_bytes(csv_bytes(day1))
    loader.main(["--local", "--csv", str(p1), "--file-date", "2026-09-25", "--allow-small"])

    template = dict(d1.query(f"SELECT * FROM opportunities WHERE notice_id = '{'1'*32}'")[0])

    # Seed:
    # - '3' in history: posted 2023-09-20 (>3yr on 2026-09-26, <6yr) -> MUST roll from history -> history_older
    # - '6' in history_older: posted 2020-09-20 (>6yr on 2026-09-26) -> MUST prune from history_older
    # - '5' in history_older: posted 2021-05-01 under SOL-6YR (is_latest=1) -> MUST flip is_latest=0 when new active amendment '2' arrives!
    # - '1' duplicated in history (simulating a partial crashed run before active DB finished) -> MUST self-heal via full sweep!
    row_3yr = {**template, "notice_id": "3" * 32, "solicitation_number": "SOL-ROLL", "posted_date": "2023-09-20",
               "posted_at": "2023-09-20 09:00:00", "archive_date": "2023-10-05", "archived_on": "2023-10-05", "source_file": "FY23.csv"}
    row_crash_dup = {**template, "notice_id": "1" * 32, "archived_on": "2026-09-25", "source_file": "crash.csv"}
    d1.history.execute_file([loader.archived_upsert_sql(row_3yr), loader.archived_upsert_sql(row_crash_dup)])
    # Note: history_status still says archived_notices=0 from day1, so actual_hist_n (2) != 0 triggers crash-recovery sweep!

    row_6yr = {**template, "notice_id": "6" * 32, "solicitation_number": "SOL-TOO-OLD", "posted_date": "2020-09-20",
               "posted_at": "2020-09-20 09:00:00", "archive_date": "2020-10-05", "archived_on": "2020-10-05", "source_file": "FY20.csv"}
    row_5yr = {**template, "notice_id": "5" * 32, "solicitation_number": "SOL-6YR", "posted_date": "2021-05-01",
               "posted_at": "2021-05-01 09:00:00", "archive_date": "2021-06-01", "archived_on": "2021-06-01", "source_file": "FY21.csv", "is_latest": 1}
    d1.history_older.execute_file([loader.archived_upsert_sql(row_6yr), loader.archived_upsert_sql(row_5yr)])

    day2 = [
        day1[0],
        notice("2" * 32, **{"Sol#": "SOL-6YR", "Sub-Tier": "ARMY", "PostedDate": "2026-09-26 09:00:00", "ArchiveDate": "2026-12-01"}),
    ]
    p2 = tmp_path / "s2.csv"
    p2.write_bytes(csv_bytes(day2))
    loader.main(["--local", "--csv", str(p2), "--file-date", "2026-09-26", "--allow-small"])

    hist_rows = d1.history.query("SELECT notice_id, is_latest FROM archived_opportunities")
    assert hist_rows == []  # '3' rolled to older, crash duplicate '1' swept out!

    older_rows = {r["notice_id"]: r["is_latest"] for r in d1.history_older.query("SELECT notice_id, is_latest FROM archived_opportunities")}
    assert older_rows == {"3" * 32: 1, "5" * 32: 0}  # '3' arrived, '6' pruned (>6yr), '5' flipped to is_latest=0 by active '2'!

    older_st = {r["key"]: json.loads(r["value"]) for r in d1.history_older.query("SELECT key, value FROM history_status")}
    assert older_st["archived_notices"] == 2
    assert older_st["latest_versions"] == 1
    assert older_st["explorer_overview_rollup"]["total"] == 1



def test_rolling_a_version_into_the_older_archive_re_marks_its_solicitation(tmp_path, d1):
    """Versions of one solicitation split across the two archive databases: the
    older database's stale "latest" row must flip once the newer version rolls in."""
    d1.history = SqliteD1()
    d1.history_older = SqliteD1()
    day1 = [notice("1" * 32, **{"Sol#": "SOL-KEEP", "Sub-Tier": "ARMY", "PostedDate": "2026-09-01 09:00:00"})]
    p1 = tmp_path / "s1.csv"
    p1.write_bytes(csv_bytes(day1))
    loader.main(["--local", "--csv", str(p1), "--file-date", "2026-09-25", "--allow-small"])
    template = dict(d1.query(f"SELECT * FROM opportunities WHERE notice_id = '{'1'*32}'")[0])

    newer = {**template, "notice_id": "a" * 32, "solicitation_number": "SOL-SPLIT", "posted_date": "2023-09-20",
             "posted_at": "2023-09-20 09:00:00", "archive_date": "2023-10-05", "archived_on": "2023-10-05",
             "source_file": "FY23.csv", "is_latest": 1}
    stale = {**template, "notice_id": "b" * 32, "solicitation_number": "SOL-SPLIT", "posted_date": "2022-03-01",
             "posted_at": "2022-03-01 09:00:00", "archive_date": "2022-04-01", "archived_on": "2022-04-01",
             "source_file": "FY22.csv", "is_latest": 1}
    d1.history.execute_file([loader.archived_upsert_sql(newer)])
    d1.history_older.execute_file([loader.archived_upsert_sql(stale)])

    day2 = [day1[0], notice("2" * 32, **{"Sol#": "SOL-OTHER", "Sub-Tier": "ARMY", "PostedDate": "2026-09-26 09:00:00"})]
    p2 = tmp_path / "s2.csv"
    p2.write_bytes(csv_bytes(day2))
    loader.main(["--local", "--csv", str(p2), "--file-date", "2026-09-26", "--allow-small"])

    older_rows = {r["notice_id"]: r["is_latest"] for r in d1.history_older.query("SELECT notice_id, is_latest FROM archived_opportunities")}
    assert older_rows == {"a" * 32: 1, "b" * 32: 0}


def test_repair_flips_stale_latest_rows_across_live_history_and_older():
    spec_r = importlib.util.spec_from_file_location("repair", ROOT / "scripts/repair_sam_archive_latest.py")
    repair = importlib.util.module_from_spec(spec_r)
    spec_r.loader.exec_module(repair)

    def lite(nid, sol, posted_at, is_latest, notice_type="Solicitation", **extra):
        return {"notice_id": nid, "solicitation_number": sol, "notice_type": notice_type, "sub_tier": "GSA",
                "award_number": extra.get("award_number"), "awardee": extra.get("awardee"),
                "posted_at": posted_at, "is_latest": is_latest}

    live = [lite("l1", "SOL-LIVE", "2026-09-01 10:00:00", 1)]
    history = [lite("h1", "15BFA022R00000020", "2024-02-29 10:00:00", 1),
               lite("h2", "sol-live", "2025-01-01 10:00:00", 1)]
    older = [lite("o1", "15BFA022R00000020", "2022-09-30 10:00:00", 1),
             lite("o2", "SOL-ALONE", "2021-01-01 10:00:00", 1),
             # Two awards under one solicitation are separate notices, not versions.
             lite("o3", "SOL-AW", "2021-02-01 10:00:00", 1, "Award Notice", award_number="A1", awardee="X"),
             lite("o4", "SOL-AW", "2021-03-01 10:00:00", 1, "Award Notice", award_number="A2", awardee="Y")]
    flips = repair.compute_flips(live, [history, older])
    assert flips == [{"h2": 0}, {"o1": 0}]


def test_sam1_rollover_writes_older_before_deleting_from_history(tmp_path, d1, monkeypatch):
    """SAM-1/EXP-2: A transient failure writing HISTORY_DB_OLDER must not lose aged-off notices from HISTORY_DB."""
    d1.history = SqliteD1()
    d1.history_older = SqliteD1()

    day1 = [notice("1" * 32, PostedDate="2026-09-01 09:00:00", ArchiveDate="2026-12-01")]
    p1 = tmp_path / "r1.csv"
    p1.write_bytes(csv_bytes(day1))
    loader.main(["--local", "--csv", str(p1), "--file-date", "2026-09-25", "--allow-small"])

    template = dict(d1.query(f"SELECT * FROM opportunities WHERE notice_id = '{'1'*32}'")[0])
    row_3yr = {**template, "notice_id": "3" * 32, "solicitation_number": "SOL-ROLL-FAIL",
               "posted_date": "2023-09-20", "posted_at": "2023-09-20 09:00:00",
               "archive_date": "2023-10-05", "archived_on": "2023-10-05", "source_file": "FY23.csv"}
    d1.history.execute_file([loader.archived_upsert_sql(row_3yr)])

    real_older_exec = d1.history_older.execute_file
    def fail_on_roll(statements):
        if any("INSERT INTO archived_opportunities" in s for s in statements):
            raise RuntimeError("transient D1 write error on older shard")
        return real_older_exec(statements)

    monkeypatch.setattr(d1.history_older, "execute_file", fail_on_roll)

    day2 = [day1[0], notice("2" * 32, PostedDate="2026-09-26 09:00:00", ArchiveDate="2026-12-01")]
    p2 = tmp_path / "r2.csv"
    p2.write_bytes(csv_bytes(day2))
    with pytest.raises(RuntimeError, match="transient D1 write error"):
        loader.main(["--local", "--csv", str(p2), "--file-date", "2026-09-26", "--allow-small"])

    # Aged-off row must STILL exist in HISTORY_DB because HISTORY_DB_OLDER write failed!
    still_in_hist = [r["notice_id"] for r in d1.history.query("SELECT notice_id FROM archived_opportunities")]
    assert still_in_hist == ["3" * 32]
    assert d1.history_older.query("SELECT notice_id FROM archived_opportunities") == []

    # Next run succeeds: row rolls to HISTORY_DB_OLDER and is then deleted from HISTORY_DB.
    monkeypatch.setattr(d1.history_older, "execute_file", real_older_exec)
    loader.main(["--local", "--csv", str(p2), "--file-date", "2026-09-26", "--allow-small"])
    assert d1.history.query("SELECT notice_id FROM archived_opportunities") == []
    assert [r["notice_id"] for r in d1.history_older.query("SELECT notice_id FROM archived_opportunities")] == ["3" * 32]


def test_sam2_rollup_failure_preserves_prior_and_never_wipes_older_shard(tmp_path, d1, monkeypatch, capsys):
    """SAM-2/EXP-1: Transient rollup failures log cleanly, preserve prior rollups, and never emit partial Years 1-3 mirrors."""
    # 1. Unit check on build_active_archive_mirror: when has_older is True and older_st lacks dropdown rollups,
    #    do not emit archive_explorer_nt_rollups / archive_explorer_sa_rollups.
    hist_st = {
        "archived_notices": 100, "latest_versions": 90, "earliest_posted_date": "2024-01-01",
        "latest_posted_date": "2026-09-25", "loaded_at": "2026-09-26T00:00:00Z",
        "explorer_overview_rollup": {"total": 90, "timeline": [], "agency": [], "notice_type": [], "set_aside": [], "naics": []},
        "explorer_nt_rollups": {"Solicitation": {"total": 90, "timeline": [], "agency": [], "notice_type": [], "set_aside": [], "naics": []}},
        "explorer_sa_rollups": {"SBA": {"total": 10, "timeline": [], "agency": [], "notice_type": [], "set_aside": [], "naics": []}},
    }
    older_partial = {
        "archived_notices": 50, "latest_versions": 45, "earliest_posted_date": "2021-01-01",
        "latest_posted_date": "2023-12-31", "loaded_at": "2026-09-26T00:00:00Z",
        "explorer_overview_rollup": {"total": 45, "timeline": [], "agency": [], "notice_type": [], "set_aside": [], "naics": []},
    }
    mirror = loader.build_active_archive_mirror(hist_st, older_partial)
    assert "archive_explorer_overview_rollup" in mirror
    assert mirror["archive_explorer_overview_rollup"]["total"] == 135
    assert "archive_explorer_nt_rollups" not in mirror
    assert "archive_explorer_sa_rollups" not in mirror

    # 2. End-to-end: seed both shards with valid rollups, then fail build_dropdown_rollups on day 2.
    d1.history = SqliteD1()
    d1.history_older = SqliteD1()
    day1 = [notice("1" * 32, PostedDate="2026-09-01 09:00:00", ArchiveDate="2026-12-01")]
    p1 = tmp_path / "m1.csv"
    p1.write_bytes(csv_bytes(day1))
    loader.main(["--local", "--csv", str(p1), "--file-date", "2026-09-25", "--allow-small"])

    template = dict(d1.query(f"SELECT * FROM opportunities WHERE notice_id = '{'1'*32}'")[0])
    d1.history.execute_file([loader.archived_upsert_sql({
        **template, "notice_id": "a" * 32, "posted_date": "2025-06-01", "posted_at": "2025-06-01 09:00:00",
        "archived_on": "2025-07-01", "source_file": "FY25.csv",
    })])
    d1.history_older.execute_file([loader.archived_upsert_sql({
        **template, "notice_id": "b" * 32, "posted_date": "2022-06-01", "posted_at": "2022-06-01 09:00:00",
        "archived_on": "2022-07-01", "source_file": "FY22.csv",
    })])

    day2 = [day1[0], notice("2" * 32, PostedDate="2026-09-26 09:00:00", ArchiveDate="2026-12-01")]
    p2 = tmp_path / "m2.csv"
    p2.write_bytes(csv_bytes(day2))
    loader.main(["--local", "--csv", str(p2), "--file-date", "2026-09-26", "--allow-small"])
    st2 = status(d1)
    assert st2["archive_explorer_nt_rollups"]["Solicitation"]["total"] == 2

    # Now fail build_dropdown_rollups on both shards on day 3: prior rollups must be preserved and warnings logged!
    def boom(_shard):
        raise RuntimeError("D1 timeout during rollup")
    monkeypatch.setattr(loader, "build_dropdown_rollups", boom)

    day3 = [*day2, notice("3" * 32, PostedDate="2026-09-27 09:00:00", ArchiveDate="2026-12-01")]
    p3 = tmp_path / "m3.csv"
    p3.write_bytes(csv_bytes(day3))
    loader.main(["--local", "--csv", str(p3), "--file-date", "2026-09-27", "--allow-small"])

    captured = capsys.readouterr()
    assert "older archive rollup build failed" in captured.err
    assert "history archive rollup build failed" in captured.err
    st3 = status(d1)
    assert st3["archive_explorer_nt_rollups"]["Solicitation"]["total"] == 2


def test_sam7_d1_run_retries_and_clears_loading_marker_on_failure(tmp_path, d1, monkeypatch):
    """SAM-7: D1.run() retries transient subprocess failures; main() clears loading_started_at on write failure."""
    import subprocess
    calls = []
    sleeps = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) < 3:
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout='[{"results": []}]')

    monkeypatch.setattr(loader.subprocess, "run", fake_run)
    monkeypatch.setattr(loader.time, "sleep", sleeps.append)
    monkeypatch.setattr(loader, "D1_RETRY_BASE_SECONDS", 0.5)

    real_d1 = loader.D1("local")
    out = real_d1.run("--json", "--command", "SELECT 1", capture=True)
    assert out == '[{"results": []}]'
    assert len(calls) == 3
    assert sleeps == [0.5, 1.0]

    # Now verify loading_started_at is cleared if a data chunk write fails in main().
    real_exec = d1.execute_file
    def fail_on_insert(statements):
        if any("INSERT INTO opportunities (" in s for s in statements):
            raise RuntimeError("wrangler chunk write failed")
        return real_exec(statements)

    monkeypatch.setattr(d1, "execute_file", fail_on_insert)
    with pytest.raises(RuntimeError, match="wrangler chunk write failed"):
        load(tmp_path, [notice("a" * 32)], "--allow-small")
    assert loader.LOADING_KEY not in status(d1)


def test_active_overview_rollup_stores_archive_day_rollups_for_live_only(tmp_path, d1):
    """SAM.gov archives a notice early on its archive date (US Eastern), but that day's file still lists it.
    The Worker leaves such notices out of Live only search, so the stored rollup carries per-archive-date
    rollups it can take out, and its Live only overview counts match search."""
    rows = [
        notice("a" * 32),  # archive date well past the window
        notice("b" * 32, ArchiveDate="2026-09-26", Type="Sources Sought", NaicsCode="236220", **{"Department/Ind.Agency": "GENERAL SERVICES ADMINISTRATION"}),
        notice("c" * 32, ArchiveDate="2026-09-27"),
        notice("d" * 32, ArchiveDate="2026-10-04"),  # one day past the covered window
        notice("e" * 32, ArchiveDate=""),
    ]
    load(tmp_path, rows, "--allow-small")
    stored = status(d1)["active_overview_rollup"]
    assert stored["rollup"]["total"] == 5
    assert stored["archive_days_through"] == "2026-10-03"
    days = stored["archive_days"]
    assert sorted(days) == ["2026-09-26", "2026-09-27"]
    first = days["2026-09-26"]
    assert first["total"] == 1
    assert first["notice_type"] == [{"value": "Sources Sought", "count": 1}]
    assert first["agency"] == [{"value": "GENERAL SERVICES ADMINISTRATION", "count": 1}]
    assert first["naics"] == [{"value": "236220", "count": 1}]
    assert first["timeline"] == [{"value": "2026-09", "count": 1}]
    # Same buckets as the stored rollup's own query, for the rows due that day.
    live = {r["k"]: r for r in d1.query(loader.ACTIVE_OVERVIEW_SQL.replace("WHERE o.is_latest = 1", "WHERE o.is_latest = 1 AND o.archive_date = '2026-09-27'"))}
    assert days["2026-09-27"]["total"] == 1 and live["nt"]["count"] == 1


def test_a_load_that_fails_part_way_resumes_and_never_leaves_mixed_rows_unmarked(tmp_path, d1, monkeypatch):
    """Owner-requested fix (2026-12-21): a load that failed after some chunks cleared the loading marker,
    so rows from the new file were served under the old file_date with no sign until the next run."""
    sleeps = []
    monkeypatch.setattr(loader.time, "sleep", sleeps.append)
    monkeypatch.setattr(loader, "SQL_CHUNK_BYTES", 1)  # one statement per chunk
    load(tmp_path, [notice("a" * 32)], "--allow-small")
    real_exec = d1.execute_file
    inserts = {"n": 0}

    def flaky(fail_times):
        def execute(statements):
            if any("INSERT INTO opportunities (" in s for s in statements):
                inserts["n"] += 1
                if 2 <= inserts["n"] <= 1 + fail_times:  # the second data chunk fails fail_times times
                    raise RuntimeError("D1 blip")
            return real_exec(statements)
        return execute

    # A blip: resumed from the failed chunk, the load finishes with the new file date and no marker.
    monkeypatch.setattr(d1, "execute_file", flaky(1))
    path = tmp_path / "opps.csv"
    path.write_bytes(csv_bytes([notice("b" * 32), notice("c" * 32), notice("d" * 32)]))
    loader.main(["--local", "--csv", str(path), "--file-date", "2026-09-27", "--allow-small"])
    st = status(d1)
    assert st["file_date"] == "2026-09-27" and loader.LOADING_KEY not in st and loader.INCOMPLETE_KEY not in st
    assert sleeps == [loader.RESUME_WAITS[0]]
    assert {r["notice_id"] for r in d1.query("SELECT notice_id FROM opportunities")} == {"b" * 32, "c" * 32, "d" * 32}

    # It keeps failing: the marker stays (the Worker says "refreshing", never mixed rows under the old
    # date) and load_incomplete says which file was part-written.
    inserts["n"] = 0
    sleeps.clear()
    monkeypatch.setattr(d1, "execute_file", flaky(99))
    path.write_bytes(csv_bytes([notice("e" * 32), notice("f" * 32), notice("g" * 32)]))
    with pytest.raises(RuntimeError, match="D1 blip"):
        loader.main(["--local", "--csv", str(path), "--file-date", "2026-09-28", "--allow-small"])
    st = status(d1)
    assert sleeps == list(loader.RESUME_WAITS)
    assert st["file_date"] == "2026-09-27" and st[loader.LOADING_KEY]
    note = st[loader.INCOMPLETE_KEY]
    assert note["file_date_part_written"] == "2026-09-28" and 0 < note["steps_written"] < note["steps"]
    assert "D1 blip" in note["error"]

    # The next good load clears both.
    monkeypatch.setattr(d1, "execute_file", real_exec)
    loader.main(["--local", "--csv", str(path), "--file-date", "2026-09-28", "--allow-small"])
    st = status(d1)
    assert st["file_date"] == "2026-09-28" and loader.LOADING_KEY not in st and loader.INCOMPLETE_KEY not in st
