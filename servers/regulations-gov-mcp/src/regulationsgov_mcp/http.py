"""Bounded, stateless HTTP deployment of the existing Regulations.gov tools."""
from __future__ import annotations

import os

from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

from ._admission import AdmissionQueue
from ._response_cache import ToolCallTrace, is_monitor_scope, mark_monitor_call, reset_monitor_call
from .server import mcp
from . import server


def create_app():
    hosts = os.environ.get("MCP_ALLOWED_HOSTS", "localhost:*,127.0.0.1:*").split(",")
    origins = os.environ.get("MCP_ALLOWED_ORIGINS", "http://localhost:*,http://127.0.0.1:*").split(",")
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=65536,
        transport_security=TransportSecuritySettings(
            allowed_hosts=hosts, allowed_origins=origins,
        ),
    )
    # Outermost, so its log line sees the answer headers AdmissionControl adds.
    return ToolCallTrace(AdmissionControl(app), edge_ttl_caps={"get_access_status": 60})


class AdmissionControl(AdmissionQueue):
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/health":
            return await JSONResponse({
                "status": "ok", "tools": len(await mcp.list_tools()),
                "release_sha": os.environ.get("RELEASE_SHA", "development"),
                "admission": self.admission_limits,
                "line": self.line_stats,
                "cache": server._cache.stats(),
            })(scope, receive, send)
        release = os.environ.get("RELEASE_SHA", "").strip()
        retry_box: list[int] = []
        if scope["type"] == "http":
            release_header = (
                (b"x-1102tools-release", release.encode("latin-1")) if release else None
            )
            original_send = send

            async def send_with_headers(message):
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", []))
                    if release_header and not any(
                        k.lower() == b"x-1102tools-release" for k, _ in headers
                    ):
                        headers.append(release_header)
                    if retry_box and not any(
                        k.lower() == b"x-1102tools-provider-retry-after" for k, _ in headers
                    ):
                        headers.append(
                            (b"x-1102tools-provider-retry-after", str(max(retry_box)).encode("ascii"))
                        )
                    message = {**message, "headers": headers}
                await original_send(message)

            send = send_with_headers
        # 1102tools' own health checks are counted apart from real users.
        token = mark_monitor_call(scope["type"] == "http" and is_monitor_scope(scope))
        retry_token = server._provider_retry_after.set(retry_box)
        try:
            return await super().__call__(scope, receive, send)
        finally:
            server._provider_retry_after.reset(retry_token)
            reset_monitor_call(token)



def require_hosted_credential() -> None:
    """Refuse to serve a hosted deployment that lacks the publisher key.

    Without it every data tool would fail. Failing to start makes the release
    verification's /health wait fail instead of shipping a degraded service.
    """
    if os.environ.get("REGULATIONS_HOSTED", "").strip() == "1" and not os.environ.get(
        "REGULATIONS_GOV_API_KEY", ""
    ).strip():
        raise SystemExit("REGULATIONS_GOV_API_KEY is required when REGULATIONS_HOSTED=1")


_NOISY_LOGGERS = ("mcp", "httpx", "httpcore", "uvicorn.access")


def _suppress_noisy_loggers() -> None:
    """Silence SDK and HTTP client loggers that may include raw tool arguments
    or URLs without disabling application or pacing WARNING logs."""
    import logging

    for name in _NOISY_LOGGERS:
        logger = logging.getLogger(name)
        logger.setLevel(logging.CRITICAL)
        logger.propagate = False


def main():
    import uvicorn
    require_hosted_credential()
    _suppress_noisy_loggers()
    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
