import { publicDocs } from "./public-docs";
import { DEFAULT_CACHE_TTL, FEDERAL_REGISTER_CACHE_TTL, easternDateVariant } from "./cache-ttl";
import { Container, getContainer } from "@cloudflare/containers";
import { MAX_BODY_BYTES, markOwnCall, TURNED_AWAY_HEADER, fetchWithRetry, listenAtEdge, logToolCall, originFirst, readBounded, sanitizeForwardHeaders, tooLarge, withinExactLimit, withinLocalLimit, rateLimited, explainCapacity, explainUnavailable, withEdgeCache } from "../../shared/edge";
export { RateCounter } from "../../shared/rate-counter";
export { DEFAULT_CACHE_TTL, FEDERAL_REGISTER_CACHE_TTL, easternDateVariant };

export class FederalRegister extends Container {
  defaultPort = 8080;
  sleepAfter = "2m";
}

export default {
  async fetch(request: Request, env: Env, ctx?: ExecutionContext): Promise<Response> {
    request = markOwnCall(request, env);
    const waitUntil = ctx ? (p: Promise<unknown>) => ctx.waitUntil(p) : undefined;
    const url = new URL(request.url);
    if (publicDocs[url.pathname] && (request.method === "GET" || request.method === "HEAD")) {
      return new Response(request.method === "HEAD" ? null : publicDocs[url.pathname], {headers: {"Content-Type": "text/plain; charset=utf-8", "X-Content-Type-Options": "nosniff"}});
    }
    if (url.pathname !== "/mcp" && url.pathname !== "/health") {
      return new Response("Federal Register MCP by 1102tools. Connect at /mcp.", {status: url.pathname === "/" ? 200 : 404});
    }
    const origin = request.headers.get("Origin");
    if (origin && origin !== url.origin) return new Response("Origin not allowed", {status: 403});
    if (url.pathname === "/mcp" && request.method !== "POST") {
      return new Response("Use POST for stateless MCP requests.", {status: 405, headers: {Allow: "POST"}});
    }
    if (url.pathname === "/health" && request.method !== "GET") return new Response(null, {status: 405, headers: {Allow: "GET"}});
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
    if (!await withinLocalLimit(request, env, waitUntil, body)) {
      return rateLimited(request, "Federal Register", 20, waitUntil, body);
    }
    const started = Date.now();
    try {
      const headers = new Headers(request.headers);
      headers.set("Host", "container.internal");
      headers.delete("Origin");
      headers.delete("Cookie");
      headers.delete("Authorization");
      headers.delete("Content-Length");
      sanitizeForwardHeaders(headers, env as {MONITOR_SECRET?: string});
      const forwarded = () => new Request(`http://container.internal${url.pathname}`, {
        method: request.method, headers, body,
      });
      // A single named instance preserves process/file pacing across all users.
      const backend = getContainer(env.BACKEND, "public-federal-register");
      // Edge L1 cache -> RATE_COUNTER DO -> Origin L2 (deploy/origin) -> container fallback.
      const response = await withEdgeCache(
        body,
        {
          service: "federal-register",
          ttl: FEDERAL_REGISTER_CACHE_TTL,
          defaultTtl: DEFAULT_CACHE_TTL,
          release: (env as {RELEASE_SHA?: string}).RELEASE_SHA,
          variant: easternDateVariant(),
          request,
          waitUntil,
        },
        async () => {
          if (!await withinExactLimit(request, body, env, 20, waitUntil)) {
            return rateLimited(request, "Federal Register", 20, waitUntil, body);
          }
          return originFirst(env, url.pathname, {method: request.method, headers, body},
            () => fetchWithRetry(() => backend.fetch(forwarded())));
        },
      );
      if (response.headers.has(TURNED_AWAY_HEADER)) return response;
      const backendTag = response.headers.get("X-1102tools-Backend");
      const cacheTag = response.headers.get("X-1102tools-Cache");
      const explained = explainCapacity(response, body, "Federal Register");
      if (explained !== response) {
        if (backendTag) explained.headers.set("X-1102tools-Backend", backendTag);
        if (cacheTag) explained.headers.set("X-1102tools-Cache", cacheTag);
      }
      return await logToolCall("federal-register", body, explained, started, request.headers.get("User-Agent"));
    } catch (error) {
      console.log(JSON.stringify({event: "backend_unavailable", reason: "container_request_failed"}));
      return await logToolCall(
        "federal-register",
        body,
        explainUnavailable(body, "Federal Register"),
        started,
        request.headers.get("User-Agent"),
      );
    }
  },
} satisfies ExportedHandler<Env>;
