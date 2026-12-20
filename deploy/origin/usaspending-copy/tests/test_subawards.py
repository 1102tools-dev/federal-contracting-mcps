"""Subaward copy tests: build_subawards.py on synthetic downloads laid out as get_subawards.sh leaves them (CSV headers
from usaspending-api's subaward download columns, tests/fixtures), the query service's /subawards/,
/awards/count/subaward/{id}/ and award detail subaward totals (USASPENDING_SUBAWARDS_DB) beside the contracts fixture
copy from test_server.py, and get_subawards.sh's TAIL window against a local stand-in. Offline only.
"""
from __future__ import annotations

import csv
import datetime as dt
import http.server
import importlib
import json
import os
import shutil
import subprocess
import sys
import threading
import zipfile
from types import SimpleNamespace

import duckdb
import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import build_subawards as bs  # noqa: E402

FIX = os.path.join(HERE, "fixtures")


def _header(name: str) -> list[str]:
    with open(os.path.join(FIX, name), newline="") as f:
        return next(csv.reader(f))


C_HEADER = _header("subawards_contracts_header.csv")
A_HEADER = _header("subawards_assistance_header.csv")
TODAY = dt.date.today()
RECENT = TODAY - dt.timedelta(days=30)
STAMP = (TODAY - dt.timedelta(days=1)).isoformat() + "_H01M02S03123456"
TO1, TO2 = "CONT_AWD_TO1_4732_GS00Q14_4732", "CONT_AWD_TO2_4732_GS00Q14_4732"
IDV, BPA, CALL = "CONT_IDV_GS00Q14_4732", "CONT_IDV_BPA1_4732", "CONT_AWD_CALL1_4732_BPA1_4732"
SUBS = "/api/v2/subawards/"


def sub(key, number, amount, date, name="SUB ONE LLC", desc="WIDGETS", base=None, **kw):
    r = {"prime_award_unique_key": key, "subaward_number": number, "subaward_amount": amount,
         "subaward_action_date": str(date), "subawardee_name": name, "subaward_description": desc,
         "prime_award_base_action_date": str(base or RECENT), "subaward_sam_report_id": f"R-{number}"}
    r.update(kw)
    return r


def write_csv(path: str, header: list[str], rows: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, header)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in header})


def add_window(folder, label: str, contracts: list[dict], assistance: list[dict] | None = None,
               stamp: str = STAMP, done_rows: int | None = None) -> None:
    """A window as get_subawards.sh leaves it: DIR/zips/{label}_<USAspending's name>.zip and a done.log line."""
    folder = str(folder)
    os.makedirs(os.path.join(folder, "zips"), exist_ok=True)
    assistance = assistance or []
    rel = f"zips/{label}_All_Subawards_{stamp}.zip"
    tmp = os.path.join(folder, "tmp.csv")
    with zipfile.ZipFile(os.path.join(folder, rel), "w", zipfile.ZIP_DEFLATED) as z:
        write_csv(tmp, C_HEADER, contracts)
        z.write(tmp, f"All_Contracts_Subawards_{stamp[:20]}_1.csv")
        write_csv(tmp, A_HEADER, assistance)
        z.write(tmp, f"All_Assistance_Subawards_{stamp[:20]}_1.csv")
    os.remove(tmp)
    rows = len(contracts) + len(assistance) if done_rows is None else done_rows
    with open(os.path.join(folder, "done.log"), "a") as f:
        f.write(f"done {label} {rows} rows {rel} 1 MB\n")


def _fy(d: dt.date) -> int:
    return d.year + (d.month >= 10)


def tail_label(today: dt.date = TODAY) -> tuple[str, dt.date, dt.date]:
    m = today.month - (today.month - 10) % 3
    start = dt.date(today.year, m, 1)
    end = start + dt.timedelta(days=366)
    return f"TAIL{start}_{end}_{today}", start, end


def fixture_rows() -> dict[str, list[dict]]:
    """{label: contract rows}: whole fiscal years FY2015 to last year, the ended quarters of this one, a tail."""
    tl, ts, _te = tail_label()
    out: dict[str, list[dict]] = {}
    for fy in range(2015, _fy(TODAY)):
        out[f"FY{fy}"] = []
    for q in range(1, 5):
        label = f"FY{_fy(TODAY)}Q{q}"
        if bs.window_dates(label)[1] < ts:
            out[label] = []
    out["FY2016"] = [sub(IDV, "S-100", "1000.00", "2016-03-01", base="2015-01-05", name="ALPHA SUBS INC"),
                     sub(IDV, "S-101", "250.50", "2016-04-01", base="2015-01-05", name="BRAVO SUBS INC")]
    out["FY2020"] = [sub(BPA, "B-1", "5.00", "2020-02-01", base="2020-01-01"),
                     sub(BPA, "B-2", "6.00", "2020-03-01", base="2019-12-31")]
    rows = [sub(TO2, "N-3", "300.00", RECENT, name="CHARLIE LLC", desc="CABLES"),
            sub(TO2, "N-1", "100.00", RECENT, name="ALPHA LLC", desc="BOLTS"),
            sub(TO2, "N-2", "200.00", RECENT + dt.timedelta(days=1), name="BRAVO LLC", desc="NUTS"),
            # The same report twice (identical as displayed): its order cannot matter.
            sub(TO2, "N-4", "50.00", RECENT, name="DELTA LLC", desc="WASHERS"),
            sub(TO2, "N-4", "50.00", RECENT, name="DELTA LLC", desc="WASHERS"),
            sub(TO2, "N-5", "0.00", RECENT, name="", desc="")]
    # Rows dated in the tail go there; dated earlier, into the window holding them.
    for r in rows:
        d = dt.date.fromisoformat(r["subaward_action_date"])
        label = tl if d >= ts else next(lb for lb in out if lb != tl and bs.window_dates(lb)[0] <= d
                                        <= bs.window_dates(lb)[1])
        out.setdefault(label, []).append(r)
    out.setdefault(tl, [])
    return out


def build_fixture(folder, rows=None, allow_empty=True) -> str:
    folder = str(folder)
    rows = fixture_rows() if rows is None else rows
    for label, rs in rows.items():
        if rs or label.startswith("TAIL") or allow_empty:
            add_window(folder, label, rs, assistance=[sub("ASST_NON_X_1", "G-1", "9.00", bs.window_dates(label)[0])]
                       if label == "FY2016" else None)
    out = os.path.join(folder, "subawards.duckdb")
    bs.build(SimpleNamespace(dir=folder, stage_dir=os.path.join(folder, "stage"), out=out, allow_empty=True,
                             threads=1, memory="256MB"))
    return out


# ---------------------------------------------------------------------------
# Loader
# ---------------------------------------------------------------------------

def test_window_labels():
    assert bs.window_dates("FY2011Q1")[:2] == (dt.date(2010, 10, 1), dt.date(2010, 12, 31))
    assert bs.window_dates("FY2011P05")[:2] == (dt.date(2011, 2, 1), dt.date(2011, 2, 28))
    assert bs.window_dates("FY2012")[:2] == (dt.date(2011, 10, 1), dt.date(2012, 9, 30))
    assert bs.window_dates("TAIL2026-10-01_2027-10-02_2026-12-20") == (
        dt.date(2026, 10, 1), dt.date(2027, 10, 2), "tail", "2026-12-20")
    with pytest.raises(ValueError):
        bs.window_dates("FY2011P13")


def test_build_keeps_every_column_and_reconciles(tmp_path):
    out = build_fixture(tmp_path)
    con = duckdb.connect(out, read_only=True)
    cols = [r[0] for r in con.execute("DESCRIBE sub_contract").fetchall()]
    assert all(c in cols for c in C_HEADER) and {"sa_key", "sa_amount", "sa_action_date", "sa_base_date"} <= set(cols)
    assert con.execute("SELECT count(*) FROM sub_contract").fetchone()[0] == 10
    assert con.execute("SELECT count(*) FROM sub_assistance").fetchone()[0] == 1
    assert con.execute("SELECT n, total::VARCHAR FROM sub_award WHERE sa_key = ?", [TO2]).fetchone() == (6, "700.00")
    meta = bs.read_meta(con)
    con.close()
    tl, ts, te = tail_label()
    assert meta["data_date"] == STAMP[:10] and meta["coverage"] == [["2014-10-01", str(te)]]
    assert meta["tail"] == {"label": tl, "start": str(ts), "end": str(te), "asked": str(TODAY)}
    report = bs.verify_file(out, str(tmp_path), recount=True)
    assert report["ok"], report["problems"]
    assert report["contract_rows"] == 10 and report["awards"] == 3


def test_build_is_resumable(tmp_path):
    out = build_fixture(tmp_path)
    stamp = os.path.getmtime(os.path.join(tmp_path, "stage", "FY2016.json"))
    bs.build(SimpleNamespace(dir=str(tmp_path), stage_dir=os.path.join(tmp_path, "stage"), out=out, allow_empty=True,
                             threads=1, memory="256MB"))
    assert os.path.getmtime(os.path.join(tmp_path, "stage", "FY2016.json")) == stamp
    assert bs.verify_file(out, str(tmp_path))["ok"]


def test_stage_counts_quoted_line_breaks_once(tmp_path):
    add_window(tmp_path, "FY2016", [sub(IDV, "S-1", "1.00", "2016-01-02", desc="LINE ONE\nLINE \"TWO\"")])
    out = os.path.join(tmp_path, "s.duckdb")
    bs.build(SimpleNamespace(dir=str(tmp_path), stage_dir=os.path.join(tmp_path, "stage"), out=out, allow_empty=False,
                             threads=1, memory="256MB"))
    con = duckdb.connect(out, read_only=True)
    assert con.execute("SELECT subaward_description FROM sub_contract").fetchone()[0] == 'LINE ONE\nLINE "TWO"'
    con.close()


@pytest.mark.parametrize("rows,done,msg", [
    ([sub(IDV, "S-1", "abc", "2016-01-02")], None, "do not parse"),
    ([sub(IDV, "S-1", "1.00", "2019-01-02")], None, "outside"),
    ([sub(IDV, "S-1", "1.00", "2016-01-02")], 5, "done.log says 5"),
    ([sub(IDV, "S-1", "1.00", "2016-01-02", prime_award_base_action_date="")], None, "no prime award base"),
])
def test_stage_stops(tmp_path, rows, done, msg):
    add_window(tmp_path, "FY2016", rows, done_rows=done)
    with pytest.raises(SystemExit, match=msg):
        bs.stage(SimpleNamespace(dir=str(tmp_path), stage_dir=os.path.join(tmp_path, "stage"), allow_empty=False))


def test_stage_refuses_empty_windows_unless_told(tmp_path):
    (tmp_path / "done.log").write_text("empty FY2016\n")
    with pytest.raises(SystemExit, match="empty windows"):
        bs.stage(SimpleNamespace(dir=str(tmp_path), stage_dir=os.path.join(tmp_path, "stage"), allow_empty=False))


def test_overlapping_windows_stop(tmp_path):
    add_window(tmp_path, "FY2016", [])
    add_window(tmp_path, "FY2016Q2", [])
    with pytest.raises(SystemExit, match="overlap"):
        bs.stage(SimpleNamespace(dir=str(tmp_path), stage_dir=os.path.join(tmp_path, "stage"), allow_empty=False))


def test_tail_rows_covered_by_a_later_quarter_are_dropped(tmp_path):
    """A tail asked in FY2026 Q1, then the quarter itself once it ended: the quarter's rows win, the tail's rows of
    those days are dropped, and only the newest tail is read."""
    add_window(tmp_path, "TAIL2025-10-01_2026-10-02_2025-11-01", [sub(TO2, "OLD", "1.00", "2025-10-05")])
    add_window(tmp_path, "TAIL2025-10-01_2026-10-02_2025-12-01",
               [sub(TO2, "T-1", "1.00", "2025-10-05"), sub(TO2, "T-2", "2.00", "2026-02-01")])
    add_window(tmp_path, "FY2026Q1", [sub(TO2, "Q-1", "1.00", "2025-10-05")])
    out = os.path.join(tmp_path, "s.duckdb")
    bs.build(SimpleNamespace(dir=str(tmp_path), stage_dir=os.path.join(tmp_path, "stage"), out=out, allow_empty=False,
                             threads=1, memory="256MB"))
    con = duckdb.connect(out, read_only=True)
    assert sorted(r[0] for r in con.execute("SELECT subaward_number FROM sub_contract").fetchall()) == ["Q-1", "T-2"]
    meta = bs.read_meta(con)
    con.close()
    assert meta["coverage"] == [["2025-10-01", "2026-10-02"]] and meta["tail"]["start"] == "2026-01-01"
    assert bs.verify_file(out, str(tmp_path), recount=True)["ok"]


def test_verify_finds_a_broken_file(tmp_path):
    out = build_fixture(tmp_path)
    con = duckdb.connect(out)
    con.execute("UPDATE sub_award SET n = n + 1 WHERE sa_key = ?", [TO2])
    con.execute("DELETE FROM sub_contract WHERE subaward_number = 'S-100'")
    con.close()
    problems = bs.verify_file(out, str(tmp_path))["problems"]
    assert any("sub_award sums" in p for p in problems) and any("FY2016" in p for p in problems)


# ---------------------------------------------------------------------------
# Query service
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def srv(tmp_path_factory):
    import test_server
    tmp = tmp_path_factory.mktemp("copy-subawards")
    db = build_fixture(tmp / "subawards")
    env = {"USASPENDING_COPY_DIR": str(tmp), "USASPENDING_COPY_WARM": "0", "USASPENDING_COPY_THREADS": "1",
           "USASPENDING_COPY_MEMORY": "256MB", "USASPENDING_SUBAWARDS_DB": db, "USASPENDING_FILEC_DB": "",
           "USASPENDING_COPY_INEXACT": "", "USASPENDING_COPY_TEMP_DIR": str(tmp)}
    saved = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    import filec
    import server
    import subawards
    importlib.reload(filec)
    importlib.reload(subawards)
    server = importlib.reload(server)
    test_server._build(tmp, server)
    server.SNAP.refresh()
    yield server
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    importlib.reload(filec)
    importlib.reload(subawards)
    importlib.reload(server)


def ask(srv, method, path, body=None):
    srv.SNAP.loaded_at = 0
    srv._CACHE.clear()
    return srv._answer_sync(method, path, {}, body or {})


def subs(srv, award=TO2, **kw):
    return ask(srv, "POST", SUBS, {"award_id": award, "sort": "amount", "order": "desc", "limit": 25, "page": 1, **kw})


def test_search_answers_like_live(srv):
    got = subs(srv, sort="subaward_number", order="asc", limit=3)
    a = got["answer"]
    assert got["data_date"] == STAMP[:10]  # older than the contracts copy's date: the answer carries it
    assert list(a) == ["page_metadata", "results"]
    assert a["page_metadata"] == {"page": 1, "next": 2, "previous": None, "hasNext": True, "hasPrevious": False}
    assert list(a["results"][0]) == ["id", "subaward_number", "description", "action_date", "amount", "recipient_name"]
    assert a["results"][0] == {"id": None, "subaward_number": "N-1", "description": "BOLTS",
                               "action_date": str(RECENT), "amount": 100.0, "recipient_name": "ALPHA LLC"}
    assert [r["subaward_number"] for r in a["results"]] == ["N-1", "N-2", "N-3"]
    p2 = subs(srv, sort="subaward_number", order="asc", limit=3, page=2)["answer"]
    assert [r["subaward_number"] for r in p2["results"]] == ["N-4", "N-4", "N-5"]
    assert p2["page_metadata"] == {"page": 2, "next": None, "previous": 1, "hasNext": False, "hasPrevious": True}
    assert subs(srv, page=9)["answer"] == {"page_metadata": {"page": 9, "next": None, "previous": 8, "hasNext": False,
                                                             "hasPrevious": True}, "results": []}


def test_search_sorts_and_nulls(srv):
    a = subs(srv)["answer"]["results"]
    assert [r["amount"] for r in a] == [300.0, 200.0, 100.0, 50.0, 50.0, 0.0]
    assert a[-1]["recipient_name"] is None and a[-1]["description"] is None
    # recipient_name asc: NULLS FIRST, as Postgres orders ascending.
    names = [r["recipient_name"] for r in subs(srv, sort="recipient_name", order="asc")["answer"]["results"]]
    assert names == [None, "ALPHA LLC", "BRAVO LLC", "CHARLIE LLC", "DELTA LLC", "DELTA LLC"]
    names = [r["recipient_name"] for r in subs(srv, sort="recipient_name", order="desc")["answer"]["results"]]
    assert names[-1] is None


def test_search_passes_on_ties_that_matter(srv):
    # action_date: four rows on RECENT read differently; their order is live's broker id order.
    assert subs(srv, sort="action_date") == {"pass": "sort_ties"}
    # The tie group sits past the page: the page is fixed.
    assert subs(srv, sort="action_date", order="desc", limit=1)["answer"]["results"][0]["subaward_number"] == "N-2"


def test_search_request_shapes_that_pass(srv):
    assert subs(srv, award=None) == {"pass": "subawards_all_awards"}
    assert subs(srv, award="12345") == {"pass": "award_id_form"}
    assert subs(srv, award=12345) == {"pass": "award_id_form"}
    assert subs(srv, sort="id") == {"pass": "subawards_sort"}
    assert subs(srv, limit=101) == {"pass": "subawards_paging"}
    assert subs(srv, extra=1) == {"pass": "subawards_body"}
    assert subs(srv, award="ASST_NON_X_1") == {"pass": "award_id_form"}
    assert subs(srv, award="CONT_AWD_NOPE_4732_-NONE-_-NONE-") == {"pass": "award_not_in_copy"}


def test_count_and_award_rules(srv):
    count = "/api/v2/awards/count/subaward/{}/"
    assert ask(srv, "GET", count.format(TO2))["answer"] == {"subawards": 6}
    assert ask(srv, "GET", count.format(IDV))["answer"] == {"subawards": 2}
    assert ask(srv, "GET", count.format(CALL))["answer"] == {"subawards": 0}  # base on RECENT, no rows
    # TO1 began 2003-02-01: the bulk files leave its subawards out.
    assert ask(srv, "GET", count.format(TO1)) == {"pass": "subaward_award_before_index"}
    # BPA1's rows name two base action dates: something is off.
    assert ask(srv, "GET", count.format(BPA)) == {"pass": "subaward_base_dates"}
    assert ask(srv, "GET", count.format("123")) == {"pass": "award_id_form"}


def test_award_detail_subaward_fields(srv, monkeypatch):
    path = f"/api/v2/awards/{TO2}/"
    assert ask(srv, "GET", path) == {"pass": "award_detail_needs_file_c"}
    monkeypatch.setattr(srv, "INEXACT", {"award_detail"})
    a = ask(srv, "GET", path)["answer"]
    assert (a["subaward_count"], a["total_subaward_amount"]) == (6, 700.0)
    a = ask(srv, "GET", f"/api/v2/awards/{CALL}/")["answer"]
    assert (a["subaward_count"], a["total_subaward_amount"]) == (0, None)
    a = ask(srv, "GET", f"/api/v2/awards/{TO1}/")["answer"]
    assert (a["subaward_count"], a["total_subaward_amount"]) == (None, None)


def test_award_detail_reason_lists_what_is_missing(srv, monkeypatch):
    monkeypatch.setattr(srv.fc, "DB_PATH", "x.duckdb")
    # Both copies on: award_detail.py goes on to the award itself (this fixture's award description is not its
    # earliest transaction's, so it passes for that).
    assert ask(srv, "GET", f"/api/v2/awards/{TO2}/") == {"pass": "award_description_differs"}
    monkeypatch.setattr(srv.sa, "DB_PATH", "")
    assert ask(srv, "GET", f"/api/v2/awards/{TO2}/") == {"pass": "award_detail_needs_subawards"}


def test_freshness_and_coverage(srv, monkeypatch):
    count = f"/api/v2/awards/count/subaward/{TO2}/"
    monkeypatch.setattr(srv.sa, "MAX_AGE_DAYS", 0)
    assert ask(srv, "GET", count) == {"pass": "subawards_stale"}
    monkeypatch.setattr(srv.sa, "MAX_AGE_DAYS", 3)
    meta = dict(srv.sa.ready()[1])
    key = srv.sa._STATE["key"]
    try:
        # A gap in the windows (a month that failed, October 2015): TO2 began after it and is answered; the IDV
        # began before it and passes.
        srv.sa._STATE["meta"] = {**meta, "ranges": [(dt.date(2014, 10, 1), dt.date(2015, 9, 30)),
                                                    (dt.date(2015, 11, 1), meta["tail_end"])]}
        assert ask(srv, "GET", count)["answer"] == {"subawards": 6}
        assert ask(srv, "GET", f"/api/v2/awards/count/subaward/{IDV}/") == {"pass": "subaward_window_missing"}
        # A gap inside the award's life: passes.
        srv.sa._STATE["meta"] = {**meta, "ranges": [(dt.date(2014, 10, 1), RECENT + dt.timedelta(days=5)),
                                                    (RECENT + dt.timedelta(days=7), meta["tail_end"])]}
        assert ask(srv, "GET", count) == {"pass": "subaward_window_missing"}
        srv.sa._STATE["meta"] = {**meta, "tail_end": None}
        assert ask(srv, "GET", count) == {"pass": "subawards_no_tail"}
    finally:
        srv.sa._STATE.update(meta=None, key=None)
    assert key is not None


def test_health_reports_subawards(srv):
    from starlette.testclient import TestClient
    h = TestClient(srv.app).get("/health").json()
    assert h["subawards"]["enabled"] is True and h["subawards"]["ready"] is True
    assert h["subawards"]["data_date"] == STAMP[:10]


def test_stats_patterns(srv):
    assert srv._path_pattern("GET", f"/api/v2/awards/count/subaward/{TO2}/") == "/api/v2/awards/count/subaward/{id}/"
    assert srv._path_pattern("POST", SUBS) == SUBS


def test_off_without_the_file(srv, monkeypatch):
    monkeypatch.setattr(srv.sa, "DB_PATH", "")
    assert subs(srv) == {"pass": "subawards_off"}


# ---------------------------------------------------------------------------
# compare_live
# ---------------------------------------------------------------------------

def test_compare_live_asks_subawards():
    import compare_live as cl
    qs = cl.queries(dt.date(2026, 12, 20))
    s = [q for q in qs if q["tool"] == "search_subawards"]
    c = [q for q in qs if q["tool"] == "get_award_subaward_count"]
    assert len(s) >= 6 and all(q["path"] == SUBS and q["kind"] == "exact" for q in s)
    assert {q["body"]["sort"] for q in s} >= {"amount", "action_date", "subaward_number", "recipient_name",
                                              "description"}
    assert len(c) >= 4 and all(q["path"].startswith("/api/v2/awards/count/subaward/CONT_") for q in c)
    live = {"page_metadata": {"page": 1, "hasNext": False}, "results": [{"id": 1191, "subaward_number": "A",
                                                                          "amount": 5.0}]}
    copy = {"page_metadata": {"page": 1, "hasNext": False}, "results": [{"id": None, "subaward_number": "A",
                                                                          "amount": 5.0}]}
    assert cl.cmp_exact(live, copy) == []
    assert cl.cmp_exact(live, {**copy, "results": [{**copy["results"][0], "amount": 6.0}]})


# ---------------------------------------------------------------------------
# get_subawards.sh TAIL=1 against a local stand-in for USAspending (no request leaves this machine)
# ---------------------------------------------------------------------------

class _Stub(http.server.BaseHTTPRequestHandler):
    bodies: list = []
    zip_bytes = b""

    def log_message(self, *a):
        pass

    def _json(self, obj):
        data = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        _Stub.bodies.append(json.loads(self.rfile.read(n)))
        self._json({"status_url": f"http://127.0.0.1:{self.server.server_port}/status"})

    def do_GET(self):
        if self.path.startswith("/status"):
            self._json({"status": "finished", "total_rows": 1,
                        "file_url": f"http://127.0.0.1:{self.server.server_port}/f/All_Subawards_{STAMP}.zip"})
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(_Stub.zip_bytes)))
        self.end_headers()
        self.wfile.write(_Stub.zip_bytes)


@pytest.mark.skipif(not (shutil.which("bash") and shutil.which("curl")), reason="needs bash and curl")
def test_get_subawards_tail_window(tmp_path):
    src = tmp_path / "src"
    add_window(src, "FY2016", [sub(TO2, "T-1", "1.00", "2016-01-02")])
    _Stub.zip_bytes = (src / "zips" / f"FY2016_All_Subawards_{STAMP}.zip").read_bytes()
    _Stub.bodies = []
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    run = tmp_path / "run"
    run.mkdir()
    (run / "done.log").write_text("done FY2011 5 rows zips/x.zip 1 MB\n")  # the only year asked: done already
    env = {**os.environ, "USASPENDING_API": f"http://127.0.0.1:{httpd.server_port}", "YEARS": "2011", "TAIL": "1",
           "TODAY": "2026-12-20", "GAP": "2", "PAUSE_FILE": str(tmp_path / "no-pause")}
    script = os.path.join(os.path.dirname(HERE), "get_subawards.sh")
    try:
        r = subprocess.run(["bash", script, str(run)], env=env, capture_output=True, text=True, timeout=60)
    finally:
        httpd.shutdown()
    assert r.returncode == 0, (r.stdout, r.stderr, (run / "run.log").read_text())
    assert len(_Stub.bodies) == 1
    f = _Stub.bodies[0]["filters"]
    assert f["date_range"] == {"start_date": "2026-10-01", "end_date": "2027-10-02"} and f["date_type"] == "action_date"
    label = "TAIL2026-10-01_2027-10-02_2026-12-20"
    done = (run / "done.log").read_text().splitlines()[-1]
    assert done.startswith(f"done {label} 1 rows zips/{label}_All_Subawards_")
    assert bs.read_done(str(run))[label]["kind"] == "tail"
