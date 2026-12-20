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
