"""Every query of a search across notices (search_attachments in deploy/sam-gov) is one the origin's query server takes.

The Worker's own tests ask SQLite, which takes anything. The server refuses tables and functions it does not list, and then a
backup answers, or, for archived notices, nothing does."""
import datetime as dt
import functools
import hashlib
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


def _index_module():
    spec = importlib.util.spec_from_file_location("sam_attachments_index_across", ROOT / "deploy/origin/sam_attachments_index.py")
    index = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(index)
    return index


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


@pytest.mark.parametrize("table", ["filled", "partly filled", "absent"])
def test_a_word_with_a_symbol_finds_and_leaves_out_only_itself(server, tmp_path, table):
    with sqlite3.connect(tmp_path / "index.sqlite") as db:
        if table == "partly filled":
            db.execute("INSERT INTO symbols_left SELECT max(id) FROM texts")
            db.execute("DELETE FROM symbol_words WHERE passage >> 16 = (SELECT max(id) FROM texts)")
        elif table == "absent":
            db.executescript("DROP TABLE symbol_words; DROP TABLE symbols_left; DELETE FROM meta WHERE key = 'symbols_next'")
    signs, plain, mixed = (pair * 16 for pair in ("1a", "1b", "1c"))  # with C++ and the like, with the same words without symbols, with a page of each
    with sqlite3.connect(tmp_path / "notices.sqlite") as db:
        row = dict(zip(("department", "notice_type", "naics_code", "is_latest", "row_hash"), ("DEPT OF DEFENSE", "Solicitation", "333517", 1, "h")))
        for notice, ago, title in ((signs, 1, "C++ tools"), (plain, 2, "Lathe"), (mixed, 3, "Lathe")):
            values = {**row, "notice_id": notice, "title": title, "description": "A lathe.", "solicitation_number": f"SOL-{notice[:2]}", "posted_date": day(ago), "posted_at": f"{day(ago)} 10:00:00"}
            db.execute(f"INSERT INTO opportunities ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", list(values.values()))
    cases = {'"C++"': "ac", "c++": "ac", "C#": "a", ".NET": "a", "ASP.NET": "b", '"OASIS+"': "a", '"50%"': "a", "0.50%": "b", "$5,000": "a", "R&D": "a", '"C++ developer"': "c", "C++ C# lathe": "a", "lathe C++": "ac",
             'OASIS -"OASIS+"': "b", "Python -C++": "b", "lathe -C++": "b", "lathe NOT C#": "bc", "C++ -OASIS+": "c", "C -C++": "b", "lathe -.NET -developer": "b",
             "OASIS": "ab", "52.222-50": "c", "lathe_control": "c", "develop*": "c", "Python?": "ab"}
    which = {signs: "a", plain: "b", mixed: "c"}
    naics = {"naics_codes": ["333517"]}
    answers = search(server, [{"keywords": words, **more} for words in cases for more in (naics, {**naics, "include_archived": True})])
    assert [one for one in answers if one["refused"] or one["error"]] == []
    assert [(one["args"]["keywords"], "".join(sorted(which[notice] for notice in one["ids"])), one["total"]) for one in answers] == [
        (words, found, len(found)) for words, found in cases.items() for _ in range(2)]
    for one in answers:
        if one["args"]["keywords"] in ('"C++"', "C#", '"OASIS+"', '"50%"', "$5,000", "R&D"):
            sign = one["args"]["keywords"].strip('"').lower()
            assert all(sign in snippet.lower().replace(" & ", "&") for snippet in one["snippets"]), one

    words = "C++ C# .NET OASIS+ 50% OASIS"
    inside = search(server, [{"keywords": keywords, "solicitation_number": f"SOL-{pair}"} for pair, keywords in (("1a", words), ("1b", words), ("1c", '"C++ developer"'), ("1a", "lathe -C++"), ("1b", "lathe -C++ -C#"))])
    assert [(one["refused"], one["error"], one["words"]) for one in inside] == [([], None, found) for found in (
        {"C++": 1, "C#": 1, ".NET": 1, "OASIS+": 1, "50%": 1, "OASIS": 1}, {"C++": 0, "C#": 0, ".NET": 0, "OASIS+": 0, "50%": 0, "OASIS": 1}, {"C++ developer": 2}, None, {"lathe": 1})]
    assert 'Not found in any of this notice\'s attachments that have text: "C++", "C#", ".NET", "OASIS+", "50%".' in inside[1]["notes"]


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


def test_phrases_over_a_page_end_and_other_spellings_are_found(server, tmp_path):
    index = _index_module()
    text = ("--- Page 1 ---\nOfferors hold an active assessment score posted in SPRS\n\n--- Page 2 ---\nat the time of award evaluation, with \u00bd inch plywood.\n\n"
            "--- Page 3 ---\nThe speci\ufb01cations limit CO\u2082. Performance is checked: perfor-\nmance standards are met.")
    writer = index._Writer(tmp_path / "index.sqlite")  # the texts it had stay as older code indexed them
    writer.put(A, "2026", [{"filename": "a.pdf", "status": "ok", "text": text}])
    writer.finish()
    writer.db.close()
    over = '"score posted in SPRS at the time of award evaluation"'
    cases = {over: 1, f"{over} offerors": 1, '"posted in SPRS at"': 1, '"time of award"': 2, '"1/2 inch plywood"': 2, "CO2": 3, "CO\u2082": 3, "specifications CO2": 3, "specif*": 3,
             '"performance standards are met"': 3}
    answers = search(server, [{"keywords": words, **more} for words in cases for more in ({}, {"solicitation_number": "SOL-a"})])
    assert [one for one in answers if one["refused"] or one["error"]] == []
    assert [(one["args"]["keywords"], one["ids"]) for one in answers] == [(words, [A]) for words in cases for _ in range(2)]
    said = {one["args"]["keywords"]: one["snippets"][0] for one in answers[::2]}
    assert "posted in SPRS at the time of award evaluation" in said[over] and "speci\ufb01cations limit CO\u2082" in said["specifications CO2"]
    # Without such a phrase nothing of the next page is shown, and a broken word is shown as it is written.
    assert "plywood" in said['"time of award"'] and "cations" not in said['"time of award"'] and "perfor- mance standards" in said['"performance standards are met"']
    [none] = search(server, [{"keywords": '"SPRS award"'}])
    assert (none["found"], none["error"]) == ([], None)


@pytest.mark.parametrize("renewed", [False, True])
def test_short_codes_and_numbers_are_whole_and_hidden_pages_are_not_searched(server, tmp_path, renewed):
    index = _index_module()
    pages = ["An 8(a) firm flies the A\u201110 for $2,675,008.12.", "8 a. Group A, 10 units at 675,009.", "WKH DQG IRU ZLWK WKDW WKLV VKDOO " * 5, "The offset."]
    text = "\n\n".join(f"--- Page {number} ---\n{page}" for number, page in enumerate(pages, 1))
    if renewed:
        (tmp_path / "index.sqlite").unlink()
        index._create(tmp_path / "index.sqlite")
    writer = index._Writer(tmp_path / "index.sqlite")
    writer.put(A, "2026", [{"filename": "a.pdf", "status": "ok", "text": text}])
    writer.finish()
    writer.db.close()
    cases = {'"8(a)"': True, "8(a) A-10": True, '"8(b)"': False, "A-10": True, "A-11": False, "2,675,008.12": True, "675,008.12": False, "675,008": False, "675,009": True, "WKH": False, 'offset -"8(b)"': True,
             '8(a) -"675,008"': True, '8(a) -"2,675,008.12"': False}
    answers = search(server, [{"keywords": words, **more} for words in cases for more in ({}, {"solicitation_number": "SOL-a"})])
    assert [one for one in answers if one["refused"] or one["error"]] == []
    across, inside = ([bool(one["ids"]) for one in answers[half::2]] for half in (0, 1))
    assert dict(zip(cases, across)) == dict(zip(cases, inside)) == cases


GROUPED = "Ceiling $1,250,000 or 250,000 with $500,000 and 675,008.12 in all."
WHOLE = {"250": ["250 gallons", "qty 250", "It is 250.", "250, 300 and 400", "(250)", "$250", "250.00", "250%", "250-300", "250\u2013300", "a list of 2026,250 units"],
         '"250 gallons"': ["250 gallons", "250\ngallons"], "250.00": ["$250.00"], "1449": ["SF-1449", "SF 1449"], "SF-1449": ["SF 1449"], "52.211-12": ["FAR 52.211-12"], "2026": ["March 3, 2026", "12/31/2026"],
         "31": ["12/31/2026"], "22202": ["Arlington, VA 22202"], "20120": ["VA 22202-20120"], "541512": ["NAICS 541512"], "555-0123": ["(202) 555-0123"], "202": ["(202) 555-0123"], "800-171": ["NIST SP 800-171"],
         "171": ["NIST SP 800-171"], "440-RS024-8": ["P/N 440-RS024-8"], "440": ["P/N 440-RS024-8"], "000": ["PIN 000."], "12": ["12 of them"]}


@pytest.mark.parametrize("knows", [True, False])
def test_a_number_is_not_found_as_part_of_one_with_commas(server, tmp_path, monkeypatch, knows):
    index = _index_module()
    writer = index._Writer(tmp_path / "index.sqlite")
    typed = [(words, text) for words, texts in WHOLE.items() for text in texts]
    for text in sorted({text for _, text in typed}):
        # Each in a notice of its own, beside a number with commas.
        writer.put(hashlib.md5(text.encode()).hexdigest(), "2026", [{"filename": "a.txt", "status": "ok", "text": f"{GROUPED}\n{text}"}])
    grouped = "9f" * 16
    writer.put(grouped, "2026", [{"filename": "a.txt", "status": "ok", "text": GROUPED}])
    writer.finish()
    writer.db.close()
    notice = {text: hashlib.md5(text.encode()).hexdigest() for _, text in typed}
    with sqlite3.connect(tmp_path / "notices.sqlite") as db:
        for place, one in enumerate([grouped, *dict.fromkeys(notice.values())]):
            row = {"notice_id": one, "title": "x", "solicitation_number": f"N-{one}", "notice_type": "Solicitation", "naics_code": "332420", "is_latest": 1, "row_hash": "h", "posted_date": day(1), "posted_at": f"{day(1)} 10:00:{place:02}"}
            db.execute(f"INSERT INTO opportunities ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", list(row.values()))
    if not knows:  # as a server from before this function: the search is made without it
        monkeypatch.setattr(sqlite3, "connect", functools.partial(sqlite3.connect, factory=_WithoutTextHas))
    more = {"naics_codes": ["332420"], "limit": 50}
    words = [*WHOLE, "500", "008", "675", "1", '-"250" ceiling', '"or 250"']
    across = dict(zip(words, search(server, [{"keywords": one, **more} for one in words])))
    assert [one for one in across.values() if one["error"]] == []
    for one, text in typed:
        assert notice[text] in across[one]["ids"], (one, text)
    if not knows:
        assert all("text_has" in refused for one in across.values() for refused in one["refused"]) and grouped in across["250"]["ids"]
        return
    assert [one["refused"] for one in across.values() if one["refused"]] == []
    assert [one for one in words if grouped in across[one]["ids"]] == ['-"250" ceiling']
    assert all(across[one]["total"] == 0 for one in ("500", "008", "675", "1", '"or 250"'))
    assert not {notice[text] for text in WHOLE["250"]} & set(across['-"250" ceiling']["ids"])

    with_250 = [text for text in notice if "250" in text]
    both = {"$500,000 250 ceiling": len(with_250), '$500,000 -"250"': len(notice) + 1 - len(with_250), '"250 gallons" 250 ceiling -bond': 2,
            '250 ceiling "in all" -"$900" -"300"': len([text for text in with_250 if "300" not in text])}
    answers = search(server, [{"keywords": one, **more, "include_archived": True} for one in both])
    assert [(one["refused"], one["error"]) for one in answers] == [([], None)] * len(both)
    assert {one["args"]["keywords"]: one["total"] for one in answers} == both

    inside = search(server, [{"keywords": f'{one} ceiling "$500,000"', "solicitation_number": f"N-{notice[text]}"} for one, text in typed]
                    + [{"keywords": '250 000 500 12 008 675 "$1,250,000" 250,000', "solicitation_number": f"N-{grouped}"}])
    assert [one for one in inside if one["refused"] or one["error"]] == []
    for (one, text), answer in zip(typed, inside):
        assert answer["words"][one.strip('"')] == 1 and answer["words"]["$500,000"] == 1, (one, text)
    assert inside[-1]["words"] == {"250": 0, "000": 0, "500": 0, "12": 0, "008": 0, "675": 0, "$1,250,000": 1, "250,000": 1}


class _WithoutTextHas(sqlite3.Connection):
    def create_function(self, name, *args, **more):
        if name != "text_has":
            super().create_function(name, *args, **more)


def test_the_index_shows_a_text_as_get_opportunity_does():
    index = _index_module()
    codes, shifted = "".join(chr(14 + i % 18) for i in range(300)), "WKH DQG IRU ZLWK WKDW WKLV VKDOO " * 5
    viewer = "To view the full contents of this document, you need a later version of the PDF viewer."
    words = "The contractor shall provide all of the services and supplies that this contract requires. " * 8
    pages = lambda *each: "\n\n".join(f"--- Page {number} ---\n{page}" for number, page in enumerate(each, 1))
    texts = ["", "plain  \n\n\n\ntext \r\n end ", codes, shifted, viewer, pages("one", codes, "three"), pages(shifted, viewer), "Before\n" + pages(codes), pages(words + codes[:60], "x"),
             pages("\uf053\uf045\uf045 \uf041", "\uf0b7 item"), pages("a", index.UNREADABLE_PAGE, "b"), pages("a\x07b", "\ufffd" * 30, "caf\u00e9 \U0001d400"), pages("one", viewer + words * 4)]
    files = [{"filename": "a.pdf", "status": status, "text": text, **more} for text in texts for status in ("ok", "ok_ocr", "partial")
             for more in ({}, {"pdf_pages": 9, "scanned_pages": 8}, {"pdf_pages": 9, "scanned_pages": 8, "extractor_version": 2}, {"pdf_pages": 9, "scanned_pages": 1, "extractor_version": 2})]
    code = """import {readFileSync} from "node:fs";
        const {cleanAttachmentTextDetailed, buildAttachmentManifest} = await import(process.argv[1]);
        const files = JSON.parse(readFileSync(0, "utf8"));
        console.log(JSON.stringify(buildAttachmentManifest({files}).files.map(({chars, status}, i) => [cleanAttachmentTextDetailed(files[i].text).text, chars, status])));"""
    done = subprocess.run(["node", "--no-warnings", "--input-type=module", "-e", code, (WORKER / "src/attachments.ts").as_uri()], input=json.dumps(files), capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    for file, theirs in zip(files, json.loads(done.stdout), strict=True):
        text, hidden = index.shown_text(file["text"])
        assert [text, index.units(text)] == theirs[:2] and (not text or index.shown_status(file, text, hidden) == theirs[2]), file
