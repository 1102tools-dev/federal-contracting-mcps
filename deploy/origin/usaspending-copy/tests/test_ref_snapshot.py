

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
