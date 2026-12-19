import {MAX_BODY_BYTES, explainCapacity, listenAtEdge, originFirst, rateLimited, readBounded, tooLarge, withEdgeCache, withinExactLimit, withinLocalLimit} from "../../shared/edge.ts";
import {handleModern, isCacheableModernToolCall, wellFormed} from "./modern.ts";
import {publicDocs} from "./public-docs.ts";
import {Snapshot, type Database} from "./data.ts";
import {dumps, loads} from "./py.ts";
import {TOOLS, callTool, type Context} from "./tools.ts";
import {DeadlineExceeded, PACKAGE_VERSION, Upstream, type CacheLike} from "./upstream.ts";

// Stateless MCP over streamable HTTP with JSON responses: bundled GSA files
// from a copy (SQLite on the origin server, src/origin.ts; D1 in development
// and tests), live GSA Per Diem API calls with the operator's key. In
// production the Worker sends every call to the origin server and is a pure
// pass-through to the GSA API only when it is down. Answers match the
// gsa-perdiem-mcp Python server.

/** The gsa-perdiem-mcp package version this Worker answers as. */
export const SERVER_VERSION = PACKAGE_VERSION;
const PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
// The container's admission deadline; work still running then gets the busy answer.
export const REQUEST_DEADLINE_MS = 55_000;
// scripts/verify_hosted_release.py checks /health for the container's
// admission limits; a Worker has no queue, so the values are fixed.
const ADMISSION = {processing: 16, waiting: 200, total: 216, deadline_seconds: 55};

type ReplicatedDatabase = Database & {withSession?(constraint: "first-unconstrained"): Database};
const readSession = (db: ReplicatedDatabase): Database => db.withSession?.("first-unconstrained") ?? db;

export interface WorkerEnv {
  DB: ReplicatedDatabase;
  REQUEST_LIMITER: {limit(options: {key: string}): Promise<{success: boolean}>};
  AI_LIMITER?: {limit(options: {key: string}): Promise<{success: boolean}>};
  // Exact per-minute tool-call tallies (deploy/shared/rate-counter.ts).
  RATE_COUNTER?: {idFromName(name: string): unknown; get(id: unknown): {fetch(input: string, init?: RequestInit): Promise<Response>}};
  PERDIEM_API_KEY?: string;
  RELEASE_SHA?: string;
  // Production: the origin server answers first; when it is down this Worker
  // is a pure pass-through to the GSA Per Diem API (no D1).
  ORIGIN_URL?: string;
  ORIGIN_SECRET?: string;
  MONITOR_SECRET?: string;
}

/** Per-request dependencies; tests replace the clock, cache, and upstream fetch. */
export interface Runtime {
  now?: () => Date;
  cache?: CacheLike | null;
  edgeCache?: CacheLike | null;
  fetch?: typeof fetch;
  upstream?: Partial<ConstructorParameters<typeof Upstream>[0]>;
  deadlineMs?: number;
  waitUntil?: (promise: Promise<unknown>) => void;
}

type Message = {jsonrpc?: unknown; id?: unknown; method?: unknown; params?: any};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {status, headers: {"Content-Type": "application/json"}});
const rpcError = (id: unknown, code: number, message: string, data?: unknown) =>
  ({jsonrpc: "2.0", id: id ?? null, error: data === undefined ? {code, message} : {code, message, data}});

/** The pass-through's view of the data: nothing copied, so every year goes to the GSA API. */
export const NO_COPY = {
  async year() { return null; },
  async yearWithZip(): Promise<[null, never[]]> { return [null, []]; },
  async manifest() { return {fiscal_years: {}}; },
} as unknown as Snapshot;

function context(env: WorkerEnv, runtime: Runtime, passThrough = false): Context {
  const cache = runtime.cache !== undefined ? runtime.cache : (globalThis as any).caches?.default ?? null;
  return {
    snapshot: passThrough ? NO_COPY : new Snapshot(readSession(env.DB)),
    // Upstream writes/reads shared budget & cooldown against primary DB (not a read
    // replica); the pass-through has none and paces in memory.
    upstream: new Upstream({db: passThrough ? undefined : env.DB, key: env.PERDIEM_API_KEY, cache, fetch: runtime.fetch, waitUntil: runtime.waitUntil, ...runtime.upstream}),
    today: runtime.now ? runtime.now() : new Date(),
  };
}

function withDeadline<T>(work: Promise<T>, ms: number): Promise<T> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const deadline = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new DeadlineExceeded()), ms);
  });
  return Promise.race([work, deadline]).finally(() => clearTimeout(timer));
}

const INVALID_MESSAGE = "Validation error: expected one JSON-RPC 2.0 request or notification.";
const isEnvelope = (message: Message) => message.jsonrpc === "2.0" && typeof message.method === "string";

/** One JSON-RPC message; null for notifications. Throws DeadlineExceeded. */
export async function handleMessage(message: Message, env: WorkerEnv, runtime: Runtime = {}, passThrough = false): Promise<object | null> {
  const {id, method, params} = message;
  if (!isEnvelope(message)) return rpcError(null, -32602, INVALID_MESSAGE);
  // The SDK reads a message whose id is not a string or integer (absent,
  // null, 1.5) as a notification: no response body.
  if (typeof id !== "string" && !Number.isInteger(id)) return null;
  switch (method as string) {
    case "initialize": {
      const requested = params?.protocolVersion;
      return {
        jsonrpc: "2.0", id,
        result: {
          capabilities: {
            experimental: {},
            prompts: {listChanged: false},
            resources: {listChanged: false, subscribe: false},
            tools: {listChanged: false},
          },
          protocolVersion: PROTOCOL_VERSIONS.includes(requested) ? requested : PROTOCOL_VERSIONS[0],
          serverInfo: {name: "gsa-perdiem", version: SERVER_VERSION},
        },
      };
    }
    case "ping":
      return {jsonrpc: "2.0", id, result: {}};
    case "tools/list":
      return {jsonrpc: "2.0", id, result: {tools: TOOLS}};
    case "prompts/list":
      return {jsonrpc: "2.0", id, result: {prompts: []}};
    case "resources/list":
      return {jsonrpc: "2.0", id, result: {resources: []}};
    case "resources/templates/list":
      return {jsonrpc: "2.0", id, result: {resourceTemplates: []}};
    case "tools/call": {
      const name = params?.name;
      const args = params?.arguments ?? {};
      if (typeof name !== "string" || typeof args !== "object" || Array.isArray(args)) {
        return rpcError(id, -32602, "Invalid request parameters", "");
      }
      const result = await withDeadline(callTool(context(env, runtime, passThrough), name, args), runtime.deadlineMs ?? REQUEST_DEADLINE_MS);
      return {jsonrpc: "2.0", id, result};
    }
    default:
      return rpcError(id, -32601, "Method not found", method);
  }
}

function hasCompareLocationErrors(result: unknown): boolean {
  const sc = (result as {structuredContent?: {locations?: unknown}} | null)?.structuredContent;
  return Array.isArray(sc?.locations) && sc.locations.some(
    row => row !== null && typeof row === "object" && "error" in row,
  );
}

/** Tool arguments with Python's int/float distinction kept (1.0 is a float). */
function withExactArguments(body: string, message: Message): Message {
  if (message.method !== "tools/call" || typeof message.params?.arguments !== "object" || message.params.arguments === null) return message;
  const exact = loads(body, {bigints: true});
  return {...message, params: {...message.params, arguments: exact.params.arguments}};
}

export async function serve(request: Request, env: WorkerEnv, runtime: Runtime = {}, ctx?: ExecutionContext): Promise<Response> {
  const waitUntil = runtime.waitUntil ?? (ctx ? (p: Promise<unknown>) => ctx.waitUntil(p) : undefined);
  const rt = waitUntil && !runtime.waitUntil ? {...runtime, waitUntil} : runtime;
  const url = new URL(request.url);
  if (publicDocs[url.pathname] && (request.method === "GET" || request.method === "HEAD")) {
    return new Response(request.method === "HEAD" ? null : publicDocs[url.pathname], {headers: {"Content-Type": "text/plain; charset=utf-8", "X-Content-Type-Options": "nosniff"}});
  }
  if (url.pathname !== "/mcp" && url.pathname !== "/health") {
    return new Response("GSA Per Diem MCP by 1102tools. Connect at /mcp.", {status: url.pathname === "/" ? 200 : 404});
  }
  const origin = request.headers.get("Origin");
  if (origin && origin !== url.origin) return new Response("Origin not allowed", {status: 403});
  if (url.pathname === "/health") {
    if (request.method !== "GET") return new Response(null, {status: 405, headers: {Allow: "GET"}});
    if (!await withinLocalLimit(request, env, waitUntil)) return rateLimited(request, "GSA Per Diem", 120, waitUntil);
    // The key is needed only for lookups that go to the GSA API.
    const keyMissing = !env.PERDIEM_API_KEY?.trim();
    if (viaOrigin(env)) {
      // The origin server's own health, or the pass-through's when it is down:
      // the pass-through sends every lookup to the GSA API, so it needs the key.
      return await originFirst(env, "/health", {method: "GET", headers: forwardHeaders(request), body: null},
        async () => keyMissing
          ? json({status: "error", reason: "missing_api_key", mode: "pass_through"}, 503)
          : json({status: "ok", mode: "pass_through", tools: TOOLS.length, release_sha: env.RELEASE_SHA || "development", admission: ADMISSION}),
        {}, {fallback: "pass-through"});
    }
    try {
      const {results} = await readSession(env.DB)
        .prepare("SELECT release FROM release WHERE id = 1")
        .all<{release: string}>();
      if (!results.length || !results[0]?.release) {
        return json({status: "error", reason: "no_active_release"}, 503);
      }
    } catch {
      return json({status: "error", reason: "d1_unavailable"}, 503);
    }
    // As the container reported it: "development" when no release is recorded.
    // Without the key the copy still answers ZIP, state and M&IE lookups for
    // bundled years; city lookups it can't settle and other years fail, so say so.
    return json({status: "ok", tools: TOOLS.length, release_sha: env.RELEASE_SHA || "development", admission: ADMISSION,
      ...(keyMissing ? {gsa_api: "missing_api_key"} : {})});
  }
  if (request.method !== "POST") return new Response("Use POST for stateless MCP requests.", {status: 405, headers: {Allow: "POST"}});
  if (Number(request.headers.get("Content-Length") ?? "0") > MAX_BODY_BYTES) return tooLarge();
  const raw = await readBounded(request);
  if (raw === null) return tooLarge();
  // Long-lived 2026-07-28 listen streams, served at the edge.
  const listen = listenAtEdge(request.headers, raw);
  if (listen) return listen;
  if (!await withinLocalLimit(request, env, waitUntil, raw)) return rateLimited(request, "GSA Per Diem", 120, waitUntil, raw);
  const version = request.headers.get("MCP-Protocol-Version");
  const isModern = version !== null && !PROTOCOL_VERSIONS.includes(version);
  const answerD1 = async (passThrough = false): Promise<Response> => {
    if (!passThrough && !await withinExactLimit(request, raw, env, 120, waitUntil)) return rateLimited(request, "GSA Per Diem", 120, waitUntil, raw);
    const backend = passThrough ? "pass_through" : "d1";
    if (isModern) {
      let modernRes: Response;
      let noEdgeCache = false;
      try {
        modernRes = await handleModern(request, raw, async (name, args) => {
          const res = await withDeadline(callTool(context(env, rt, passThrough), name, args), rt.deadlineMs ?? REQUEST_DEADLINE_MS);
          if (hasCompareLocationErrors(res)) noEdgeCache = true;
          return {...res};
        });
      } catch (error) {
        if (!(error instanceof DeadlineExceeded)) throw error;
        return explainCapacity(new Response(null, {status: 504}), raw, "GSA Per Diem");
      }
      const tagged = new Response(modernRes.body, modernRes);
      tagged.headers.set("X-1102tools-Backend", backend);
      if (noEdgeCache) tagged.headers.set("X-1102tools-No-Edge-Cache", "1");
      return tagged;
    }
    let message: unknown;
    let body: string;
    try {
      // The SDK's JSON parser rejects invalid UTF-8 and lone surrogate escapes.
      body = new TextDecoder("utf-8", {fatal: true}).decode(raw);
      message = JSON.parse(body);
      if (!wellFormed(message)) throw new SyntaxError("lone surrogate");
    } catch {
      return json(rpcError(null, -32700, "Parse error."), 400);
    }
    // Batches, non-objects, and malformed envelopes: 400, as the SDK answers
    // (it adds pydantic's union-validation text to the message).
    if (Array.isArray(message) || typeof message !== "object" || message === null || !isEnvelope(message as Message)) {
      return json(rpcError(null, -32602, INVALID_MESSAGE), 400);
    }
    let response: object | null;
    try {
      response = await handleMessage(withExactArguments(body, message as Message), env, rt, passThrough);
    } catch (error) {
      if (!(error instanceof DeadlineExceeded)) throw error;
      // The busy answer: a readable tool error for a tools/call, else a JSON-RPC error (504).
      return explainCapacity(new Response(null, {status: 504}), raw, "GSA Per Diem");
    }
    // dumps keeps Python's float text and dict key order in structuredContent.
    if (!response) return new Response(null, {status: 202});
    const headers: Record<string, string> = {"Content-Type": "application/json", "X-1102tools-Backend": backend};
    if (hasCompareLocationErrors((response as {result?: unknown}).result)) {
      headers["X-1102tools-No-Edge-Cache"] = "1";
    }
    return new Response(dumps(response, null), {headers});
  };
  if (viaOrigin(env)) {
    // Origin server first; a pure pass-through to the GSA API when it is down.
    const throughOrigin = async (): Promise<Response> => {
      if (!await withinExactLimit(request, raw, env, 120, waitUntil)) return rateLimited(request, "GSA Per Diem", 120, waitUntil, raw);
      return originFirst(env, "/mcp", {method: "POST", headers: forwardHeaders(request), body: raw}, () => answerD1(true), {}, {fallback: "pass-through"});
    };
    if (isModern && !isCacheableModernToolCall(request, raw)) return throughOrigin();
    return withEdgeCache(raw, {
      service: "gsa-perdiem", ttl: 3600, release: `${env.RELEASE_SHA || SERVER_VERSION}:origin`,
      variant: cacheVariant(raw, isModern, rt), request, cache: rt.edgeCache ?? undefined, waitUntil,
    }, throughOrigin);
  }
  if (rt.cache && !rt.edgeCache) return answerD1();
  if (isModern && !isCacheableModernToolCall(request, raw)) return answerD1();
  let d1Release: string | null = null;
  try {
    const {results} = await readSession(env.DB)
      .prepare("SELECT release FROM release WHERE id = 1")
      .all<{release: string}>();
    if (typeof results[0]?.release === "string" && results[0].release) {
      d1Release = results[0].release;
    }
  } catch {
    // If D1 is unreachable, skip edge cache and let answerD1 handle retry/error reporting.
  }
  if (d1Release === null) return answerD1();
  return withEdgeCache(
    raw,
    {
      service: "gsa-perdiem",
      ttl: 3600,
      release: `${env.RELEASE_SHA || SERVER_VERSION}:${d1Release}`,
      variant: cacheVariant(raw, isModern, rt),
      request,
      cache: rt.edgeCache ?? undefined,
      waitUntil,
    },
    answerD1,
  );
}

/** Calls without a fiscal year resolve to today's: their cache entries are per day and year. */
function cacheVariant(raw: ArrayBuffer, isModern: boolean, rt: Runtime): string {
  const today = rt.now ? rt.now() : new Date();
  const utcDate = today.toISOString().slice(0, 10);
  const resolvedFy = today.getUTCMonth() + 1 >= 10 ? today.getUTCFullYear() + 1 : today.getUTCFullYear();
  let omitsFiscalYear = false;
  try {
    const parsed = JSON.parse(new TextDecoder().decode(raw));
    if (parsed && typeof parsed === "object" && parsed.method === "tools/call") {
      const args = parsed.params?.arguments;
      if (args === undefined || args === null || (typeof args === "object" && !Array.isArray(args) && (args.fiscal_year === undefined || args.fiscal_year === null))) {
        omitsFiscalYear = true;
      }
    }
  } catch {
    // Non-JSON bodies bypass edge cache inside withEdgeCache.
  }
  const baseVariant = isModern ? "modern" : "legacy";
  return omitsFiscalYear ? `${baseVariant}:${utcDate}:fy${resolvedFy}` : baseVariant;
}

const viaOrigin = (env: WorkerEnv) => Boolean(env.ORIGIN_URL && env.ORIGIN_SECRET);

function forwardHeaders(request: Request): Headers {
  const headers = new Headers(request.headers);
  headers.set("Host", "container.internal");
  for (const name of ["Origin", "Cookie", "Authorization", "Content-Length"]) headers.delete(name);
  return headers;
}
