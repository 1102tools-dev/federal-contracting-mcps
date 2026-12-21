"""compare_live.py: comparisons, tallies and exit codes, with fake copy and live answers (no network)."""
from __future__ import annotations

import datetime as dt
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import compare_live as cl  # noqa: E402

AWARD = {"generated_internal_id": "CONT_AWD_X_9700_-NONE-_-NONE-", "Award ID": "X", "Recipient Name": "ACME",
         "Award Amount": 133842079.27, "internal_id": 5}


def search(amount, ids=None):
    return {"results": [{**AWARD, "Award Amount": amount, "internal_id": None}] if ids is None else ids,
            "page_metadata": {"hasNext": False}}


def test_queries_cover_every_copy_tool():
    tools = {q["tool"] for q in cl.queries(dt.date(2026, 12, 19))}
    assert tools >= {"search_awards", "lookup_piid", "get_award_count", "get_award_detail", "get_transactions",
                     "get_idv_children", "get_idv_activity", "get_idv_amounts", "spending_by_category",
                     "spending_over_time", "spending_by_transaction", "search_recipients", "autocomplete_recipient",
                     "autocomplete_psc", "autocomplete_naics", "autocomplete_awarding_agency", "autocomplete_funding_agency",
                     "awards_last_updated"}
    assert len(cl.queries(dt.date(2026, 12, 19))) >= 30
    assert cl._quarter_window(dt.date(2026, 12, 19)) == ("2026-04-01", "2026-06-30")
    assert cl._fy_window(dt.date(2026, 12, 19)) == ("2025-10-01", "2026-09-30")


def test_award_amount_and_count_differences_are_found():
    live = {"results": [AWARD], "page_metadata": {"hasNext": False}}
    assert cl.cmp_awards(live, search(133842079.27)) == []  # null internal_id: a known gap, not counted
    assert cl.cmp_awards(live, search(155539393.30)) == [
        "X Award Amount: live 133842079.27 copy 155539393.3"]
    assert cl.cmp_count({"results": {"contracts": 599, "idvs": 1}}, {"results": {"contracts": 844, "idvs": 1}}) == [
        "contracts: live 599 copy 844"]
    assert cl.cmp_detail({"total_obligation": 1.0, "piid": "X"}, {"total_obligation": 1.004, "piid": "X"}) == []


def run(copy_answers, live_answers, kinds=("awards",)):
    qs = [{"tool": "search_awards", "kind": k, "method": "POST", "path": f"/p{i}", "body": {}, "name": f"q{i}"}
          for i, k in enumerate(kinds)]
    lines = []

    def copy(method, path, body):
        return copy_answers[path]

    def live(method, path, body):
        return live_answers[path]
    return cl.run(qs, copy, live, out=lines.append), lines


def test_run_tallies_mismatches_and_passes():
    tally, lines = run({"/p0": {"answer": search(1.0), "data_date": "2026-12-18"}, "/p1": {"pass": "timeout"}},
                       {"/p0": {"results": [AWARD], "page_metadata": {"hasNext": False}}}, ("awards", "awards"))
    assert tally["mismatched"] == 1 and tally["passed"] == 1
    assert lines[0].startswith("MISMATCH") and lines[-1].startswith("pass")


def test_live_search_index_behind_its_award_record_is_a_note():
    live_detail = {"total_obligation": 919756073.83}
    tally, lines = run({"/p0": {"answer": search(919756073.83), "data_date": "2026-12-18"}},
                       {"/p0": {"results": [{**AWARD, "Award Amount": 922960274.14}],
                                "page_metadata": {"hasNext": False}},
                        f"/api/v2/awards/{AWARD['generated_internal_id']}/": live_detail})
    assert tally["mismatched"] == 0 and tally["matched"] == 1
    assert any("live's search index is behind" in x for x in lines)


def test_tools_from_env_last_file_wins(tmp_path):
    a, b = tmp_path / "a.env", tmp_path / "b.env"
    a.write_text("USASPENDING_COPY_URL=x\nUSASPENDING_COPY_TOOLS=search_awards,lookup_piid\n")
    b.write_text("# override\nUSASPENDING_COPY_TOOLS=lookup_piid\n")
    assert cl.tools_from_env([str(a), str(b), str(tmp_path / "missing.env")]) == ["lookup_piid"]
    assert cl.tools_from_env([str(a)]) == ["search_awards", "lookup_piid"]


def test_live_index_drift_is_a_note_and_a_missing_day_is_a_mismatch():
    # Audit 2026-12-19: live's count 10737 vs the copy's 10648 was live's index (deleted or re-dated awards).
    assert cl.cmp_count({"results": {"contracts": 10737, "idvs": 3307}}, {"results": {"contracts": 10648,
                                                                                    "idvs": 3306}}) == [
        "note: contracts: live 10737 copy 10648 (within live's index drift)",
        "note: idvs: live 3307 copy 3306 (within live's index drift)"]
    assert cl.cmp_count({"results": {"contracts": 1000}}, {"results": {"contracts": 900}})[0].startswith("contracts")

    def day(amount):
        return {"results": [{"aggregated_amount": amount, "time_period": {"fiscal_year": "2027"}}]}
    assert cl.cmp_day_total(day(367947693.08), day(367947693.08)) == []
    assert cl.cmp_day_total(day(294480986.20), day(298018431.96))[0].startswith("note: ")  # 1.2%: drift
    assert cl.cmp_day_total(day(294480986.20), day(0)) == [
        "total: live 294480986.20 copy 0.00 (more than 5% apart: data missing or extra)"]
    tally, lines = run({"/p0": {"answer": day(100.0), "data_date": "2026-12-18"}},
                       {"/p0": day(101.0)}, ("day_total",))
    assert tally["matched"] == 1 and lines[0].startswith("ok") and lines[1].strip().startswith("note: ")


def test_day_checks_cover_150_days_ending_four_days_back():
    """Past DoD's ~90-day release lag, so late DoD days get checked (and re-fetched)."""
    days = [q for q in cl.queries(dt.date(2026, 12, 19)) if q["kind"] == "day_total"]
    assert len(days) == 150 and days[0]["name"] == "day total 2026-12-15" and days[-1]["name"] == "day total 2026-07-19"


def test_off_days_go_to_the_refetch_file(tmp_path):
    import compare_live
    path = tmp_path / "refetch_days.json"
    path.write_text('["2026-11-06"]')
    assert compare_live.add_refetch_days(str(path), ["2026-11-10", "2026-11-06"]) == ["2026-11-06", "2026-11-10"]
    assert compare_live.json.loads(path.read_text()) == ["2026-11-06", "2026-11-10"]
    try:
        compare_live.add_refetch_days(str(tmp_path / "nope" / "f.json"), ["2026-11-10"])
        assert False
    except OSError:
        pass


def test_day_drift_between_refetch_and_missing_is_queued_not_a_mismatch():
    import compare_live as c
    live = {"results": [{"aggregated_amount": 100000.0}]}
    small = {"results": [{"aggregated_amount": 99500.0}]}   # 0.5%: drift
    mid = {"results": [{"aggregated_amount": 97000.0}]}     # 3%: re-fetch, not a mismatch
    big = {"results": [{"aggregated_amount": 90000.0}]}     # 10%: mismatch
    assert c.cmp_day_total(live, small)[0].startswith("note: total")
    assert c.cmp_day_total(live, mid)[0].startswith("note: refetch:")
    assert not c.cmp_day_total(live, big)[0].startswith("note:")
    q = {"name": "day total 2026-08-13", "tool": "spending_over_time", "kind": "day_total", "method": "POST", "path": "/",
         "body": {"filters": {"time_period": [{"start_date": "2026-08-13", "end_date": "2026-08-13"}]}}}
    tally = c.run([q], lambda *a: {"answer": mid}, lambda *a: live, out=lambda *_: None)
    assert tally["mismatched"] == 0 and tally["off_days"] == ["2026-08-13"]


def test_day_where_copy_has_more_than_live_is_a_note_but_a_doubled_day_is_a_mismatch():
    import compare_live as cl
    def day(x):
        return {"results": [{"aggregated_amount": x}]}
    extra = cl.cmp_day_total(day(246394669.60), day(261724908.08))
    assert extra and extra[0].startswith("note: total:") and "copy has more" in extra[0]
    doubled = cl.cmp_day_total(day(100_000_000.0), day(200_000_000.0))
    assert doubled and not doubled[0].startswith("note:")
    missing = cl.cmp_day_total(day(100_000_000.0), day(80_000_000.0))
    assert missing and not missing[0].startswith("note:")


def test_assistance_questions_and_comparisons():
    qs = [q for q in cl.queries(dt.date(2026, 12, 19)) if q["name"].startswith("assistance:")]
    assert len(qs) >= 12 and {q["kind"] for q in qs} == {"awards", "count", "over_time", "category", "freshness"}
    # Every grant, loan and direct-payment question asks for the F codes too.
    types = [c for q in qs for c in ((q["body"] or {}).get("filters") or {}).get("award_type_codes", [])]
    assert {"F001", "F002", "F003", "F004", "F006", "F007"} <= set(types)
    assert all("Total Outlays" not in (q["body"] or {}).get("fields", []) for q in qs)
    note = {"messages": [cl.CONTRACTS_ONLY + ": contracts and IDVs only."]}
    live = {"results": {"contracts": 5, "idvs": 1, "grants": 9, "loans": 2, "direct_payments": 0, "other": 0}}
    assert cl.cmp_count(live, {**note, "results": {"contracts": 5, "idvs": 1, "grants": 0}}) == []
    assert cl.cmp_count(live, {"results": {**live["results"], "grants": 8}}) == ["note: grants: live 9 copy 8 "
                                                                                 "(within live's index drift)"]
    row = {"time_period": {"fiscal_year": "2026"}, "aggregated_amount": 10.0, "Contract_Obligations": 4.0,
           "Idv_Obligations": 0, "Grant_Obligations": 6.0}
    assert cl.cmp_over_time({"results": [row]}, {"results": [{**row, "Grant_Obligations": 5.0}]}) == [
        "('2026', None, None) Grant_Obligations: live 6.0 copy 5.0"]
    loan = {"generated_internal_id": "ASST_NON_L_12F0", "Award ID": "L", "Loan Value": 10.0, "Recipient Name": "R"}
    assert cl.cmp_awards({"results": [loan]}, {"results": [{**loan, "Loan Value": 11.0}]}) == [
        "L Loan Value: live 10.0 copy 11.0"]


def test_new_tools_have_several_questions():
    qs = cl.queries(dt.date(2026, 12, 19))
    count = {t: sum(1 for q in qs if q["tool"] == t) for t in (
        "autocomplete_psc", "autocomplete_naics", "autocomplete_awarding_agency", "autocomplete_funding_agency",
        "list_toptier_agencies",
        "spending_by_transaction", "get_award_detail", "search_recipients", "get_recipient_profile",
        "get_recipient_children", "autocomplete_recipient")}
    assert all(n >= 1 for n in count.values()), count
    assert min(count[t] for t in ("autocomplete_psc", "autocomplete_naics", "autocomplete_awarding_agency",
                                  "autocomplete_funding_agency",
                                  "spending_by_transaction")) >= 5
    # The NAICS tool asks for 500 rows when it drops retired codes itself.
    assert any(q["body"]["limit"] == 500 for q in qs if q["tool"] == "autocomplete_naics")


def test_exact_comparisons_see_every_field():
    live = {"results": [{"naics": "541710", "naics_description": "R&D", "year_retired": 2007}]}
    assert cl.cmp_ac_code(live, live) == []
    assert cl.cmp_ac_code(live, {"results": [{**live["results"][0], "year_retired": None}]}) == [
        "results[0].year_retired: live 2007 copy None"]
    agency = {"results": [{"id": 1188, "toptier_flag": False, "toptier_agency": {"toptier_code": "097"},
                           "subtier_agency": {"name": "Department of the Army"}}], "messages": ["m"]}
    assert cl.cmp_ac_agency(agency, {**agency, "messages": []}) == ["messages: live 1 rows copy 0"]
    # Numeric internal ids the copy cannot know are skipped (counted with --strict-ids).
    assert cl.cmp_detail({"id": 5, "subaward_count": 3, "total_obligation": 1.0},
                         {"id": None, "subaward_count": None, "total_obligation": 1.0}) == [
        "subaward_count: live 3 copy None"]
    assert cl.cmp_exact({"a": 1}, {"a": 1, "b": 2}) == ["b: only copy"]


def test_recipient_cfda_and_glossary_questions():
    qs = cl.queries(dt.date(2026, 12, 19))
    count = {t: sum(1 for q in qs if q["tool"] == t) for t in (
        "search_recipients", "get_recipient_profile", "get_recipient_children", "autocomplete_recipient",
        "autocomplete_cfda", "autocomplete_glossary")}
    assert min(count.values()) >= 5, count
    # Program-number and title texts, and a page of 500.
    cfda = [q["body"] for q in qs if q["tool"] == "autocomplete_cfda"]
    assert any(b["search_text"][0].isdigit() for b in cfda) and any(b["search_text"].isalpha() for b in cfda)
    assert any(b["limit"] == 500 for b in cfda)
    assert all(q["kind"] == "exact" for q in qs if q["tool"] in ("autocomplete_cfda", "autocomplete_glossary",
                                                                 "get_recipient_profile", "get_recipient_children"))


def test_recipient_questions_resolve_ids_from_live_search():
    q = {"tool": "get_recipient_profile", "kind": "exact", "method": "GET", "path": "/api/v2/recipient/{id}/",
         "body": None, "name": "profile", "resolve": {"keyword": "leidos", "level": "P", "award_type": "contracts"}}
    asked = []

    def live(method, path, body):
        asked.append(body)
        return {"results": [{"id": "h1-C", "uei": "U1", "name": "LEIDOS INC", "recipient_level": "C"},
                            {"id": "h2-P", "uei": "U2", "name": "LEIDOS HOLDINGS", "recipient_level": "P"}]}
    found = {}
    got = cl.resolve_query(q, live, found)
    assert got["path"] == "/api/v2/recipient/h2-P/" and "LEIDOS HOLDINGS" in got["name"]
    kids = cl.resolve_query({**q, "path": "/api/v2/recipient/children/{uei}/"}, live, found)
    assert kids["path"] == "/api/v2/recipient/children/U2/" and len(asked) == 1  # one live call per keyword
    assert cl.resolve_query({**q, "resolve": {**q["resolve"], "level": "R"}}, live, found) is None
    plain = {k: v for k, v in q.items() if k != "resolve"}
    assert cl.resolve_query(plain, live, found) is plain


def test_copy_gets_query_parameters_apart_from_the_path(monkeypatch):
    import io
    import json
    sent = {}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout=None):
        sent.update(json.loads(req.data))
        return Resp(b'{"pass": "x"}')
    monkeypatch.setattr(cl.urllib.request, "urlopen", urlopen)
    cl.Copy("http://127.0.0.1:1")("GET", "/api/v2/recipient/abc-P/?year=all", None)
    assert sent["path"] == "/api/v2/recipient/abc-P/" and sent["params"] == {"year": "all"}


def test_assistance_freshness_against_live_last_updated():
    """2026-12-20: the copy's newest change was 12-04 while live was updated 12-20, and nothing flagged it."""
    h = {"assistance": {"enabled": True, "present": True, "newest_last_modified": "2026-12-04 15:31:00",
                        "checked_through": "2026-12-20"}}
    got = cl.cmp_freshness("12/20/2026", h)
    assert len(got) == 1 and got[0].startswith("freshness:") and "16 days" in got[0]
    fresh = {"assistance": {**h["assistance"], "newest_last_modified": "2026-12-19 23:00:00"}}
    assert cl.cmp_freshness("12/20/2026", fresh) == []
    assert cl.cmp_freshness("12/20/2026", {"assistance": {"enabled": False}}) is None
    assert cl.cmp_freshness("12/20/2026", {}) is None
    old = {"assistance": {"enabled": True, "present": True}}
    assert cl.cmp_freshness("12/20/2026", old)[0].startswith("note: ")


def test_freshness_question_uses_the_last_updated_answer_already_fetched():
    qs = [q for q in cl.queries(dt.date(2026, 12, 19)) if q["kind"] in ("last_updated", "freshness")]
    assert [q["kind"] for q in qs] == ["last_updated", "freshness"]
    calls = []

    class Copy:
        def __call__(self, method, path, body):
            return {"answer": {"last_updated": "12/20/2026"}, "data_date": "2026-12-20"}

        def health(self):
            return {"assistance": {"enabled": True, "present": True, "newest_last_modified": "2026-12-04 15:31:00"}}

    def live(method, path, body):
        calls.append(path)
        return {"last_updated": "12/20/2026"}
    lines = []
    tally = cl.run(qs, Copy(), live, out=lines.append)
    assert calls == ["/api/v2/awards/last_updated/"]  # once, for the awards_last_updated question only
    assert tally["mismatched"] == 1 and any(x.startswith("MISMATCH   assistance: freshness") for x in lines)
    # Left alone (--only), it asks live once itself; a copy without an assistance file is a pass.
    calls.clear()
    tally = cl.run(qs[1:], Copy(), live, out=lines.append)
    assert calls == ["/api/v2/awards/last_updated/"] and tally["mismatched"] == 1

    class Off(Copy):
        def health(self):
            return {"ok": True}
    tally = cl.run(qs[1:], Off(), live, out=lines.append)
    assert tally["passed"] == 1 and tally["mismatched"] == 0


def test_funding_agency_autocomplete_questions_mirror_awarding():
    qs = cl.queries(dt.date(2026, 12, 19))
    ask = {k: [(q["kind"], q["body"]) for q in qs if q["tool"] == f"autocomplete_{k}_agency"]
           for k in ("awarding", "funding")}
    assert ask["funding"] == ask["awarding"] and len(ask["funding"]) >= 5
    assert all(q["path"] == "/api/v2/autocomplete/funding_agency/" for q in qs
               if q["tool"] == "autocomplete_funding_agency")


SUB = {"id": 1174, "code": "USN", "name": "Department of the Navy", "agency_id": 126, "agency_abbreviation": "DOD",
       "agency_name": "Department of Defense", "agency_slug": "department-of-defense",
       "subagency_slug": "department-of-the-navy", "amount": 151916583169.35, "total_outlays": None}


def test_sub_agency_category_questions_and_every_field_compared():
    qs = [q for q in cl.queries(dt.date(2026, 12, 19)) if q["tool"] == "spending_by_category"
          and not q["name"].startswith("assistance:")]
    paths = [q["path"].rstrip("/").rsplit("/", 1)[-1] for q in qs]
    assert paths.count("awarding_subagency") >= 2 and paths.count("funding_subagency") >= 2
    live = {"results": [SUB]}
    assert cl.cmp_category(live, {"results": [dict(SUB)]}) == []
    # The copy's old row: code None, no ids or slugs. Code differs, so the row list differs.
    old = {"id": None, "code": None, "name": SUB["name"], "amount": SUB["amount"], "total_outlays": None}
    assert cl.cmp_category(live, {"results": [old]})
    # Same code and name: every other field is still compared.
    diffs = cl.cmp_category(live, {"results": [{**SUB, "agency_id": 1173, "subagency_slug": None}]})
    assert diffs == ["USN agency_id: live 126 copy 1173", "USN subagency_slug: live 'department-of-the-navy' copy None"]
    missing = {k: v for k, v in SUB.items() if k not in ("agency_slug", "agency_name")}
    assert cl.cmp_category(live, {"results": [missing]}) == ["USN agency_name: only live", "USN agency_slug: only live"]
    # Amounts as before.
    assert cl.cmp_category(live, {"results": [{**SUB, "amount": 1.0}]}) == [
        "USN amount: live 151916583169.35 copy 1.0"]


def test_category_row_differences_lead_with_codes_and_amounts():
    # 2026-12-20: the psc keyword mismatch printed both full lists on one line and the log cut the copy's list.
    row = lambda c, a: {"id": None, "code": c, "name": c.lower(), "amount": a, "total_outlays": None}
    live = {"results": [row("R425", 9.0), row("DJ01", 8.0), row("7A21", 2.0)]}
    copy = {"results": [row("R425", 9.0), row("DJ01", 8.0), row("DG01", 2.5), row("7A21", 2.0)]}
    out = cl.cmp_category(live, copy)
    assert out[0] == "results differ at #3 live ('7A21', 2.0) copy ('DG01', 2.5); #4 live None copy ('7A21', 2.0)"
    assert out[1].startswith("results: live [('R425', 'r425')")
    names = [q["name"] for q in cl.queries(dt.date(2026, 12, 20))]
    assert "spending_by_category naics, keyword, quarter" in names


def test_naics_and_transaction_rows_compare_as_sets_every_field():
    a = {"naics": "541511", "naics_description": "Custom Computer Programming Services", "year_retired": None}
    b = {"naics": "541710", "naics_description": "R&D", "year_retired": 2007}
    live = {"results": [a, b]}
    assert cl.cmp_ac_naics(live, {"results": [b, a]}) == []  # live's order is not fixed
    assert cl.cmp_ac_naics(live, {"results": [a, {**b, "year_retired": None}]}) == [
        'results only live (1): {"naics": "541710", "naics_description": "R&D", "year_retired": 2007.0}',
        'results only copy (1): {"naics": "541710", "naics_description": "R&D", "year_retired": null}']
    assert cl.cmp_ac_naics(live, {"results": [a]})[0] == "results: live 2 rows copy 1"
    assert cl.cmp_ac_naics(live, {"results": [a, a]})[0].startswith("results only live (1)")  # a multiset
    assert cl.cmp_ac_naics(live, {"results": [a, b], "extra": 1}) == ["extra: only copy"]

    row = {"Action Date": "2026-05-01", "Mod": "P00001", "Award ID": "X", "Action Type": "B",
           "Awarding Agency": "Department of Veterans Affairs", "Recipient Name": "ACME",
           "Transaction Amount": 100.0, "Transaction Description": "SERVICES", "internal_id": 77,
           "generated_internal_id": "CONT_AWD_X_3600_-NONE-_-NONE-"}
    other = {**row, "Mod": "P00002", "Transaction Amount": 100.004, "internal_id": 78}
    meta = {"page": 1, "next": None, "previous": None, "hasNext": False, "hasPrevious": False}
    live = {"limit": 25, "results": [row, other], "page_metadata": meta, "messages": ["m"]}
    copy = {"limit": 25, "results": [{**other, "internal_id": None}, {**row, "internal_id": None}],
            "page_metadata": meta, "messages": ["m"]}
    assert cl.cmp_tx_search(live, copy) == []  # tied rows in another order, money within a cent, null ids
    assert cl.cmp_tx_search(live, {**copy, "results": [{**row, "internal_id": None},
                                                       {**other, "Transaction Description": "X"}]})[0].startswith(
        "results only live (1)")
    assert cl.cmp_tx_search(live, {**copy, "page_metadata": {**meta, "hasNext": True}}) == [
        "page_metadata.hasNext: live False copy True"]
    cl.STRICT_IDS = True
    try:
        assert cl.cmp_tx_search(live, copy)
    finally:
        cl.STRICT_IDS = False


def test_naics_and_transaction_questions_cover_typical_tool_use():
    qs = cl.queries(dt.date(2026, 12, 19))
    naics = [q["body"] for q in qs if q["tool"] == "autocomplete_naics"]
    tx = [q["body"] for q in qs if q["tool"] == "spending_by_transaction"]
    assert all(q["kind"] == "ac_naics" for q in qs if q["tool"] == "autocomplete_naics")
    texts = [b["search_text"] for b in naics]
    assert any(t.isdigit() and len(t) <= 3 for t in texts) and any(t.isdigit() and len(t) == 6 for t in texts)
    assert any(not t.isdigit() and " " not in t for t in texts) and any(" " in t for t in texts)
    assert {b["limit"] for b in naics} >= {500, 10}
    assert 8 <= len(naics) <= 15 and 8 <= len(tx) <= 15
    filters = [b["filters"] for b in tx]
    assert all(f["award_type_codes"] == cl.CONTRACTS and f.get("time_period") for f in filters)
    for key in ("keywords", "agencies", "naics_codes", "recipient_search_text", "psc_codes"):
        assert any(key in f for f in filters), key
    assert any(f["time_period"][0]["start_date"].endswith("-10-01") and f["time_period"][0]["end_date"].endswith("-09-30")
               for f in filters)  # a fiscal year
    # The tool's own request: its fields, Action Date newest first, 25 rows.
    assert all(b["fields"] == cl.TX_FIELDS for b in tx)
    assert any((b["sort"], b["order"], b["limit"], b["page"]) == ("Action Date", "desc", 25, 1) for b in tx)
    assert any(b["page"] > 1 for b in tx)


def test_run_counts_a_naics_answer_in_another_order_as_a_match():
    a = {"naics": "541511", "naics_description": "D1", "year_retired": None}
    b = {"naics": "541512", "naics_description": "D2", "year_retired": None}
    tally, lines = run({"/p0": {"answer": {"results": [a, b]}, "data_date": "2026-12-18"},
                        "/p1": {"answer": {"results": [a]}, "data_date": "2026-12-18"}},
                       {"/p0": {"results": [b, a]}, "/p1": {"results": [a, b]}}, ("ac_naics", "ac_naics"))
    assert tally["matched"] == 1 and tally["mismatched"] == 1


# --- Errors, restarts and the result file (owner-requested, 2026-12-21) ---------------


def _errors_then(copy_answers, fail_paths, fail_times=1):
    """A copy that raises for fail_paths the first fail_times times each (a restart mid-run), then answers."""
    seen = {}

    def copy(method, path, body):
        if path in fail_paths and seen.get(path, 0) < fail_times:
            seen[path] = seen.get(path, 0) + 1
            raise RuntimeError("docker exec failed (exit 1)")
        return copy_answers[path]
    copy.health = lambda: {"ok": True}
    return copy


def test_checks_that_error_are_asked_again_and_errors_left_are_not_a_pass(tmp_path):
    qs = [{"tool": "search_awards", "kind": "awards", "method": "POST", "path": f"/p{i}", "body": {}, "name": f"q{i}"}
          for i in range(3)]
    good = {"answer": search(133842079.27), "data_date": "2026-12-19"}
    live_answer = {"results": [AWARD], "page_metadata": {"hasNext": False}}
    lines = []
    live = lambda method, path, body: live_answer  # noqa: E731
    # A blip (the copy restarting): asked again once it answers, every check ran: a pass.
    copy = _errors_then({f"/p{i}": good for i in range(3)}, {"/p1", "/p2"})
    tally = cl.run(qs, copy, live, out=lines.append)
    assert tally["copy_errors"] == 2 and cl.exit_code(tally, 3) == 3  # before: exit 0 with 2 errors
    tally = cl.ask_errored_again(tally, copy, live, out=lines.append, sleep=lambda s: None)
    assert tally["copy_errors"] == 0 and tally["matched"] == 3 and cl.exit_code(tally, 3) == 0
    # Errors that stay: exit 3 (the unit fails, the alarm says checks could not run).
    copy = _errors_then({f"/p{i}": good for i in range(3)}, {"/p1"}, fail_times=5)
    tally = cl.ask_errored_again(cl.run(qs, copy, live, out=lines.append), copy, live, out=lines.append,
                                 sleep=lambda s: None)
    assert tally["copy_errors"] == 1 and cl.exit_code(tally, 3) == 3
    # The result file names each mismatched question (as asked, before live's ids are filled in).
    copy = _errors_then({"/p0": {"answer": search(1.0), "data_date": "2026-12-19"}, "/p1": good, "/p2": good}, set())
    tally = cl.run(qs, copy, live, out=lines.append)
    path = str(tmp_path / "compare-last.json")
    cl.write_result(path, tally, cl.exit_code(tally, 3), restarted=True,
                    now=dt.datetime(2026, 12, 21, 21, 10, tzinfo=dt.timezone.utc))
    import json
    result = json.load(open(path))
    assert result == {"finished_at": "2026-12-21T21:10:00+00:00", "exit": 1, "mismatches": ["q0"], "compared": 3,
                      "copy_errors": 0, "live_errors": 0, "copy_restarted": True}
    cl.write_result(str(tmp_path / "missing-folder" / "x.json"), tally, 1, False)  # no folder: skipped quietly


def test_a_copy_that_never_comes_back_is_not_asked_again():
    qs = [{"tool": "search_awards", "kind": "awards", "method": "POST", "path": "/p0", "body": {}, "name": "q0"}]

    def copy(method, path, body):
        raise RuntimeError("down")

    def health():
        raise RuntimeError("down")
    copy.health = health
    sleeps = []
    tally = cl.run(qs, copy, lambda *a: {}, out=lambda line: None)
    tally = cl.ask_errored_again(tally, copy, lambda *a: {}, out=lambda line: None, sleep=sleeps.append)
    assert tally["copy_errors"] == 1 and sum(sleeps) >= cl.HEALTHY_WAIT_SECONDS
    assert cl.exit_code(tally, 1) == 2  # every question errored: nothing compared


def test_a_restart_mid_run_is_seen_from_the_container_start_time(monkeypatch):
    import subprocess
    starts = iter(["2026-12-20T22:30:00Z\n", "2026-12-20T22:36:01Z\n"])
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=next(starts), stderr="")
    monkeypatch.setattr(cl.subprocess, "run", fake_run)
    copy = cl.Copy(container="mcp-copy")
    assert copy.started_at() == "2026-12-20T22:30:00Z" and copy.started_at() == "2026-12-20T22:36:01Z"
    assert calls[0] == ["docker", "inspect", "-f", "{{.State.StartedAt}}", "mcp-copy"]
    assert cl.Copy(url="http://127.0.0.1:8080").started_at() is None
