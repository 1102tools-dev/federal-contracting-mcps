"""Mirror SAM.gov's public contract opportunities file into the hosted D1 database.

SAM.gov publishes ContractOpportunitiesFullCSV.csv daily without a key. It is a
full list of every active notice, not a daily delta, so each run makes D1 match
the file: new notices are inserted, changed notices updated, and notices no
longer in the file (archived by SAM.gov) deleted. Notices already past their
archive date are skipped even if the file still lists them.

The file also lists every earlier version of a notice (each amendment is its
own row, still marked active), so each row is flagged is_latest; the tools
show only the latest version by default.

    python scripts/load_sam_opportunities.py --remote            # nightly job
    python scripts/load_sam_opportunities.py --local --csv f.csv  # wrangler dev

Only changed rows are written. The run aborts before writing if the file's
columns change or it holds far fewer notices than the database.
"""
import argparse, codecs, csv, datetime as dt, difflib, hashlib, io, json, re, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
WORKER_DIR = ROOT / "deploy/sam-gov"
DATABASE = "sam-gov-opportunities"
HISTORY_DATABASE = "sam-gov-opportunities-history"
HISTORY_OLDER_DATABASE = "sam-gov-opportunities-history-older"
RETENTION_YEARS = 3
OLDER_RETENTION_YEARS = 6
RECENT_ARCHIVE_YEARS = 1
MAX_DIFF_CHARS = 16000
SOURCE_URL = ("https://sam.gov/api/prod/fileextractservices/v1/api/download/"
              "Contract%20Opportunities/datagov/ContractOpportunitiesFullCSV.csv?privacy=Public")
# Refuse to replace the table with a file this much smaller than what is loaded.
MIN_KEEP_RATIO = 0.6
MIN_ROWS = 20000
SQL_CHUNK_BYTES = 20_000_000
DELETE_BATCH = 500
PAGE = 20000
D1_MAX_ATTEMPTS = 3
D1_RETRY_BASE_SECONDS = 2.0

# Source column -> D1 column. None means the column is read but not stored.
COLUMNS = {
    "NoticeId": "notice_id", "Title": "title", "Sol#": "solicitation_number",
    "Department/Ind.Agency": "department", "CGAC": "cgac", "Sub-Tier": "sub_tier",
    "FPDS Code": "fpds_code", "Office": "office", "AAC Code": "aac_code",
    "PostedDate": "posted_at", "Type": "notice_type", "BaseType": "base_type",
    "ArchiveType": "archive_type", "ArchiveDate": "archive_date",
    "SetASideCode": "set_aside_code", "SetASide": "set_aside",
    "ResponseDeadLine": "response_deadline", "NaicsCode": "naics_code",
    "ClassificationCode": "psc_code", "PopStreetAddress": "pop_street", "PopCity": "pop_city",
    "PopState": "pop_state", "PopZip": "pop_zip", "PopCountry": "pop_country", "Active": None,
    "AwardNumber": "award_number", "AwardDate": "award_date", "Award$": "award_amount",
    "Awardee": "awardee", "PrimaryContactTitle": "primary_contact_title",
    "PrimaryContactFullname": "primary_contact_name", "PrimaryContactEmail": "primary_contact_email",
    "PrimaryContactPhone": "primary_contact_phone", "PrimaryContactFax": "primary_contact_fax",
    "SecondaryContactTitle": "secondary_contact_title",
    "SecondaryContactFullname": "secondary_contact_name",
    "SecondaryContactEmail": "secondary_contact_email",
    "SecondaryContactPhone": "secondary_contact_phone", "SecondaryContactFax": "secondary_contact_fax",
    "OrganizationType": "organization_type", "State": "office_state", "City": "office_city",
    "ZipCode": "office_zip", "CountryCode": "office_country",
    "AdditionalInfoLink": "additional_info_link", "Link": None, "Description": "description",
}
FIELDS = [c for c in COLUMNS.values() if c] + ["posted_date", "response_deadline_utc", "is_latest"]
DIFF_FIELDS = [c for c in COLUMNS.values() if c and c != "notice_id"]
# Fields that always change when SAM.gov mints a new NoticeId for an amendment.
VERSION_META_FIELDS = frozenset({"posted_at", "posted_date"})
ARCHIVED_FIELDS = FIELDS + ["archived_on", "source_file"]

EASTERN = ZoneInfo("America/New_York")
# Contracting office state -> time zone, for deadlines published without one.
# sam.gov's API carries the zone (responseTz); the file does not.
OFFICE_ZONES = {
    "America/New_York": {"CT", "DC", "DE", "FL", "GA", "IN", "KY", "MA", "MD", "ME", "MI", "NC", "NH", "NJ",
                         "NY", "OH", "PA", "RI", "SC", "VA", "VT", "WV"},
    "America/Chicago": {"AL", "AR", "IA", "IL", "KS", "LA", "MN", "MO", "MS", "ND", "NE", "OK", "SD", "TN",
                        "TX", "WI"},
    "America/Denver": {"CO", "ID", "MT", "NM", "UT", "WY"},
    "America/Phoenix": {"AZ"},
    "America/Los_Angeles": {"CA", "NV", "OR", "WA"},
    "America/Anchorage": {"AK"},
    "Pacific/Honolulu": {"HI"},
    "America/Puerto_Rico": {"PR", "VI"},
    "Pacific/Guam": {"GU", "MP"},
    "Europe/Berlin": {"AE"},  # Armed Forces Europe; DISA/DITCO Europe deadlines are Europe/Berlin
}
UTF8_SEQUENCE = re.compile(rb"[\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}")
MOJIBAKE = [("â€™", "’"), ("â€˜", "‘"), ("â€œ", "“"), ("â€?", "”"), ("â€“", "–"), ("â€”", "—"),
            ("â€¢", "•"), ("â€¦", "…"), ("Â§", "§"), ("Â°", "°"), ("Â®", "®"), ("Â ", " ")]
codecs.register_error("sam_latin1", lambda e: (e.object[e.start:e.end].decode("latin-1"), e.end))


def fix_text(value):
    """The file is mostly Windows-1252, but some fields mix in UTF-8 sequences.

    Decode valid UTF-8 sequences as UTF-8 and every other byte as Windows-1252.
    """
    if value.isascii():
        return value
    raw, out, last = value.encode("latin-1"), [], 0
    for match in UTF8_SEQUENCE.finditer(raw):
        out.append(raw[last:match.start()].decode("cp1252", errors="sam_latin1"))
        try:
            out.append(match.group().decode("utf-8"))
        except UnicodeDecodeError:
            out.append(match.group().decode("cp1252", errors="sam_latin1"))
        last = match.end()
    out.append(raw[last:].decode("cp1252", errors="sam_latin1"))
    text = "".join(out)
    # Some notices arrive already garbled upstream (UTF-8 punctuation read as
    # Windows-1252, with undefined bytes replaced by '?'). Repair the common ones.
    for garbled, fixed in MOJIBAKE:
        text = text.replace(garbled, fixed)
    return text


def office_zone(state):
    """Time zone of a contracting office's state (most of the state, where it
    has two), or None when unknown."""
    for zone, states in OFFICE_ZONES.items():
        if state in states:
            return ZoneInfo(zone)
    return None


def utc_deadline(value, office_state=None):
    """UTC timestamp for comparisons. The file drops the time zone from some
    deadlines; those are read in the contracting office's time zone (Eastern
    when the office state is unknown), and date-only deadlines as the end of
    that day."""
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError:
        return None
    if len(value) == 10:
        parsed = parsed.replace(hour=23, minute=59, second=59)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=office_zone(office_state) or EASTERN)
    return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def day(value):
    return value[:10] if value and re.match(r"\d{4}-\d{2}-\d{2}", value) else None


def set_aside_code(value):
    # A few rows carry JSON-looking codes such as ["SBA"] or [""].
    if value and value.startswith("["):
        try:
            codes = [c for c in json.loads(value) if c]
        except ValueError:
            codes = []
        value = codes[0] if codes else None
    return value or None


def amount(value):
    if not value:
        return None
    try:
        return float(value.replace("$", "").replace(",", ""))
    except ValueError:
        return None


def normalize(source):
    row = {}
    for column, field in COLUMNS.items():
        if field:
            text = fix_text(source[column]).replace("\r\n", "\n").replace("\x00", "").strip()
            row[field] = text or None
    row["posted_date"] = day(row["posted_at"])
    row["archive_date"] = day(row["archive_date"])
    row["award_date"] = day(row["award_date"])
    row["award_amount"] = amount(row["award_amount"])
    row["set_aside_code"] = set_aside_code(row["set_aside_code"])
    row["response_deadline_utc"] = utc_deadline(row["response_deadline"], row["office_state"])
    return row


def version_key(row):
    """Rows sharing a key are versions of one notice. Versions share a
    solicitation number, sub-tier, and notice type: offices often post a
    solicitation, presolicitation, or special notice as separate current
    notices under one number, and the file has no link between versions.
    Award notices must also share the award number and awardee, since one
    solicitation can have thousands of awards."""
    if not row["solicitation_number"]:
        return None
    key = (row["solicitation_number"].upper(), row["sub_tier"], row["notice_type"])
    if row["notice_type"] == "Award Notice":
        if not (row["award_number"] or row["awardee"]):
            return None
        key += (row["award_number"], row["awardee"])
    return key


def mark_latest(rows):
    """Flag the most recently posted version of each notice and hash every row."""
    latest = {}
    for row in rows.values():
        key = version_key(row)
        if key is not None:
            rank = (row["posted_at"] or "", row["notice_id"])
            if key not in latest or rank > latest[key][0]:
                latest[key] = (rank, row["notice_id"])
    newest = {notice_id for _, notice_id in latest.values()}
    for row in rows.values():
        row["is_latest"] = 1 if version_key(row) is None or row["notice_id"] in newest else 0
        row["row_hash"] = hashlib.sha256(json.dumps([row[f] for f in FIELDS]).encode()).hexdigest()
    return rows


def parse_all(raw, today):
    """Return (active rows by notice ID, count skipped as past archive date, inactive/past-archive rows by ID)."""
    text = raw.decode("latin-1")
    if text.startswith("\xef\xbb\xbf"):
        text = text[3:]
    csv.field_size_limit(sys.maxsize)
    reader = csv.DictReader(io.StringIO(text, newline=""))
    if reader.fieldnames != list(COLUMNS):
        raise SystemExit(f"SAM.gov changed the file's columns; review before loading: {reader.fieldnames}")
    rows, archived, skipped = {}, {}, 0
    for source in reader:
        if not source["NoticeId"]:
            continue
        if source["Active"] != "Yes":
            row = normalize(source)
            archived[row["notice_id"]] = row
            continue
        row = normalize(source)
        if row["archive_date"] and row["archive_date"] < today:
            skipped += 1
            archived[row["notice_id"]] = row
            continue
        rows[row["notice_id"]] = row
    return mark_latest(rows), skipped, archived


def parse(raw, today):
    """Return (rows by notice ID, count skipped as past their archive date)."""
    rows, skipped, _ = parse_all(raw, today)
    return rows, skipped


def download():
    request = urllib.request.Request(SOURCE_URL, headers={"User-Agent": "1102tools-sam-loader"})
    with urllib.request.urlopen(request, timeout=600) as response:
        modified = response.headers.get("Last-Modified")
        raw = response.read()
    file_date = (dt.datetime.strptime(modified, "%a, %d %b %Y %H:%M:%S %Z").date().isoformat()
                 if modified else dt.date.today().isoformat())
    return raw, file_date


def quote(value):
    if value is None:
        return "NULL"
    if isinstance(value, float):
        return repr(value)
    return "'" + str(value).replace("'", "''") + "'"


def upsert_sql(row):
    columns = FIELDS + ["row_hash"]
    updates = ", ".join(f"{c}=excluded.{c}" for c in columns if c != "notice_id")
    return (f"INSERT INTO opportunities ({', '.join(columns)}) VALUES "
            f"({', '.join(quote(row[c]) for c in columns)}) "
            f"ON CONFLICT(notice_id) DO UPDATE SET {updates};")


def plan(rows, existing):
    """Statements that make the table match rows, plus change counts."""
    added = [r for i, r in rows.items() if i not in existing]
    changed = [r for i, r in rows.items() if i in existing and existing[i] != r["row_hash"]]
    removed = sorted(set(existing) - set(rows))
    statements = [upsert_sql(r) for r in added + changed]
    for start in range(0, len(removed), DELETE_BATCH):
        ids = ", ".join(quote(i) for i in removed[start:start + DELETE_BATCH])
        statements.append(f"DELETE FROM opportunities WHERE notice_id IN ({ids});")
    return statements, {"added": len(added), "updated": len(changed), "removed": len(removed)}


def build_dropdown_rollups(shard):
    """Pre-compute per-Notice-Type and per-Set-Aside Explorer archive rollups using covering indexes."""
    is_remote = getattr(shard, "target", None) == "remote"

    def paced_query(sql):
        res = shard.query(sql)
        if is_remote:
            time.sleep(3.5)
        return res

    def collect(index_name, col_expr, is_set_aside=False):
        totals = paced_query(
            f"SELECT {col_expr} AS dim, COUNT(*) AS count "
            f"FROM archived_opportunities INDEXED BY {index_name} WHERE is_latest = 1 GROUP BY dim"
        )
        timelines = paced_query(
            f"SELECT {col_expr} AS dim, substr(posted_date, 1, 7) AS value, COUNT(*) AS count "
            f"FROM archived_opportunities INDEXED BY {index_name} "
            f"WHERE is_latest = 1 AND posted_date IS NOT NULL GROUP BY dim, value"
        )
        agencies = paced_query(
            f"SELECT {col_expr} AS dim, department AS value, COUNT(*) AS count "
            f"FROM archived_opportunities INDEXED BY {index_name} WHERE is_latest = 1 GROUP BY dim, value"
        )
        cross = paced_query(
            f"SELECT {col_expr} AS dim, {'notice_type' if is_set_aside else 'set_aside_code'} AS value, COUNT(*) AS count "
            f"FROM archived_opportunities INDEXED BY {index_name} WHERE is_latest = 1 GROUP BY dim, value"
        )
        naics_rows = paced_query(
            f"SELECT {col_expr} AS dim, naics_code AS value, COUNT(*) AS count "
            f"FROM archived_opportunities INDEXED BY {index_name} "
            f"WHERE is_latest = 1 AND naics_code IS NOT NULL AND naics_code != '' GROUP BY dim, value"
        )
        out = {}
        for r in totals:
            k = r["dim"]
            if not k and not is_set_aside:
                continue
            key = k if k else "(Unspecified)"
            out[key] = {
                "total": int(r["count"] or 0),
                "timeline": [],
                "agency": [],
                "notice_type": [] if is_set_aside else [{"value": k, "count": int(r["count"] or 0)}],
                "set_aside": [{"value": None if key == "(Unspecified)" else key, "count": int(r["count"] or 0)}] if is_set_aside else [],
                "naics": [],
            }
        for r in timelines:
            key = r["dim"] if r["dim"] else ("(Unspecified)" if is_set_aside else None)
            if key in out:
                out[key]["timeline"].append({"value": r["value"], "count": int(r["count"] or 0)})
        for bucket_name, rows, cap in [
            ("agency", agencies, 25),
            ("notice_type" if is_set_aside else "set_aside", cross, 25),
            ("naics", naics_rows, 25),
        ]:
            grouped = {}
            for r in rows:
                key = r["dim"] if r["dim"] else ("(Unspecified)" if is_set_aside else None)
                if key in out:
                    grouped.setdefault(key, []).append({"value": r["value"], "count": int(r["count"] or 0)})
            for key, items in grouped.items():
                items.sort(key=lambda x: (-x["count"], x["value"] or ""))
                if bucket_name == "naics":
                    out[key]["naics_distinct"] = len(items)
                    out[key]["naics_null_count"] = max(0, out[key]["total"] - sum(x["count"] for x in items))
                out[key][bucket_name] = items[:cap]
        for key, item in out.items():
            if "naics_distinct" not in item:
                item["naics_distinct"] = 0
                item["naics_null_count"] = item["total"]
            item["timeline"].sort(key=lambda x: x["value"] or "", reverse=True)
            item["timeline"] = item["timeline"][:80]
        return out

    return {
        "explorer_nt_rollups": collect("arch_type_posted", "notice_type", is_set_aside=False),
        "explorer_sa_rollups": collect("arch_set_aside_posted", "COALESCE(NULLIF(set_aside_code, ''), '(Unspecified)')", is_set_aside=True),
    }


# Overview rollups keep deep per-database lists so a code outside one database's
# top few still carries that database's count into the merged top 10. The
# per-code maps stay shallow: each one is a single load_status value, and D1
# caps a SQL statement at 100 KB.
DEEP_CAPS = {"agency": 150, "notice_type": 100, "set_aside": 100, "naics": 600}
SHALLOW_CAPS = {"agency": 25, "notice_type": 25, "set_aside": 25, "naics": 25}


def overview_rollup(shard, total):
    """Explorer overview rollup for one archive database (read by the Worker in one row)."""
    q = shard.query
    naics_meta = q(
        "SELECT COUNT(DISTINCT CASE WHEN naics_code IS NOT NULL AND naics_code != '' THEN naics_code END) AS d, "
        "COALESCE(SUM(CASE WHEN naics_code IS NULL OR naics_code = '' THEN 1 ELSE 0 END), 0) AS nc "
        "FROM archived_opportunities WHERE is_latest = 1"
    )
    naics_distinct = int((naics_meta[0].get("d") if naics_meta else 0) or 0)
    naics_null_count = int((naics_meta[0].get("nc") if naics_meta else 0) or 0)
    return {
        "total": total,
        "timeline": q("SELECT substr(posted_date, 1, 7) AS value, COUNT(*) AS count FROM archived_opportunities WHERE is_latest = 1 AND posted_date IS NOT NULL GROUP BY value ORDER BY value DESC LIMIT 80"),
        "agency": q(f"SELECT department AS value, COUNT(*) AS count FROM archived_opportunities WHERE is_latest = 1 GROUP BY value ORDER BY count DESC LIMIT {DEEP_CAPS['agency']}"),
        "notice_type": q(f"SELECT notice_type AS value, COUNT(*) AS count FROM archived_opportunities WHERE is_latest = 1 GROUP BY value ORDER BY count DESC LIMIT {DEEP_CAPS['notice_type']}"),
        "set_aside": q(f"SELECT set_aside_code AS value, COUNT(*) AS count FROM archived_opportunities WHERE is_latest = 1 GROUP BY value ORDER BY count DESC LIMIT {DEEP_CAPS['set_aside']}"),
        "naics": q(f"SELECT naics_code AS value, COUNT(*) AS count FROM archived_opportunities WHERE is_latest = 1 AND naics_code IS NOT NULL AND naics_code != '' GROUP BY value ORDER BY count DESC LIMIT {DEEP_CAPS['naics']}"),
        "naics_distinct": naics_distinct,
        "naics_null_count": naics_null_count,
    }


ACTIVE_OVERVIEW_SQL = (
    "WITH m AS MATERIALIZED ( SELECT substr(o.posted_date, 1, 7) AS ym, o.department AS dep, o.notice_type AS nt, "
    "o.set_aside_code AS sa, o.naics_code AS na FROM opportunities o INDEXED BY opp_facets WHERE o.is_latest = 1 ) "
    "SELECT * FROM (SELECT 'tl' AS k, ym AS value, COUNT(*) AS count FROM m WHERE ym IS NOT NULL GROUP BY ym ORDER BY ym DESC LIMIT 80) "
    "UNION ALL SELECT * FROM (SELECT 'ag' AS k, dep AS value, COUNT(*) AS count FROM m GROUP BY dep ORDER BY count DESC LIMIT 150) "
    "UNION ALL SELECT * FROM (SELECT 'nt' AS k, nt AS value, COUNT(*) AS count FROM m GROUP BY nt ORDER BY count DESC LIMIT 20) "
    "UNION ALL SELECT * FROM (SELECT 'sa' AS k, sa AS value, COUNT(*) AS count FROM m GROUP BY sa ORDER BY count DESC LIMIT 100) "
    "UNION ALL SELECT * FROM (SELECT 'na' AS k, na AS value, COUNT(*) AS count FROM m WHERE na IS NOT NULL AND na != '' "
    "GROUP BY na ORDER BY count DESC LIMIT 600)"
)


# Days past the file date the archive-day rollups cover; a file older than this
# makes the Worker count Live only overviews live instead.
ARCHIVE_DAYS_AHEAD = 7


def archive_day_rollups(rows, file_date):
    """Per archive date, the overview rollup of the latest notices with that date, from
    the file date through ARCHIVE_DAYS_AHEAD days later (rows past their archive date
    are already left out of the table, so this covers every row due by then).

    SAM.gov archives a notice early on its archive date (US Eastern), but that day's
    file still lists it. Search leaves such notices out of Live only, so the Worker
    takes the days up to today (US Eastern) out of the stored rollup to match it."""
    through = (dt.date.fromisoformat(file_date) + dt.timedelta(days=ARCHIVE_DAYS_AHEAD)).isoformat()
    days = {}
    for row in rows.values():
        ad = row.get("archive_date")
        if not row.get("is_latest") or not ad or ad > through:
            continue
        b = days.setdefault(ad, {"tl": {}, "ag": {}, "nt": {}, "sa": {}, "na": {}})
        posted = row.get("posted_date")
        # Same buckets as ACTIVE_OVERVIEW_SQL (keyed by value; None is SQL NULL).
        if posted is not None:
            b["tl"][posted[:7]] = b["tl"].get(posted[:7], 0) + 1
        for key, field in (("ag", "department"), ("nt", "notice_type"), ("sa", "set_aside_code")):
            b[key][row.get(field)] = b[key].get(row.get(field), 0) + 1
        if row.get("naics_code"):
            b["na"][row["naics_code"]] = b["na"].get(row["naics_code"], 0) + 1
    out = {}
    for ad, b in sorted(days.items()):
        listed = {k: [{"value": v, "count": c} for v, c in sorted(m.items(), key=lambda kv: (-kv[1], str(kv[0])))] for k, m in b.items()}
        out[ad] = {"total": sum(b["nt"].values()), "timeline": listed["tl"], "agency": listed["ag"],
                   "notice_type": listed["nt"], "set_aside": listed["sa"], "naics": listed["na"]}
    return out, through


def active_overview_rollup(db, source_sha, rows=None, file_date=None):
    """The Explorer landing page's unfiltered active rollup, computed once per load.

    Same query and shape as the Worker's live path (explorer-api.ts runFacetBatch),
    stored in load_status.active_overview_rollup with the load's source_sha256 so the
    Worker serves it only for the data now in the table. One ~500K-row read per night
    replaces one per landing-page cache miss. With the load's rows, also stores the
    archive-day rollups (archive_day_rollups) the Worker takes out for Live only."""
    buckets = {"tl": [], "ag": [], "nt": [], "sa": [], "na": []}
    for row in db.query(ACTIVE_OVERVIEW_SQL):
        if row["k"] in buckets:
            buckets[row["k"]].append({"value": row["value"], "count": int(row["count"] or 0)})
    rollup = {"total": sum(r["count"] for r in buckets["nt"]), "timeline": buckets["tl"], "agency": buckets["ag"],
              "notice_type": buckets["nt"], "set_aside": buckets["sa"], "naics": buckets["na"]}
    stored = {"source_sha256": source_sha, "rollup": rollup}
    if rows is not None and file_date:
        stored["archive_days"], stored["archive_days_through"] = archive_day_rollups(rows, file_date)
    return stored


def merge_rollup_shapes(parts, caps=None):
    """Combine per-shard RollupShape dicts into one 6-year RollupShape."""
    caps = caps or SHALLOW_CAPS
    valid = [p for p in parts if isinstance(p, dict)]
    if not valid:
        return {"total": 0, "timeline": [], "agency": [], "notice_type": [], "set_aside": [], "naics": []}
    if len(valid) == 1:
        return valid[0]

    def sum_bucket(key, cap=None):
        counts = {}
        for p in valid:
            for r in p.get(key) or []:
                v = r.get("value")
                counts[v] = counts.get(v, 0) + int(r.get("count") or 0)
        items = [{"value": k, "count": c} for k, c in counts.items()]
        if key == "timeline":
            items.sort(key=lambda x: x["value"] or "", reverse=True)
            return items[:80]
        items.sort(key=lambda x: (-x["count"], x["value"] or ""))
        return items[:cap] if cap else items

    return {
        "total": sum(int(p.get("total") or 0) for p in valid),
        "timeline": sum_bucket("timeline"),
        "agency": sum_bucket("agency", caps["agency"]),
        "notice_type": sum_bucket("notice_type", caps["notice_type"]),
        "set_aside": sum_bucket("set_aside", caps["set_aside"]),
        "naics": sum_bucket("naics", caps["naics"]),
    }


def merge_rollup_maps(maps):
    """Combine per-shard {code: RollupShape} dicts across shards."""
    valid = [m for m in maps if isinstance(m, dict)]
    keys = sorted({k for m in valid for k in m.keys()})
    return {k: merge_rollup_shapes([m[k] for m in valid if k in m]) for k in keys}


def build_active_archive_mirror(hist_st, older_st=None, latest_50_rows=None):
    """Build compact load_status mirror keys so Explorer/status calls never wait on cold 6 GB archive replicas."""
    has_older = isinstance(older_st, dict) and int(older_st.get("archived_notices") or 0) > 0
    total_arch = int(hist_st.get("archived_notices") or 0) + (int(older_st.get("archived_notices") or 0) if has_older else 0)
    total_lat = int(hist_st.get("latest_versions") or 0) + (int(older_st.get("latest_versions") or 0) if has_older else 0)
    cutoff = (older_st.get("retention_cutoff_posted_date") if has_older else None) or hist_st.get("retention_cutoff_posted_date")
    earliest = (older_st.get("earliest_posted_date") if has_older else None) or hist_st.get("earliest_posted_date")
    bounds = [{"minDate": hist_st.get("earliest_posted_date"), "maxDate": hist_st.get("latest_posted_date")}]
    if has_older:
        bounds.append({"minDate": older_st.get("earliest_posted_date"), "maxDate": older_st.get("latest_posted_date")})

    mirror = {
        "archive_loaded_stamp": [
            json.dumps(hist_st.get("loaded_at")) if hist_st.get("loaded_at") else None,
            json.dumps(older_st.get("loaded_at")) if (has_older and older_st.get("loaded_at")) else None,
        ],
        "archive_history_meta": {
            "retention_window": "6 years rolling" if has_older else (hist_st.get("retention_window") or "3 years rolling"),
            "retention_cutoff_posted_date": cutoff,
            "archived_notices": total_arch,
            "archived_latest_versions": total_lat,
            "earliest_posted_date": earliest,
            "latest_posted_date": hist_st.get("latest_posted_date"),
            "loaded_at": hist_st.get("loaded_at"),
            "in_place_changes_tracked_since": hist_st.get("changes_tracked_since"),
            "logged_changes_count": int(hist_st.get("logged_changes_count") or 0),
            "shard_bounds": bounds,
        },
    }
    def emit_rollup(key, merge_fn, *merge_args):
        hist_val = hist_st.get(key) if isinstance(hist_st, dict) else None
        older_val = older_st.get(key) if isinstance(older_st, dict) else None
        if has_older:
            if hist_val and older_val:
                mirror[f"archive_{key}"] = merge_fn([hist_val, older_val], *merge_args)
        elif hist_val:
            mirror[f"archive_{key}"] = merge_fn([hist_val], *merge_args)

    emit_rollup("explorer_overview_rollup", merge_rollup_shapes, DEEP_CAPS)
    emit_rollup("explorer_nt_rollups", merge_rollup_maps)
    emit_rollup("explorer_sa_rollups", merge_rollup_maps)
    if isinstance(latest_50_rows, list):
        mirror["archive_latest_50_rows"] = latest_50_rows
    return mirror


def status_sql(status, table="load_status"):
    return [f"INSERT INTO {table} (key, value) VALUES ({quote(k)}, {quote(json.dumps(v, separators=(',', ':')))}) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value;" for k, v in status.items()]


def years_ago(iso_date, years):
    d = dt.date.fromisoformat(iso_date)
    try:
        return d.replace(year=d.year - years).isoformat()
    except ValueError:
        return d.replace(year=d.year - years, day=28).isoformat()


def within_history_retention(row, file_date, archived_on=None):
    cutoff_3yr = years_ago(file_date, RETENTION_YEARS)
    cutoff_1yr = years_ago(file_date, RECENT_ARCHIVE_YEARS)
    pd = row.get("posted_date")
    if pd and pd >= cutoff_3yr:
        return True
    eff_arch = archived_on or row.get("archive_date")
    if eff_arch and cutoff_1yr <= eff_arch <= file_date:
        return True
    return False


def row_hash(row):
    return hashlib.sha256(json.dumps([row[f] for f in FIELDS]).encode()).hexdigest()


def archived_upsert_sql(row):
    columns = ARCHIVED_FIELDS + ["row_hash"]
    updates = ", ".join(f"{c}=excluded.{c}" for c in columns if c != "notice_id")
    return (f"INSERT INTO archived_opportunities ({', '.join(columns)}) VALUES "
            f"({', '.join(quote(row[c]) for c in columns)}) "
            f"ON CONFLICT(notice_id) DO UPDATE SET {updates};")


PLACEHOLDER_SOLS = frozenset({
    "NONE", "N/A", "NA", "TBD", "TBA", "VARIOUS", "UNKNOWN", "BLANK",
    "(BLANK)", "(NONE)", "(N/A)", "(1)", "0", "0000", "8675309",
})


def is_placeholder_sol(sol):
    """True when solicitation_number is missing, generic, or too short to link versions."""
    if not sol:
        return True
    norm = sol.strip().upper()
    if not norm or norm in PLACEHOLDER_SOLS:
        return True
    alnum = re.sub(r"[^A-Z0-9]", "", norm)
    return len(alnum) < 3


def change_group_key(row):
    """Group key for linking new-version Silent Edits across NoticeIds without cross-entity collisions.

    Non-award notices group by (agency_scope, sol_upper) so Presolicitation -> Solicitation
    amendments link within the same agency/sub-tier without colliding across unrelated agencies.
    Award Notices separate by (award_number, awardee) so distinct awards under an IDIQ/MAS
    (e.g. 47QSMD20R0001) are never diffed against each other.
    """
    sol = row.get("solicitation_number")
    if is_placeholder_sol(sol):
        return None
    sol_norm = sol.strip().upper()
    scope = (row.get("sub_tier") or row.get("department") or "").strip().upper()
    if row.get("notice_type") == "Award Notice":
        award_num = (row.get("award_number") or "").strip().upper()
        awardee = (row.get("awardee") or "").strip().upper()
        if not (award_num or awardee):
            return None
        return ("AWARD", scope, sol_norm, award_num, awardee)
    return ("NOTICE", scope, sol_norm)


def to_iso_utc(value, fallback=None):
    """Normalize a timestamp string (e.g. 'YYYY-MM-DD HH:MM:SS' or ISO) to 'YYYY-MM-DDTHH:MM:SSZ'."""
    if value:
        s = str(value).strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", s):
            return s
        try:
            parsed = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass
    return fallback or utc_now()


def is_award_transition(old_row, new_row):
    """True when a non-award solicitation advances to a newly posted Award Notice."""
    return new_row.get("notice_type") == "Award Notice" and old_row.get("notice_type") != "Award Notice"


CHANGE_COLUMNS = (
    "notice_id", "solicitation_number", "detected_date", "detected_at", "department",
    "sub_tier", "office", "naics_code", "changed_fields", "old_values", "new_values", "description_diff",
)


def build_change_tuple(old_row, new_row, file_date, detected_at, exclude_fields=()):
    """Return a CHANGE_COLUMNS value tuple for genuine field edits, or None if no substantive diff."""
    excl = set(exclude_fields) if exclude_fields else set()
    changed = [f for f in DIFF_FIELDS if f not in excl and old_row.get(f) != new_row.get(f)]
    if "set_aside_code" in changed and "set_aside" in changed:
        changed.remove("set_aside")
    if not changed:
        return None
    old_vals = {f: old_row.get(f) for f in changed if f != "description"}
    new_vals = {f: new_row.get(f) for f in changed if f != "description"}
    desc_diff = None
    if "description" in changed:
        old_desc = old_row.get("description") or ""
        new_desc = new_row.get("description") or ""
        old_vals["description_length"] = len(old_desc)
        new_vals["description_length"] = len(new_desc)
        diff_lines = list(difflib.unified_diff(
            old_desc.splitlines(), new_desc.splitlines(),
            fromfile="previous", tofile=file_date, lineterm="", n=2,
        ))
        desc_diff = "\n".join(diff_lines)
        if len(desc_diff) > MAX_DIFF_CHARS:
            desc_diff = desc_diff[:MAX_DIFF_CHARS] + "\n... [diff truncated]"
    return (
        new_row["notice_id"],
        new_row.get("solicitation_number") or old_row.get("solicitation_number"),
        file_date,
        to_iso_utc(detected_at),
        new_row.get("department") or old_row.get("department"),
        new_row.get("sub_tier") or old_row.get("sub_tier"),
        new_row.get("office") or old_row.get("office"),
        new_row.get("naics_code") or old_row.get("naics_code"),
        json.dumps(changed),
        json.dumps(old_vals),
        json.dumps(new_vals),
        desc_diff,
    )


def build_change_statement(old_row, new_row, file_date, detected_at, exclude_fields=()):
    """SQL INSERT for genuine field edits on a notice (in-place or new version), or None if no substantive diff."""
    vals = build_change_tuple(old_row, new_row, file_date, detected_at, exclude_fields=exclude_fields)
    if vals is None:
        return None
    return (f"INSERT OR IGNORE INTO opportunity_changes ({', '.join(CHANGE_COLUMNS)}) VALUES "
            f"({', '.join(quote(v) for v in vals)});")


# Set before the first data write and cleared with the final status write, so
# the Worker can say "refreshing" (and skip its answer cache) while rows from
# two files are mixed. The Worker ignores a marker over 30 minutes old, so a
# crashed load cannot block searches.
LOADING_KEY = "loading_started_at"
# A load that fails after some of its rows are written leaves rows from two files
# under the old file_date. It resumes from the chunk that failed (every statement
# is an upsert or a delete, so a chunk can run twice) after each of these waits,
# writing the marker again first so the Worker keeps saying "refreshing". If it
# still fails, the marker stays (not cleared) and INCOMPLETE_KEY says which file
# was part-written, how far, and why; get_data_status lists it, and the next
# successful load removes it. A load that fails before writing any row clears
# the marker: nothing is mixed.
RESUME_WAITS = (30, 120, 300)
INCOMPLETE_KEY = "load_incomplete"


def utc_now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def chunks(statements):
    chunk, size = [], 0
    for statement in statements:
        if chunk and size + len(statement) > SQL_CHUNK_BYTES:
            yield chunk
            chunk, size = [], 0
        chunk.append(statement)
        size += len(statement) + 1
    if chunk:
        yield chunk


class D1:
    """Runs SQL through wrangler so local and remote loads share one path."""

    def __init__(self, target):
        self.target = target
        self.database = DATABASE

    def history_db(self):
        if type(self) is not D1:
            return getattr(self, "history", None)
        h = D1(self.target)
        h.database = HISTORY_DATABASE
        return h

    def history_older_db(self):
        if type(self) is not D1:
            return getattr(self, "history_older", None)
        h = D1(self.target)
        h.database = HISTORY_OLDER_DATABASE
        return h

    def run(self, *args, capture=False):
        cmd = ["npx", "--no-install", "wrangler", "d1", "execute", self.database, f"--{self.target}", "--yes", *args]
        for attempt in range(1, D1_MAX_ATTEMPTS + 1):
            try:
                result = subprocess.run(cmd, cwd=WORKER_DIR, check=True, text=True,
                                        stdout=subprocess.PIPE if capture else sys.stderr)
                return result.stdout
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                if attempt >= D1_MAX_ATTEMPTS:
                    raise
                delay = D1_RETRY_BASE_SECONDS * (2 ** (attempt - 1))
                print(
                    f"WARN: D1 command failed on {self.database} (attempt {attempt}/{D1_MAX_ATTEMPTS}, "
                    f"{type(exc).__name__}); retrying in {delay:.1f}s",
                    file=sys.stderr,
                )
                time.sleep(delay)

    def query(self, sql):
        return json.loads(self.run("--json", "--command", sql, capture=True))[0]["results"]

    def execute_file(self, statements):
        with tempfile.NamedTemporaryFile("w", suffix=".sql", encoding="utf-8") as f:
            f.write("\n".join(statements))
            f.flush()
            self.run("--file", f.name)

    def existing_hashes(self):
        hashes, last = {}, 0
        while True:
            page = self.query(f"SELECT rowid, notice_id, row_hash FROM opportunities WHERE rowid > {last} "
                              f"ORDER BY rowid LIMIT {PAGE}")
            hashes.update((r["notice_id"], r["row_hash"]) for r in page)
            if len(page) < PAGE:
                return hashes
            last = page[-1]["rowid"]

    def fetch_rows_by_ids(self, table, ids, columns="*"):
        out = {}
        id_list = sorted(ids)
        for start in range(0, len(id_list), DELETE_BATCH):
            batch_ids = ", ".join(quote(i) for i in id_list[start:start + DELETE_BATCH])
            for r in self.query(f"SELECT {columns} FROM {table} WHERE notice_id IN ({batch_ids})"):
                out[r["notice_id"]] = r
        return out


def sync_history(db, history, active_rows, past_archive_rows, existing_active, file_date):
    """Record silent in-place diffs, archive removed/expired notices, and roll the 3-year cutoff."""
    hist_init = bool(history.query("SELECT name FROM sqlite_master WHERE type='table' AND name='history_status'"))
    if not hist_init:
        history.execute_file([(WORKER_DIR / "history-schema.sql").read_text()])
    hist_status = {
        r["key"]: json.loads(r["value"])
        for r in history.query("SELECT key, value FROM history_status")
    }

    added_ids = [i for i in active_rows if i not in existing_active]
    changed_ids = [i for i, r in active_rows.items() if i in existing_active and existing_active[i] != r["row_hash"]]
    removed_ids = sorted(set(existing_active) - set(active_rows))

    old_active = db.fetch_rows_by_ids("opportunities", changed_ids + removed_ids) if (changed_ids or removed_ids) else {}
    now_iso = utc_now()
    stmts = []
    changes_logged = 0

    # 1. Silent in-place modifications on active notices
    for nid in changed_ids:
        old_row = old_active.get(nid)
        if old_row:
            stmt = build_change_statement(old_row, active_rows[nid], file_date, now_iso)
            if stmt:
                stmts.append(stmt)
                changes_logged += 1

    # 2. Enforce disjointness: any active notice cannot also remain in archived_opportunities.
    #    If a prior history sync crashed mid-run (leaving LOADING_KEY set, file_date already matching,
    #    or actual row count diverging from history_status.archived_notices), sweep all active_rows
    #    to self-heal any partial-run overlap; otherwise sweep added_ids.
    older = db.history_older_db()
    older_deletes = []
    actual_hist_n = history.query("SELECT COUNT(*) AS n FROM archived_opportunities")[0]["n"]
    needs_full_sweep = (
        LOADING_KEY in hist_status
        or hist_status.get("file_date") == file_date
        or ("archived_notices" in hist_status and hist_status.get("archived_notices") != actual_hist_n)
    )
    disjoint_ids = sorted(active_rows) if needs_full_sweep else added_ids
    for start in range(0, len(disjoint_ids), DELETE_BATCH):
        batch_ids = ", ".join(quote(i) for i in disjoint_ids[start:start + DELETE_BATCH])
        del_sql = f"DELETE FROM archived_opportunities WHERE notice_id IN ({batch_ids});"
        stmts.append(del_sql)
        if older is not None:
            older_deletes.append(del_sql)

    # 3. Candidate archived rows: removed from active DB + past-archive rows from today's CSV
    candidates = {}
    for nid in removed_ids:
        old_row = old_active.get(nid)
        if old_row:
            ad = old_row.get("archive_date")
            arch_on = ad if (ad and ad <= file_date) else file_date
            if within_history_retention(old_row, file_date, archived_on=arch_on):
                r = {f: old_row.get(f) for f in FIELDS}
                r["archived_on"] = arch_on
                r["source_file"] = f"ContractOpportunitiesFullCSV.csv:{file_date}"
                r["row_hash"] = row_hash(r)
                candidates[nid] = r

    kept_past = {
        nid: r for nid, r in past_archive_rows.items()
        if nid not in active_rows and nid not in candidates and within_history_retention(r, file_date)
    }
    if kept_past:
        already = history.fetch_rows_by_ids("archived_opportunities", kept_past.keys(), "notice_id, row_hash, is_latest")
        for nid, r in kept_past.items():
            prev = already.get(nid)
            r_copy = dict(r)
            r_copy["is_latest"] = prev["is_latest"] if prev is not None else 1
            ad = r_copy.get("archive_date")
            r_copy["archived_on"] = ad if (ad and ad <= file_date) else (r_copy.get("posted_date") or file_date)
            r_copy["source_file"] = f"ContractOpportunitiesFullCSV.csv:{file_date}"
            r_copy["row_hash"] = row_hash(r_copy)
            if prev is None or prev["row_hash"] != r_copy["row_hash"]:
                candidates[nid] = r_copy

    for r in candidates.values():
        stmts.append(archived_upsert_sql(r))

    # 4. Rolling 6-year conveyor belt:
    #    - Move rows aging past 3 years from HISTORY_DB -> HISTORY_DB_OLDER (zero gap!)
    #    - Prune rows aging past 6 years from HISTORY_DB_OLDER (keeps both shards ~5.5 GB)
    cutoff_3yr = years_ago(file_date, RETENTION_YEARS)
    cutoff_6yr = years_ago(file_date, OLDER_RETENTION_YEARS)
    cutoff_1yr = years_ago(file_date, RECENT_ARCHIVE_YEARS)
    age_off_where = f"(posted_date IS NULL OR posted_date < {quote(cutoff_3yr)}) AND archived_on < {quote(cutoff_1yr)}"
    arch_cols = [*FIELDS, "archived_on", "source_file", "row_hash"]
    aging_ids = [r["notice_id"] for r in history.query(f"SELECT notice_id FROM archived_opportunities WHERE {age_off_where}")]
    aging_rows = list(history.fetch_rows_by_ids("archived_opportunities", aging_ids, ", ".join(arch_cols)).values()) if (aging_ids and older is not None) else []
    stmts.append(f"DELETE FROM opportunity_changes WHERE detected_date < {quote(cutoff_3yr)};")
    age_off_deletes = []
    for start in range(0, len(aging_ids), DELETE_BATCH):
        batch_ids = ", ".join(quote(i) for i in aging_ids[start:start + DELETE_BATCH])
        age_off_deletes.append(f"DELETE FROM archived_opportunities WHERE notice_id IN ({batch_ids});")

    history.execute_file(status_sql({LOADING_KEY: now_iso}, table="history_status"))
    try:
        db.execute_file(status_sql({"archive_loading_started_at": now_iso}, table="load_status"))
    except Exception as exc:
        print(f"WARN: failed to set archive_loading_started_at: {type(exc).__name__}: {exc}", file=sys.stderr)
    older_moved = 0
    older_status = None
    prev_older_status = {}
    try:
        for chunk in chunks(stmts):
            history.execute_file(chunk)

        # Roll aging rows into HISTORY_DB_OLDER BEFORE deleting them from HISTORY_DB
        # so a transient D1 write failure on HISTORY_DB_OLDER never loses notices.
        if older is not None:
            older_init = bool(older.query("SELECT name FROM sqlite_master WHERE type='table' AND name='history_status'"))
            if not older_init:
                older.execute_file([(WORKER_DIR / "history-schema.sql").read_text()])
            else:
                prev_older_status = {
                    r["key"]: json.loads(r["value"])
                    for r in older.query("SELECT key, value FROM history_status")
                }
            roll_stmts = [
                archived_upsert_sql(r) for r in aging_rows
                if r.get("posted_date") and r["posted_date"] >= cutoff_6yr
            ]
            older_moved = len(roll_stmts)
            older_stmts = [
                *older_deletes,
                *roll_stmts,
                f"DELETE FROM archived_opportunities WHERE posted_date IS NULL OR posted_date < {quote(cutoff_6yr)};",
            ]
            for chunk in chunks(older_stmts):
                older.execute_file(chunk)

        # Now that aging rows are durably written to HISTORY_DB_OLDER (or no older shard exists),
        # delete those exact aged-off IDs from HISTORY_DB.
        for chunk in chunks(age_off_deletes):
            history.execute_file(chunk)

        # 5. Refresh cross-DB is_latest across active + both archive shards for solicitations touched today.
        #    IMPORTANT: use `solicitation_number COLLATE NOCASE IN (...)` (never `upper(...)`)
        #    so SQLite seeks `arch_solicitation` in <1ms instead of scanning 5.3 GB!
        #    Also select lightweight columns first and fetch full rows only for changed IDs.
        touched_sols = sorted({
            (r.get("solicitation_number") or "").upper()
            for r in [*(active_rows[i] for i in added_ids), *candidates.values(), *aging_rows]
            if r.get("solicitation_number")
        })
        shards = [history, *([older] if older is not None else [])]
        if touched_sols:
            active_by_sol = {}
            for r in active_rows.values():
                sol = (r.get("solicitation_number") or "").upper()
                if sol in touched_sols:
                    active_by_sol.setdefault(sol, []).append(r)
            lite_cols = ("notice_id, solicitation_number, notice_type, base_type, department, sub_tier, office, "
                         "award_number, awardee, posted_date, posted_at, is_latest")
            flips_by_shard = {id(s): {} for s in shards}
            for start in range(0, len(touched_sols), 200):
                batch_sols = ", ".join(quote(s) for s in touched_sols[start:start + 200])
                by_sol = {}
                for idx, shard in enumerate(shards):
                    for ar in shard.query(
                        f"SELECT {lite_cols} FROM archived_opportunities "
                        f"WHERE solicitation_number COLLATE NOCASE IN ({batch_sols})"
                    ):
                        ar["_shard_idx"] = idx
                        by_sol.setdefault((ar["solicitation_number"] or "").upper(), []).append(ar)
                for sol, ar_list in by_sol.items():
                    combined = {}
                    for r in [*ar_list, *active_by_sol.get(sol, [])]:
                        rc = {f: r.get(f) for f in FIELDS}
                        combined[rc["notice_id"]] = rc
                    mark_latest(combined)
                    for ar in ar_list:
                        new_lat = combined[ar["notice_id"]]["is_latest"]
                        if new_lat != ar["is_latest"]:
                            flips_by_shard[id(shards[ar["_shard_idx"]])][ar["notice_id"]] = new_lat
            for shard in shards:
                flip_targets = flips_by_shard[id(shard)]
                if flip_targets:
                    full_flipped = shard.fetch_rows_by_ids("archived_opportunities", flip_targets.keys(), ", ".join(FIELDS))
                    is_latest_updates = []
                    for nid, new_lat in flip_targets.items():
                        full_row = full_flipped.get(nid)
                        if full_row:
                            full_row["is_latest"] = new_lat
                            new_h = row_hash(full_row)
                            is_latest_updates.append(
                                f"UPDATE archived_opportunities SET is_latest={new_lat}, row_hash={quote(new_h)} "
                                f"WHERE notice_id={quote(nid)};"
                            )
                    for chunk in chunks(is_latest_updates):
                        shard.execute_file(chunk)

        if older is not None:
            older_agg = older.query(
                "SELECT COUNT(*) AS n, COALESCE(SUM(is_latest), 0) AS lat, "
                "MIN(posted_date) AS min_p, MAX(posted_date) AS max_p FROM archived_opportunities"
            )[0]
            older_status = {
                "file_date": file_date,
                "loaded_at": utc_now(),
                "retention_window": "Years 4-6 archive shard",
                "retention_cutoff_posted_date": cutoff_6yr,
                "archived_notices": older_agg["n"],
                "latest_versions": older_agg["lat"],
                "earliest_posted_date": older_agg["min_p"],
                "latest_posted_date": older_agg["max_p"],
            }
            try:
                older_status["explorer_overview_rollup"] = overview_rollup(older, older_agg["lat"])
                older_status.update(build_dropdown_rollups(older))
            except Exception as exc:
                print(f"WARN: older archive rollup build failed; preserving prior rollups: {type(exc).__name__}: {exc}", file=sys.stderr)
                for k in ("explorer_overview_rollup", "explorer_nt_rollups", "explorer_sa_rollups"):
                    if k in prev_older_status and k not in older_status:
                        older_status[k] = prev_older_status[k]
            older.execute_file(status_sql(older_status, table="history_status"))

        # 6. Summary bookkeeping for get_data_status
        agg = history.query(
            "SELECT COUNT(*) AS n, COALESCE(SUM(is_latest), 0) AS lat, "
            "MIN(posted_date) AS min_p, MAX(posted_date) AS max_p, "
            "(SELECT COUNT(*) FROM opportunity_changes) AS chg FROM archived_opportunities"
        )[0]
        new_hist_status = {
            "file_date": file_date,
            "loaded_at": utc_now(),
            "retention_window": f"{RETENTION_YEARS} years rolling",
            "retention_cutoff_posted_date": cutoff_3yr,
            "archived_notices": agg["n"],
            "latest_versions": agg["lat"],
            "earliest_posted_date": agg["min_p"],
            "latest_posted_date": agg["max_p"],
            "changes_tracked_since": hist_status.get("changes_tracked_since") or file_date,
            "logged_changes_count": agg["chg"],
            "last_load": {"archived_upserted": len(candidates), "changes_logged": changes_logged, "rolled_to_older": older_moved},
        }
        if "backfill_sources" in hist_status:
            new_hist_status["backfill_sources"] = hist_status["backfill_sources"]
        # Pre-compute Explorer overview rollup so /api/explorer/overview reads 1 row instead of scanning 860K+ rows.
        try:
            new_hist_status["explorer_overview_rollup"] = overview_rollup(history, agg["lat"])
            new_hist_status.update(build_dropdown_rollups(history))
        except Exception as exc:
            print(f"WARN: history archive rollup build failed; preserving prior rollups: {type(exc).__name__}: {exc}", file=sys.stderr)
            for k in ("explorer_overview_rollup", "explorer_nt_rollups", "explorer_sa_rollups"):
                if k in hist_status and k not in new_hist_status:
                    new_hist_status[k] = hist_status[k]
        history.execute_file(status_sql(new_hist_status, table="history_status"))
        try:
            top50 = history.query(
                "SELECT o.notice_id, o.title, o.solicitation_number, o.notice_type, o.department, o.sub_tier, o.office, "
                "o.posted_date, o.posted_at, o.response_deadline, o.response_deadline_utc, o.archived_on, o.naics_code, o.psc_code, "
                "o.set_aside_code, o.set_aside, o.pop_city, o.pop_state, o.pop_country, "
                "o.office_city, o.office_state, o.award_number, o.award_date, o.award_amount, o.awardee "
                "FROM (SELECT rowid AS _rid FROM archived_opportunities INDEXED BY arch_latest_posted "
                "WHERE is_latest = 1 ORDER BY posted_date DESC, posted_at DESC, notice_id ASC LIMIT 50) top "
                "JOIN archived_opportunities o ON o.rowid = top._rid "
                "ORDER BY o.posted_date DESC, o.posted_at DESC, o.notice_id ASC"
            )
            mirror_payload = build_active_archive_mirror(new_hist_status, older_status, top50)
            db.execute_file(status_sql(mirror_payload, table="load_status"))
        except Exception as exc:
            print(f"WARN: failed to mirror archive status to active DB: {type(exc).__name__}: {exc}", file=sys.stderr)
    finally:
        history.execute_file([f"DELETE FROM history_status WHERE key = {quote(LOADING_KEY)};"])
        try:
            db.execute_file(["DELETE FROM load_status WHERE key = 'archive_loading_started_at';"])
        except Exception:
            pass
    return {"archived_notices": agg["n"], "archived_upserted": len(candidates), "changes_logged": changes_logged, "rolled_to_older": older_moved}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--remote", action="store_const", dest="target", const="remote")
    target.add_argument("--local", action="store_const", dest="target", const="local")
    parser.add_argument("--csv", type=Path, help="load this file instead of downloading")
    parser.add_argument("--file-date", help="YYYY-MM-DD date of --csv (default: today)")
    parser.add_argument("--allow-small", action="store_true", help="skip the minimum row check (fixtures)")
    parser.add_argument("--no-history", action="store_true", help="skip syncing the history D1 database")
    args = parser.parse_args(argv)

    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    if args.csv:
        raw, file_date = args.csv.read_bytes(), args.file_date or today
    else:
        raw, file_date = download()
    source_sha = hashlib.sha256(raw).hexdigest()
    db = D1(args.target)
    initialized = bool(db.query("SELECT name FROM sqlite_master WHERE type='table' AND name='load_status'"))
    existing_status = {r['key']: json.loads(r['value']) for r in db.query('SELECT key,value FROM load_status')} if initialized else {}
    if existing_status.get('source_sha256') == source_sha:
        print(json.dumps({'skipped': 'source unchanged', 'file_date': existing_status.get('file_date'),
                          'added': 0, 'updated': 0, 'removed': 0, 'actual_rows_written': 0}, indent=2))
        return
    # A snapshot is filtered using its source date, so an unchanged file does
    # not become a different write plan merely because another day passed.
    rows, skipped, past_archive_rows = parse_all(raw, file_date)
    if len(rows) < MIN_ROWS and not args.allow_small:
        raise SystemExit(f"Only {len(rows)} active notices in the file; refusing to load.")

    if not initialized:
        db.execute_file([(WORKER_DIR / "schema.sql").read_text()])
    existing = db.existing_hashes()
    if existing and len(rows) < MIN_KEEP_RATIO * len(existing) and not args.allow_small:
        raise SystemExit(f"File has {len(rows)} notices but the database has {len(existing)}; refusing to load.")

    statements, counts = plan(rows, existing)
    if not statements and existing_status.get('file_date') == file_date:
        print(json.dumps({'skipped': 'normalized content unchanged', 'file_date': file_date,
                          **counts, 'actual_rows_written': 0}, indent=2))
        return

    history = None if args.no_history else db.history_db()
    history_summary = None
    if history is not None:
        history_summary = sync_history(db, history, rows, past_archive_rows, existing, file_date)

    status = load_summary(rows, skipped, counts, source_sha, file_date)
    if history_summary is not None:
        status["history"] = history_summary
    db.execute_file(status_sql({LOADING_KEY: utc_now()}))
    write_load(db, list(chunks(statements)), lambda: final_status(db, status, source_sha, rows, file_date),
               file_date=file_date)
    print(json.dumps(status, indent=2))


def load_summary(rows, skipped, counts, source_sha, file_date):
    """What load_status says about a load (also used by the origin server's own load, sync_sam_history_local.py)."""
    types = {}
    for row in rows.values():
        if row["is_latest"]:
            types[row["notice_type"] or "Unknown"] = types.get(row["notice_type"] or "Unknown", 0) + 1
    return {"source_sha256": source_sha, "file_date": file_date, "loaded_at": utc_now(),
            "source_url": SOURCE_URL, "notices": len(rows),
            "latest_versions": sum(r["is_latest"] for r in rows.values()), "skipped_past_archive_date": skipped,
            "by_notice_type": dict(sorted(types.items(), key=lambda kv: -kv[1])), **counts}


def final_status(db, status, source_sha, rows, file_date):
    """The statements that end a load: its status (with the overview rollup), marker and incomplete note gone."""
    final = dict(status)
    try:
        final["active_overview_rollup"] = active_overview_rollup(db, source_sha, rows, file_date)
    except Exception as exc:  # the Worker computes it live when this key is missing or stale
        print(f"WARN: active overview rollup not stored: {type(exc).__name__}: {exc}", file=sys.stderr)
    return status_sql(final) + [f"DELETE FROM load_status WHERE key IN ({quote(LOADING_KEY)}, {quote(INCOMPLETE_KEY)});"]


def write_load(db, data_chunks, final_statements, waits=None, sleep=None, file_date=None):
    """Write the data chunks, then the final status; resume after a failure (see RESUME_WAITS)."""
    waits = RESUME_WAITS if waits is None else waits
    sleep = sleep or time.sleep
    steps = len(data_chunks) + 1
    done = 0
    retries = 0
    while True:
        try:
            while done < len(data_chunks):
                db.execute_file(data_chunks[done])
                done += 1
            db.execute_file(final_statements())
            return
        except Exception as exc:
            if done == 0:
                # Nothing written: no mixed rows, so no reason to hold searches.
                try:
                    db.execute_file([f"DELETE FROM load_status WHERE key = {quote(LOADING_KEY)};"])
                except Exception as cleanup_exc:
                    print(f"WARN: failed to clear {LOADING_KEY} after load error: {type(cleanup_exc).__name__}: {cleanup_exc}", file=sys.stderr)
                raise
            if retries >= len(waits):
                note = {"file_date_part_written": file_date, "failed_at": utc_now(), "steps_written": done,
                        "steps": steps, "error": f"{type(exc).__name__}: {exc}"[:300]}
                try:
                    db.execute_file(status_sql({INCOMPLETE_KEY: note, LOADING_KEY: utc_now()}))
                except Exception as note_exc:
                    print(f"WARN: could not record {INCOMPLETE_KEY}: {type(note_exc).__name__}: {note_exc}", file=sys.stderr)
                print(f"ERROR: load stopped after {done} of {steps} steps; rows from two files are mixed until the "
                      f"next load. {LOADING_KEY} kept, {INCOMPLETE_KEY} written.", file=sys.stderr)
                raise
            wait = waits[retries]
            retries += 1
            print(f"WARN: load failed after {done} of {steps} steps ({type(exc).__name__}: {exc}); "
                  f"resuming in {wait}s (try {retries} of {len(waits)})", file=sys.stderr)
            sleep(wait)
            try:
                db.execute_file(status_sql({LOADING_KEY: utc_now()}))  # keep the Worker saying "refreshing"
            except Exception:  # noqa: BLE001 - the resumed write will fail the same way and be counted
                pass


if __name__ == "__main__":
    main()
