"""Regulations.gov MCP access status, credential redaction, and government error messages."""
from __future__ import annotations

# ===========================================================================
# Consolidated from test_access_status.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Credential-readiness contract for Regulations.gov access."""


import asyncio

import pytest

from regulationsgov_mcp.server import mcp


def _payload(result):
    return result.structured_content if hasattr(result, "structured_content") else result[1]


def _set_key(monkeypatch, value):
    monkeypatch.delenv("REGULATIONS_HOSTED", raising=False)
    if value is None:
        monkeypatch.delenv("REGULATIONS_GOV_API_KEY", raising=False)
    else:
        monkeypatch.setenv("REGULATIONS_GOV_API_KEY", value)


@pytest.mark.parametrize("value", [None, "", "   \t"])
def test_access_status_reports_missing_key_and_setup(monkeypatch, value):
    _set_key(monkeypatch, value)
    payload = _payload(asyncio.run(mcp.call_tool("get_access_status", {})))
    assert payload["status"] == "key_missing"
    assert payload["credential_env"] == "REGULATIONS_GOV_API_KEY"
    assert payload["setup_url"] == "https://open.gsa.gov/api/regulationsgov/#getting-started"
    assert "DEMO_KEY" not in repr(payload) and "fallback" not in payload


def test_access_status_reports_configured_unverified_without_value(monkeypatch):
    secret = "regulations-secret-value"
    _set_key(monkeypatch, secret)
    payload = _payload(asyncio.run(mcp.call_tool("get_access_status", {})))
    assert payload["status"] == "configured_unverified"
    assert secret not in repr(payload)


def test_server_publishes_no_instructions():
    # The hosted release gate rejects initialize instructions; key setup
    # guidance travels in tool errors and get_access_status instead.
    assert not mcp.instructions


@pytest.mark.parametrize("value", [None, "", "   \t"])
def test_data_tools_without_key_ask_for_one_before_any_request(monkeypatch, value):
    from regulationsgov_mcp import server

    _set_key(monkeypatch, value)
    monkeypatch.setattr(server, "_get_client", lambda: pytest.fail("no key, so no upstream request"))
    with pytest.raises(Exception, match="set\\s+REGULATIONS_GOV_API_KEY") as caught:
        asyncio.run(mcp.call_tool("get_docket_detail", {"docket_id": "FAR-2023-0008"}))
    assert "DEMO_KEY" not in str(caught.value)


def test_data_results_have_no_access_note_with_configured_key(monkeypatch):
    from regulationsgov_mcp import server

    async def fake_get(path, params=None):
        return {"data": {"id": "FAR-2023-0008", "attributes": {"title": "Case"}}}

    secret = "regulations-secret-value"
    _set_key(monkeypatch, secret)
    monkeypatch.setattr(server, "_get", fake_get)
    payload = _payload(asyncio.run(mcp.call_tool("get_docket_detail", {"docket_id": "FAR-2023-0008"})))
    assert "access_note" not in payload
    assert secret not in repr(payload)


# ===========================================================================
# Consolidated from test_credential_redaction.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Credential-redaction regressions for Regulations.gov requests."""


import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import regulationsgov_mcp.server as srv


def test_server_suppresses_credential_bearing_http_info_logs() -> None:
    assert srv.mcp.settings.log_level == "WARNING"


SECRET = "rc5-regulations-secret/value"


class _Response:
    status_code = 200
    text = ""
    headers = {"content-type": "application/json"}

    def json(self) -> dict[str, str]:
        return {"echo": SECRET, "url": f"api_key={SECRET}"}


class _Client:
    async def get(self, _url: str, headers=None) -> _Response:
        return _Response()


@pytest.fixture(autouse=True)
def _credential_environment(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("REGULATIONS_GOV_API_KEY", SECRET)
    monkeypatch.setenv("FEDERAL_API_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("FEDERAL_API_PACING_DIR", str(tmp_path))
    monkeypatch.delenv("REGULATIONS_HOSTED", raising=False)
    monkeypatch.setattr(srv, "_upstream_starts", srv.collections.deque())


def test_error_formatting_redacts_raw_and_encoded_key() -> None:
    body = f"raw={SECRET}&api_key=rc5-regulations-secret%2Fvalue"
    rendered = srv._format_error(500, body, SECRET)
    assert SECRET not in rendered
    assert "rc5-regulations-secret%2Fvalue" not in rendered
    # Government errors carry no response body at all.
    assert rendered == (
        "The government's Regulations.gov API isn't responding right now (error 500). "
        "This is on the government's side; try again in a few minutes."
    )


def test_json_payload_is_redacted_before_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(srv, "_get_client", lambda: _Client())
    result = asyncio.run(srv._get("documents", {"filter[searchTerm]": "FAR"}))
    assert SECRET not in repr(result)
    assert "[REDACTED]" in repr(result)


def test_network_error_url_never_echoes_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FailingClient:
        async def get(self, url: str, headers=None) -> _Response:
            # Echo the credential header too: a transport error must not leak it.
            request = httpx.Request("GET", url, headers=headers)
            raise httpx.ConnectError(f"failed request {url} {headers}", request=request)

    monkeypatch.setattr(srv, "_get_client", lambda: FailingClient())
    with pytest.raises(ToolError) as captured:
        asyncio.run(srv._get("documents", {"filter[searchTerm]": "FAR"}))
    assert SECRET not in str(captured.value)
    assert "rc5-regulations-secret%2Fvalue" not in str(captured.value)
    assert "failed request" not in str(captured.value)
    assert str(captured.value) == (
        "The government's Regulations.gov API isn't responding right now (could not connect). "
        "This is on the government's side; try again in a few minutes."
    )
    assert captured.value.__cause__ is None and captured.value.__suppress_context__


class _RecordingClient:
    def __init__(self, response: _Response) -> None:
        self.response, self.calls = response, []

    async def get(self, url: str, headers=None) -> _Response:
        self.calls.append((url, dict(headers or {})))
        return self.response


def test_key_is_sent_in_header_never_in_url(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _RecordingClient(_Response())
    monkeypatch.setattr(srv, "_get_client", lambda: client)
    asyncio.run(srv._get("documents", {"filter[searchTerm]": "FAR"}))
    ((url, headers),) = client.calls
    assert headers == {"X-Api-Key": SECRET}
    assert "filter%5BsearchTerm%5D=FAR" in url
    assert "api_key" not in url and SECRET not in url and "rc5-regulations-secret%2Fvalue" not in url


def test_rejected_key_error_is_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    class Rejected(_Response):
        status_code = 403
        text = f'{{"error":{{"code":"API_KEY_INVALID","message":"invalid api_key {SECRET}"}}}}'

    monkeypatch.setattr(srv, "_get_client", lambda: _RecordingClient(Rejected()))
    with pytest.raises(ToolError) as captured:
        asyncio.run(srv._get("documents", {"filter[searchTerm]": "FAR"}))
    assert "HTTP 403" in str(captured.value)
    assert SECRET not in str(captured.value) and "rc5-regulations-secret%2Fvalue" not in str(captured.value)


# ===========================================================================
# Consolidated from test_government_messages.py
# ===========================================================================

"""Plain government-side error messages: no raw bodies, no exception text."""
import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from regulationsgov_mcp import server as srv

KEY = SECRET
UNAVAILABLE = (
    "The government's Regulations.gov API isn't responding right now ({}). "
    "This is on the government's side; try again in a few minutes."
)


# (_credential_environment above already sets REGULATIONS_GOV_API_KEY, interval=0, pacing dir, clears REGULATIONS_HOSTED, and resets _upstream_starts)


def _call(monkeypatch, handler):
    class FakeClient:
        async def get(self, url, headers=None):
            return handler(httpx.Request("GET", url, headers=headers))

    monkeypatch.setattr(srv, "_get_client", lambda: FakeClient())
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv._get("documents", {"filter[searchTerm]": "FAR"}))
    text = str(exc.value)
    assert KEY not in text
    return text


def test_timeout_message(monkeypatch):
    def handler(request):
        raise httpx.ReadTimeout(f"secret-timeout-detail {request.url}", request=request)

    text = _call(monkeypatch, handler)
    assert text == UNAVAILABLE.format("timed out")
    assert "secret-timeout-detail" not in text


def test_connect_error_message(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("secret-dns-detail", request=request)

    text = _call(monkeypatch, handler)
    assert text == UNAVAILABLE.format("could not connect")
    assert "secret-dns-detail" not in text


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_5xx_message_has_status_and_no_body(monkeypatch, status):
    text = _call(monkeypatch, lambda r: httpx.Response(
        status, text="<html><title>BODY-LEAK</title></html>", request=r))
    assert text == UNAVAILABLE.format(f"error {status}")
    assert "BODY-LEAK" not in text
    assert "firewall" not in text and "special characters" not in text


@pytest.mark.parametrize("content", [b"<html>BODY-LEAK</html>", b"{broken", b"[1, 2]", b'"BODY-LEAK"'])
def test_unreadable_200_message(monkeypatch, content):
    text = _call(monkeypatch, lambda r: httpx.Response(200, content=content, request=r))
    assert text == UNAVAILABLE.format("sent an unreadable response")
    assert "BODY-LEAK" not in text


@pytest.mark.parametrize("hosted,retry_after,expected", [
    (None, "90",
     "The government's Regulations.gov API is limiting requests right now. "
     "Your Regulations.gov API key allows 1,000 calls per hour by default. "
     "This is on the government's side. Try again in about 2 minutes."),
    (None, None,
     "The government's Regulations.gov API is limiting requests right now. "
     "Your Regulations.gov API key allows 1,000 calls per hour by default. "
     "This is on the government's side. Wait a few minutes before trying again."),
    ("1", "90",
     "The government's Regulations.gov API is limiting requests right now. "
     "This is on the government's side. Try again in about 2 minutes."),
    ("1", None,
     "The government's Regulations.gov API is limiting requests right now. "
     "This is on the government's side. Wait a few minutes before trying again."),
])
def test_429_messages(monkeypatch, hosted, retry_after, expected):
    if hosted:
        monkeypatch.setenv("REGULATIONS_HOSTED", hosted)
    headers = {"Retry-After": retry_after} if retry_after else {}
    text = _call(monkeypatch, lambda r: httpx.Response(
        429, headers=headers, text='{"error":{"code":"OVER_RATE_LIMIT","message":"BODY-LEAK"}}', request=r))
    assert text == expected


def test_waf_403_keeps_hint_without_body(monkeypatch):
    text = _call(monkeypatch, lambda r: httpx.Response(
        403, text="<html><title>Request Rejected BODY-LEAK</title></html>", request=r))
    assert text == (
        "HTTP 403: Request blocked. Common cause: Regulations.gov's WAF "
        "rejects angle brackets and a handful of other patterns. Remove "
        "special characters from search terms."
    )


@pytest.mark.parametrize("hosted,expected", [
    (None, "This Regulations.gov install has used its hourly budget of 2 government calls. "
           "Try again in about 60 minutes."),
    ("1", "The hosted Regulations.gov server has used its shared hourly budget of 2 calls. "
          "Try again in about 60 minutes. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted"),
])
def test_hourly_budget_messages(monkeypatch, hosted, expected):
    if hosted:
        monkeypatch.setenv("REGULATIONS_HOSTED", hosted)
    monkeypatch.setattr(srv, "HOURLY_UPSTREAM_CAP", 2)
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(200, json={"data": []}, request=request)

    class FakeClient:
        async def get(self, url, headers=None):
            return handler(httpx.Request("GET", url, headers=headers))

    monkeypatch.setattr(srv, "_get_client", lambda: FakeClient())
    for _ in range(2):
        asyncio.run(srv._get("documents", {"filter[searchTerm]": "FAR"}))
    with pytest.raises(ToolError) as exc:
        asyncio.run(srv._get("documents", {"filter[searchTerm]": "FAR"}))
    assert str(exc.value) == expected
    assert len(calls) == 2
