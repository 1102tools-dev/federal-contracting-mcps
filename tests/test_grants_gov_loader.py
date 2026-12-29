"""Offline cases for the Grants.gov daily loader (no network; standard library plus pytest).

    python3 -m pytest -q tests/test_grants_gov_loader.py
"""
import contextlib
import datetime as dt
import http.server
import importlib.util
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/load_grants_gov.py"
FIXTURE = ROOT / "tests/fixtures/grants_gov/GrantsDBExtract20261228v2.xml"
RECORDS = 11

spec = importlib.util.spec_from_file_location("load_grants_gov", SCRIPT)
loader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(loader)


@pytest.fixture(autouse=True)
def small_file(monkeypatch):
    monkeypatch.setattr(loader, "MIN_GRANTS", 5)
    monkeypatch.setattr(loader, "RETRY_SECONDS", 0)
    monkeypatch.setenv("SQLITE_TMPDIR", "")  # load() sets it; put back after each case


@pytest.fixture
def db_path(tmp_path):
    folder = tmp_path / "db"
    folder.mkdir()
    return folder / "grants-gov.sqlite"


def rows(path, sql, *args):
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(sql, args)]


def column(path, sql, *args):
    return [next(iter(row.values())) for row in rows(path, sql, *args)]


def only_the_database(path):
    return [item.name for item in path.parent.iterdir()] == [path.name]


def edition(tmp_path, date, keep=RECORDS, edit=lambda text: text):
    """The fixture as another day's file, with only its first `keep` records."""
    text = FIXTURE.read_text(encoding="utf-8")
    parts = re.split(r"(?=^    <Opportunity(?:Synopsis|Forecast)Detail_1_0>)", text, flags=re.M)
    assert len(parts) == RECORDS + 1
    body = "".join(parts[: keep + 1]).replace("</Grants>\n", "") + "</Grants>\n"
    path = tmp_path / f"GrantsDBExtract{date}v2.xml"
    path.write_text(edit(body), encoding="utf-8")
    return path


def zipped(xml):
    path = xml.with_suffix(".zip")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(xml, xml.name)
    return path


# --- Parsing and cleaning ---------------------------------------------------------


def test_every_record_is_stored_with_its_values(db_path):
    assert loader.load(db_path, FIXTURE) is True
    assert only_the_database(db_path)
    grant = rows(db_path, "SELECT * FROM grants WHERE id = 1001")[0]
    assert grant["title"] == "Coastal Wildfire Smoke & Health Research"
    assert (grant["number"], grant["record_type"], grant["opportunity_category"]) == ("TEST-NIH-001", "synopsis", "D")
    assert (grant["post_date"], grant["close_date"], grant["archive_date"], grant["last_updated"]) == (
        "2026-12-01", "2027-02-15", "2027-03-17", "2026-12-02")
    assert (grant["award_ceiling"], grant["award_floor"], grant["total_funding"], grant["expected_awards"]) == (
        500_000, 0, 120_000_000_000, 10)
    assert grant["cost_sharing"] == 0 and grant["fiscal_year"] is None
    assert grant["description"] == ("Studies of smoke.\nApplicants need p < 0.05 & a plan.\nSecond line.\n"
                                    "Third line \u2013 end.")
    assert grant["eligibility_text"] == "Who may apply:\n\n- Universities\n\n- See the Guide (https://example.gov/guide)"
    assert grant["contact_text"] == "Pat Example <pat@example.gov>\n555-0100"
    assert grant["contact_email_label"] == "Program contact"
    assert grant["more_info_url"] == "https://example.gov/view?a=1&section=2&copy=3"


def test_repeated_values_are_kept_once_each(db_path):
    loader.load(db_path, FIXTURE)
    assert column(db_path, "SELECT code FROM grant_instrument WHERE grant_id = 1001") == ["CA", "G"]
    assert column(db_path, "SELECT code FROM grant_category WHERE grant_id = 1001") == ["ENV", "HL"]
    assert column(db_path, "SELECT code FROM grant_eligibility WHERE grant_id = 1001") == ["06", "20", "25"]
    assert column(db_path, "SELECT number FROM grant_cfda WHERE grant_id = 1001") == ["93.103", "93.846"]


def test_forecasts_keep_their_estimates(db_path):
    loader.load(db_path, FIXTURE)
    grant = rows(db_path, "SELECT * FROM grants WHERE id = 2001")[0]
    assert (grant["record_type"], grant["fiscal_year"], grant["cost_sharing"]) == ("forecast", 2027, 1)
    assert (grant["est_post_date"], grant["est_close_date"], grant["est_award_date"], grant["est_project_start_date"]) == (
        "2027-03-01", "2027-05-01", "2027-08-01", "2027-09-01")
    assert grant["est_close_date_explanation"] == "Due by 11:59 p.m."
    assert (grant["contact_name"], grant["contact_phone"]) == ("Sam Example", "(555) 555-0101")
    assert grant["close_date"] is None and grant["archive_date"] is None


def test_missing_and_unreadable_values_are_null(db_path):
    loader.load(db_path, FIXTURE)
    grant = rows(db_path, "SELECT * FROM grants WHERE id = 1003")[0]
    for name in ("post_date", "close_date", "award_ceiling", "cost_sharing", "description", "agency_code",
                 "top_agency_code", "top_agency_name"):
        assert grant[name] is None, name


@pytest.mark.parametrize("raw, wanted", [
    (None, None),
    ("  \n ", None),
    ("&amp;amp;lt;b&amp;amp;gt;bold&amp;lt;/b&amp;gt;", "bold"),
    ("A&nbsp;B &#8217; C\u200b\u00a0D", "A B \u2019 C D"),
    ("R&D, AT&T; 5 < 6 > 4", "R&D, AT&T; 5 < 6 > 4"),
    ("mail <your name> or <a@b.gov>", "mail <your name> or <a@b.gov>"),
    ("\uf0b7 one\r\n\uf0b7 two", "\u2022 one\n\u2022 two"),
    ('<a href="https://x.gov/a">https://x.gov/a</a>', "https://x.gov/a"),
    ('see <a href="https://x.gov/a for more', "see https://x.gov/a for more"),
    ("<style>p {}</style><!-- x --><p class='a>b'>one</p>\n\n\n\n<p>two</p>", "one\n\ntwo"),
    ("a\x00\x9db\ud7ff", "ab\ud7ff"),
])
def test_clean(raw, wanted):
    assert loader.clean(raw) == wanted


def test_dates_and_numbers():
    assert loader.iso_date("02292024") == "2024-02-29"
    assert [loader.iso_date(v) for v in ("02292023", "2024-02-29", "", None, "00000000")] == [None] * 5
    assert [loader.integer(v) for v in ("0", "$1,500", "1500.00", "-5", "n/a", None)] == [0, 1500, 1500, None, None, None]


# --- Labels, search, indexes ------------------------------------------------------


def test_every_code_has_a_label_and_unlisted_agencies_use_their_code(db_path):
    loader.load(db_path, FIXTURE)
    for table, kind in (("grant_instrument", "instrument"), ("grant_category", "category"), ("grant_eligibility", "eligibility")):
        assert column(db_path, f"SELECT DISTINCT code FROM {table} WHERE code NOT IN "
                               "(SELECT code FROM labels WHERE kind = ?)", kind) == []
    names = {row["top_agency_code"]: row["top_agency_name"] for row in rows(
        db_path, "SELECT DISTINCT top_agency_code, top_agency_name FROM grants WHERE top_agency_code IS NOT NULL")}
    assert names["USDOT"] == "Department of the Treasury" and names["DOT"] == "Department of Transportation"
    assert names["HHS"] == "Department of Health and Human Services" and names["ZZTOP"] == "ZZTOP"
    labels = {row["code"]: row["label"] for row in rows(db_path, "SELECT code, label FROM labels WHERE kind = 'top_agency'")}
    assert names.items() <= labels.items()


def test_a_new_code_or_element_is_reported_not_dropped(db_path, tmp_path, capsys):
    source = edition(tmp_path, "20261228", edit=lambda text: text.replace(
        "<EligibleApplicants>06<", "<EligibleApplicants>77<").replace("<Version>Synopsis 2</Version>", "<NewField>x</NewField>"))
    loader.load(db_path, source)
    out = capsys.readouterr().out
    assert "codes with no label: eligibility 77" in out and "not stored: NewField" in out
    assert "77" in column(db_path, "SELECT code FROM grant_eligibility WHERE grant_id = 1001")


@pytest.mark.parametrize("query, wanted", [
    ("wildfires", [1001]),                    # stemmed title
    ("resume", [1007]),                       # accents ignored
    ('"93.103"', [1001]),                     # assistance listing
    ('"TEST-DOI-002"', [1002]),               # opportunity number
    ('"National Park Service"', [1002]),      # agency name
    ("smoke applicants plan", [1001]),        # words across title and description
    ("smoke kenya", []),
])
def test_full_text_search(db_path, query, wanted):
    loader.load(db_path, FIXTURE)
    assert column(db_path, "SELECT rowid FROM grants_fts WHERE grants_fts MATCH ?", query) == wanted


def test_the_filters_use_indexes(db_path):
    loader.load(db_path, FIXTURE)
    for where in ("FROM grant_instrument WHERE code = 'G'", "FROM grant_category WHERE code = 'HL'",
                  "FROM grant_eligibility WHERE code = '06'", "FROM grant_cfda WHERE number >= '93' AND number < '94'",
                  "FROM grants WHERE number = 'x'", "FROM grants WHERE number = 'x' COLLATE NOCASE",
                  "FROM grants WHERE post_date > '2026'", "FROM grants WHERE close_date > '2026'",
                  "FROM grants WHERE archive_date > '2026'", "FROM grants WHERE top_agency_code = 'HHS'",
                  "FROM grants WHERE agency_code = 'NSF'", "FROM grants WHERE award_ceiling > 5"):
        plan = " ".join(row["detail"] for row in rows(db_path, f"EXPLAIN QUERY PLAN SELECT 1 {where}"))
        assert "SEARCH" in plan and "INDEX" in plan, (where, plan)


def test_meta_and_file_settings(db_path):
    loader.load(db_path, FIXTURE)
    meta = {row["key"]: row["value"] for row in rows(db_path, "SELECT key, value FROM meta")}
    assert set(meta) == {"file_date", "loaded_at", "total", "current"}
    assert (meta["file_date"], meta["total"], meta["current"]) == ("2026-12-28", str(RECORDS), "1")
    assert dt.datetime.fromisoformat(meta["loaded_at"].replace("Z", "+00:00")).tzinfo
    assert column(db_path, "PRAGMA journal_mode") == ["delete"]  # readable from a read-only mount
    assert db_path.stat().st_mode & 0o777 == 0o644
    assert column(db_path, "SELECT count(*) FROM sqlite_stat1")[0] > 0


def test_schema_matches_the_server():
    """The server's own schema.sql, once it is in the tree, has the same tables and columns."""
    served = ROOT / "deploy/grants-gov/schema.sql"
    if not served.exists():
        pytest.skip("deploy/grants-gov/schema.sql is not in this tree")

    def columns(sql):
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.executescript(sql)
            tables = [name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            return {table: [tuple(row[1:]) for row in db.execute(f"PRAGMA table_info({table})")] for table in tables}

    wanted, built = columns(served.read_text(encoding="utf-8")), columns(loader.SCHEMA)
    assert {table: built.get(table) for table in wanted} == wanted


# --- Swap, skip, safety gate, cleanup ---------------------------------------------


def test_a_newer_file_replaces_the_database_whole(db_path, tmp_path):
    loader.load(db_path, FIXTURE)
    before = db_path.stat().st_ino
    with contextlib.closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as reader:
        assert reader.execute("SELECT count(*) FROM grants").fetchone() == (RECORDS,)
        assert loader.load(db_path, edition(tmp_path, "20261229", keep=10)) is True
        assert reader.execute("SELECT count(*) FROM grants").fetchone() == (RECORDS,)  # an open reader is undisturbed
    assert db_path.stat().st_ino != before
    assert column(db_path, "SELECT count(*) FROM grants") == [10]
    assert only_the_database(db_path)


def test_the_same_or_an_older_file_is_skipped_unless_forced(db_path, tmp_path):
    loader.load(db_path, FIXTURE)
    before = db_path.stat().st_ino
    assert loader.load(db_path, FIXTURE) is False
    assert loader.load(db_path, edition(tmp_path, "20261227")) is False
    assert db_path.stat().st_ino == before
    assert loader.load(db_path, FIXTURE, force=True) is True
    assert db_path.stat().st_ino != before and only_the_database(db_path)


def refused(db_path, source, message, capsys):
    before = db_path.read_bytes() if db_path.exists() else None
    assert loader.main(["--db", str(db_path), "--file", str(source)]) == 1
    out = capsys.readouterr().out
    assert "FAILED" in out and message in out, out
    assert (db_path.read_bytes() if db_path.exists() else None) == before
    assert [item.name for item in db_path.parent.iterdir()] == ([db_path.name] if before else [])


def test_too_few_grants_are_refused_unless_forced(db_path, monkeypatch, capsys):
    monkeypatch.setattr(loader, "MIN_GRANTS", 50_000)
    refused(db_path, FIXTURE, "only 11 grants", capsys)
    assert loader.main(["--db", str(db_path), "--file", str(FIXTURE), "--force"]) == 0
    assert only_the_database(db_path)


def test_a_shrunken_file_is_refused_unless_forced(db_path, tmp_path, capsys):
    loader.load(db_path, FIXTURE)
    small = edition(tmp_path, "20261229", keep=8)
    refused(db_path, small, "more than 20% fewer", capsys)
    assert loader.main(["--db", str(db_path), "--file", str(small), "--force"]) == 0
    assert column(db_path, "SELECT count(*) FROM grants") == [8]


def test_a_changed_format_is_refused(db_path, tmp_path, capsys):
    loader.load(db_path, FIXTURE)
    renamed = edition(tmp_path, "20261229", edit=lambda text: text.replace("OpportunityNumber>TEST-1009", "Number>TEST-1009"))
    renamed.write_text(re.sub(r"<Number>(TEST-1009)</OpportunityNumber>", r"<Number>\1</Number>", renamed.read_text()))
    refused(db_path, renamed, "could not be read", capsys)


def test_a_search_index_that_does_not_match_is_refused_even_when_forced(db_path, tmp_path):
    new = tmp_path / "new.sqlite"
    counts = loader.build(FIXTURE, dt.date(2026, 12, 28), new)
    with contextlib.closing(sqlite3.connect(new)) as db, db:
        db.execute("INSERT INTO grants_fts (rowid, title) VALUES (5, 'extra')")
    with pytest.raises(loader.Refused, match="search index"):
        loader.check(new, counts, 0, force=True)


@pytest.mark.parametrize("damage", ["cut", "zip", "two", "date"])
def test_a_damaged_file_leaves_the_live_database(db_path, tmp_path, damage, capsys):
    loader.load(db_path, FIXTURE)
    source = edition(tmp_path, "20261229")
    if damage == "cut":
        source.write_text(source.read_text()[:-400])
        message = "ParseError"
    elif damage == "zip":
        source = zipped(source)
        data = bytearray(source.read_bytes())
        data[len(data) // 3] ^= 0xFF
        source.write_bytes(data)
        message = "FAILED"
    elif damage == "two":
        source = zipped(source)
        with zipfile.ZipFile(source, "a") as archive:
            archive.writestr("other.xml", "<x/>")
        message = "expected one XML"
    else:
        source = source.rename(tmp_path / "grants.xml")
        message = "no GrantsDBExtractYYYYMMDD date"
    refused(db_path, source, message, capsys)


def test_leftovers_of_a_killed_run_are_removed(db_path):
    work = db_path.with_name("grants-gov.sqlite.work")
    work.mkdir()
    (work / "grants-gov.sqlite").write_bytes(b"half a database")
    loader.load(db_path, FIXTURE)
    assert only_the_database(db_path)


def test_an_unreadable_live_database_is_replaced(db_path, capsys):
    db_path.write_bytes(b"not a database, but long enough to be read as one" * 20)
    loader.load(db_path, FIXTURE)
    assert "cannot be read" in capsys.readouterr().out
    assert column(db_path, "SELECT count(*) FROM grants") == [RECORDS]


def test_a_second_run_at_the_same_time_skips(db_path, capsys):
    with loader.only_run(db_path.parent), pytest.raises(SystemExit) as stopped:
        loader.load(db_path, FIXTURE)
    assert stopped.value.code == 0 and "another load is running" in capsys.readouterr().out


# --- Download ---------------------------------------------------------------------


@pytest.fixture
def site(monkeypatch):
    """A local stand-in for the file's address. site.files maps a name to bytes or a list of answers."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            name = self.path.rpartition("/")[2]
            site.asked.append((name, self.headers["User-Agent"]))
            answer = site.files.get(name, 403)
            if isinstance(answer, list):
                answer = answer.pop(0)
            if isinstance(answer, int):
                self.send_error(answer)
                return
            body, length = answer if isinstance(answer, tuple) else (answer, len(answer))
            self.send_response(200)
            self.send_header("Content-Length", str(length))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    site.files, site.asked = {}, []
    threading.Thread(target=site.serve_forever, daemon=True).start()
    monkeypatch.setattr(loader, "URL", f"http://127.0.0.1:{site.server_port}/GrantsDBExtract{{:%Y%m%d}}v2.zip")
    monkeypatch.setattr(loader, "eastern_today", lambda: dt.date(2026, 12, 30))
    yield site
    site.shutdown()
    site.server_close()


def test_the_newest_posted_file_is_downloaded_once(db_path, tmp_path, site):
    site.files["GrantsDBExtract20261228v2.zip"] = zipped(shutil.copy(FIXTURE, tmp_path / FIXTURE.name)).read_bytes()
    assert loader.load(db_path) is True
    assert [name[15:23] for name, _ in site.asked] == ["20261230", "20261229", "20261228"]
    assert {agent for _, agent in site.asked} == {"grants-gov-daily-loader/1.0"}
    assert only_the_database(db_path)
    site.asked.clear()
    assert loader.load(db_path) is False  # only asks for days newer than the one loaded
    assert [name[15:23] for name, _ in site.asked] == ["20261230", "20261229"]


def test_nothing_posted_for_days_fails(db_path, site, capsys):
    assert loader.main(["--db", str(db_path)]) == 1
    assert "no daily file posted for 2026-12-25 to 2026-12-30" in capsys.readouterr().out
    assert len(site.asked) == 6 and list(db_path.parent.iterdir()) == []


def test_a_broken_download_is_tried_again(db_path, tmp_path, site):
    body = zipped(shutil.copy(FIXTURE, tmp_path / FIXTURE.name)).read_bytes()
    name = "GrantsDBExtract20261230v2.zip"
    site.files[name] = [503, (body[:100], len(body)), body]
    assert loader.load(db_path) is True
    assert len(site.asked) == 3 and only_the_database(db_path)


def test_a_download_that_keeps_failing_leaves_the_live_database(db_path, site, capsys):
    loader.load(db_path, FIXTURE)
    before = db_path.stat().st_ino
    site.files["GrantsDBExtract20261230v2.zip"] = 503
    assert loader.main(["--db", str(db_path)]) == 1
    assert "download failed 3 times" in capsys.readouterr().out
    assert len(site.asked) == 3 and db_path.stat().st_ino == before and only_the_database(db_path)


# --- The unit ---------------------------------------------------------------------


def test_the_unit_runs_the_script_as_installed(db_path):
    unit = (ROOT / "deploy/origin/grants-gov-sync.service").read_text()
    assert ("ExecStart=/usr/bin/python3 -I /opt/mcp-origin/sync/load_grants_gov.py "
            "--db /var/lib/grants-gov-copy/db/grants-gov.sqlite\n") in unit
    for setting in ("User=origin", "Group=origin", "OnFailure=origin-copy-check.service", "ProtectSystem=strict",
                    "ReadWritePaths=/var/lib/grants-gov-copy", "ConditionPathIsDirectory=/var/lib/grants-gov-copy/db"):
        assert f"\n{setting}\n" in unit, setting
    timer = (ROOT / "deploy/origin/grants-gov-sync.timer").read_text()
    assert re.findall(r"^OnCalendar=(.*)$", timer, re.M) == ["*-*-* 10:30:00 UTC", "*-*-* 16:30:00 UTC"]
    assert "Persistent=true" in timer
    # -I: standard library only, nothing beside the script.
    done = subprocess.run([sys.executable, "-I", str(SCRIPT), "--db", str(db_path), "--file", str(FIXTURE), "--force"],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "loaded 2026-12-28: 11 grants" in done.stdout
