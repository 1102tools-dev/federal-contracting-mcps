"""filec_refresh.py (monthly File C refresh, one download per agency) and get_subawards.sh's pacing rules, offline:
USAspending is a fake opener serving zips made here; builds run for real with this Python (--local)."""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import sys
import urllib.error

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)

import build_filec  # noqa: E402
import filec_refresh  # noqa: E402
from test_filec import GSA, TO1, TO2, VA, agency_zip, row, write_csv  # noqa: E402

STAMP = "2026-12-20_H11M44S13718084"


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeAPI:
    """USAspending's download endpoints for a few agencies. plan: {agency id: "rows" | "empty" | "fail" | "block" |
    "denied"}; zips: {(fy, agency id): zip bytes}. Records each call with the fake clock's time."""

    def __init__(self, plan, zips, clock):
        self.plan, self.zips, self.clock, self.calls = plan, zips, clock, []
        self.pending = {}

    def __call__(self, req, timeout=None):
        url = req.full_url
        self.calls.append((self.clock(), req.get_method(), url))
        if url.endswith("/api/v2/download/accounts/"):
            body = json.loads(req.data)
            aid, fy = body["filters"]["agency"], int(body["filters"]["fy"])
            assert body["account_level"] == "treasury_account" and body["filters"]["period"] == 12
            if self.plan[aid] == "block":
                raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b"<html>Access Denied</html>"))
            name = f"{fy}-{aid}"
            self.pending[name] = (fy, aid)
            return Resp(json.dumps({"status_url": f"https://api.usaspending.gov/api/v2/download/status?"
                                                  f"file_name={name}"}).encode())
        if "/download/status" in url:
            fy, aid = self.pending[url.rsplit("=", 1)[1]]
            kind = self.plan[aid]
            if kind == "denied":
                return Resp(b"<HTML><HEAD><TITLE>Access Denied</TITLE></HEAD></HTML>")
            if kind == "fail":
                return Resp(json.dumps({"status": "failed", "message": "An error occurred"}).encode())
            rows = 0 if kind == "empty" else 2
            code = {"1": "047", "2": "036"}[aid]
            return Resp(json.dumps({"status": "finished", "total_rows": rows, "file_url":
                                    f"https://files.usaspending.gov/generated_downloads/FY{fy}Q1-P12_{code}_TAS_"
                                    f"AccountBreakdownByAward_{STAMP}.zip"}).encode())
        if url.startswith("https://files.usaspending.gov/"):
            m = url.rsplit("/", 1)[1]
            fy, code = int(m[2:6]), m.split("_")[1]
            aid = {"047": "1", "036": "2"}[code]
            return Resp(self.zips[(fy, aid)])
        raise AssertionError(url)


@pytest.fixture
def env(tmp_path):
    d = tmp_path / "filec"
    (d / "zips-agency").mkdir(parents=True)
    (d / "agency_ids.txt").write_text("1 047\n2 036\n")
    src = tmp_path / "src"
    src.mkdir()
    g, v = str(src / "g.csv"), str(src / "v.csv")
    write_csv(g, [row(TO1, GSA, "FY2026P03", "1.00", lmd="2026-01-20"), row(TO2, GSA, "FY2026P03", "2.00",
                                                                            lmd="2026-01-20")])
    write_csv(v, [row(TO1, VA, "FY2026P03", "4.00", fa="036-0160", lmd="2026-01-21")])
    zips = {(2026, "1"): open(agency_zip(src / "z1", 2026, "047", {"Contracts": g}, STAMP), "rb").read(),
            (2026, "2"): open(agency_zip(src / "z2", 2026, "036", {"Contracts": v}, STAMP), "rb").read()}
    t = [0.0]

    def make(plan, busy=lambda: False, max_wait_s=3600):
        api = FakeAPI(plan, zips, lambda: t[0])
        client = filec_refresh.Client(3, busy=busy, max_wait_s=max_wait_s,
                                      sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0], opener=api)
        return api, client

    return d, make


def run(d, client, *extra):
    return filec_refresh.main(["--dir", str(d), "--out", str(d / "filec.duckdb"), "--years", "2026", "--local",
                               *extra], client=client, today=dt.date(2026, 12, 20))


def test_refresh_fetches_each_agency_paced_then_builds(env):
    d, make = env
    # An older 047 zip is replaced by the new one once the build is good (and moved aside, not deleted).
    old = agency_zip(d / "zips-agency" / "FY2026", 2026, "047", {"Contracts": os.path.join(str(d), "..", "src", "g.csv")},
                     "2026-11-20_H01M00S00000000")
    api, client = make({"1": "rows", "2": "rows"})
    assert run(d, client) == 0
    times = [c[0] for c in api.calls]
    assert all(b - a >= 3 for a, b in zip(times, times[1:]))  # one at a time, at least --gap apart
    assert [c[1] for c in api.calls].count("POST") == 2
    res = build_filec.verify(str(d / "filec.duckdb"), str(d / "agency_ids.txt"))
    assert res["ok"] and res["agencies_by_fy"] == {"2026": ["036", "047"]} and res["rows"] == 3
    assert not os.path.exists(old) and len(os.listdir(d / "zips-agency" / "FY2026")) == 2
    # The older zip is kept, outside the build's folder, never deleted.
    assert os.path.exists(d / "zips-superseded" / "FY2026" / os.path.basename(old))
    log = (d / "refresh_done.log").read_text().splitlines()
    assert [ln.split()[:3] for ln in log] == [["FY2026", "047", "2026-12"], ["FY2026", "036", "2026-12"]]
    api2, client2 = make({"1": "rows", "2": "rows"})
    assert run(d, client2) == 0 and api2.calls == []  # this month's agencies are done: nothing asked again


def test_refresh_records_an_empty_agency(env):
    d, make = env
    api, client = make({"1": "rows", "2": "empty"})
    assert run(d, client) == 0
    assert "empty FY2026 036" in (d / "agency_done.log").read_text()
    assert build_filec.verify(str(d / "filec.duckdb"), str(d / "agency_ids.txt"), str(d / "agency_done.log"))["ok"]


@pytest.mark.parametrize("kind", ["block", "denied"])
def test_refresh_stops_on_a_block(env, kind):
    d, make = env
    api, client = make({"1": kind, "2": "rows"})
    assert run(d, client) == 2
    assert sum(1 for c in api.calls if c[1] == "POST") == 1  # agency 2 never asked
    assert not (d / "filec.duckdb").exists()


def test_refresh_keeps_going_when_one_agency_fails(env):
    d, make = env
    # 036's older zip (last month's) stays and is used.
    agency_zip(d / "zips-agency" / "FY2026", 2026, "036", {"Contracts": os.path.join(str(d), "..", "src", "v.csv")},
               "2026-11-20_H01M00S00000000")
    api, client = make({"1": "rows", "2": "fail"})
    assert run(d, client) == 5
    res = build_filec.verify(str(d / "filec.duckdb"), str(d / "agency_ids.txt"))
    assert res["ok"] and res["rows"] == 3


def test_refresh_fails_the_build_when_an_agency_is_missing(env):
    d, make = env
    api, client = make({"1": "rows", "2": "fail"})  # 036 failed and has no older zip
    assert run(d, client) == 6 and not (d / "filec.duckdb").exists()


def test_refresh_waits_while_other_jobs_run(env):
    d, make = env
    states = iter([True, True] + [False] * 100)
    api, client = make({"1": "rows", "2": "rows"}, busy=lambda: next(states))
    assert run(d, client) == 0 and api.calls[0][0] >= 120
    api, client = make({"1": "rows", "2": "rows"}, busy=lambda: True, max_wait_s=600)
    (d / "refresh_done.log").unlink()
    assert run(d, client) == 4 and api.calls == []


def test_dry_run_asks_nothing(env, capsys):
    d, make = env
    api, client = make({"1": "rows", "2": "rows"})
    assert run(d, client, "--dry-run") == 0 and api.calls == []
    assert "FY2026 047" in capsys.readouterr().out


def test_helpers():
    assert filec_refresh.default_years(dt.date(2026, 12, 20)) == [2026, 2027]
    assert filec_refresh.default_years(dt.date(2026, 9, 30)) == [2025, 2026]
    assert filec_refresh.Client(0.5).gap == filec_refresh.MIN_GAP


def test_superseded(tmp_path):
    names = ["047_FY2026Q1-P12_047_TAS_AccountBreakdownByAward_2026-11-20_H01M00S00000000.zip",
             "047_FY2026Q1-P12_047_TAS_AccountBreakdownByAward_2026-12-20_H11M44S13718084.zip",
             "036_FY2026Q1-P12_036_TAS_AccountBreakdownByAward_2026-11-20_H01M00S00000000.zip"]
    for n in names:
        (tmp_path / n).write_bytes(b"")
    assert filec_refresh.superseded(str(tmp_path)) == [names[0]]


# ---------------------------------------------------------------------------
# get_subawards.sh: fake curl, sleep, date and systemctl on PATH (the fake clock moves only when the script sleeps)
# ---------------------------------------------------------------------------

FAKE_CURL = r'''#!/usr/bin/env python3
import json, os, sys, zipfile
a = sys.argv[1:]
st = os.environ["FAKE_STATE"]
clock = float(open(os.path.join(st, "clock")).read())
url = next(x for x in a if x.startswith("http"))
body = a[a.index("-d") + 1] if "-d" in a else None
out = a[a.index("-o") + 1] if "-o" in a else None
plan = json.load(open(os.path.join(st, "plan.json")))
with open(os.path.join(st, "calls"), "a") as f:
    f.write(f"{clock} {url}\n")
def reply(text, code=200):
    sys.stdout.write(text + ("\n%d" % code if "-w" in a else ""))
    sys.exit(0)
if url.endswith("/api/v2/bulk_download/awards/"):
    r = json.loads(body)["filters"]["date_range"]
    reply(json.dumps({"status_url": f"http://fake/status?w={r['start_date']}_{r['end_date']}"}))
if "/status?w=" in url:
    w = url.split("=", 1)[1]
    kind = plan.get(w, "rows")
    if kind == "denied":
        reply("<HTML><TITLE>Access Denied</TITLE></HTML>", 403)
    if kind == "fail":
        reply(json.dumps({"status": "failed", "message": "An error occurred"}))
    rows = 0 if kind == "empty" else 3
    reply(json.dumps({"status": "finished", "total_rows": rows, "file_url": f"http://fake/files/{w}_sub.zip"}))
if "/files/" in url:
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("Subawards_1.csv", "a,b\n1,2\n")
    sys.exit(0)
sys.exit(7)
'''
FAKE_SLEEP = '#!/bin/sh\nc=$(cat "$FAKE_STATE/clock"); echo $((c + $1)) > "$FAKE_STATE/clock"\n'
FAKE_DATE = ('#!/bin/sh\nif [ "$1" = "+%s" ]; then cat "$FAKE_STATE/clock"; else exec /bin/date "$@"; fi\n')
FAKE_SYSTEMCTL = '#!/bin/sh\necho inactive\n'


@pytest.fixture
def subenv(tmp_path):
    import shutil as sh
    import subprocess
    if not sh.which("bash"):
        pytest.skip("no bash")
    bin_, st, d = tmp_path / "bin", tmp_path / "state", tmp_path / "subawards"
    for p in (bin_, st, d):
        p.mkdir()
    for name, text in (("curl", FAKE_CURL), ("sleep", FAKE_SLEEP), ("date", FAKE_DATE),
                       ("systemctl", FAKE_SYSTEMCTL)):
        (bin_ / name).write_text(text)
        (bin_ / name).chmod(0o755)
    (st / "clock").write_text("1000\n")
    script = os.path.join(os.path.dirname(HERE), "get_subawards.sh")

    def go(plan, **env):
        (st / "plan.json").write_text(json.dumps(plan))
        e = {**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "FAKE_STATE": str(st), "YEARS": "2011",
             "TODAY": "2026-12-20", "PAUSE_FILE": str(tmp_path / "no-pause"), **env}
        return subprocess.run(["bash", script, str(d)], env=e, capture_output=True, text=True, timeout=60).returncode

    def calls():
        p = st / "calls"
        return [ln.split() for ln in p.read_text().splitlines()] if p.exists() else []

    return d, go, calls


def test_subawards_by_quarter_falls_back_to_months_and_resumes(subenv):
    d, go, calls = subenv
    assert go({"2011-01-01_2011-03-31": "fail", "2011-08-01_2011-08-31": "empty"}) == 0
    done = (d / "done.log").read_text()
    for label in ("FY2011Q1", "FY2011Q3", "FY2011Q4", "FY2011P04", "FY2011P05", "FY2011P06"):
        assert f"done {label} 3 rows zips/{label}_" in done
    assert "FY2011Q2 " not in done and len(os.listdir(d / "zips")) == 6
    times = [float(c[0]) for c in calls()]
    assert len(times) > 10 and all(b - a >= 3 for a, b in zip(times, times[1:]))  # paced, one at a time
    n = len(calls())
    assert go({}) == 0 and len(calls()) == n  # every window done: nothing asked again
    assert go({}, YEARS="2012") == 0 and len(calls()) > n
    m = len(calls())
    (d / "done.log").write_text("done FY2013 40000 rows FY2013_x.zip 9 MB\n")  # the old script's whole-year line
    assert go({}, YEARS="2013") == 0 and len(calls()) == m


def test_subawards_month_windows_and_failures(subenv):
    d, go, calls = subenv
    assert go({"2010-11-01_2010-11-30": "fail"}, WINDOW="month", GAP="1") == 1  # GAP under 2 becomes 2
    done = (d / "done.log").read_text()
    assert "FY2011P01" in done and "FY2011P02" not in done and "FY2011P12" in done
    times = [float(c[0]) for c in calls()]
    assert all(b - a >= 2 for a, b in zip(times, times[1:]))
    assert go({}, WINDOW="month") == 0 and "done FY2011P02" in (d / "done.log").read_text()


def test_subawards_stop_on_a_block(subenv):
    d, go, calls = subenv
    assert go({"2010-10-01_2010-12-31": "denied"}) == 2
    assert "BLOCKED" in (d / "run.log").read_text() and not (d / "done.log").exists()
    assert sum(1 for c in calls() if c[1].endswith("/awards/")) == 1
