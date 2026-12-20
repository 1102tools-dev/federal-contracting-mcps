"""USAspending MCP government-side error wording and MCP SDK 2.3 input-error guidance."""

# ===========================================================================
# Consolidated from test_government_errors_1027.py
# ===========================================================================

"""Government-side failures reach the client as plain, visible messages.

Every case goes through the real paced request path (_send/_cached) with a
fake HTTP client, so no network is used and the exact wording is pinned.
"""
import asyncio

import httpx
import pytest

import usaspending_gov_mcp.server as srv
from tests._sdk_error_assertions import government_error_text

RAW = "RAW-UPSTREAM-DETAIL-123"


def _down(reason):
    return (
        f"The government's USAspending API isn't responding right now ({reason}). "
        "This is on the government's side; try again in a few minutes."
    )


def _limited(wait):
    return (
        "The government's USAspending API is limiting requests right now. "
        f"This is on the government's side. {wait}"
    )


class _Client:
    is_closed = False

    def __init__(self, outcome):
        self.outcome = outcome

    async def _answer(self, path):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        request = httpx.Request("GET", "https://api.usaspending.gov" + path)
        status, body, headers = self.outcome
        return httpx.Response(status, content=body, headers=headers, request=request)

    async def get(self, path, params=None):
        return await self._answer(path)

    async def post(self, path, json=None):
        return await self._answer(path)


def _run(monkeypatch, outcome, tool="get_award_detail", args=None):
    monkeypatch.setattr(srv, "_get_client", lambda: _Client(outcome))
    args = args if args is not None else {"generated_award_id": "CONT_AWD_X_9700_-NONE-_-NONE-"}
    with pytest.raises(Exception) as caught:
        asyncio.run(srv.mcp.call_tool(tool, args))
    msg = government_error_text(caught.value, tool)
    assert RAW not in str(caught.value)
    return msg


def test_timeout(monkeypatch):
    msg = _run(monkeypatch, httpx.ReadTimeout(RAW))
    assert msg == _down("timed out")


def test_connect_failure(monkeypatch):
    msg = _run(monkeypatch, httpx.ConnectError(RAW))
    assert msg == _down("could not connect")


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_error(monkeypatch, status):
    msg = _run(monkeypatch, (status, f'{{"detail":"{RAW}"}}'.encode(), {}))
    assert msg == _down("it answered with an error")


@pytest.mark.parametrize("body", [
    b"<!doctype html><html><title>" + RAW.encode() + b"</title></html>",
    b"",
    b"null",
    b'["' + RAW.encode() + b'"]',
    b"\xff\xfe" + RAW.encode(),
])
def test_garbage_200(monkeypatch, body):
    msg = _run(monkeypatch, (200, body, {}))
    assert msg == _down("sent an unreadable response")


def test_garbage_200_on_list_endpoint(monkeypatch):
    msg = _run(monkeypatch, (200, b"<html>" + RAW.encode() + b"</html>", {}), "list_states", {})
    assert msg == _down("sent an unreadable response")


def test_rate_limited_with_retry_after(monkeypatch):
    msg = _run(monkeypatch, (429, RAW.encode(), {"Retry-After": "120"}))
    assert msg == _limited("Try again in about 2 minutes.")


def test_rate_limited_without_retry_after(monkeypatch):
    msg = _run(monkeypatch, (429, RAW.encode(), {}))
    assert msg == _limited("Wait a few minutes before trying again.")


def test_rate_limited_post_tool(monkeypatch):
    msg = _run(monkeypatch, (429, RAW.encode(), {"Retry-After": "30"}),
               "search_recipients", {"keyword": "x"})
    assert msg == _limited("Try again in about 1 minute.")


def test_client_404_keeps_request_guidance(monkeypatch):
    """A 404 describes the request, not an outage: it stays visible to clients."""
    monkeypatch.setattr(srv, "_get_client", lambda: _Client((404, b'{"detail":"nope"}', {})))
    with pytest.raises(Exception) as caught:
        asyncio.run(srv.mcp.call_tool("get_award_detail", {"generated_award_id": "CONT_AWD_X_9700_-NONE-_-NONE-"}))
    text = str(caught.value)
    assert "government's" not in text
    assert "USAspending has no award with that ID" in text and "HTTP 404" not in text
    err = caught.value
    while err is not None and type(err).__name__ != "UpstreamValidationError":
        err = err.__cause__
    assert err is not None and isinstance(err, RuntimeError)


# ===========================================================================
# Consolidated from test_sdk23_expected_guidance.py
# ===========================================================================

"""Intentional recovery hints stay visible; unrelated faults stay SDK-masked."""
import asyncio
import copy
import json
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver import exceptions as sdk_errors

import usaspending_gov_mcp.server as srv

FIXTURE = json.loads((Path(__file__).parent / 'fixtures/sdk23_expected_guidance.json').read_text())


@pytest.fixture(autouse=True)
def disable_hosted_cache(monkeypatch):
    monkeypatch.setenv('MCP_RESPONSE_CACHE', '0')


def payload(result):
    data = result.structured_content
    return data['result'] if isinstance(data, dict) and set(data) == {'result'} else data


def visible_rejection(name, arguments, expected):
    with pytest.raises(ToolError) as raised:
        asyncio.run(srv.mcp.call_tool(name, arguments))
    for hint in expected:
        assert hint.lower() in str(raised.value).lower()
    return raised.value


def test_parent_profile_id_reports_uei_recovery_without_network(monkeypatch):
    calls = []
    async def send(method, path, *, params=None, body=None):
        calls.append((method, path, params))
        return json.dumps(FIXTURE['children']).encode()
    monkeypatch.setattr(srv, '_send', send)
    monkeypatch.setattr(srv, '_data_version', lambda: asyncio.sleep(0, result=None))
    parent = FIXTURE['parent']
    visible_rejection('get_recipient_children', {'uei_or_duns': parent['id'], 'year': 2024},
                      ['recipient hash', 'UEI', 'search_recipients', 'uei'])
    assert calls == []
    result = payload(asyncio.run(srv.mcp.call_tool('get_recipient_children',
                     {'uei_or_duns': parent['uei'], 'year': 2024})))
    assert result == {'results': FIXTURE['children'], 'total': len(FIXTURE['children'])}
    assert calls == [('GET', f"/api/v2/recipient/children/{parent['uei']}/", {'year': '2024'})]


def test_supplier_report_limit_reports_paging_recovery_without_network(monkeypatch):
    calls = []
    async def post(path, json):
        calls.append((path, json))
        return copy.deepcopy(FIXTURE['award_page'])
    monkeypatch.setattr(srv, '_post', post)
    args = {'award_type': 'contracts', 'awarding_agency': 'Department of Energy',
            'naics_codes': ['541715'], 'time_period_start': '2024-10-01',
            'time_period_end': '2025-09-30'}
    visible_rejection('search_awards', {**args, 'limit': 200}, ['maximum of 100', 'page'])
    assert calls == []
    with pytest.raises(ValueError) as direct:
        srv._clamp_limit(200, cap=100)
    assert isinstance(direct.value, ToolError)
    assert 'maximum of 100' in str(direct.value)
    result = payload(asyncio.run(srv.mcp.call_tool('search_awards', {**args, 'limit': 100})))
    assert {k: v for k, v in result.items() if k != 'time_period_note'} == FIXTURE['award_page']
    assert len(calls) == 1 and calls[0][0] == '/api/v2/search/spending_by_award/'
    assert calls[0][1]['limit'] == 100 and calls[0][1]['page'] == 1


def test_latest_action_selection_reports_required_window_without_network(monkeypatch):
    calls = []
    async def post(path, json):
        calls.append((path, json))
        return copy.deepcopy(FIXTURE['count'])
    monkeypatch.setattr(srv, '_post', post)
    args = {'awarding_agency': 'Department of Energy', 'naics_codes': ['541715'],
            'date_type': 'action_date'}
    visible_rejection('get_award_count', args, ['time window'])
    assert calls == []
    result = payload(asyncio.run(srv.mcp.call_tool('get_award_count',
                     {**args, 'time_period_start': '2025-08-01', 'time_period_end': '2025-08-31'})))
    assert result == FIXTURE['count']
    assert len(calls) == 1
    assert calls[0][1]['filters']['time_period'] == [
        {'start_date': '2025-08-01', 'end_date': '2025-08-31', 'date_type': 'action_date'}]


def test_unknown_programming_and_source_errors_are_not_expected_guidance(monkeypatch):
    secret = 'private-provider-secret'
    async def post(path, json):
        raise ValueError(secret)
    monkeypatch.setattr(srv, '_post', post)
    with pytest.raises(ToolError) as raised:
        asyncio.run(srv.mcp.call_tool('get_award_count', {'awarding_agency': 'Department of Energy'}))
    assert type(raised.value.__cause__) is ValueError
    # An unexpected failure never shows its own text: plain words and a next step.
    assert str(raised.value) == (
        "Error executing tool get_award_count: Something went wrong reading USAspending's answer. "
        "Try again; if it keeps happening, check usaspending.gov directly."
    )
    assert secret not in str(raised.value)
    request = httpx.Request('GET', 'https://example.invalid/private?api_key=' + secret)
    response = httpx.Response(503, json={'detail': secret}, request=request)
    async def send(*args, **kwargs):
        raise httpx.HTTPStatusError('unavailable', request=request, response=response)
    monkeypatch.setattr(srv, '_send', send)
    monkeypatch.setattr(srv, '_data_version', lambda: asyncio.sleep(0, result=None))
    with pytest.raises(ToolError) as unavailable:
        asyncio.run(srv.mcp.call_tool('get_award_types_reference', {}))
    # A government outage is not a programming error: it is a visible
    # GovernmentApiError (a ToolError) with the plain outage message, and the
    # provider's body and URL never leak.
    outage = unavailable.value
    if type(outage).__name__ != 'GovernmentApiError':
        outage = outage.__cause__
    assert type(outage) is srv.GovernmentApiError and isinstance(outage, ToolError)
    assert str(outage) == (
        "The government's USAspending API isn't responding right now (it answered with an error). "
        "This is on the government's side; try again in a few minutes."
    )
    assert str(outage) in str(unavailable.value)
    assert secret not in str(unavailable.value) and 'api_key' not in str(unavailable.value)
