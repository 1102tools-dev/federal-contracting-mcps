import {MAX_BODY_BYTES, failoverPace, failoverRefused, failoverTurn, listenAtEdge, noteFailoverPushback, originFirst, originLimited, rateLimited, readBounded, tooLarge, upstreamStatus, withEdgeCache, withinExactLimit, withinLocalLimit, withinOriginLimit} from "../../shared/edge.ts";
import {Forward} from "./args.ts";
import {makeLiveBackend} from "./live.ts";
import {handleModern} from "./modern.ts";
import {publicDocs} from "./public-docs.ts";
import {dumps, parseJson, type Py} from "./pyjson.ts";
import {RateLimited, SERVER_INFO, accepts, callTool, isObject, validId, type Env, type Trace} from "./rpc.ts";
import {LIVE_TOOLS, TOOLS} from "./tools.ts";

// Edge L1 TTLs (seconds) for live eCFR API tools and historical/raw_xml fallbacks
// (current text is served from the copy without reaching ecfr.gov).
const ECFR_CACHE_TTL: Record<string, number> = {
  compare_versions: 21600,
  get_version_history: 21600,
  get_corrections: 21600,
  find_recent_changes: 3600,
  search_cfr: 3600,
  get_ancestry: 21600,
  list_agencies: 21600,
  get_latest_date: 900,
};
// With the origin server in front, every tool's answer passes the edge cache;
// current text changes at most daily, so an hour is the default.
const ORIGIN_CACHE_TTL: Record<string, number> = {...ECFR_CACHE_TTL, find_far_definition: 3600};

export {callTool, type Env};

// Stateless MCP over streamable HTTP with JSON responses, matching the Python
// server (ecfr-mcp) in both protocol eras: initialize-handshake versions here,
// 2026-07-28 in modern.ts. Eight of the thirteen tools are answered from a copy
// of the eCFR (SQLite on the origin server: src/origin.ts). A tool call
// the copy can't answer exactly (Forward) goes, as sent, to the backend.

/** Answers a forwarded tool call from eCFR's live API (src/live.ts). */
export type Backend = (request: Request, body: ArrayBuffer | null, env: Env) => Promise<Response>;

const HANDSHAKE_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const CAPABILITIES = {
  experimental: {},
  prompts: {listChanged: false},
  resources: {listChanged: false, subscribe: false},
  tools: {listChanged: false},
};
// scripts/verify_hosted_release.py checks /health for the container's
// admission limits; the Worker has no queue, so the values are fixed.
const ADMISSION = {processing: 16, waiting: 200, total: 216, deadline_seconds: 55};
// The per-address limits the privacy notice states: every call counts toward
// PER_MINUTE, and a call that can go to ecfr.gov also toward LIVE_PER_MINUTE, since
// the paced calls to eCFR are shared by everyone. PER_MINUTE was 120 until December
// 28, 2026: the origin server's copy took 3,000 of the heaviest calls a minute with
// a 95th percentile of 0.03 s. ecfr.gov did not get faster, so the live limits stay.
const PER_MINUTE = 600;
const LIVE_PER_MINUTE = 60;
// The same for one Claude or ChatGPT server address whose calls carry no user ID: many people share it.
// Raised from 1,500 on December 28, 2026: the server answered 24,000 mixed calls a minute without a load error,
// with SAM.gov traffic beside it.
const SHARED_ADDRESS_PER_MINUTE = 3000;
const SHARED_ADDRESS_LIVE_PER_MINUTE = 600;
const LIVE_CALLS = "lookups that go to eCFR live, such as searches, version history and past dates (current regulation text allows 600 a minute)";
// With the origin server down, tool calls sent straight to ecfr.gov, for all
// users together (deploy/shared/edge.ts failoverPace; FAILOVER_PER_MINUTE and
// FAILOVER_BURST vars override).
const FAILOVER = {perMinute: 60, burst: 10};

type Message = {jsonrpc?: unknown; id?: unknown; method?: unknown; params?: any; result?: unknown; error?: unknown};

const json = (body: Py, status = 200) =>
  new Response(dumps(body), {status, headers: {"Content-Type": "application/json"}});
const rpcError = (id: unknown, code: number, message: string, data?: Py) =>
  ({jsonrpc: "2.0", id: (id ?? null) as Py, error: {code, message, data}});

/** How the SDK classifies one message: a request it answers, a notification
 * or client response it accepts silently, or an invalid message (HTTP 400). */
export function classify(message: Message): "request" | "accepted" | "invalid" {
  if (message.jsonrpc !== "2.0") return "invalid";
  if (typeof message.method === "string") {
    if (message.params !== undefined && message.params !== null && !isObject(message.params)) return "invalid";
    // A message whose id is missing or unusable is read as a notification.
    return validId(message.id) ? "request" : "accepted";
  }
  if (validId(message.id) && (isObject(message.result) || isObject(message.error))) return "accepted";
  return "invalid";
}

/** The response to one request (classify() returned "request"). Throws Forward
 * for a tool call the Python server must answer. */
export async function handleMessage(message: Message, env: Env, trace: Trace = {}): Promise<Py> {
  const {id, method, params} = message;
  const result = (value: Py) => ({jsonrpc: "2.0", id: id as Py, result: value});
  const invalid = () => rpcError(id, -32602, "Invalid request parameters", "");
  switch (method) {
    case "initialize": {
      const client = params?.clientInfo;
      if (!isObject(params) || typeof params.protocolVersion !== "string" || !isObject(params.capabilities)
        || !isObject(client) || typeof client.name !== "string" || typeof client.version !== "string") return invalid();
      const requested = params.protocolVersion;
      return result({
        capabilities: CAPABILITIES,
        protocolVersion: HANDSHAKE_VERSIONS.includes(requested) ? requested : HANDSHAKE_VERSIONS[0],
        serverInfo: {...SERVER_INFO},
      });
    }
    case "ping":
      return result({});
    case "tools/list":
      return result({tools: TOOLS as Py});
    // Advertised (empty) like the Python server's capabilities.
    case "prompts/list":
      return result({prompts: []});
    case "resources/list":
      return result({resources: []});
    case "resources/templates/list":
      return result({resourceTemplates: []});
    case "resources/read":
      return isObject(params) && typeof params.uri === "string" ? rpcError(id, -32602, `Unknown resource: ${params.uri}`, {uri: params.uri}) : invalid();
    case "prompts/get":
      // The SDK lets this ValueError through as error code 0.
      return isObject(params) && typeof params.name === "string" ? rpcError(id, 0, `Unknown prompt: ${params.name}`) : invalid();
    case "tools/call": {
      const args = params?.arguments ?? {};
      if (!isObject(params) || typeof params.name !== "string" || !isObject(args)) return invalid();
      return result(await callTool(params.name, args, env, trace));
    }
    default:
      return rpcError(id, -32601, "Method not found", method as string);
  }
}

/** Answered here: tagged for the tool-call log (deploy/shared/edge.ts), with the answer cache's hit or miss.
 * "d1" is the log's name for "answered by this code" (copy or pass-through), kept so usage history stays comparable. */
function local(response: Response, trace: Trace): Response {
  response.headers.set("X-1102tools-Backend", "d1");
  if (trace.cache) response.headers.set("X-1102tools-Cache", trace.cache);
  return response;
}

/** The MCP endpoint, given where live eCFR API calls go (defaults to direct fetch() in src/live.ts). */
export function makeWorker(backend: Backend = makeLiveBackend()) {
  return {
    async fetch(request: Request, env: Env, ctx?: ExecutionContext): Promise<Response> {
      const waitUntil = ctx ? (p: Promise<unknown>) => ctx.waitUntil(p) : undefined;
      const url = new URL(request.url);
      if (publicDocs[url.pathname] && (request.method === "GET" || request.method === "HEAD")) {
        return new Response(request.method === "HEAD" ? null : publicDocs[url.pathname], {headers: {"Content-Type": "text/plain; charset=utf-8", "X-Content-Type-Options": "nosniff"}});
      }
      if (url.pathname !== "/mcp" && url.pathname !== "/health") {
        return new Response("eCFR MCP by 1102tools. Connect at /mcp.", {status: url.pathname === "/" ? 200 : 404});
      }
      const origin = request.headers.get("Origin");
      if (origin && origin !== url.origin) return new Response("Origin not allowed", {status: 403});
      if (url.pathname === "/health") {
        if (request.method !== "GET") return new Response(null, {status: 405, headers: {Allow: "GET"}});
        if (!await withinLocalLimit(request, env, waitUntil)) return rateLimited(request, "eCFR", PER_MINUTE, waitUntil);
        if (viaOrigin(env)) {
          // The origin server's own health, or the pass-through's when it is down.
          return await originFirst(env, "/health", {method: "GET", headers: forwardHeaders(request), body: null},
            async () => local(json({status: "ok", mode: "pass_through", tools: TOOLS.length, release_sha: env.RELEASE_SHA || "development", admission: ADMISSION}), {}),
            {}, {fallback: "pass-through"});
        }
        try {
          const {results} = await env.DB.prepare("SELECT value FROM meta WHERE key = 'version'").all<{value: string}>();
          if (!results[0]?.value) {
            return local(json({status: "error", detail: "database not initialized", tools: TOOLS.length, release_sha: env.RELEASE_SHA || "development", admission: ADMISSION}, 503), {});
          }
        } catch {
          return local(json({status: "error", detail: "database unavailable", tools: TOOLS.length, release_sha: env.RELEASE_SHA || "development", admission: ADMISSION}, 503), {});
        }
        // RELEASE_SHA is a Worker var set at deploy; "development" is the local default.
        return local(json({status: "ok", tools: TOOLS.length, release_sha: env.RELEASE_SHA || "development", admission: ADMISSION}), {});
      }
      if (request.method !== "POST") return new Response("Use POST for stateless MCP requests.", {status: 405, headers: {Allow: "POST"}});
      if (Number(request.headers.get("Content-Length") ?? "0") > MAX_BODY_BYTES) return tooLarge();
      const body = await readBounded(request);
      if (body === null) return tooLarge();
      // Long-lived 2026-07-28 listen streams, as the Worker served them before.
      const listen = listenAtEdge(request.headers, body);
      if (listen) return listen;
      if (!await withinLocalLimit(request, env, waitUntil, body)) return rateLimited(request, "eCFR", PER_MINUTE, waitUntil, body);
      if (viaOrigin(env)) return await throughOrigin(request, body, env, backend, waitUntil);
      let countedExact = false;
      const trace: Trace = {
        waitUntil,
        onCacheMiss: async () => {
          countedExact = true;
          if (!await withinExactLimit(request, body, env, PER_MINUTE, waitUntil, SHARED_ADDRESS_PER_MINUTE)) throw new RateLimited();
        },
      };
      try {
        return local(await answer(request, body, env, trace), trace);
      } catch (error) {
        if (error instanceof RateLimited) return rateLimited(request, "eCFR", PER_MINUTE, waitUntil, body);
        if (!(error instanceof Forward)) throw error;
        const version = request.headers.get("MCP-Protocol-Version");
        const modern = version !== null && !HANDSHAKE_VERSIONS.includes(version);
        // Edge L1 cache -> RATE_COUNTER DO -> direct live fetch() to ecfr.gov.
        return await withEdgeCache(
          body,
          {service: "ecfr", ttl: ECFR_CACHE_TTL, defaultTtl: 3600, release: env.RELEASE_SHA, variant: modern ? "modern" : "legacy", waitUntil, request},
          async () => {
            if (!countedExact && !await withinExactLimit(request, body, env, PER_MINUTE, waitUntil, SHARED_ADDRESS_PER_MINUTE)) {
              return rateLimited(request, "eCFR", PER_MINUTE, waitUntil, body);
            }
            if (!await withinOriginLimit(request, body, env, LIVE_PER_MINUTE, waitUntil, SHARED_ADDRESS_LIVE_PER_MINUTE)) {
              return originLimited(request, body, "eCFR", LIVE_PER_MINUTE, LIVE_CALLS);
            }
            return await backend(request, body, env);
          },
        );
      }
    },
  };
}

/** Production: the origin server (deploy/origin, the same code over a local
 * copy) answers every MCP POST. When it is down, unhealthy or on another
 * release, the Worker answers as a pure pass-through: the protocol here, and
 * every tool call straight to ecfr.gov (src/live.ts), never the copy. */
const viaOrigin = (env: Env) => Boolean(env.ORIGIN_URL && env.ORIGIN_SECRET);

function forwardHeaders(request: Request): Headers {
  const headers = new Headers(request.headers);
  headers.set("Host", "container.internal");
  for (const name of ["Origin", "Cookie", "Authorization", "Content-Length"]) headers.delete(name);
  return headers;
}

/** Whether the origin server may have to ask ecfr.gov for this call: a live tool, a date, raw XML, or a definition
 * (a term FAR 2.101 doesn't define is searched for live). Current text by number comes from its copy. */
export function canGoLive(body: ArrayBuffer): boolean {
  try {
    const message = JSON.parse(new TextDecoder().decode(body));
    if (!isObject(message) || message.method !== "tools/call" || !isObject(message.params) || typeof message.params.name !== "string") return false;
    const args = isObject(message.params.arguments) ? message.params.arguments : {};
    return LIVE_TOOLS.has(message.params.name) || message.params.name === "find_far_definition" || Boolean(args.date) || Boolean(args.raw_xml);
  } catch {
    return false;
  }
}

async function throughOrigin(request: Request, body: ArrayBuffer, env: Env, backend: Backend, waitUntil?: (p: Promise<unknown>) => void): Promise<Response> {
  const version = request.headers.get("MCP-Protocol-Version");
  const modern = version !== null && !HANDSHAKE_VERSIONS.includes(version);
  return await withEdgeCache(
    body,
    {service: "ecfr", ttl: ORIGIN_CACHE_TTL, defaultTtl: 3600, release: env.RELEASE_SHA, variant: modern ? "modern" : "legacy", waitUntil, request},
    async () => {
      if (!await withinExactLimit(request, body, env, PER_MINUTE, waitUntil, SHARED_ADDRESS_PER_MINUTE)) return rateLimited(request, "eCFR", PER_MINUTE, waitUntil, body);
      // Calls that read eCFR live count toward the live limit wherever they run.
      const live = canGoLive(body);
      if (live && !await withinOriginLimit(request, body, env, LIVE_PER_MINUTE, waitUntil, SHARED_ADDRESS_LIVE_PER_MINUTE)) {
        return originLimited(request, body, "eCFR", LIVE_PER_MINUTE, LIVE_CALLS);
      }
      return await originFirst(env, "/mcp", {method: "POST", headers: forwardHeaders(request), body}, async () => {
        const passEnv = {...env, PASS_THROUGH: true};
        try {
          return local(await answer(request, body, passEnv, {waitUntil}), {});
        } catch (error) {
          if (!(error instanceof Forward)) throw error;
          // The same per-address limits as with the origin server up, and the
          // shared failover pace now that this call goes to ecfr.gov.
          const pace = failoverPace(env, "eCFR", "eCFR", FAILOVER);
          const refusal = await failoverTurn(env, pace);
          if (refusal) return failoverRefused(body, pace, refusal, request.headers.get("User-Agent"));
          const answer = await backend(request, body, passEnv);
          noteFailoverPushback(env, pace, upstreamStatus(answer.headers), null, waitUntil);
          return answer;
        }
      }, {}, {fallback: "pass-through", waitUntil});
    },
  );
}

/** One MCP POST answered here; a tool call the copy can't answer throws Forward. */
async function answer(request: Request, body: ArrayBuffer, env: Env, trace: Trace): Promise<Response> {
  if (!(request.headers.get("Content-Type") ?? "").toLowerCase().startsWith("application/json")) {
    return new Response("Invalid Content-Type header", {status: 400});
  }
  // Like the SDK: any protocol-version header that is not a handshake version is the 2026-07-28 path.
  const version = request.headers.get("MCP-Protocol-Version");
  if (version !== null && !HANDSHAKE_VERSIONS.includes(version)) return await handleModern(request, body, env, trace);
  if (!accepts(request.headers.get("Accept")).json) {
    return json(rpcError(null, -32600, "Not Acceptable: Client must accept application/json"), 406);
  }
  if (!(request.headers.get("Content-Type") ?? "").split(";")[0].split(",").some(part => part.trim().toLowerCase() === "application/json")) {
    return json(rpcError(null, -32600, "Unsupported Media Type: Content-Type must be application/json"), 415);
  }
  let message: unknown;
  try {
    message = parseJson(new TextDecoder("utf-8", {fatal: true}).decode(body));
  } catch {
    return json(rpcError(null, -32700, "Parse error: the body is not valid JSON."), 400);
  }
  // Invalid messages get the SDK's status and code, without its pydantic dump.
  if (!isObject(message)) return json(rpcError(null, -32602, "Validation error: send one JSON-RPC message (an object) per request."), 400);
  const kind = classify(message);
  if (kind === "invalid") return json(rpcError(null, -32602, "Validation error: not a valid JSON-RPC request, notification, or response."), 400);
  if (kind === "accepted") return new Response(null, {status: 202});
  return json(await handleMessage(message, env, trace));
}
