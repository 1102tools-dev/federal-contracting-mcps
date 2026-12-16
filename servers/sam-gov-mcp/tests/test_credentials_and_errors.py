"""SAM.gov MCP credential guidance, redaction, access status, and error-message regressions."""
from __future__ import annotations

# ===========================================================================
# Consolidated from test_credential_guidance.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Regression tests for 1.0.7 host-neutral credential guidance.

Through 1.0.6 the missing-key error told the user to edit "your Claude Desktop
mcpServers config". That named an application this suite does not support and a
configuration file that does not exist for Codex, Claude Code, or any other MCP
host. The message is the only guidance a user sees at the moment a keyed call
fails, so it must stay host-neutral.

These tests run offline. No key and no network are required.
"""


import os

import pytest
from mcp.server.mcpserver.exceptions import ToolError

os.environ.setdefault("SAM_API_KEY", "SAM-00000000-0000-0000-0000-000000000000")

import sam_gov_mcp.server as srv  # noqa: E402


# Any product name that would make the message wrong for some supported host.
FORBIDDEN_HOST_NAMES = (
    "claude desktop",
    "claude code",
    "codex",
    "copilot",
    "deepseek",
    "cursor",
    "windsurf",
    "librechat",
    "continue",
    "cline",
)


def _missing_key_message(monkeypatch) -> str:
    monkeypatch.delenv("SAM_API_KEY", raising=False)
    with pytest.raises(ToolError) as excinfo:
        srv._get_api_key()
    return str(excinfo.value)


def test_missing_key_message_names_no_specific_host(monkeypatch):
    message = _missing_key_message(monkeypatch).lower()
    for name in FORBIDDEN_HOST_NAMES:
        assert name not in message, (
            f"missing-key guidance names the specific host {name!r}; it must stay "
            f"host-neutral. Got: {message}"
        )


def test_missing_key_message_names_the_env_var(monkeypatch):
    assert "SAM_API_KEY" in _missing_key_message(monkeypatch)


def test_missing_key_message_points_at_generic_credential_config(monkeypatch):
    message = _missing_key_message(monkeypatch).lower()
    assert "launching environment" in message
    assert "mcp credential configuration" in message


def test_missing_key_message_links_current_help_source(monkeypatch):
    assert "https://sam.gov/help" in _missing_key_message(monkeypatch)


def test_malformed_key_message_names_no_specific_host(monkeypatch):
    monkeypatch.setenv("SAM_API_KEY", "not-a-sam-key")
    with pytest.raises(ToolError) as excinfo:
        srv._get_api_key()
    message = str(excinfo.value).lower()
    for name in FORBIDDEN_HOST_NAMES:
        assert name not in message, (
            f"malformed-key guidance names the specific host {name!r}. Got: {message}"
        )


def test_valid_key_is_returned_unchanged(monkeypatch):
    key = "SAM-00000000-0000-0000-0000-000000000000"
    monkeypatch.setenv("SAM_API_KEY", f"  {key}  ")
    assert srv._get_api_key() == key


# ===========================================================================
# Consolidated from test_credential_redaction.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Credential-redaction regressions for SAM.gov requests."""


import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import sam_gov_mcp.server as srv


SECRET = "SAM-rc5-secret-value"


class _Client:
    def __init__(self, response: httpx.Response | None = None) -> None:
        self.response = response

    async def get(self, url: str) -> httpx.Response:
        if self.response is None:
            request = httpx.Request("GET", url)
            raise httpx.ConnectError(f"failed request {url}", request=request)
        return self.response


@pytest.fixture(autouse=True)
def _credential_environment(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv("SAM_API_KEY", SECRET)
    monkeypatch.setenv("FEDERAL_API_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setenv("FEDERAL_API_PACING_DIR", str(tmp_path))


def test_invalid_format_guidance_never_echoes_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invalid = "definitely-not-a-sam-key"
    monkeypatch.setenv("SAM_API_KEY", invalid)
    with pytest.raises(ToolError) as captured:
        srv._get_api_key()
    assert invalid not in str(captured.value)
    assert invalid[:10] not in str(captured.value)


def test_server_suppresses_credential_bearing_http_info_logs() -> None:
    assert srv.mcp.settings.log_level == "WARNING"


def test_error_formatting_redacts_raw_and_encoded_key() -> None:
    body = f"raw={SECRET}&api_key={SECRET}"
    rendered = srv._format_error(400, body, SECRET)
    assert SECRET not in rendered
    assert "raw=" not in rendered


def test_json_payload_is_redacted_before_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = httpx.Request("GET", "https://api.sam.gov/test")
    response = httpx.Response(
        200,
        json={"echo": SECRET, "nested": {"url": f"api_key={SECRET}"}},
        headers={"content-type": "application/json"},
        request=request,
    )
    monkeypatch.setattr(srv, "_get_client", lambda: _Client(response))
    result = asyncio.run(srv._get("/test", {"q": "value"}))
    assert SECRET not in repr(result)
    assert "[REDACTED]" in repr(result)


def test_network_error_url_never_echoes_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(srv, "_get_client", lambda: _Client())
    with pytest.raises(ToolError) as captured:
        asyncio.run(srv._get("/test", {"q": "value"}))
    assert SECRET not in str(captured.value)
    assert "(could not connect)" in str(captured.value)


# ===========================================================================
# Consolidated from test_access_status.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Credential-readiness and model-visible failure contract."""


import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import sam_gov_mcp.server as srv
from sam_gov_mcp.server import mcp


def _payload(result):
    return result.structured_content if hasattr(result, "structured_content") else result[1]


@pytest.mark.parametrize("value", [None, "", "   \t"])
def test_access_status_reports_missing_required_without_exposing_values(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("SAM_API_KEY", raising=False)
    else:
        monkeypatch.setenv("SAM_API_KEY", value)
    payload = _payload(asyncio.run(mcp.call_tool("get_access_status", {})))
    assert payload["status"] == "missing_required"
    assert payload["credential_env"] == "SAM_API_KEY"
    assert payload["fallback"] is None
    assert payload["validation"] == "presence_only"


def test_access_status_reports_configured_unverified_and_redacts_value(monkeypatch):
    secret = "SAM-11111111-1111-1111-1111-111111111111"
    monkeypatch.setenv("SAM_API_KEY", secret)
    payload = _payload(asyncio.run(mcp.call_tool("get_access_status", {})))
    assert payload["status"] == "configured_unverified"
    assert secret not in repr(payload)


def test_missing_key_is_model_visible_and_never_calls_network(monkeypatch):
    monkeypatch.delenv("SAM_API_KEY", raising=False)
    called = False

    async def handler(request):
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    srv._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(ToolError, match="Missing required credential: SAM_API_KEY") as excinfo:
        asyncio.run(mcp.call_tool("search_opportunities", {
            "posted_from": "01/01/2026",
            "posted_to": "01/02/2026",
        }))
    assert "https://sam.gov/help" in str(excinfo.value)
    assert "paste the key" in str(excinfo.value)
    assert called is False
    asyncio.run(srv._client.aclose())
    srv._client = None


@pytest.mark.parametrize("status", [401, 403, 429])
def test_auth_and_rate_failures_remain_model_visible_and_redacted(monkeypatch, status):
    secret = "SAM-22222222-2222-2222-2222-222222222222"
    monkeypatch.setenv("SAM_API_KEY", secret)

    async def handler(request):
        return httpx.Response(status, text=f"rejected api_key={secret}", request=request)

    srv._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(ToolError) as excinfo:
        asyncio.run(mcp.call_tool("search_opportunities", {
            "posted_from": "01/01/2026",
            "posted_to": "01/02/2026",
        }))
    message = str(excinfo.value)
    assert secret not in message
    if status == 429:
        assert "is limiting requests right now" in message
    else:
        assert f"{status}" in message
    asyncio.run(srv._client.aclose())
    srv._client = None


# ===========================================================================
# Consolidated from test_clear_error_messages.py
# ===========================================================================

# SPDX-License-Identifier: MIT
"""Exact wording for government-side failures: no raw bodies, no exception text,
and never blame the user's input for a timeout or dropped connection."""


import asyncio

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import sam_gov_mcp.server as srv

KEY = SECRET


class _Client_s4:
    def __init__(self, response: httpx.Response | None = None, exc: Exception | None = None):
        self.response, self.exc = response, exc

    async def get(self, url: str) -> httpx.Response:
        if self.exc is not None:
            raise self.exc
        return self.response


# (_credential_environment above already sets SAM_API_KEY, interval=0, and pacing dir)


def _resp(status: int, content: bytes, ctype: str, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(
        status,
        headers={"content-type": ctype, **(headers or {})},
        content=content,
        request=httpx.Request("GET", "https://api.sam.gov/x"),
    )


def _error(monkeypatch, client: _Client_s4) -> str:
    monkeypatch.setattr(srv, "_get_client", lambda: client)
    with pytest.raises(ToolError) as captured:
        asyncio.run(srv._get("/x", {"q": "v"}))
    return str(captured.value)


UNREADABLE = (
    "The government's SAM.gov API isn't responding right now (sent an unreadable "
    "response). This is on the government's side; try again in a few minutes."
)


def test_429_without_retry_after(monkeypatch):
    msg = _error(monkeypatch, _Client_s4(_resp(429, b'{"message":"throttled nextAccessTime"}', "application/json")))
    assert msg == (
        "The government's SAM.gov API is limiting requests right now. Each SAM.gov "
        "API key also has a daily request allowance. This is on the government's "
        "side. Wait a few minutes before trying again."
    )
    assert "nextAccessTime" not in msg and "Do not retry" not in msg


def test_429_with_retry_after(monkeypatch):
    msg = _error(monkeypatch, _Client_s4(_resp(429, b"{}", "application/json", {"Retry-After": "120"})))
    assert msg.endswith("This is on the government's side. Try again in about 2 minutes.")


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_5xx_is_government_unavailable(monkeypatch, status):
    msg = _error(monkeypatch, _Client_s4(_resp(status, b"<html><h1>Gateway stack trace</h1></html>", "text/html")))
    assert msg == (
        f"The government's SAM.gov API isn't responding right now (error {status}). "
        "This is on the government's side; try again in a few minutes."
    )


def test_other_4xx_has_no_raw_body(monkeypatch):
    msg = _error(monkeypatch, _Client_s4(_resp(405, b"secret upstream detail", "text/plain")))
    assert msg == "HTTP 405: SAM.gov rejected this request."


def test_generic_400_has_no_raw_body(monkeypatch):
    msg = _error(monkeypatch, _Client_s4(_resp(400, b"some upstream detail", "text/plain")))
    assert msg == (
        "HTTP 400: SAM.gov rejected the request parameters. Check the search "
        "values and try again."
    )


def test_invalid_search_400_keeps_guidance_without_body(monkeypatch):
    msg = _error(monkeypatch, _Client_s4(_resp(400, b"INVALID_SEARCH_PARAMETER: foo=bar", "text/plain")))
    assert msg.startswith("HTTP 400: Invalid search parameter.")
    assert msg.endswith("Dates must be MM/DD/YYYY, not ISO 8601.")
    assert "foo=bar" not in msg


def test_date_400_keeps_guidance_without_body(monkeypatch):
    msg = _error(monkeypatch, _Client_s4(_resp(400, b"date range format bad xyz123", "text/plain")))
    assert msg.endswith("Opportunity postedFrom/postedTo range max is 364 days.")
    assert "xyz123" not in msg


def test_plain_404_has_no_raw_body(monkeypatch):
    msg = _error(monkeypatch, _Client_s4(_resp(404, b"route xyz123 missing", "text/plain")))
    assert msg == "HTTP 404: SAM.gov did not find a record matching this request."


def test_401_keeps_key_message(monkeypatch):
    msg = _error(monkeypatch, _Client_s4(_resp(401, b"<h1>API_KEY_INVALID</h1>", "text/html")))
    assert msg.startswith("Configured credential rejected: SAM.gov returned HTTP 401.")


def test_non_object_json_200(monkeypatch):
    msg = _error(monkeypatch, _Client_s4(_resp(200, b'"Max value allowed is 100"', "application/json")))
    assert msg == UNREADABLE


def test_malformed_json_200(monkeypatch):
    msg = _error(monkeypatch, _Client_s4(_resp(200, b'{"totalRecords": 1, ', "application/json")))
    assert msg == UNREADABLE


def test_non_json_200(monkeypatch):
    msg = _error(monkeypatch, _Client_s4(_resp(200, b"<html>maintenance page</html>", "text/html")))
    assert msg == UNREADABLE
    assert "maintenance" not in msg


def test_html_key_invalid_200_keeps_key_message(monkeypatch):
    msg = _error(monkeypatch, _Client_s4(_resp(200, b"<h1>API_KEY_INVALID</h1>", "text/html")))
    assert msg.startswith("Configured credential rejected: SAM.gov returned HTTP 403.")


def test_timeout_does_not_blame_input(monkeypatch):
    exc = httpx.ReadTimeout("timed out reading https://api.sam.gov/x?api_key=" + KEY)
    msg = _error(monkeypatch, _Client_s4(exc=exc))
    assert msg == (
        "The government's SAM.gov API isn't responding right now (timed out). "
        "This is on the government's side; try again in a few minutes."
    )
    assert KEY not in msg


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ConnectError("Connection reset by peer"),
        httpx.RemoteProtocolError("Server disconnected without sending a response (EOF)"),
        httpx.ReadError(""),
    ],
)
def test_reset_or_eof_does_not_blame_input(monkeypatch, exc):
    msg = _error(monkeypatch, _Client_s4(exc=exc))
    assert msg == (
        "The government's SAM.gov API isn't responding right now (could not "
        "connect). This is on the government's side; try again in a few minutes."
    )
    for bad in ("firewall", "special characters", "Original error", "reset", "EOF"):
        assert bad not in msg


def test_pacer_runtime_error_is_visible_tool_error(monkeypatch):
    monkeypatch.setenv("FEDERAL_API_MIN_INTERVAL_SECONDS", "not-a-number")
    msg = _error(monkeypatch, _Client_s4(_resp(200, b"{}", "application/json")))
    assert "FEDERAL_API_MIN_INTERVAL_SECONDS" in msg


# ===========================================================================
# Consolidated from test_round4_recovery.py
# ===========================================================================

"""Ordinary cross-tool research mistakes must retain repair guidance."""
import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from sam_gov_mcp import server as srv


@pytest.mark.parametrize(
    "name, arguments, guidance",
    [
        (
            "search_contract_awards",
            {"piid": "N0001925G0003", "date_signed": "2026-10-05"},
            ["date_signed", "MM/DD/YYYY"],
        ),
        (
            "search_assistance_subawards",
            {"agency_code": "075"},
            ["four-digit", "CGAC"],
        ),
    ],
)
def test_registered_research_recovery_before_network(monkeypatch, name, arguments, guidance):
    async def no_network(*args, **kwargs):
        pytest.fail("Anticipated input recovery must precede the API request")

    monkeypatch.setattr(srv, "_get", no_network)
    # Opportunity dates are ISO; award dates are MM/DD/YYYY. Organization
    # hierarchy CGAC codes are not the four-digit assistance agency codes.
    with pytest.raises(ToolError) as error:
        asyncio.run(srv.mcp.call_tool(name, arguments))
    assert all(hint in str(error.value) for hint in guidance)


def test_unexpected_source_failure_is_not_classified_as_user_input(monkeypatch):
    async def broken_source(*args, **kwargs):
        raise ValueError("source response decode failed")

    monkeypatch.setattr(srv, "_get", broken_source)
    with pytest.raises(ToolError) as error:
        asyncio.run(srv.mcp.call_tool("lookup_psc_code", {"code": "R425"}))
    causes = []
    cause = error.value
    while cause is not None:
        causes.append(cause)
        cause = cause.__cause__
    assert any(type(cause) is ValueError for cause in causes)
    assert not any(isinstance(cause, srv.UserInputError) for cause in causes)
