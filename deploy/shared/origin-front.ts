// The Worker side of a service whose origin server runs the Worker's own code
// over a local copy (deploy/shared/origin-node.ts). With ORIGIN_URL and
// ORIGIN_SECRET set, every MCP POST and /health goes to the origin server
// first (originFirst: on this release or the previous one, circuit breaker;
// the handshake is answered at the edge). When it is down, unhealthy or on any
// other release, the same Worker code answers with no copy:
// `passThrough(env)` gives it an environment with no D1, so a service with a
// pass-through (PASS_THROUGH) asks the government API directly, and one
// without answers every tool call "temporarily unavailable". Per-address
// limits, already counted here, are not counted again. Its answers are tagged
// X-1102tools-Backend: pass-through, and the edge keeps them only briefly
// (FALLBACK_EDGE_TTL), so they never stand in for the origin server's answers.
// /health then also says why (origin.reason, origin.release_sha), which
// scripts/check_hosted_health.py reads: a service with a pass-through reports
// status ok, mode pass_through; with backup: false (no pass-through) users get
// "temporarily unavailable", so /health answers 503 and the check fails at once.
import {
  MAX_BODY_BYTES, failoverFetch, failoverPace, failoverRefused, listenAtEdge, originFirst, rateLimited, readBounded, tooLarge,
  withEdgeCache, withinExactLimit, withinLocalLimit, type CounterNamespace, type OriginEnv,
} from "./edge.ts";

const HANDSHAKE_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];

type Fetch<E> = (request: Request, env: E, ctx?: ExecutionContext) => Promise<Response>;

export interface FrontOptions {
  service: string;      // edge-cache namespace and log name, e.g. "bls-oews"
  label: string;        // human name in limit messages, e.g. "BLS OEWS"
  perMinute: number;    // the per-address limit the privacy notice states
  platformPerMinute?: number; // for a Claude or ChatGPT server address without a user ID (edge.ts PLATFORM_PER_MINUTE)
  ttl?: Record<string, number>;
  defaultTtl: number;
  tools: number;        // reported by the pass-through's /health
  admission: Record<string, number>;
  backup?: boolean;     // false: no pass-through, so /health reports the outage (503)
  // A pass-through that reads the government site: its pace for all users
  // together (edge.ts failoverPace; FAILOVER_PER_MINUTE / FAILOVER_BURST vars
  // override). `passThrough` then gets the fetch to read the site with.
  failover?: {site: string; perMinute: number; burst: number};
}

/** The fetch a pass-through reads the government site with, when the service is paced (FrontOptions.failover). */
export type UpstreamFetch = (input: string, init?: RequestInit) => Promise<Response>;

export const viaOrigin = (env: OriginEnv) => Boolean(env.ORIGIN_URL && env.ORIGIN_SECRET);

/** A database binding that refuses every read: the pass-through never uses D1. */
export const NO_D1 = {
  withSession() { return NO_D1; },
  prepare(): never { throw new Error("pass-through: no D1"); },
  async batch(): Promise<never> { throw new Error("pass-through: no D1"); },
};

const ADMIT_ALL = {limit: async () => ({success: true})};

/** The pass-through's environment: no D1, limits already counted by the front. */
export function passThroughEnv<E extends object>(env: E, extra: Record<string, unknown> = {}): E {
  return {...env, DB: NO_D1, REQUEST_LIMITER: ADMIT_ALL, AI_LIMITER: undefined, RATE_COUNTER: undefined, PASS_THROUGH: true, ...extra} as E;
}

function forwardHeaders(request: Request): Headers {
  const headers = new Headers(request.headers);
  headers.set("Host", "container.internal");
  for (const name of ["Origin", "Cookie", "Authorization", "Content-Length"]) headers.delete(name);
  return headers;
}

/** Wraps a Worker's fetch: origin server first, the same fetch as a pass-through after. */
export function originFront<E extends OriginEnv & {RELEASE_SHA?: string}>(
  options: FrontOptions,
  inner: Fetch<E>,
  passThrough: (env: E, upstreamFetch?: UpstreamFetch) => E,
): Fetch<E> {
  return async (request, env, ctx) => {
    if (!viaOrigin(env)) return inner(request, env, ctx);
    const url = new URL(request.url);
    // Public pages, the landing text and 404s need no origin server.
    if (url.pathname !== "/mcp" && url.pathname !== "/health") return inner(request, passThrough(env), ctx);
    const origin = request.headers.get("Origin");
    if (origin && origin !== url.origin) return new Response("Origin not allowed", {status: 403});
    const waitUntil = ctx ? (p: Promise<unknown>) => ctx.waitUntil(p) : undefined;
    const limits = env as unknown as Parameters<typeof withinLocalLimit>[1];
    if (url.pathname === "/health") {
      if (request.method !== "GET") return new Response(null, {status: 405, headers: {Allow: "GET"}});
      if (!await withinLocalLimit(request, limits, waitUntil)) return rateLimited(request, options.label, options.perMinute, waitUntil);
      return originFirst(env, "/health", {method: "GET", headers: forwardHeaders(request), body: null}, async () =>
        options.backup === false
          ? new Response(JSON.stringify({status: "error", reason: "origin_down", tools: options.tools, release_sha: env.RELEASE_SHA || "development", admission: options.admission}),
            {status: 503, headers: {"Content-Type": "application/json"}})
          : new Response(JSON.stringify({status: "ok", mode: "pass_through", tools: options.tools, release_sha: env.RELEASE_SHA || "development", admission: options.admission}),
            {headers: {"Content-Type": "application/json"}}),
        {}, {fallback: "pass-through"});
    }
    if (request.method !== "POST") return new Response("Use POST for stateless MCP requests.", {status: 405, headers: {Allow: "POST"}});
    if (Number(request.headers.get("Content-Length") ?? "0") > MAX_BODY_BYTES) return tooLarge();
    const body = await readBounded(request);
    if (body === null) return tooLarge();
    const listen = listenAtEdge(request.headers, body);
    if (listen) return listen;
    if (!await withinLocalLimit(request, limits, waitUntil, body)) return rateLimited(request, options.label, options.perMinute, waitUntil, body);
    const version = request.headers.get("MCP-Protocol-Version");
    const modern = version !== null && !HANDSHAKE_VERSIONS.includes(version);
    return withEdgeCache(
      body,
      {service: options.service, ttl: options.ttl ?? {}, defaultTtl: options.defaultTtl, release: `${env.RELEASE_SHA || "development"}:origin`,
        variant: modern ? "modern" : "legacy", request, waitUntil},
      async () => {
        if (!await withinExactLimit(request, body, limits, options.perMinute, waitUntil, options.platformPerMinute)) {
          return rateLimited(request, options.label, options.perMinute, waitUntil, body);
        }
        return originFirst(env, "/mcp", {method: "POST", headers: forwardHeaders(request), body}, async () => {
          if (!options.failover) return inner(new Request(request, {body}), passThrough(env), ctx);
          // Only now, with the origin server not answering, does a call that
          // reads the government site take a turn of the shared pace.
          const pace = failoverPace(env, options.label, options.failover.site, options.failover);
          const gate = failoverFetch(env as {RATE_COUNTER?: CounterNamespace}, pace, waitUntil);
          const answer = await inner(new Request(request, {body}), passThrough(env, gate.fetch), ctx);
          const refusal = gate.refusal();
          if (!refusal) return answer;
          await answer.body?.cancel();
          return failoverRefused(body, pace, refusal, request.headers.get("User-Agent"));
        }, {}, {fallback: "pass-through", waitUntil});
      },
    );
  };
}
