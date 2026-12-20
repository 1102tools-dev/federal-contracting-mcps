import { publicDocs } from "./public-docs";
import { DEFAULT_CACHE_TTL, USASPENDING_CACHE_TTL } from "./cache-ttl";
import {
  BUDGET_COOLDOWN_PATH,
  BUDGET_RESERVE_PATH,
  CooldownMemo,
  PROVIDER_RETRY_AFTER_HEADER,
  RollingBudget,
  budgetRejectedResponse,
  isCopyTool,
  toolBudgetCost,
  waitInLine,
  type BudgetReservation,
} from "./rolling-budget";
import { Container, getContainer } from "@cloudflare/containers";
import { MAX_BODY_BYTES, markOwnCall, TURNED_AWAY_HEADER, WALL_HEADER, logTurnedAway, fetchWithRetry, failoverPace, failoverRefused, failoverTurn, listenAtEdge, logToolCall, noteFailoverPushback, originFirst, readBounded, sanitizeForwardHeaders, tooLarge, toolName, upstreamStatus, withinExactLimit, withinLocalLimit, rateLimited, explainCapacity, explainUnavailable, withEdgeCache } from "../../shared/edge";
export { RateCounter } from "../../shared/rate-counter";
export { DEFAULT_CACHE_TTL, USASPENDING_CACHE_TTL };

// Per isolate: a government cooldown reported on an answer this isolate passed on (see CooldownMemo).
const seenCooldown = new CooldownMemo();

export class USASpending extends Container {
  defaultPort = 8080;
  sleepAfter = "2m";
  private readonly rollingBudget = new RollingBudget(this.ctx.storage);

  override async fetch(request: Request): Promise<Response> {
    const pathname = new URL(request.url).pathname;
    if (request.method === "POST" && pathname === BUDGET_RESERVE_PATH) {
      const parsed = await request.json().catch(() => ({})) as {count?: unknown; cooldown?: unknown};
      const count = typeof parsed.count === "number" && Number.isSafeInteger(parsed.count) && parsed.count >= 0
        ? parsed.count
        : 1;
      // A government cooldown the Worker noted from an Origin answer, recorded with this reservation.
      if (typeof parsed.cooldown === "number" && Number.isFinite(parsed.cooldown) && parsed.cooldown > 0) {
        this.rollingBudget.observeCooldown(parsed.cooldown);
      }
      return Response.json(this.rollingBudget.reserve(Date.now(), count));
    }
    if (request.method === "POST" && pathname === BUDGET_COOLDOWN_PATH) {
      const parsed = await request.json().catch(() => ({})) as {seconds?: unknown};
      if (typeof parsed.seconds === "number" && Number.isFinite(parsed.seconds) && parsed.seconds > 0) {
        this.rollingBudget.observeCooldown(parsed.seconds);
      }
      return new Response(null, {status: 204});
    }
    return super.fetch(request);
  }
}

// Per address (or per ChatGPT user) tool calls a minute. Calls past it wait in line
// (LINE_WAIT_MS) before any refusal; REQUEST_LIMITER (240) sits above it so a
// classroom on one school address waits instead of being turned away at once.
const PER_MINUTE = 120;
// With the origin server down, tool calls the container sends straight to
// USAspending, for all users together (shared/edge.ts failoverPace;
// FAILOVER_PER_MINUTE and FAILOVER_BURST vars override).
const FAILOVER = {perMinute: 30, burst: 5};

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
      return new Response("USAspending MCP by 1102tools. Connect at /mcp.", {status: url.pathname === "/" ? 200 : 404});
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
      return rateLimited(request, "USAspending", PER_MINUTE, waitUntil, body);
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
      const backend = getContainer(env.BACKEND, "public-usaspending");
      // Edge L1 cache -> RATE_COUNTER DO -> shared 5-min budget/cooldown DO -> Origin L2 -> container fallback.
      const response = await withEdgeCache(
        body,
        {service: "usaspending", ttl: USASPENDING_CACHE_TTL, defaultTtl: DEFAULT_CACHE_TTL, release: (env as {RELEASE_SHA?: string}).RELEASE_SHA, waitUntil, request},
        async () => {
          if (!await withinExactLimit(request, body, env, PER_MINUTE, waitUntil)) {
            return rateLimited(request, "USAspending", PER_MINUTE, waitUntil, body);
          }
          const calledTool = url.pathname === "/mcp" && request.method === "POST" ? toolName(body) : null;
          // The shared budget. count 0 checks only a government cooldown and counts nothing.
          const gate = async (count: number): Promise<Response | null> => {
            if (calledTool === null) return null;
            const reserveRes = await backend.fetch(`http://container.internal${BUDGET_RESERVE_PATH}`, {
              method: "POST",
              headers: {"Content-Type": "application/json"},
              body: JSON.stringify(seenCooldown.active() ? {count, cooldown: seenCooldown.remainingSeconds()} : {count}),
            });
            if (!reserveRes.ok) return null;
            const budget = await reserveRes.json() as BudgetReservation;
            // Room opens within MAX_QUEUE_WAIT_MS: wait in line for it instead of refusing.
            if (budget.allowed) {
              await waitInLine("usaspending", budget);
              return null;
            }
            if (budget.reason === "budget") {
              logTurnedAway("USAspending", "shared", body, request.headers.get("User-Agent"));
              console.log(JSON.stringify({
                event: "budget_limited",
                service: "usaspending",
                tool: calledTool,
                retryAfter: budget.retryAfter,
              }));
            }
            return budgetRejectedResponse(body, budget);
          };
          // The Origin paces its own USAspending requests (500 per 5 minutes) and
          // honors its own government cooldowns, counting only the calls its cache
          // and copy cannot answer and queueing a short burst instead of refusing it.
          // So the Origin path asks the shared budget DO nothing in the steady state;
          // only while this isolate has seen a cooldown reported does it check one
          // first (gate(0) counts nothing), so a refusal stays prompt after a 429.
          // Tools in COPY_TOOLS skip even that: the Origin may answer them from its
          // local contracts copy. The container path always reserves the counted
          // budget, which checks the cooldown too.
          if (seenCooldown.active() && !isCopyTool((env as {COPY_TOOLS?: string}).COPY_TOOLS, calledTool)) {
            const cooling = await gate(0);
            if (cooling) return cooling;
          }
          // The container asks USAspending directly, so a tool call takes a turn of
          // the shared failover pace first; calls the Origin answers never do.
          const pace = failoverPace(env, "USAspending", "USAspending", FAILOVER);
          const upstream = await originFirst(env, url.pathname, {method: request.method, headers, body},
            async () => {
              if (calledTool !== null) {
                const refusal = await failoverTurn(env, pace);
                if (refusal) return failoverRefused(body, pace, refusal, request.headers.get("User-Agent"));
              }
              return await gate(toolBudgetCost(calledTool)) ?? fetchWithRetry(() => backend.fetch(forwarded()));
            },
            {}, {waitUntil});
          // USAspending answered the container with a 429 or a 403 block: cool down
          // the pass-through instead of asking again (a refusal above carries a wall).
          if (calledTool !== null && upstream.headers.get("X-1102tools-Backend") !== "origin" && !upstream.headers.has(WALL_HEADER)) {
            noteFailoverPushback(env, pace, upstreamStatus(upstream.headers),
              upstream.headers.get(PROVIDER_RETRY_AFTER_HEADER), waitUntil);
          }
          const retryAfter = upstream.headers.get(PROVIDER_RETRY_AFTER_HEADER);
          if (retryAfter !== null) {
            const seconds = Number(retryAfter);
            if (Number.isFinite(seconds) && seconds > 0) {
              seenCooldown.note(seconds);
              // The Origin paces itself and honors its own cooldowns, so its report is only
              // noted here: it reaches the shared budget with this isolate's next reservation
              // (gate), and nothing calls the paid USASpending container object for it now.
              // A cooldown the container itself reported is recorded at once.
              if (upstream.headers.get("X-1102tools-Backend") !== "origin") {
                const recordCooldown = backend.fetch(`http://container.internal${BUDGET_COOLDOWN_PATH}`, {
                  method: "POST",
                  headers: {"Content-Type": "application/json"},
                  body: JSON.stringify({seconds}),
                }).catch(() => {});
                if (waitUntil) waitUntil(recordCooldown);
                else await recordCooldown;
              }
            }
            const cleanHeaders = new Headers(upstream.headers);
            cleanHeaders.delete(PROVIDER_RETRY_AFTER_HEADER);
            cleanHeaders.set(WALL_HEADER, "source");
            return new Response(upstream.body, {status: upstream.status, statusText: upstream.statusText, headers: cleanHeaders});
          }
          return upstream;
        },
      );
      if (response.headers.has(TURNED_AWAY_HEADER)) return response;
      const backendTag = response.headers.get("X-1102tools-Backend");
      const cacheTag = response.headers.get("X-1102tools-Cache");
      let explained = explainCapacity(response, body, "USAspending");
      if (explained !== response) {
        if (backendTag) explained.headers.set("X-1102tools-Backend", backendTag);
        if (cacheTag) explained.headers.set("X-1102tools-Cache", cacheTag);
      }
      if (explained.headers.has(PROVIDER_RETRY_AFTER_HEADER)) {
        const cleanHeaders = new Headers(explained.headers);
        cleanHeaders.delete(PROVIDER_RETRY_AFTER_HEADER);
        explained = new Response(explained.body, {status: explained.status, statusText: explained.statusText, headers: cleanHeaders});
      }
      return await logToolCall("usaspending", body, explained, started, request.headers.get("User-Agent"));
    } catch (error) {
      console.log(JSON.stringify({event: "backend_unavailable", reason: "container_request_failed"}));
      return await logToolCall(
        "usaspending",
        body,
        explainUnavailable(body, "USAspending"),
        started,
        request.headers.get("User-Agent"),
      );
    }
  },
} satisfies ExportedHandler<Env>;
