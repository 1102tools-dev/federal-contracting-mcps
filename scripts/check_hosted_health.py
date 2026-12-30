"""Scheduled production check for every hosted MCP service.

For each service in deploy/services.json (USAspending, eCFR, Acquisition.gov, Grants.gov):
/health is ok, initialize answers, and one representative tool call succeeds
upstream. SAM.gov (its own Worker + D1, archive and attachments on the Origin)
is checked by check_sam_native. Prints a Markdown report; exits 1 if any check
fails. Read-only. The five retired servers (GSA Per Diem, BLS OEWS, GSA CALC+,
Regulations.gov, Federal Register) are no longer checked.

Services with an "origin" run on the Origin server (deploy/origin). The Worker
uses it when it runs the Worker's release or the one before it (so a release
does not fall back while the Origin rebuilds), and otherwise falls back per
FALLBACK, which decides how bad that is:
  - "backup" (Grants.gov): the Worker answers from its D1 copy of the same data;
    warns, and fails once it lasts ORIGIN_GRACE_HOURS. When D1 cannot answer
    either (/health 503) it is "unavailable": every tool call is answered
    "temporarily unavailable", so the run fails at once.
  - "pass-through" (eCFR, Acquisition.gov): the Worker asks the government
    source itself; degraded, so it warns, and fails once it lasts ORIGIN_GRACE_HOURS.
  - "container" (USAspending): a paid Cloudflare container serves; warns, and
    fails once it lasts ORIGIN_GRACE_HOURS.
An Origin still on the previous release also warns and fails after the grace
(it rebuilds within ~20 minutes of a tag). Each row says why: the Origin's
release against the Worker's (one of the two did not finish a release), or
the Origin being unreachable or unhealthy. With --origin-state PATH the first
time each service was seen off its Origin is kept between runs (the workflow
keeps it in the Actions cache); without it the grace never ends.

The Grants.gov attachments (/health "attachments", from either backend) are judged the same way, on their own
row: "stale" or "missing" warns, and fails once it has lasted ATTACHMENTS_GRACE_HOURS, past the next scheduled
run. A /health without the field is not checked.

Data freshness:
  - SAM opportunities: loaded within SAM_MAX_AGE_HOURS; 6-year archive loaded
    within SAM_MAX_AGE_HOURS and its newest posted date within
    SAM_ARCHIVE_MAX_AGE_DAYS.
  - SAM attachments: run within ATTACHMENTS_MAX_RUN_AGE_HOURS, and the newest posted
    date among extracted notices within ATTACHMENTS_MAX_POSTED_AGE_DAYS (a job that runs
    but extracts nothing new is stale; run time alone hid that for two days in December
    2026). When the job itself says ok:false, or its API key is close to expiring, the
    Origin's own alarm (deploy/origin/copy-health.py) has already emailed: this check only
    notes it, so one problem is one email.
  - Posted dates count working days only: little is posted on weekends and federal holidays.
  - SAM exclusions: the daily file appears between about 12:15 and 16:15 UTC on
    its own date, so its age is counted from EXCLUSIONS_POSTED_HOUR_UTC on the file
    date, limit EXCLUSIONS_MAX_AGE_HOURS. (Counting from midnight, as the Worker's
    stale flag does, would fail every day from 12:00 UTC until the new file loads.)
  - SAM entities: the monthly file within ENTITIES_MAX_AGE_DAYS.
  - eCFR, Acquisition.gov, Grants.gov (its daily file's date), and https://1102tools.com/data/usage.json (updated by
    the Origin) within their windows.
  - SAM loads (sam-loads): the newest sam-opportunities-load run whose load job
    succeeded is at most SAM_LOAD_MAX_AGE_HOURS old (needs GH_TOKEN with actions:
    read). Loads run every two hours, dispatched by the scheduler Worker; this
    fails when the Worker or its dispatch token dies, or every load fails.
  - USAspending copy (usaspending-copy): one lookup_piid through the hosted
    endpoint must be answered by the Origin's local copy (X-1102tools-Answer:
    copy). The PIID and limit rotate so the hosted answer caches do not hide it.
    An answer from a cache proves nothing, so it asks another question not yet
    asked by this run (up to COPY_TRIES); if every one comes from a cache, the
    check fails rather than pass without having exercised the copy (a retry in
    the same 30-minute slot used to repeat the question and pass on the cache).

A failing check is retried after RETRY_WAITS seconds before it counts, so a
brief upstream blip does not fail the run.

With --status PATH it also writes {"failing": [...], "headline": "..."}: the
headline says in one line what broke and whether it is our service or the
government API behind it. The workflow uses it as the alert's job name, which
is what the GitHub failure email shows.
"""
import argparse, concurrent.futures, importlib.util, json, os, re, subprocess, sys, time, urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RETRY_WAITS = (0, 60, 180)
_spec = importlib.util.spec_from_file_location("verify_hosted_release", ROOT / "scripts/verify_hosted_release.py")
_verify = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_verify)
# Rotated by 30-minute slot, with lookup_piid's limit (1-5), so the same question comes back only
# every 250 slots (~5 days), longer than the edge and Origin answer caches (24 hours). Each is a
# contract or IDV in the copy (checked 2026-12-19).
COPY_PIIDS = [
    'SAQMMA11F0233', 'DOCDG133E09CN0094', '36C10B18N0003', '36C10B21N10070021', '47QFCA21F0001', '36C10B21N10150056', '75FCMC18F0045', '47QFRA24F0005',
    '47QFCA19F0006', '91003119F0003', '47QFCA24F0020', 'W52P1J20C0005', '47QFCA24F0002', '36C10B22N10070023', '36C10B19N10070015', '19AQMM21F2945',
    '75FCMC21F0002', '75FCMC23F0010', '36C10B18F0278', '36C10B21N10150057', '47QFRA20F0016', '47QFCA20F0015', '47QFRA24F0006', '70B04C24F00001129',
    '47QFRA19F0011', '47QFMA19F0013', '47QFNA21F0001', '47QFMA24F0014', '15A00020FAQA00189', '70B04C20F00001359', '47QFCA20F0044', '140D0423F0882',
    'DTFAWA16C00021', '75FCMC25FJ022', '47QFMA21F0003', '75FCMC23F0002', '47QFCA23F0058', '47QFCA20F0032', '36C10B21N10050019', 'GSQ0017AJ0079',
    'EDFSA15O0090', '36C10B24F0237', '36C10B19N0008', '47QFMA24F0013', 'HHSM500201700002C', '36C10D21N0007', '47QFCA21F0073', '47QFCA22F0018',
    'HHSN31600002', 'SECHQ116C0032',
]
UPSTREAM = {"usaspending": "USAspending.gov", "usaspending-copy": "USAspending.gov", "ecfr": "eCFR.gov",
            "acquisition-gov": "Acquisition.gov", "grants-gov": "Grants.gov", "sam-gov": "SAM.gov"}
SAM_NATIVE_BASE = "https://sam.1102tools.com"
USAGE_DATA_URL = "https://1102tools.com/data/usage.json"
# SAM posts the daily opportunities file ~04:30 UTC and it loads by ~06:20, so a loaded_at older
# than 36 hours means no file loaded on a whole day.
SAM_MAX_AGE_HOURS = 36
SAM_ARCHIVE_MAX_AGE_DAYS = 3  # working days since the newest archived posted date
ATTACHMENTS_MAX_RUN_AGE_HOURS = 12  # the job runs every 4 hours
ATTACHMENTS_MAX_POSTED_AGE_DAYS = 2  # working days; the job itself reports ok:false past 1 day
EXCLUSIONS_POSTED_HOUR_UTC = 17
EXCLUSIONS_MAX_AGE_HOURS = 36
ENTITIES_MAX_AGE_DAYS = 40
SAM_LOAD_MAX_AGE_HOURS = 5  # loads every 2 hours
SAM_LOAD_WORKFLOW = "sam-opportunities-load.yml"
ACQUISITION_MAX_AGE_HOURS = 48
GRANTS_GOV_MAX_FILE_AGE_DAYS = 3  # posted daily
GRANTS_GOV_BACKUP_MAX_LAG_DAYS = 1  # the D1 copy behind the Origin's
ECFR_MAX_AGE_DAYS = 10
USAGE_MAX_AGE_HOURS = 36
# What users get when a service's Worker does not use its Origin (its D1 copy, or the
# Workers' own pass-through); every other Origin service falls back to a container.
FALLBACK = {"acquisition-gov": "pass-through", "ecfr": "pass-through", "grants-gov": "backup"}
FALLBACK_TEXT = {"unavailable": "users get \"temporarily unavailable\"",
                 "backup": "the Worker answers from its D1 copy",
                 "pass-through": "the Worker asks the government API itself",
                 "container": "a paid container serves"}
ORIGIN_GRACE_HOURS = 1
ATTACHMENTS_GRACE_HOURS = 20  # the Grants.gov attachments job runs at 11:00 and 17:00 UTC, for up to 2 hours
GRANTS_GOV_ATTACHMENTS = "grants-gov attachments"  # its key among the origin problems


class UpstreamKeyRejected(RuntimeError):
    """The upstream API returned HTTP 403 for the publisher key."""


class UpstreamRateLimited(RuntimeError):
    """The upstream API returned HTTP 429 for the publisher key."""


class UpstreamDown(RuntimeError):
    """Our service answered, but the government API behind it errored or timed out."""


class ServiceDown(RuntimeError):
    """Our hosted service itself did not answer /health or initialize."""


class DataStale(RuntimeError):
    """Hosted data (SAM opportunities and archive, eCFR, Acquisition.gov, Grants.gov, usage.json) is older than its freshness window."""


class OriginDown(RuntimeError):
    """A service is off its Origin in a way users notice, or for longer than ORIGIN_GRACE_HOURS."""


class CopyNotAnswering(RuntimeError):
    """The USAspending Origin copy did not answer a question it should (the live API did, or nothing did)."""


class LoadsStopped(RuntimeError):
    """No SAM opportunities load has succeeded recently: the scheduler Worker, its token, or every load failed."""


def _now_utc(now=None):
    return datetime.now(timezone.utc) if now is None else (
        now if isinstance(now, datetime) else datetime.fromtimestamp(now, timezone.utc)
    )


def _check_age_hours(label, timestamp, max_hours, now=None):
    if not isinstance(timestamp, str) or not timestamp.strip():
        raise DataStale(f"{label} missing freshness timestamp")
    try:
        parsed = datetime.fromisoformat(timestamp.strip().replace("Z", "+00:00"))
    except ValueError as e:
        raise DataStale(f"{label} unparseable timestamp {timestamp!r}") from e
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    age_hours = (_now_utc(now) - parsed.astimezone(timezone.utc)).total_seconds() / 3600
    if age_hours > max_hours:
        raise DataStale(f"{label} last updated {age_hours:.1f}h ago ({timestamp}, limit {max_hours}h)")
    return f"fresh ({age_hours:.1f}h old)"


# The same function as in deploy/origin/sam-attachments/sync.py, which is installed as a single file and
# needs its extraction libraries to import; tests/test_release_guards.py checks that the two agree.
def federal_holidays(year: int) -> set[date]:
    """The year's federal holidays, plus the weekday observed when one falls on a weekend."""
    def nth(month: int, weekday: int, n: int) -> date:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last_may = date(year, 5, 31)
    days = {nth(1, 0, 3), nth(2, 0, 3), last_may - timedelta(days=last_may.weekday()),
            nth(9, 0, 1), nth(10, 0, 2), nth(11, 3, 4)}
    # New Year's Day of the next year too: on a Saturday it is observed on December 31 of this one.
    for d in (date(year, 1, 1), date(year, 6, 19), date(year, 7, 4), date(year, 11, 11), date(year, 12, 25),
              date(year + 1, 1, 1)):
        days |= {d, d + timedelta(days={5: -1, 6: 1}.get(d.weekday(), 0))}
    return {d for d in days if d.year == year}


def _check_date_age_days(label, date_str, max_days, now=None, *, working_days=False):
    if not isinstance(date_str, str) or not date_str.strip():
        raise DataStale(f"{label} missing freshness date")
    try:
        parsed = date.fromisoformat(date_str.strip()[:10])
    except ValueError as e:
        raise DataStale(f"{label} unparseable date {date_str!r}") from e
    today = _now_utc(now).date()
    age_days = (today - parsed).days
    if working_days:
        later = (parsed + timedelta(days=n) for n in range(1, age_days + 1))
        age_days = sum(d.weekday() < 5 and d not in federal_holidays(d.year) for d in later)
    if age_days > max_days:
        raise DataStale(f"{label} up to date as of {parsed.isoformat()} ({age_days}d old, limit {max_days}d)")
    return f"as of {parsed.isoformat()}"


def _check_backup(label, backup, serving_date, max_lag_days):
    """The Worker's D1 copy (/health "backup") is loaded and holds a file close to the one being served."""
    backup = backup if isinstance(backup, dict) else {}
    if backup.get("status") != "ok":
        raise DataStale(f"{label} cannot take over: {backup.get('status') or 'not reported by /health'}")
    try:
        lag = (date.fromisoformat(serving_date[:10]) - date.fromisoformat(backup["file_date"])).days
    except (KeyError, TypeError, ValueError) as e:
        raise DataStale(f"{label} has no readable file date") from e
    if lag > max_lag_days:
        raise DataStale(f"{label} holds the {backup['file_date']} file, {lag} days behind (limit {max_lag_days}d)")
    return f"D1 backup {backup['file_date']}"


def _check_posted_age_hours(label, date_str, posted_hour, max_hours, now=None):
    """Age of a daily file counted from the hour (UTC) it is normally posted on its file date."""
    if not isinstance(date_str, str) or not date_str.strip():
        raise DataStale(f"{label} missing file date")
    try:
        day = date.fromisoformat(date_str.strip()[:10])
    except ValueError as e:
        raise DataStale(f"{label} unparseable file date {date_str!r}") from e
    posted = datetime(day.year, day.month, day.day, posted_hour, tzinfo=timezone.utc)
    age_hours = (_now_utc(now) - posted).total_seconds() / 3600
    if age_hours > max_hours:
        raise DataStale(f"{label} file {day.isoformat()} is {age_hours:.1f}h past its usual "
                        f"{posted_hour:02d}:00 UTC posting (limit {max_hours}h): no newer file has loaded")
    return f"file {day.isoformat()}"


def copy_question(now=None, k=0):
    """(piid, limit) for this 30-minute slot; k > 0 steps to other questions (a stride coprime with the
    250 combinations, so k = 0..249 visits each once)."""
    slot = int((time.time() if now is None else now) // 1800) + k * COPY_STRIDE
    return COPY_PIIDS[slot % len(COPY_PIIDS)], (slot // len(COPY_PIIDS)) % 5 + 1


COPY_TRIES = 4
COPY_STRIDE = 97
_COPY_ASKED = set()  # questions this run already asked: asked again, they come from the answer cache


def tool_error(name, result, *, keyed=True):
    """Classify a tool error result; the server has already redacted its text."""
    text = " ".join(c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict))[:300]
    if "HTTP 403" in text:
        if keyed:
            return UpstreamKeyRejected(f"{name}: upstream rejected the publisher key (HTTP 403). {text}")
        return UpstreamDown(f"{name} returned an error. {text}")
    if "HTTP 429" in text or "API is limiting requests" in text:
        return UpstreamRateLimited(f"{name}: upstream rate limit reached (HTTP 429). {text}")
    if re.search(r"HTTP 5\d\d|timed out|[Nn]etwork error|API isn't responding right now", text):
        return UpstreamDown(f"{name} returned an error. {text}")
    return RuntimeError(f"{name} returned an error. {text}".strip())


def check(slug, service):
    base = service["endpoint"].removesuffix("/mcp")
    try:
        health = _verify.request(base + "/health")
    except Exception as e:  # noqa: BLE001 - any failure here is our service
        raise ServiceDown(f"/health did not answer. {e}") from e
    if health.get("status") != "ok":
        raise ServiceDown(f"/health status {health.get('status')!r}")
    ident = [0]

    def rpc(method, params):
        ident[0] += 1
        data = _verify.request(base + "/mcp", {"jsonrpc": "2.0", "id": ident[0], "method": method, "params": params})
        if data.get("error"):
            raise (ServiceDown if method == "initialize" else RuntimeError)(f"{method} returned an error")
        if data.get("result", {}).get("isError"):
            raise tool_error(params.get("name", method), data["result"], keyed=False)
        return data["result"]

    init = rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                              "clientInfo": {"name": "1102tools-health-check", "version": "1"}})
    name, arguments = _verify.CASES[slug]
    result = rpc("tools/call", {"name": name, "arguments": arguments})
    data = result.get("structuredContent")
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"{name} returned an error result")
    detail = f"{init['serverInfo']['version']} at {health.get('release_sha', '?')[:7]}"
    if slug == "ecfr":
        detail += "; " + _check_date_age_days("eCFR", (data or {}).get("up_to_date_as_of"), ECFR_MAX_AGE_DAYS)
    if slug == "acquisition-gov":
        detail += "; " + _check_age_hours("Acquisition.gov", (data or {}).get("retrieved_at"), ACQUISITION_MAX_AGE_HOURS)
    if slug == "grants-gov":
        detail += "; " + _check_date_age_days("Grants.gov", (data or {}).get("file_date"), GRANTS_GOV_MAX_FILE_AGE_DAYS)
        detail += "; " + _check_backup("Grants.gov D1 backup", health.get("backup"), data["file_date"], GRANTS_GOV_BACKUP_MAX_LAG_DAYS)
    return detail


def headline(slug, error):
    """One line for the alert: what broke, and whose side it is on."""
    upstream = UPSTREAM.get(slug, slug)
    text = " ".join(str(error).split())
    status = re.search(r"HTTP (\d{3})", text)
    call = text.split(" ", 1)[0]
    if isinstance(error, UpstreamDown):
        what = f"HTTP {status.group(1)}" if status else "no answer"
        return f"{upstream} is down on its end ({call} gets {what}); our {slug} server is fine"
    if isinstance(error, UpstreamKeyRejected):
        return f"{upstream} rejected our publisher key (HTTP 403); check the {slug} Worker secret"
    if isinstance(error, UpstreamRateLimited):
        return f"{upstream} rate limit reached on our publisher key (HTTP 429)"
    if isinstance(error, ServiceDown):
        return f"Our {slug} hosted server is down: {text[:100]}"
    if isinstance(error, DataStale):
        return f"Our {slug} data is stale: {text[:100]}"
    if isinstance(error, OriginDown):
        return f"Our {slug} hosted server is off its Origin: {text[:140]}"
    if isinstance(error, CopyNotAnswering):
        return f"Our USAspending Origin copy is not answering: {text[:140]}"
    if isinstance(error, LoadsStopped):
        return f"SAM.gov opportunity loads stopped: {text[:160]}"
    return f"{slug} check failed: {text[:100]}"


def curl_with_headers(url, payload=None):
    """(HTTP status, {lower-case header: value}, JSON body or {}) for a GET, or a POST of payload."""
    cmd = ["curl", "-sS", "--max-time", "65", "-H", "X-1102tools-Monitor: 1", "-D", "-", "-w", "\n%{http_code}"]
    if payload is not None:
        cmd += ["-H", "Content-Type: application/json", "-H", "Accept: application/json, text/event-stream",
                "--data-binary", json.dumps(payload)]
    result = subprocess.run(cmd + [url], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("Endpoint unavailable: " + result.stderr[:200])
    head, _, rest = result.stdout.replace("\r\n", "\n").partition("\n\n")
    while head.startswith("HTTP/") and rest.startswith("HTTP/"):  # interim (1xx) answers
        head, _, rest = rest.partition("\n\n")
    body_text, _, code = rest.rpartition("\n")
    headers = {}
    for line in head.splitlines()[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    try:
        body = json.loads(body_text)
    except ValueError:
        body = {}
    return int(code or 0), headers, body if isinstance(body, dict) else {}


def worker_health(url):
    """GET a Worker's /health: (HTTP status, X-1102tools-Backend, JSON body or {})."""
    status, headers, body = curl_with_headers(url)
    return status, headers.get("x-1102tools-backend"), body


def _short(sha):
    return str(sha)[:7] if sha else "?"


def origin_problem(slug, status, backend, body):
    """None when the Worker uses its Origin on its own release, else what users get and why."""
    policy = FALLBACK.get(slug, "container")
    worker = body.get("worker_release_sha")
    if backend == "origin":
        if body.get("origin_release") != "previous":
            return None
        return {"kind": "previous", "users": "the Origin serves the previous release",
                "why": f"Origin still on the previous release {_short(body.get('release_sha'))} "
                       f"(Worker release {_short(worker)})"}
    if policy == "backup" and status != 200:
        policy = "unavailable"  # D1 cannot answer either
    origin = body.get("origin") if isinstance(body.get("origin"), dict) else {}
    reason = origin.get("reason")
    worker = worker or body.get("release_sha")
    if reason == "release_mismatch":
        why = (f"Origin release {_short(origin.get('release_sha'))} vs Worker release {_short(worker)}: "
               "the Origin or the Worker did not finish the last release")
    elif reason:
        why = f"Origin {reason.removeprefix('origin_').replace('_', ' ')}"
    else:
        why = f"answered by {backend or 'an unknown backend'} (HTTP {status}); the Worker gave no reason"
    return {"kind": policy, "users": FALLBACK_TEXT[policy], "why": why}


def attachments_problem(body):
    """None when /health says the Grants.gov attachments are fine or says nothing of them, else what is wrong."""
    told = body.get("attachments")
    status = told.get("status") if isinstance(told, dict) else None
    if status not in ("stale", "missing"):
        return None
    return {"kind": "attachments", "users": "opportunities still answer, their attachments may be old or missing",
            "why": f"attachments {status}: last read {told.get('last_read_at') or 'never'}, "
                   f"from the {told.get('based_on_file_date') or 'unknown'} file"}


def check_origins(slugs, services):
    """{slug: problem} for each Origin service whose public endpoint does not use its Origin on its own release."""
    if not slugs:
        return {}

    beside = {}

    def _check_one(slug):
        try:
            answer = worker_health(services[slug]["endpoint"].removesuffix("/mcp") + "/health")
            if slug == "grants-gov":
                beside[GRANTS_GOV_ATTACHMENTS] = attachments_problem(answer[2])
            return origin_problem(slug, *answer)
        except Exception as e:  # noqa: BLE001 - report every origin
            return {"kind": "unreachable", "users": "the Worker did not answer",
                    "why": f"/health unreachable ({type(e).__name__})"}

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(slugs)) as pool:
        results = dict(zip(slugs, pool.map(_check_one, slugs))) | beside
    return {slug: problem for slug, problem in results.items() if problem is not None}


def judge_origins(problems, state, now=None):
    """Split problems into failures and warnings, updating state ({slug: {kind, since}}) in place.

    "unavailable" (and an unreachable Worker, which the service check also reports) fails at
    once; anything else fails only after ORIGIN_GRACE_HOURS of the same kind in a row."""
    now = _now_utc(now)
    failures, warnings = {}, {}
    for slug in list(state):
        if slug == GRANTS_GOV_ATTACHMENTS and problems.get("grants-gov", {}).get("kind") == "unreachable":
            continue  # not told this time: neither over nor newly begun
        if slug not in problems:
            del state[slug]
    for slug, problem in problems.items():
        seen = state.get(slug)
        if not seen or seen.get("kind") != problem["kind"]:
            seen = state[slug] = {"kind": problem["kind"], "since": now.isoformat()}
        try:
            hours = (now - datetime.fromisoformat(seen["since"])).total_seconds() / 3600
        except (TypeError, ValueError):
            seen["since"], hours = now.isoformat(), 0.0
        text = f"{problem['why']}; {problem['users']}"
        if hours >= 0.05:
            text += f" for {hours:.1f}h"
        grace = ATTACHMENTS_GRACE_HOURS if slug == GRANTS_GOV_ATTACHMENTS else ORIGIN_GRACE_HOURS
        if problem["kind"] in ("unavailable", "unreachable") or hours >= grace:
            failures[slug] = text
        else:
            warnings[slug] = text
    return failures, warnings


def check_sam_native(base=SAM_NATIVE_BASE, now=None):
    """Verify native SAM Worker + SAM Explorer 6-year archive status, freshness, and keep D1 archive replicas warm."""
    try:
        health = _verify.request(base + "/health")
    except Exception as e:  # noqa: BLE001
        raise ServiceDown(f"/health did not answer. {e}") from e
    if health.get("status") != "ok":
        raise ServiceDown(f"/health status {health.get('status')!r}")
    init_res = _verify.request(base + "/mcp", {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                   "clientInfo": {"name": "1102tools-health-check", "version": "1"}},
    })
    if init_res.get("error"):
        raise ServiceDown("initialize returned an error")
    ver = init_res["result"]["serverInfo"]["version"]
    ov = _verify.request(base + "/api/explorer/overview?scope=both&preset=all")
    status = ov.get("status") or {}
    freshness = _check_age_hours("SAM opportunities", status.get("loaded_at"), SAM_MAX_AGE_HOURS, now=now)
    hist = status.get("history") or {}
    arch_freshness = _check_age_hours("SAM 6-year archive", hist.get("loaded_at"), SAM_MAX_AGE_HOURS, now=now)
    arch_data = _check_date_age_days("SAM 6-year archive newest posted notice", hist.get("latest_posted_date"),
                                     SAM_ARCHIVE_MAX_AGE_DAYS, now=now, working_days=True)
    arch_latest = int(hist.get("archived_latest_versions") or 0)
    tot_arch = int((ov.get("totals") or {}).get("archived") or 0)
    if arch_latest < 1_000_000 or tot_arch < 1_000_000:
        raise RuntimeError(f"Explorer overview missing 6-year archive stats (status={arch_latest}, totals={tot_arch})")
    att = _verify.request(base + "/api/explorer/attachments-status")
    if not isinstance(att, dict):
        raise DataStale("SAM attachments status: bad payload")
    _check_age_hours("SAM attachments run", att.get("last_run_at"), ATTACHMENTS_MAX_RUN_AGE_HOURS, now=now)
    noted = ""
    if not att.get("ok"):
        noted = f" (job reports: {att.get('last_error')}; the Origin's own alarm emails it)"
    elif not att.get("newest_posted_date"):
        raise DataStale("SAM attachments newest extracted notice missing freshness date (status from the old "
                        "crontab sync.py?)")
    if noted:
        att_freshness = f"as of {att.get('newest_posted_date')}{noted}"
    else:
        att_freshness = _check_date_age_days("SAM attachments newest extracted notice", att.get("newest_posted_date"),
                                             ATTACHMENTS_MAX_POSTED_AGE_DAYS, now=now, working_days=True)
    key_days = att.get("key_days_left")
    if key_days is not None and int(key_days) < 14:
        att_freshness += f"; API key expires in {key_days} days ({att.get('key_expires')})"
    # Keep both archive D1 read replicas warm every 30 minutes (marked with X-1102tools-Monitor: 1)
    slot = int(time.time() // 1800)
    _verify.request(f"{base}/api/explorer/search?scope=archived&posted_from=2025-01-01&naics_codes=54151{slot % 3 + 1}&limit=1")
    _verify.request(f"{base}/api/explorer/search?scope=archived&posted_to=2022-12-31&naics_codes=54151{slot % 3 + 1}&limit=1")
    public = sam_public_freshness(base, now=now)
    return (f"{ver} at {str(health.get('release_sha', '?'))[:7]}; Explorer live + {tot_arch:,} archived warm "
            f"({arch_freshness}, newest {arch_data}); attachments newest extracted {att_freshness}; "
            f"opportunities {freshness}; {public}")


def sam_public_freshness(base=SAM_NATIVE_BASE, now=None):
    """Exclusions and entities file dates from the hosted get_data_status tool."""
    data = _verify.request(base + "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                           "params": {"name": "get_data_status", "arguments": {}}})
    result = data.get("result") or {}
    if data.get("error") or result.get("isError"):
        raise RuntimeError("get_data_status returned an error")
    status = result.get("structuredContent")
    if status is None:
        try:
            status = json.loads(result["content"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError):
            status = {}
    exclusions = _check_posted_age_hours("SAM exclusions", (status.get("exclusions") or {}).get("file_date"),
                                         EXCLUSIONS_POSTED_HOUR_UTC, EXCLUSIONS_MAX_AGE_HOURS, now=now)
    entities = _check_date_age_days("SAM entities", (status.get("entities") or {}).get("file_date"),
                                    ENTITIES_MAX_AGE_DAYS, now=now)
    return f"exclusions {exclusions}; entities {entities}"


def check_usaspending_copy(services=None, now=None, request=None, asked=None):
    """One lookup_piid through the hosted USAspending endpoint must be answered by the Origin copy.
    A cached answer is never a pass: another question is asked, and all of them cached is a failure."""
    services = services or json.loads((ROOT / "deploy/services.json").read_text())
    if request is None:
        # The copy switched off on purpose (/health copy.mode "off": every tool answers from live) is not an outage.
        try:
            mode = (_verify.request(services["usaspending"]["endpoint"].removesuffix("/mcp") + "/health")
                    .get("copy") or {}).get("mode")
        except Exception:  # noqa: BLE001 - /health itself is the usaspending check's job
            mode = None
        if mode == "off":
            return "copy switched off on purpose (answers from live); not checked"
    request = request or curl_with_headers
    asked = _COPY_ASKED if asked is None else asked
    cached = []
    k = 0
    while len(cached) < COPY_TRIES and k < 250:
        question = copy_question(now, k)
        k += 1
        if question in asked:
            continue
        asked.add(question)
        detail = _copy_question_answer(services, request, *question)
        if detail is not None:
            return detail + (f" (after {len(cached)} cached: {', '.join(cached)})" if cached else "")
        cached.append(f"{question[0]}/{question[1]}")
    raise CopyNotAnswering(f"every lookup_piid asked ({', '.join(cached)}) came from an answer cache; "
                           "the copy was not exercised this run")


def _copy_question_answer(services, request, piid, limit):
    """The check's detail when the Origin copy answered; None when the answer came from a cache."""
    url = services["usaspending"]["endpoint"]
    status, headers, body = request(url, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                          "params": {"name": "lookup_piid", "arguments": {"piid": piid, "limit": limit}}})
    if status != 200 or body.get("error"):
        raise ServiceDown(f"lookup_piid {piid} got HTTP {status}{' with a JSON-RPC error' if body.get('error') else ''}")
    result = body.get("result") or {}
    if result.get("isError"):
        raise tool_error("lookup_piid", result, keyed=False)
    data = result.get("structuredContent")
    if data is None:
        try:
            data = json.loads(result["content"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError):
            data = {}
    if not (data or {}).get("results"):
        raise CopyNotAnswering(f"lookup_piid {piid} found nothing (match {(data or {}).get('match')!r}); "
                               "the PIID is in the copy")
    backend, answer = headers.get("x-1102tools-backend"), headers.get("x-1102tools-answer")
    if "hit" in (headers.get("x-1102tools-cache"), headers.get("x-1102tools-origin-cache")) or backend == "edge-cache":
        return None
    if backend != "origin":
        return f"lookup_piid {piid}: answered by {backend or 'an unknown backend'}, not the Origin; copy not checked"
    if answer != "copy":
        raise CopyNotAnswering(f"lookup_piid {piid} was answered by {answer or 'an unknown path'} "
                               "(X-1102tools-Answer), not the Origin copy")
    return f"lookup_piid {piid} (limit {limit}) answered by the Origin copy in {headers.get('x-1102tools-copy-ms', '?')} ms"


def _github(path, token):
    req = urllib.request.Request(f"https://api.github.com/{path}", headers={
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "1102tools-health-check"})
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.load(response)


def check_sam_loads(repo=None, token=None, now=None, github=None):
    """The newest SAM opportunities load whose load job succeeded is recent (dead-man for the scheduler)."""
    repo = repo or os.environ.get("GITHUB_REPOSITORY")
    token = token or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not (repo and token):
        return "not checked (needs GITHUB_REPOSITORY and GH_TOKEN with actions: read)"
    github = github or _github
    runs = github(f"repos/{repo}/actions/workflows/{SAM_LOAD_WORKFLOW}/runs?status=completed&per_page=15",
                  token).get("workflow_runs") or []
    for run in runs:  # newest first
        jobs = github(f"repos/{repo}/actions/runs/{run['id']}/jobs", token).get("jobs") or []
        # The load job uses continue-on-error, so the run says success even when the load failed.
        load = next((j for j in jobs if j.get("name") == "load"), None)
        if load and load.get("conclusion") == "success" and load.get("completed_at"):
            try:
                return _check_age_hours("newest successful SAM opportunities load", load["completed_at"],
                                        SAM_LOAD_MAX_AGE_HOURS, now=now)
            except DataStale as e:
                raise LoadsStopped(f"{e}; check the 1102tools-scheduler Worker and its GITHUB_DISPATCH_TOKEN") from e
    newest = runs[0].get("created_at") if runs else "never"
    raise LoadsStopped(f"no successful load in the last {len(runs)} {SAM_LOAD_WORKFLOW} runs (newest run {newest})")


def check_usage_freshness(url=USAGE_DATA_URL, now=None):
    """Verify https://1102tools.com/data/usage.json is reachable and refreshed by origin-host."""
    try:
        data = _verify.request(url)
    except Exception as e:  # noqa: BLE001
        raise ServiceDown(f"usage.json did not answer. {e}") from e
    if not isinstance(data, dict):
        raise ServiceDown("usage.json did not return a JSON object")
    freshness = _check_age_hours("usage.json", data.get("updated"), USAGE_MAX_AGE_HOURS, now=now)
    return f"updated {data.get('updated')}; {freshness}"


def _run_with_retries(label, fn):
    """Run one check with RETRY_WAITS backoff, returning (label, detail, error)."""
    # Upstream APIs blip (a timeout, a reset connection) and recover within
    # minutes, so a service fails only if it is still failing after retries.
    error = None
    for wait in RETRY_WAITS:
        time.sleep(wait)
        try:
            return label, fn(), None
        except Exception as e:  # noqa: BLE001 - report every service
            error = e
    return label, None, error


def main():
    p = argparse.ArgumentParser(); p.add_argument("slugs", nargs="*")
    p.add_argument("--status", type=Path, help="write the failing slugs and a one-line headline as JSON")
    p.add_argument("--origin-state", type=Path,
                   help="JSON kept between runs: since when each service has been off its Origin")
    args = p.parse_args()
    services = json.loads((ROOT / "deploy/services.json").read_text())
    rows, failed, headlines = [], [], []
    extra = ("sam-gov", "usaspending-copy", "sam-loads", "usage-data")
    include = {label: not args.slugs or label in args.slugs for label in extra}
    slugs = [s for s in (args.slugs or list(services)) if s not in extra]
    tasks = []
    if include["sam-gov"]:
        tasks.append(("sam-gov", check_sam_native))
    for slug in slugs:
        tasks.append((slug, lambda s=slug: check(s, services[s])))
    if include["usaspending-copy"] and "usaspending" in services:
        tasks.append(("usaspending-copy", lambda: check_usaspending_copy(services)))
    if include["sam-loads"]:
        tasks.append(("sam-loads", check_sam_loads))
    if include["usage-data"]:
        tasks.append(("usage-data", check_usage_freshness))
    if tasks:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            futures = [pool.submit(_run_with_retries, label, fn) for label, fn in tasks]
            results = [f.result() for f in futures]
    else:
        results = []
    for label, detail, error in results:
        if error is None:
            rows.append(f"| {label} | ok | {detail} |")
        else:
            failed.append(label)
            headlines.append(headline(label, error))
            rows.append(f"| {label} | **FAILED** | {type(error).__name__}: {str(error)[:160]} |")
    origins = [slug for slug in slugs if services[slug].get("origin")]
    warning = False
    if origins:
        for wait in RETRY_WAITS:
            time.sleep(wait)
            problems = check_origins(origins, services)
            if not problems:
                break
        state = {}
        if args.origin_state and args.origin_state.exists():
            try:
                loaded = json.loads(args.origin_state.read_text())
                state = {k: v for k, v in loaded.items() if k in (*origins, GRANTS_GOV_ATTACHMENTS) and isinstance(v, dict)}
            except ValueError:
                state = {}
        failures, warnings = judge_origins(problems, state)
        if args.origin_state:
            args.origin_state.write_text(json.dumps(state, indent=1, sort_keys=True))
        warning = bool(problems)
        for slug, text in failures.items():
            if slug == GRANTS_GOV_ATTACHMENTS:
                failed.append("grants-gov-attachments")
                headlines.append(headline("grants-gov", DataStale(text)))
                rows.append(f"| {slug} | **FAILED** | {text[:400]} |")
                continue
            failed.append(f"{slug}-origin")
            headlines.append(headline(slug, OriginDown(text)))
            rows.append(f"| {slug} Origin | **FAILED** | {text[:400]} |")
        for slug, text in warnings.items():
            rows.append(f"| {slug}{'' if slug == GRANTS_GOV_ATTACHMENTS else ' Origin'} | warning | {text[:400]} |")
        if not problems:
            rows.append(f"| Origin | ok | {len(origins)} services answered by the Origin on their release |")
    if args.status:
        args.status.write_text(json.dumps({"failing": failed, "headline": "; ".join(headlines)}))
    if headlines:
        print("**" + "; ".join(headlines) + ".**\n")
    print("| Service | Result | Detail |\n|---|---|---|\n" + "\n".join(rows))
    if failed:
        print(f"\nFailing: {', '.join(failed)}. Check the service's /health, its Worker secret, and "
              "upstream API status; see docs/unified-release.md for rollback.")
    if warning:
        print("\nOrigin server: on origin-host check `systemctl status cloudflared-mcp mcp-origin-update` and "
              "`docker compose -f /opt/mcp-origin/compose.yaml ps`. After a release the Origin rebuilds "
              "within about 20 minutes and serves the previous release meanwhile. \"Origin release X vs "
              "Worker release Y\" means one side did not finish a release: re-run the failed deploy-hosted "
              "job, or let mcp-origin-update catch up.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
