"""List inputs: lookup_piid(piids=[...]) and recipient_names on the search tools.

Offline: USAspending is replaced by recorders (or an httpx.MockTransport behind
the real pacer). No test reaches the network.
"""
from __future__ import annotations

import asyncio
import copy
import json

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import usaspending_gov_mcp.server as srv
from usaspending_gov_mcp._response_cache import ResponseCache
from usaspending_gov_mcp._throughput import USASpendingPacer
from usaspending_gov_mcp.server import mcp


@pytest.fixture(autouse=True)
def _reset_client():
    srv._client = None
    yield
    srv._client = None


async def _call(name: str, **kwargs):
    return await mcp.call_tool(name, kwargs)


def _payload(result):
    sc = result.structured_content
    return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc


def _run(name: str, **kwargs):
    return _payload(asyncio.run(_call(name, **kwargs)))


def _error(name: str, **kwargs) -> str:
    with pytest.raises(ToolError) as e:
        asyncio.run(_call(name, **kwargs))
    return str(e.value)


def _row(piid: str, kind: str = "contract") -> dict:
    gid = f"CONT_IDV_{piid}_4732" if kind == "idv" else f"CONT_AWD_{piid}_9700_-NONE-_-NONE-"
    return {"Award ID": piid, "Award Amount": 1.0, "generated_internal_id": gid}


class FakeApi:
    """Fake USAspending for lookup_piid: exact[PIID] = (contracts, idvs) rows."""

    def __init__(self, exact=None, keyword=None, slow=(), fail=None, delay=0.0):
        self.exact = exact or {}
        self.keyword = keyword or {}
        self.slow = set(slow)        # PIIDs whose requests never finish in time
        self.fail = fail or {}       # PIID -> exception raised on its count request
        self.delay = delay
        self.calls: list[tuple[str, dict]] = []
        self.in_flight = 0
        self.max_in_flight = 0

    def _pid(self, body):
        f = body.get("filters", {})
        if "award_ids" in f:
            return f["award_ids"][0]
        return (f.get("keywords") or [""])[0].upper()

    async def __call__(self, path, json):
        self.calls.append((path, copy.deepcopy(json)))
        pid = self._pid(json)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if pid in self.slow:
                await asyncio.sleep(3600)
            await asyncio.sleep(self.delay)
            if pid in self.fail:
                raise self.fail[pid]
        finally:
            self.in_flight -= 1
        f = json.get("filters", {})
        if path.endswith("spending_by_award_count/"):
            c, i = self.exact.get(pid, ([], []))
            return {"results": {"contracts": len(c), "idvs": len(i), "grants": 0, "loans": 0,
                                "direct_payments": 0, "other": 0}}
        group = 1 if f["award_type_codes"][0].startswith("IDV") else 0
        if "award_ids" in f:
            rows = self.exact.get(pid, ([], []))[group]
        else:
            rows = self.keyword.get(pid, ([], []))[group]
        return {"results": rows[: json["limit"]], "page_metadata": {"page": 1, "hasNext": False}}


# ---------------------------------------------------------------------------
# lookup_piid: limits and argument rules
# ---------------------------------------------------------------------------

def test_piids_over_20_refused_before_any_request(monkeypatch):
    api = FakeApi()
    monkeypatch.setattr(srv, "_post", api)
    msg = _error("lookup_piid", piids=[f"N{i:05d}" for i in range(21)])
    assert "piids takes at most 20 contract numbers per call; got 21. Split the list across calls." in msg
    assert api.calls == []


def test_piids_20_accepted(monkeypatch):
    api = FakeApi()
    monkeypatch.setattr(srv, "_post", api)
    out = _run("lookup_piid", piids=[f"N{i:05d}" for i in range(20)])
    assert out["lookupCount"] == 20 and len(out["lookups"]) == 20


def test_piid_and_piids_together_refused(monkeypatch):
    api = FakeApi()
    monkeypatch.setattr(srv, "_post", api)
    msg = _error("lookup_piid", piid="N0001", piids=["N0002"])
    assert "not both" in msg and api.calls == []


def test_neither_piid_nor_piids_refused():
    assert "piids" in _error("lookup_piid")


def test_empty_piids_refused():
    assert "empty list" in _error("lookup_piid", piids=[])


def test_piids_limit_still_checked():
    assert "exceeds maximum" in _error("lookup_piid", piids=["N00024"], limit=101)


def test_single_piid_unchanged(monkeypatch):
    api = FakeApi(exact={"GS00Q14OADU108": ([], [_row("GS00Q14OADU108", "idv")])})
    monkeypatch.setattr(srv, "_post", api)
    out = _run("lookup_piid", piid="gs00q14oadu108")
    assert out["match"] == "exact" and out["award_type"] == "idv"
    assert "lookups" not in out and "summary" not in out


def test_schema_offers_piids_and_piid_is_optional():
    tool = mcp._tool_manager.get_tool("lookup_piid")
    props = tool.parameters["properties"]
    assert "piids" in props and "piid" in props
    assert "piid" not in tool.parameters.get("required", [])


# ---------------------------------------------------------------------------
# lookup_piid: order, dedupe, per-item errors, summary, shared notes
# ---------------------------------------------------------------------------

def test_piids_answer_in_order_and_dedupe_case_insensitively(monkeypatch):
    api = FakeApi(
        exact={"AAA111": ([_row("AAA111")], []), "CCC333": ([], [_row("CCC333", "idv")])},
        keyword={"BBB222": ([_row("BBB2220001")], [])},
    )
    monkeypatch.setattr(srv, "_post", api)
    out = _run("lookup_piid", piids=["ccc333", "BBB222", " aaa111 ", "CCC333", "ZZZ999"])
    assert [x["piid"] for x in out["lookups"]] == ["CCC333", "BBB222", "AAA111", "ZZZ999"]
    assert [x.get("match") for x in out["lookups"]] == ["exact", "fuzzy", "exact", "none"]
    assert out["lookupCount"] == 4
    assert out["summary"].startswith(
        "Looked up 4 contract numbers: 2 found, 1 with keyword matches only, 1 not found.")
    assert "1 repeated number dropped" in out["summary"]
    # Generic guidance stated once, not on every entry.
    assert out["notes"] == [srv._PIID_FUZZY_HELP, srv._PIID_NONE_HELP]
    assert out["lookups"][1]["note"] == "No award has PIID BBB222 exactly; keyword matches shown."
    assert out["lookups"][3]["message"] == "No contracts or IDVs found matching 'ZZZ999'."


def test_ambiguous_help_stated_once(monkeypatch):
    rows = [_row("0001"), _row("0001")]
    api = FakeApi(exact={"0001": (rows, []), "0002": (rows, [])})
    monkeypatch.setattr(srv, "_post", api)
    out = _run("lookup_piid", piids=["0001", "0002"])
    assert out["notes"] == [srv._PIID_AMBIGUOUS_HELP]
    assert out["lookups"][0]["note"].startswith("Ambiguous: 2 awards have PIID 0001 exactly")
    assert srv._PIID_AMBIGUOUS_HELP not in out["lookups"][0]["note"]
    assert "2 found numbers are shared by several awards" in out["summary"]


def test_one_failure_gets_its_own_slot(monkeypatch):
    api = FakeApi(exact={"AAA111": ([_row("AAA111")], [])},
                  fail={"BBB222": srv.UpstreamValidationError("USAspending couldn't use this request.")})
    monkeypatch.setattr(srv, "_post", api)
    out = _run("lookup_piid", piids=["AAA111", "BBB222", "X"])
    a, b, c = out["lookups"]
    assert a["match"] == "exact"
    assert b == {"piid": "BBB222", "error": "USAspending couldn't use this request."}
    assert c["piid"] == "X" and "at least 3 characters" in c["error"]
    assert "1 found, 0 not found, 2 failed" in out["summary"]


def test_unexpected_failure_never_shows_its_text(monkeypatch):
    api = FakeApi(exact={"AAA111": ([_row("AAA111")], [])}, fail={"BBB222": KeyError("secret internals")})
    monkeypatch.setattr(srv, "_post", api)
    out = _run("lookup_piid", piids=["AAA111", "BBB222"])
    assert "secret" not in out["lookups"][1]["error"]
    assert out["lookups"][1]["error"].startswith("Something went wrong")


def test_all_government_failures_raise_the_error(monkeypatch):
    err = srv.GovernmentApiError("The government's USAspending API refused this request right now.")
    api = FakeApi(fail={"AAA111": err, "BBB222": err})
    monkeypatch.setattr(srv, "_post", api)
    assert "refused" in _error("lookup_piid", piids=["AAA111", "BBB222"])


def test_at_most_five_lookups_at_once(monkeypatch):
    api = FakeApi(delay=0.02)
    monkeypatch.setattr(srv, "_post", api)
    out = _run("lookup_piid", piids=[f"N{i:05d}" for i in range(20)])
    assert out["lookupCount"] == 20
    assert api.max_in_flight == 5


def test_time_cap_returns_finished_and_marks_the_rest(monkeypatch):
    api = FakeApi(exact={"AAA111": ([_row("AAA111")], []), "CCC333": ([_row("CCC333")], [])},
                  slow={"BBB222"})
    monkeypatch.setattr(srv, "_post", api)
    monkeypatch.setattr(srv, "_PIID_BATCH_SECONDS", 0.2)
    from usaspending_gov_mcp import _response_cache as rc
    life = [float("inf")]
    token = rc._request_life.set(life)
    try:
        out = _run("lookup_piid", piids=["AAA111", "BBB222", "CCC333"])
    finally:
        rc._request_life.reset(token)
    assert out["lookups"][0]["match"] == "exact"
    assert out["lookups"][1] == {"piid": "BBB222", "error": "timed out; retry this number"}
    assert out["lookups"][2]["match"] == "exact"
    assert "2 found, 0 not found, 1 timed out" in out["summary"]
    assert life[0] == 0.0  # a partial answer is not kept at the edge


def test_batch_goes_through_the_pacer(monkeypatch, tmp_path):
    """Each live request of a batch takes a pacer slot: never more than its in-flight cap."""
    class FakeClock:
        now = 1_000_000.0

        def __call__(self):
            return self.now

        async def sleep(self, seconds):
            self.now += seconds

    clock = FakeClock()
    # The real 0.6 s spacing and in-flight cap, on a fake clock so the test is quick.
    monkeypatch.setattr(srv, "_pacer", USASpendingPacer(
        environment={"FEDERAL_API_MIN_INTERVAL_SECONDS": "0.6"}, pacing_dir=tmp_path,
        clock=clock, sleep=clock.sleep))
    monkeypatch.setattr(srv, "_cache", ResponseCache(enabled=False, max_bytes=1024, max_entry_bytes=1024))
    state = {"now": 0, "max": 0, "n": 0}

    async def handler(request):
        state["now"] += 1
        state["n"] += 1
        state["max"] = max(state["max"], state["now"])
        await asyncio.sleep(0.01)
        state["now"] -= 1
        return httpx.Response(200, json={"results": {"contracts": 0, "idvs": 0}} if "count" in request.url.path
                              else {"results": [], "page_metadata": {"hasNext": False}})

    async def go():
        srv._client = httpx.AsyncClient(base_url=srv.BASE_URL, transport=httpx.MockTransport(handler))
        try:
            return _payload(await _call("lookup_piid", piids=[f"N{i:05d}" for i in range(8)]))
        finally:
            await srv._client.aclose()
            srv._client = None

    out = asyncio.run(go())
    assert out["summary"].startswith("Looked up 8 contract numbers: 0 found, 8 not found.")
    assert state["n"] == 8 * 3  # count + contract and IDV keyword searches
    assert state["max"] <= USASpendingPacer.MAX_IN_FLIGHT
    starts = json.loads(next(tmp_path.glob("*.json")).read_text())["starts"]
    assert len(starts) == state["n"]
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    assert min(gaps) >= 0.6 - 1e-9  # every request waited its pacer turn


# ---------------------------------------------------------------------------
# recipient_names on the search tools
# ---------------------------------------------------------------------------

class _Recorder:
    def __init__(self, response):
        self.response = response
        self.calls: list[tuple[str, dict]] = []

    async def __call__(self, path, json):
        self.calls.append((path, copy.deepcopy(json)))
        return copy.deepcopy(self.response)


SEARCH_TOOLS = [
    ("search_awards", {}, {"results": [], "page_metadata": {"hasNext": False}}),
    ("get_award_count", {}, {"results": {"contracts": 0}}),
    ("spending_over_time", {}, {"results": []}),
    ("spending_by_category", {"category": "recipient"}, {"results": []}),
]


@pytest.mark.parametrize("tool,extra,response", SEARCH_TOOLS)
def test_recipient_names_one_request_with_every_name(monkeypatch, tool, extra, response):
    rec = _Recorder(response)
    monkeypatch.setattr(srv, "_post", rec)
    _run(tool, recipient_names=["Leidos", " Booz Allen ", "leidos", "SAIC"], **extra)
    assert len(rec.calls) == 1
    assert rec.calls[0][1]["filters"]["recipient_search_text"] == ["Leidos", "Booz Allen", "SAIC"]


@pytest.mark.parametrize("tool,extra,response", SEARCH_TOOLS)
def test_recipient_names_limits(monkeypatch, tool, extra, response):
    rec = _Recorder(response)
    monkeypatch.setattr(srv, "_post", rec)
    msg = _error(tool, recipient_names=[f"Company {i}" for i in range(11)], **extra)
    assert "recipient_names takes at most 10 names per call; got 11. Split the list across calls." in msg
    assert "not both" in _error(tool, recipient_name="Leidos", recipient_names=["SAIC"], **extra)
    assert "empty list" in _error(tool, recipient_names=[], **extra)
    assert "recipient_names[1]" in _error(tool, recipient_names=["SAIC", "  "], **extra)
    assert rec.calls == []
    _run(tool, recipient_names=[f"Company {i}" for i in range(10)], **extra)
    assert len(rec.calls[0][1]["filters"]["recipient_search_text"]) == 10


def test_recipient_name_single_unchanged(monkeypatch):
    rec = _Recorder({"results": [], "page_metadata": {"hasNext": False}})
    monkeypatch.setattr(srv, "_post", rec)
    _run("search_awards", recipient_name=" Leidos ")
    assert rec.calls[0][1]["filters"]["recipient_search_text"] == ["Leidos"]


@pytest.mark.parametrize("tool", [t for t, _, _ in SEARCH_TOOLS])
def test_descriptions_point_to_recipient_names(tool):
    assert "recipient_names (up to 10)" in mcp._tool_manager.get_tool(tool).description


def test_lookup_piid_description_points_to_piids():
    assert "piids (up to 20)" in mcp._tool_manager.get_tool("lookup_piid").description
