#!/usr/bin/env python3
"""Snapshot USAspending reference data that the bulk award CSVs do not carry.

The local copy of USAspending contract data has to answer exactly like the
public API. The bulk files hold agency codes and names but not the numeric
agency ids, the NAICS descriptions or the PSC tree that the API shows, so this
script copies them from https://api.usaspending.gov.

    python -I ref_snapshot.py --out DIR

Writes, in DIR:
  toptier_agencies.json  toptier agencies (agency_id, toptier_code, ...)
  toptier_agencies_api.json  live's whole answer to GET /api/v2/references/toptier_agencies/ and when it was
                         fetched (list_toptier_agencies; the copy returns it while under a day old, so refresh
                         it daily: --only toptier, one request)
  agencies.json          every awarding/funding agency row with its numeric id and its top-tier agency's own
                         table id (toptier_agency_id, from two bulk_download/list_agencies requests; checked
                         against known ids: toptier_ids_verified),
                         plus lookup maps by subtier name and subtier code (codes from the agency-office
                         autocompletes, per top tier; snapshot.json subtier_code_coverage counts the codes the copy
                         can name); "complete" when a
                         sweep of both agency autocompletes found every row (an estimated
                         1,000-2,000 requests: one to two hours at the 2 s pace)
                         shared_name_codes: sub-tier codes whose name has several codes in its top tier (FAS
                         4730 / 4732 / 4735), each proven from one award detail lookup (--only shared_codes, or with
                         agencies when the copy is given: --copy-container, --copy-db or --shared-code-awards; one
                         request per code, cached)
  naics.json             the NAICS tree (2, 4 and 6 digit) with descriptions
  psc.json               the PSC tree with ancestors and descriptions ("rows"), and "table": every row of live's PSC
                         table the run found (the tree's rows plus the 1- and 3-character R&D rows no tree answer
                         lists, found through the PSC autocomplete), each group's count (complete when every count
                         is matched), the table order live's autocomplete answers prove, and those answers' rows
                         (psc_answers.json keeps the answers). About 56 requests, plus up to about 300 searches while
                         R&D's hidden rows are not all found; refresh weekly (--only psc): the copy answers PSC
                         description searches while it is under USASPENDING_COPY_PSC_MAX_HOURS (192) old.
  filec_submissions.json  (--only filec) USAspending's revealed submission windows
                         (/api/v2/references/submission_periods/) and every agency's submission publication dates per
                         fiscal year from FY2017 (/api/v2/reporting/agencies/publish_dates/): the File C copy answers
                         only while this is under a day old and its rows match these dates (about 20 requests;
                         refresh daily)
  cfda.json              (--only cfda) every row of live's CFDA table as the CFDA autocomplete returns it, in
                         table order, with the order edges that prove it (see ref_answers.py); cfda_answers.json
                         keeps live's answers. A full sweep asks every digit (to learn live's page cap), every
                         program-number prefix 00. to 99. (longer while a page is full) and every letter (an
                         estimated 150-250 requests), never from that day's cache unless --cfda-resume. With no
                         verified file a run always sweeps in full; within 7 days of a full sweep a run only
                         spot-checks about 20 saved answers and keeps the file when none changed. Run daily: the
                         copy answers only while checked_at is under USASPENDING_COPY_CFDA_MAX_HOURS (30) old.
  glossary.json          (--only glossary) live's whole glossary (/api/v2/references/glossary/, every page) and
                         the glossary autocomplete's rows for each letter and digit, in table order (about 40
                         requests); glossary_answers.json keeps live's answers. Refresh weekly: the copy answers
                         while it is under USASPENDING_COPY_GLOSSARY_MAX_HOURS (192) old.
                         Both are checked before they are written: every saved live answer is recomputed with
                         ref_answers.py, and a file where any differs is marked unverified (the copy then passes).
  snapshot.json          when it ran, counts, checks and gaps

Rules it keeps: standard library only, at most one request per second,
User-Agent "1102tools-ref/1.0", three tries ten seconds apart on 5xx and
timeouts, and a stop with a clear message on 403 (the API's rate limit or
block) instead of retrying. Every response is cached in DIR/_cache, so a run
that stopped picks up where it left off without asking again.
"""

import argparse
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://api.usaspending.gov"
USER_AGENT = "1102tools-ref/1.0"
MIN_INTERVAL = 2.0  # this address is shared with production; stay slow
TRIES = 3
RETRY_WAIT = 10
TIMEOUT = 60

# Facts known from award pages; the run checks them.
KNOWN_IDS = [
    ("Department of the Army", "097", False, 1188),
    ("Federal Acquisition Service", "047", False, 633),
    ("Department of Defense", "097", True, 1173),
    ("Department of Veterans Affairs", "036", True, 561),
    ("General Services Administration", "047", True, 614),
]
DEFAULT_AWARD_IDS = ["CONT_AWD_W912DY23C0003_9700_-NONE-_-NONE-"]
# The top-tier agency's own table id (ToptierAgency's key; spending_by_category sub-agency rows show it as
# agency_id), which differs from the agency id of /references/toptier_agencies/ (DoD 1173, VA 561). From live
# sub-agency category rows (2026-12-20); the run checks them.
KNOWN_TOPTIER_TABLE_IDS = [("097", "Department of Defense", 126), ("036", "Department of Veterans Affairs", 37)]
LIST_AGENCIES_PATH = "/api/v2/bulk_download/list_agencies/"


class Blocked(Exception):
    """The API answered 403: rate limited or blocked. Stop, do not retry."""


class Http:
    def __init__(self, cache_dir, max_requests=None):
        self.cache_dir = cache_dir
        os.makedirs(cache_dir, exist_ok=True)
        self.last = 0.0
        self.requests = 0
        self.cache_hits = 0
        self.max_requests = max_requests
        self.errors = []  # (method, path, status, message) for non-fatal 4xx

    def _key(self, method, path, body):
        raw = method + " " + path + " " + (json.dumps(body, sort_keys=True) if body is not None else "")
        return os.path.join(self.cache_dir, hashlib.sha1(raw.encode()).hexdigest() + ".json")

    def get(self, path):
        return self.call("GET", path, None)

    def post(self, path, body):
        return self.call("POST", path, body)

    def call(self, method, path, body):
        """Return parsed JSON, or None on a non-403 4xx (recorded in errors)."""
        key = self._key(method, path, body)
        if os.path.exists(key):
            self.cache_hits += 1
            with open(key) as f:
                cached = json.load(f)
            if cached.get("status") != 200:
                self.errors.append((method, path, cached.get("status"), "cached error"))
                return None
            return cached["data"]
        if self.max_requests is not None and self.requests >= self.max_requests:
            raise Blocked("request cap of %d reached (--max-requests); rerun to continue" % self.max_requests)

        data = json.dumps(body).encode() if body is not None else None
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        last_err = None
        for attempt in range(1, TRIES + 1):
            wait = self.last + MIN_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic()
            self.requests += 1
            req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                self._store(key, 200, payload)
                return payload
            except urllib.error.HTTPError as e:
                if e.code == 403:
                    raise Blocked(
                        "HTTP 403 from %s %s: USAspending (Akamai) is refusing this client, "
                        "usually a rate limit. Stopped without retrying. Wait, then rerun with "
                        "the same --out; finished requests are cached." % (method, path))
                if e.code == 429:
                    raise Blocked("HTTP 429 from %s %s: rate limited. Stopped; rerun later." % (method, path))
                if 500 <= e.code < 600:
                    last_err = "HTTP %d" % e.code
                else:
                    msg = e.read()[:300].decode("utf-8", "replace")
                    self._store(key, e.code, None)
                    self.errors.append((method, path, e.code, msg))
                    return None
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError,
                    http.client.HTTPException) as e:  # IncompleteRead: a big reply cut off mid-body (2026-12-19)
                last_err = repr(e)
            except ValueError as e:  # not JSON
                last_err = "bad JSON: %r" % e
            if attempt < TRIES:
                print("  retry %d/%d in %ds after %s: %s %s" % (attempt, TRIES - 1, RETRY_WAIT, last_err, method, path),
                      file=sys.stderr)
                time.sleep(RETRY_WAIT)
        raise RuntimeError("gave up after %d tries on %s %s: %s" % (TRIES, method, path, last_err))

    def _store(self, key, status, payload):
        tmp = key + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"status": status, "data": payload}, f)
        os.replace(tmp, key)


def write_json(out, name, obj):
    path = os.path.join(out, name)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1, sort_keys=False)
    os.replace(tmp, path)
    return path


def log(msg):
    print(time.strftime("%H:%M:%S ") + msg, flush=True)


# --------------------------------------------------------------------------
# Toptier agencies

TOPTIER_PATH = "/api/v2/references/toptier_agencies/"


def snap_toptier(http, out=None):
    """The toptier list (5 fields per agency, by name). With `out`, also writes toptier_agencies_api.json: live's
    whole answer to the request list_toptier_agencies sends (no parameters; sorted by agency name), with the time it
    was fetched, which the copy returns while it is fresh. Always asked anew (one request), never from the cache."""
    cached = http._key("GET", TOPTIER_PATH, None)
    if os.path.exists(cached):
        os.remove(cached)
    fetched_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    data = http.get(TOPTIER_PATH)
    if out is not None and isinstance(data, dict) and isinstance(data.get("results"), list):
        write_json(out, "toptier_agencies_api.json", {"fetched_at": fetched_at, "path": TOPTIER_PATH, "response": data})
    rows = []
    for r in (data or {}).get("results", []):
        rows.append({k: r.get(k) for k in ("agency_id", "toptier_code", "abbreviation", "agency_name", "agency_slug")})
    return sorted(rows, key=lambda r: str(r.get("agency_name") or ""))


# --------------------------------------------------------------------------
# File C submissions (filec.py / build_filec.py status)

SUBMISSION_PERIODS_PATH = "/api/v2/references/submission_periods/"
PUBLISH_DATES_PATH = "/api/v2/reporting/agencies/publish_dates/"
FILEC_FIRST_FY = 2017
PUBLISH_DATES_LIMIT = 100


def _fresh(http, path):
    """GET asked anew (never from the cache): these records change when agencies publish."""
    cached = http._key("GET", path, None)
    if os.path.exists(cached):
        os.remove(cached)
    return http.get(path)


def snap_filec(http, out, cur_fy, gaps):
    """filec_submissions.json: {"fetched_at", "windows": revealed submission windows, "publish_dates": {fy: rows}}.
    Written only when every request succeeded (a partial snapshot would make the copy think files are stale or, worse,
    current)."""
    fetched_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    wins = _fresh(http, SUBMISSION_PERIODS_PATH)
    periods = (wins or {}).get("available_periods")
    if not isinstance(periods, list) or not periods:
        gaps.append("filec: no submission windows")
        return None
    newest = max(int(w["submission_fiscal_year"]) for w in periods)
    dates = {}
    for fy in range(FILEC_FIRST_FY, max(newest, cur_fy) + 1):
        rows, page = [], 1
        while True:
            q = urllib.parse.urlencode({"fiscal_year": fy, "limit": PUBLISH_DATES_LIMIT, "page": page,
                                        "sort": "agency_name", "order": "asc"})
            data = _fresh(http, PUBLISH_DATES_PATH + "?" + q)
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                gaps.append("filec: publish dates FY%d page %d failed" % (fy, page))
                return None
            rows += data["results"]
            if not (data.get("page_metadata") or {}).get("hasNext"):
                break
            page += 1
        dates[str(fy)] = rows
        log("filec: FY%d, %d agencies" % (fy, len(rows)))
    snap = {"fetched_at": fetched_at, "windows": periods, "publish_dates": dates}
    write_json(out, "filec_submissions.json", snap)
    return snap


# --------------------------------------------------------------------------
# CFDA and glossary autocompletes (ref_answers.py answers them from these files)

CFDA_PATH = "/api/v2/autocomplete/cfda/"
GLOSSARY_AC_PATH = "/api/v2/autocomplete/glossary/"
GLOSSARY_PATH = "/api/v2/references/glossary/"
GLOSSARY_PAGE = 100
GLOSSARY_MAX_PAGES = 100
CFDA_START = "0123456789"
CFDA_EXTEND = "0123456789."
CFDA_LETTERS = "abcdefghijklmnopqrstuvwxyz"
CFDA_SWEEP_MAX_LEN = 8  # program numbers are NN.NNN
CFDA_FULL_DAYS = 7      # a CFDA run within this many days of the last full sweep only spot-checks it
CFDA_SPOT_EXTRA = 10    # spot check: the single digits plus this many other saved texts, spread out


def _dated_http(http, part):
    """An Http whose cache lives for one day only: a rerun the same day resumes, the next run asks anew."""
    import copy
    h = copy.copy(http)
    h.cache_dir = os.path.join(http.cache_dir, "%s-%s" % (part, dt.date.today().strftime("%Y%m%d")))
    os.makedirs(h.cache_dir, exist_ok=True)
    h.requests, h.cache_hits, h.errors = 0, 0, []
    h.max_requests = None if http.max_requests is None else max(0, http.max_requests - http.requests)
    return h


def _done(http, h):
    http.requests += h.requests
    http.cache_hits += h.cache_hits
    http.errors += h.errors
    http.last = h.last


def _ref_answers():
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)  # python -I leaves the script's own folder off the path
    import ref_answers
    return ref_answers


def _verify_answers(snap, answers, kind, gaps):
    """Ask ref_answers for every text live answered and compare whole answers. Returns (checked, passed, wrong)."""
    ra = _ref_answers()
    fn = ra.cfda_answer if kind == "cfda" else ra.glossary_answer
    test = dict(snap, verified=True)
    checked, passed, wrong = 0, 0, []
    for text, live in answers.items():
        try:
            ours = fn(test, text, AC_LIMIT)
        except ra.Pass:
            passed += 1
            continue
        checked += 1
        if json.dumps(ours, sort_keys=True) != json.dumps(live, sort_keys=True):
            wrong.append(text)
    if wrong:
        gaps.append("%s: %d of %d live answers differ from the copy's rules (%s); the copy passes every %s call"
                    % (kind, len(wrong), checked, ", ".join(repr(t) for t in wrong[:20]), kind))
    return checked, passed, wrong


def _order_and_verify(snap, answers, kind, gaps):
    ra = _ref_answers()
    lists = [a.get("results" if kind == "cfda" else "matched_terms") or [] for a in answers.values()]
    rows, edges, consistent = ra.merge_order(lists)
    snap.update(rows=rows, edges=edges, consistent=consistent)
    if not consistent:
        gaps.append("%s: live's answers fit no single table order (the table changed during the run?)" % kind)
    checked, passed, wrong = _verify_answers(snap, answers, kind, gaps)
    snap.update(verified=bool(snap.get("complete")) and consistent and not wrong and checked > 0,
                answers_checked=checked, answers_passed=passed, answers_wrong=wrong)
    log("%s: %d rows, %d order edges, %d answers checked (%d differ), %d passed (order unproven)"
        % (kind, len(rows), len(edges), checked, len(wrong), passed))
    return snap


def _order_report(snap, answers):
    """Log how much of the table order the answers prove, and whether every answer was in program-number order
    (a hint for the next step when too little is proven; the copy never assumes it)."""
    ra = _ref_answers()
    rows = snap["rows"]
    order = ra.Order(len(rows), snap.get("edges") or [])
    proven = sum(1 for i in range(len(rows) - 1) if order.before(i, i + 1))
    by_number = all([r.get("program_number") for r in a.get("results") or []] ==
                    sorted(r.get("program_number") for r in a.get("results") or []) for a in answers.values())
    snap.update(adjacent_pairs_proven=proven, adjacent_pairs=max(0, len(rows) - 1), answers_in_number_order=by_number)
    log("cfda: order of %d of %d adjacent rows proven; every answer in program-number order: %s"
        % (proven, max(0, len(rows) - 1), "yes" if by_number else "no"))


CFDA_TITLE_MAX_LEN = 40
CFDA_TITLE_EXTEND = "abcdefghijklmnopqrstuvwxyz0123456789 -,.&'()/:;"


def _cfda_title_sweep(ask, answers, start, cap, check_extra, gaps):
    """Title search, deepened: each letter whose answer is a full page is asked again with each next character
    (letters, digits, common punctuation and every character seen in a saved title or popular name), until no page
    is full. Every row's title (or popular name) has a first letter, and following it character by character
    reaches an answer that is not cut, so every row is found, numbers with letters included. Texts ending in a
    space are not sent (only extended). Returns True when it finished with no page left full."""
    seen = {c for a in answers.values() for r in a["results"]
            for c in (str(r.get("program_title") or "") + str(r.get("popular_name") or "")).lower()}
    alphabet = "".join(dict.fromkeys(CFDA_TITLE_EXTEND + "".join(sorted(seen))))
    todo, ok, asked = [t + c for t in start for c in alphabet], True, 0
    try:
        while todo:
            text = todo.pop(0)
            if text.endswith(" ") or text.strip() != text:
                full = True
            else:
                got = answers[text]["results"] if text in answers else ask(text)
                asked += 1
                if got is None:
                    ok = False
                    continue
                check_extra(text, got)
                full = len(got) >= cap
            if full:
                if len(text) >= CFDA_TITLE_MAX_LEN:
                    ok = False
                    gaps.append("cfda: title text %r still fills a page" % text)
                    continue
                todo.extend(text + c for c in alphabet if not (c == " " and text.endswith(" ")))
    except Blocked as e:
        gaps.append("cfda: title sweep stopped after %d texts (%s); %d texts left; rerun the same day with "
                    "--cfda-titles --cfda-resume to continue" % (asked, e, len(todo)))
        return False
    log("cfda: title sweep asked %d texts, %s" % (asked, "complete" if ok else "INCOMPLETE"))
    return ok


def snap_cfda(http, out, gaps, full=False, resume=False, titles=False):
    """cfda.json: every row of live's CFDA table, as the CFDA autocomplete returns it, in table order.

    Each digit is asked first (limit 500); live caps the page below that, and the digits' common page size is taken
    as the cap. Then each program-number prefix "00." to "99.", and each next digit while an answer is a full page.
    A full text cannot be deepened with a letter (live reads that as a title search), so numbers like 93.AA1 under
    a full "93." are in an open region the number sweep cannot list. Each letter is asked once (title search: order
    evidence across agencies, rows of the open regions, and a check that no row lies outside every region). That is
    about 136 requests plus 10 per full number text (156 on 2026-12-20, five minutes at the 2 s pace). With open
    regions, title searches and the numbers that could fall in them pass; `titles` (--cfda-titles) closes them with
    a deep title sweep (thousands of requests). Live's answers are kept and checked against ref_answers.cfda_answer
    before the file is written. A full sweep never reuses that day's cached answers unless `resume`.

    Within CFDA_FULL_DAYS of the last full sweep (and unless `full`), only a spot check runs: the single digits
    and a few other saved texts asked again; when every answer is unchanged, checked_at moves on; when any differs,
    the full sweep runs."""
    old = None
    try:
        with open(os.path.join(out, "cfda.json")) as f:
            old = json.load(f)
        with open(os.path.join(out, "cfda_answers.json")) as f:
            old["answers"] = json.load(f)
    except (OSError, ValueError, TypeError):
        old = None
    h = _dated_http(http, "cfda")
    try:
        if not full and isinstance(old, dict) and old.get("verified") and isinstance(old.get("answers"), dict) \
                and "open_nodes" in old and not (titles and not old.get("titles_complete")):
            try:
                age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(old["fetched_at"])).days
            except (KeyError, TypeError, ValueError):
                age = None
            if age is not None and 0 <= age < CFDA_FULL_DAYS:
                texts = [t for t in CFDA_START if t in old["answers"]]
                rest = sorted(t for t in old["answers"] if t not in texts)
                step = max(1, len(rest) // CFDA_SPOT_EXTRA) if rest else 1
                texts += rest[::step][:CFDA_SPOT_EXTRA]
                changed = []
                for t in texts:
                    k = h._key("POST", CFDA_PATH, {"search_text": t, "limit": AC_LIMIT})
                    if os.path.exists(k):
                        os.remove(k)  # asked anew even on a same-day rerun
                    if h.post(CFDA_PATH, {"search_text": t, "limit": AC_LIMIT}) != old["answers"][t]:
                        changed.append(t)
                if not changed:
                    old.pop("answers")
                    old["checked_at"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
                    write_json(out, "cfda.json", old)
                    log("cfda: spot check of %d texts unchanged; snapshot kept" % len(texts))
                    return old
                log("cfda: spot check found %d changed answers (%s); full sweep" % (len(changed), changed[:5]))
                resume = False  # today's earlier answers are from the old table
        if not resume:  # a full sweep asks live anew: never today's earlier answers (2026-12-20: 36 cache hits)
            import shutil
            shutil.rmtree(h.cache_dir, ignore_errors=True)
            os.makedirs(h.cache_dir, exist_ok=True)
        fetched_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        answers, complete, envelopes = {}, True, set()

        def ask(text):
            data = h.post(CFDA_PATH, {"search_text": text, "limit": AC_LIMIT})
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                gaps.append("cfda: %r gave no answer" % text)
                return None
            answers[text] = data
            envelopes.add(json.dumps({k: v for k, v in data.items() if k != "results"}, sort_keys=True))
            return data["results"]

        # 1. Single digits: their page size shows live's page cap. Live returned fewer than 500 rows for every digit
        # on 2026-12-20 although each digit matches most of the 2,365 rows: it caps the page below the limit asked.
        lens = [len(r) for r in (ask(t) for t in CFDA_START) if r is not None]
        top = max(lens) if lens else 0
        cap = top if top and (top >= AC_LIMIT or lens.count(top) >= 3) else AC_LIMIT
        if lens and cap < AC_LIMIT:
            log("cfda: live returns at most %d rows per answer (asked for %d); sweeping by program-number prefix"
                % (cap, AC_LIMIT))
        # 2. Every program number starts NN. (two digits and a dot): "NN." matches exactly the numbers starting
        # with NN. A text whose answer is a full page (cap rows) is asked again with each next digit, until no page is
        # full. A full text cannot be followed by a letter: live reads any text with a letter as a title search
        # (upstream: search_text.replace(".", "").isnumeric()), so numbers like 93.AA1 under a full "93." cannot be
        # listed by number. Those full texts are the open regions (open_nodes).
        open_nodes, full_answers = [], {}
        todo = ["%02d." % n for n in range(100)]
        while todo:
            text = todo.pop(0)
            got = ask(text)
            if got is None:
                complete = False
                continue
            if len(got) >= cap:
                full_answers[text] = len(got)
                open_nodes.append(text)
                if len(text) >= CFDA_SWEEP_MAX_LEN:
                    complete = False
                    gaps.append("cfda: %r still fills a page of %d" % (text, cap))
                    continue
                todo.extend(text + c for c in "0123456789")
        swept = {json.dumps(r, sort_keys=True) for a in answers.values() for r in a["results"]}
        ra = _ref_answers()

        def check_extra(text, got):
            """Rows a title search found that the number sweep did not: fine inside an open region (expected:
            93.AA1 and the like), a real gap anywhere else."""
            nonlocal complete
            extra = [r for r in got if json.dumps(r, sort_keys=True) not in swept]
            outside = [r for r in extra if not ra.in_open(r.get("program_number"), open_nodes)
                       and ra.normal_number(r.get("program_number"))]  # odd numbers are recorded below
            if outside:
                complete = False
                gaps.append("cfda: %r found %d rows outside every swept program-number region (e.g. %r)"
                            % (text, len(outside), outside[0]))
            return extra

        # 3. Each letter once (title search): order evidence across agencies, rows of the open regions, and a check.
        found_open = 0
        letter_full = []
        for text in CFDA_LETTERS:
            got = ask(text)
            if got is None:
                continue
            found_open += len(check_extra(text, got))
            if len(got) >= cap:
                letter_full.append(text)
        titles_complete = not open_nodes
        if titles and open_nodes:
            titles_complete = _cfda_title_sweep(ask, answers, letter_full, cap, check_extra, gaps)
        if titles_complete:
            open_nodes = []  # every row is known: no region is open any more
        log("cfda: page cap %d; full number texts %s; %d rows found only by title search; titles %s"
            % (cap, ", ".join("%s (%d)" % kv for kv in full_answers.items()) or "none", found_open,
               "complete" if titles_complete else "incomplete (title searches pass; numbers in open regions pass)"))
        # Odd program numbers (not NN., e.g. 'null.001' on 2026-12-20, found by 'x'): no number sweep can list
        # them, so they are kept as known odd rows and the copy passes every text that matches one (ref_answers).
        odd_rows, seen_odd = [], set()
        for a in answers.values():
            for r in a["results"]:
                k = json.dumps(r, sort_keys=True)
                if not ra.normal_number(r.get("program_number")) and k not in seen_odd:
                    seen_odd.add(k)
                    odd_rows.append(r)
        if odd_rows:
            log("cfda: %d odd program numbers kept as known odd rows (texts matching them pass): %s"
                % (len(odd_rows), ", ".join(sorted(str(r.get("program_number")) for r in odd_rows)[:10])))
        numbers = {}
        for a in answers.values():
            for r in a["results"]:
                numbers.setdefault(r.get("program_number"), set()).add(json.dumps(r, sort_keys=True))
        twice = sorted(str(n) for n, v in numbers.items() if len(v) > 1)
        if twice:
            complete = False
            gaps.append("cfda: %d program numbers came back with different rows (changed during the run?): %s"
                        % (len(twice), ", ".join(twice[:10])))
        if len(envelopes) > 1:
            complete = False
            gaps.append("cfda: answers carry different keys besides results")
        snap = {"fetched_at": fetched_at, "checked_at": fetched_at, "path": CFDA_PATH, "complete": complete,
                "envelope": json.loads(next(iter(envelopes))) if len(envelopes) == 1 else {},
                "page_cap": cap, "open_nodes": open_nodes, "titles_complete": titles_complete, "odd_rows": odd_rows,
                "full_answers": full_answers, "requests": h.requests}
        _order_and_verify(snap, answers, "cfda", gaps)
        _order_report(snap, answers)
        write_json(out, "cfda_answers.json", answers)  # live's answers, for the spot check (the server never reads it)
        write_json(out, "cfda.json", snap)
        return snap
    finally:
        _done(http, h)


def snap_glossary(http, out, gaps):
    """glossary.json: live's whole glossary (/api/v2/references/glossary/, every page) and the glossary
    autocomplete's answer for each letter and digit (500 rows, the largest page), whose rows are the ones the
    copy returns and whose order gives the table order. Complete when the autocomplete answers hold every term of
    the list (a term without a letter or digit could not be found) and no answer filled its page. Always asked
    anew; refresh weekly."""
    h = _dated_http(http, "glossary")
    try:
        fetched_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        terms, page, complete = [], 1, True
        while page <= GLOSSARY_MAX_PAGES:
            data = h.get(GLOSSARY_PATH + "?" + urllib.parse.urlencode({"page": page, "limit": GLOSSARY_PAGE}))
            res = data.get("results") if isinstance(data, dict) else data if isinstance(data, list) else None
            if not isinstance(res, list):
                complete = False
                gaps.append("glossary: list page %d gave no answer" % page)
                break
            terms += res
            meta = data.get("page_metadata") if isinstance(data, dict) else None
            if not res or not (meta or {}).get("hasNext"):
                break
            page += 1
        else:
            complete = False
            gaps.append("glossary: more than %d list pages" % GLOSSARY_MAX_PAGES)
        answers = {}
        for text in SWEEP_START:
            data = h.post(GLOSSARY_AC_PATH, {"search_text": text, "limit": AC_LIMIT})
            if not isinstance(data, dict) or not isinstance(data.get("matched_terms"), list):
                complete = False
                gaps.append("glossary: autocomplete %r gave no answer" % text)
                continue
            answers[text] = data
            if len(data["matched_terms"]) >= AC_LIMIT:
                complete = False
                gaps.append("glossary: autocomplete %r filled its page" % text)
        found = {r.get("term") for a in answers.values() for r in a["matched_terms"]}
        listed = {r.get("term") for r in terms if isinstance(r, dict)}
        missing = sorted(str(t) for t in listed - found)
        if missing or not listed:
            complete = False
            gaps.append("glossary: %d listed terms in no autocomplete answer: %s"
                        % (len(missing), "; ".join(missing[:10])) if listed else "glossary: empty list")
        snap = {"fetched_at": fetched_at, "checked_at": fetched_at, "path": GLOSSARY_AC_PATH, "complete": complete,
                "list_terms": len(listed), "list": terms, "requests": h.requests}
        _order_and_verify(snap, answers, "glossary", gaps)
        write_json(out, "glossary_answers.json", answers)  # live's answers (the server never reads it)
        write_json(out, "glossary.json", snap)
        return snap
    finally:
        _done(http, h)


# --------------------------------------------------------------------------
# Agencies (numeric ids used in award detail and IDV children)

def _norm_agency_row(r):
    top = r.get("toptier_agency") or {}
    sub = r.get("subtier_agency") or {}
    return {
        "id": r.get("id"),
        "toptier_flag": r.get("toptier_flag"),
        "toptier_code": top.get("toptier_code") or top.get("code"),
        "toptier_abbreviation": top.get("abbreviation"),
        "toptier_name": top.get("name"),
        "subtier_name": sub.get("name"),
        "subtier_abbreviation": sub.get("abbreviation"),
        "subtier_code": sub.get("subtier_code") or sub.get("code"),
    }


def _autocomplete(http, kind, text, rows, seen_as):
    data = http.post("/api/v2/autocomplete/%s_agency/" % kind, {"search_text": text, "limit": AC_LIMIT})
    return _merge_agency_rows((data or {}).get("results", []), kind, rows, seen_as)


AC_LIMIT = 500  # the autocomplete's largest page
SWEEP_START = "abcdefghijklmnopqrstuvwxyz0123456789"
SWEEP_EXTEND = SWEEP_START + " -&,.'()/"
SWEEP_MAX_LEN = 12


def sweep_agencies(http, rows, seen_as, gaps):
    """Ask each agency autocomplete for every letter and digit; a text that fills a whole page (AC_LIMIT rows) is
    asked again with each next character, until no page is full. Every agency the view cites as awarding (funding)
    has a name with a letter or digit, so it is in some page that is not full: the awarding (funding) rows found are
    all of them, and seen_as is exactly has_awarding_data / has_funding_data. Returns the kinds swept completely.
    Live strips the text, so a text ending in a space is not asked; it only leads to longer texts."""
    complete = []
    for kind in ("awarding", "funding"):
        todo, asked, ok = list(SWEEP_START), 0, True
        while todo:
            text = todo.pop(0)
            if text.endswith(" "):
                full = True
            else:
                data = http.post("/api/v2/autocomplete/%s_agency/" % kind, {"search_text": text, "limit": AC_LIMIT})
                asked += 1
                if data is None:
                    ok = False
                    gaps.append("agency sweep: %s %r gave no answer" % (kind, text))
                    continue
                got = (data.get("results") or [])
                _merge_agency_rows(got, kind, rows, seen_as)
                full = len(got) >= AC_LIMIT
            if full:
                if len(text) >= SWEEP_MAX_LEN:
                    ok = False
                    gaps.append("agency sweep: %s %r still fills a page at %d characters" % (kind, text, len(text)))
                    continue
                todo.extend(text + c for c in SWEEP_EXTEND if not (c == " " and text.endswith(" ")))
        log("agencies: %s sweep %s, %d requests" % (kind, "complete" if ok else "INCOMPLETE", asked))
        if ok:
            complete.append(kind)
    return complete


def _merge_agency_rows(results, kind, rows, seen_as):
    n = 0
    for r in results or []:
        row = _norm_agency_row(r)
        if row["id"] is None:
            continue
        cur = rows.get(row["id"])
        if cur is None:
            rows[row["id"]] = row
        else:
            for k, v in row.items():
                if cur.get(k) in (None, "") and v not in (None, ""):
                    cur[k] = v
        seen_as.setdefault(row["id"], set()).add(kind)
        n += 1
    return n


def toptier_table_ids(http, gaps):
    """{toptier_code: (toptier_agency_id, name)} from bulk_download/list_agencies without an agency (two requests:
    award_agencies and account_agencies). Live's answer lists each top-tier agency with its own table id
    (ToptierAgency's key), the agency_id of live's sub-agency category rows. A code the two lists give different
    ids is left out (a gap)."""
    out, bad = {}, set()
    for kind in ("award_agencies", "account_agencies"):
        data = http.post(LIST_AGENCIES_PATH, {"type": kind})
        groups = (data or {}).get("agencies")
        if not isinstance(groups, dict):
            gaps.append("list_agencies %s gave no agency list" % kind)
            continue
        for group in ("cfo_agencies", "other_agencies"):
            for a in groups.get(group) or []:
                code, tid = a.get("toptier_code"), a.get("toptier_agency_id")
                if not code or not isinstance(tid, int) or isinstance(tid, bool):
                    continue
                if code in out and out[code] != (tid, a.get("name")):
                    bad.add(code)
                out.setdefault(code, (tid, a.get("name")))
    for code in sorted(bad):
        gaps.append("list_agencies: toptier code %s has two different ids or names; left out" % code)
        out.pop(code, None)
    return out


def _subtier_names_from_sub_agency(http, toptier_code, fy):
    names = []
    page = 1
    while True:
        data = http.get("/api/v2/agency/%s/sub_agency/?fiscal_year=%d&limit=100&page=%d" % (toptier_code, fy, page))
        if not data:
            break
        for s in data.get("results", []) or []:
            if s.get("name"):
                names.append((s["name"], s.get("code")))
        meta = data.get("page_metadata") or {}
        if not meta.get("hasNext"):
            break
        page += 1
    return names


OFFICE_PATH = "/api/v2/autocomplete/%s_agency_office/"
# Top tiers whose agency-office answer is too big to fetch whole. Live's answer to a top-tier name lists that top tier
# with every one of its offices (the limit caps the number of agencies, not the offices), and DoD's (about 4 MB) was
# cut off mid-body on every try (2026-12-19), so its sub-tier codes were lost. These are not asked by top-tier name
# at all, only by each sub-tier name (a few hundred offices each), as every top tier's unnamed sub-tiers are.
OFFICE_SPLIT_TOPTIERS = ("097",)


def _office_subtiers(data):
    """[(toptier code, sub-tier name, sub-tier code, sub-tier abbreviation)] from an agency-office autocomplete
    answer (upstream agency_office_autocomplete): each matching top tier lists its sub-tiers, each matching sub-tier
    and office names its top tier and sub-tier. Every pair comes from one row of live's agency-office view."""
    res = (data or {}).get("results")
    if not isinstance(res, dict):
        return []
    out = []
    for t in res.get("toptier_agency") or []:
        for s in (t or {}).get("subtier_agencies") or []:
            out.append((t.get("code"), (s or {}).get("name"), (s or {}).get("code"), (s or {}).get("abbreviation")))
    for s in res.get("subtier_agency") or []:
        s = s or {}
        out.append(((s.get("toptier_agency") or {}).get("code"), s.get("name"), s.get("code"), s.get("abbreviation")))
    for o in res.get("office") or []:
        s = (o or {}).get("subtier_agency") or {}
        out.append((((o or {}).get("toptier_agency") or {}).get("code"), s.get("name"), s.get("code"),
                    s.get("abbreviation")))
    return [(str(t), n, str(c), a) for t, n, c, a in out if t and n and c]


def office_codes(http, kind, toptier, rows, seen_as, found, gaps, only=None):
    """Add (toptier code, sub-tier name, code, abbreviation) tuples to `found` from the `kind` agency-office
    autocomplete: one request per top-tier name (skipped for OFFICE_SPLIT_TOPTIERS), then one per name of each of
    its sub-tiers seen as `kind` (rows from the agency sweep) that `found` does not name yet; a name that the top
    tier's own name or abbreviation contains is skipped (it would bring back the whole top tier). `only`: top-tier
    codes to ask.
    Live's answer to a top-tier name lists only one of the top tier's sub-tiers, the first in its order (the top-tier
    row): upstream agency_office_autocomplete keys its "already added" check on "".join(subtier_result), which joins
    the dict's keys ("abbreviationcodename"), the same for every sub-tier. Asking by top-tier name alone named 173
    of 561 agency rows (2026-12-20; FAS 4732, CMS 7530, FEMA 7022 among those left without a code), so every
    sub-tier still unnamed is asked by its own name (the sub-tier part of the answer is keyed by code and complete)."""
    path = OFFICE_PATH % kind
    for t in toptier:
        code = t.get("toptier_code")
        if only is not None and code not in only:
            continue
        if code not in OFFICE_SPLIT_TOPTIERS:
            try:
                data = http.post(path, {"search_text": t["agency_name"], "limit": AC_LIMIT})
                found += _office_subtiers(data)
            except RuntimeError as e:  # a multi-MB answer cut off every try: the sub-tier names still follow
                log("  %s office answer for %s failed (%s); asking by sub-tier name" % (kind, t["agency_name"], e))
        have = {n.upper() for tc, n, _c, _a in found if tc == code}
        big = [str(x).lower() for x in (t.get("agency_name"), t.get("abbreviation")) if x]
        names, skipped = {}, []
        for aid, r in rows.items():
            n = r.get("subtier_name")
            if r.get("toptier_code") != code or not n or kind not in seen_as.get(aid, ()) or n.upper() in have:
                continue
            if any(n.lower() in b for b in big):
                skipped.append(n)
                continue
            names.setdefault(n.lower(), n)
        asked = 0
        for _k, n in sorted(names.items()):
            try:
                found += _office_subtiers(http.post(path, {"search_text": n, "limit": AC_LIMIT}))
                asked += 1
            except RuntimeError as e:
                gaps.append("%s_agency_office for sub-tier %r skipped: %s" % (kind, n, e))
        if asked:
            log("  %s office codes for %s by %d sub-tier names" % (kind, t["agency_name"], asked))
        for n in sorted(set(skipped)):
            gaps.append("%s office codes for %s: sub-tier %r not asked (the top tier's name contains it, whose "
                        "answer is too big)" % (kind, t["agency_name"], n))


def snap_agencies(http, toptier, fiscal_years, award_ids, gaps):
    rows, seen_as = {}, {}
    names_tried = set()

    def query(text):
        key = text.strip().lower()
        if not key or key in names_tried:
            return
        names_tried.add(key)
        _autocomplete(http, "awarding", text, rows, seen_as)
        _autocomplete(http, "funding", text, rows, seen_as)

    log("agencies: autocomplete by %d toptier names" % len(toptier))
    for t in toptier:
        query(t["agency_name"])

    # Sub-tier names live's transactions use, per top tier, for the last fiscal years (/agency/<code>/sub_agency/:
    # names and abbreviations, no codes). bulk_download/list_agencies with an agency gives only names too (upstream
    # download_list_agencies.py: subtier_agency_name), and it wants the top tier's own table id: asked with the
    # agency_id of /references/toptier_agencies/ it failed ("Agency ID not found") or, where that number is another
    # top tier's table id, listed that one's sub-tiers. So it is no longer asked; sub_agency is.
    log("agencies: subtier names from agency/<code>/sub_agency")
    subtier_names = set()
    for t in toptier:
        if not t.get("toptier_code"):
            continue
        for fy in fiscal_years:
            try:
                got = _subtier_names_from_sub_agency(http, t["toptier_code"], fy)
            except RuntimeError as e:  # one agency's page failing every try (seen 2026-12-19: 247, FY2026)
                gaps.append("agency %s sub_agency FY%d skipped: %s" % (t["toptier_code"], fy, e))
                log("  skipped agency %s FY%d: %s" % (t["toptier_code"], fy, e))
                continue
            subtier_names.update(name for name, _code in got)

    log("agencies: sweep of both agency autocompletes (every agency the view holds)")
    complete_kinds = sweep_agencies(http, rows, seen_as, gaps)

    known_sub = {(r["subtier_name"] or "").lower() for r in rows.values()}
    missing = sorted(n for n in subtier_names if n.lower() not in known_sub)
    log("agencies: %d subtier names, %d not yet matched; querying those" % (len(subtier_names), len(missing)))
    for n in missing:
        query(n)

    # Sub-tier codes. The agency autocomplete rows have no code; the agency-office autocompletes do, with the top
    # tier. Codes are kept per (top-tier code, upper-case sub-tier name): live's agency autocomplete merges sub-tiers
    # of one top tier whose names differ only in case (upstream mv_agency_autocomplete: group by upper(subtier_name)),
    # but never across top tiers, so a name two top tiers share (an Office of Inspector General) is no reason to
    # leave a row without its code.
    log("agencies: subtier codes from autocomplete/awarding_agency_office")
    found = []  # (toptier code, sub-tier name, sub-tier code, abbreviation)
    office_codes(http, "awarding", toptier, rows, seen_as, found, gaps)
    named = {(tc, n.upper()) for tc, n, _c, _a in found}
    funding_only = sorted({r["toptier_code"] for aid, r in rows.items() if r.get("subtier_name")
                           and (r["toptier_code"], r["subtier_name"].upper()) not in named
                           and "funding" in seen_as.get(aid, ())})
    if funding_only:  # sub-tiers cited only as funding agencies are not in the awarding view
        log("agencies: subtier codes from autocomplete/funding_agency_office for %d top tiers" % len(funding_only))
        office_codes(http, "funding", toptier, rows, seen_as, found, gaps, only=set(funding_only))
    if not found:
        gaps.append("the agency-office autocompletes gave no sub-tier codes")
    codes_by_top, abbrs, code_by_name, code_sources = {}, {}, {}, {}
    for tc, n, c, ab in found:
        codes_by_top.setdefault(tc, {}).setdefault(n.upper(), set()).add(c)
        abbrs.setdefault((tc, n.upper(), c), set()).add(ab)
        code_by_name.setdefault(n, set()).add(c)
        code_sources.setdefault(n, set()).add("agency_office autocomplete")

    log("agencies: %d award detail lookups to confirm code<->id" % len(award_ids))
    award_checks = []
    for aid in award_ids:
        data = http.get("/api/v2/awards/%s/" % urllib.parse.quote(aid, safe=""))
        if not data:
            award_checks.append({"generated_award_id": aid, "error": "no answer"})
            continue
        chk = {"generated_award_id": aid}
        for role in ("awarding_agency", "funding_agency"):
            a = data.get(role) or {}
            sub = a.get("subtier_agency") or {}
            top = a.get("toptier_agency") or {}
            chk[role] = {"id": a.get("id"), "toptier_code": top.get("code"), "toptier_name": top.get("name"),
                         "subtier_code": sub.get("code"), "subtier_name": sub.get("name")}
            if sub.get("name") and sub.get("code") and top.get("code"):
                codes_by_top.setdefault(str(top["code"]), {}).setdefault(sub["name"].upper(), set()).add(
                    str(sub["code"]))
                code_by_name.setdefault(sub["name"], set()).add(str(sub["code"]))
                code_sources.setdefault(sub["name"], set()).add("award detail")
        award_checks.append(chk)

    # Attach a code to a row only when its top tier knows exactly one code for the row's name and every
    # abbreviation the office answers gave for it is the row's (live shows the abbreviation as the row's code).
    ambiguous_codes, abbreviation_clash = {}, {}
    for r in rows.values():
        if r.get("subtier_code") or not r.get("subtier_name"):
            continue
        codes = codes_by_top.get(r["toptier_code"], {}).get(r["subtier_name"].upper())
        label = "%s %s" % (r["toptier_code"], r["subtier_name"])
        if codes and len(codes) == 1:
            c = next(iter(codes))
            seen = abbrs.get((r["toptier_code"], r["subtier_name"].upper(), c), set())
            if seen and seen != {r.get("subtier_abbreviation")}:
                abbreviation_clash[label] = {"code": c, "row": r.get("subtier_abbreviation"),
                                             "office_autocomplete": sorted(str(x) for x in seen)}
                continue
            r["subtier_code"] = c
        elif codes:
            ambiguous_codes[label] = sorted(codes)

    log("agencies: top-tier table ids from bulk_download/list_agencies")
    table_ids = toptier_table_ids(http, gaps)
    name_clash = sorted(c for c, (_tid, n) in table_ids.items()
                        if any(r["toptier_code"] == c and r["toptier_name"] != n for r in rows.values()))
    for c in name_clash:  # the lists and the autocomplete disagree on the name: the id is not proven for these rows
        gaps.append("list_agencies: toptier code %s named %r there, otherwise in the autocomplete" % (c, table_ids[c][1]))
        table_ids.pop(c)

    out_rows = []
    for aid in sorted(rows):
        r = dict(rows[aid])
        r["toptier_agency_id"] = (table_ids.get(r["toptier_code"]) or (None,))[0]
        r["seen_as"] = sorted(seen_as.get(aid, ()))
        out_rows.append(r)
    id_checks = [table_ids.get(code, (None,))[0] == want for code, _name, want in KNOWN_TOPTIER_TABLE_IDS]

    by_name, by_code = {}, {}
    for r in out_rows:
        if r["subtier_name"]:
            by_name.setdefault(r["subtier_name"], []).append(r["id"])
        if r["subtier_code"]:
            by_code.setdefault(r["subtier_code"], []).append(r["id"])
    dup_names = {n: ids for n, ids in by_name.items() if len(ids) > 1}
    dup_codes = {c: ids for c, ids in by_code.items() if len(ids) > 1}

    without_code = [r["id"] for r in out_rows if not r["subtier_code"]]
    unmatched = sorted(n for n in subtier_names if n not in by_name)  # names from sub_agency
    if without_code:
        gaps.append("%d of %d agency rows have no subtier code; match bulk rows to ids by subtier name"
                    % (len(without_code), len(out_rows)))
    if unmatched:
        gaps.append("%d subtier names from agency/<code>/sub_agency have no autocomplete id: %s"
                    % (len(unmatched), "; ".join(unmatched[:40]) + (" ..." if len(unmatched) > 40 else "")))
    if dup_names:
        gaps.append("%d subtier names map to more than one id (see agencies.json duplicate_names)" % len(dup_names))
    if ambiguous_codes:
        gaps.append("%d subtier names have several candidate codes in their top tier (see ambiguous_codes)"
                    % len(ambiguous_codes))
    if abbreviation_clash:
        gaps.append("%d subtier rows left without a code: the office autocomplete gives another abbreviation (see "
                    "abbreviation_clash)" % len(abbreviation_clash))

    return {
        # The copy answers the agency autocompletes only from a complete sweep of that kind (server.py).
        "complete": bool(complete_kinds),
        "complete_kinds": complete_kinds,
        # The server answers the sub-agency categories only while this is true: every known top-tier table id
        # matched (KNOWN_TOPTIER_TABLE_IDS). Missing or false (an older file): those categories pass.
        "toptier_ids_verified": bool(table_ids) and all(id_checks),
        "toptier_agency_ids": {c: tid for c, (tid, _n) in sorted(table_ids.items())},
        "rows": out_rows,
        "id_by_subtier_name": {n: ids[0] if len(ids) == 1 else ids for n, ids in sorted(by_name.items())},
        "id_by_subtier_code": {c: ids[0] if len(ids) == 1 else ids for c, ids in sorted(by_code.items())},
        # Every code known for a name in any top tier (older servers read this) and, per top-tier code, the codes
        # known for each upper-case sub-tier name (the server's proof that a row's name has one code).
        "subtier_code_by_name": {n: sorted(c) for n, c in sorted(code_by_name.items())},
        "subtier_codes_by_toptier": {tc: {n: sorted(c) for n, c in sorted(m.items())}
                                     for tc, m in sorted(codes_by_top.items())},
        "subtier_code_sources": {n: sorted(s) for n, s in sorted(code_sources.items())},
        "duplicate_names": dup_names,
        "duplicate_codes": dup_codes,
        "ambiguous_codes": ambiguous_codes,
        "abbreviation_clash": abbreviation_clash,
        "unmatched_subtier_names": unmatched,
        "award_checks": award_checks,
    }


# --------------------------------------------------------------------------
# Sub-tier codes that share a name in their top tier (FAS 4730 / 4732 / 4735)
#
# Live's agency autocomplete merges same-named sub-tiers of a top tier into one row (mv_agency_autocomplete groups by
# upper(subtier_name)), so the sweep cannot say which agency id and abbreviation live shows for each such code. Live
# itself keeps them apart: references Agency.subtier_agency is a one-to-one key to SubtierAgency, so every sub-tier
# code has its own agency row. The sub-agency categories (spending_by_agency_types.py) name a code from that row
# (id = the code's Agency id, code = SubtierAgency.abbreviation, name = SubtierAgency.name, agency_id =
# Agency.toptier_agency_id), and award detail (awards/v2/data_layer/orm.py fetch_agency_details) shows the same row for
# an award's awarding agency: id, toptier_agency {name, code, abbreviation} and subtier_agency {name, code,
# abbreviation}. So one award whose awarding sub-tier code is the code proves its id, name and abbreviation; the
# top tier's table id comes from list_agencies (toptier_agency_ids). The same row names the code as a funding
# sub-agency too.

# One recent award per code from the copy: the awards table holds each award's latest transaction (load.py), whose
# awarding sub-tier is the award's awarding agency in live too.
SHARED_PICK_SQL = ("SELECT awarding_sub_agency_code, arg_max(contract_award_unique_key, "
                   "(action_date, contract_award_unique_key)) FROM awards WHERE awarding_sub_agency_code IN ({}) "
                   "AND contract_award_unique_key IS NOT NULL GROUP BY 1")
# Run in the copy's container (docker exec): its DuckDB, its data folder, read-only. Codes on stdin, JSON out.
_PICK_SCRIPT = ("import json,os,sys,duckdb\n"
                "codes=json.load(sys.stdin)\n"
                "d=os.environ.get('USASPENDING_COPY_DIR','/data')\n"
                "m=json.load(open(os.path.join(d,'manifest.json')))\n"
                "con=duckdb.connect(os.path.join(d,m['base'],'copy.duckdb'),read_only=True,"
                "config={'threads':1,'memory_limit':'1GB'})\n"
                "con.execute('SET enable_progress_bar=false')\n"
                "sql=%r\n"
                "print(json.dumps(dict(con.execute(sql.format(','.join('?'*len(codes))),codes).fetchall())))\n")


def shared_name_codes(agencies):
    """{code: (toptier code, upper-case sub-tier name)} for every code whose name has several codes in its top tier
    (subtier_codes_by_toptier)."""
    out = {}
    for tc, names in sorted((agencies.get("subtier_codes_by_toptier") or {}).items()):
        for name, codes in sorted((names or {}).items()):
            if isinstance(codes, list) and len(codes) > 1:
                for c in codes:
                    out[str(c)] = (tc, name)
    return out


def pick_shared_awards(codes, copy_db=None, container=None, awards_file=None):
    """{code: generated award id} of a recent award per code whose awarding sub-tier code it is, from the copy: its
    DuckDB file (copy_db; needs the duckdb module, so run in the copy's image), the running copy container (docker
    exec into it), or a JSON file {code: award id}. Asks nothing of USAspending. RuntimeError when it cannot read."""
    codes = sorted(codes)
    if awards_file:
        with open(awards_file) as f:
            got = json.load(f)
        return {str(c): str(a) for c, a in got.items() if str(c) in codes and a}
    if not codes:
        return {}
    if copy_db:
        import duckdb  # only here: the rest of this script is stdlib only
        con = duckdb.connect(copy_db, read_only=True, config={"threads": 1, "memory_limit": "1GB"})
        try:
            rows = con.execute(SHARED_PICK_SQL.format(",".join("?" * len(codes))), codes).fetchall()
        finally:
            con.close()
        return {str(c): a for c, a in rows if a}
    if container:
        r = subprocess.run(["docker", "exec", "-i", container, "python3", "-c", _PICK_SCRIPT % SHARED_PICK_SQL],
                           input=json.dumps(codes).encode(), capture_output=True, timeout=1800)
        if r.returncode != 0:
            raise RuntimeError("docker exec into %s failed (exit %d): %s"
                               % (container, r.returncode, r.stderr.decode("utf-8", "replace")[-300:]))
        # the JSON is the last line; anything before it (a progress bar on an older image) is ignored
        out = r.stdout.decode("utf-8", "replace").replace("\r", "\n").strip().splitlines()
        return {str(c): a for c, a in json.loads(out[-1] if out else "{}").items() if a}
    raise RuntimeError("no copy given")


def prove_shared_codes(http, agencies, picks, gaps):
    """Add agencies["shared_name_codes"] {code: {id, subtier_name, subtier_abbreviation, toptier_code, toptier_name,
    toptier_abbreviation, toptier_agency_id, award, source}} for each shared-name code whose award detail (one GET per
    code, cached in _cache) shows that code as the award's awarding sub-tier, under the expected top tier and name,
    with an integer id; and agencies["shared_name_unproven"] {code: why} for the rest. A code is left unproven when
    two codes come out with one id (live's one-to-one key says that cannot be right), or the id is another code's
    agency row, or the top tier's table id is unknown. Returns the number of requests' worth of codes asked."""
    shared = shared_name_codes(agencies)
    table_ids = agencies.get("toptier_agency_ids") or {}
    row_code = {r.get("id"): r.get("subtier_code") for r in agencies.get("rows") or () if r.get("id") is not None}
    proven, why, asked = {}, {}, 0
    for code, (tc, name) in sorted(shared.items()):
        aid = picks.get(code)
        if not aid:
            why[code] = "no award in the copy has this awarding sub-tier code"
            continue
        asked += 1
        data = http.get("/api/v2/awards/%s/" % urllib.parse.quote(aid, safe=""))
        a = (data or {}).get("awarding_agency") or {}
        sub, top = a.get("subtier_agency") or {}, a.get("toptier_agency") or {}
        rid, tid = a.get("id"), table_ids.get(tc)
        if not data:
            why[code] = "award %s: no answer" % aid
        elif str(sub.get("code")) != code or str(top.get("code")) != tc:
            why[code] = "award %s: awarding sub-tier %s of top tier %s, not %s of %s" % (
                aid, sub.get("code"), top.get("code"), code, tc)
        elif str(sub.get("name") or "").upper() != name or not top.get("name"):
            why[code] = "award %s: sub-tier name %r, not %r" % (aid, sub.get("name"), name)
        elif not isinstance(rid, int) or isinstance(rid, bool):
            why[code] = "award %s: no agency id" % aid
        elif not isinstance(tid, int) or isinstance(tid, bool):
            why[code] = "top tier %s: table id unknown (list_agencies)" % tc
        elif row_code.get(rid) not in (None, code):
            why[code] = "award %s: id %d is the agency row of code %s" % (aid, rid, row_code.get(rid))
        else:
            proven[code] = {"id": rid, "subtier_name": sub.get("name"), "subtier_abbreviation": sub.get("abbreviation"),
                            "toptier_code": tc, "toptier_name": top.get("name"),
                            "toptier_abbreviation": top.get("abbreviation"), "toptier_agency_id": tid,
                            "award": aid, "source": "award detail"}
    by_id = {}
    for code, p in proven.items():
        by_id.setdefault(p["id"], []).append(code)
    for rid, codes in by_id.items():
        if len(codes) > 1:
            for c in codes:
                why[c] = "id %d came out for codes %s" % (rid, ", ".join(sorted(codes)))
                proven.pop(c)
    agencies["shared_name_codes"] = dict(sorted(proven.items()))
    agencies["shared_name_unproven"] = dict(sorted(why.items()))
    if why:
        gaps.append("%d of %d shared-name sub-tier codes not proven (see agencies.json shared_name_unproven)"
                    % (len(why), len(shared)))
    log("agencies: %d of %d shared-name sub-tier codes proven by award detail (%d asked)"
        % (len(proven), len(shared), asked))
    return asked


def subtier_coverage(agencies):
    """How many sub-tier codes the copy can name in the sub-agency categories, by the rules of server.py
    _subagency_names (a code is named when one row has it, the row's top tier knows no other code for its name, no
    other row of that top tier has the same name, and the names and top-tier table id are present; or when it is a
    shared-name code whose award-detail proof holds up, ref_answers.shared_name_proofs). Returns
    {"codes_known", "codes_named", "not_named": {reason: count}, "unnamed_codes": {code: reason}}."""
    rows = {r.get("id"): r for r in agencies.get("rows") or () if r.get("id") is not None}
    by_top = agencies.get("subtier_codes_by_toptier") or {}
    same_name = {}
    for r in rows.values():
        k = (r.get("toptier_code"), str(r.get("subtier_name") or "").upper())
        same_name[k] = same_name.get(k, 0) + 1
    ready = agencies.get("complete") is True and agencies.get("toptier_ids_verified") is True
    named, why, named_ids = 0, {}, {}
    for code, rid in sorted((agencies.get("id_by_subtier_code") or {}).items()):
        r = rows.get(rid) if isinstance(rid, int) and not isinstance(rid, bool) else None
        sub = (r or {}).get("subtier_name")
        tid = (r or {}).get("toptier_agency_id")
        if not ready:
            why[code] = "snapshot not complete or top-tier ids not verified"
        elif r is None or r.get("subtier_code") != code:
            why[code] = "more than one row has the code"
        elif not sub or not r.get("toptier_name") or not isinstance(tid, int) or isinstance(tid, bool):
            why[code] = "name or top-tier table id missing"
        elif (by_top.get(r.get("toptier_code")) or {}).get(sub.upper()) != [code]:
            why[code] = "the name has another code in its top tier"
        elif same_name[(r.get("toptier_code"), sub.upper())] != 1:
            why[code] = "another row of the top tier has the same name"
        else:
            named += 1
            named_ids[code] = {"id": rid}
    # Codes the office autocompletes and award checks gave that no agency row carries: a name with several codes in
    # its top tier (live's agency rows merge them, so which row id and abbreviation live shows for each code is not
    # proven: FAS 4730 / 4732 / 4735), or an abbreviation that differs. Counted as known and not named, so the
    # coverage figure does not read as complete while transactions carry such codes.
    on_rows = set(agencies.get("id_by_subtier_code") or {})
    known = set(on_rows)
    for names in by_top.values():
        for codes in (names or {}).values():
            for code in codes or ():
                if code in on_rows:
                    continue
                known.add(code)
                why.setdefault(code, "the name has several codes in its top tier" if len(codes) > 1
                               else "no agency row carries the code")
    # Shared-name codes proven by award detail (shared_name_codes): named when the proof holds up, by the rule
    # server.py uses (ref_answers.shared_name_proofs); a proof that does not is said as such.
    proven = set(agencies.get("shared_name_codes") or {})
    usable = set(_ref_answers().shared_name_proofs(agencies, rows, named_ids)) if ready else set()
    for code in sorted(proven & known):
        if code in usable:
            why.pop(code, None)
            named += 1
        elif why.get(code) == "the name has several codes in its top tier":
            why[code] = "the name has several codes in its top tier (award-detail proof not usable)"
    reasons = {}
    for w in why.values():
        reasons[w] = reasons.get(w, 0) + 1
    return {"codes_known": len(known), "codes_named": named, "codes_proven_shared_name": len(proven & known),
            "not_named": dict(sorted(reasons.items())), "unnamed_codes": why}


def verify_agencies(agencies):
    results = []
    for name, top_code, is_top, want in KNOWN_IDS:
        hits = [r for r in agencies["rows"] if r["id"] == want]
        r = hits[0] if hits else None
        ok = bool(r) and (r["subtier_name"] == name) and (r["toptier_code"] == top_code) \
            and (bool(r["toptier_flag"]) == is_top)
        results.append({"fact": "%s -> id %d (toptier %s%s)" % (name, want, top_code, ", toptier row" if is_top else ""),
                        "ok": ok, "found": r})
    ids = agencies.get("toptier_agency_ids") or {}
    for code, name, want in KNOWN_TOPTIER_TABLE_IDS:
        results.append({"fact": "%s (%s) -> top-tier table id %d" % (name, code, want), "ok": ids.get(code) == want,
                        "found": ids.get(code)})
    for chk in agencies["award_checks"]:
        a = chk.get("awarding_agency") or {}
        if chk["generated_award_id"] == DEFAULT_AWARD_IDS[0]:
            ok = a.get("id") == 1188 and str(a.get("subtier_code")) == "2100"
            results.append({"fact": "award %s: awarding id 1188, subtier code 2100" % chk["generated_award_id"],
                            "ok": ok, "found": a})
    return results


# --------------------------------------------------------------------------
# NAICS

def snap_naics(http, gaps):
    out = {}

    def add(node, parent):
        code = str(node.get("naics"))
        out[code] = {
            "code": code,
            "description": node.get("naics_description"),
            "year_retired": node.get("year_retired"),
            "parent": parent,
            "count": node.get("count"),
        }

    top = http.get("/api/v2/references/naics/")
    level2 = (top or {}).get("results", []) or []
    for n in level2:
        add(n, None)
    log("naics: %d top-level codes" % len(level2))

    def expand(code):
        data = http.get("/api/v2/references/naics/%s/" % urllib.parse.quote(code))
        if data is None:
            gaps.append("naics %s: no answer" % code)
            return []
        res = data.get("results", []) or []
        node = res[0] if res else {}
        if node and str(node.get("naics")) == code:
            # refresh description/year_retired from the detail answer
            out[code].update({"description": node.get("naics_description") or out[code]["description"],
                              "year_retired": node.get("year_retired", out[code]["year_retired"])})
        kids = node.get("children") or []
        for k in kids:
            add(k, code)
        return [str(k.get("naics")) for k in kids]

    for n in level2:
        code = str(n.get("naics"))
        for c4 in expand(code):
            if len(c4) < 6 and (out[c4].get("count") or 0) > 0:
                expand(c4)

    rows = sorted(out.values(), key=lambda r: r["code"])
    for r in rows:
        r["level"] = len(r["code"]) if r["code"].isdigit() else None
    return rows


# --------------------------------------------------------------------------
# PSC

PSC_TREE = "/api/v2/references/filter_tree/psc/"
PSC_AC_PATH = "/api/v2/autocomplete/psc/"
RD = "Research and Development"
# Description searches live answers during the run (500 rows each): the 30-minute speed check's PSC words (its
# codes R425, 7030 and 6515 are code lookups) and compare_live.py's. Their answers give the table order the copy
# needs to answer them, and the copy answers exactly these texts from them even while the table is incomplete.
PSC_SWEEP = ("IT", "professional", "D3", "medical", "construction", "R4", "guard", "software", "Y1", "maintenance",
             "engineering", "J0", "aircraft", "training", "S2", "fuel", "research", "AJ", "telecommunications",
             "furniture", "consulting", "cyber")
PSC_RD_TEXTS = ("RESEARCH AND DEVELOPMENT",)


def _psc_walk(h, gaps, out, group):
    """Add one top-level group's nodes to out (key -> tree row), asking each node with unlisted children again
    (?depth=-1). Service comes whole in one answer; R&D lists its 2-character rows, each then asked (21)."""

    def path_for(ancestors, ident):
        parts = list(ancestors) + [ident]
        return PSC_TREE + "".join(urllib.parse.quote(str(p), safe="") + "/" for p in parts)

    def visit(node, ancestors):
        ident = str(node.get("id"))
        anc = node.get("ancestors")
        anc = list(anc) if isinstance(anc, list) else list(ancestors)
        children = node.get("children")
        count = node.get("count") or 0
        if children is None and count > 0:
            data = h.get(path_for(anc, ident) + "?depth=-1")
            if data is None:
                gaps.append("psc %s: no answer" % "/".join(anc + [ident]))
                children = []
            else:
                res = data.get("results")
                # The answer lists this node's children (or the node itself with children).
                if isinstance(res, list) and len(res) == 1 and str(res[0].get("id")) == ident and res[0].get("children") is not None:
                    children = res[0]["children"]
                else:
                    children = res or []
        out_key = ident if ident not in out else "/".join(anc + [ident])
        out[out_key] = {"code": ident, "description": node.get("description"), "ancestors": anc, "level": len(anc),
                        "is_leaf": not children, "count": count}
        for c in children or []:
            visit(c, anc + [ident])

    visit(group, [])


def _psc_products(h, gaps):
    """The Product group's rows (2-digit groups and 4-digit codes). Its own answer is empty at any depth below the
    group: psc_filter_tree.tier_1_search keeps only codes equal to a child's id minus its last character ("1" for
    "10"), which no 2-digit group is. A whole-tree search (?depth=-1&filter=X) does list product codes containing X
    under their groups (tier 3 -> tier 2 -> top level), and every product code contains its own first digit, so ten
    searches (0-9) list them all; the group count checks it. Returns (rows, ok)."""
    found, ok = {}, True
    for d in "0123456789":
        data = h.get(PSC_TREE + "?" + urllib.parse.urlencode({"depth": -1, "filter": d}))
        res = data.get("results") if isinstance(data, dict) else None
        if not isinstance(res, list):
            gaps.append("psc Product: search %r gave no answer" % d)
            ok = False
            continue
        stack = list(res)
        while stack:
            n = stack.pop()
            if not isinstance(n, dict):
                continue
            stack.extend(n.get("children") or [])
            ident, anc = str(n.get("id")), n.get("ancestors")
            if not (isinstance(anc, list) and anc[:1] == ["Product"] and ident.isascii() and ident.isdigit()):
                continue
            row = {"code": ident, "description": n.get("description"), "ancestors": list(anc), "level": len(anc),
                   "count": n.get("count") or 0}
            prev = found.get(ident)
            if prev is not None and (prev["description"], prev["ancestors"]) != (row["description"], row["ancestors"]):
                gaps.append("psc Product: %s answered two ways" % ident)
                ok = False
            found[ident] = row
    for code, r in found.items():
        r["is_leaf"] = len(code) == 4 or not any(len(c) == 4 and c.startswith(code) for c in found)
    return sorted(found.values(), key=lambda r: r["code"]), ok


def _psc_tree_table(rows):
    """{code: description} of the table rows the tree shows. R&D's tier-2 nodes are its A??0 rows shown under their
    first three characters (tier_2_search: id = code[:3]); every other node is its own row."""
    table, clash = {}, []
    for r in rows:
        anc, code, desc = r.get("ancestors") or [], str(r.get("code")), r.get("description")
        if not anc or not isinstance(desc, str):
            continue
        if anc[0] == RD and len(code) == 3:
            code += "0"
        if code in table and table[code] != desc:
            clash.append(code)
        table[code] = desc
    return table, clash


def _common_prefix(a, b):
    n = 0
    for x, y in zip(a.upper(), b.upper()):
        if x != y:
            break
        n += 1
    return a[:n].rstrip(" ;:,(-/&").strip()


def _psc_rd_texts(table):
    """Description searches that should list R&D's hidden rows ("A" and the 3-character rows): each 2-character
    group's description, then per 3-character group the start its first two codes share (AJ11 / AJ12 -> "GENERAL
    SCIENCE AND TECHNOLOGY R&D SERVICES; GENERAL SCIENCE AND TECHNOLOGY"), its A??0 row's description and its
    first code's description up to the last ";", "(" or ":", then PSC_RD_TEXTS. Texts already asked are skipped. Each comes with the 3-character group it is for (None: any)."""
    out = [(None, table[c]) for c in sorted(table) if len(c) == 2 and c[0] == "A"]
    for g in sorted({c[:3] for c in table if len(c) == 4 and c[0] == "A"}):
        if g + "1" in table and g + "2" in table:
            p = _common_prefix(table[g + "1"], table[g + "2"])
            if len(p) >= 6:
                out.append((g, p))
        if g + "0" in table:
            out.append((g, table[g + "0"]))
        first = next((table[g + s] for s in "123456789" if g + s in table), "")
        cut = max(first.rfind(ch) for ch in ";(:")
        if cut >= 6:
            out.append((g, first[:cut].rstrip(" ;:,(-/&").strip()))
    return out + [(None, t) for t in PSC_RD_TEXTS]


def _psc_groups(table, counts):
    """Per top-level group: its count, the rows known, and complete (equal). Codes no group counts are listed."""
    ra = _ref_answers()
    out = {g: {"count": counts.get(g), "known": 0} for g in ra.PSC_GROUPS}
    ungrouped = sorted(c for c in table if ra.psc_group(c) is None)
    for c in table:
        g = ra.psc_group(c)
        if g:
            out[g]["known"] += 1
    for g, v in out.items():
        v["complete"] = isinstance(v["count"], int) and v["count"] == v["known"]
    return out, ungrouped


def _psc_order(table, answers, ra):
    """(codes in an order every answer keeps, edges between their positions, consistent). Edges: rows consecutive in
    an answer; and for an answer that filled its page (500), its last row before every other known row whose
    description contains the text (live kept the first 500 matches of its scan, so the others come later)."""
    succ, ok = {}, True
    for text, res in answers.items():
        seq = [r["product_or_service_code"] for r in res]
        if len(set(seq)) != len(seq):
            return sorted(table), [], False
        pairs = list(zip(seq, seq[1:]))
        if len(res) >= AC_LIMIT:
            up, inside = text.upper(), set(seq)
            for code, desc in table.items():
                if code in inside:
                    continue
                try:
                    if ra.icontains(up, desc):
                        pairs.append((seq[-1], code))
                except ra.Pass:
                    pass  # case rules differ for this non-ASCII description: no edge
        for a, b in pairs:
            succ.setdefault(a, set()).add(b)
    import heapq
    indeg = {c: 0 for c in table}
    for a, bs in succ.items():
        for b in bs:
            indeg[b] += 1
    ready = [c for c, n in indeg.items() if n == 0]
    heapq.heapify(ready)
    order = []
    while ready:
        c = heapq.heappop(ready)
        order.append(c)
        for b in succ.get(c, ()):
            indeg[b] -= 1
            if indeg[b] == 0:
                heapq.heappush(ready, b)
    if len(order) != len(table):
        return sorted(table), [], False
    pos = {c: i for i, c in enumerate(order)}
    edges = sorted([pos[a], pos[b]] for a, bs in succ.items() for b in bs)
    return order, edges, ok


def snap_psc(http, out, gaps):
    """psc.json: the PSC filter tree ("rows", as before) and "table", live's whole PSC table as the autocomplete
    sees it (server.py autocomplete_psc and award_detail.psc_hierarchy; ref_answers.psc_answer has the rules).

    Requests: the tree's top level (1), Service whole (1), R&D (1) and its 2-character groups (21), the Product
    group by ten whole-tree searches (10): 34. Then one autocomplete search per PSC_SWEEP text (22), and while R&D's
    1- and 3-character rows (no tree answer lists them) are not all found, the searches of _psc_rd_texts (stopping
    as soon as the group's count is matched; at most about 300). Asked anew each run (a one-day cache only lets a
    stopped run resume); refresh weekly."""
    ra = _ref_answers()
    h = _dated_http(http, "psc")
    try:
        fetched_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        top = h.get(PSC_TREE)
        groups = {str(g.get("id")): g for g in (top or {}).get("results", []) or [] if isinstance(g, dict)}
        log("psc: %d top-level groups" % len(groups))
        tree = {}
        for gid in (RD, "Service"):
            if gid in groups:
                _psc_walk(h, gaps, tree, groups[gid])
                log("psc: %s done, %d nodes so far" % (gid, len(tree)))
            else:
                gaps.append("psc: no %s group" % gid)
        products_ok = False
        if "Product" in groups:
            g = groups["Product"]
            prod, products_ok = _psc_products(h, gaps)
            tree["Product"] = {"code": "Product", "description": g.get("description"), "ancestors": [], "level": 0,
                               "is_leaf": not prod, "count": g.get("count") or 0}
            for r in prod:
                tree["Product/" + r["code"]] = r
            log("psc: Product done, %d rows" % len(prod))
        else:
            gaps.append("psc: no Product group")
        rows = sorted(tree.values(), key=lambda r: (r["ancestors"], r["code"]))
        counts = {gid: g.get("count") for gid, g in groups.items()}

        table, clash = _psc_tree_table(rows)
        consistent = not clash
        if clash:
            gaps.append("psc: the tree shows %s with two descriptions" % ", ".join(clash[:10]))
        tree_codes = set(table)
        answers = {}

        def ask(text):
            data = h.post(PSC_AC_PATH, {"search_text": text, "limit": AC_LIMIT})
            res = data.get("results") if isinstance(data, dict) else None
            if not isinstance(res, list) or not all(
                    isinstance(r, dict) and isinstance(r.get("product_or_service_code"), str)
                    and isinstance(r.get("psc_description"), str) for r in res):
                gaps.append("psc: autocomplete %r gave no answer" % text)
                return False
            res = [{"product_or_service_code": r["product_or_service_code"], "psc_description": r["psc_description"]}
                   for r in res]
            answers[text] = res
            clash = False
            for r in res:
                code, desc = r["product_or_service_code"], r["psc_description"]
                if code in table and table[code] != desc:
                    gaps.append("psc: %s is %r in the tree, %r in the autocomplete" % (code, table[code], desc))
                    clash = True
                else:
                    table[code] = desc
            return None if clash else True

        for text in PSC_SWEEP:
            if ask(text) is None:
                consistent = False
        info, _ = _psc_groups(table, counts)
        if info[RD]["count"] and not info[RD]["complete"] and consistent:
            asked = set(t.upper() for t in answers)
            for group, text in _psc_rd_texts(table):
                info, _ = _psc_groups(table, counts)
                if info[RD]["complete"] or info[RD]["known"] > (info[RD]["count"] or 0):
                    break
                text = text.strip()
                if not text or not text.isascii() or text.upper() in asked or (group and group in table):
                    continue
                asked.add(text.upper())
                if ask(text) is None:
                    consistent = False
                    break
        info, ungrouped = _psc_groups(table, counts)
        for g, v in info.items():
            if isinstance(v["count"], int) and v["known"] > v["count"]:
                consistent = False
                gaps.append("psc: %s lists %d rows, more than its count %d" % (g, v["known"], v["count"]))
            elif not v["complete"]:
                gaps.append("psc: %s: %s of %s rows found%s" % (
                    g, v["known"], v["count"], " (its 1- and 3-character rows are in no tree answer)" if g == RD
                    else ""))
        if ungrouped:
            gaps.append("psc: rows no group counts: %s" % ", ".join(ungrouped[:10]))
        complete = all(v["complete"] for v in info.values()) and not ungrouped and products_ok

        order, edges, ordered = _psc_order(table, answers, ra)
        consistent = consistent and ordered
        if not ordered:
            gaps.append("psc: live's answers fit no single table order (the table changed during the run?)")
        pos = {c: i for i, c in enumerate(order)}
        index = {}
        for text, res in answers.items():
            entry = {"rows": [pos[r["product_or_service_code"]] for r in res], "cut": len(res) >= AC_LIMIT}
            if index.setdefault(text.upper(), entry) != entry:
                consistent = False
                gaps.append("psc: two answers for %r differ" % text)
        snap = {"checked_at": fetched_at, "complete": complete, "consistent": consistent, "groups": info,
                "hidden_rows": sorted(set(table) - tree_codes),
                "rows": [{"product_or_service_code": c, "psc_description": table[c]} for c in order],
                "edges": edges, "answers": index}
        # Every live answer recomputed by the copy's own rule (no replay) must match it exactly.
        checked, passed, wrong = 0, 0, []
        if complete and consistent:
            test = dict(snap)
            for text, res in answers.items():
                try:
                    got = ra.psc_answer(test, text, AC_LIMIT, replay=False)["results"]
                except ra.Pass:
                    passed += 1
                    continue
                checked += 1
                if got != res:
                    wrong.append(text)
                    gaps.append("psc: the copy's rule differs from live's answer for %r" % text)
        snap.update(verified=consistent and not wrong and bool(answers) and (checked > 0 or not complete),
                    answers_checked=checked, answers_passed=passed, answers_wrong=wrong)
        log("psc: %d table rows (%s), %d order edges, %d answers%s" % (
            len(order), ", ".join("%s %s/%s" % (g, v["known"], v["count"]) for g, v in info.items()), len(edges),
            len(answers), "; %d recomputed (%d differ)" % (checked, len(wrong)) if complete else ""))
        write_json(out, "psc_answers.json", answers)  # live's answers (the server never reads it)
        return {"fetched_at": fetched_at, "rows": rows, "table": snap, "requests": h.requests}
    finally:
        _done(http, h)


# --------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", required=True, help="output directory")
    ap.add_argument("--fiscal-years", default=None,
                    help="comma list for agency/{code}/sub_agency fallback (default: last three FYs)")
    ap.add_argument("--award-ids", default=",".join(DEFAULT_AWARD_IDS),
                    help="generated award ids to read for subtier code checks (comma list)")
    ap.add_argument("--only", default="toptier,agencies,naics,psc",
                    help="parts to run (comma list of toptier,agencies,shared_codes,naics,psc,filec,cfda,glossary; "
                 "shared_codes proves the shared-name sub-tier codes of the agencies.json already in --out)")
    ap.add_argument("--cfda-resume", action="store_true",
                    help="with --only cfda: a full sweep reuses today's cached answers (to finish a run that stopped "
                         "on a 403); by default a full sweep asks everything anew")
    ap.add_argument("--cfda-titles", action="store_true",
                    help="with --only cfda: also sweep title searches in depth, to find program numbers with letters "
                         "(93.AA1) that no number search can list; thousands of requests (see the README)")
    ap.add_argument("--cfda-full", action="store_true",
                    help="with --only cfda: always sweep in full (default: a spot check within %d days of the last "
                         "full sweep)" % CFDA_FULL_DAYS)
    ap.add_argument("--max-requests", type=int, default=None, help="stop after this many network requests")
    ap.add_argument("--copy-container", help="shared-name codes: pick each code's award from the running copy "
                                             "(docker exec into this container; reads its DuckDB, asks nothing live)")
    ap.add_argument("--copy-db", help="shared-name codes: pick awards from this copy.duckdb (needs the duckdb module)")
    ap.add_argument("--shared-code-awards", help="shared-name codes: a JSON file {code: generated award id}")
    args = ap.parse_args(argv)

    out = os.path.abspath(args.out)
    os.makedirs(out, exist_ok=True)
    http = Http(os.path.join(out, "_cache"), args.max_requests)
    today = dt.date.today()
    cur_fy = today.year + (1 if today.month >= 10 else 0)
    fys = [int(x) for x in args.fiscal_years.split(",")] if args.fiscal_years else [cur_fy, cur_fy - 1, cur_fy - 2]
    award_ids = [x.strip() for x in args.award_ids.split(",") if x.strip()]
    parts = {p.strip() for p in args.only.split(",")}

    started = dt.datetime.now(dt.timezone.utc)
    gaps, counts, checks, files = [], {}, [], {}
    subtier_cov = None
    status = "complete"
    try:
        toptier = None
        if parts & {"toptier", "agencies"}:
            log("toptier agencies")
            toptier = snap_toptier(http, out)
            files["toptier_agencies"] = write_json(out, "toptier_agencies.json", toptier)
            counts["toptier_agencies"] = len(toptier)
        agencies = None
        if "agencies" in parts:
            agencies = snap_agencies(http, toptier, fys, award_ids, gaps)
        elif "shared_codes" in parts:
            with open(os.path.join(out, "agencies.json")) as f:
                agencies = json.load(f)
        copy_given = args.copy_container or args.copy_db or args.shared_code_awards
        if agencies is not None:
            codes = shared_name_codes(agencies)
            if not codes:
                pass
            elif not copy_given:
                gaps.append("%d shared-name sub-tier codes not proven: give --copy-container, --copy-db or "
                            "--shared-code-awards" % len(codes))
            else:
                try:
                    picks = pick_shared_awards(codes, args.copy_db, args.copy_container, args.shared_code_awards)
                except (RuntimeError, OSError, ValueError) as e:
                    gaps.append("shared-name sub-tier codes not proven: the copy could not be read (%s)" % e)
                else:
                    prove_shared_codes(http, agencies, picks, gaps)
        if agencies is not None:
            files["agencies"] = write_json(out, "agencies.json", agencies)
            counts["agencies"] = len(agencies["rows"])
            counts["agencies_with_subtier_code"] = sum(1 for r in agencies["rows"] if r["subtier_code"])
            counts["agencies_with_toptier_agency_id"] = sum(1 for r in agencies["rows"] if r["toptier_agency_id"])
            cov = subtier_coverage(agencies)
            counts["subtier_codes_known"] = cov["codes_known"]
            counts["subtier_codes_named"] = cov["codes_named"]
            counts["subtier_codes_proven_shared_name"] = cov["codes_proven_shared_name"]
            subtier_cov = cov
            log("agencies: %d sub-tier codes named for the sub-agency categories, of %d codes on %d of %d rows%s"
                % (cov["codes_named"], cov["codes_known"], counts["agencies_with_subtier_code"], counts["agencies"],
                   "".join("; %d: %s" % (n, w) for w, n in cov["not_named"].items())))
            checks = verify_agencies(agencies)
            for c in checks:
                log("check %s: %s" % ("OK  " if c["ok"] else "FAIL", c["fact"]))
        if "naics" in parts:
            log("naics")
            naics = snap_naics(http, gaps)
            files["naics"] = write_json(out, "naics.json", naics)
            counts["naics"] = len(naics)
            for lvl in (2, 4, 6):
                counts["naics_level_%d" % lvl] = sum(1 for r in naics if r["level"] == lvl)
            counts["naics_retired"] = sum(1 for r in naics if r["year_retired"])
        if "psc" in parts:
            log("psc")
            psc = snap_psc(http, out, gaps)
            files["psc"] = write_json(out, "psc.json", psc)
            counts["psc_nodes"] = len(psc["rows"])
            counts["psc_leaves"] = sum(1 for r in psc["rows"] if r["is_leaf"])
            t = psc["table"]
            counts["psc_table_rows"] = len(t["rows"])
            counts["psc_requests"] = psc["requests"]
            checks.append({"fact": "psc table consistent and every live answer matched (complete: every group's "
                                   "count matched)", "ok": bool(t["verified"]),
                           "found": {**{k: t.get(k) for k in ("complete", "consistent", "answers_checked",
                                                               "answers_wrong")},
                                     "groups": {g: "%s/%s" % (v["known"], v["count"]) for g, v in t["groups"].items()}}})
            if not t["consistent"]:
                status = "failed: psc table not consistent (the copy passes PSC description searches)"
        if "filec" in parts:
            log("filec submissions")
            fsnap = snap_filec(http, out, cur_fy, gaps)
            if fsnap is None:
                status = "failed: filec submissions incomplete"
            else:
                files["filec"] = os.path.join(out, "filec_submissions.json")
                counts["filec_windows"] = len(fsnap["windows"])
                counts["filec_fiscal_years"] = len(fsnap["publish_dates"])
        for part, fn in (("cfda", lambda: snap_cfda(http, out, gaps, args.cfda_full, args.cfda_resume,
                                                    args.cfda_titles)),
                         ("glossary", lambda: snap_glossary(http, out, gaps))):
            if part in parts:
                log(part)
                ref = fn()
                files[part] = os.path.join(out, part + ".json")
                counts[part] = len(ref["rows"])
                counts[part + "_order_edges"] = len(ref.get("edges") or [])
                checks.append({"fact": "%s snapshot complete, consistent and every live answer matched" % part,
                               "ok": bool(ref.get("verified")),
                               "found": {k: ref.get(k) for k in ("complete", "consistent", "answers_checked",
                                                                  "answers_passed", "answers_wrong")}})
                if not ref.get("verified"):
                    status = "failed: %s snapshot not verified (the copy passes every %s call)" % (part, part)
                    for g in gaps:
                        if g.startswith(part + ":"):
                            log("  why: " + g[:400])
                    if not ref.get("complete"):
                        log("  why: %s.json complete is false (see the gaps above)" % part)
                    elif not ref.get("answers_checked"):
                        log("  why: no live answer could be recomputed (order unproven for all of them)")
    except Blocked as e:
        status = "stopped: " + str(e)
        print("STOPPED: " + str(e), file=sys.stderr)
    except RuntimeError as e:
        status = "failed: " + str(e)
        print("FAILED: " + str(e), file=sys.stderr)

    if http.errors:
        gaps.append("%d requests answered with a 4xx other than 403: %s" % (
            len(http.errors), "; ".join("%s %s -> %s" % (m, p, s) for m, p, s, _ in http.errors[:20])))
    snap = {
        "taken_at": started.isoformat(timespec="seconds"),
        "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "source": BASE,
        "status": status,
        "requests_made": http.requests,
        "cache_hits": http.cache_hits,
        "counts": counts,
        "known_fact_checks": checks,
        # Sub-tier codes the copy can name (server.py _subagency_names), and why the others are not; a code missing
        # here entirely (live's transactions use it, no row has it) makes its rows pass as unknown codes.
        "subtier_code_coverage": subtier_cov,
        "gaps": gaps,
        "files": {k: os.path.basename(v) for k, v in files.items()},
    }
    write_json(out, "snapshot.json", snap)
    log("%s; %d requests, %d cache hits" % (status, http.requests, http.cache_hits))
    return 0 if status == "complete" else 2


if __name__ == "__main__":
    sys.exit(main())
