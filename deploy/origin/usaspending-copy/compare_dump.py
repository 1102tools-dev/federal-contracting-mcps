#!/usr/bin/env python3
"""Ask a copy that reads USAspending's database download (USASPENDING_DUMP_DB) and live USAspending the same
questions for the eight tools the download adds; print every difference.

    compare_dump.py --copy-url http://127.0.0.1:8081          a side-by-side copy service with the download on
    compare_dump.py --copy-container NAME [--ssh HOST]         the same, through docker exec
    compare_dump.py --only search_recipients,get_recipient_profile
    compare_dump.py --list                                     print the questions and stop

The questions are compare_live.py's for these tools plus a few the download makes answerable (every subaward,
grant recipients, a DUNS for children). Every answer is compared whole, field by field (deep_diff): the download
holds USAspending's own ids, names and amounts, so nothing is excused, internal ids included.

Live USAspending is asked one request at a time, at least LIVE_GAP_SECONDS apart, at most --budget requests in all
(never more than MAX_BUDGET), with no retries. A 403 stops every further live request at once. A copy pass is not a
difference: it is listed with its reason and counted.

Exit 0: every answer the copy gave matched live. 1: at least one mismatch. 2: nothing could be compared (the copy
unreachable, or live stopped or failing before any comparison). 3: live answered 403 (stopped).

Stdlib only. Reads and prints no secrets.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

import compare_live as cl

TOOLS = ("search_recipients", "autocomplete_recipient", "get_recipient_profile", "get_recipient_children",
         "search_subawards", "get_award_subaward_count", "get_award_funding", "get_award_detail")
MAX_BUDGET = 100
LIVE_GAP_SECONDS = 2.0


class Stopped(Exception):
    """Live may not be asked again (403, or the request budget is spent)."""


class BudgetLive:
    """Live USAspending: one request at a time, at least `gap` seconds apart, at most `budget` requests, no retries;
    a 403 stops every later request."""

    def __init__(self, budget: int, gap: float = LIVE_GAP_SECONDS, base: str = cl.LIVE, timeout: float = 90,
                 opener=None, clock=time.monotonic, sleep=time.sleep):
        self.budget, self.gap, self.base, self.timeout = min(int(budget), MAX_BUDGET), max(gap, LIVE_GAP_SECONDS), \
            base, timeout
        self.used, self.stopped, self.last = 0, None, None
        self.opener = opener or urllib.request.urlopen
        self.clock, self.sleep = clock, sleep

    def __call__(self, method: str, path: str, body) -> dict:
        if self.stopped:
            raise Stopped(self.stopped)
        if self.used >= self.budget:
            raise Stopped("budget")
        if self.last is not None:
            wait = self.last + self.gap - self.clock()
            if wait > 0:
                self.sleep(wait)
        self.used += 1
        data = json.dumps(body).encode() if method == "POST" else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", "User-Agent": cl.UA})
        try:
            with self.opener(req, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 403:
                self.stopped = "403"
                raise Stopped("403") from None
            raise
        finally:
            self.last = self.clock()


def queries() -> list[dict]:
    """compare_live.py's questions for TOOLS (compared whole), then the download's own."""
    out = []
    for q in cl.queries():
        if q["tool"] not in TOOLS or q["kind"] == "freshness":
            continue
        out.append({**q, "kind": "exact"})
    w52 = "CONT_AWD_W52P1J20C0005_9700_-NONE-_-NONE-"
    extra = [
        ("search_subawards", "every subaward, newest action first", "POST", "/api/v2/subawards/",
         {"sort": "action_date", "order": "desc", "limit": 10, "page": 1}),
        ("search_subawards", "every subaward by amount", "POST", "/api/v2/subawards/",
         {"sort": "amount", "order": "desc", "limit": 10, "page": 1}),
        ("search_subawards", "W52P1J20C0005 by id asc", "POST", "/api/v2/subawards/",
         {"award_id": w52, "sort": "id", "order": "asc", "limit": 10, "page": 1}),
        ("search_recipients", "grant recipients, university", "POST", "/api/v2/recipient/",
         {"keyword": "university", "award_type": "grants", "limit": 10, "page": 1, "sort": "amount", "order": "desc"}),
        ("search_recipients", "loans, all recipients", "POST", "/api/v2/recipient/",
         {"award_type": "loans", "limit": 10, "page": 1, "sort": "amount", "order": "desc"}),
        ("search_recipients", "booz allen by duns", "POST", "/api/v2/recipient/",
         {"keyword": "booz allen", "award_type": "all", "limit": 10, "page": 1, "sort": "duns", "order": "desc"}),
        ("autocomplete_recipient", "'raytheon', 5", "POST", "/api/v2/autocomplete/recipient/",
         {"search_text": "raytheon", "limit": 5}),
        ("autocomplete_recipient", "'johns hop'", "POST", "/api/v2/autocomplete/recipient/",
         {"search_text": "johns hop", "limit": 10}),
        ("get_recipient_children", "Lockheed Martin, FY2025", "GET",
         f"/api/v2/recipient/children/{cl.PARENT_UEI}/?year=2025", None),
        ("get_recipient_profile", "Lockheed Martin parent, latest", "GET",
         f"/api/v2/recipient/{cl.PARENT_HASH}-P/?year=latest", None),
    ]
    for tool, name, method, path, body in extra:
        out.append({"name": f"{tool} {name}", "tool": tool, "kind": "exact", "method": method, "path": path,
                    "body": body})
    return out


def run(qs: list[dict], copy, live: BudgetLive, out=print) -> dict:
    """compare_live.run's loop, with whole-answer comparison and the live stop."""
    tally = {"compared": 0, "matched": 0, "mismatched": 0, "passed": 0, "copy_errors": 0, "live_errors": 0,
             "skipped": 0, "reasons": {}}
    found: dict = {}
    for q in qs:
        if live.stopped or live.used >= live.budget:
            tally["skipped"] += 1
            continue
        try:
            q2 = cl.resolve_query(q, live, found)
        except Stopped:
            tally["skipped"] += 1
            continue
        except Exception as e:  # noqa: BLE001 - reported, counted
            tally["live_errors"] += 1
            out(f"LIVE-ERROR {q['name']}: recipient lookup {type(e).__name__} {getattr(e, 'code', '')}".rstrip())
            continue
        if q2 is None:
            tally["live_errors"] += 1
            out(f"LIVE-ERROR {q['name']}: recipient lookup found no matching row; question skipped")
            continue
        try:
            got = copy(q2["method"], q2["path"], q2["body"])
        except Exception as e:  # noqa: BLE001
            tally["copy_errors"] += 1
            out(f"COPY-ERROR {q2['name']}: {type(e).__name__}")
            continue
        if "answer" not in got:
            tally["passed"] += 1
            why = str(got.get("pass"))
            tally["reasons"][why] = tally["reasons"].get(why, 0) + 1
            out(f"pass       {q2['name']}: copy declined ({why})")
            continue
        try:
            want = live(q2["method"], q2["path"], q2["body"])
        except Stopped:
            tally["skipped"] += 1
            continue
        except Exception as e:  # noqa: BLE001
            tally["live_errors"] += 1
            out(f"LIVE-ERROR {q2['name']}: {type(e).__name__} {getattr(e, 'code', '')}".rstrip())
            continue
        tally["compared"] += 1
        diffs = cl.deep_diff(want, got["answer"])
        if diffs:
            tally["mismatched"] += 1
            out(f"MISMATCH   {q2['name']} (copy data date {got.get('data_date')}):")
            for d in diffs[:20]:
                out(f"    {d}")
            if len(diffs) > 20:
                out(f"    ... {len(diffs) - 20} more")
        else:
            tally["matched"] += 1
            out(f"match      {q2['name']}")
    return tally


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--copy-url", help="the copy service's base URL (POST <url>/answer)")
    g.add_argument("--copy-container", help="ask the copy through docker exec into this container")
    p.add_argument("--ssh", metavar="HOST", help="with --copy-container: run docker exec on this host over ssh")
    p.add_argument("--only", help="comma list of tool names")
    p.add_argument("--budget", type=int, default=MAX_BUDGET, help=f"live requests at most (cap {MAX_BUDGET})")
    p.add_argument("--list", action="store_true", help="print the questions and exit")
    p.add_argument("--copy-seconds", type=float, default=60)
    args = p.parse_args(argv)
    qs = queries()
    if args.only:
        want = {t.strip() for t in args.only.split(",") if t.strip()}
        qs = [q for q in qs if q["tool"] in want]
    if args.list:
        for q in qs:
            print(json.dumps({k: q[k] for k in ("name", "method", "path", "body", "resolve") if k in q}))
        return 0
    copy = cl.Copy(args.copy_url or (None if args.copy_container else "http://127.0.0.1:8080"), args.copy_container,
                   args.copy_seconds, args.ssh)
    live = BudgetLive(args.budget)
    t0 = time.time()
    tally = run(qs, copy, live)
    print(f"summary: {len(qs)} questions, {tally['compared']} compared, {tally['matched']} matched, "
          f"{tally['mismatched']} MISMATCHED, {tally['passed']} passed, {tally['skipped']} skipped (live budget or "
          f"stop), {tally['copy_errors']} copy errors, {tally['live_errors']} live errors, {live.used} live requests, "
          f"{time.time() - t0:.0f}s")
    if tally["reasons"]:
        print("pass reasons: " + ", ".join(f"{k} {v}" for k, v in sorted(tally["reasons"].items(), key=lambda kv: -kv[1])))
    if live.stopped == "403":
        print("live answered 403: stopped")
        return 3
    if tally["mismatched"]:
        return 1
    if tally["compared"] == 0 and (tally["copy_errors"] or tally["live_errors"] or tally["skipped"]):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
