"""Regression tests for the 2026-12-14 silent-error audit fixes."""
from __future__ import annotations

import logging
from types import SimpleNamespace
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from ecfr_mcp import server
from ecfr_mcp._errors import GovernmentApiError, SourceNotFoundError, UserInputError
from ecfr_mcp._pacing import FederalApiPacer
from ecfr_mcp._xml_cache import XmlCache


def _resp(status: int, text: str = "", json_data=None):
    return SimpleNamespace(
        status_code=status,
        text=text,
        content=text.encode("utf-8"),
        headers={},
        json=lambda: json_data,
    )


def test_raise_for_status_uses_tool_error_subclasses():
    for status, expected in (
        (400, UserInputError),
        (406, UserInputError),
        (422, UserInputError),
        (403, GovernmentApiError),
        (404, SourceNotFoundError),
        (503, GovernmentApiError),
    ):
        with pytest.raises(expected) as exc_info:
            server._raise_for_status(_resp(status, "err"), "/api/test", None)
        assert isinstance(exc_info.value, ToolError)


@pytest.mark.asyncio
async def test_empty_xml_200_rejected_as_government_api_error(monkeypatch):
    class FakeClient:
        async def get(self, path, params=None, timeout=None):
            return _resp(200, "   \n\t  ")

    monkeypatch.setattr(server, "_get_client", lambda: FakeClient())
    monkeypatch.setattr(server._pacer, "configured_interval", lambda: 0)
    monkeypatch.setattr(server._xml_pacer, "configured_interval", lambda: 0)
    with pytest.raises(GovernmentApiError, match="unreadable response"):
        await server._get_xml_uncached("/api/versioner/v1/full/2026-10-29/title-48.xml", {"section": "15.305"})


@pytest.mark.asyncio
async def test_xml_cache_caches_html_named_entities():
    cache = XmlCache(ttl=60)
    calls = 0

    async def fetch():
        nonlocal calls
        calls += 1
        return "<DIV8 N='15.305'><HEAD>Test</HEAD><P>Space&nbsp;and&nbsp;&eacute;.</P></DIV8>"

    first = await cache.get_or_fetch("k", fetch)
    second = await cache.get_or_fetch("k", fetch)
    assert first == second
    assert calls == 1
    assert cache.hits == 1


@pytest.mark.asyncio
async def test_defined_elsewhere_propagates_government_api_error_and_notes_404(monkeypatch):
    async def fake_search(path, params=None, timeout=None):
        return {
            "results": [
                {
                    "starts_on": "2026-01-01",
                    "hierarchy": {"title": "48", "chapter": "1", "part": "19", "section": "19.001"},
                    "headings": {"section": "Definitions."},
                }
            ]
        }

    monkeypatch.setattr(server, "_get_json", fake_search)

    async def fake_xml_429(path, params=None):
        raise GovernmentApiError("The government's eCFR API is limiting requests right now.")

    monkeypatch.setattr(server, "_get_xml", fake_xml_429)
    with pytest.raises(GovernmentApiError):
        await server._defined_elsewhere("widget", "2026-10-29")

    async def fake_xml_404(path, params=None):
        raise SourceNotFoundError("HTTP 404: Resource not found.")

    monkeypatch.setattr(server, "_get_xml", fake_xml_404)
    out = await server._defined_elsewhere("widget", "2026-10-29")
    assert out[0]["note"] == "not in force on 2026-10-29"


@pytest.mark.asyncio
async def test_compare_versions_omitted_table_summary_and_metadata_diffs(monkeypatch):
    async def fake_resolve(title):
        return "2026-10-29"

    async def fake_xml(path, params=None):
        if "/2025-01-01/" in path:
            return "<DIV8 N='15.305'><HEAD>15.305</HEAD><P>Same.</P><TABLE><TR><TD>Old</TD></TR></TABLE><CITA>[62 FR 1]</CITA></DIV8>"
        return "<DIV8 N='15.305'><HEAD>15.305</HEAD><P>Same.</P><TABLE><TR><TD>New</TD></TR></TABLE><CITA>[90 FR 2]</CITA></DIV8>"

    monkeypatch.setattr(server, "_resolve_date", fake_resolve)
    monkeypatch.setattr(server, "_get_xml", fake_xml)

    res = await server.compare_versions(
        section_id="15.305", date_before="2025-01-01", date_after="2026-10-29", changes_only=True
    )
    assert res["identical"] is False
    assert res["texts_omitted"] is True
    table_change = next(c for c in res["changes"] if c["change"] == "tables")
    assert table_change["before_count"] == 1
    assert table_change["after_count"] == 1
    assert "compare 'before' and 'after'" not in table_change["detail"]
    assert "full texts omitted" in table_change["detail"]
    cita_change = next(c for c in res["changes"] if c["change"] == "citations")
    assert cita_change == {"change": "citations", "before": ["[62 FR 1]"], "after": ["[90 FR 2]"]}


@pytest.mark.asyncio
async def test_only_current_title_isolation_truncation_and_missing_starts_on(monkeypatch):
    async def fake_all_versions(title_n, params):
        part = params.get("part")
        if title_n == 48 and part == "1":
            return (
                [
                    {"identifier": "1.1", "date": "2026-01-01", "issue_date": "2026-01-01", "removed": False},
                    {"identifier": "1.2", "date": "2026-01-01", "issue_date": "2026-01-01", "removed": False},
                ],
                {},
                True,
            )
        if title_n == 2 and part == "1":
            return ([{"identifier": "1.1", "date": "2025-01-01", "issue_date": "2025-01-01", "removed": False}], {}, True)
        if title_n == 48 and part == "99":
            return ([{"identifier": "99.1", "date": "2026-01-01", "issue_date": "2026-01-01", "removed": False}], {}, False)
        return ([], {}, True)

    monkeypatch.setattr(server, "_all_versions", fake_all_versions)
    data = {
        "results": [
            {"starts_on": "2026-01-01", "hierarchy": {"title": "48", "part": "1", "section": "1.1"}},
            {"starts_on": "2020-01-01", "hierarchy": {"title": "2", "part": "1", "section": "1.1"}},
            {"starts_on": "", "hierarchy": {"title": "48", "part": "1", "section": "1.2"}},
            {"starts_on": "2026-01-01", "hierarchy": {"title": "48", "part": "99", "section": "99.1"}},
        ]
    }
    res = await server._only_current(data)
    check = res["current_check"]
    assert len(check["superseded"]) == 1
    assert check["superseded"][0]["section"] == "1.1"
    assert check["older_copies_dropped"] == 0
    assert check["not_checked"] == 2
    assert sum(1 for r in res["results"] if r.get("current_check") == "not checked") == 2


@pytest.mark.asyncio
async def test_validation_fixes_and_roman_probe_resilience(monkeypatch):
    with pytest.raises(UserInputError, match="is in title 2, but title_number is 48"):
        await server.lookup_far_clause(section_id="2 CFR 200.320")
    with pytest.raises(UserInputError, match="is in title 2, but title_number is 48"):
        await server.get_corrections(section="2 CFR 200.320")
    with pytest.raises(UserInputError, match="252 is in Title 48 chapter 2"):
        await server.get_cfr_structure(title_number=48, chapter="1", part="252")
    with pytest.raises(UserInputError, match="15 is in Title 48 chapter 1"):
        await server.find_recent_changes(since_date="2026-01-01", chapter="2", part="15")
    with pytest.raises(UserInputError, match="252 is in Title 48 chapter 2"):
        await server.get_cfr_content(title_number=48, chapter="1", part="252", subpart="A")
    with pytest.raises(UserInputError, match=r"since_date \(2026-06-01\) is after until_date \(2025-01-01\)"):
        await server.get_version_history(section="15.305", since_date="2026-06-01", until_date="2025-01-01")
    with pytest.raises(UserInputError, match=r"last_modified_after \(2026-06-01\) is after last_modified_before \(2025-01-01\)"):
        await server.search_cfr(query="test", last_modified_after="2026-06-01", last_modified_before="2025-01-01")

    # Roman probe failure should not clobber a valid 0-result search
    async def fake_search(path, params=None, timeout=None):
        if params and params.get("hierarchy[chapter]") == "II":
            raise GovernmentApiError("The government's eCFR API isn't responding right now.")
        return {"results": [], "meta": {"total_count": 0}}

    monkeypatch.setattr(server, "_get_json", fake_search)
    res = await server.search_cfr(query="nothing", title=2, chapter="2", current_only=False)
    assert res["results"] == []


def test_pacing_read_state_warns_on_corrupt_json(tmp_path, caplog):
    bad = tmp_path / "state.json"
    bad.write_text("{corrupt", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        state = FederalApiPacer._read_state(bad)
    assert state == {}
    assert any("Corrupt pacing state" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_ecfr5_punctuation_only_definition_rejected():
    """ECFR-5: punctuation-only query term is rejected and produces no bogus mentions."""
    from ecfr_mcp import _definitions

    assert _definitions.find(["*Acquisition* means buying.", "Other paragraph."], "---")["mentions"] == []
    with pytest.raises(server.UserInputError, match="no words left"):
        await server.find_far_definition(term="---")


@pytest.mark.asyncio
async def test_ecfr6_search_cfr_validates_adopted_title_and_independent_chapter():
    """ECFR-6: search_cfr validates adopted cited title and checks part/subpart/section independently."""
    with pytest.raises(server.UserInputError, match="must be between 1 and 50"):
        await server.search_cfr(query="test", section="999 CFR 200.320")
    with pytest.raises(server.UserInputError, match="252.204-7012 is in Title 48 chapter 2"):
        await server.search_cfr(query="test", title=48, chapter="1", part="15", section="252.204-7012")


@pytest.mark.asyncio
async def test_ecfr7_admission_uses_wait_for_not_py311_timeout():
    """ECFR-7: _admission.py is Python 3.10 compatible (uses asyncio.wait_for, not asyncio.timeout)."""
    import asyncio
    import inspect
    from ecfr_mcp import _admission

    source = inspect.getsource(_admission)
    assert "asyncio.timeout" not in source
    assert "asyncio.wait_for" in source

    async def slow_app(scope, receive, send):
        await asyncio.sleep(5)

    app = _admission.AdmissionQueue(slow_app)
    app.request_timeout = 0.05
    sent = []
    delivered = False

    async def receive():
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": b"{}", "more_body": False}
        await asyncio.Event().wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)

    await app({"type": "http", "path": "/mcp", "method": "POST"}, receive, send)
    assert any(m.get("type") == "http.response.start" and m.get("status") == 504 for m in sent)
