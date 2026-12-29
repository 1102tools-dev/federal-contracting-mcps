"""Offline cases for the Grants.gov daily loader (no network; standard library plus pytest).

    python3 -m pytest -q tests/test_grants_gov_loader.py
"""
import contextlib
import datetime as dt
import http.server
import importlib.util
import io
import json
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
    ("wildfire", [1001]),                     # a word of the title
    ("wildfires", []),                        # as written: src/keywords.ts asks for plurals too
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


# --- A change in the file's format ------------------------------------------------

ISO = lambda text: re.sub(r"(Date>)(\d\d)(\d\d)(\d{4})<", r"\1\4-\2-\3<", text)  # noqa: E731
CHANGED_FORMATS = {
    "dates as YYYY-MM-DD": (ISO, ["post_date: 11 of 11 values could not be read", "close_date: "]),
    "close date renamed": (lambda text: text.replace("CloseDate>", "ClosingDate>"), ["close_date: ", "synopsis records lost their value"]),
    "forecast tag renamed": (lambda text: text.replace("ForecastDetail_1_0", "ForecastDetail_2_0"), ["0 forecast records, 2 in the live database"]),
    "USD 500000 and Yes.": (
        lambda text: re.sub(r"(CostSharingOrMatchingRequirement>)(Yes|No)<", r"\1\2.<", re.sub(r"(Award(?:Ceiling|Floor)>)\$?(\d)", r"\1USD \2", text)),
        ["cost_sharing: 10 of 10 values could not be read", "synopsis records lost their value", "cost_sharing: 2 of 2 forecast records lost their value"]),
    "description renamed": (lambda text: text.replace("Description>", "SynopsisDescription>"),
                            ["description: 8 of 8 synopsis records lost their value", "description: 2 of 2 forecast records lost their value"]),
    "assistance listings renamed": (lambda text: text.replace("CFDANumbers>", "AssistanceListingNumbers>"),
                                    ["assistance_listing: ", "synopsis records lost their value"]),
    "a forecast date renamed": (lambda text: text.replace("EstimatedSynopsisCloseDate>", "EstimatedCloseDate>"),
                                ["est_close_date: 2 of 2 forecast records lost their value"]),
    "forecast dates as MM/DD/YYYY": (lambda text: re.sub(r"(<Estimated\w*Date>)(\d\d)(\d\d)(\d{4})<", r"\1\2/\3/\4<", text),
                                     ["est_close_date: 2 of 2 values could not be read", "est_award_date: 2 of 2 forecast records lost their value"]),
    "category codes spelled out": (lambda text: re.sub(r"(<OpportunityCategory>\w)<", r"\1.<", text),
                                   ["opportunity_category: ", "values could not be read"]),
}


@pytest.mark.parametrize("change", CHANGED_FORMATS)
def test_a_file_whose_format_changed_is_refused_not_loaded_with_blank_fields(db_path, tmp_path, monkeypatch, capsys, change):
    monkeypatch.setattr(loader, "MIN_ODD", 2)  # the fixture has 11 records
    edit, messages = CHANGED_FORMATS[change]
    loader.load(db_path, FIXTURE)
    capsys.readouterr()
    altered = edition(tmp_path, "20261229", edit=edit)
    assert altered.read_text() != edition(tmp_path, "20261230").read_text()
    refused(db_path, altered, "the file's format may have changed", capsys)
    with pytest.raises(loader.Refused) as why:
        loader.load(db_path, altered)
    for message in messages:
        assert message in str(why.value), why.value
    assert loader.main(["--db", str(db_path), "--file", str(altered), "--force"]) == 0
    assert "loaded because of --force" in capsys.readouterr().out


def test_the_format_check_covers_every_stored_field():
    stored = {column for column, _ in loader.FIELDS.values()} - {"number", "title"}
    assert set(loader.KEY_FIELDS) == stored | {"instrument", "category", "eligibility", "assistance_listing"}


def test_forecasts_that_are_posted_may_lose_their_estimated_dates(db_path, tmp_path, monkeypatch):
    monkeypatch.setattr(loader, "MIN_ODD", 2)
    loader.load(db_path, FIXTURE)
    posted = edition(tmp_path, "20261229", edit=lambda text: re.sub(
        r"\s*<Estimated(\w*)>[^<]*</Estimated\1>", "", text).replace("ForecastDetail", "SynopsisDetail"))
    with pytest.raises(loader.Refused) as why:
        loader.load(db_path, posted)
    assert "0 forecast records" in str(why.value) and "lost their value" not in str(why.value), why.value


def test_the_first_load_refuses_unreadable_values_too(db_path, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(loader, "MIN_ODD", 2)
    refused(db_path, edition(tmp_path, "20261229", edit=ISO), "could not be read", capsys)


def test_an_ordinary_day_passes_the_format_check_and_logs_each_field(db_path, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(loader, "MIN_ODD", 2)
    loader.load(db_path, FIXTURE)
    capsys.readouterr()
    # One record loses its close date, as when an agency makes a deadline open-ended.
    normal = edition(tmp_path, "20261229", edit=lambda text: re.sub(r"\s*<CloseDate>\d+</CloseDate>", "", text, count=1))
    assert loader.load(db_path, normal) is True
    out = capsys.readouterr().out
    for field in loader.KEY_FIELDS:
        assert f"field {field}: " in out, field
    assert re.search(r"field close_date: \d+ opportunities have it, 0 of \d+ values unreadable, 1 of \d+ newly blank", out), out
    assert "record type forecast: 2 (was 2)" in out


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
            "--db /var/lib/grants-gov-copy/db/grants-gov.sqlite --d1 "
            "--d1-status /var/lib/grants-gov-copy/d1-status.json\n") in unit
    assert "\nEnvironmentFile=-/etc/sam-history/d1.env\n" in unit  # optional: the load itself needs no key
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


# --- The D1 copy ------------------------------------------------------------------


class FakeD1:
    """The D1 HTTP API over SQLite: one transaction a request, string parameters, D1's size limits."""

    def __init__(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.requests = []
        self.fail_at = None  # the request that gets no answer
        self.commit_first = False  # ... although it was carried out

    def post(self, body):
        batch = json.loads(body)["batch"]
        self.requests.append(batch)
        lost = self.fail_at == len(self.requests)
        if lost and not self.commit_first:
            raise loader.D1Error("no answer")
        results = []
        self.db.execute("BEGIN")
        try:
            for statement in batch:
                assert len(statement["sql"].encode()) <= 100_000 and len(statement["params"]) <= 100
                assert all(isinstance(p, str) and len(p.encode()) <= 2_000_000 for p in statement["params"])
                before = self.db.total_changes
                found = [dict(row) for row in self.db.execute(statement["sql"], statement["params"])]
                results.append({"results": found, "meta": {"rows_written": self.db.total_changes - before}})
        except sqlite3.Error as error:
            self.db.execute("ROLLBACK")
            return {"success": False, "errors": [str(error)]}
        self.db.execute("COMMIT")
        if lost:
            raise loader.D1Error("no answer")
        return {"success": True, "result": results}

    def client(self):
        return loader.D1(post=self.post)


TABLES = ("grants", "grant_instrument", "grant_category", "grant_eligibility", "grant_cfda", "labels", "meta")
WORDS = ("research", "title : wildfire", "smoke AND studies", '"93 103"', "zebrafish", "agency_name : health")


def content(db):
    """Every row the server reads, and what the keyword index answers, scores included."""
    out = {table: sorted(map(repr, (tuple(row) for row in db.execute(f"SELECT * FROM {table}")))) for table in TABLES}
    out["fts"] = [[(row[0], round(row[1], 9)) for row in db.execute(
        "SELECT rowid, bm25(grants_fts, 10.0, 1.0, 5.0, 3.0, 3.0) FROM grants_fts WHERE grants_fts MATCH ? ORDER BY rowid", (word,))]
        for word in WORDS]
    out["indexed"] = db.execute("SELECT count(*) FROM grants_fts_docsize").fetchone()[0]
    return out


def same(d1, path):
    with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as live:
        assert content(d1.db) == content(live)


def sent(d1, since=0):
    """The opportunity ids written since a request, from the rows put in grant_sync."""
    return sorted(pair[0] for batch in d1.requests[since:] for statement in batch
                  if statement["sql"].startswith("INSERT INTO grant_sync") for pair in json.loads(statement["params"][0]))


@pytest.fixture
def d1(db_path):
    """A D1 copy that matches the fixture's load."""
    loader.load(db_path, FIXTURE)
    fake = FakeD1()
    assert loader.sync_d1(db_path, fake.client(), first=True) == "2026-12-28"
    return fake


def changed_edition(tmp_path, date="20261229"):
    """The next day: one record's title, number and listings changed, the last record gone, one new."""
    def edit(text):
        first = re.search(r"    <OpportunitySynopsisDetail_1_0>.*?</OpportunitySynopsisDetail_1_0>\n", text, re.S)[0]
        assert "<OpportunityID>1001<" in first
        new = first.replace(">1001<", ">9001<").replace("TEST-NIH-001", "TEST-NEW-001")
        amended = first.replace("Coastal", "Zebrafish").replace("93.846", "10.001")
        assert new != first and amended.count("Zebrafish") and "10.001" in amended
        return text.replace(first, amended + new)
    return edition(tmp_path, date, keep=RECORDS - 1, edit=edit)


def test_first_load_fills_d1_with_the_same_rows_and_search_index(d1, db_path):
    same(d1, db_path)
    built = {row[0] for row in d1.db.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL")}
    assert built == set(re.findall(r"CREATE INDEX (\w+)", loader.INDEXES))


def test_a_run_with_no_changes_writes_nothing(d1, db_path):
    client = d1.client()
    loader.sync_d1(db_path, client)
    assert client.written == 0


def test_only_the_changed_opportunities_are_written(d1, db_path, tmp_path, capsys):
    gone = set(column(db_path, "SELECT id FROM grants"))
    loader.load(db_path, changed_edition(tmp_path))
    gone -= set(column(db_path, "SELECT id FROM grants"))
    assert len(gone) == 1
    before = len(d1.requests)
    assert loader.sync_d1(db_path, d1.client()) == "2026-12-29"
    assert sent(d1, before) == [1001, 9001]
    assert "1 opportunities to add, 1 to change, 1 to remove" in capsys.readouterr().out
    same(d1, db_path)
    assert content(d1.db)["fts"][WORDS.index("zebrafish")]  # the new title is found
    assert d1.db.execute("SELECT count(*) FROM grants_fts WHERE grants_fts MATCH 'title : coastal'").fetchone()[0] == 1  # only 9001's


def test_a_changed_listed_value_alone_is_a_change(d1, db_path, tmp_path):
    loader.load(db_path, edition(tmp_path, "20261229", edit=lambda text: text.replace("93.846", "10.001", 1)))
    before = len(d1.requests)
    loader.sync_d1(db_path, d1.client())
    assert len(sent(d1, before)) == 1
    same(d1, db_path)


def test_a_changed_label_is_written(d1, db_path, monkeypatch, tmp_path):
    monkeypatch.setitem(loader.LABELS["instrument"], "G", "Grant (renamed)")
    monkeypatch.delitem(loader.LABELS["category"], "OZ")
    loader.load(db_path, edition(tmp_path, "20261229"))
    before = len(d1.requests)
    loader.sync_d1(db_path, d1.client())
    assert sent(d1, before) == []
    same(d1, db_path)


@pytest.mark.parametrize("commit_first", [False, True])
def test_an_interrupted_first_load_is_not_served_and_resumes(db_path, monkeypatch, commit_first):
    monkeypatch.setattr(loader, "BATCH_GRANTS", 3)
    loader.load(db_path, FIXTURE)
    fake = FakeD1()
    fake.fail_at, fake.commit_first = 7, commit_first
    with pytest.raises(loader.D1Error):
        loader.sync_d1(db_path, fake.client(), first=True)
    held = {row[0] for row in fake.db.execute("SELECT grant_id FROM grant_sync")}
    assert 0 < len(held) < RECORDS
    assert fake.db.execute("SELECT count(*) FROM meta").fetchone()[0] == 0  # the Worker sees no finished load
    with pytest.raises(loader.Refused, match="--first-load"):
        loader.sync_d1(db_path, fake.client())
    before = len(fake.requests)
    loader.sync_d1(db_path, fake.client(), first=True)
    assert set(sent(fake, before)).isdisjoint(held)
    same(fake, db_path)


@pytest.mark.parametrize("commit_first", [False, True])
@pytest.mark.parametrize("request_number", range(1, 9))
def test_an_interrupted_daily_run_is_finished_by_the_next(d1, db_path, tmp_path, monkeypatch, request_number, commit_first):
    monkeypatch.setattr(loader, "BATCH_GRANTS", 1)
    loader.load(db_path, changed_edition(tmp_path))
    d1.fail_at, d1.commit_first = len(d1.requests) + request_number, commit_first
    with pytest.raises(loader.D1Error):
        loader.sync_d1(db_path, d1.client())
    d1.fail_at = None
    loader.sync_d1(db_path, d1.client())
    same(d1, db_path)


def test_a_batch_sent_twice_gives_the_same_rows(d1, db_path, tmp_path):
    """A request whose answer was lost is sent again."""
    loader.load(db_path, changed_edition(tmp_path))
    client = d1.client()
    once = client.post

    def twice(body):
        once(body)
        return once(body)

    client.post = twice
    loader.sync_d1(db_path, client)
    same(d1, db_path)


def test_too_many_changes_are_refused_with_nothing_written(d1, db_path, tmp_path, monkeypatch):
    loader.load(db_path, changed_edition(tmp_path))
    before = content(d1.db)
    monkeypatch.setattr(loader, "MAX_CHANGES", 2)
    client = d1.client()
    for first in (False, True):  # --first-load lifts no ceiling on a finished copy
        with pytest.raises(loader.Refused, match="--allow-large"):
            loader.sync_d1(db_path, client, first=first)
    monkeypatch.setattr(loader, "MAX_CHANGES", 100)
    monkeypatch.setattr(loader, "MAX_ROWS", 20)
    with pytest.raises(loader.Refused, match="rows would be written"):
        loader.sync_d1(db_path, client)
    assert client.written == 0 and content(d1.db) == before
    loader.sync_d1(db_path, client, large=True)
    same(d1, db_path)


def test_a_run_that_writes_more_than_it_planned_is_stopped(d1, db_path, tmp_path, monkeypatch):
    loader.load(db_path, changed_edition(tmp_path))
    monkeypatch.setattr(loader, "BATCH_GRANTS", 1)
    monkeypatch.setattr(loader, "MAX_ROWS", 1_000)
    client = d1.client()
    real = client.post

    def costly(body):
        answer = real(body)
        for result in answer["result"]:
            result["meta"]["rows_written"] *= 100
        return answer

    client.post = costly
    with pytest.raises(loader.Refused, match="stopped"):
        loader.sync_d1(db_path, client)


def test_check_finds_what_differs_and_writes_nothing(d1, db_path, tmp_path):
    client = d1.client()
    loader.sync_d1(db_path, client, only_check=True)
    d1.db.execute("DELETE FROM grant_cfda WHERE grant_id = 1001")
    with pytest.raises(loader.D1Error, match="grant_cfda: "):
        loader.sync_d1(db_path, client, only_check=True)
    loader.load(db_path, changed_edition(tmp_path))
    with pytest.raises(loader.D1Error, match="1 opportunities missing.*1 opportunities extra.*1 opportunities different.*meta"):
        loader.sync_d1(db_path, client, only_check=True)
    assert client.written == 0


def test_d1_failing_leaves_the_new_live_database_and_fails_the_run(d1, db_path, tmp_path, monkeypatch, capsys):
    status = tmp_path / "d1-status.json"
    real = loader.D1
    monkeypatch.setattr(loader, "D1", lambda _id: real(post=d1.post))
    args = ["--db", str(db_path), "--d1", "--d1-status", str(status)]
    assert loader.main([*args, "--file", str(FIXTURE)]) == 0  # nothing new to load: D1 is still compared
    assert json.loads(status.read_text())["file_date"] == "2026-12-28"
    d1.fail_at = len(d1.requests) + 1
    assert loader.main([*args, "--file", str(changed_edition(tmp_path))]) == 1
    assert "D1 FAILED, the live database is not affected" in capsys.readouterr().out
    assert column(db_path, "SELECT value FROM meta WHERE key = 'file_date'") == ["2026-12-29"]
    note = json.loads(status.read_text())
    assert (note["ok"], note["file_date"]) == (False, "2026-12-28") and "no answer" in note["why"]
    # The next run, with nothing to load, catches up.
    assert loader.main([*args, "--file", str(FIXTURE)]) == 0
    assert json.loads(status.read_text())["file_date"] == "2026-12-29"
    same(d1, db_path)


def test_without_credentials_or_a_database_id_the_load_still_happens(db_path, monkeypatch, capsys):
    monkeypatch.delenv("CLOUDFLARE_D1_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    args = ["--db", str(db_path), "--file", str(FIXTURE), "--d1", "--d1-id"]
    assert loader.main([*args, "0" * 8 + "-0000-0000-0000-" + "0" * 12]) == 1
    assert "database id is not set" in capsys.readouterr().out
    assert loader.main([*args, "12345678-0000-0000-0000-" + "0" * 12]) == 1
    assert "are not set" in capsys.readouterr().out
    assert column(db_path, "SELECT count(*) FROM grants") == [RECORDS]


def test_the_http_client_retries_and_never_shows_the_token(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "acct")
    monkeypatch.setenv("CLOUDFLARE_D1_TOKEN", "test-token")
    asked = []

    def answer(request, timeout):
        asked.append(request)
        if len(asked) == 1:
            raise loader.urllib.error.HTTPError(request.full_url, 503, "busy", {}, io.BytesIO(b"busy"))
        if len(asked) == 2:
            return io.BytesIO(b'{"success": true, "result": [{"results": [{"n": 1}], "meta": {"rows_written": 0}}]}')
        raise loader.urllib.error.HTTPError(request.full_url, 400, "bad", {}, io.BytesIO(b"no such table"))

    monkeypatch.setattr(loader.urllib.request, "urlopen", answer)
    client = loader.D1("12345678-0000-0000-0000-000000000000")
    assert client.query("SELECT 1 AS n") == [{"n": 1}]
    assert asked[0].full_url == "https://api.cloudflare.com/client/v4/accounts/acct/d1/database/12345678-0000-0000-0000-000000000000/query"
    assert asked[0].get_header("Authorization") == "Bearer test-token"
    with pytest.raises(loader.D1Error) as caught:
        client.query("SELECT 1")
    assert "no such table" in str(caught.value) and "test-token" not in str(caught.value) and len(asked) == 3


# --- A keyword index of the older kind (word stems) -------------------------------


@pytest.fixture
def stems(db_path):
    """A live database and a D1 copy made when the index still held word stems."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(loader, "SCHEMA", loader.SCHEMA.replace("tokenize='unicode61", "tokenize='porter unicode61"))
        loader.load(db_path, FIXTURE)
        fake = FakeD1()
        loader.sync_d1(db_path, fake.client(), first=True)
    assert found(fake.db, "studying") and found_live(db_path, "studying")  # "Studies"
    return fake


def found(db, word):
    return [row[0] for row in db.execute("SELECT rowid FROM grants_fts WHERE grants_fts MATCH ?", (word,))]


def found_live(path, word):
    return column(path, "SELECT rowid FROM grants_fts WHERE grants_fts MATCH ?", word)


def test_the_index_holds_whole_words_so_organic_is_not_organization(db_path, tmp_path):
    loader.load(db_path, edition(tmp_path, "20261228", edit=lambda text: text.replace("Coastal", "Organization", 1)))
    assert found_live(db_path, "organization") == [1001] and found_live(db_path, "organic") == []


def test_the_next_run_makes_an_older_index_again_from_the_same_days_file(stems, db_path, tmp_path, site, capsys):
    site.files["GrantsDBExtract20261228v2.zip"] = zipped(shutil.copy(FIXTURE, tmp_path / FIXTURE.name)).read_bytes()
    assert loader.load(db_path, edition(tmp_path, "20261227")) is False  # never an older day's
    assert loader.load(db_path) is True
    assert "keyword index is of an older kind" in capsys.readouterr().out
    assert found_live(db_path, "studying") == [] and only_the_database(db_path)
    assert loader.load(db_path) is False  # once


def test_a_daily_run_keeps_an_older_d1_index_whole_and_only_check_fails(stems, db_path, tmp_path, capsys):
    loader.load(db_path, changed_edition(tmp_path))
    assert loader.sync_d1(db_path, stems.client()) == "2026-12-29"
    assert "run once with --rebuild-index" in capsys.readouterr().out
    assert found(stems.db, "zebrafish") == [1001] and found(stems.db, "studying")
    with pytest.raises(loader.D1Error, match="--rebuild-index"):
        loader.sync_d1(db_path, stems.client(), only_check=True)


def test_rebuilding_d1s_index_gives_the_live_databases_answers_once(stems, db_path, capsys):
    loader.load(db_path, FIXTURE)
    loader.sync_d1(db_path, stems.client(), rebuild=True)
    same(stems, db_path)
    assert found(stems.db, "studying") == []
    assert "the new keyword index is in use, 11 opportunities" in capsys.readouterr().out
    client = stems.client()
    loader.sync_d1(db_path, client, rebuild=True)
    assert client.written == 0 and "nothing to rebuild" in capsys.readouterr().out
    loader.sync_d1(db_path, client, only_check=True)


def test_the_daily_changes_go_into_a_rebuilt_index(stems, db_path, tmp_path):
    loader.load(db_path, FIXTURE)
    loader.sync_d1(db_path, stems.client(), rebuild=True)
    loader.load(db_path, changed_edition(tmp_path))
    loader.sync_d1(db_path, stems.client())
    same(stems, db_path)


@pytest.mark.parametrize("changes_between", [False, True])
@pytest.mark.parametrize("commit_first", [False, True])
@pytest.mark.parametrize("request_number", range(1, 14))
def test_a_half_finished_rebuild_is_never_served_and_is_finished_later(stems, db_path, tmp_path, monkeypatch, request_number, commit_first, changes_between):
    monkeypatch.setattr(loader, "INDEX_BATCH", 3)
    loader.load(db_path, FIXTURE)
    loader.sync_d1(db_path, stems.client())
    stems.fail_at, stems.commit_first = len(stems.requests) + request_number, commit_first
    with contextlib.suppress(loader.D1Error):  # a swap whose answer alone was lost is noticed and is no failure
        loader.sync_d1(db_path, stems.client(), rebuild=True)
    stems.fail_at = None
    # Either the old index, whole, or the new one, whole.
    assert stems.db.execute("SELECT count(*) FROM grants_fts_docsize").fetchone()[0] == RECORDS
    assert found(stems.db, "research") and found(stems.db, "wildfire") == [1001]
    if changes_between:  # an ordinary daily run comes first
        loader.load(db_path, changed_edition(tmp_path))
        loader.sync_d1(db_path, stems.client())
    loader.sync_d1(db_path, stems.client(), rebuild=True)
    same(stems, db_path)
    assert not [name for (name,) in stems.db.execute("SELECT name FROM sqlite_master") if "_new" in name]


def test_a_rebuild_request_sent_twice_adds_nothing_twice(stems, db_path, monkeypatch):
    monkeypatch.setattr(loader, "INDEX_BATCH", 4)
    loader.load(db_path, FIXTURE)
    client = stems.client()
    once = client.post

    def twice(body):
        if b"INSERT INTO grants_fts_new" in body:
            once(body)
        return once(body)

    client.post = twice
    loader.sync_d1(db_path, client, rebuild=True)
    same(stems, db_path)


def test_a_rebuild_that_writes_too_much_stops_with_the_old_index_in_use(stems, db_path, monkeypatch):
    monkeypatch.setattr(loader, "REBUILD_MAX_ROWS", 0)
    with pytest.raises(loader.Refused, match="is as it was"):
        loader.sync_d1(db_path, stems.client(), rebuild=True)
    assert found(stems.db, "studying")
