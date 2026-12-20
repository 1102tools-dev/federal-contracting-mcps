import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))




def test_sub_agency_page_that_always_fails_is_a_gap_not_a_stop(monkeypatch):
    import ref_snapshot as rs

    class FakeHttp:
        errors = []
        def post(self, path, body):
            if "list_agencies" in path:
                return {"sub_agencies": []}
            return {"results": []}
        def get(self, path):
            if "/agency/247/sub_agency/" in path:
                raise RuntimeError("gave up after 3 tries on GET %s: HTTP 503" % path)
            return {"results": [{"name": "Some Office", "code": "1234"}], "page_metadata": {"hasNext": False}}

    gaps = []
    toptier = [{"agency_id": 1, "toptier_code": "247", "agency_name": "Broken Agency", "abbreviation": "BA"},
               {"agency_id": 2, "toptier_code": "012", "agency_name": "Fine Agency", "abbreviation": "FA"}]
    try:
        rs.snap_agencies(FakeHttp(), toptier, [2026], [], gaps)
    except RuntimeError as e:
        raise AssertionError("one failing agency stopped the snapshot: %s" % e)
    except Exception:
        pass  # later steps may need more fake data; the point is no RuntimeError from agency 247
    assert any("agency 247 sub_agency FY2026 skipped" in g for g in gaps)


def test_reply_cut_off_mid_body_is_retried(monkeypatch, tmp_path):
    import http.client
    import io
    import json
    import ref_snapshot as rs

    calls = {"n": 0}

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class Cut(Resp):
        def read(self, *a):
            raise http.client.IncompleteRead(b"{", 100)

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        return Cut(b"") if calls["n"] == 1 else Resp(json.dumps({"ok": True}).encode())

    monkeypatch.setattr(rs.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(rs, "RETRY_WAIT", 0)
    monkeypatch.setattr(rs, "MIN_INTERVAL", 0)
    assert rs.Http(str(tmp_path)).get("/api/v2/x/") == {"ok": True}
    assert calls["n"] == 2


def _agency(i, sub, top="Department of Testing", flag=False):
    return {"id": i, "toptier_flag": flag, "toptier_agency": {"toptier_code": "999", "abbreviation": "DOT",
                                                               "name": top},
            "subtier_agency": {"abbreviation": None, "name": sub}}


class SweepHttp:
    """Fake agency autocompletes over a fixed view, with a small page so the sweep must ask longer texts."""
    def __init__(self, view, limit):
        self.view, self.limit, self.asked = view, limit, []

    def post(self, path, body):
        kind = "awarding" if "awarding" in path else "funding"
        text = body["search_text"].strip().upper()
        self.asked.append((kind, body["search_text"]))
        hits = [r for r, kinds in self.view if kind in kinds and text in r["subtier_agency"]["name"].upper()]
        return {"results": hits[:self.limit]}


def test_sweep_finds_every_agency_even_when_pages_fill(monkeypatch):
    import ref_snapshot as rs
    monkeypatch.setattr(rs, "AC_LIMIT", 2)
    monkeypatch.setattr(rs, "SWEEP_MAX_LEN", 10)
    view = [(_agency(1, "Office A"), {"awarding"}), (_agency(2, "Office B"), {"awarding", "funding"}),
            (_agency(3, "Office C"), {"awarding"}), (_agency(4, "Bureau Z"), {"funding"})]
    http = SweepHttp(view, 2)
    rows, seen, gaps = {}, {}, []
    assert rs.sweep_agencies(http, rows, seen, gaps) == ["awarding", "funding"] and not gaps
    assert {i: sorted(k) for i, k in seen.items()} == {1: ["awarding"], 2: ["awarding", "funding"], 3: ["awarding"],
                                                       4: ["funding"]}
    # "o" fills the page, so "of", "o " ... were asked; "o " itself is never sent (live strips it).
    assert ("awarding", "of") in http.asked and ("awarding", "o ") not in http.asked
    assert ("awarding", "office a") in http.asked


def test_sweep_is_incomplete_when_a_page_stays_full(monkeypatch):
    import ref_snapshot as rs
    monkeypatch.setattr(rs, "AC_LIMIT", 1)
    monkeypatch.setattr(rs, "SWEEP_MAX_LEN", 2)
    view = [(_agency(1, "Same"), {"awarding"}), (_agency(2, "Same"), {"awarding"})]
    rows, seen, gaps = {}, {}, []
    assert rs.sweep_agencies(SweepHttp(view, 1), rows, seen, gaps) == ["funding"]
    assert any("still fills a page" in g for g in gaps)


def test_toptier_snapshot_keeps_live_answer_with_its_time(tmp_path):
    import json
    import ref_snapshot as rs
    answer = {"results": [{"agency_id": 2, "agency_name": "B Agency", "toptier_code": "002", "abbreviation": "B",
                           "agency_slug": "b-agency", "obligated_amount": 5.0},
                          {"agency_id": 1, "agency_name": "A Agency", "toptier_code": "001", "abbreviation": "A",
                           "agency_slug": "a-agency", "obligated_amount": 7.0}]}

    class Http(rs.Http):
        def call(self, method, path, body):
            assert path == rs.TOPTIER_PATH and method == "GET"
            return answer
    rows = rs.snap_toptier(Http(str(tmp_path / "_cache")), str(tmp_path))
    assert [r["agency_id"] for r in rows] == [1, 2] and set(rows[0]) == {"agency_id", "toptier_code", "abbreviation",
                                                                         "agency_name", "agency_slug"}
    saved = json.loads((tmp_path / "toptier_agencies_api.json").read_text())
    assert saved["response"] == answer and saved["path"] == rs.TOPTIER_PATH and saved["fetched_at"]


# ---------------------------------------------------------------------------
# CFDA and glossary snapshots: a fake live that answers by upstream's rules from a table in its own order
# ---------------------------------------------------------------------------

def _cfda_rows(n=40):
    rows = []
    for i in range(n):  # table order scrambled against program number
        num = "%02d.%03d" % (10 + (i * 7) % 30, (i * 37) % 1000)
        rows.append({"program_number": num, "program_title": "Program %s grant" % chr(97 + i % 26),
                     "popular_name": None if i % 3 else "Pop%d" % i})
    return rows


class FakeLive:
    """Http stand-in: CFDA and glossary autocompletes and the glossary list, by upstream's rules."""

    def __init__(self, rows, glossary=None, limit=500, order=None):
        self.rows, self.glossary, self.limit, self.order = rows, glossary or [], limit, order
        self.asked = []

    def __call__(self, method, path, body):
        import ref_snapshot as rs
        self.asked.append((path, (body or {}).get("search_text")))
        if path == rs.CFDA_PATH:
            t = body["search_text"]
            up = t.upper()
            if t.replace(".", "").isnumeric():
                hits = [r for r in self.rows if up in r["program_number"]]
            else:
                hits = [r for r in self.rows if up in r["program_title"].upper()
                        or up in (r["popular_name"] or "").upper()]
            if self.order:
                hits = sorted(hits, key=self.order(t))
            return {"results": hits[:min(self.limit, body["limit"])]}
        if path == rs.GLOSSARY_AC_PATH:
            t = body["search_text"]
            hits = [r for r in self.glossary if t.upper() in r["term"].upper()]
            if self.order:
                hits = sorted(hits, key=self.order(t))
            names = sorted(r["term"] for r in hits)[:body["limit"]]  # live: every match by term, then the limit
            hits = hits[:body["limit"]]
            return {"search_text": t, "results": names, "count": len(names), "matched_terms": hits}
        if path.startswith(rs.GLOSSARY_PATH):
            import urllib.parse
            q = dict(urllib.parse.parse_qsl(path.split("?", 1)[1]))
            page, lim = int(q["page"]), int(q["limit"])
            part = self.glossary[(page - 1) * lim:page * lim]
            return {"page_metadata": {"page": page, "hasNext": page * lim < len(self.glossary)}, "results": part}
        raise AssertionError(path)


def _fake_http(tmp_path, live):
    import ref_snapshot as rs

    class Http(rs.Http):
        def call(self, method, path, body):
            key = self._key(method, path, body)
            if os.path.exists(key):
                self.cache_hits += 1
                return json.load(open(key))["data"]
            if self.max_requests is not None and self.requests >= self.max_requests:
                raise rs.Blocked("request cap")
            self.requests += 1
            data = live(method, path, body)
            self._store(key, 200, data)
            return data
    return Http(str(tmp_path / "_cache"))


import json  # noqa: E402
import os  # noqa: E402


def test_cfda_sweep_finds_every_row_and_proves_the_order(monkeypatch, tmp_path):
    import ref_snapshot as rs
    import ref_answers as ra
    monkeypatch.setattr(rs, "AC_LIMIT", 6)
    rows = _cfda_rows()
    live = FakeLive(rows, limit=6)
    gaps = []
    snap = rs.snap_cfda(_fake_http(tmp_path, live), str(tmp_path), gaps)
    assert snap["complete"] and snap["consistent"] and snap["verified"], gaps
    assert sorted(map(ra.row_key, snap["rows"])) == sorted(map(ra.row_key, rows))
    saved = json.loads((tmp_path / "cfda.json").read_text())
    assert "answers" not in saved and json.loads((tmp_path / "cfda_answers.json").read_text())
    # Every answer the copy gives from the file is live's answer.
    for t in ("10", "1", "0.1", "grant", "program a", "pop1", "zz", "3"):
        try:
            got = ra.cfda_answer(saved, t, 6)
        except ra.Pass:
            continue
        assert got == live("POST", rs.CFDA_PATH, {"search_text": t, "limit": 6}), t
    # A second run within a week only spot-checks: single digits plus a few saved texts.
    live2 = FakeLive(rows, limit=6)
    again = rs.snap_cfda(_fake_http(tmp_path, live2), str(tmp_path), [])
    assert again["verified"] and len(live2.asked) <= 10 + rs.CFDA_SPOT_EXTRA
    # A changed table makes the spot check fall back to a full sweep.
    rows2 = rows[1:] + rows[:1]
    live3 = FakeLive(rows2, limit=6)
    third = rs.snap_cfda(_fake_http(tmp_path, live3), str(tmp_path), [])
    assert len(live3.asked) > 10 + rs.CFDA_SPOT_EXTRA and third["verified"]
    assert third["rows"][-1] == rows[0] or ra.row_key(rows[0]) in map(ra.row_key, third["rows"])


def test_cfda_answers_with_a_rule_the_copy_does_not_know_are_unverified(monkeypatch, tmp_path):
    import ref_snapshot as rs
    monkeypatch.setattr(rs, "AC_LIMIT", 500)
    rows = _cfda_rows(12)
    # Live ordering each answer by title for letters and by number for digits: no single table order fits.
    live = FakeLive(rows, order=lambda t: (lambda r: r["program_number"]) if t.isdigit()
                    else (lambda r: r["program_title"][::-1]))
    gaps = []
    snap = rs.snap_cfda(_fake_http(tmp_path, live), str(tmp_path), gaps, full=True)
    assert not snap["verified"] and gaps


def test_glossary_snapshot_pages_the_list_and_checks_every_answer(monkeypatch, tmp_path):
    import ref_snapshot as rs
    import ref_answers as ra
    monkeypatch.setattr(rs, "GLOSSARY_PAGE", 3)
    terms = ["Obligation", "Award", "Outlay", "Program Activity", "Budget Authority", "Federal Account", "UEI",
             "Treasury Account Symbol (TAS)"]
    gl = [{"term": t, "slug": t.lower(), "data_act_term": None, "plain": "x", "official": None, "resources": None}
          for t in terms]
    live = FakeLive([], glossary=gl)
    gaps = []
    snap = rs.snap_glossary(_fake_http(tmp_path, live), str(tmp_path), gaps)
    assert snap["verified"] and snap["list_terms"] == len(terms), gaps
    assert sum(1 for p, _ in live.asked if p.startswith(rs.GLOSSARY_PATH)) == 3
    saved = json.loads((tmp_path / "glossary.json").read_text())
    for t in ("o", "account", "UEI", "(tas)", "nothing", "a"):
        assert ra.glossary_answer(saved, t, 500) == live("POST", rs.GLOSSARY_AC_PATH,
                                                         {"search_text": t, "limit": 500}), t
    # Live ranking each answer by similarity (not table order): the file is marked unverified.
    ranked = FakeLive([], glossary=gl, order=lambda t: (lambda r: (-r["term"].upper().count(t.upper()), r["term"])))
    gaps = []
    bad = rs.snap_glossary(_fake_http(tmp_path / "x", ranked), str(tmp_path / "x"), gaps)
    assert not bad["verified"] and gaps


def test_merge_order_and_proofs():
    import ref_answers as ra
    rows, edges, ok = ra.merge_order([["a", "b", "d"], ["b", "c", "d"], ["a", "c"]])
    assert ok and rows == ["a", "b", "c", "d"]
    o = ra.Order(len(rows), edges)
    assert o.before(0, 3) and o.before(1, 2) and o.before(0, 2)
    rows, edges, ok = ra.merge_order([["a", "b"], ["b", "a"]])
    assert not ok and edges == []
    rows, edges, ok = ra.merge_order([["a", "c"], ["b", "c"]])
    assert ok and not ra.Order(len(rows), edges).before(0, 1)  # a and b never seen together
    try:
        ra.icontains("SS", "Stra\u00dfe")  # Python upper-cases the sharp s to SS, Postgres does not
        raise AssertionError("should pass")
    except ra.Pass:
        pass
    assert ra.icontains("ABC", "xabcx") and not ra.icontains("ABC", None)


def test_main_runs_the_cfda_and_glossary_parts(monkeypatch, tmp_path):
    import ref_snapshot as rs
    gl = [{"term": t, "slug": t.lower(), "data_act_term": None, "plain": "x", "official": None, "resources": None}
          for t in ("Award", "Outlay", "Obligation")]
    live = FakeLive(_cfda_rows(10), glossary=gl)
    real = rs.Http

    class Http(real):
        def call(self, method, path, body):
            return live(method, path, body)
    monkeypatch.setattr(rs, "Http", Http)
    assert rs.main(["--out", str(tmp_path), "--only", "cfda,glossary"]) == 0
    snap = json.loads((tmp_path / "snapshot.json").read_text())
    assert snap["counts"]["cfda"] == 10 and snap["counts"]["glossary"] == 3
    assert all(c["ok"] for c in snap["known_fact_checks"]) and snap["files"]["cfda"] == "cfda.json"


def test_cfda_sweep_learns_live_page_cap_and_sweeps_by_prefix(monkeypatch, tmp_path):
    """Origin 2026-12-20: live returned fewer than 500 rows for every digit (a page cap), so the old digit sweep
    never went deeper and the letters found rows it had missed: complete false after 36 requests."""
    import ref_snapshot as rs
    import ref_answers as ra
    rows = _cfda_rows(40) + [{"program_number": "10.%03d" % (997 - i * 13), "program_title": "Farm grant %d" % i,
                              "popular_name": None} for i in range(20)]  # 10.xxx fills pages: 10.0, 10.1 ... asked
    live = FakeLive(rows, limit=5)  # live caps at 5 rows whatever the limit (500) asked
    gaps = []
    snap = rs.snap_cfda(_fake_http(tmp_path, live), str(tmp_path), gaps)
    assert snap["page_cap"] == 5 and snap["complete"] and snap["verified"], gaps
    assert sorted(map(ra.row_key, snap["rows"])) == sorted(map(ra.row_key, rows))
    asked = [t for _, t in live.asked]
    assert "10." in asked and any(len(t) == 4 and t.endswith(tuple("0123456789")) for t in asked)
    assert snap["adjacent_pairs"] == len(rows) - 1 and "answers_in_number_order" in snap
    # The copy's answers carry live's cap too.
    saved = json.loads((tmp_path / "cfda.json").read_text())
    multi = 0
    for t in json.loads((tmp_path / "cfda_answers.json").read_text()):
        try:
            got = ra.cfda_answer(saved, t, 500)
        except ra.Pass:
            continue
        assert got == live("POST", rs.CFDA_PATH, {"search_text": t, "limit": 500}) and len(got["results"]) <= 5
        multi += len(got["results"]) > 1
    assert multi


def test_cfda_full_and_first_runs_ask_live_anew(monkeypatch, tmp_path):
    """Origin 2026-12-20: --cfda-full right after a failed run answered from the day's cache (0 requests)."""
    import ref_snapshot as rs
    rows = _cfda_rows(30)
    # A first run that cannot complete (live answers nothing for one prefix) leaves no verified file ...
    class Broken(FakeLive):
        def __call__(self, method, path, body):
            if body and body.get("search_text") == "10.":
                return None
            return super().__call__(method, path, body)
    gaps = []
    first = rs.snap_cfda(_fake_http(tmp_path, Broken(rows, limit=5)), str(tmp_path), gaps)
    assert not first["verified"] and any("'10.' gave no answer" in g for g in gaps)
    # ... so the next daily run sweeps in full again, asking live (not the cache) for every text.
    live = FakeLive(rows, limit=5)
    second = rs.snap_cfda(_fake_http(tmp_path, live), str(tmp_path), [])
    assert second["verified"] and len(live.asked) >= 100
    # --cfda-full on a verified file also asks everything anew; --cfda-resume reuses the day's answers.
    live = FakeLive(rows, limit=5)
    rs.snap_cfda(_fake_http(tmp_path, live), str(tmp_path), [], full=True)
    assert len(live.asked) >= 100
    live = FakeLive(rows, limit=5)
    rs.snap_cfda(_fake_http(tmp_path, live), str(tmp_path), [], full=True, resume=True)
    assert live.asked == []


def _alpha_rows():
    """60 rows under 93. (fills a page of 5 at every depth tried) plus numbers with letters after the dot, which
    no number search can list once "93." is full (origin 2026-12-20: 93.AA1, 93.AR1, 93.CN1, 93.SR0)."""
    rows = _cfda_rows(30)
    rows += [{"program_number": "93.%03d" % (i * 7), "program_title": "Health program %d" % i, "popular_name": None}
             for i in range(25)]
    rows += [{"program_number": "93.%s" % code, "program_title": title, "popular_name": None}
             for code, title in (("AA1", "Alcohol Research Projects"), ("AR1", "Kidney Research"),
                                 ("CN1", "Xenograft Studies"), ("SR0", "Zoonotic Surveillance"))]
    return rows


def test_numbers_with_letters_make_an_open_region_not_a_failure(monkeypatch, tmp_path):
    import ref_snapshot as rs
    import ref_answers as ra
    live = FakeLive(_alpha_rows(), limit=5)
    gaps = []
    snap = rs.snap_cfda(_fake_http(tmp_path, live), str(tmp_path), gaps)
    assert snap["complete"] and snap["verified"], gaps
    assert "93." in snap["open_nodes"] and not snap["titles_complete"] and snap["full_answers"]["93."] == 5
    saved = json.loads((tmp_path / "cfda.json").read_text())
    for text, why in (("kidney", "cfda_titles_incomplete"), ("93", "cfda_numbers_incomplete"),
                      ("1", "cfda_numbers_incomplete"), ("3.", "cfda_numbers_incomplete")):
        try:
            ra.cfda_answer(saved, text, 10)
            raise AssertionError(text)
        except ra.Pass as e:
            assert str(e) == why, text
    # A number under a region swept to the end answers.
    got = ra.cfda_answer(saved, "93.007", 10)
    assert got == live("POST", rs.CFDA_PATH, {"search_text": "93.007", "limit": 10})
    # Rule checks: a digit run short enough to follow the letter could match 93.AA1; with a dot it cannot.
    assert not ra.numbers_covered("1", ["93."]) and not ra.numbers_covered("93.", ["93."])
    assert ra.numbers_covered("93.7", ["93."]) and ra.numbers_covered("123", ["93.1"])
    assert ra.in_open("93.AA1", ["93."]) and not ra.in_open("93.123", ["93."]) and ra.in_open("93.1A", ["93.1"])


def test_a_row_outside_every_number_region_is_a_gap(monkeypatch, tmp_path):
    import ref_snapshot as rs
    # A normal NN. number that no number search listed is a real gap (here live hides it from number searches).
    rows = _cfda_rows(40) + [{"program_number": "77.001", "program_title": "Jobs hidden", "popular_name": None}]

    class Hiding(FakeLive):
        def __call__(self, method, path, body):
            out = super().__call__(method, path, body)
            if body["search_text"].replace(".", "").isnumeric():
                out = {"results": [r for r in out["results"] if r["program_number"] != "77.001"]}
            return out
    gaps = []
    snap = rs.snap_cfda(_fake_http(tmp_path, Hiding(rows, limit=5)), str(tmp_path), gaps)
    assert not snap["complete"] and any("outside every swept program-number region" in g for g in gaps), gaps


def test_odd_program_numbers_are_known_rows_and_texts_matching_them_pass(tmp_path):
    """Origin 2026-12-20: live holds {'program_number': 'null.001', ...}, found only by the 'x' probe."""
    import ref_snapshot as rs
    import ref_answers as ra
    odd = {"program_number": "null.001", "program_title": "Intelligence Community Centers for Academic Excellence",
           "popular_name": "IC CAE Program"}
    rows = _cfda_rows(40) + [odd]
    live = FakeLive(rows, limit=5)
    gaps = []
    snap = rs.snap_cfda(_fake_http(tmp_path, live), str(tmp_path), gaps)
    assert snap["complete"] and snap["verified"] and snap["odd_rows"] == [odd], gaps
    saved = json.loads((tmp_path / "cfda.json").read_text())
    for text in ("intelligence", "ic cae", "excellence", ".001", "001"):
        try:
            ra.cfda_answer(saved, text, 10)
            raise AssertionError(text)
        except ra.Pass as e:
            assert str(e) == "cfda_odd_row", (text, str(e))
    assert ra.normal_number("10.555") and ra.normal_number("93.AA1") and not ra.normal_number("null.001")
    got = ra.cfda_answer(saved, "grant b", 10)  # matches no odd row: answered
    assert got == live("POST", rs.CFDA_PATH, {"search_text": "grant b", "limit": 10})


def test_title_sweep_closes_the_open_regions(monkeypatch, tmp_path):
    import ref_snapshot as rs
    import ref_answers as ra
    rows = _alpha_rows()
    live = FakeLive(rows, limit=5)
    gaps = []
    snap = rs.snap_cfda(_fake_http(tmp_path, live), str(tmp_path), gaps, titles=True)
    assert snap["titles_complete"] and snap["open_nodes"] == [] and snap["verified"], gaps
    assert sorted(map(ra.row_key, snap["rows"])) == sorted(map(ra.row_key, rows))
    saved = json.loads((tmp_path / "cfda.json").read_text())
    got = ra.cfda_answer(saved, "kidney", 10)
    assert got == live("POST", rs.CFDA_PATH, {"search_text": "kidney", "limit": 10})
    # A request cap stops the title sweep cleanly: the number snapshot is still written, titles stay incomplete.
    gaps = []
    plain = rs.snap_cfda(_fake_http(tmp_path / "plain", FakeLive(rows, limit=5)), str(tmp_path / "plain"), [])
    http = _fake_http(tmp_path / "capped", FakeLive(rows, limit=5))
    http.max_requests = plain["requests"] + 20  # room for the number sweep and a few title texts
    capped = rs.snap_cfda(http, str(tmp_path / "capped"), gaps, titles=True)
    assert not capped["titles_complete"] and capped["open_nodes"] and any("title sweep stopped" in g for g in gaps)


class AgencyHttp:
    """Fake live answers for snap_agencies: two agency rows, their sub-tier codes from the office autocomplete, and
    the top-tier table ids from bulk_download/list_agencies (live's shape: cfo_agencies / other_agencies)."""
    def __init__(self, lists):
        self.lists, self.asked = lists, []
        self.view = [{"id": 1173, "toptier_flag": True, "toptier_agency": {"toptier_code": "097", "abbreviation": "DOD",
                                                                           "name": "Department of Defense"},
                      "subtier_agency": {"abbreviation": "DOD", "name": "Department of Defense"}},
                     {"id": 1174, "toptier_flag": False, "toptier_agency": {"toptier_code": "097", "abbreviation": "DOD",
                                                                            "name": "Department of Defense"},
                      "subtier_agency": {"abbreviation": "USN", "name": "Department of the Navy"}}]

    def post(self, path, body):
        self.asked.append((path, body))
        if "list_agencies" in path:
            return {"sub_agencies": []} if "agency" in body else self.lists.get(body["type"])
        if "agency_office" in path:
            return {"results": {"subtier_agency": [{"name": "Department of the Navy", "code": "1700"},
                                                   {"name": "Department of Defense", "code": "9700"}]}}
        text = body["search_text"].strip().upper()
        return {"results": [r for r in self.view if text in r["subtier_agency"]["name"].upper()]}

    def get(self, path):
        return {"results": [], "page_metadata": {"hasNext": False}}


def _lists(dod_id=126):
    dod = {"name": "Department of Defense", "toptier_agency_id": dod_id, "toptier_code": "097"}
    va = {"name": "Department of Veterans Affairs", "toptier_agency_id": 37, "toptier_code": "036"}
    return {"award_agencies": {"agencies": {"cfo_agencies": [dod, va], "other_agencies": []}},
            "account_agencies": {"agencies": {"cfo_agencies": [va], "other_agencies": [dod]}}}


def test_agency_snapshot_keeps_the_top_tier_table_ids():
    # Live's sub-agency category rows carry the top-tier agency's own table id (DoD 126, not 1173); list_agencies
    # without an agency lists it for every top tier (two requests). The server answers those categories only while
    # toptier_ids_verified is true.
    import ref_snapshot as rs
    toptier = [{"agency_id": 1173, "toptier_code": "097", "agency_name": "Department of Defense", "abbreviation": "DOD"}]
    http = AgencyHttp(_lists())
    snap = rs.snap_agencies(http, toptier, [2026], [], [])
    assert snap["toptier_ids_verified"] is True and snap["toptier_agency_ids"] == {"036": 37, "097": 126}
    rows = {r["id"]: r for r in snap["rows"]}
    assert rows[1174]["toptier_agency_id"] == 126 and rows[1174]["subtier_code"] == "1700"
    assert [b for p, b in http.asked if "list_agencies" in p and "agency" not in b] == [
        {"type": "award_agencies"}, {"type": "account_agencies"}]
    checks = {c["fact"]: c["ok"] for c in rs.verify_agencies(snap)}
    assert checks["Department of Defense (097) -> top-tier table id 126"] is True

    # A known id that does not match, or the lists missing: not verified (the copy passes those categories).
    snap = rs.snap_agencies(AgencyHttp(_lists(dod_id=1173)), toptier, [2026], [], [])
    assert snap["toptier_ids_verified"] is False
    gaps = []
    snap = rs.snap_agencies(AgencyHttp({}), toptier, [2026], [], gaps)
    assert snap["toptier_ids_verified"] is False and all(r["toptier_agency_id"] is None for r in snap["rows"])
    assert any("list_agencies award_agencies gave no agency list" in g for g in gaps)
    # The two lists disagree on a code: that code is left out.
    bad = _lists()
    bad["account_agencies"]["agencies"]["other_agencies"] = [{"name": "Department of Defense",
                                                              "toptier_agency_id": 999, "toptier_code": "097"}]
    gaps = []
    snap = rs.snap_agencies(AgencyHttp(bad), toptier, [2026], [], gaps)
    assert "097" not in snap["toptier_agency_ids"] and snap["toptier_ids_verified"] is False
    assert any("097 has two different ids" in g for g in gaps)
