"""Bounded, stateless HTTP deployment of the existing GSA CALC+ tools."""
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
    return ToolCallTrace(AdmissionControl(app))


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
        if scope["type"] == "http" and release:
            release_header = (b"x-1102tools-release", release.encode("latin-1"))
            original_send = send

            async def send_with_release(message):
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", []))
                    if not any(k.lower() == b"x-1102tools-release" for k, _ in headers):
                        headers.append(release_header)
                    message = {**message, "headers": headers}
                await original_send(message)

            send = send_with_release
        # 1102tools' own health checks are counted apart from real users.
        token = mark_monitor_call(scope["type"] == "http" and is_monitor_scope(scope))
        try:
            return await super().__call__(scope, receive, send)
        finally:
            reset_monitor_call(token)

    async def response_start(self, message):
        # Preserve the provider cooldown in the outer Durable Object.
        # Corrupt pacing state must fail closed on upstream GSA calls, not
        # crash initialize, tools/list, cached responses, or validation errors.
        try:
            cooldown = await server._pacer.cooldown_remaining()
        except (RuntimeError, OSError):
            cooldown = 0
        if cooldown:
            message = dict(message)
            message["headers"] = list(message.get("headers", [])) + [
                (b"x-1102tools-provider-retry-after", str(cooldown).encode("ascii"))
            ]
        return message


def main():
    import logging
    import uvicorn
    logging.disable(logging.CRITICAL)  # SDK errors may include raw tool arguments.
    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), access_log=False, log_level="critical")


if __name__ == "__main__":
    main()
