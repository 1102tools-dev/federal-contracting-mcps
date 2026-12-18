#!/usr/bin/env python3
"""Parity test: ask the copy and the live Federal Register API the same questions.

  parity.py --copy http://127.0.0.1:8080 [--from 2026-11-02 --to 2026-12-17] [--pace 2]

Questions are built the way the MCP server builds them. Prints one line per
question (MATCH, DIFF with the differing parts, or PASS with the copy's reason)
and a summary per tool. Live calls are paced (default one every 2 s).
"""
from __future__ import annotations

import argparse
import json
import time
import urllib.parse
import urllib.request

API = "https://www.federalregister.gov/api/v1"
UA = "1102tools-federal-register-copy-parity/1.0"
DEFAULT_FIELDS = [
    "title", "document_number", "publication_date", "type", "abstract",
    "agencies", "docket_ids", "regulation_id_numbers", "comment_url",
    "comments_close_on", "cfr_references", "html_url", "pdf_url",
    "citation", "dates", "effective_on", "action", "significant",
    "executive_order_number", "subtype", "signing_date", "presidential_document_number",
]
# Change during the day on federalregister.gov; a nightly copy is allowed to lag.
VOLATILE = {"page_views", "regulations_dot_gov_info", "dockets"}


def search(cond: list[tuple[str, str]], per_page=20, page=1, order="newest") -> str:
    q = list(cond) + [("fields[]", f) for f in DEFAULT_FIELDS]
    q += [("per_page", str(per_page)), ("page", str(page)), ("order", order)]
    return f"{API}/documents.json?{urllib.parse.urlencode(q)}"


def facet(name: str, cond: list[tuple[str, str]]) -> str:
    return f"{API}/documents/facets/{name}?{urllib.parse.urlencode(cond)}"


def cases(a) -> list[tuple[str, str]]:
    rng = [("conditions[publication_date][gte]", a.start), ("conditions[publication_date][lte]", a.end)]
    gsa = [("conditions[agencies][]", "general-services-administration")]
    dod = [("conditions[agencies][]", "defense-department")]
    out = [
        ("search_documents", search(gsa + rng)),
        ("search_documents", search([("conditions[type][]", "RULE")] + rng)),
        ("search_documents", search([("conditions[type][]", "RULE")] + rng, page=2)),
        ("search_documents", search([("conditions[type][]", "PRORULE"), ("conditions[type][]", "RULE")] + dod + rng, per_page=100, order="oldest")),
        ("search_documents", search([("conditions[term]", "procurement")] + rng)),
        ("search_documents", search([("conditions[term]", "small business")] + rng, order="oldest")),
        ("search_documents", search([("conditions[term]", '"information collection"')] + rng, per_page=50)),
        ("search_documents", search([("conditions[term]", "cybersecurity")] + rng, order="relevance")),
        ("search_documents", search([("conditions[cfr][title]", "48")] + rng)),
        ("search_documents", search([("conditions[cfr][title]", "48"), ("conditions[cfr][part]", "52")] + rng)),
        ("search_documents", search([("conditions[significant]", "1")] + rng)),
        ("search_documents", search([("conditions[correction]", "1")] + rng)),
        ("search_documents", search([("conditions[presidential_document_type][]", "executive_order")] + rng)),
        ("search_documents", search([("conditions[effective_date][gte]", a.end)] + gsa)),
        ("open_comment_periods", search([("conditions[type][]", t) for t in ("PRORULE", "RULE", "NOTICE")]
                                        + gsa + [("conditions[comment_date][gte]", a.end)], per_page=100, order="oldest")),
        ("search_documents", f"{API}/documents.json?per_page=1&order=newest&fields%5B%5D=publication_date"),
        ("get_facet_counts", facet("type", gsa + rng)),
        ("get_facet_counts", facet("agency", [("conditions[type][]", "RULE")] + rng)),
        ("get_facet_counts", facet("agency", [("conditions[term]", "semiconductor")] + rng)),
        ("get_facet_counts", facet("topic", gsa + rng)),
        ("get_facet_counts", facet("daily", gsa + rng)),
        ("get_facet_counts", facet("weekly", gsa + rng)),
        ("get_facet_counts", facet("monthly", gsa + rng)),
        ("get_facet_counts", facet("quarterly", gsa + rng)),
        ("get_facet_counts", facet("yearly", gsa + rng)),
        ("list_agencies", f"{API}/agencies.json"),
        ("get_public_inspection", f"{API}/public-inspection-documents/current.json"),
    ]
    return out


class Live:
    def __init__(self, pace: float):
        self.pace, self.last = pace, 0.0

    def get(self, url: str):
        wait = self.last + self.pace - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.last = time.monotonic()
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            return {"_http_error": e.code}


def ask_copy(copy: str, url: str):
    req = urllib.request.Request(f"{copy}/answer", data=json.dumps({"url": url}).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def strip(doc):
    return {k: v for k, v in doc.items() if k not in VOLATILE} if isinstance(doc, dict) else doc


def compare(live, copy) -> list[str]:
    if isinstance(live, dict) and "results" in live or isinstance(copy, dict) and "results" in copy:
        diffs = [k for k in sorted(set(live) | set(copy)) if k != "results" and live.get(k) != copy.get(k)]
        lr, cr = live.get("results") or [], copy.get("results") or []
        ln = [d.get("document_number") for d in lr]
        cn = [d.get("document_number") for d in cr]
        if ln != cn:
            diffs.append("results order" if sorted(map(str, ln)) == sorted(map(str, cn)) else
                         f"results set (live-only {len(set(ln) - set(cn))}, copy-only {len(set(cn) - set(ln))})")
        else:
            bad = sorted({k for a, b in zip(lr, cr) for k in set(a) | set(b)
                          if k not in VOLATILE and a.get(k) != b.get(k)})
            diffs += [f"results.{k}" for k in bad]
        return diffs
    if isinstance(live, dict) and isinstance(copy, dict):
        if "document_number" in live:
            live, copy = strip(live), strip(copy)
        return [k for k in sorted(set(live) | set(copy)) if live.get(k) != copy.get(k)]
    return [] if live == copy else ["(answer)"]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--copy", default="http://127.0.0.1:8080")
    p.add_argument("--from", dest="start", default="2026-11-02")
    p.add_argument("--to", dest="end", default="2026-12-17")
    p.add_argument("--pace", type=float, default=2.0)
    p.add_argument("--verbose", action="store_true")
    p.add_argument("--docs", default="", help="comma list of document numbers to look up")
    a = p.parse_args()
    live = Live(a.pace)
    todo = cases(a)
    # Document lookups: numbers taken from a live search unless given.
    nums = [n for n in a.docs.split(",") if n]
    if not nums:
        got = live.get(search([("conditions[publication_date][gte]", a.start),
                               ("conditions[publication_date][lte]", a.end)], per_page=10))
        nums = [d["document_number"] for d in got.get("results") or []]
    for n in nums[:6]:
        todo.append(("get_document", f"{API}/documents/{n}.json"))
    if len(nums) >= 3:
        todo.append(("get_documents_batch", f"{API}/documents/{','.join(nums[:3])}.json"))
    summary: dict[str, dict[str, int]] = {}
    for tool, url in todo:
        reply = ask_copy(a.copy, url)
        stat = summary.setdefault(tool, {"match": 0, "diff": 0, "pass": 0})
        if "pass" in reply:
            stat["pass"] += 1
            print(f"PASS  {tool:22} {reply['pass']:40} {url[:150]}")
            continue
        got = live.get(url)
        diffs = compare(got, reply["answer"])
        if diffs:
            stat["diff"] += 1
            print(f"DIFF  {tool:22} {', '.join(diffs)[:120]:40} {url[:150]}")
            if a.verbose and isinstance(got, dict):
                for k in diffs:
                    if k in got or k in reply["answer"]:
                        print(f"        {k}: live={str(got.get(k))[:160]!s}\n        {' ' * len(k)}  copy={str(reply['answer'].get(k))[:160]}")
        else:
            stat["match"] += 1
            print(f"MATCH {tool:22} {url[:150]}")
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
