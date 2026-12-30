import {EDGE_TTL_HEADER, MAX_BODY_BYTES, listenAtEdge, rateLimited, readBounded, tooLarge, withEdgeCache, withinExactLimit, withinLocalLimit, withinOriginLimit} from "../../shared/edge.ts";
import {attachmentHealth} from "./attachments.ts";
import {MODERN_VERSION, executeModern, validateModern} from "./modern.ts";
import {publicDocs} from "./public-docs.ts";
import {dumps, parseJson, type Py} from "./pyjson.ts";
import {SERVER_INFO, accepts, callTool, isObject, validId, type Env} from "./rpc.ts";
import {TOOLS, easternToday, secondsLeftToday} from "./tools.ts";

export {callTool, type Env};

// Stateless MCP over streamable HTTP with JSON responses, in both protocol
// eras: initialize-handshake versions here, 2026-07-28 in modern.ts. The origin
// server runs this over its database (src/origin.ts); the Worker in front
// (src/index.ts) runs it over D1 only while that server cannot answer.

const HANDSHAKE_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const CAPABILITIES = {
  experimental: {},
  prompts: {listChanged: false},
  resources: {listChanged: false, subscribe: false},
  tools: {listChanged: false},
};
// scripts/verify_hosted_release.py checks /health for admission limits; there is
// no queue here, so the values are fixed.
export const ADMISSION = {processing: 16, waiting: 200, total: 216, deadline_seconds: 55};

/** Tool calls a minute for one person or address. */
export const PER_MINUTE = 3000;
/** The same for one Claude or ChatGPT server address whose calls carry no user ID: many people share it. */
export const SHARED_ADDRESS_PER_MINUTE = 15000;
/** The same two while D1 answers because the origin server cannot: D1 bills by rows read, the origin server does not.
 * Counted apart from the ones above, and only for calls about to read D1 (index.ts sets FAILOVER_LIMITS). */
export const FAILOVER_PER_MINUTE = 600;
export const FAILOVER_SHARED_ADDRESS_PER_MINUTE = 3000;

/** An answer is dropped from every cache this long before midnight US Eastern (seconds): it can take up to
 * the call deadline to reach the cache that keeps it, whose clock is its own. */
const MIDNIGHT_MARGIN = 60;

/** Keeps an answer from outliving the US Eastern day that began before `midnight` (ms), whose statuses it gives. */
function capAt(midnight: number, response: Response): Response {
  const left = Math.max(0, Math.floor((midnight - Date.now()) / 1000) - MIDNIGHT_MARGIN);
  if (left < 3600) response.headers.set(EDGE_TTL_HEADER, String(left));
  return response;
}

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

/** The response to one request (classify() returned "request"). */
export async function handleMessage(message: Message, env: Env): Promise<Py> {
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
    // Advertised, and empty.
    case "prompts/list":
      return result({prompts: []});
    case "resources/list":
      return result({resources: []});
    case "resources/templates/list":
      return result({resourceTemplates: []});
    case "resources/read":
      return isObject(params) && typeof params.uri === "string" ? rpcError(id, -32602, `Unknown resource: ${params.uri}`, {uri: params.uri}) : invalid();
    case "prompts/get":
      return isObject(params) && typeof params.name === "string" ? rpcError(id, 0, `Unknown prompt: ${params.name}`) : invalid();
    case "tools/call": {
      const args = params?.arguments ?? {};
      if (!isObject(params) || typeof params.name !== "string" || !isObject(args)) return invalid();
      return result(await callTool(params.name, args, env));
    }
    default:
      return rpcError(id, -32601, "Method not found", method as string);
  }
}

export default {
  async fetch(request: Request, env: Env, ctx?: ExecutionContext): Promise<Response> {
    const waitUntil = ctx ? (p: Promise<unknown>) => ctx.waitUntil(p) : undefined;
    const url = new URL(request.url);
    if (publicDocs[url.pathname] && (request.method === "GET" || request.method === "HEAD")) {
      return new Response(request.method === "HEAD" ? null : publicDocs[url.pathname], {headers: {"Content-Type": "text/plain; charset=utf-8", "X-Content-Type-Options": "nosniff"}});
    }
    if (url.pathname !== "/mcp" && url.pathname !== "/health") {
      return new Response("Grants.gov MCP by 1102tools. Connect at /mcp.", {status: url.pathname === "/" ? 200 : 404});
    }
    const origin = request.headers.get("Origin");
    if (origin && origin !== url.origin) return new Response("Origin not allowed", {status: 403});
    if (url.pathname === "/health") {
      if (request.method !== "GET") return new Response(null, {status: 405, headers: {Allow: "GET"}});
      if (!await withinLocalLimit(request, env, waitUntil)) return rateLimited(request, "Grants.gov", PER_MINUTE, waitUntil);
      let fileDate: string | null;
      try {
        const {results} = await env.DB.prepare("SELECT key, value FROM meta WHERE key IN ('current', 'file_date')").all();
        const meta = Object.fromEntries(results.map(row => [row.key, row.value]));
        fileDate = meta.file_date ?? null;
        if (meta.current !== "1") {
          return json({status: "error", detail: "database not initialized", tools: TOOLS.length, release_sha: env.RELEASE_SHA || "development", admission: ADMISSION}, 503);
        }
      } catch {
        return json({status: "error", detail: "database unavailable", tools: TOOLS.length, release_sha: env.RELEASE_SHA || "development", admission: ADMISSION}, 503);
      }
      return json({status: "ok", tools: TOOLS.length, release_sha: env.RELEASE_SHA || "development", admission: ADMISSION, attachments: await attachmentHealth(env, fileDate)});
    }
    if (request.method !== "POST") return new Response("Use POST for stateless MCP requests.", {status: 405, headers: {Allow: "POST"}});
    if (Number(request.headers.get("Content-Length") ?? "0") > MAX_BODY_BYTES) return tooLarge();
    const body = await readBounded(request);
    if (body === null) return tooLarge();
    // Long-lived 2026-07-28 listen streams.
    const listen = listenAtEdge(request.headers, body);
    if (listen) return listen;
    if (!await withinLocalLimit(request, env, waitUntil, body)) return rateLimited(request, "Grants.gov", PER_MINUTE, waitUntil, body);
    if (!(request.headers.get("Content-Type") ?? "").toLowerCase().startsWith("application/json")) {
      return new Response("Invalid Content-Type header", {status: 400});
    }
    // Like the SDK: any protocol-version header that is not a handshake version is the 2026-07-28 path.
    const version = request.headers.get("MCP-Protocol-Version");
    const isModern = version !== null && !HANDSHAKE_VERSIONS.includes(version);

    // Validate protocol headers, JSON body, and envelope BEFORE edge cache lookup
    // so cache hits never bypass header/envelope checks or cross protocol eras.
    let execute: () => Promise<Response>;
    // An answer that says attachments could not be read is for this caller only.
    let keep = true;
    env = {...env, ATTACHMENTS_FAILED: () => { keep = false; }};
    if (isModern) {
      const checked = validateModern(request, body);
      if (!checked.ok) return checked.response;
      execute = () => executeModern(checked.request, env);
    } else {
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
      execute = async () => json(await handleMessage(message, env));
    }

    // Statuses change at midnight US Eastern. Its time is worked out here, before any
    // date is read, so a call that runs past midnight is not kept as the new day's.
    const started = new Date();
    const midnight = started.getTime() - started.getMilliseconds() + secondsLeftToday(started) * 1000;
    const answer = async (): Promise<Response> => {
      // Not side by side with the answer, as below: a call over this limit must read nothing.
      // withinOriginLimit is the shared second count, with keys of its own; here it is of calls the origin server did not take.
      if (env.FAILOVER_LIMITS
        && !await withinOriginLimit(request, body, env.FAILOVER_LIMITS, FAILOVER_PER_MINUTE, waitUntil, FAILOVER_SHARED_ADDRESS_PER_MINUTE)) {
        return rateLimited(request, "Grants.gov", FAILOVER_PER_MINUTE, waitUntil, body);
      }
      // Every tool is read-only; so the call count and the answer run side by side.
      const [allowed, response] = await Promise.all([
        withinExactLimit(request, body, env, PER_MINUTE, waitUntil, SHARED_ADDRESS_PER_MINUTE),
        execute(),
      ]);
      if (!allowed) {
        await response.body?.cancel();
        return rateLimited(request, "Grants.gov", PER_MINUTE, waitUntil, body);
      }
      if (!keep) response.headers.set("X-1102tools-No-Edge-Cache", "1");
      return capAt(midnight, response);
    };
    const response = await withEdgeCache(
      body,
      {
        service: "grants-gov",
        ttl: 600,
        // The day is part of the key, so an answer is only ever used again on the day it is for.
        release: `${env.RELEASE_SHA || SERVER_INFO.version}:${easternToday(started)}`,
        variant: isModern ? MODERN_VERSION : "handshake",
        waitUntil,
      },
      answer,
    );
    // A kept answer comes back without its limit, and the cache in front (shared/origin-front.ts) needs it.
    return response.headers.get("X-1102tools-Cache") === "hit" ? capAt(midnight, response) : response;
  },
} satisfies ExportedHandler<Env>;
