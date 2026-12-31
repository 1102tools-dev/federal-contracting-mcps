"""Every query of a search across notices (search_attachments in deploy/sam-gov) is one the origin's query server takes.

The Worker's own tests ask SQLite, which takes anything. The server refuses tables and functions it does not list, and then a
backup answers, or, for archived notices, nothing does."""
import datetime as dt
import importlib.util
import json
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "deploy/sam-gov"
A, B, C, D, E = (letter * 32 for letter in "abcde")  # in the index, where only C and D have "quantum", and A and D "zero trust"
TODAY = dt.datetime.now(dt.timezone.utc).date()


def day(ago):
    return (TODAY - dt.timedelta(days=ago)).isoformat()


@pytest.fixture
def server(tmp_path, monkeypatch):
    testclient = pytest.importorskip("starlette.testclient")
    spec = importlib.util.spec_from_file_location("sam_history_server_across", ROOT / "deploy/origin/sam-history/server.py")
    srv = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = srv
    spec.loader.exec_module(srv)
    paths = {"INDEX_DB_PATH": "index", "NOTICES_DB_PATH": "notices", "DB_PATH": "history"}
    for name, file in paths.items():
        monkeypatch.setattr(srv, name, str(tmp_path / f"{file}.sqlite"))
        (tmp_path / f"{file}.checked").touch()
    (tmp_path / "index.sqlite").write_bytes((WORKER / "test/fixtures/attachment-index/index.sqlite").read_bytes())
    row = {"department": "DEPT OF DEFENSE", "sub_tier": "DEPT OF THE ARMY", "office": "W6QK ACC-APG", "notice_type": "Solicitation", "naics_code": "541512",
           "psc_code": "D302", "set_aside_code": "SBA", "set_aside": "Total small business", "office_state": "MD", "pop_state": "VA", "is_latest": 1, "row_hash": "h"}

    def add(db, table, notice, ago, **more):
        values = {**row, "notice_id": notice, "title": f"Notice {notice[0]}", "solicitation_number": f"SOL-{notice[0]}", "posted_date": day(ago), "posted_at": f"{day(ago)} 10:00:00", **more}
        db.execute(f"INSERT INTO {table} ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values()))

    with sqlite3.connect(tmp_path / "notices.sqlite") as db:
        db.executescript((WORKER / "schema.sql").read_text())
        for notice, ago in ((A, 5), (B, 6), (C, 7), (E, 8)):
            add(db, "opportunities", notice, ago, response_deadline=f"{day(-20)}T14:00:00Z", response_deadline_utc=f"{day(-20)}T14:00:00Z")
        for key, value in (("file_date", TODAY.isoformat()), ("loaded_at", f"{TODAY}T00:00:00Z")):
            db.execute("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?)", (key, json.dumps(value)))
    with sqlite3.connect(tmp_path / "history.sqlite") as db:
        db.executescript((WORKER / "history-schema.sql").read_text())
        add(db, "archived_opportunities", D, 40, archived_on=day(3), source_file="f")

    client = testclient.TestClient(srv.app)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            answer = client.post(self.path, content=self.rfile.read(int(self.headers["Content-Length"])), headers=dict(self.headers))
            self.send_response(answer.status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(answer.content)))
            self.end_headers()
            self.wfile.write(answer.content)

        def log_message(self, *_):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def search(address, searches):
    done = subprocess.run(["node", "--no-warnings", str(WORKER / "test/across-notices-origin.ts"), address, json.dumps(searches)], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.split("\n@@")[1])


def test_no_query_of_a_search_across_notices_is_refused(server):
    words = {"keywords": '"zero trust"'}
    active, both = [["a", False]], [["a", False], ["d", True]]
    dates = {"posted_from": day(30), "posted_to": day(0), "deadline_from": day(0), "deadline_to": day(-60)}
    filters = [{}, {"naics_codes": ["5415", "336411"]}, {"psc_codes": ["D3"]}, {"set_aside_codes": ["SBA", "NONE"]}, {"agency": "Army"}, {"agency": "W6QK ACC-APG"},
               {"agency": "Department of Defense"}, {"notice_types": ["Solicitation", "Award Notice"]}, {"place_of_performance_state": "VA"}, {"office_state": "MD"},
               dates, {"include_past_deadlines": True}, {"include_earlier_versions": True}, {"limit": 50}]
    cases = [({**words, **one}, active) for one in filters]
    cases += [({**words, **one, "include_archived": True}, active if one is dates else both) for one in filters]
    cases += [({"keywords": "hovercraft"}, []), ({**words, "naics_codes": ["111"]}, []), ({**words, "agency": "Nowhere At All", "include_archived": True}, []),
              ({**words, "offset": 9}, []), ({"keywords": "zero trust -hovercraft", "include_archived": True}, both)]
    answers = search(server, [args for args, _ in cases])
    assert [one for one in answers if one["refused"] or one["error"] or one["backend"] != "origin"] == []
    assert [(one["args"], sorted(one["found"])) for one in answers] == cases


def test_no_query_of_a_search_by_solicitation_number_is_refused(server, tmp_path):
    with sqlite3.connect(tmp_path / "notices.sqlite") as db:
        db.execute("UPDATE opportunities SET solicitation_number = 'W9124M-27-Q-A007' WHERE notice_id IN (?, ?)", (A, B))
    with sqlite3.connect(tmp_path / "history.sqlite") as db:
        db.execute("UPDATE archived_opportunities SET solicitation_number = 'W9124M27QA007' WHERE notice_id = ?", (D,))
    [found, none, earlier] = search(server, [{"keywords": word, "solicitation_number": "W9124M27QA007"} for word in ('"zero trust"', "hovercraft")] + [{"keywords": "hovercraft", "solicitation_number": "W9124M27QA007", "include_earlier_versions": True}])
    assert [(one["refused"], one["error"]) for one in (found, none, earlier)] == [([], None)] * 3
    assert (found["found"], found["total"], none["found"], none["total"]) == ([["a", False], ["d", True]], 2, [], 0)


def test_no_query_about_versions_posted_in_the_same_second_is_refused(server, tmp_path):
    with sqlite3.connect(tmp_path / "notices.sqlite") as db:
        db.execute("UPDATE opportunities SET solicitation_number = 'SOL-TWINS', posted_at = ?, is_latest = notice_id = ? WHERE notice_id IN (?, ?)", (f"{day(5)} 10:00:00", B, A, B))
    asked = [{"solicitation_number": "SOL-TWINS"}, {"solicitation_number": "SOL-TWINS", "include_earlier_versions": True}, {"notice_id": A}, {"notice_id": B}]
    answers = search(server, [{"keywords": '"zero trust"', **one} for one in asked])
    assert [(one["refused"], one["error"]) for one in answers] == [([], None)] * 4
    assert [one["found"] for one in answers] == [[["a", False]]] * 3 + [[]]
