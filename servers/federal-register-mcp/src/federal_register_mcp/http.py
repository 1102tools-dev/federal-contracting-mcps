"""Bounded, stateless HTTP deployment of the existing Federal Register tools."""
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
            health = {
                "status": "ok", "tools": len(await mcp.list_tools()),
                "release_sha": os.environ.get("RELEASE_SHA", "development"),
                "admission": self.admission_limits,
                "line": self.line_stats,
                "cache": server._cache.stats(),
            }
            copy = server.copy_stats()
            if copy is not None:  # the origin's local Federal Register copy, when configured
                health["copy"] = copy
            return await JSONResponse(health)(scope, receive, send)
        release = os.environ.get("RELEASE_SHA", "").strip()
        # "copy" or "live" per upstream question; recorded only when the copy is configured.
        answer_sources: list[str] = []
        answer_token = server._answer_sources.set(answer_sources)
        copy_trace = {"ms": 0.0, "stale": False}
        copy_token = server._copy_trace.set(copy_trace)
        if scope["type"] == "http":
            release_header = (b"x-1102tools-release", release.encode("latin-1")) if release else None
            original_send = send

            async def send_with_headers(message):
                if message["type"] == "http.response.start":
                    headers = list(message.get("headers", []))
                    if release_header and not any(k.lower() == b"x-1102tools-release" for k, _ in headers):
                        headers.append(release_header)
                    if answer_sources and not any(k.lower() == b"x-1102tools-answer" for k, _ in headers):
                        # copy only when every upstream question was answered by the copy
                        answer = "copy" if all(a == "copy" for a in answer_sources) else "live"
                        headers.append((b"x-1102tools-answer", answer.encode("latin-1")))
                    if copy_trace["ms"] and not any(k.lower() == b"x-1102tools-copy-ms" for k, _ in headers):
                        headers.append((b"x-1102tools-copy-ms", str(int(copy_trace["ms"])).encode("ascii")))
                    if copy_trace["stale"] and not any(k.lower() == b"x-1102tools-no-edge-cache" for k, _ in headers):
                        # An older copy answer stood in for a live outage: not kept at the edge.
                        headers.append((b"x-1102tools-no-edge-cache", b"1"))
                    message = {**message, "headers": headers}
                await original_send(message)

            send = send_with_headers
        # 1102tools' own health checks are counted apart from real users.
        token = mark_monitor_call(scope["type"] == "http" and is_monitor_scope(scope))
        try:
            return await super().__call__(scope, receive, send)
        finally:
            reset_monitor_call(token)
            server._answer_sources.reset(answer_token)
            server._copy_trace.reset(copy_token)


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
    _suppress_noisy_loggers()
    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
