"""Scheduled production check for every hosted MCP service.

For each service in deploy/services.json: /health is ok, initialize answers,
one representative tool call succeeds upstream, and operator-keyed services
report that they run on the publisher key (not a DEMO_KEY fallback).
Prints a Markdown report; exits 1 if any service fails. Read-only.

GSA Per Diem's representative ZIP lookup is served from bundled files, and its
status tool only proves a key is configured. So each run also looks up one city
through the GSA API, rotating through PERDIEM_CITIES so the monitor itself does
not repeat a city within the hosted 24-hour response cache. The lookup is then
very likely, though not guaranteed, to reach GSA: another client may have asked
for the same city recently, and manual runs use up rotation slots. When it does
reach GSA, a revoked or rate-limited publisher key fails the check.

Services with an "origin" also run on James's Origin (deploy/origin). The Worker
falls back to the container when the Origin is down, so users never notice. A
single service falling back (e.g. during a single-service rebuild) warns
without failing the run; when ORIGIN_FAIL_THRESHOLD (2+) origin services
simultaneously fall back or are unreachable, the Origin check fails so a
down Origin or cloudflared tunnel alerts via outage-alert.yml (which ignores a
single-run blip, so even a ~20-minute full-release rebuild does not flap).

Data-freshness checks verify that SAM opportunities, eCFR, Acquisition.gov, and
https://1102tools.com/data/usage.json (updated by origin-host) have refreshed within
their expected windows, so a dead loader or dead origin-host alerts.

A failing check is retried after RETRY_WAITS seconds before it counts, so a
brief upstream blip does not fail the run.

With --status PATH it also writes {"failing": [...], "headline": "..."}: the
headline says in one line what broke and whether it is our service or the
government API behind it. The workflow uses it as the alert's job name, which
is what the GitHub failure email shows.
"""
import argparse, concurrent.futures, importlib.util, json, os, re, subprocess, sys, time
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RETRY_WAITS = (0, 60, 180)
_spec = importlib.util.spec_from_file_location("verify_hosted_release", ROOT / "scripts/verify_hosted_release.py")
_verify = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_verify)
KEY_MODE = {"gsa-perdiem": ("get_data_status", "live_lookup_access"),
            "regulations-gov": ("get_access_status", "status")}
# Each resolved as an exact GSA API match for FY2027 on 2026-09-26. 79 runs at
# one per 30 minutes is about 39 hours, longer than the 86,400-second cache.
# Since 1.2.6 most resolve from bundled Census and county data, so either source passes.
PERDIEM_CITIES = [
    ("Huntsville", "AL"), ("Gulf Shores", "AL"), ("Hot Springs", "AR"), ("Sedona", "AZ"), ("Tucson", "AZ"),
    ("Fresno", "CA"), ("Monterey", "CA"), ("Napa", "CA"), ("Visalia", "CA"), ("Stockton", "CA"),
    ("Santa Rosa", "CA"), ("Aspen", "CO"), ("Durango", "CO"), ("Telluride", "CO"), ("Montrose", "CO"),
    ("Hartford", "CT"), ("New Haven", "CT"), ("Lewes", "DE"), ("Key West", "FL"), ("Sarasota", "FL"),
    ("Tallahassee", "FL"), ("Pensacola", "FL"), ("Sebring", "FL"), ("Naples", "FL"), ("Savannah", "GA"),
    ("Athens", "GA"), ("Boise", "ID"), ("Bloomington", "IN"), ("Lexington", "KY"), ("New Orleans", "LA"),
    ("Nantucket", "MA"), ("Pittsfield", "MA"), ("Worcester", "MA"), ("Annapolis", "MD"), ("Ocean City", "MD"),
    ("Ann Arbor", "MI"), ("Traverse City", "MI"), ("Petoskey", "MI"), ("Midland", "MI"), ("Duluth", "MN"),
    ("Oxford", "MS"), ("Starkville", "MS"), ("Helena", "MT"), ("Missoula", "MT"), ("Asheville", "NC"),
    ("Greensboro", "NC"), ("Omaha", "NE"), ("Laconia", "NH"), ("Portsmouth", "NH"), ("Flemington", "NJ"),
    ("Taos", "NM"), ("Carlsbad", "NM"), ("Ithaca", "NY"), ("Glens Falls", "NY"), ("Binghamton", "NY"),
    ("Lake Placid", "NY"), ("Sandusky", "OH"), ("Bend", "OR"), ("Seaside", "OR"), ("Gettysburg", "PA"),
    ("Hershey", "PA"), ("State College", "PA"), ("Myrtle Beach", "SC"), ("Rapid City", "SD"),
    ("Chattanooga", "TN"), ("Knoxville", "TN"), ("Galveston", "TX"), ("Pecos", "TX"), ("Moab", "UT"),
    ("Provo", "UT"), ("Blacksburg", "VA"), ("Lynchburg", "VA"), ("Roanoke", "VA"), ("Stowe", "VT"),
    ("Montpelier", "VT"), ("Spokane", "WA"), ("Sturgeon Bay", "WI"), ("Charles Town", "WV"), ("Cody", "WY"),
]


# Cities whose counties sit in different rate areas, so they still ask GSA's API
# (checked 2026-10-12). One per run proves the hosted publisher key still works.
PERDIEM_API_CITIES = [("Fort Worth", "TX"), ("Aurora", "CO"), ("Thornton", "CO"), ("Independence", "MO")]
PERDIEM_SOURCES = {"bundled_gsa_files", "gsa_per_diem_api"}
UPSTREAM = {"usaspending": "USAspending.gov", "ecfr": "eCFR.gov", "gsa-calc": "GSA CALC+",
            "federal-register": "FederalRegister.gov", "acquisition-gov": "Acquisition.gov",
            "gsa-perdiem": "the GSA Per Diem API", "regulations-gov": "Regulations.gov",
            "bls-oews": "BLS OEWS", "sam-gov": "SAM.gov"}
SAM_NATIVE_BASE = "https://sam.1102tools.com"
USAGE_DATA_URL = "https://1102tools.com/data/usage.json"
SAM_MAX_AGE_HOURS = 48
ACQUISITION_MAX_AGE_HOURS = 48
ECFR_MAX_AGE_DAYS = 10
USAGE_MAX_AGE_HOURS = 36
ORIGIN_FAIL_THRESHOLD = 2


class UpstreamKeyRejected(RuntimeError):
    """The upstream API returned HTTP 403 for the publisher key."""


class UpstreamRateLimited(RuntimeError):
    """The upstream API returned HTTP 429 for the publisher key."""


class UpstreamDown(RuntimeError):
    """Our service answered, but the government API behind it errored or timed out."""


class ServiceDown(RuntimeError):
    """Our hosted service itself did not answer /health or initialize."""


class DataStale(RuntimeError):
    """D1 or usage data has not been refreshed within its expected freshness window."""


class OriginDown(RuntimeError):
    """Multiple Origin services are simultaneously falling back or unreachable."""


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


def _check_date_age_days(label, date_str, max_days, now=None):
    if not isinstance(date_str, str) or not date_str.strip():
        raise DataStale(f"{label} missing freshness date")
    try:
        parsed = date.fromisoformat(date_str.strip()[:10])
    except ValueError as e:
        raise DataStale(f"{label} unparseable date {date_str!r}") from e
    age_days = (_now_utc(now).date() - parsed).days
    if age_days > max_days:
        raise DataStale(f"{label} up to date as of {parsed.isoformat()} ({age_days}d old, limit {max_days}d)")
    return f"as of {parsed.isoformat()}"


def perdiem_city(run_number=None, now=None):
    """The city for this run: by workflow run number, else by 30-minute slot."""
    run_number = run_number if run_number is not None else os.environ.get("GITHUB_RUN_NUMBER")
    slot = int(run_number) if run_number else int((time.time() if now is None else now) // 1800)
    return PERDIEM_CITIES[slot % len(PERDIEM_CITIES)]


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
            raise tool_error(params.get("name", method), data["result"], keyed=slug in KEY_MODE)
        return data["result"]

    init = rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                              "clientInfo": {"name": "1102tools-health-check", "version": "1"}})
    if slug in KEY_MODE:
        name, field = KEY_MODE[slug]
        mode = rpc("tools/call", {"name": name, "arguments": {}}).get("structuredContent", {}).get(field)
        if mode != "hosted_publisher_key":
            raise RuntimeError(f"credential mode is {mode!r}, expected hosted_publisher_key")
    name, arguments = _verify.CASES[slug]
    result = rpc("tools/call", {"name": name, "arguments": arguments})
    data = result.get("structuredContent")
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"{name} returned an error result")
    detail = f"{init['serverInfo']['version']} at {health.get('release_sha', '?')[:7]}"
    if slug == "bls-oews":
        # Keyless: prove the answer came from the bundled OEWS release.
        source = (data or {}).get("source") or {}
        if source.get("kind") != "bundled_bls_oews_files":
            raise RuntimeError(f"wage lookup came from {source.get('kind')!r}, expected bundled_bls_oews_files")
        detail += f"; bundled {source.get('release')} OEWS release"
    if slug == "gsa-perdiem":
        city, state = perdiem_city()
        data = rpc("tools/call", {"name": "lookup_city_perdiem",
                                  "arguments": {"city": city, "state": state}}).get("structuredContent") or {}
        kind = (data.get("source") or {}).get("kind")
        if data.get("status") != "resolved" or kind not in PERDIEM_SOURCES:
            raise RuntimeError(f"city lookup {city}, {state} was {data.get('status')!r} from {kind!r}, "
                               "expected resolved")
        api_city, api_state = PERDIEM_API_CITIES[PERDIEM_CITIES.index((city, state)) % len(PERDIEM_API_CITIES)]
        data = rpc("tools/call", {"name": "lookup_city_perdiem",
                                  "arguments": {"city": api_city, "state": api_state}}).get("structuredContent") or {}
        kind = (data.get("source") or {}).get("kind")
        if data.get("status") != "resolved" or kind != "gsa_per_diem_api":
            raise RuntimeError(f"city lookup {api_city}, {api_state} was {data.get('status')!r} from {kind!r}, "
                               "expected resolved from gsa_per_diem_api")
        detail += f"; city lookup {city}, {state} and GSA API city lookup {api_city}, {api_state} resolved"
    if slug == "ecfr":
        detail += "; " + _check_date_age_days("eCFR", (data or {}).get("up_to_date_as_of"), ECFR_MAX_AGE_DAYS)
    if slug == "acquisition-gov":
        detail += "; " + _check_age_hours("Acquisition.gov", (data or {}).get("retrieved_at"), ACQUISITION_MAX_AGE_HOURS)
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
        return f"Origin is down ({text[:100]}); Containers are serving fallback"
    return f"{slug} check failed: {text[:100]}"


def served_by(url):
    """The Worker's X-1102tools-Backend header for a GET: origin or container."""
    result = subprocess.run(["curl", "-fsS", "--max-time", "65", "-o", "/dev/null", "-D", "-", url],
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError("Endpoint unavailable: " + result.stderr[:200])
    for line in result.stdout.splitlines():
        name, _, value = line.partition(":")
        if name.strip().lower() == "x-1102tools-backend":
            return value.strip()
    return None


def check_origins(slugs, services):
    """Each Origin is healthy and is what the public endpoint uses."""
    if not slugs:
        return []

    def _check_one(slug):
        try:
            backend = served_by(services[slug]["endpoint"].removesuffix("/mcp") + "/health")
            if backend != "origin":
                return f"{slug}: answered by {backend or 'an unknown backend'} instead of origin"
        except Exception as e:  # noqa: BLE001 - report every origin
            return f"{slug}: Origin unreachable ({type(e).__name__})"
        return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(slugs)) as pool:
        results = list(pool.map(_check_one, slugs))
    return [p for p in results if p is not None]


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
    arch_latest = int(hist.get("archived_latest_versions") or 0)
    tot_arch = int((ov.get("totals") or {}).get("archived") or 0)
    if arch_latest < 1_000_000 or tot_arch < 1_000_000:
        raise RuntimeError(f"Explorer overview missing 6-year archive stats (status={arch_latest}, totals={tot_arch})")
    att = _verify.request(base + "/api/explorer/attachments-status")
    if not isinstance(att, dict) or not att.get("ok"):
        raise DataStale(f"SAM attachments sync failed: {att.get('last_error') if isinstance(att, dict) else 'bad payload'}")
    att_freshness = _check_age_hours("SAM attachments", att.get("last_run_at"), 12, now=now)
    key_days = att.get("key_days_left")
    if key_days is not None and int(key_days) < 14:
        raise DataStale(f"SAM attachments API key expires in {key_days} days ({att.get('key_expires')})")
    # Keep both archive D1 read replicas warm every 30 minutes (marked with X-1102tools-Monitor: 1)
    slot = int(time.time() // 1800)
    _verify.request(f"{base}/api/explorer/search?scope=archived&posted_from=2025-01-01&naics_codes=54151{slot % 3 + 1}&limit=1")
    _verify.request(f"{base}/api/explorer/search?scope=archived&posted_to=2022-12-31&naics_codes=54151{slot % 3 + 1}&limit=1")
    return f"{ver} at {str(health.get('release_sha', '?'))[:7]}; Explorer live + {tot_arch:,} archived warm ({arch_freshness}); attachments {att_freshness}; {freshness}"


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
    args = p.parse_args()
    services = json.loads((ROOT / "deploy/services.json").read_text())
    rows, failed, headlines = [], [], []
    include_sam = not args.slugs or "sam-gov" in args.slugs
    include_usage = not args.slugs or "usage-data" in args.slugs
    slugs = [s for s in (args.slugs or list(services)) if s not in ("sam-gov", "usage-data")]
    tasks = []
    if include_sam:
        tasks.append(("sam-gov", check_sam_native))
    for slug in slugs:
        tasks.append((slug, lambda s=slug: check(s, services[s])))
    if include_usage:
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
        if len(problems) >= ORIGIN_FAIL_THRESHOLD:
            # Multiple origin services simultaneously falling back or unreachable
            # indicates a down Origin or cloudflared tunnel rather than a single-service rebuild.
            warning = True
            origin_err = OriginDown(f"{len(problems)}/{len(origins)} origins: " + "; ".join(problems))
            failed.append("origin-origin")
            headlines.append(headline("origin-origin", origin_err))
            rows.append("| Origin | **FAILED** | Containers are serving instead (multiple origins down). "
                        + "; ".join(problems)[:400] + " |")
        elif problems:
            # Single-service rebuild or blip: users are unaffected (container serves).
            warning = True
            rows.append("| Origin | warning | Containers are serving instead (users unaffected). "
                        + "; ".join(problems)[:400] + " |")
        else:
            rows.append(f"| Origin | ok | {len(origins)} services answered by the Origin |")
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
                  "`docker compose -f /opt/mcp-origin/compose.yaml ps`. Just after a release the Origin "
                  "rebuilds within about 20 minutes; until then the new container serves.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
