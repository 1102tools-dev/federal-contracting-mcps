#!/usr/bin/env python3
"""Build the hosted Grants.gov server's database from Grants.gov's public daily file.

Grants.gov posts one zip a day (about 09:40 UTC) holding every opportunity as XML. This
finds the newest one, reads it as a stream (the XML is never unpacked to disk or held in
memory), writes a new SQLite file beside the live one and renames it into place, so
readers only ever see a complete database. A run that finds nothing newer than the live
database does nothing, unless the live one's keyword index is of an older kind: then the same
day's file is loaded again. The new file is refused, and the live one left alone, when it is
too small, much smaller than the live one, fails its integrity checks, or looks as if
Grants.gov changed the file's format (dates or amounts that cannot be read, fields gone
blank, forecasts gone).

    python3 load_grants_gov.py --db /path/grants-gov.sqlite
    ... --file GrantsDBExtractYYYYMMDDv2.zip   load a local zip or XML; no network
    ... --force   load even if that date is loaded, and accept a small, shrunken or oddly read file

--d1 then brings Cloudflare's D1 copy, which the Worker answers from while the origin server
cannot, to the same rows. Only differences are written: opportunities added, changed (their
hash differs from the one D1 keeps in grant_sync) or removed. The live database is already in
place by then, so a D1 failure costs it nothing; the run exits 1 and the next one catches up.
A run that would change more than MAX_CHANGES opportunities, or write more than MAX_ROWS
rows, is refused. These work on D1 alone and load no file:

    ... --first-load    make the tables in an empty database and fill it; run again to resume
    ... --rebuild-index make D1's keyword index again, after a change to how it splits words;
                        built beside the one in use and swapped in whole; run again to resume
    ... --check         compare D1 with the live database; exit 1 when they differ
    ... --allow-large   one run without the ceilings, for a change known to be that large

D1 needs CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_D1_TOKEN.

Everything temporary lives in <db>.work, removed when the run ends and, after a killed
run, when the next one starts. Python standard library only (SQLite 3.43 or newer).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import html
import http.client
import json
import os
import re
import shutil
import signal
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

URL = "https://prod-grants-gov-chatbot.s3.amazonaws.com/extracts/GrantsDBExtract{:%Y%m%d}v2.zip"
USER_AGENT = "grants-gov-daily-loader/1.0"
DAYS_BACK = 5
TRIES = 3
RETRY_SECONDS = 30
TIMEOUT_SECONDS = 60
MAX_ZIP_BYTES = 1 << 30
MAX_XML_BYTES = 4 << 30
MIN_GRANTS = 50_000
MAX_SHRINK = 0.20
MAX_SKIPPED = 0.01
# The file of 2026-12-29 had no unreadable value in any typed or coded field.
MAX_UNREADABLE = 0.001  # of a field's values
# Of the records of one type where the live database has a value. There are under 1,000 forecasts, so one
# agency's edits can be several percent of them.
MAX_NEWLY_BLANK = {"synopsis": 0.01, "forecast": 0.10}
MAX_TYPE_CHANGE = 2  # times as many, or as few, synopses or forecasts as the live database
MIN_ODD = 10  # fewer values than this are never a change of format

# The D1 copy. The same id is in deploy/grants-gov/wrangler.jsonc, twice.
D1_ID = "200b9121-4348-4128-8a3d-54e626473986"
D1_API = "https://api.cloudflare.com/client/v4/accounts/{}/d1/database/{}/query"
MAX_CHANGES = 4_000  # opportunities in one run; an ordinary day changes well under 100
MAX_ROWS = 250_000  # rows written in one run, as D1 bills them (index entries count)
FIRST_LOAD_MAX_ROWS = 5_000_000
REBUILD_MAX_ROWS = 3_000_000
BATCH_GRANTS = 400
BATCH_BYTES = 800_000  # D1 takes at most 2,000,000 bytes in one value
VALUE_BYTES = 1_900_000
HASH_PAGE = 20_000
INDEX_BATCH = 2_000  # opportunities in one transaction of a keyword index rebuild

SCHEMA = """
CREATE TABLE grants (
  id INTEGER PRIMARY KEY,
  number TEXT NOT NULL,
  title TEXT NOT NULL,
  record_type TEXT NOT NULL,
  opportunity_category TEXT,
  opportunity_category_explanation TEXT,
  agency_code TEXT, agency_name TEXT,
  top_agency_code TEXT,
  top_agency_name TEXT,
  post_date TEXT, close_date TEXT, archive_date TEXT, last_updated TEXT,
  close_date_explanation TEXT,
  fiscal_year INTEGER,
  est_post_date TEXT, est_close_date TEXT, est_close_date_explanation TEXT,
  est_award_date TEXT, est_project_start_date TEXT,
  award_ceiling INTEGER, award_floor INTEGER, total_funding INTEGER, expected_awards INTEGER,
  cost_sharing INTEGER,
  version TEXT,
  description TEXT,
  eligibility_text TEXT,
  category_explanation TEXT,
  contact_text TEXT, contact_email TEXT, contact_email_label TEXT,
  contact_name TEXT, contact_phone TEXT,
  more_info_url TEXT, more_info_text TEXT
);
CREATE TABLE grant_instrument  (grant_id INTEGER NOT NULL, code TEXT NOT NULL, PRIMARY KEY (grant_id, code)) WITHOUT ROWID;
CREATE TABLE grant_category    (grant_id INTEGER NOT NULL, code TEXT NOT NULL, PRIMARY KEY (grant_id, code)) WITHOUT ROWID;
CREATE TABLE grant_eligibility (grant_id INTEGER NOT NULL, code TEXT NOT NULL, PRIMARY KEY (grant_id, code)) WITHOUT ROWID;
CREATE TABLE grant_cfda        (grant_id INTEGER NOT NULL, number TEXT NOT NULL, PRIMARY KEY (grant_id, number)) WITHOUT ROWID;
CREATE TABLE labels (kind TEXT NOT NULL, code TEXT NOT NULL, label TEXT NOT NULL, PRIMARY KEY (kind, code)) WITHOUT ROWID;
CREATE VIRTUAL TABLE grants_fts USING fts5(title, description, number, agency_name, cfda,
  content='', contentless_delete=0, tokenize='unicode61 remove_diacritics 2');
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
"""

# Made after the rows are in. The side tables' indexes also hold grant_id (their primary key).
INDEXES = """
CREATE INDEX grant_instrument_code ON grant_instrument (code);
CREATE INDEX grant_category_code ON grant_category (code);
CREATE INDEX grant_eligibility_code ON grant_eligibility (code);
CREATE INDEX grant_cfda_number ON grant_cfda (number);
CREATE INDEX grants_number ON grants (number);
CREATE INDEX grants_number_nocase ON grants (number COLLATE NOCASE);
CREATE INDEX grants_post_date ON grants (post_date);
CREATE INDEX grants_close_date ON grants (close_date);
CREATE INDEX grants_status ON grants (archive_date, record_type, close_date);
CREATE INDEX grants_top_agency ON grants (top_agency_code, archive_date, record_type, close_date);
CREATE INDEX grants_agency ON grants (agency_code, archive_date, record_type, close_date);
CREATE INDEX grants_award_ceiling ON grants (award_ceiling);
"""

# Code lists as Grants.gov's own search shows them.
LABELS = {
    "instrument": {
        "CA": "Cooperative Agreement", "G": "Grant", "O": "Other", "PC": "Procurement Contract",
    },
    "opportunity_category": {
        "D": "Discretionary", "M": "Mandatory", "C": "Continuation", "E": "Earmark", "O": "Other",
    },
    "category": {
        "ACA": "Affordable Care Act", "AG": "Agriculture", "AR": "Arts", "BC": "Business and Commerce",
        "CD": "Community Development", "CP": "Consumer Protection", "DPR": "Disaster Prevention and Relief",
        "ED": "Education", "EIC": "Energy Infrastructure and Critical Mineral and Materials (EICMM)",
        "ELT": "Employment, Labor and Training", "EN": "Energy", "ENV": "Environment",
        "FN": "Food and Nutrition", "HL": "Health", "HO": "Housing", "HU": "Humanities",
        "IIJ": "Infrastructure Investment and Jobs Act (IIJA)", "IS": "Information and Statistics",
        "ISS": "Income Security and Social Services", "LJL": "Law, Justice and Legal Services",
        "NR": "Natural Resources", "O": "Other", "OZ": "Opportunity Zone Benefits", "RA": "Recovery Act",
        "RD": "Regional Development", "RT": "Recreation and Tourism",
        "ST": "Science and Technology and other Research and Development", "T": "Transportation",
    },
    "eligibility": {
        "00": "State governments",
        "01": "County governments",
        "02": "City or township governments",
        "04": "Special district governments",
        "05": "Independent school districts",
        "06": "Public and State controlled institutions of higher education",
        "07": "Native American tribal governments (Federally recognized)",
        "08": "Public housing authorities/Indian housing authorities",
        "11": "Native American tribal organizations (other than Federally recognized tribal governments)",
        "12": "Nonprofits having a 501(c)(3) status with the IRS, other than institutions of higher education",
        "13": "Nonprofits that do not have a 501(c)(3) status with the IRS, other than institutions of higher education",
        "20": "Private institutions of higher education",
        "21": "Individuals",
        "22": "For profit organizations other than small businesses",
        "23": "Small businesses",
        "25": "Others (see the additional information on eligibility)",
        "99": "Unrestricted (open to any type of entity, subject to the additional information on eligibility)",
    },
    # Codes are Grants.gov's own: USDOT is the Treasury, DOT is Transportation. A code not
    # listed here is its own name.
    "top_agency": {
        "AC": "AmeriCorps",
        "ARPAH": "Advanced Research Projects Agency for Health",
        "CNCS": "Corporation for National and Community Service",
        "CPSC": "Consumer Product Safety Commission",
        "DC": "Denali Commission",
        "DHS": "Department of Homeland Security",
        "DOC": "Department of Commerce",
        "DOD": "Department of Defense",
        "DOE": "Department of Energy",
        "DOI": "Department of the Interior",
        "DOL": "Department of Labor",
        "DOS": "Department of State",
        "DOT": "Department of Transportation",
        "ED": "Department of Education",
        "EPA": "Environmental Protection Agency",
        "FCC": "Federal Communications Commission",
        "FMCS": "Federal Mediation and Conciliation Service",
        "GSA": "General Services Administration",
        "HHS": "Department of Health and Human Services",
        "HUD": "Department of Housing and Urban Development",
        "IAF": "Inter-American Foundation",
        "IMLS": "Institute of Museum and Library Services",
        "LOC": "Library of Congress",
        "MCC": "Millennium Challenge Corporation",
        "NARA": "National Archives and Records Administration",
        "NASA": "National Aeronautics and Space Administration",
        "NCD": "National Council on Disability",
        "NCUA": "National Credit Union Administration",
        "NEA": "National Endowment for the Arts",
        "NEH": "National Endowment for the Humanities",
        "NRC": "Nuclear Regulatory Commission",
        "NSF": "U.S. National Science Foundation",
        "ODNI": "Office of the Director of National Intelligence",
        "ONDCP": "Office of National Drug Control Policy",
        "PAMS": "Department of Energy - Office of Science",
        "SBA": "Small Business Administration",
        "SCRC": "Southeast Crescent Regional Commission",
        "SSA": "Social Security Administration",
        "USAID": "Agency for International Development",
        "USDA": "Department of Agriculture",
        "USDOJ": "Department of Justice",
        "USDOT": "Department of the Treasury",
        "USEAC": "Election Assistance Commission",
        "VA": "Department of Veterans Affairs",
        "WWC": "Woodrow Wilson Center",
    },
}

RECORDS = {"OpportunitySynopsisDetail_1_0": "synopsis", "OpportunityForecastDetail_1_0": "forecast"}
REPEATED = {
    "FundingInstrumentType": ("grant_instrument", "instrument"),
    "CategoryOfFundingActivity": ("grant_category", "category"),
    "EligibleApplicants": ("grant_eligibility", "eligibility"),
    "CFDANumbers": ("grant_cfda", None),
}


class Refused(Exception):
    """The run stops and the live database stays as it is."""


def log(message: str) -> None:
    print(f"grants-gov: {message}", flush=True)


# --- Cleaning ---------------------------------------------------------------------

# Only entities that end in ";": a bare "&copy=1" or "&sect" in a link is not one.
ENTITY = re.compile(r"&(?:#\d{1,7}|#[xX][0-9a-fA-F]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});")
_ATTRS = r"""(?:\s(?:[^<>"']|"[^"]*"|'[^']*')*)?/?>"""
LIST_ITEM = re.compile(rf"<li{_ATTRS}", re.I)
BLOCK = re.compile(
    rf"</?(?:address|article|blockquote|br|center|dd|div|dl|dt|fieldset|form|h[1-6]|hr|ol|p|pre|section|table|tbody|tfoot|thead|tr|ul){_ATTRS}|</li\s*>",
    re.I)
CELL = re.compile(rf"</?(?:td|th){_ATTRS}", re.I)
INLINE = re.compile(
    rf"</?(?:a|abbr|b|big|body|cite|code|del|em|font|head|html|i|img|ins|label|link|meta|small|span|strike|strong|sub|sup|tt|u|[a-z]+:[a-z]+){_ATTRS}",
    re.I)
HIDDEN = re.compile(r"<!--.*?-->|<(style|script)\b[^>]*>.*?</\1\s*>", re.I | re.S)
LINK = re.compile(r"""<a\s[^<>]*?href\s*=\s*["']?(https?://[^\s"'<>]+)[^<>]*>(.*?)</a\s*>""", re.I | re.S)
BROKEN_LINK = re.compile(r"""<a\s+href\s*=\s*["']?""", re.I)  # a link cut off or never closed
CHARS = {code: None for code in (*range(0x00, 0x09), 0x0B, 0x0C, *range(0x0E, 0x20), *range(0x7F, 0x85), *range(0x86, 0xA0),
                                 0xAD, *range(0x200B, 0x2010), *range(0x202A, 0x202F), 0x2060, 0xFEFF)}
CHARS |= {0x85: "\n", 0x2028: "\n", 0x2029: "\n"}
# Symbol-font characters pasted from word processors: bullets, a dash, a degree sign.
CHARS |= {code: " " for code in range(0xF000, 0xF100)}
CHARS |= {code: "\u2022" for code in (0xF076, 0xF0A7, 0xF0B7, 0xF0D8, 0xF0FC)} | {0xF02D: "-", 0xF0B0: "\u00b0"}


def _link(match: re.Match) -> str:
    url, text = match[1], match[2]
    return text if url.rstrip("/") in text else f"{text} ({url})"


def clean(value: str | None) -> str | None:
    """Plain text with line breaks, or None when nothing is left.

    The file escapes some text two or three times over, so entities are decoded until none
    is left, then HTML tags are taken out by name: "<name@agency.gov>" and "p < 0.05" stay."""
    if not value:
        return None
    text = value
    for _ in range(4):
        decoded = ENTITY.sub(lambda m: html.unescape(m[0]), text)
        if decoded == text:
            break
        text = decoded
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if "<" in text:
        text = HIDDEN.sub(" ", text)
        text = LINK.sub(_link, text)
        text = LIST_ITEM.sub("\n- ", text)
        text = BLOCK.sub("\n", text)
        text = CELL.sub(" ", text)
        text = INLINE.sub("", text)
        text = BROKEN_LINK.sub("", text)
    text = text.translate(CHARS)
    # The file turns each line break inside a text field into spaces, four or more for a new line.
    text = re.sub(r"[^\S\n]{4,}", "\n", text)
    text = re.sub(r"[^\S\n]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text or None


def line(value: str | None) -> str | None:
    """clean(), on one line."""
    text = clean(value)
    return " ".join(text.split()) if text else None


def iso_date(value: str | None) -> str | None:
    """MMDDYYYY to YYYY-MM-DD; None when missing or not a date."""
    value = (value or "").strip()
    if not re.fullmatch(r"[0-9]{8}", value):
        return None
    try:
        return dt.date(int(value[4:]), int(value[:2]), int(value[2:4])).isoformat()
    except ValueError:
        return None


def integer(value: str | None) -> int | None:
    """Whole number (dollars, counts, years); None when missing or not a number."""
    match = re.fullmatch(r"\$?([0-9]{1,18})(?:\.[0-9]*)?", (value or "").strip().replace(",", ""))
    return int(match[1]) if match else None


def yes_no(value: str | None) -> int | None:
    return {"yes": 1, "y": 1, "true": 1, "no": 0, "n": 0, "false": 0}.get((value or "").strip().lower())


TYPED = (iso_date, integer, yes_no)  # these give None for text they cannot read


# XML element -> (column, how to read it)
FIELDS = {
    "OpportunityNumber": ("number", line),
    "OpportunityTitle": ("title", line),
    "OpportunityCategory": ("opportunity_category", line),
    "OpportunityCategoryExplanation": ("opportunity_category_explanation", clean),
    "AgencyCode": ("agency_code", line),
    "AgencyName": ("agency_name", line),
    "PostDate": ("post_date", iso_date),
    "CloseDate": ("close_date", iso_date),
    "ArchiveDate": ("archive_date", iso_date),
    "LastUpdatedDate": ("last_updated", iso_date),
    "CloseDateExplanation": ("close_date_explanation", clean),
    "FiscalYear": ("fiscal_year", integer),
    "EstimatedSynopsisPostDate": ("est_post_date", iso_date),
    "EstimatedSynopsisCloseDate": ("est_close_date", iso_date),
    "EstimatedSynopsisCloseDateExplanation": ("est_close_date_explanation", clean),
    "EstimatedAwardDate": ("est_award_date", iso_date),
    "EstimatedProjectStartDate": ("est_project_start_date", iso_date),
    "AwardCeiling": ("award_ceiling", integer),
    "AwardFloor": ("award_floor", integer),
    "EstimatedTotalProgramFunding": ("total_funding", integer),
    "ExpectedNumberOfAwards": ("expected_awards", integer),
    "CostSharingOrMatchingRequirement": ("cost_sharing", yes_no),
    "Version": ("version", line),
    "Description": ("description", clean),
    "AdditionalInformationOnEligibility": ("eligibility_text", clean),
    "CategoryExplanation": ("category_explanation", clean),
    "GrantorContactText": ("contact_text", clean),
    "GrantorContactEmail": ("contact_email", line),
    "GrantorContactEmailDescription": ("contact_email_label", line),
    "GrantorContactName": ("contact_name", line),
    "GrantorContactPhoneNumber": ("contact_phone", line),
    "AdditionalInformationURL": ("more_info_url", line),
    "AdditionalInformationText": ("more_info_text", line),
}
# A change of format in one of these stops the load: name -> (in the file, "it has a value" in SQL). They are all
# the fields stored, but for number and title: a record without those is skipped (MAX_SKIPPED).
KEY_FIELDS = {
    **{column: (name, f"{{0}}.{column} IS NOT NULL") for name, (column, _) in FIELDS.items() if column not in ("number", "title")},
    **{kind or "assistance_listing": (name, f"EXISTS (SELECT 1 FROM {{1}}.{table} WHERE grant_id = {{0}}.id)")
       for name, (table, kind) in REPEATED.items()},
}
COLUMNS = ["id", "record_type", "top_agency_code", "top_agency_name", *(column for column, _ in FIELDS.values())]


# --- Reading the file -------------------------------------------------------------


def records(stream):
    """(record type, [(element name, text), ...]) for each opportunity, a record in memory at a time."""
    parser = ElementTree.iterparse(stream, events=("start", "end"))
    _, root = next(parser)
    for event, element in parser:
        name = element.tag.rpartition("}")[2]
        if event == "end" and name in RECORDS:
            yield RECORDS[name], [(child.tag.rpartition("}")[2], child.text) for child in element]
            root.clear()


class _Limited:
    """A zip member that stops the load instead of unpacking without end."""

    def __init__(self, raw):
        self.raw, self.left = raw, MAX_XML_BYTES

    def read(self, size=-1):
        data = self.raw.read(size)
        self.left -= len(data)
        if self.left < 0:
            raise Refused(f"the XML is larger than {MAX_XML_BYTES:,} bytes")
        return data


@contextlib.contextmanager
def open_xml(path: Path):
    """The XML inside a zip (its CRC is checked as it is read), or a plain XML file."""
    if not zipfile.is_zipfile(path):
        with open(path, "rb") as handle:
            yield handle
        return
    with zipfile.ZipFile(path) as archive:
        with archive.open(xml_member(archive)) as handle:
            yield _Limited(handle)


def xml_member(archive: zipfile.ZipFile) -> str:
    names = [name for name in archive.namelist() if name.lower().endswith(".xml")]
    if len(names) != 1:
        raise Refused(f"expected one XML in the zip, found {len(names)}")
    return names[0]


def file_date(path: Path) -> dt.date:
    """The date in the file's own name, or in the name of the XML inside it."""
    names = [path.name]
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            names.insert(0, xml_member(archive))
    for name in names:
        if match := re.search(r"GrantsDBExtract(\d{8})", name):
            with contextlib.suppress(ValueError):
                return dt.datetime.strptime(match[1], "%Y%m%d").date()
    raise Refused(f"no GrantsDBExtractYYYYMMDD date in the name of {path.name}")


# --- Download ---------------------------------------------------------------------


def eastern_today() -> dt.date:
    return dt.datetime.now(ZoneInfo("America/New_York")).date()


def fetch(url: str, target: Path) -> bool:
    """Download url to target. False when the file is not posted (the bucket answers 403 or 404)."""
    for attempt in range(1, TRIES + 1):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response, open(target, "wb") as out:
                expected = int(response.headers.get("Content-Length") or 0)
                got = 0
                while chunk := response.read(1 << 20):
                    got += len(chunk)
                    if got > MAX_ZIP_BYTES:
                        raise Refused(f"the download is larger than {MAX_ZIP_BYTES:,} bytes")
                    out.write(chunk)
            if expected and got != expected:
                raise OSError(f"got {got:,} of {expected:,} bytes")
            log(f"downloaded {url.rpartition('/')[2]} ({got:,} bytes)")
            return True
        except urllib.error.HTTPError as error:
            if error.code in (403, 404):
                return False
            problem = error
        except (OSError, http.client.HTTPException) as error:  # URLError and timeouts are OSErrors
            problem = error
        if attempt < TRIES:
            log(f"download failed ({problem}); trying again in {RETRY_SECONDS} s")
            time.sleep(RETRY_SECONDS)
    raise Refused(f"download failed {TRIES} times: {problem}")


def download_newest(work: Path, live: dt.date | None, force: bool, again: bool = False) -> tuple[Path, dt.date] | None:
    """The newest posted file, or None when the live database already holds it (unless that day is wanted again)."""
    today = eastern_today()
    for back in range(DAYS_BACK + 1):
        day = today - dt.timedelta(days=back)
        if live and not force and (day < live or (day == live and not again)):
            return None
        target = work / URL.format(day).rpartition("/")[2]
        if fetch(URL.format(day), target):
            return target, day
    raise Refused(f"no daily file posted for {today - dt.timedelta(days=DAYS_BACK)} to {today}")


# --- Build ------------------------------------------------------------------------


def build(source: Path, date: dt.date, target: Path) -> dict:
    """Write a complete database for source at target. Returns load_rows()'s counts."""
    db = sqlite3.connect(target, isolation_level=None)
    try:
        # A private file until the rename: no journal, and one fsync at the end (swap_in).
        db.execute("PRAGMA page_size = 8192")
        db.execute("PRAGMA journal_mode = OFF")
        db.execute("PRAGMA synchronous = OFF")
        db.execute("PRAGMA cache_size = -65536")
        db.executescript(SCHEMA)
        db.execute("BEGIN")
        counts = load_rows(db, source)
        db.executemany("INSERT INTO labels VALUES (?, ?, ?)",
                       [(kind, code, label) for kind, codes in LABELS.items() for code, label in codes.items()])
        db.execute("INSERT OR IGNORE INTO labels SELECT DISTINCT 'top_agency', top_agency_code, top_agency_name "
                   "FROM grants WHERE top_agency_code IS NOT NULL")
        db.execute("INSERT INTO grants_fts (grants_fts) VALUES ('optimize')")
        db.execute("COMMIT")
        db.executescript(INDEXES)
        db.execute("ANALYZE")
        loaded_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        db.executemany("INSERT INTO meta VALUES (?, ?)", [
            ("file_date", date.isoformat()), ("loaded_at", loaded_at), ("total", str(counts["total"])), ("current", "1")])
    finally:
        db.close()
    return counts


def load_rows(db: sqlite3.Connection, source: Path) -> dict:
    insert = f"INSERT INTO grants ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})"
    seen: set[int] = set()
    skipped = 0
    unknown: set[str] = set()
    unlabeled: set[str] = set()
    given: Counter[str] = Counter()  # element -> values in the file that are not blank
    unreadable: Counter[str] = Counter()  # ... and could not be read: not a date, a number, yes or no, or a known code
    with open_xml(source) as stream:
        for record_type, elements in records(stream):
            row: dict = {"record_type": record_type}
            many: dict[str, dict[str, None]] = {table: {} for table, _ in REPEATED.values()}  # ordered, no repeats
            opportunity_id = None
            for name, text in elements:
                if name in REPEATED:
                    table, kind = REPEATED[name]
                    if code := line(text):
                        many[table][code] = None
                        given[name] += 1
                        if kind and code not in LABELS[kind]:
                            unlabeled.add(f"{kind} {code}")
                            unreadable[name] += 1
                elif name in FIELDS:
                    column, read = FIELDS[name]
                    row[column] = read(text)
                    if text and not text.isspace():
                        given[name] += 1
                        unreadable[name] += read in TYPED and row[column] is None
                        unreadable[name] += column == "opportunity_category" and row[column] not in LABELS[column]
                elif name == "OpportunityID":
                    opportunity_id = integer(text)
                else:
                    unknown.add(name)
            if opportunity_id is None or opportunity_id in seen or not row.get("number") or not row.get("title"):
                skipped += 1
                continue
            seen.add(opportunity_id)
            row["id"] = opportunity_id
            category = row.get("opportunity_category")
            if category and category not in LABELS["opportunity_category"]:
                unlabeled.add(f"opportunity_category {category}")
            if row.get("agency_code"):
                top = row["agency_code"].partition("-")[0]
                row["top_agency_code"], row["top_agency_name"] = top, LABELS["top_agency"].get(top, top)
            db.execute(insert, [row.get(column) for column in COLUMNS])
            for table, values in many.items():
                db.executemany(f"INSERT INTO {table} VALUES (?, ?)", [(opportunity_id, value) for value in values])
            db.execute("INSERT INTO grants_fts (rowid, title, description, number, agency_name, cfda) VALUES (?, ?, ?, ?, ?, ?)",
                       (opportunity_id, row["title"], row.get("description"), row["number"], row.get("agency_name"),
                        " ".join(sorted(many["grant_cfda"]))))  # sorted, as the D1 copy reads them back
    if skipped:
        log(f"warning: skipped {skipped:,} records with a repeated id or no id, number or title")
    if unknown:
        log(f"warning: new elements in the file, not stored: {', '.join(sorted(unknown)[:20])}")
    if unlabeled:
        log(f"warning: codes with no label: {', '.join(sorted(unlabeled)[:20])}")
    return {"total": len(seen), "skipped": skipped, "values": given, "unreadable": unreadable}


# --- Check and swap ---------------------------------------------------------------


def splits_words_as_now(index_sql: str) -> bool:
    """Whether a keyword index, by the statement that made it, splits words the way SCHEMA's does."""
    tokenizer = re.compile(r"tokenize\s*=\s*'([^']*)'")
    return tokenizer.findall(index_sql) == tokenizer.findall(SCHEMA)


def live_state(path: Path) -> tuple[dt.date | None, int, bool]:
    """File date and grant count of the live database, and whether its keyword index is current;
    (None, 0, True) when there is none to read."""
    if not path.exists():
        return None, 0, True
    try:
        with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as db:
            meta = dict(db.execute("SELECT key, value FROM meta"))
            if meta.get("current") != "1":
                return None, 0, True
            index = db.execute("SELECT sql FROM sqlite_master WHERE name = 'grants_fts'").fetchone()
            return dt.date.fromisoformat(meta["file_date"]), int(meta["total"]), bool(index) and splits_words_as_now(index[0])
    except (sqlite3.Error, KeyError, ValueError) as error:
        log(f"warning: the live database cannot be read ({error}); building a new one")
        return None, 0, True


def format_problems(path: Path, counts: dict, live: Path | None) -> list[str]:
    """What suggests the file's format changed: values of a field that cannot be read, or that are blank where
    the live database has them for the same records (synopses and forecasts apart, so that a field only forecasts
    have is not lost among the synopses), or far more or fewer of a record type. Logs each field's figures."""
    problems = []
    typed = [name for name, (_, read) in FIELDS.items() if read in TYPED]
    if others := [f"{name} {counts['unreadable'][name]:,}" for name in typed if counts["unreadable"][name]]:
        log(f"warning: values that could not be read: {', '.join(others)}")
    with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        if live:
            db.execute("ATTACH ? AS live", (f"{live.resolve().as_uri()}?mode=ro",))
        fields = [(name, element, sql.format("g", "main"), sql.format("l", "live")) for name, (element, sql) in KEY_FIELDS.items()]
        filled = db.execute(f"SELECT {', '.join(f'total({now})' for _, _, now, _ in fields)} FROM main.grants g").fetchone()
        # Same type only: a forecast that became a synopsis has rightly lost its estimated dates.
        was = {row[0]: row[1:] for row in db.execute(
            "SELECT l.record_type, " + ", ".join(f"total({then}), total({then} AND NOT {now})" for _, _, now, then in fields)
            + " FROM live.grants l JOIN main.grants g ON g.id = l.id AND g.record_type = l.record_type GROUP BY 1")} if live else {}
        for i, (name, element, _, _) in enumerate(fields):
            values, unreadable = counts["values"][element], counts["unreadable"][element]
            lost = {kind: (int(row[2 * i]), int(row[2 * i + 1])) for kind, row in was.items()}
            before, blank = (sum(pair[n] for pair in lost.values()) for n in (0, 1))
            log(f"field {name}: {int(filled[i]):,} opportunities have it, {unreadable:,} of {values:,} values unreadable"
                + (f", {blank:,} of {before:,} newly blank" if live else ""))
            if unreadable >= MIN_ODD and unreadable > values * MAX_UNREADABLE:
                problems.append(f"{name}: {unreadable:,} of {values:,} values could not be read")
            for kind, (had, gone) in lost.items():
                if gone >= MIN_ODD and gone > had * MAX_NEWLY_BLANK[kind]:
                    problems.append(f"{name}: {gone:,} of {had:,} {kind} records lost their value")
        types = "SELECT record_type, count(*) FROM {}.grants GROUP BY 1"
        now, then = dict(db.execute(types.format("main"))), dict(db.execute(types.format("live"))) if live else {}
    for name in RECORDS.values():
        n, before = now.get(name, 0), then.get(name, 0)
        log(f"record type {name}: {n:,}" + (f" (was {before:,})" if live else ""))
        if live and abs(n - before) >= MIN_ODD and not before / MAX_TYPE_CHANGE <= n <= before * MAX_TYPE_CHANGE:
            problems.append(f"{n:,} {name} records, {before:,} in the live database")
    return problems


def check(path: Path, counts: dict, live_total: int, force: bool, live: Path | None = None) -> None:
    """Raise Refused unless the new database is fit to serve. force skips the size and format checks only."""
    with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        result = db.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise Refused(f"integrity check failed: {result}")
        total = db.execute("SELECT count(*) FROM grants").fetchone()[0]
        indexed = db.execute("SELECT count(*) FROM grants_fts").fetchone()[0]
    if total != counts["total"] or indexed != total:
        raise Refused(f"{total:,} grants stored, {indexed:,} in the search index, {counts['total']:,} read")
    odd = format_problems(path, counts, live)
    if force:
        if odd:
            log(f"warning: loaded because of --force, although {'; '.join(odd)}")
        return
    if total < MIN_GRANTS:
        raise Refused(f"only {total:,} grants (at least {MIN_GRANTS:,} expected)")
    if total < live_total * (1 - MAX_SHRINK):
        raise Refused(f"{total:,} grants, more than {MAX_SHRINK:.0%} fewer than the live {live_total:,}")
    if counts["skipped"] > total * MAX_SKIPPED:
        raise Refused(f"{counts['skipped']:,} records could not be read; the file's format may have changed")
    if odd:
        raise Refused(f"the file's format may have changed: {'; '.join(odd)}. If the file is right, run once with --force")


def fsync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def swap_in(new: Path, live: Path) -> None:
    """Rename the finished file over the live one. Open readers keep the old file until they reopen."""
    os.chmod(new, 0o644)
    fsync(new)
    os.replace(new, live)
    fsync(live.parent)


@contextlib.contextmanager
def only_run(folder: Path):
    """Hold a lock on the database's folder (no lock file to leave behind)."""
    fd = os.open(folder, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another load is running; skipped")
            raise SystemExit(0) from None
        yield
    finally:
        os.close(fd)


def load(db_path: Path, source: Path | None = None, force: bool = False) -> bool:
    """One run. True when a new database went live, False when there was nothing to do."""
    started = time.monotonic()
    with only_run(db_path.parent):
        work = db_path.with_name(f"{db_path.name}.work")
        if work.exists():
            log("removing what a stopped run left behind")
            shutil.rmtree(work)
        live_date, live_total, current = live_state(db_path)
        if not current:
            log(f"the live database's keyword index is of an older kind; loading {live_date} again if no newer file is posted")
        date = file_date(source) if source else None
        if date and live_date and not force and (date < live_date or (date == live_date and current)):
            log(f"nothing to do: {live_date} is loaded, the file is {date}")
            return False
        work.mkdir()
        os.environ["SQLITE_TMPDIR"] = str(work)  # index sorts
        try:
            if source is None:
                found = download_newest(work, live_date, force, again=not current)
                if found is None:
                    log(f"nothing to do: {live_date} is the newest file")
                    return False
                source, date = found
            new = work / db_path.name
            counts = build(source, date, new)
            check(new, counts, live_total, force, db_path if live_date else None)
            size = new.stat().st_size
            swap_in(new, db_path)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    log(f"loaded {date}: {counts['total']:,} grants (was {live_total:,}), {size:,} bytes, "
        f"{time.monotonic() - started:.0f} s")
    return True


# --- The D1 copy ------------------------------------------------------------------

SIDES = (("grant_instrument", "code"), ("grant_category", "code"), ("grant_eligibility", "code"), ("grant_cfda", "number"))
SYNC_TABLE = "CREATE TABLE grant_sync (grant_id INTEGER PRIMARY KEY, hash TEXT NOT NULL);"
# One opportunity as [columns..., instruments, categories, eligibility, listings], the last four as JSON.
RECORD_SQL = f"SELECT {', '.join(COLUMNS)}, " + ", ".join(
    f"(SELECT json_group_array({column}) FROM (SELECT {column} FROM {table} WHERE grant_id = g.id ORDER BY {column}))"
    for table, column in SIDES) + " FROM grants g"
LISTED = "(SELECT value FROM json_each(?))"
FTS_ROWS = ("g.id, g.title, g.description, g.number, g.agency_name, (SELECT group_concat(number, ' ') FROM "
            "(SELECT number FROM grant_cfda WHERE grant_id = g.id ORDER BY number)) FROM grants g")
FTS_VALUES = f"{FTS_ROWS} WHERE g.id IN {LISTED}"
FTS_COLUMNS = "rowid, title, description, number, agency_name, cfda"
# The index holds no text of its own, so a row leaves it by its stored text, before that is deleted.
REMOVE = (f"INSERT INTO grants_fts (grants_fts, {FTS_COLUMNS}) SELECT 'delete', {FTS_VALUES}",
          *(f"DELETE FROM {table} WHERE grant_id IN {LISTED}" for table, _ in SIDES),
          f"DELETE FROM grants WHERE id IN {LISTED}",
          f"DELETE FROM grant_sync WHERE grant_id IN {LISTED}")
ADD_GRANTS = (f"INSERT INTO grants ({', '.join(COLUMNS)}) SELECT "
              + ", ".join(f"value ->> {i}" for i in range(len(COLUMNS))) + " FROM json_each(?)")
ADD_PAIRS = "INSERT INTO {} SELECT value ->> 0, value ->> 1 FROM json_each(?)"
ADD_FTS = f"INSERT INTO grants_fts ({FTS_COLUMNS}) SELECT {FTS_VALUES}"
# A keyword index being rebuilt. The server reads only grants_fts, so it never sees this one until it is whole.
NEW_INDEX = "grants_fts_new"
MAKE_NEW_INDEX = re.search(r"CREATE VIRTUAL TABLE grants_fts .*?(?=;)", SCHEMA, re.S)[0].replace("grants_fts", NEW_INDEX)
# From where it stands, so a request sent twice adds nothing the second time.
FILL_NEW_INDEX = (f"INSERT INTO {NEW_INDEX} ({FTS_COLUMNS}) SELECT {FTS_ROWS} "
                  f"WHERE g.id > (SELECT coalesce(max(id), 0) FROM {NEW_INDEX}_docsize) AND g.id <= CAST(? AS INTEGER) ORDER BY g.id")
SWAP_INDEX = ("DROP TABLE grants_fts", f"ALTER TABLE {NEW_INDEX} RENAME TO grants_fts")
COUNTS_SQL = "SELECT " + ", ".join(f"(SELECT count(*) FROM {table}) AS {table}"
                                   for table in ("grants", *(table for table, _ in SIDES), "labels", "grants_fts_docsize"))
GRANT_INDEXES = len(re.findall(r" ON grants ", INDEXES))


class D1Error(Exception):
    """D1 could not be read or written."""


class D1:
    """The D1 HTTP API. run() is one transaction, so a request sent again after a lost answer finds
    either all of it done or none, and every write here gives the same rows when done twice."""

    def __init__(self, database: str = D1_ID, post: Callable[[bytes], dict] | None = None):
        self.post = post or self._http
        self.written = 0
        if post is None:
            if not re.fullmatch(r"[0-9a-f-]{36}", database) or not database.strip("0-"):
                raise D1Error("the D1 database id is not set (D1_ID)")
            account, self.token = (os.environ.get(name, "").strip() for name in ("CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_D1_TOKEN"))
            if not (account and self.token):
                raise D1Error("CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_D1_TOKEN are not set")
            self.url = D1_API.format(account, database)

    def _http(self, body: bytes) -> dict:
        request = urllib.request.Request(self.url, data=body, method="POST", headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json", "User-Agent": USER_AGENT})
        problem = ""
        for attempt in range(TRIES):
            if attempt:
                time.sleep(RETRY_SECONDS / 3 * attempt)
            try:
                with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                    return json.loads(response.read())
            except urllib.error.HTTPError as error:
                problem = f"HTTP {error.code}: {error.read()[:300].decode('utf-8', 'replace')}"
                if error.code not in (429, 500, 502, 503, 504):
                    break
            except (OSError, http.client.HTTPException, ValueError) as error:
                problem = f"{type(error).__name__}: {error}"
        raise D1Error(problem)

    def run(self, statements: list[tuple[str, list[str]]]) -> list[list[dict]]:
        """Each statement's rows. Parameters are strings: the API takes no other kind."""
        answer = self.post(json.dumps({"batch": [{"sql": sql, "params": params} for sql, params in statements]},
                                      ensure_ascii=False).encode())
        results = answer.get("result")
        if not answer.get("success") or not isinstance(results, list) or len(results) != len(statements):
            raise D1Error(f"D1 refused a query: {json.dumps(answer.get('errors'))[:300]}")
        for result in results:
            written = (result.get("meta") or {}).get("rows_written")
            if not isinstance(written, int):
                raise D1Error("D1 did not say how many rows it wrote; stopping")
            self.written += written
        return [result.get("results") or [] for result in results]

    def query(self, sql: str, *params: str) -> list[dict]:
        return self.run([(sql, list(params))])[0]


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def digest(record: tuple) -> str:
    """One opportunity's hash: every column and listed value, with the columns' names."""
    return hashlib.sha256(compact([COLUMNS, record]).encode()).hexdigest()[:32]


def d1_schema() -> list[tuple[str, list[str]]]:
    return [(sql.strip(), []) for sql in (SCHEMA + INDEXES + SYNC_TABLE).split(";") if sql.strip()]


def d1_hashes(d1: D1) -> dict[int, str]:
    found: dict[int, str] = {}
    last = -1
    while True:
        page = d1.query(f"SELECT grant_id, hash FROM grant_sync WHERE grant_id > CAST(? AS INTEGER) ORDER BY grant_id LIMIT {HASH_PAGE}", str(last))
        found.update((row["grant_id"], row["hash"]) for row in page)
        if len(page) < HASH_PAGE:
            return found
        last = page[-1]["grant_id"]


def write_batches(live: sqlite3.Connection, write: list[int], remove: list[int], hashes: dict[int, str]) -> Iterator[tuple[int, list]]:
    """(opportunities, statements) for each transaction. Whatever was there under the same ids goes first."""
    for start in range(0, len(remove), BATCH_GRANTS):
        ids = remove[start:start + BATCH_GRANTS]
        yield len(ids), [(sql, [compact(ids)]) for sql in REMOVE]

    def batch(records: list[tuple]) -> tuple[int, list]:
        ids = compact([record[0] for record in records])
        statements = [(sql, [ids]) for sql in REMOVE]
        statements.append((ADD_GRANTS, [compact([record[:len(COLUMNS)] for record in records])]))
        for i, (table, _) in enumerate(SIDES):
            pairs = [(record[0], value) for record in records for value in json.loads(record[len(COLUMNS) + i])]
            statements.append((ADD_PAIRS.format(table), [compact(pairs)]))
        statements += [(ADD_FTS, [ids]), (ADD_PAIRS.format("grant_sync"), [compact([(r[0], hashes[r[0]]) for r in records])])]
        return len(records), statements

    records: list[tuple] = []
    size = 0
    for grant_id in write:
        record = live.execute(f"{RECORD_SQL} WHERE g.id = ?", (grant_id,)).fetchone()
        length = len(compact(record).encode())
        if length > VALUE_BYTES:
            raise Refused(f"opportunity {grant_id} is too large for D1 ({length:,} bytes)")
        if records and (len(records) == BATCH_GRANTS or size + length > BATCH_BYTES):
            yield batch(records)
            records, size = [], 0
        records.append(record)
        size += length
    if records:
        yield batch(records)


def table_changes(d1: D1, live: sqlite3.Connection, table: str, columns: tuple[str, ...], keys: int) -> list[tuple[str, list[str]]]:
    """Statements that bring a small table (labels, meta) to the live database's rows."""
    names = ", ".join(columns)
    ours = {tuple(row) for row in live.execute(f"SELECT {names} FROM {table}")}
    theirs = {tuple(row[column] for column in columns) for row in d1.query(f"SELECT {names} FROM {table}")}
    kept = {row[:keys] for row in ours}
    gone = [row[:keys] for row in theirs if row[:keys] not in kept]
    where = " AND ".join(f"{column} = ?" for column in columns[:keys])
    return [(f"DELETE FROM {table} WHERE {where}", list(key)) for key in sorted(gone)] + [
        (f"INSERT OR REPLACE INTO {table} ({names}) VALUES ({', '.join('?' * len(columns))})", list(row)) for row in sorted(ours - theirs)]


@contextlib.contextmanager
def live_copy(path: Path) -> Iterator[sqlite3.Connection]:
    """The live database as it is now, for the whole block, even if it is replaced meanwhile."""
    with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, isolation_level=None, timeout=30)) as db:
        db.execute("BEGIN")
        if dict(db.execute("SELECT key, value FROM meta")).get("current") != "1":
            raise Refused("the live database is not a finished load")
        yield db


def d1_differences(d1: D1, live: sqlite3.Connection, hashes: dict[int, str]) -> list[str]:
    """What differs between D1 and the live database; empty when they match."""
    out = []
    theirs = d1_hashes(d1)
    missing, extra = hashes.keys() - theirs.keys(), theirs.keys() - hashes.keys()
    changed = [i for i in hashes.keys() & theirs.keys() if hashes[i] != theirs[i]]
    for what, ids in (("missing", missing), ("extra", extra), ("different", changed)):
        if ids:
            out.append(f"{len(ids):,} opportunities {what} (such as {', '.join(map(str, sorted(ids)[:5]))})")
    cursor = live.execute(COUNTS_SQL)
    ours = dict(zip((column[0] for column in cursor.description), cursor.fetchone()))
    counts = d1.query(COUNTS_SQL)[0]
    out += [f"{table}: {counts[table]:,} rows, the live database {n:,}" for table, n in ours.items() if counts[table] != n]
    for table, columns, keys in (("labels", ("kind", "code", "label"), 2), ("meta", ("key", "value"), 1)):
        changes = table_changes(d1, live, table, columns, keys)
        if changes:
            out.append(f"{table}: {len(changes)} rows differ")
    return out


def d1_tables(d1: D1) -> dict[str, str]:
    return {row["name"]: row["sql"] or "" for row in d1.query("SELECT name, sql FROM sqlite_master WHERE type = 'table'")}


def rebuild_index(d1: D1, ids: list[int]) -> None:
    """Make D1's keyword index again from the rows D1 holds, beside the one in use, and swap it in whole."""
    tables = d1_tables(d1)
    if splits_words_as_now(tables["grants_fts"]) and NEW_INDEX not in tables:
        log("D1: the keyword index is current; nothing to rebuild")
        return
    before = d1.written
    if NEW_INDEX in tables and not splits_words_as_now(tables[NEW_INDEX]):
        d1.query(f"DROP TABLE {NEW_INDEX}")
        del tables[NEW_INDEX]
    if NEW_INDEX not in tables:
        d1.query(MAKE_NEW_INDEX)
    done = d1.query(f"SELECT coalesce(max(id), 0) AS last FROM {NEW_INDEX}_docsize")[0]["last"]
    left = [i for i in ids if i > done]
    log(f"D1: {'resuming' if done else 'starting'} a new keyword index, {len(left):,} opportunities to go; searches keep the one in use")
    shown = time.monotonic()
    for start in range(0, len(left), INDEX_BATCH):
        d1.query(FILL_NEW_INDEX, str(left[start:start + INDEX_BATCH][-1]))
        if d1.written - before > REBUILD_MAX_ROWS:
            raise Refused(f"{d1.written - before:,} rows written to D1, over the limit of {REBUILD_MAX_ROWS:,}; stopped, "
                          "and the keyword index in use is as it was")
        if time.monotonic() - shown > 10:
            shown = time.monotonic()
            log(f"D1: {min(start + INDEX_BATCH, len(left)):,} of {len(left):,} opportunities, {d1.written - before:,} rows written")
    held = d1.query(f"SELECT count(*) AS n FROM {NEW_INDEX}_docsize")[0]["n"]
    if held != len(ids):
        d1.query(f"DROP TABLE {NEW_INDEX}")
        raise D1Error(f"the new keyword index held {held:,} opportunities, not {len(ids):,}; it was dropped and the one in use is as it was")
    try:
        d1.run([(sql, []) for sql in SWAP_INDEX])  # one transaction
    except D1Error:
        # The answer may have been lost after the swap was made.
        tables = d1_tables(d1)
        if NEW_INDEX in tables or not splits_words_as_now(tables["grants_fts"]):
            raise
    log(f"D1: the new keyword index is in use, {held:,} opportunities, {d1.written - before:,} rows written")


def sync_d1(path: Path, d1: D1, *, first: bool = False, large: bool = False, only_check: bool = False, rebuild: bool = False) -> str:
    """Make D1 match the live database (or only compare them), then rebuild its keyword index if asked to.
    Returns the file date both then hold."""
    started = time.monotonic()
    os.environ.pop("SQLITE_TMPDIR", None)  # load()'s, gone by now
    with only_run(path.parent), live_copy(path) as live:
        date = live.execute("SELECT value FROM meta WHERE key = 'file_date'").fetchone()[0]
        hashes = {record[0]: digest(record) for record in live.execute(f"{RECORD_SQL} ORDER BY g.id")}
        tables = d1_tables(d1)
        finished = "grant_sync" in tables and bool(d1.query("SELECT value FROM meta WHERE key = 'current' AND value = '1'"))
        if not finished and not first:
            raise Refused("D1 has no finished load; run once with --first-load")
        if "grant_sync" not in tables:
            d1.run(d1_schema())
            log("D1: made the tables")
        if not only_check:
            theirs = d1_hashes(d1)
            remove = sorted(theirs.keys() - hashes.keys())
            write = [i for i in hashes if theirs.get(i) != hashes[i]]
            changed = sum(i in theirs for i in write)
            sides = sum(live.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table, _ in SIDES)
            # A row and its index entries; two for each listed value; grant_sync; about two in the search index.
            each = 1 + GRANT_INDEXES + 2 * sides / max(1, len(hashes)) + 1 + 2
            estimate = round(each * (len(write) + changed + len(remove)))
            log(f"D1: {len(write) - changed:,} opportunities to add, {changed:,} to change, {len(remove):,} to remove; "
                f"about {estimate:,} rows to write")
            unusual = large or not finished
            cap = FIRST_LOAD_MAX_ROWS if unusual else MAX_ROWS
            if not unusual and len(write) + len(remove) > MAX_CHANGES:
                raise Refused(f"{len(write) + len(remove):,} opportunities would change in D1, over the limit of {MAX_CHANGES:,}; "
                              "nothing written. If that is right, run once with --allow-large")
            if estimate > cap:
                raise Refused(f"about {estimate:,} rows would be written to D1, over the limit of {cap:,}; nothing written")
            before, done, sent, shown = d1.written, 0, 0, time.monotonic()
            # An unfinished new keyword index would miss these changes: it goes with the first of them.
            pending: list = [(f"DROP TABLE IF EXISTS {NEW_INDEX}", [])] if NEW_INDEX in tables and write + remove else []
            for count, statements in write_batches(live, write, remove, hashes):
                if pending:
                    d1.run(pending)
                    done += sent
                    if d1.written - before > cap:
                        raise Refused(f"{d1.written - before:,} rows written to D1, over the limit of {cap:,}; stopped, "
                                      "and what is written stays")
                    if time.monotonic() - shown > 10:
                        shown = time.monotonic()
                        log(f"D1: {done:,} of {len(write) + len(remove):,} opportunities, {d1.written - before:,} rows written")
                pending, sent = statements, count
            # With the last opportunities, so an ordinary day's changes and its new date arrive together.
            pending = pending + table_changes(d1, live, "labels", ("kind", "code", "label"), 2) + table_changes(
                d1, live, "meta", ("key", "value"), 1)
            if pending:
                d1.run(pending)
            if first:
                d1.query("ANALYZE")  # the query planner's statistics, which the live database has too
        if rebuild:
            rebuild_index(d1, sorted(hashes))
        problems = d1_differences(d1, live, hashes)
        if not splits_words_as_now(d1_tables(d1)["grants_fts"]):
            # It answers as before, so a daily run goes on; only a check asked for says it is wrong.
            old = "the keyword index is of an older kind; run once with --rebuild-index"
            if only_check:
                problems.append(old)
            else:
                log(f"warning: D1: {old}")
    if problems:
        raise D1Error("D1 does not match the live database: " + "; ".join(problems))
    log(f"D1 matches: {date}, {len(hashes):,} grants, {d1.written:,} rows written, {time.monotonic() - started:.0f} s")
    return date


def d1_step(path: Path, status: Path | None, connect: Callable[[], D1], **how) -> int:
    """sync_d1 as the last step of a run."""
    return noted_step(status, "file_date", lambda: sync_d1(path, connect(), **how))


def noted_step(status: Path | None, fact: str, step: Callable[[], str]) -> int:
    """A D1 step, which returns what D1 then holds (`fact`): a failure is reported, never raised.
    The attachments job's (deploy/origin/grants-gov-attachments/sync.py) is run with this too."""
    try:
        note: dict = {"ok": True, fact: step()}
    except (Refused, D1Error, OSError, sqlite3.Error, KeyError, ValueError) as error:
        note = {"ok": False, "why": f"{type(error).__name__}: {error}"}
        log(f"D1 FAILED, the live database is not affected: {note['why']}")
    if status:
        # copy-health.py reads this; after a failure what D1 was last known to hold stays.
        with contextlib.suppress(OSError, ValueError):
            note = {fact: json.loads(status.read_text()).get(fact), **note}
        note["checked_at"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        new = status.with_name(f"{status.name}.new")
        new.write_text(json.dumps(note) + "\n")
        os.replace(new, status)
    return 0 if note["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Load Grants.gov's daily file into a SQLite database and its D1 copy.")
    parser.add_argument("--db", type=Path, required=True, help="the live database; replaced whole")
    parser.add_argument("--file", type=Path, help="load this zip or XML instead of downloading")
    parser.add_argument("--force", action="store_true",
                        help="load even if that date is loaded, and accept a small, shrunken or oddly read file")
    d1 = parser.add_mutually_exclusive_group()
    d1.add_argument("--d1", action="store_true", help="after the load, write what changed to the D1 copy")
    d1.add_argument("--first-load", action="store_true", help="fill an empty D1 database from the live one; resumes")
    d1.add_argument("--allow-large", action="store_true", help="write what changed to D1 without the usual ceilings")
    d1.add_argument("--rebuild-index", action="store_true", help="make D1's keyword index again; resumes")
    d1.add_argument("--check", action="store_true", help="only compare D1 with the live database")
    parser.add_argument("--d1-id", default=D1_ID, help="another D1 database")
    parser.add_argument("--d1-status", type=Path, help="write the D1 step's outcome here as JSON")
    args = parser.parse_args(argv)
    # systemd stops a run with SIGTERM: leave through the finally blocks so nothing stays behind.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    path = args.db.absolute()
    failed = 0
    if not (args.first_load or args.allow_large or args.rebuild_index or args.check):
        try:
            load(path, args.file, args.force)
        except (Refused, OSError, sqlite3.Error, ElementTree.ParseError, zipfile.BadZipFile, zlib.error, EOFError) as error:
            log(f"FAILED, the live database is unchanged: {type(error).__name__}: {error}")
            failed = 1
        if not args.d1:
            return failed
    # Also after a failed load: D1 may still be behind the live database.
    return max(failed, d1_step(path, args.d1_status, lambda: D1(args.d1_id),
                               first=args.first_load, large=args.allow_large, only_check=args.check, rebuild=args.rebuild_index))


if __name__ == "__main__":
    sys.exit(main())
