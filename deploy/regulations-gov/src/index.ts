import { publicDocs } from "./public-docs";
import { Container, getContainer } from "@cloudflare/containers";
import { MAX_BODY_BYTES, TURNED_AWAY_HEADER, fetchWithRetry, listenAtEdge, logToolCall, originFirst, readBounded, tooLarge, withinExactLimit, withinLocalLimit, rateLimited, explainCapacity, explainUnavailable, withEdgeCache } from "../../shared/edge";
export { RateCounter } from "../../shared/rate-counter";

// Edge L1 TTLs (seconds), matching the Origin cache: 6h for detail lookups,
// 15m for searches/open comment periods, uncached for access status.
const REGULATIONS_CACHE_TTL: Record<string, number> = {
  get_access_status: 0,
  get_document_detail: 21600,
  get_comment_detail: 21600,
  get_docket_detail: 21600,
};

export class RegulationsGov extends Container {
  defaultPort = 8080;
  sleepAfter = "2m";
  // The operator's api.data.gov key stays in Cloudflare secrets; users never supply or see it.
  // (The secret is typed on Env in secrets.d.ts, not on the generated Cloudflare.Env.)
  envVars = {REGULATIONS_GOV_API_KEY: (this.env as Env).REGULATIONS_GOV_API_KEY ?? ""};
}

function sanitizeErrorDetail(error: unknown, env: Env): {error_name: string; error_message: string} {
  const name = error instanceof Error && error.name ? error.name : "Error";
  let message = error instanceof Error ? error.message : String(error ?? "unknown error");
  for (const secret of [env.REGULATIONS_GOV_API_KEY, env.ORIGIN_SECRET]) {
    if (secret) message = message.split(secret).join("[REDACTED]");
  }
  return {
    error_name: name.slice(0, 80),
    error_message: message.replace(/\s+/g, " ").trim().slice(0, 200),
  };
}

export default {
  async fetch(request: Request, env: Env, ctx?: ExecutionContext): Promise<Response> {
    const waitUntil = ctx ? (p: Promise<unknown>) => ctx.waitUntil(p) : undefined;
    const url = new URL(request.url);
    if (publicDocs[url.pathname] && request.method === "GET") return new Response(publicDocs[url.pathname], {headers: {"Content-Type": "text/plain; charset=utf-8", "X-Content-Type-Options": "nosniff"}});
    if (url.pathname !== "/mcp" && url.pathname !== "/health") {
      return new Response("Regulations.gov MCP by 1102tools. Connect at /mcp.", {status: url.pathname === "/" ? 200 : 404});
    }
    const origin = request.headers.get("Origin");
    if (origin && origin !== url.origin) return new Response("Origin not allowed", {status: 403});
    if (url.pathname === "/mcp" && request.method !== "POST") {
      return new Response("Use POST for stateless MCP requests.", {status: 405, headers: {Allow: "POST"}});
    }
    if (url.pathname === "/health" && request.method !== "GET") return new Response(null, {status: 405});
    // Read the body at the edge, bounded, so slow or oversized uploads never
    // hold one of the single container's admission slots.
    let body: ArrayBuffer | null = null;
    if (request.method === "POST") {
      const contentLength = Number(request.headers.get("Content-Length") ?? "0");
      if (Number.isFinite(contentLength) && contentLength > MAX_BODY_BYTES) return tooLarge();
      body = await readBounded(request);
      if (body === null) return tooLarge();
    }
    const listen = listenAtEdge(request.headers, body);
    if (listen) return listen;
    if (!await withinLocalLimit(request, env, waitUntil)) {
      return rateLimited(request, "Regulations.gov", 10, waitUntil, body);
    }
    const started = Date.now();
    try {
      const headers = new Headers(request.headers);
      headers.set("Host", "container.internal");
      headers.delete("Origin");
      headers.delete("Cookie");
      headers.delete("Authorization");
      headers.delete("Content-Length");
      headers.delete("X-1102tools-Monitor");
      headers.delete("X-Regulations-Key");
      headers.delete("X-Origin-Auth");
      const forwarded = () => new Request(`http://container.internal${url.pathname}`, {
        method: request.method, headers, body,
      });
      // A single named instance preserves process/file pacing across all users.
      const backend = getContainer(env.BACKEND, "public-regulations-gov");
      // Edge L1 cache -> RATE_COUNTER DO -> Origin L2 (deploy/origin) -> container fallback.
      const response = await withEdgeCache(
        body,
        {service: "regulations-gov", ttl: REGULATIONS_CACHE_TTL, defaultTtl: 900, release: (env as {RELEASE_SHA?: string}).RELEASE_SHA, request, waitUntil},
        async () => {
          if (!await withinExactLimit(request, body, env, 10, waitUntil)) {
            return rateLimited(request, "Regulations.gov", 10, waitUntil, body);
          }
          return originFirst(env, url.pathname, {method: request.method, headers, body},
            () => fetchWithRetry(() => backend.fetch(forwarded())), {"X-Regulations-Key": env.REGULATIONS_GOV_API_KEY ?? ""});
        },
      );
      if (response.headers.has(TURNED_AWAY_HEADER)) return response;
      const backendTag = response.headers.get("X-1102tools-Backend");
      const explained = explainCapacity(response, body, "Regulations.gov");
      if (backendTag && explained !== response) explained.headers.set("X-1102tools-Backend", backendTag);
      return await logToolCall("regulations-gov", body, explained, started, request.headers.get("User-Agent"));
    } catch (error) {
      console.log(JSON.stringify({
        event: "backend_unavailable",
        reason: "container_request_failed",
        ...sanitizeErrorDetail(error, env),
      }));
      return await logToolCall(
        "regulations-gov",
        body,
        explainUnavailable(body, "Regulations.gov"),
        started,
        request.headers.get("User-Agent"),
      );
    }
  },
} satisfies ExportedHandler<Env>;
