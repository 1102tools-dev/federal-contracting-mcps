"""compare_dump.py: the live request limits (one at a time, 2 s apart, a budget, stop on 403) and the comparison.
No network: live is a stand-in opener."""
from __future__ import annotations

import io
import json
import os
import sys
import urllib.error

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import compare_dump as cd  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 100.0
        self.slept = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(round(s, 3))
        self.t += s


def opener_of(replies, seen):
    def opener(req, timeout):
        seen.append((req.get_method(), req.full_url))
        r = replies.pop(0)
        if isinstance(r, int):
            raise urllib.error.HTTPError(req.full_url, r, "x", {}, io.BytesIO(b""))
        return io.BytesIO(json.dumps(r).encode())
    return opener


def test_gap_budget_and_cap():
    clock, seen = Clock(), []
    live = cd.BudgetLive(3, gap=0.5, opener=opener_of([{"a": 1}] * 5, seen), clock=clock, sleep=clock.sleep)
    assert live.gap == 2.0  # never closer than 2 s
    assert live("GET", "/x/", None) == {"a": 1}
    clock.t += 0.5
    live("POST", "/y/", {"k": 1})
    assert clock.slept == [1.5]
    live("GET", "/z/", None)
    with pytest.raises(cd.Stopped):
        live("GET", "/w/", None)
    assert len(seen) == 3 and live.used == 3
    assert cd.BudgetLive(500).budget == cd.MAX_BUDGET


def test_403_stops_everything_and_no_retries():
    clock, seen = Clock(), []
    live = cd.BudgetLive(10, opener=opener_of([500, 403, {"a": 1}], seen), clock=clock, sleep=clock.sleep)
    with pytest.raises(urllib.error.HTTPError):
        live("GET", "/a/", None)  # a 500 is not retried
    with pytest.raises(cd.Stopped):
        live("GET", "/b/", None)
    with pytest.raises(cd.Stopped):
        live("GET", "/c/", None)
    assert len(seen) == 2 and live.stopped == "403"


def test_run_compares_whole_answers_and_counts_passes():
    qs = [{"name": "a", "tool": "search_subawards", "kind": "exact", "method": "POST", "path": "/p/", "body": {}},
          {"name": "b", "tool": "search_subawards", "kind": "exact", "method": "POST", "path": "/p/", "body": {"x": 1}},
          {"name": "c", "tool": "get_award_funding", "kind": "exact", "method": "POST", "path": "/f/", "body": {}}]
    answers = {"a": {"answer": {"results": [{"id": 5, "amount": 1.0}]}, "data_date": "2026-12-06"},
               "b": {"pass": "dump_subawards_old"},
               "c": {"answer": {"results": [{"awarding_agency_id": 10}]}, "data_date": "2026-12-07"}}
    copy = lambda m, p, b: answers["b" if b.get("x") else ("c" if p == "/f/" else "a")]  # noqa: E731
    clock, seen = Clock(), []
    live = cd.BudgetLive(10, opener=opener_of([{"results": [{"id": 5, "amount": 1.0}]},
                                               {"results": [{"awarding_agency_id": 11}]}], seen),
                         clock=clock, sleep=clock.sleep)
    lines = []
    tally = cd.run(qs, copy, live, lines.append)
    assert (tally["matched"], tally["mismatched"], tally["passed"]) == (1, 1, 1)
    assert tally["reasons"] == {"dump_subawards_old": 1}
    assert any("awarding_agency_id: live 11 copy 10" in x for x in lines)  # internal ids are compared too
    assert len(seen) == 2  # a pass asks live nothing


def test_questions_fit_the_budget():
    qs = cd.queries()
    assert {q["tool"] for q in qs} == set(cd.TOOLS)
    resolves = {(q["resolve"]["keyword"], q["resolve"].get("award_type")) for q in qs if q.get("resolve")}
    assert len(qs) + len(resolves) <= cd.MAX_BUDGET
