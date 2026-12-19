"""Copy service tests on a tiny fixture copy built with load.py's own schema and upsert.

    pip install starlette pytest && python -m pytest deploy/origin/federal-register-copy/tests
"""
from __future__ import annotations

import datetime as dt
import importlib
import json
import os
import sqlite3
import sys
import time
import urllib.parse

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import load  # noqa: E402

API = "https://www.federalregister.gov/api/v1"
FIELDS = ["document_number", "publication_date", "title"]


def _rec(n: int, pub: str, *, agency="general-services-administration", close=None, kind="Rule"):
    return {"document_number": f"2026-{n:05d}", "publication_date": pub, "title": f"Doc {n}", "type": kind,
            "agencies": [{"slug": agency}], "comments_close_on": close, "topics": [], "cfr_references": [],
            "regulation_id_numbers": [], "docket_ids": []}


@pytest.fixture()
def server(tmp_path, monkeypatch):
    folder = tmp_path / "copy-1"
    folder.mkdir()
    db = load.open_db(str(folder / "copy.sqlite"))
    start = dt.date(2025, 1, 1)
    for i in range(300):
        day = (start + dt.timedelta(days=i)).isoformat()
        close = (start + dt.timedelta(days=i + 400)).isoformat() if i % 10 == 0 else None
        db_agency = "defense-department" if i % 3 == 0 else "general-services-administration"
        load.upsert(db, _rec(i, day, agency=db_agency, close=close, kind="Notice" if i % 2 else "Rule"), {})
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    load.set_meta(db, data_date=(start + dt.timedelta(days=299)).isoformat(), refreshed_at=now,
                  text_coverage=json.dumps({str(y): 1.0 for y in range(1994, 2030)}))
    db.commit()
    db.execute("ANALYZE")
    db.commit()
    db.close()
    (tmp_path / "manifest.json").write_text(json.dumps({"copy": "copy-1"}))
    (tmp_path / "snapshots").mkdir()
    agencies = [{"slug": "general-services-administration", "name": "General Services Administration"},
                {"slug": "defense-department", "name": "Defense Department"}]
    (tmp_path / "snapshots" / "agencies.json").write_text(json.dumps({"saved_at": now, "answer": agencies}))
    monkeypatch.setenv("FEDERAL_REGISTER_COPY_DIR", str(tmp_path))
    monkeypatch.setenv("FEDERAL_REGISTER_COPY_WARM", "0")
    sys.modules.pop("server", None)
    return importlib.import_module("server")


def _search(server, params, order="newest", per_page=20, page=1):
    q = list(params) + [("fields[]", f) for f in FIELDS] + [("per_page", str(per_page)), ("page", str(page)),
                                                            ("order", order)]
    answer, _ = server.answer(f"{API}/documents.json?" + urllib.parse.urlencode(q), False)
    return answer


def test_newest_and_oldest_order(server):
    newest = _search(server, [])
    assert newest["count"] == 300
    assert [r["document_number"] for r in newest["results"][:3]] == ["2026-00299", "2026-00298", "2026-00297"]
    oldest = _search(server, [("conditions[agencies][]", "defense-department")], order="oldest", per_page=5, page=2)
    assert oldest["count"] == 100
    assert [r["document_number"] for r in oldest["results"]] == [f"2026-{i:05d}" for i in range(15, 30, 3)]
    assert "next_page_url" in oldest and "search_after_cursor" in oldest["next_page_url"]


def test_open_comment_filter_sorted_by_publication(server):
    ans = _search(server, [("conditions[comment_date][gte]", "2026-03-01")], order="oldest", per_page=100)
    pubs = [r["publication_date"] for r in ans["results"]]
    assert ans["count"] == len(pubs) and pubs == sorted(pubs) and pubs


def test_small_matches_sort_without_the_date_index(server):
    db = server._db()
    plan = " / ".join(r[3] for r in db.execute(
        "EXPLAIN QUERY PLAN SELECT d.id FROM docs d WHERE d.comments_close >= ? ORDER BY +d.pub ASC, d.number ASC",
        ["2026-03-01"]))
    assert "docs_pub" not in plan, plan
    assert "COVERING INDEX docs_close_pub" in plan, plan


def test_type_facet_reads_an_index_not_the_wide_rows(server):
    db = server._db()
    plan = " / ".join(r[3] for r in db.execute(
        "EXPLAIN QUERY PLAN SELECT type, count(*) FROM (SELECT d.id AS id, d.pub AS pub, d.type AS type FROM docs d)"
        " GROUP BY type"))
    assert "COVERING INDEX" in plan, plan
    answer, _ = server.answer(f"{API}/documents/facets/type", False)
    assert answer == {"RULE": {"count": 150, "name": "Rule"}, "NOTICE": {"count": 150, "name": "Notice"}}


def test_warm_once_reports(server):
    server.warm_once()
    assert server._warm["copy"] == "copy-1" and server._warm["seconds"] is not None


def test_per_page_one_serves_one_and_cursors_from_it(server):
    ans = _search(server, [], per_page=1)
    assert [r["document_number"] for r in ans["results"]] == ["2026-00299"]
    assert ans["total_pages"] == 300
    cursor = urllib.parse.parse_qs(urllib.parse.urlsplit(ans["next_page_url"]).query)["search_after_cursor"][0]
    assert "2026-00299" in __import__("base64").urlsafe_b64decode(cursor + "==").decode()


def test_id_filters_read_the_slim_index(server):
    db = server._db()
    f = server.Filters(db, [("conditions[agencies][]", "defense-department"), ("conditions[type][]", "RULE")],
                       server._ALLOWED_SEARCH, server._meta(db), False)
    frm, where, args = f.sql()
    assert "INDEXED BY docs_slim" in frm
    plan = " / ".join(r[3] for r in db.execute(
        f"EXPLAIN QUERY PLAN SELECT d.id FROM {frm}{where} ORDER BY +d.pub DESC, d.number DESC", args))
    assert "COVERING INDEX docs_slim" in plan and "PRIMARY KEY" not in plan, plan
    ans = _search(server, [("conditions[agencies][]", "defense-department"), ("conditions[type][]", "RULE")],
                  per_page=3)
    assert [r["document_number"] for r in ans["results"]] == ["2026-00294", "2026-00288", "2026-00282"]
    assert ans["count"] == 50
    facet, _ = server.answer(f"{API}/documents/facets/type?conditions%5Bagencies%5D%5B%5D=defense-department", False)
    assert facet == {"RULE": {"count": 50, "name": "Rule"}, "NOTICE": {"count": 50, "name": "Notice"}}
