"""Bounded, stateless HTTP deployment of the existing USAspending tools."""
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
    return ToolCallTrace(AdmissionControl(app), edge_ttl_caps={"awards_last_updated": 60})


class AdmissionControl(AdmissionQueue):
    async def __call__(self, scope, receive, send):
        # This app is the hosted server: it lists only server.HOSTED_TOOLS.
        edition_token = server.set_hosted_edition(True)
        try:
            return await self._serve(scope, receive, send)
        finally:
            server.reset_hosted_edition(edition_token)

    async def _serve(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/health":
            health = {
                "status": "ok", "tools": len(await mcp.list_tools()),
                "release_sha": os.environ.get("RELEASE_SHA", "development"),
                "admission": self.admission_limits,
                "line": self.line_stats,
                "cache": server._cache.stats(),
            }
            copy = server.copy_stats()
            if copy is not None:  # the origin's local contracts copy, when configured
                health["copy"] = copy
            return await JSONResponse(health)(scope, receive, send)
        release = os.environ.get("RELEASE_SHA", "").strip()
        retry_after_holder: list[int] = []
        retry_token = server._provider_retry_after.set(retry_after_holder)
        # "copy" or "live" per upstream question; recorded only when the copy is configured.
        answer_sources: list[str] = []
        answer_token = server._answer_sources.set(answer_sources)
        copy_trace = {"ms": 0.0, "failed": False}
        copy_token = server._copy_trace.set(copy_trace)
        source_trace = {"ms": 0.0, "wait_ms": 0.0}
        source_token = server._source_trace.set(source_trace)
        # The government source's status behind an error, if any (never in the error text).
        upstream_statuses: list[int] = []
        upstream_token = server._upstream_status.set(upstream_statuses)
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
                    if retry_after_holder and not any(
                        k.lower() == b"x-1102tools-provider-retry-after"
                        for k, _ in headers
                    ):
                        headers.append((
                            b"x-1102tools-provider-retry-after",
                            str(max(retry_after_holder)).encode("latin-1"),
                        ))
                    if answer_sources and not any(
                        k.lower() == b"x-1102tools-answer" for k, _ in headers
                    ):
                        if "removed" in answer_sources:
                            # A tool the hosted server no longer offers: a notice, not data.
                            answer = "removed"
                        else:
                            # copy only when every upstream question was answered by the copy
                            answer = "copy" if all(a == "copy" for a in answer_sources) else "live"
                        headers.append((b"x-1102tools-answer", answer.encode("latin-1")))
                        versions = copy_trace.get("versions")
                        if answer == "copy" and versions and not any(
                            k.lower() == b"x-1102tools-data-version" for k, _ in headers
                        ):
                            # The copy's data version (the oldest, when a call read more than one),
                            # so the edge does not serve this answer once a newer copy is live.
                            headers.append((b"x-1102tools-data-version", min(versions).encode("latin-1")))
                        if answer == "removed" and not any(
                            k.lower() == b"x-1102tools-no-edge-cache" for k, _ in headers
                        ):
                            # Never kept at the edge, so a restored tool answers at once.
                            headers.append((b"x-1102tools-no-edge-cache", b"1"))
                    if upstream_statuses and not any(
                        k.lower() == b"x-1102tools-upstream-status" for k, _ in headers
                    ):
                        headers.append((b"x-1102tools-upstream-status", str(upstream_statuses[-1]).encode("ascii")))
                    if copy_trace["ms"] and not any(
                        k.lower() == b"x-1102tools-copy-ms" for k, _ in headers
                    ):
                        headers.append((b"x-1102tools-copy-ms", str(int(copy_trace["ms"])).encode("ascii")))
                    if source_trace["ms"] and not any(
                        k.lower() == b"x-1102tools-source-ms" for k, _ in headers
                    ):
                        # How long USAspending itself took, and the wait for a pacer turn before it.
                        headers.append((b"x-1102tools-source-ms", str(int(source_trace["ms"])).encode("ascii")))
                        headers.append((b"x-1102tools-wait-ms", str(int(source_trace["wait_ms"])).encode("ascii")))
                    if copy_trace["failed"] and not any(
                        k.lower() == b"x-1102tools-no-edge-cache" for k, _ in headers
                    ):
                        # The copy failed and the live path stood in: not kept at the edge.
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
            server._provider_retry_after.reset(retry_token)
            server._answer_sources.reset(answer_token)
            server._source_trace.reset(source_token)
            server._copy_trace.reset(copy_token)
            server._upstream_status.reset(upstream_token)


def main():
    import logging
    import uvicorn
    logging.disable(logging.CRITICAL)  # SDK errors may include raw tool arguments.
    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), access_log=False, log_level="critical")


if __name__ == "__main__":
    main()
