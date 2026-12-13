import { publicDocs } from "./public-docs";
import { Container, getContainer } from "@cloudflare/containers";
import { MAX_BODY_BYTES, TURNED_AWAY_HEADER, fetchWithRetry, listenAtEdge, logToolCall, originFirst, readBounded, tooLarge, withinExactLimit, withinLocalLimit, rateLimited, explainCapacity, explainUnavailable, withEdgeCache } from "../../shared/edge";
export { RateCounter } from "../../shared/rate-counter";

// Edge L1 TTLs (seconds). USAspending updates nightly; detail/reference lookups
// stay fresh for 12h, searches/aggregations for 2h, freshness metadata for 5m.
const USASPENDING_CACHE_TTL: Record<string, number> = {
  awards_last_updated: 300,
  get_award_detail: 43200,
  get_transactions: 43200,
  get_award_funding: 43200,
  get_award_funding_rollup: 43200,
  get_award_subaward_count: 43200,
  get_award_federal_account_count: 43200,
  get_award_transaction_count: 43200,
  get_idv_children: 43200,
  get_idv_amounts: 43200,
  get_idv_funding: 43200,
  get_idv_funding_rollup: 43200,
  get_idv_activity: 43200,
  lookup_piid: 43200,
  get_recipient_profile: 43200,
  get_recipient_children: 43200,
  get_naics_details: 43200,
  get_psc_filter_tree: 43200,
  get_state_profile: 43200,
  get_award_types_reference: 43200,
  get_def_codes_reference: 43200,
  get_glossary: 43200,
  list_toptier_agencies: 43200,
  list_states: 43200,
  get_submission_periods: 43200,
  get_federal_account_detail: 43200,
  get_federal_account_object_classes: 43200,
  get_federal_account_program_activities: 43200,
  get_federal_account_fy_snapshot: 43200,
};

export class USASpending extends Container {
  defaultPort = 8080;
  sleepAfter = "2m";
}

export default {
  async fetch(request: Request, env: Env, ctx?: ExecutionContext): Promise<Response> {
    const waitUntil = ctx ? (p: Promise<unknown>) => ctx.waitUntil(p) : undefined;
    const url = new URL(request.url);
    if (publicDocs[url.pathname] && request.method === "GET") return new Response(publicDocs[url.pathname], {headers: {"Content-Type": "text/plain; charset=utf-8", "X-Content-Type-Options": "nosniff"}});
    if (url.pathname !== "/mcp" && url.pathname !== "/health") {
      return new Response("USAspending MCP by 1102tools. Connect at /mcp.", {status: url.pathname === "/" ? 200 : 404});
    }
    const origin = request.headers.get("Origin");
    if (origin && origin !== url.origin) return new Response("Origin not allowed", {status: 403});
    if (!await withinLocalLimit(request, env, waitUntil)) {
      return rateLimited(request, "USAspending", 20, waitUntil);
    }
    if (url.pathname === "/mcp" && request.method !== "POST") {
      return new Response("Use POST for stateless MCP requests.", {status: 405, headers: {Allow: "POST"}});
    }
    if (url.pathname === "/health" && request.method !== "GET") return new Response(null, {status: 405});
    // Read the body at the edge, bounded, so slow or oversized uploads never
    // hold one of the single container's admission slots.
    let body: ArrayBuffer | null = null;
    if (request.method === "POST") {
      if (Number(request.headers.get("Content-Length") ?? "0") > MAX_BODY_BYTES) return tooLarge();
      body = await readBounded(request);
      if (body === null) return tooLarge();
    }
    const listen = listenAtEdge(request.headers, body);
    if (listen) return listen;
    try {
      const headers = new Headers(request.headers);
      headers.set("Host", "container.internal");
      headers.delete("Origin");
      headers.delete("Cookie");
      headers.delete("Authorization");
      headers.delete("Content-Length");
      const forwarded = () => new Request(`http://container.internal${url.pathname}`, {
        method: request.method, headers, body,
      });
      // A single named instance preserves process/file pacing across all users.
      const backend = getContainer(env.BACKEND, "public-usaspending");
      // Edge L1 cache -> RATE_COUNTER DO -> Origin L2 (deploy/origin) -> container fallback.
      const started = Date.now();
      const response = await withEdgeCache(
        body,
        {service: "usaspending", ttl: USASPENDING_CACHE_TTL, defaultTtl: 7200, release: (env as {RELEASE_SHA?: string}).RELEASE_SHA, waitUntil},
        async () => {
          if (!await withinExactLimit(request, body, env, 20, waitUntil)) {
            return rateLimited(request, "USAspending", 20, waitUntil, body);
          }
          return originFirst(env, url.pathname, {method: request.method, headers, body},
            () => fetchWithRetry(() => backend.fetch(forwarded())));
        },
      );
      if (response.headers.has(TURNED_AWAY_HEADER)) return response;
      const backendTag = response.headers.get("X-1102tools-Backend");
      const explained = explainCapacity(response, body, "USAspending");
      if (backendTag && explained !== response) explained.headers.set("X-1102tools-Backend", backendTag);
      return await logToolCall("usaspending", body, explained, started, request.headers.get("User-Agent"));
    } catch (error) {
      console.log(JSON.stringify({event: "backend_unavailable", reason: "container_request_failed"}));
      return explainUnavailable(body, "USAspending");
    }
  },
} satisfies ExportedHandler<Env>;
