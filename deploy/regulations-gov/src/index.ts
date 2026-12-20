import { publicDocs } from "./public-docs";
import { HourlyBudget, budgetMessage, toolBudgetCost, waitInLine, type BudgetResult } from "./hourly-budget";
import { Container, getContainer } from "@cloudflare/containers";
import { MAX_BODY_BYTES, markOwnCall, TURNED_AWAY_HEADER, WALL_HEADER, fetchWithRetry, listenAtEdge, logToolCall, originFirst, readBounded, sanitizeForwardHeaders, toolName, tooLarge, withinExactLimit, withinLocalLimit, rateLimited, explainCapacity, explainUnavailable, withEdgeCache } from "../../shared/edge";
export { RateCounter } from "../../shared/rate-counter";

const PROVIDER_RETRY_AFTER_HEADER = "X-1102tools-Provider-Retry-After";
const BUDGET_RESERVE_PATH = "/__budget/reserve";
const BUDGET_COOLDOWN_PATH = "/__budget/cooldown";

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
  private readonly hourlyBudget = new HourlyBudget(this.ctx.storage);

  override async fetch(request: Request): Promise<Response> {
    const pathname = new URL(request.url).pathname;
    if (request.method === "POST" && pathname === BUDGET_RESERVE_PATH) {
      const payload = await request.json().catch(() => ({})) as {slots?: unknown};
      const slots = typeof payload.slots === "number" && Number.isSafeInteger(payload.slots) && payload.slots >= 1 ? payload.slots : 1;
      return Response.json(this.hourlyBudget.reserve(Date.now(), slots));
    }
    if (request.method === "POST" && pathname === BUDGET_COOLDOWN_PATH) {
      const payload = await request.json().catch(() => ({})) as {seconds?: unknown};
      const seconds = typeof payload.seconds === "number" ? payload.seconds : Number(payload.seconds);
      if (Number.isFinite(seconds) && seconds > 0) {
        this.hourlyBudget.observeCooldown(seconds);
      }
      return new Response(null, {status: 204});
    }
    return super.fetch(request);
  }
}

function rpcIdOf(body: ArrayBuffer | null): unknown {
  if (!body?.byteLength) return null;
  try {
    const parsed = JSON.parse(new TextDecoder().decode(body)) as {id?: unknown};
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? (parsed.id ?? null) : null;
  } catch {
    return null;
  }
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
    request = markOwnCall(request, env);
    const waitUntil = ctx ? (p: Promise<unknown>) => ctx.waitUntil(p) : undefined;
    const url = new URL(request.url);
    if (publicDocs[url.pathname] && (request.method === "GET" || request.method === "HEAD")) {
      const headers: Record<string, string> = {"Content-Type": "text/plain; charset=utf-8", "X-Content-Type-Options": "nosniff"};
      if (url.pathname === "/.well-known/openai-apps-challenge") headers["Cache-Control"] = "no-store";
      return new Response(request.method === "HEAD" ? null : publicDocs[url.pathname], {headers});
    }
    if (url.pathname !== "/mcp" && url.pathname !== "/health") {
      return new Response("Regulations.gov MCP by 1102tools. Connect at /mcp.", {status: url.pathname === "/" ? 200 : 404});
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
      headers.delete("X-Regulations-Key");
      sanitizeForwardHeaders(headers, env as {MONITOR_SECRET?: string});
      const forwarded = () => new Request(`http://container.internal${url.pathname}`, {
        method: request.method, headers, body,
      });
      // A single named instance preserves process/file pacing and shared hourly budget across Origin and container.
      const backend = getContainer(env.BACKEND, "public-regulations-gov");
      // Edge L1 cache -> RATE_COUNTER DO -> shared HourlyBudget DO -> Origin L2 (deploy/origin) -> container fallback.
      const response = await withEdgeCache(
        body,
        {service: "regulations-gov", ttl: REGULATIONS_CACHE_TTL, defaultTtl: 900, release: (env as {RELEASE_SHA?: string}).RELEASE_SHA, request, waitUntil},
        async () => {
          if (!await withinExactLimit(request, body, env, 10, waitUntil)) {
            return rateLimited(request, "Regulations.gov", 10, waitUntil, body);
          }
          const calledTool = toolName(body);
          const slots = calledTool ? toolBudgetCost(calledTool) : 0;
          let remaining: number | undefined;
          if (slots > 0) {
            try {
              const budgetResp = await backend.fetch(new Request(`http://container.internal${BUDGET_RESERVE_PATH}`, {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({slots}),
              }));
              if (budgetResp.ok) {
                const budget = await budgetResp.json() as BudgetResult;
                remaining = budget.remaining;
                if (!budget.allowed) {
                  return Response.json(
                    {
                      jsonrpc: "2.0",
                      id: rpcIdOf(body),
                      result: {content: [{type: "text", text: budgetMessage(budget)}], isError: true},
                    },
                    {
                      headers: {
                        "Retry-After": String(budget.retryAfter),
                        "X-1102tools-Hourly-Remaining": String(budget.remaining),
                        "Cache-Control": "no-store",
                        [WALL_HEADER]: budget.reason === "provider" ? "source" : "shared",
                      },
                    },
                  );
                }
                // Room opens within MAX_QUEUE_WAIT_MS: wait in line for it instead of refusing.
                await waitInLine("regulations-gov", budget);
              }
            } catch {
              // Fail open on DO hiccup so a budget-counter error never blocks tool calls.
            }
          }
          const upstreamResponse = await originFirst(env, url.pathname, {method: request.method, headers, body},
            () => fetchWithRetry(() => backend.fetch(forwarded())), {"X-Regulations-Key": env.REGULATIONS_GOV_API_KEY ?? ""});
          const retryAfterRaw = upstreamResponse.headers.get(PROVIDER_RETRY_AFTER_HEADER);
          if (retryAfterRaw !== null) {
            const seconds = Number(retryAfterRaw);
            if (Number.isFinite(seconds) && seconds > 0) {
              const recordCooldown = backend.fetch(new Request(`http://container.internal${BUDGET_COOLDOWN_PATH}`, {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({seconds}),
              })).catch(() => {});
              if (waitUntil) waitUntil(recordCooldown);
              else await recordCooldown;
            }
          }
          if (remaining === undefined && retryAfterRaw === null) return upstreamResponse;
          const cleanHeaders = new Headers(upstreamResponse.headers);
          cleanHeaders.delete(PROVIDER_RETRY_AFTER_HEADER);
          if (retryAfterRaw !== null) cleanHeaders.set(WALL_HEADER, "source");
          if (remaining !== undefined) cleanHeaders.set("X-1102tools-Hourly-Remaining", String(remaining));
          return new Response(upstreamResponse.body, {
            status: upstreamResponse.status,
            statusText: upstreamResponse.statusText,
            headers: cleanHeaders,
          });
        },
      );
      if (response.headers.has(TURNED_AWAY_HEADER)) return response;
      const backendTag = response.headers.get("X-1102tools-Backend");
      const cacheTag = response.headers.get("X-1102tools-Cache");
      let explained = explainCapacity(response, body, "Regulations.gov");
      if (explained !== response) {
        if (backendTag) explained.headers.set("X-1102tools-Backend", backendTag);
        if (cacheTag) explained.headers.set("X-1102tools-Cache", cacheTag);
      }
      if (explained.headers.has(PROVIDER_RETRY_AFTER_HEADER)) {
        const cleanHeaders = new Headers(explained.headers);
        cleanHeaders.delete(PROVIDER_RETRY_AFTER_HEADER);
        explained = new Response(explained.body, {status: explained.status, statusText: explained.statusText, headers: cleanHeaders});
      }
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
