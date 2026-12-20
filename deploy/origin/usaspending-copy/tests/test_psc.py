"""PSC reference (ref_snapshot.snap_psc) and the PSC autocomplete rule (ref_answers.psc_answer), against a stand-in
for live's PSC table (fake_psc_live.py: a port of usaspending-api's filter tree and autocomplete)."""
import os
import random
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import fake_psc_live as F  # noqa: E402
import ref_answers as ra  # noqa: E402
import ref_snapshot as rs  # noqa: E402


def _run(tmp_path, rows, seed=4):
    rows = list(rows)
    random.Random(seed).shuffle(rows)  # the table's own order is not code order
    live = F.FakePSC(rows)

    class Http(rs.Http):
        def call(self, method, path, body):
            self.requests += 1
            return live(method, path, body)
    gaps = []
    snap = rs.snap_psc(Http(str(tmp_path / "_cache")), str(tmp_path), gaps)
    return live, snap, gaps


def _same_or_pass(table, live, text, limit):
    """psc_answer gives live's answer or passes; never another answer. Returns True when it answered."""
    try:
        got = ra.psc_answer(table, text, limit)
    except ra.Pass:
        return False
    assert got == live.autocomplete(text, limit), (text, limit)
    return True


def test_the_tree_hides_rows_and_the_product_group(tmp_path):
    # Why the old snapshot lacked them: Product's own answer is empty below the group, and no tree answer lists a
    # 3-character row or "A".
    live = F.FakePSC(F.sample_table())
    assert live("GET", "/api/v2/references/filter_tree/psc/Product/?depth=-1", None) == {"results": []}
    old = []
    for g in live("GET", "/api/v2/references/filter_tree/psc/", None)["results"]:
        stack = [g]
        while stack:
            n = stack.pop()
            old.append(n["id"])
            if n["children"] is None and n["count"]:
                stack += live("GET", "/api/v2/references/filter_tree/psc/%s/?depth=-1" % "/".join(
                    n["ancestors"] + [n["id"]]), None)["results"]
            stack += n["children"] or []
    assert "1005" not in old and "AJ1" in old  # AJ1 here is AJ10's row under 3 characters
    # The group counts count every row of the group, hidden ones included.
    counts = {g["id"]: g["count"] for g in live("GET", "/api/v2/references/filter_tree/psc/", None)["results"]}
    assert counts == {"Research and Development": 19, "Service": 23, "Product": 13}


def test_snapshot_lists_the_whole_table_and_proves_it(tmp_path):
    live, snap, gaps = _run(tmp_path, F.sample_table())
    t = snap["table"]
    assert gaps == []
    assert t["complete"] and t["consistent"] and t["verified"] and t["answers_wrong"] == []
    assert {g: (v["known"], v["count"]) for g, v in t["groups"].items()} == {
        "Research and Development": (19, 19), "Service": (23, 23), "Product": (13, 13)}
    # Rows no tree answer lists, found through the autocomplete.
    assert t["hidden_rows"] == ["A", "AJ1", "AJ2", "AN1", "AU10"]
    assert sorted(r["product_or_service_code"] for r in t["rows"]) == sorted(c for c, _ in F.sample_table())
    # The tree rows now hold the Product group (award detail's count check).
    prod = [r for r in snap["rows"] if r["ancestors"][:1] == ["Product"]]
    assert {r["code"] for r in prod} == {"10", "1005", "1010", "65", "6505", "6515", "70", "7010", "7030", "71",
                                         "7110", "91", "9130"}
    assert next(r for r in snap["rows"] if r["code"] == "Product")["count"] == len(prod)
    # Requests: tree 1 + R&D 1 + its 2-character groups (3 here, 21 on live) + Service 1 + Product 10, then the
    # sweep (22) and the R&D searches until the count matched.
    tree = [p for m, p, b in live.asked if m == "GET"]
    assert len(tree) == 1 + 1 + 3 + 1 + 10
    sweep = [b["search_text"] for m, p, b in live.asked if m == "POST"]
    assert sweep[:len(rs.PSC_SWEEP)] == list(rs.PSC_SWEEP) and all(b["limit"] == 500 for m, p, b in live.asked if b)
    assert snap["requests"] == len(live.asked) == 16 + len(sweep) and len(sweep) - 22 <= 10
    assert (tmp_path / "psc_answers.json").exists()


def test_answers_are_live_or_pass(tmp_path):
    live, snap, _ = _run(tmp_path, F.sample_table())
    t = snap["table"]
    # Every sweep text at every limit: answered, as live.
    for text in rs.PSC_SWEEP:
        for limit in (1, 2, 10, 500):
            assert _same_or_pass(t, live, text, limit), text
            assert _same_or_pass(t, live, text.lower(), limit)
    # Codes: the row alone; a 4-character text that is no code searches descriptions; 2- and 3-character codes
    # are description searches too (live: only 4 characters look up a code).
    assert ra.psc_answer(t, "r425", 10)["results"] == [{"product_or_service_code": "R425",
                                                       "psc_description": "SUPPORT- PROFESSIONAL: ENGINEERING/TECHNICAL"}]
    assert ra.psc_answer(t, "AU10", 10) == live.autocomplete("AU10", 10)  # a row the tree hides
    assert ra.psc_answer(t, "R4ZZ", 10) == {"results": []}  # Service complete: not a code, no description
    assert ra.psc_answer(t, "zzqx", 10) == {"results": []}
    # Many other texts: never a wrong answer; some answer (one row, or an order the sweep proved).
    texts = {d[i:i + n] for _, d in F.sample_table() for n in (2, 3, 5, 9) for i in range(0, len(d), 4)}
    answered = sum(_same_or_pass(t, live, x.strip(), lim) for x in sorted(texts) if x.strip() and x.isascii()
                   for lim in (1, 3, 10))
    assert answered > 100


def test_order_is_never_assumed(tmp_path):
    live, snap, _ = _run(tmp_path, F.sample_table())
    t = dict(snap["table"], answers={})  # no replay: the rule and the edges only
    t.pop("_order", None)
    # "OFFICE" matches two rows no answer put side by side: their order is unproven.
    assert [r["product_or_service_code"] for r in live.autocomplete("OFFICE", 10)["results"]] == ["Y1AA", "7110"]
    with pytest.raises(ra.Pass, match="order_unknown"):
        ra.psc_answer(t, "office", 10)
    # One match needs no order.
    assert ra.psc_answer(t, "hazard mat-expl", 10) == live.autocomplete("hazard mat-expl", 10)


def test_cut_answers_and_limits(tmp_path, monkeypatch):
    # An answer that fills its page proves its rows come first: the copy answers any limit up to the page, from
    # replay or (complete table) from the rule with the tail edges.
    monkeypatch.setattr(rs, "AC_LIMIT", 3)
    live, snap, gaps = _run(tmp_path, F.sample_table())
    t = snap["table"]
    assert t["answers"]["IT"]["cut"] is True and len(t["answers"]["IT"]["rows"]) == 3
    assert t["verified"]
    for limit in (1, 2, 3):
        assert ra.psc_answer(t, "it", limit) == live.autocomplete("it", limit)
        no_replay = dict(t, answers={})
        assert _same_or_pass(no_replay, live, "it", limit)


def test_an_incomplete_table_answers_only_what_live_answered(tmp_path):
    # The "A" row's text matches no search the run makes: R&D's count is not matched.
    rows = [(c, "QQ R AND D TOP" if c == "A" else d) for c, d in F.sample_table()]
    live, snap, gaps = _run(tmp_path, rows)
    t = snap["table"]
    assert not t["complete"] and t["consistent"] and t["verified"]
    assert t["groups"]["Research and Development"] == {"count": 19, "known": 18, "complete": False}
    assert any("Research and Development: 18 of 19 rows found" in g for g in gaps)
    assert snap["requests"] < 80
    for text in rs.PSC_SWEEP:
        assert _same_or_pass(t, live, text, 10)  # replay of live's own answers
    with pytest.raises(ra.Pass, match="psc_table_incomplete"):
        ra.psc_answer(t, "top", 10)  # might be the hidden row: unknown
    with pytest.raises(ra.Pass, match="psc_code_unproven"):
        ra.psc_answer(t, "AZ99", 10)  # an R&D code could be the missing row
    assert ra.psc_answer(t, "R425", 10)["results"][0]["product_or_service_code"] == "R425"
    with pytest.raises(ra.Pass, match="psc_table_incomplete"):
        ra.psc_answer(t, "R4ZZ", 10)  # not a code (Service complete), but its description search is unknown


def test_a_table_that_changes_during_the_run_is_not_used(tmp_path):
    rows = F.sample_table()
    random.Random(4).shuffle(rows)
    live = F.FakePSC(rows)

    class Http(rs.Http):
        def call(self, method, path, body):
            self.requests += 1
            if method == "POST":  # the table is reloaded between the tree and the searches
                live.rows = [dict(r, description=r["description"] + " (REV)") if r["code"] == "6515" else r
                             for r in live.rows]
            return live(method, path, body)
    gaps = []
    snap = rs.snap_psc(Http(str(tmp_path / "_cache")), str(tmp_path), gaps)
    assert snap["table"]["consistent"] is False and snap["table"]["verified"] is False
    assert any("6515 is" in g for g in gaps)


def test_main_writes_psc_and_counts(tmp_path, monkeypatch):
    rows = F.sample_table()
    live = F.FakePSC(rows)

    class Http(rs.Http):
        def call(self, method, path, body):
            self.requests += 1
            return live(method, path, body)
    monkeypatch.setattr(rs, "Http", Http)
    assert rs.main(["--out", str(tmp_path), "--only", "psc"]) == 0
    import json
    psc = json.loads((tmp_path / "psc.json").read_text())
    assert psc["table"]["verified"] and psc["rows"]
    snap = json.loads((tmp_path / "snapshot.json").read_text())
    assert snap["counts"]["psc_table_rows"] == len(rows) and snap["counts"]["psc_requests"] == len(live.asked)
    assert snap["known_fact_checks"][-1]["ok"] is True


def test_rd_search_texts():
    table = {"AJ": "General Science and Technology R&D Services",
             "AJ11": "GENERAL SCIENCE AND TECHNOLOGY R&D SERVICES; GENERAL SCIENCE AND TECHNOLOGY; BASIC RESEARCH",
             "AJ12": "GENERAL SCIENCE AND TECHNOLOGY R&D SERVICES; GENERAL SCIENCE AND TECHNOLOGY; APPLIED RESEARCH",
             "AJ10": "R&D-PHYSICAL SCIENCE",
             "AU11": "R&D-TRANS OF HAZARD MAT-RESEARCH", "AU12": "R&D-TRANS OF HAZARD MAT-EXPL DEV"}
    assert rs._psc_rd_texts(table) == [
        (None, "General Science and Technology R&D Services"),
        ("AJ1", "GENERAL SCIENCE AND TECHNOLOGY R&D SERVICES; GENERAL SCIENCE AND TECHNOLOGY"),
        ("AJ1", "R&D-PHYSICAL SCIENCE"),
        ("AJ1", "GENERAL SCIENCE AND TECHNOLOGY R&D SERVICES; GENERAL SCIENCE AND TECHNOLOGY"),
        ("AU1", "R&D-TRANS OF HAZARD MAT"),
        (None, "RESEARCH AND DEVELOPMENT")]


def test_psc_group():
    assert [ra.psc_group(c) for c in ("A", "AJ1", "B", "Z999", "10", "735", "7", "7A", "#1", "")] == [
        "Research and Development", "Research and Development", "Service", "Service", "Product", "Product", None,
        None, None, None]
