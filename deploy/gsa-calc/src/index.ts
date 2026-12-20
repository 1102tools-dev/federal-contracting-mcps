import { HourlyBudget, budgetMessage, readBoundedBody, BodyTimeoutError, toolBudgetCost, waitInLine, type BudgetResult } from "./hourly-budget";
import { publicDocs } from "./public-docs";
import { Container, getContainer } from "@cloudflare/containers";
import { MAX_BODY_BYTES, markOwnCall, TURNED_AWAY_HEADER, WALL_HEADER, fetchWithRetry, isContainerFailure, listenAtEdge, logToolCall, originFirst, readBounded, sanitizeForwardHeaders, tooLarge, withinExactLimit, withinLocalLimit, rateLimited, explainCapacity, explainUnavailable, withEdgeCache } from "../../shared/edge";
export { RateCounter } from "../../shared/rate-counter";

const BUDGET_KEY_HEADER = "X-1102tools-Budget-Key";
const PROVIDER_RETRY_AFTER_HEADER = "X-1102tools-Provider-Retry-After";
const BUDGET_RESERVE_PATH = "/__budget/reserve";
const BUDGET_COOLDOWN_PATH = "/__budget/cooldown";

function parseToolCall(body: ArrayBuffer | null): {id: unknown; name: unknown} | null {
  if (!body || !body.byteLength) return null;
  try {
    const parsed = JSON.parse(new TextDecoder().decode(body));
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed) && parsed.method === "tools/call") {
      return {id: parsed.id ?? null, name: parsed.params?.name};
    }
  } catch {
    // Non-JSON bodies are validated downstream.
  }
  return null;
}

export class GSACalc extends Container {
  defaultPort = 8080;
  sleepAfter = "2m";
  private readonly hourlyBudget = new HourlyBudget(this.ctx.storage);
  private readonly reservedRequests = new Map<string, number>();

  private rememberReservation(budgetKey: string, remaining: number): void {
    if (this.reservedRequests.size >= 500) {
      const oldestKey = this.reservedRequests.keys().next().value;
      if (oldestKey !== undefined) this.reservedRequests.delete(oldestKey);
    }
    this.reservedRequests.set(budgetKey, remaining);
  }

  override async fetch(request: Request): Promise<Response> {
    const pathname = new URL(request.url).pathname;
    // Internal budget/cooldown endpoints run in DO SQLite without waking the container.
    if (request.method === "POST" && pathname === BUDGET_RESERVE_PATH) {
      const payload = await request.json() as {toolName?: unknown; budgetKey?: string};
      const budgetKey = typeof payload?.budgetKey === "string" ? payload.budgetKey : undefined;
      if (budgetKey && this.reservedRequests.has(budgetKey)) {
        return Response.json({allowed: true, remaining: this.reservedRequests.get(budgetKey)!, retryAfter: 0, reason: "allowed"});
      }
      const slots = toolBudgetCost(payload?.toolName);
      const budget = this.hourlyBudget.reserve(Date.now(), slots);
      if (budget.allowed && budgetKey) this.rememberReservation(budgetKey, budget.remaining);
      return Response.json(budget);
    }
    if (request.method === "POST" && pathname === BUDGET_COOLDOWN_PATH) {
      const payload = await request.json() as {seconds?: unknown};
      const seconds = Number(payload?.seconds);
      if (Number.isFinite(seconds) && seconds >= 0) {
        this.hourlyBudget.observeCooldown(seconds);
      }
      return new Response(null, {status: 204});
    }
    if (request.method !== "POST" || pathname !== "/mcp") return super.fetch(request);
    let bytes;
    try { bytes = await readBoundedBody(request); }
    catch (error) {
      if (error instanceof BodyTimeoutError) return new Response("Request body timed out", {status: 408});
      throw error;
    }
    if (bytes === null) return new Response("Request body too large", {status: 413});
    let body;
    try { body = JSON.parse(new TextDecoder().decode(bytes)); }
    catch {
      return Response.json(
        {jsonrpc: "2.0", id: null, error: {code: -32700, message: "Parse error: Invalid JSON"}},
        {status: 400},
      );
    }
    const budgetKey = request.headers.get(BUDGET_KEY_HEADER);
    let remaining: number | undefined;
    if (body && body.method === "tools/call") {
      if (budgetKey && this.reservedRequests.has(budgetKey)) {
        remaining = this.reservedRequests.get(budgetKey);
      } else {
        const slots = toolBudgetCost(body.params?.name);
        const budget = this.hourlyBudget.reserve(Date.now(), slots);
        if (!budget.allowed) {
          return Response.json({jsonrpc: "2.0", id: body.id ?? null, result: {
            content: [{type: "text", text: budgetMessage(budget)}], isError: true,
          }}, {headers: {"Retry-After": String(budget.retryAfter), "X-1102tools-Hourly-Remaining": String(budget.remaining), "Cache-Control": "no-store", [WALL_HEADER]: budget.reason === "provider" ? "source" : "shared"}});
        }
        remaining = budget.remaining;
        if (budgetKey) this.rememberReservation(budgetKey, remaining);
        await waitInLine("gsa-calc", budget);
      }
    }
    const forwardHeaders = new Headers(request.headers);
    forwardHeaders.delete(BUDGET_KEY_HEADER);
    // Reserve durably before forwarding. Failed/invalid tool requests remain counted.
    const response = await super.fetch(new Request(request.url, {method: request.method, headers: forwardHeaders, body: bytes}));
    if (budgetKey && !isContainerFailure(response)) this.reservedRequests.delete(budgetKey);
    const retryAfter = response.headers.get(PROVIDER_RETRY_AFTER_HEADER);
    if (retryAfter !== null) {
      const seconds = Number(retryAfter);
      if (Number.isFinite(seconds) && seconds >= 0) this.hourlyBudget.observeCooldown(seconds);
    }
    if (remaining === undefined && retryAfter === null) return response;
    const headers = new Headers(response.headers);
    headers.delete(PROVIDER_RETRY_AFTER_HEADER);
    if (remaining !== undefined) headers.set("X-1102tools-Hourly-Remaining", String(remaining));
    return new Response(response.body, {status: response.status, statusText: response.statusText, headers});
  }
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
      return new Response("GSA CALC+ MCP by 1102tools. Connect at /mcp.", {status: url.pathname === "/" ? 200 : 404});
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
      if (Number(request.headers.get("Content-Length") ?? "0") > MAX_BODY_BYTES) return tooLarge();
      body = await readBounded(request);
      if (body === null) return tooLarge();
    }
    const listen = listenAtEdge(request.headers, body);
    if (listen) return listen;
    if (!await withinLocalLimit(request, env, waitUntil, body)) {
      return rateLimited(request, "GSA CALC+", 10, waitUntil, body);
    }
    const started = Date.now();
    try {
      const headers = new Headers(request.headers);
      headers.set("Host", "container.internal");
      headers.delete("Origin");
      headers.delete("Cookie");
      headers.delete("Authorization");
      headers.delete("Content-Length");
      headers.delete(BUDGET_KEY_HEADER);
      sanitizeForwardHeaders(headers, env as {MONITOR_SECRET?: string});
      const budgetKey = crypto.randomUUID();
      const forwarded = () => {
        const containerHeaders = new Headers(headers);
        containerHeaders.set(BUDGET_KEY_HEADER, budgetKey);
        return new Request(`http://container.internal${url.pathname}`, {
          method: request.method, headers: containerHeaders, body,
        });
      };
      // A single named instance preserves process/file pacing across all users.
      const backend = getContainer(env.BACKEND, "public-gsa-calc");
      // Edge L1 cache (12h, matching Origin L2) -> RATE_COUNTER DO -> HourlyBudget DO -> Origin -> container fallback.
      const response = await withEdgeCache(
        body,
        {service: "gsa-calc", ttl: 43200, release: (env as {RELEASE_SHA?: string}).RELEASE_SHA, waitUntil, request},
        async () => {
          if (!await withinExactLimit(request, body, env, 10, waitUntil)) {
            return rateLimited(request, "GSA CALC+", 10, waitUntil, body);
          }
          let budgetRemaining: number | undefined;
          const toolCall = url.pathname === "/mcp" ? parseToolCall(body) : null;
          if (toolCall) {
            const reserveRes = await backend.fetch(new Request(`http://container.internal${BUDGET_RESERVE_PATH}`, {
              method: "POST",
              headers: {"Content-Type": "application/json"},
              body: JSON.stringify({toolName: toolCall.name, budgetKey}),
            }));
            const budget = await reserveRes.json() as BudgetResult;
            if (!budget.allowed) {
              return Response.json(
                {jsonrpc: "2.0", id: toolCall.id, result: {
                  content: [{type: "text", text: budgetMessage(budget)}], isError: true,
                }},
                {headers: {
                  "Retry-After": String(budget.retryAfter),
                  "X-1102tools-Hourly-Remaining": String(budget.remaining),
                  "Cache-Control": "no-store",
                  [WALL_HEADER]: budget.reason === "provider" ? "source" : "shared",
                }},
              );
            }
            budgetRemaining = budget.remaining;
            // Room opens within MAX_QUEUE_WAIT_MS: wait in line for it instead of refusing.
            await waitInLine("gsa-calc", budget);
          }
          const backendResponse = await originFirst(env, url.pathname, {method: request.method, headers, body},
            () => fetchWithRetry(() => backend.fetch(forwarded())));
          const retryAfter = backendResponse.headers.get(PROVIDER_RETRY_AFTER_HEADER);
          if (retryAfter !== null) {
            const seconds = Number(retryAfter);
            if (Number.isFinite(seconds) && seconds >= 0) {
              await backend.fetch(new Request(`http://container.internal${BUDGET_COOLDOWN_PATH}`, {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({seconds}),
              }));
            }
          }
          if (retryAfter !== null || (budgetRemaining !== undefined && !backendResponse.headers.has("X-1102tools-Hourly-Remaining"))) {
            const outHeaders = new Headers(backendResponse.headers);
            outHeaders.delete(PROVIDER_RETRY_AFTER_HEADER);
            if (retryAfter !== null) outHeaders.set(WALL_HEADER, "source");
            if (budgetRemaining !== undefined && !outHeaders.has("X-1102tools-Hourly-Remaining")) {
              outHeaders.set("X-1102tools-Hourly-Remaining", String(budgetRemaining));
            }
            return new Response(backendResponse.body, {status: backendResponse.status, statusText: backendResponse.statusText, headers: outHeaders});
          }
          return backendResponse;
        },
      );
      if (response.headers.has(TURNED_AWAY_HEADER)) return response;
      const backendTag = response.headers.get("X-1102tools-Backend");
      const cacheTag = response.headers.get("X-1102tools-Cache");
      let explained = explainCapacity(response, body, "GSA CALC+");
      if (explained !== response) {
        if (backendTag) explained.headers.set("X-1102tools-Backend", backendTag);
        if (cacheTag) explained.headers.set("X-1102tools-Cache", cacheTag);
      }
      if (explained.headers.has(PROVIDER_RETRY_AFTER_HEADER)) {
        const cleanHeaders = new Headers(explained.headers);
        cleanHeaders.delete(PROVIDER_RETRY_AFTER_HEADER);
        explained = new Response(explained.body, {status: explained.status, statusText: explained.statusText, headers: cleanHeaders});
      }
      return await logToolCall("gsa-calc", body, explained, started, request.headers.get("User-Agent"));
    } catch (error) {
      console.log(JSON.stringify({event: "backend_unavailable", service: "gsa-calc", reason: "container_request_failed"}));
      return await logToolCall("gsa-calc", body, explainUnavailable(body, "GSA CALC+"), started, request.headers.get("User-Agent"));
    }
  },
} satisfies ExportedHandler<Env>;
