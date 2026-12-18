"""Bounded, stateless HTTP deployment of the existing Acquisition.gov tools."""
from __future__ import annotations

import os

from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

from ._admission import AdmissionQueue
from .server import mcp


def create_app():
    hosts = os.environ.get("MCP_ALLOWED_HOSTS", "localhost:*,127.0.0.1:*").split(",")
    origins = os.environ.get("MCP_ALLOWED_ORIGINS", "http://localhost:*,http://127.0.0.1:*").split(",")
    return AdmissionControl(RequestScopedMCP(hosts, origins))


class RequestScopedMCP:
    """Tie the SDK's stateless connection tasks to the owning HTTP request.

    A process-wide SDK lifespan can outlive a cancelled HTTP handler. A fresh
    stateless app/lifespan per POST guarantees that its dispatcher and tool tasks
    are cancelled before the admission slot is released. Uses public SDK APIs.
    """
    def __init__(self, hosts, origins):
        self.security = TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        app = mcp.streamable_http_app(
            stateless_http=True, json_response=True, max_request_body_size=65536,
            transport_security=self.security,
        )
        async with app.router.lifespan_context(app):
            await app(scope, receive, send)


class AdmissionControl(AdmissionQueue):
    """Shared FIFO line: 16 processing, 200 waiting, 55-second total deadline."""

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/health":
            return await JSONResponse({
                "status": "ok", "tools": len(await mcp.list_tools()),
                "release_sha": os.environ.get("RELEASE_SHA", "development"),
                "admission": self.admission_limits,
                "line": self.line_stats,
            })(scope, receive, send)
        if scope["type"] == "http" and scope["path"] == "/mcp" and scope["method"] != "POST":
            return await JSONResponse({"error": "Use POST for stateless MCP requests."},
                status_code=405, headers={"Allow": "POST"})(scope, receive, send)
        return await super().__call__(scope, receive, send)


def main():
    import logging
    import uvicorn
    logging.disable(logging.CRITICAL)  # SDK errors may include raw tool arguments.
    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), access_log=False, log_level="critical")


if __name__ == "__main__":
    main()
