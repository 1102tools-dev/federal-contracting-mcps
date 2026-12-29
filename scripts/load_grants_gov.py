#!/usr/bin/env python3
"""Build the hosted Grants.gov server's database from Grants.gov's public daily file.

Grants.gov posts one zip a day (about 09:40 UTC) holding every opportunity as XML. This
finds the newest one, reads it as a stream (the XML is never unpacked to disk or held in
memory), writes a new SQLite file beside the live one and renames it into place, so
readers only ever see a complete database. A run that finds nothing newer than the live
database does nothing. The new file is refused, and the live one left alone, when it is
too small, much smaller than the live one, or fails its integrity checks.

    python3 load_grants_gov.py --db /path/grants-gov.sqlite
    ... --file GrantsDBExtractYYYYMMDDv2.zip   load a local zip or XML; no network
    ... --force   load even if that date is loaded, and accept a small or shrunken file

Everything temporary lives in <db>.work, removed when the run ends and, after a killed
run, when the next one starts. Python standard library only (SQLite 3.43 or newer).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import html
import http.client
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
  content='', contentless_delete=0, tokenize='porter unicode61 remove_diacritics 2');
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


def download_newest(work: Path, live: dt.date | None, force: bool) -> tuple[Path, dt.date] | None:
    """The newest posted file, or None when the live database already holds it."""
    today = eastern_today()
    for back in range(DAYS_BACK + 1):
        day = today - dt.timedelta(days=back)
        if live and day <= live and not force:
            return None
        target = work / URL.format(day).rpartition("/")[2]
        if fetch(URL.format(day), target):
            return target, day
    raise Refused(f"no daily file posted for {today - dt.timedelta(days=DAYS_BACK)} to {today}")


# --- Build ------------------------------------------------------------------------


def build(source: Path, date: dt.date, target: Path) -> dict:
    """Write a complete database for source at target. Returns {'total', 'skipped'}."""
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
                        if kind and code not in LABELS[kind]:
                            unlabeled.add(f"{kind} {code}")
                elif name in FIELDS:
                    column, read = FIELDS[name]
                    row[column] = read(text)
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
                        " ".join(many["grant_cfda"])))
    if skipped:
        log(f"warning: skipped {skipped:,} records with a repeated id or no id, number or title")
    if unknown:
        log(f"warning: new elements in the file, not stored: {', '.join(sorted(unknown)[:20])}")
    if unlabeled:
        log(f"warning: codes with no label: {', '.join(sorted(unlabeled)[:20])}")
    return {"total": len(seen), "skipped": skipped}


# --- Check and swap ---------------------------------------------------------------


def live_state(path: Path) -> tuple[dt.date | None, int]:
    """File date and grant count of the live database; (None, 0) when there is none to read."""
    if not path.exists():
        return None, 0
    try:
        with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)) as db:
            meta = dict(db.execute("SELECT key, value FROM meta"))
            if meta.get("current") != "1":
                return None, 0
            return dt.date.fromisoformat(meta["file_date"]), int(meta["total"])
    except (sqlite3.Error, KeyError, ValueError) as error:
        log(f"warning: the live database cannot be read ({error}); building a new one")
        return None, 0


def check(path: Path, counts: dict, live_total: int, force: bool) -> None:
    """Raise Refused unless the new database is fit to serve. force skips the size checks only."""
    with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
        result = db.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise Refused(f"integrity check failed: {result}")
        total = db.execute("SELECT count(*) FROM grants").fetchone()[0]
        indexed = db.execute("SELECT count(*) FROM grants_fts").fetchone()[0]
    if total != counts["total"] or indexed != total:
        raise Refused(f"{total:,} grants stored, {indexed:,} in the search index, {counts['total']:,} read")
    if force:
        return
    if total < MIN_GRANTS:
        raise Refused(f"only {total:,} grants (at least {MIN_GRANTS:,} expected)")
    if total < live_total * (1 - MAX_SHRINK):
        raise Refused(f"{total:,} grants, more than {MAX_SHRINK:.0%} fewer than the live {live_total:,}")
    if counts["skipped"] > total * MAX_SKIPPED:
        raise Refused(f"{counts['skipped']:,} records could not be read; the file's format may have changed")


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
        live_date, live_total = live_state(db_path)
        date = file_date(source) if source else None
        if date and live_date and date <= live_date and not force:
            log(f"nothing to do: {live_date} is loaded, the file is {date}")
            return False
        work.mkdir()
        os.environ["SQLITE_TMPDIR"] = str(work)  # index sorts
        try:
            if source is None:
                found = download_newest(work, live_date, force)
                if found is None:
                    log(f"nothing to do: {live_date} is the newest file")
                    return False
                source, date = found
            new = work / db_path.name
            counts = build(source, date, new)
            check(new, counts, live_total, force)
            size = new.stat().st_size
            swap_in(new, db_path)
        finally:
            shutil.rmtree(work, ignore_errors=True)
    log(f"loaded {date}: {counts['total']:,} grants (was {live_total:,}), {size:,} bytes, "
        f"{time.monotonic() - started:.0f} s")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Load Grants.gov's daily file into a SQLite database.")
    parser.add_argument("--db", type=Path, required=True, help="the live database; replaced whole")
    parser.add_argument("--file", type=Path, help="load this zip or XML instead of downloading")
    parser.add_argument("--force", action="store_true",
                        help="load even if that date is loaded, and accept a small or shrunken file")
    args = parser.parse_args(argv)
    # systemd stops a run with SIGTERM: leave through the finally blocks so nothing stays behind.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        load(args.db.absolute(), args.file, args.force)
    except (Refused, OSError, sqlite3.Error, ElementTree.ParseError, zipfile.BadZipFile, zlib.error, EOFError) as error:
        log(f"FAILED, the live database is unchanged: {type(error).__name__}: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
