// Edge handling shared by the container-backed hosted Workers.

// Matches the container's max_request_body_size; MCP tool calls are small.
export const MAX_BODY_BYTES = 65536;

export function tooLarge(): Response {
  return new Response("Request body too large.", {status: 413});
}

export async function readBounded(request: Request): Promise<ArrayBuffer | null> {
  const reader = request.body?.getReader();
  if (!reader) return new ArrayBuffer(0);
  const chunks: Uint8Array[] = [];
  let size = 0;
  for (;;) {
    const {done, value} = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_BODY_BYTES) {
      // Do not await cancel(): on a tee'd request.clone(), cancel() waits for
      // the other branch to cancel too, which would deadlock.
      void reader.cancel().catch(() => {});
      return null;
    }
    chunks.push(value);
  }
  const out = new Uint8Array(new ArrayBuffer(size));
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return out.buffer;
}

const sleep = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms));

// --- subscriptions/listen (MCP 2026-07-28) ---------------------------------
//
// Claude opens a long-lived listen stream beside its tool calls. These servers
// never change their tool, prompt or resource lists while running, so the
// stream only ever carries its acknowledgement and keepalives. In the
// container each stream held one of the 16 admission slots and kept the
// container awake until the 55-second deadline cut it, after which the client
// re-listened and refetched. Serve it here instead, with the same frames the
// MCP SDK sends, and end it gracefully after LISTEN_MAX_MS.

const LISTEN_VERSION = "2026-07-28";
const PROTOCOL_META = "io.modelcontextprotocol/protocolVersion";
const CAPABILITIES_META = "io.modelcontextprotocol/clientCapabilities";
const SUBSCRIPTION_META = "io.modelcontextprotocol/subscriptionId";
const FLAGS = ["toolsListChanged", "promptsListChanged", "resourcesListChanged"] as const;
export const LISTEN_PING_MS = 10_000;
export const LISTEN_MAX_MS = 25_000;

const SSE_HEADERS = {
  "Content-Type": "text/event-stream",
  "Cache-Control": "no-cache, no-transform",
  "X-Accel-Buffering": "no",
};

type Json = Record<string, unknown>;
const isObject = (value: unknown): value is Json => typeof value === "object" && value !== null && !Array.isArray(value);

function accepts(accept: string, types: string[]): boolean {
  return accept.split(",").some(part => types.includes(part.split(";")[0].trim().toLowerCase()));
}

// The subset the SDK acknowledges: true flags and a non-empty URI list.
// Returns null for anything the SDK would validate differently, so the
// container answers it exactly as before.
function honoredFilter(requested: Json): Json | null {
  const honored: Json = {};
  for (const [key, value] of Object.entries(requested)) {
    if ((FLAGS as readonly string[]).includes(key)) {
      if (value !== null && typeof value !== "boolean") return null;
      if (value) honored[key] = true;
    } else if (key === "resourceSubscriptions") {
      if (value === null) continue;
      if (!Array.isArray(value) || !value.every(uri => typeof uri === "string")) return null;
      if (value.length) honored[key] = [...value];
    } else {
      return null;
    }
  }
  return honored;
}

function frame(message: Json): Uint8Array {
  return new TextEncoder().encode(`event: message\r\ndata: ${JSON.stringify(message)}\r\n\r\n`);
}

const PING = new TextEncoder().encode(": ping\r\n\r\n");

/** An edge-served listen stream, or null to forward the request unchanged. */
export function listenAtEdge(
  headers: Headers,
  body: ArrayBuffer | null,
  timing: {pingMs: number; maxMs: number} = {pingMs: LISTEN_PING_MS, maxMs: LISTEN_MAX_MS},
): Response | null {
  if (body === null) return null;
  if (headers.get("mcp-protocol-version") !== LISTEN_VERSION) return null;
  if (headers.get("mcp-method") !== "subscriptions/listen") return null;
  const accept = headers.get("accept") ?? "";
  if (!accepts(accept, ["application/json", "application/*", "*/*"])) return null;
  if (!accepts(accept, ["text/event-stream", "text/*", "*/*"])) return null;

  let message: unknown;
  try {
    message = JSON.parse(new TextDecoder().decode(body));
  } catch {
    return null;
  }
  if (!isObject(message) || message.jsonrpc !== "2.0" || message.method !== "subscriptions/listen") return null;
  const id = message.id;
  if (typeof id !== "string" && !Number.isSafeInteger(id)) return null;
  const params = message.params;
  if (!isObject(params) || !isObject(params.notifications) || !isObject(params._meta)) return null;
  if (params._meta[PROTOCOL_META] !== LISTEN_VERSION || !isObject(params._meta[CAPABILITIES_META])) return null;
  const honored = honoredFilter(params.notifications);
  if (honored === null) return null;

  const meta = {[SUBSCRIPTION_META]: id};
  const {readable, writable} = new TransformStream<Uint8Array, Uint8Array>();
  const writer = writable.getWriter();
  let closed = false;
  let wake: (() => void) | undefined;
  const onClose = () => { closed = true; wake?.(); };
  writer.closed.then(onClose, onClose);
  const wait = (ms: number) => new Promise<void>(resolve => {
    if (closed) return resolve();
    const timer = setTimeout(() => { wake = undefined; resolve(); }, ms);
    wake = () => { clearTimeout(timer); wake = undefined; resolve(); };
  });
  (async () => {
    try {
      await writer.write(frame({jsonrpc: "2.0", method: "notifications/subscriptions/acknowledged",
        params: {_meta: meta, notifications: honored}}));
      for (let waited = timing.pingMs; waited <= timing.maxMs; waited += timing.pingMs) {
        await wait(timing.pingMs);
        if (closed) return;
        await writer.write(PING);
      }
      if (closed) return;
      await writer.write(frame({jsonrpc: "2.0", id, result: {_meta: meta, resultType: "complete"}}));
      await writer.close();
    } catch {
      // The client closed the stream.
    }
  })();
  return new Response(readable, {headers: SSE_HEADERS});
}

// --- container start races --------------------------------------------------
//
// When the container is starting, stopping or restarting, the Containers
// library answers with a plain-text 500/503 ("Failed to start container",
// "Container suddenly disconnected, try again", "There is no Container
// instance available"). The MCP server itself always answers JSON. Every tool
// is read-only, so one retry after a short pause is safe.

export const RETRY_PAUSE_MS = 2000;

export function isContainerFailure(response: Response): boolean {
  if (response.status !== 500 && response.status !== 503) return false;
  return !(response.headers.get("Content-Type") ?? "").toLowerCase().includes("json");
}

export async function fetchWithRetry(send: () => Promise<Response>, pauseMs = RETRY_PAUSE_MS): Promise<Response> {
  let response: Response;
  try {
    response = await send();
  } catch {
    await sleep(pauseMs);
    return await send();
  }
  if (!isContainerFailure(response)) return response;
  await response.body?.cancel();
  await sleep(pauseMs);
  return await send();
}

// --- Origin, container fallback ----------------------------------------
//
// USAspending, eCFR, Federal Register, GSA CALC+ and Regulations.gov also run
// on James's Origin behind a Cloudflare Tunnel (deploy/origin). The Worker sends
// requests optimistically to the Origin first (no blocking /health pre-probe)
// and falls back to the container if the Origin fails. On any origin failure
// (gateway/tunnel error, timeout, network error, or release SHA mismatch on
// /health), a per-isolate circuit breaker opens for ORIGIN_BREAKER_MS so
// subsequent requests skip straight to the container without waiting. Every
// tool is read-only, so retrying on the container is safe.
//
// Release matching. The Origin follows the Worker: deploy/origin/update.sh
// builds a new release as soon as its tag appears but switches to it only once
// this Worker's /health reports it (worker_release_sha). So the Worker uses the
// Origin when it runs this release (RELEASE_SHA) or the one before it
// (PREVIOUS_RELEASE_SHA: the RELEASE_SHA of the Worker this deploy replaced,
// written by scripts/configure_hosted_image.py): during a release the Origin
// keeps serving instead of the fallback. Answers from the
// previous release are tagged X-1102tools-Origin-Release: previous and kept at
// the edge at most FALLBACK_EDGE_TTL seconds. Two releases' tool lists differ
// by at most that release's changes; a client that listed tools on one and
// calls a tool only the other has gets that server's ordinary "unknown tool"
// answer, for the minutes until the Origin rebuilds. Any other release is never
// used. WORKER_SHA is the commit the Worker itself was built from; /health
// reports it, but nothing matches on it.

export interface OriginEnv {
  ORIGIN_URL?: string;
  ORIGIN_SECRET?: string;
  RELEASE_SHA?: string;
  PREVIOUS_RELEASE_SHA?: string;
  WORKER_SHA?: string;
  MONITOR_SECRET?: string;
}

/** How an Origin's release relates to this Worker's: "current", "previous"
 * (PREVIOUS_RELEASE_SHA: the Origin has not rebuilt for this release yet), or
 * null for any other release, which is never used. */
export function originReleaseFit(env: OriginEnv, sha: string | null | undefined): "current" | "previous" | null {
  if (!env.RELEASE_SHA || sha === env.RELEASE_SHA) return "current";
  if (sha && env.PREVIOUS_RELEASE_SHA && sha === env.PREVIOUS_RELEASE_SHA) return "previous";
  return null;
}

export const ORIGIN_BREAKER_MS = 30_000;
// Just past the server's 55-second admission deadline.
export const ORIGIN_DEADLINE_MS = 58_000;
// How long a call that is not a tool call (initialize, tools/list, /health)
// may wait for the Origin's response headers before the fallback answers.
// Tool calls keep ORIGIN_DEADLINE_MS: the servers answer JSON, so their
// headers arrive only with the finished answer.
export const ORIGIN_HEADER_DEADLINE_MS = 15_000;
// How long an Origin release seen on another release is trusted before
// /health is asked again; until then calls go straight to the fallback.
export const RELEASE_RECHECK_MS = 15_000;
const RELEASE_PROBE_MS = 5_000;

// --- Request IDs ---------------------------------------------------------------
//
// Every request the Worker forwards carries a random ID, minted here (a client
// cannot choose it). The Origin's gateway and servers log it, the tool_call
// line logs it, and the answer returns it, so one call can be followed across
// the edge, the gateway and the server. It identifies a request, never a person.
export const REQUEST_ID_HEADER = "X-1102tools-Request-Id";

export function mintRequestId(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(12));
  return [...bytes].map(b => b.toString(16).padStart(2, "0")).join("");
}

// The Origin never sees who is calling.
const CLIENT_HEADERS = [
  "cf-connecting-ip", "cf-connecting-ipv6", "cf-pseudo-ipv4", "true-client-ip", "x-forwarded-for",
  "x-real-ip", "forwarded", "cf-ipcountry", "cf-ipcity", "cf-ipcontinent", "cf-iplatitude",
  "cf-iplongitude", "cf-postal-code", "cf-region", "cf-region-code", "cf-metro-code", "cf-timezone",
  "cf-ray", "cf-visitor", "cf-worker", "cdn-loop", "user-agent", "referer", "host",
  "x-1102tools-monitor", "x-1102tools-monitor-secret", "x-origin-auth", "x-1102tools-request-id", "x-1102tools-own",
];

function timingSafeEqual(a: string, b: string): boolean {
  const ab = new TextEncoder().encode(a);
  const bb = new TextEncoder().encode(b);
  if (ab.byteLength !== bb.byteLength) return false;
  let diff = 0;
  for (let i = 0; i < ab.byteLength; i++) diff |= ab[i] ^ bb[i];
  return diff === 0;
}

/** Our own calls (tests, audits, the owner's Claude Code) carry X-1102tools-Own: <OWN_CALLS_SECRET>.
 * markOwnCall relabels such a request's User-Agent as "1102tools-own/1", so clientApp counts it as
 * "1102tools" and it stays out of usage counts whatever app made it. The header is always removed,
 * so it never travels further; a wrong or missing secret changes nothing else. */
export const OWN_CALL_HEADER = "X-1102tools-Own";
export function markOwnCall(request: Request, env?: unknown): Request {
  const presented = request.headers.get(OWN_CALL_HEADER);
  if (presented === null) return request;
  const secret = (env as {OWN_CALLS_SECRET?: string} | undefined)?.OWN_CALLS_SECRET;
  const headers = new Headers(request.headers);
  headers.delete(OWN_CALL_HEADER);
  if (secret && timingSafeEqual(presented, secret)) headers.set("User-Agent", "1102tools-own/1");
  return new Request(request, {headers});
}

/** True only when the request carries X-1102tools-Monitor: 1 and a valid X-1102tools-Monitor-Secret matching env.MONITOR_SECRET. */
export function isAuthenticatedMonitor(
  headers: Headers,
  env?: {MONITOR_SECRET?: string},
): boolean {
  const secret = env?.MONITOR_SECRET;
  if (!secret) return false;
  if (headers.get("X-1102tools-Monitor") !== "1") return false;
  const presented = headers.get("X-1102tools-Monitor-Secret");
  return presented !== null && timingSafeEqual(presented, secret);
}

/** Strips untrusted X-1102tools-Monitor, X-1102tools-Monitor-Secret, and X-Origin-Auth headers in-place,
 * re-injecting X-1102tools-Monitor: 1 only when authenticated via env.MONITOR_SECRET. */
export function sanitizeForwardHeaders(
  headers: Headers,
  env?: {MONITOR_SECRET?: string},
): Headers {
  const trustedMonitor = isAuthenticatedMonitor(headers, env);
  headers.delete("X-1102tools-Monitor");
  headers.delete("X-1102tools-Monitor-Secret");
  headers.delete("X-Origin-Auth");
  if (trustedMonitor) headers.set("X-1102tools-Monitor", "1");
  return headers;
}

const originBrokenUntil = new Map<string, number>();
// The release each Origin last reported (X-1102tools-Release or /health), per isolate.
const originReleaseSeen = new Map<string, {sha: string | null; at: number}>();
// When this isolate first fell back because the Origin ran another release
// (that release), per Origin; cleared once the Origin answers on an accepted one.
const releaseMismatchSince = new Map<string, {sha: string | null; since: number}>();

export function resetOriginProbes(): void {
  originBrokenUntil.clear();
  originReleaseSeen.clear();
  releaseMismatchSince.clear();
  isolateHandshakes.clear();
  dataVersionSeen.clear();
}

// --- MCP handshake at the edge ------------------------------------------------
//
// Most calls an AI app makes are the handshake, not tool calls: initialize,
// notifications/initialized and tools/list, again for every new conversation.
// Every hosted server is stateless (no Mcp-Session-Id is issued), so:
//  - A JSON-RPC notification on the initialize-handshake protocol versions is
//    answered 202 with no body here, as both the Python SDK and the Worker
//    servers answer it. The 2026-07-28 surface rejects notifications, so those,
//    and anything malformed, still go to the server for its own error.
//  - ping on those versions is answered here: its answer is always {}.
//  - initialize, tools/list, prompts/list and resources/list answers from the
//    Origin on this Worker's own release are kept in the colo's edge cache
//    (caches.default; per isolate where there is none) for HANDSHAKE_TTL_MS and
//    replayed with the caller's id. The key holds only what the answer depends
//    on: the Origin (one per service), the release, the method, the protocol
//    version (header, initialize's protocolVersion, the 2026-07-28 _meta
//    version and client capabilities), the cursor, whether the caller accepts
//    an event stream, and the hosted edition. clientInfo and the id are left
//    out, so every app and conversation shares one entry. Only successful JSON
//    results are kept, never errors, never an answer from the previous release
//    or a fallback, and an entry is only ever served to the release that
//    stored it. Each kept or replayed handshake logs one line:
//    {event: "handshake", handshake: "hit" | "miss" | "edge", method}.
export const HANDSHAKE_TTL_MS = 10 * 60_000;
const HANDSHAKE_MAX_ENTRIES = 64;
const HANDSHAKE_MAX_BYTES = 512 * 1024;
const HANDSHAKE_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const HANDSHAKE_METHODS = new Set(["initialize", "tools/list", "prompts/list", "resources/list"]);
// The edition a hosted Origin serves (server.set_hosted_edition: the hosted tool list).
const HOSTED_EDITION = "hosted";
const STORED_AT_HEADER = "X-1102tools-Stored-At";

/** The isolate's stand-in for caches.default (tests, local dev): least recently stored out first. */
class IsolateCache implements EdgeAnswerCache {
  private entries = new Map<string, {text: string; headers: [string, string][]}>();
  async match(key: Request): Promise<Response | undefined> {
    const entry = this.entries.get(key.url);
    return entry ? new Response(entry.text, {headers: entry.headers}) : undefined;
  }
  async put(key: Request, response: Response): Promise<void> {
    const text = await response.text();
    this.entries.delete(key.url);
    this.entries.set(key.url, {text, headers: [...response.headers]});
    while (this.entries.size > HANDSHAKE_MAX_ENTRIES) this.entries.delete(this.entries.keys().next().value!);
  }
  clear(): void {
    this.entries.clear();
  }
}
const isolateHandshakes = new IsolateCache();

function mediaTypes(value: string | null): string[] {
  return (value ?? "").split(",").map(part => part.split(";")[0].trim().toLowerCase()).filter(Boolean);
}

type Handshake = {kind: "notification"} | {kind: "ping"; id: string | number}
  | {kind: "cacheable"; key: string; id: string | number; method: string};

const validId = (id: unknown): id is string | number =>
  typeof id === "string" || (typeof id === "number" && Number.isSafeInteger(id));

/** What the answer to a cacheable handshake call depends on, or null when it
 * should go to the server (anything the server might answer differently). */
function handshakeKeyParts(method: string, params: Json, headers: Headers, version: string | null): unknown[] | null {
  const modern = version !== null && !HANDSHAKE_VERSIONS.includes(version);
  const mcpMethod = headers.get("Mcp-Method");
  if (mcpMethod !== null && mcpMethod !== method) return null;
  if (headers.get("Mcp-Name") !== null || headers.get("Mcp-Session-Id") !== null) return null;
  let requested: unknown = null;
  let metaVersion: unknown = null;
  let capabilities: unknown = null;
  if (method === "initialize") {
    // The SDK's own checks; anything less gets the server's validation error.
    if (modern || typeof params.protocolVersion !== "string" || !isObject(params.capabilities)) return null;
    const client = params.clientInfo;
    if (!isObject(client) || typeof client.name !== "string" || typeof client.version !== "string") return null;
    requested = params.protocolVersion;
  } else if (params.cursor !== undefined && typeof params.cursor !== "string") {
    return null;
  }
  if (modern) {
    // 2026-07-28: Mcp-Method must name the method, and _meta carries the version and capabilities.
    if (mcpMethod !== method) return null;
    const meta = params._meta;
    if (!isObject(meta) || meta[PROTOCOL_META] !== version || !isObject(meta[CAPABILITIES_META])) return null;
    metaVersion = meta[PROTOCOL_META];
    capabilities = stableJson(meta[CAPABILITIES_META]);
  } else if (params._meta !== undefined && !isObject(params._meta)) {
    return null;
  }
  const accept = mediaTypes(headers.get("Accept"));
  const stream = accept.some(type => type === "text/event-stream" || type === "text/*" || type === "*/*");
  return [method, version, requested, metaVersion, capabilities, params.cursor ?? null, stream];
}

/** Whether an MCP POST is a notification or ping the edge may answer, or a
 * handshake call whose answer may be kept; null for everything else. */
async function handshakeOf(env: OriginEnv, base: string | undefined, init: {headers: Headers; body: ArrayBuffer | null}): Promise<Handshake | null> {
  if (!init.body || !init.body.byteLength) return null;
  const headers = init.headers;
  if (!mediaTypes(headers.get("Content-Type")).includes("application/json")) return null;
  const accept = mediaTypes(headers.get("Accept"));
  if (!accept.some(type => type === "application/json" || type === "application/*" || type === "*/*")) return null;
  let message: unknown;
  try {
    message = JSON.parse(new TextDecoder("utf-8", {fatal: true}).decode(init.body));
  } catch {
    return null;
  }
  if (!isObject(message) || message.jsonrpc !== "2.0" || typeof message.method !== "string") return null;
  if (message.params !== undefined && !isObject(message.params)) return null;
  const version = headers.get("MCP-Protocol-Version");
  const legacy = version === null || HANDSHAKE_VERSIONS.includes(version);
  if (message.method.startsWith("notifications/") && !Object.hasOwn(message, "id")) {
    return legacy ? {kind: "notification"} : null;
  }
  const id = message.id;
  if (!validId(id)) return null;
  if (message.method === "ping") return legacy && headers.get("Mcp-Session-Id") === null ? {kind: "ping", id} : null;
  if (!base || !env.RELEASE_SHA || !HANDSHAKE_METHODS.has(message.method)) return null;
  const parts = handshakeKeyParts(message.method, (message.params ?? {}) as Json, headers, version);
  if (parts === null) return null;
  const text = JSON.stringify([base, env.RELEASE_SHA, HOSTED_EDITION, ...parts]);
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  const hex = [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, "0")).join("");
  return {kind: "cacheable", key: `https://handshake.1102tools.com/${hex}`, id, method: message.method};
}

function logHandshake(handshake: "hit" | "miss" | "edge", method: string): void {
  console.log(JSON.stringify({event: "handshake", handshake, method}));
}

function handshakeCache(override?: EdgeAnswerCache): EdgeAnswerCache {
  return override ?? (globalThis as {caches?: {default?: EdgeAnswerCache}}).caches?.default ?? isolateHandshakes;
}

/** A kept answer for this handshake on this release, replayed with the caller's id; null on a miss. */
async function replayHandshake(cache: EdgeAnswerCache, env: OriginEnv, handshake: {key: string; id: string | number}, now: number): Promise<Response | null> {
  const hit = await cache.match(new Request(handshake.key)).catch(() => undefined);
  if (!hit) return null;
  const at = Number(hit.headers.get(STORED_AT_HEADER));
  // Never another release's answer, and never past HANDSHAKE_TTL_MS whatever the cache does.
  if (hit.headers.get("X-1102tools-Release") !== env.RELEASE_SHA || !Number.isFinite(at) || now - at >= HANDSHAKE_TTL_MS || now < at) {
    await hit.body?.cancel();
    return null;
  }
  const result = await hit.json().catch(() => undefined);
  if (!isObject(result)) return null;
  return new Response(JSON.stringify({jsonrpc: "2.0", id: handshake.id, result}), {
    headers: {"Content-Type": hit.headers.get("Content-Type") ?? "application/json",
      "X-1102tools-Release": env.RELEASE_SHA!, "X-1102tools-Cache": "hit"},
  });
}

/** Keeps an Origin handshake answer when it is a successful result for this id; returns the same answer. */
async function keepHandshake(cache: EdgeAnswerCache, response: Response, env: OriginEnv, handshake: {key: string; id: string | number},
  at: number, waitUntil?: (promise: Promise<unknown>) => void): Promise<Response> {
  if (response.status !== 200 || !isJson(response) || !response.body) return response;
  if (response.headers.get("X-1102tools-Release") !== env.RELEASE_SHA) return response;
  if (Number(response.headers.get("Content-Length") ?? "0") > HANDSHAKE_MAX_BYTES) return response;
  const text = await response.text();
  const out = new Response(text, response);
  if (text.length > HANDSHAKE_MAX_BYTES) return out;
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return out;
  }
  if (isObject(parsed) && parsed.jsonrpc === "2.0" && parsed.id === handshake.id && isObject(parsed.result)
    && parsed.error === undefined && parsed.result.isError !== true) {
    const put = cache.put(new Request(handshake.key), new Response(JSON.stringify(parsed.result), {headers: {
      "Content-Type": response.headers.get("Content-Type") ?? "application/json",
      "Cache-Control": `public, max-age=${HANDSHAKE_TTL_MS / 1000}`,
      "X-1102tools-Release": env.RELEASE_SHA!,
      [STORED_AT_HEADER]: String(at),
    }})).catch(() => {});
    if (waitUntil) waitUntil(put);
    else await put;
  }
  return out;
}

function anySignal(a: AbortSignal, b: AbortSignal): AbortSignal {
  const any = (AbortSignal as {any?: (signals: AbortSignal[]) => AbortSignal}).any;
  if (typeof any === "function") return any.call(AbortSignal, [a, b]);
  const controller = new AbortController();
  for (const signal of [a, b]) {
    if (signal.aborted) controller.abort(signal.reason);
    else signal.addEventListener("abort", () => controller.abort(signal.reason), {once: true});
  }
  return controller.signal;
}

function timeoutError(message: string): Error {
  const error = new Error(message);
  error.name = "TimeoutError";
  return error;
}

/** True when the Origin is known to run another release, asking its /health
 * again (briefly) once the last report is RELEASE_RECHECK_MS old. Unknown
 * means false: the call is sent and its X-1102tools-Release decides. */
async function knownOtherRelease(base: string, env: OriginEnv, now: () => number, recheckMs: number, requestId: string): Promise<boolean> {
  const seen = originReleaseSeen.get(base);
  if (!env.RELEASE_SHA || !seen || originReleaseFit(env, seen.sha)) return false;
  if (now() - seen.at < recheckMs) return true;
  let sha = seen.sha;
  try {
    const response = await fetch(`${base}/health`, {
      method: "GET",
      headers: {"X-Origin-Auth": env.ORIGIN_SECRET!, [REQUEST_ID_HEADER]: requestId},
      signal: AbortSignal.timeout(RELEASE_PROBE_MS),
    });
    if (response.ok && isJson(response)) {
      const health = await response.json().catch(() => null) as {release_sha?: unknown} | null;
      sha = typeof health?.release_sha === "string" ? health.release_sha : null;
    } else {
      await response.body?.cancel();
    }
  } catch {
    // Unreachable: keep what was last seen; the breaker handles outages.
  }
  originReleaseSeen.set(base, {sha, at: now()});
  return originReleaseFit(env, sha) === null;
}

function isJson(response: Response): boolean {
  return (response.headers.get("Content-Type") ?? "").toLowerCase().includes("json");
}

// Answers from the tunnel, gateway or Cloudflare rather than the MCP server:
// HTML or text 403 (secret mismatch), 404 (unknown host), 500/502-504 (server or
// gateway down) and 52x (tunnel down). The MCP server answers JSON.
/** The government source's HTTP status behind a tool error, set by the server that
 * asked it (Python origin servers and the eCFR Worker). Error text stays plain words. */
export const UPSTREAM_STATUS_HEADER = "X-1102tools-Upstream-Status";
/** Set on an origin server's own failure answer (a crash), which is JSON but not an MCP answer. */
export const ORIGIN_FAILURE_HEADER = "X-1102tools-Origin-Failure";
/** The stable phrase of a tool error saying the government source refused the request. */
const REFUSED = /refused this request/i;

/** The upstream status a server reported for this answer, or null. */
export function upstreamStatus(headers: Headers | null | undefined): number | null {
  const raw = headers?.get(UPSTREAM_STATUS_HEADER) ?? null;
  return raw !== null && /^[1-5]\d\d$/.test(raw.trim()) ? Number(raw.trim()) : null;
}

/** True when a tool answer from the Origin says the government source refused the Origin's
 * address outright (an edge block, HTTP 403), as opposed to a normal tool error. Those calls
 * can still succeed from the fallback, which uses other addresses. A 404 or 400 never is.
 * `status` is the answer's X-1102tools-Upstream-Status: 403 decides; another status
 * means a different refusal (a 413, say) that the fallback would get too. Without it, the
 * refused wording or the older "HTTP 403 ... Access Denied" text decides. */
export function upstreamBlocked(text: string, status: number | null = null): boolean {
  if (!/"isError"\s*:\s*true/.test(text)) return false;
  if (status !== null) return status === 403;
  return /HTTP 403[^"\n]{0,40}Access Denied/i.test(text) || REFUSED.test(text);
}

export function isOriginFailure(response: Response): boolean {
  if (response.headers.get(ORIGIN_FAILURE_HEADER) === "1") return true;
  if (isJson(response)) return false;
  return [403, 404, 500, 502, 503, 504].includes(response.status) || response.status >= 520;
}

function tagged(response: Response, backend: string, requestId?: string, originMs?: number): Response {
  const out = new Response(response.body, response);
  out.headers.set("X-1102tools-Backend", backend);
  if (requestId) out.headers.set(REQUEST_ID_HEADER, requestId);
  if (originMs !== undefined) out.headers.set("X-1102tools-Origin-Ms", String(originMs));
  return out;
}

/** An Origin answer on the previous release: marked, and kept at the edge only briefly. */
function fromPreviousRelease(response: Response): Response {
  const out = new Response(response.body, response);
  out.headers.set(ORIGIN_RELEASE_HEADER, "previous");
  const header = out.headers.get(EDGE_TTL_HEADER);
  const limit = header === null || header.trim() === "" ? NaN : Number(header);
  out.headers.set(EDGE_TTL_HEADER, String(Number.isFinite(limit) && limit >= 0 ? Math.min(limit, FALLBACK_EDGE_TTL) : FALLBACK_EDGE_TTL));
  return out;
}

/** Adds the Worker's own release and build (and, on a fallback, why the Origin
 * was not used) to a JSON /health answer, next to the backend's release_sha. */
function withWorkerHealth(text: string, env: OriginEnv, extra: Json): string {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return text;
  }
  if (!isObject(parsed)) return text;
  return JSON.stringify({
    ...parsed,
    ...(env.RELEASE_SHA ? {worker_release_sha: env.RELEASE_SHA} : {}),
    ...(env.PREVIOUS_RELEASE_SHA ? {worker_previous_release_sha: env.PREVIOUS_RELEASE_SHA} : {}),
    ...(env.WORKER_SHA ? {worker_sha: env.WORKER_SHA} : {}),
    ...extra,
  });
}

async function annotateHealth(response: Response, env: OriginEnv, extra: Json): Promise<Response> {
  if (!isJson(response) || !response.body) return response;
  const text = withWorkerHealth(await response.text(), env, extra);
  const headers = new Headers(response.headers);
  headers.delete("Content-Length");
  return new Response(text, {status: response.status, statusText: response.statusText, headers});
}

/** One line per fallback caused by the Origin running another release, with
 * how long this isolate has seen that mismatch (mismatch_ms), so an alert can
 * fire when a release window lasts longer than expected (say mismatch_ms >
 * 120000). Isolates start their own clock, so mismatch_ms is a lower bound. */
function logReleaseMismatch(base: string, env: OriginEnv, seenOnHealth: string | null | undefined, at: number, requestId: string): void {
  const sha = seenOnHealth !== undefined ? seenOnHealth : originReleaseSeen.get(base)?.sha ?? null;
  let first = releaseMismatchSince.get(base);
  if (!first || first.sha !== sha) {
    first = {sha, since: at};
    releaseMismatchSince.set(base, first);
  }
  console.log(JSON.stringify({
    event: "release_mismatch", rid: requestId, origin_release_sha: sha,
    worker_release_sha: env.RELEASE_SHA ?? null, worker_previous_release_sha: env.PREVIOUS_RELEASE_SHA ?? null,
    since: new Date(first.since).toISOString(), mismatch_ms: Math.max(0, at - first.since),
  }));
}

/**
 * Sends the request optimistically to the Origin when it is configured, its
 * per-isolate circuit breaker is closed and it is not known to run another
 * release, else to `container`. `headers` are the container-bound headers;
 * client-identifying ones are removed for the origin. `extra` adds origin-only
 * headers. Every answer carries X-1102tools-Request-Id; `fallback` names the
 * backend that answers when the Origin does not ("container", or
 * "pass-through" for a Worker that asks the government API itself).
 */
export async function originFirst(
  env: OriginEnv,
  path: string,
  init: {method: string; headers: Headers; body: ArrayBuffer | null},
  container: () => Promise<Response>,
  extra: Record<string, string> = {},
  options?: {now?: () => number; breakerMs?: number; deadlineMs?: number; headerDeadlineMs?: number;
    releaseRecheckMs?: number; requestId?: string; fallback?: string;
    /** Where handshake answers are kept: caches.default by default. */
    handshakeCache?: EdgeAnswerCache; waitUntil?: (promise: Promise<unknown>) => void},
): Promise<Response> {
  // Strip untrusted client-supplied monitor and origin-auth headers centrally
  // so neither the Origin nor the container fallback sees spoofed values.
  const trustedMonitor = isAuthenticatedMonitor(init.headers, env);
  sanitizeForwardHeaders(init.headers, env);
  const requestId = options?.requestId ?? mintRequestId();
  init.headers.set(REQUEST_ID_HEADER, requestId);
  const fallback = options?.fallback ?? "container";
  const base = env.ORIGIN_URL?.replace(/\/+$/, "");
  const now = options?.now ?? Date.now;
  const handshake = path === "/mcp" ? await handshakeOf(env, base && env.ORIGIN_SECRET ? base : undefined, init) : null;
  if (handshake?.kind === "notification") return tagged(new Response(null, {status: 202}), "edge", requestId);
  if (handshake?.kind === "ping") {
    logHandshake("edge", "ping");
    return tagged(new Response(JSON.stringify({jsonrpc: "2.0", id: handshake.id, result: {}}),
      {headers: {"Content-Type": "application/json"}}), "edge", requestId);
  }
  const keptAnswers = handshake?.kind === "cacheable" ? handshakeCache(options?.handshakeCache) : null;
  if (handshake?.kind === "cacheable") {
    const replay = await replayHandshake(keptAnswers!, env, handshake, now());
    logHandshake(replay ? "hit" : "miss", handshake.method);
    if (replay) return tagged(replay, "edge-cache", requestId);
  }
  let reason = "not_configured";
  let originMs: number | undefined;
  // The release a mismatched Origin reported on this /health, for the fallback's answer.
  let originSeen: string | null | undefined;
  if (base && env.ORIGIN_SECRET) {
    const breakerMs = options?.breakerMs ?? ORIGIN_BREAKER_MS;
    const deadlineMs = options?.deadlineMs ?? ORIGIN_DEADLINE_MS;
    const toolCall = path !== "/health" && toolName(init.body) !== null;
    const headerMs = toolCall ? null : Math.min(deadlineMs, options?.headerDeadlineMs ?? ORIGIN_HEADER_DEADLINE_MS);
    if ((originBrokenUntil.get(base) ?? 0) > now()) {
      reason = "circuit_open";
    } else if (path !== "/health"
      && await knownOtherRelease(base, env, now, options?.releaseRecheckMs ?? RELEASE_RECHECK_MS, requestId)) {
      // Decided before sending: no call is made only to be thrown away.
      reason = "release_mismatch";
    } else {
      const headers = new Headers(init.headers);
      for (const name of CLIENT_HEADERS) headers.delete(name);
      if (trustedMonitor) headers.set("X-1102tools-Monitor", "1");
      for (const [name, value] of Object.entries(extra)) if (value) headers.set(name, value);
      headers.set("X-Origin-Auth", env.ORIGIN_SECRET);
      headers.set(REQUEST_ID_HEADER, requestId);
      const started = Date.now();
      // Two clocks: the response headers must arrive within headerMs; the
      // whole answer, body included, within deadlineMs.
      const firstByte = new AbortController();
      const firstByteTimer = headerMs === null ? undefined
        : setTimeout(() => firstByte.abort(timeoutError("origin headers")), headerMs);
      const signal = anySignal(firstByte.signal, AbortSignal.timeout(deadlineMs));
      try {
        let response: Response;
        try {
          response = await fetch(`${base}${path}`, {method: init.method, headers, body: init.body, signal});
        } finally {
          clearTimeout(firstByteTimer);
        }
        originMs = Date.now() - started;
        const reported = response.headers.get("X-1102tools-Release");
        if (reported !== null) originReleaseSeen.set(base, {sha: reported, at: now()});
        if (isOriginFailure(response)) {
          reason = `origin_${response.status}`;
          await response.body?.cancel();
        } else if (path === "/health") {
          if (!response.ok || !isJson(response)) {
            reason = `origin_${response.status}`;
            await response.body?.cancel();
          } else {
            const text = await response.text();
            let health: {status?: string; release_sha?: string} | null = null;
            try {
              const parsed = JSON.parse(text);
              if (isObject(parsed)) health = parsed as {status?: string; release_sha?: string};
            } catch {}
            const sha = typeof health?.release_sha === "string" ? health.release_sha : null;
            if (health?.status === "ok") originReleaseSeen.set(base, {sha, at: now()});
            const fit = health?.status === "ok" ? originReleaseFit(env, sha) : null;
            if (fit) {
              originBrokenUntil.delete(base);
              releaseMismatchSince.delete(base);
              const headers = new Headers(response.headers);
              headers.delete("Content-Length");
              headers.set(ORIGIN_RELEASE_HEADER, fit);
              return tagged(new Response(withWorkerHealth(text, env, {origin_release: fit}), {status: response.status, headers}),
                "origin", requestId, originMs);
            }
            originSeen = sha;
            reason = health?.status === "ok" ? "release_mismatch" : "origin_unhealthy";
          }
        } else {
          const fit = originReleaseFit(env, reported);
          if (!fit) {
            // Remembered: later calls skip the Origin until /health reports this release.
            originReleaseSeen.set(base, {sha: reported, at: now()});
            reason = "release_mismatch";
            await response.body?.cancel();
          } else if (toolCall && isJson(response)
            && upstreamBlocked(await (response = new Response(await response.text(), response)).clone().text(),
              upstreamStatus(response.headers))) {
            // The government source refused the Origin's own address (a block on its
            // network, not on the user): answer from the fallback, whose address differs.
            reason = "origin_upstream_blocked";
            await response.body?.cancel();
          } else {
            originBrokenUntil.delete(base);
            releaseMismatchSince.delete(base);
            if (fit === "previous") return tagged(fromPreviousRelease(response), "origin", requestId, originMs);
            const answer = handshake?.kind === "cacheable"
              ? await keepHandshake(keptAnswers!, response, env, handshake, now(), options?.waitUntil) : response;
            return tagged(answer, "origin", requestId, originMs);
          }
        }
      } catch (error) {
        reason = firstByte.signal.aborted ? "origin_header_timeout"
          : error instanceof Error && error.name === "TimeoutError" ? "origin_timeout" : "origin_unreachable";
      }
      // A release mismatch is not an outage: the release check above handles it.
      if (reason !== "release_mismatch") originBrokenUntil.set(base, now() + breakerMs);
    }
  }
  let response = await container();
  // Successful Origin answers write no line of their own: the tool_call line
  // already carries backend and origin_ms. Only fallbacks are logged here.
  console.log(JSON.stringify({event: "backend", backend: fallback, reason, status: response.status, rid: requestId, ...(originMs !== undefined ? {origin_ms: originMs} : {})}));
  if (reason === "release_mismatch" && base) logReleaseMismatch(base, env, originSeen, now(), requestId);
  if (reason === "release_mismatch" && path !== "/health") {
    // Read by the tool_call line (origin_release: "mismatch").
    const marked = tagged(response, fallback, requestId);
    marked.headers.set(ORIGIN_RELEASE_HEADER, "mismatch");
    return marked;
  }
  if (path === "/health") {
    // Why the Origin was not used and the release it last reported, so a
    // monitor can tell a lagging Origin (or Worker) from a down one.
    const sha = originSeen !== undefined ? originSeen : (base ? originReleaseSeen.get(base)?.sha : undefined);
    response = await annotateHealth(response, env, {origin: {reason, ...(sha !== undefined ? {release_sha: sha} : {})}});
  }
  return tagged(response, fallback, requestId);
}

// --- Tool-call log ------------------------------------------------------------
//
// One line per tools/call so Workers Logs can count which tools people use.
// It names the tool only, never its arguments: they can hold what people
// typed. A name that isn't a plain tool identifier logs as "other". A call from
// an app outside the known platforms also logs that app's own name. It also
// lists the names of the _meta labels the app attached (such as ChatGPT's
// "openai/subject" user ID), never their values, to learn which apps send a
// per-user ID that could support a per-user limit.

const TOOL_NAME = /^[a-z][a-z0-9_]{0,63}$/;

/** The tools/call tool name in a request body, or null for anything else. */
export function toolName(body: ArrayBuffer | null): string | null {
  if (!body) return null;
  let message: unknown;
  try {
    message = JSON.parse(new TextDecoder().decode(body));
  } catch {
    return null;
  }
  if (!isObject(message) || message.method !== "tools/call") return null;
  const name = isObject(message.params) ? message.params.name : undefined;
  return typeof name === "string" && TOOL_NAME.test(name) ? name : "other";
}

const META_KEY = /^[A-Za-z0-9._\/-]{1,64}$/;
const MAX_META_KEYS = 12;

/** The names of the tools/call params._meta labels, sorted; values are never read. */
export function metaKeys(body: ArrayBuffer | null): string[] {
  if (!body) return [];
  let message: unknown;
  try {
    message = JSON.parse(new TextDecoder().decode(body));
  } catch {
    return [];
  }
  if (!isObject(message) || message.method !== "tools/call" || !isObject(message.params)) return [];
  const meta = message.params._meta;
  if (!isObject(meta)) return [];
  return Object.keys(meta).filter(key => META_KEY.test(key)).sort().slice(0, MAX_META_KEYS);
}

// Directory and availability scanners that probe every listed server.
const SCANNERS = ["tedix", "catalog-health", "directory-admin", "mcplane", "looper", "agent-evidence", "discoverability", "runside"];

/** Which app sent a request, as a platform label; the full User-Agent is never logged.
 * "1102tools" is our own checks and tests (our scripts and curl). */
export function clientApp(userAgent: string | null): string {
  const ua = (userAgent ?? "").toLowerCase();
  if (ua.includes("claude-user")) return "claude";
  if (ua.startsWith("openai-mcp")) return ua.includes("codex") ? "codex" : "chatgpt";
  if (ua.startsWith("codex-mcp-client")) return "codex";  // the Codex CLI
  if (ua.includes("perplexity")) return "perplexity";
  if (ua.includes("claude-code")) return "claude-code";
  if (ua.includes("1102tools") || ua.startsWith("curl/")) return "1102tools";
  if (SCANNERS.some(name => ua.includes(name))) return "scanner";
  return "other";
}

/** For an "other" call, the name the app or script gives itself: the first word of
 * its User-Agent, with no version or anything after it. Browsers log as "browser". */
export function programName(userAgent: string | null): string {
  const first = (userAgent ?? "").trim().split(/[\s\/(;]/, 1)[0];
  const name = first.replace(/[^A-Za-z0-9._-]/g, "").slice(0, 40);
  if (!name) return "unnamed";
  return name.toLowerCase() === "mozilla" ? "browser" : name;
}

// --- Call results ------------------------------------------------------------
//
// Each tool_call line also says how the call turned out, read from the answer
// the AI app gets back: "ok" (found something), "empty" (worked, found
// nothing), "not_found" (asked for an ID or record that doesn't exist),
// "bad_input" (the request was missing something or had a wrong value, and
// the tool said so), "tool_error" (any other error from the tool: the ones
// worth looking at) or "upstream_error" (the government site failed or rate
// limited us), plus the government site's HTTP code when the error message
// names one. "removed" is a notice for a tool the hosted server no longer
// offers (X-1102tools-Answer: removed), not a success. Only the label is
// logged; the answer itself is never logged or kept.

export type CallResult = {result: "ok" | "empty" | "not_found" | "bad_input" | "tool_error" | "upstream_error" | "removed" | "unknown"; upstream: number | null};

export const MAX_RESULT_BYTES = 4 * 1024 * 1024;

/** Reads a response body up to `maxBytes` without OOMing on chunked responses.
 * Returns `{text, response}` where `text` is null if the body exceeds `maxBytes`
 * (while `response` still streams the full, uncorrupted body to the caller). */
async function readResponseBounded(
  response: Response,
  headers: Headers = response.headers,
  maxBytes = MAX_RESULT_BYTES,
): Promise<{text: string | null; response: Response}> {
  if (!response.body) {
    return {text: null, response: new Response(null, {status: response.status, statusText: response.statusText, headers})};
  }
  const contentLength = Number(response.headers.get("Content-Length") ?? "0");
  if (Number.isFinite(contentLength) && contentLength > maxBytes) {
    return {text: null, response: new Response(response.body, {status: response.status, statusText: response.statusText, headers})};
  }
  const reader = response.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  for (;;) {
    const {done, value} = await reader.read();
    if (done) break;
    chunks.push(value);
    size += value.byteLength;
    if (size > maxBytes) {
      const remaining = new ReadableStream<Uint8Array>({
        start(controller) {
          for (const chunk of chunks) controller.enqueue(chunk);
        },
        async pull(controller) {
          try {
            const next = await reader.read();
            if (next.done) {
              controller.close();
            } else {
              controller.enqueue(next.value);
            }
          } catch (err) {
            controller.error(err);
          }
        },
        cancel(reason) {
          return reader.cancel(reason);
        },
      });
      return {text: null, response: new Response(remaining, {status: response.status, statusText: response.statusText, headers})};
    }
  }
  const out = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  const text = new TextDecoder().decode(out);
  const outHeaders = new Headers(headers);
  outHeaders.delete("Content-Length");
  return {text, response: new Response(out, {status: response.status, statusText: response.statusText, headers: outHeaders})};
}
// Zero in any of these, at the top or one level down, means the search found nothing.
const COUNT_KEYS = ["total_matches", "totalElements", "total_count", "totalResults", "total_records", "numberOfElements", "count", "total", "returned", "result_count", "matches", "total_rates", "total_matching_records"];
const LIST_KEYS = ["results", "data", "items", "records", "hits", "matches", "documents", "suggestions"];
const EMPTY_STATUS = new Set(["unresolved", "not_found", "no_match", "no_matches", "none", "no_data"]);
const NO_MATCH_TEXT = /^(no (record|result|match|data|document|entit|opportunit|award|comment|docket)s?\b|nothing (matched|found))/i;
// The tool rejected the request itself: a missing filter, a wrong value or type.
const BAD_INPUT = /validation error|input should be|requires at least one|require(s)? (attachment_index|opportunity_id)|is required|are required|must be (one of|'|between|a |an |the |at least|at most|on or before|true or false|deadline\b|\d)|must (include|provide|supply|specify|use|contain a meaningful)|invalid |not a valid|is not a |unknown (tool|parameter|argument|field)|unexpected keyword|missing (required )?(argument|parameter|field)|expected (a |an |one of)|too (long|short|many)|must not be more than|is longer than \d+ characters|accepts at most \d+ values|out of range|not supported|unsupported|supports only |use one of|pass (either |notice_id|it as )|did you mean|cannot be empty|contains (a )?control character|was passed as an empty array|exceeds maximum|is after |takes a uei or duns|not an idv piid|predates the federal register|yyyy-mm-dd|is silently ignored|silently ignored by|contains only empty|cannot be combined with|50-page limit|cfr_part requires|max 20 documents|cannot contain|colon|has no searchable words|needs keywords|doesn't take (a setting|settings) called|isn't a real calendar date|must be text\b|there's no tool named|must be (from|earlier|numeric|>=|<=|faq)|must (come from|select|not contain)|is not (an idv|an assistance|an ecfr agency|accepted)|unknown award_type|matches (multiple|at least|\d+ (awards|idvs))|matches \d+\+ idvs|passed as an empty list|takes at most|use at most \d+ in a call|covers open and forecasted opportunities only|exceeds (\d+ chars|the latest available)|needs (piid|a time window|chapter)|, not both|is greater than|only exist on|is in title \d|contains a null byte|leave chapter out|reaches past result|nothing to compare|has no words left|in roman numerals|appendix names must|must contain \d|may retrieve at most|greater than or equal|is outside the source|contains (a )?(null|tab|newline)|list at most \d|one list per call|paging supports|with one notice only/i;
const NOT_FOUND = /\bnot found\b|\bhas no (award|section|part|record|subpart|appendix) |could not be found|couldn't be found|does not exist|doesn't exist|no such |no (document|docket|comment|award|record|entity|section|part|opportunity|notice|extracted attachment) (with|for|matching|matches|found)|is not in the ecfr text|has no (version history|available (content|text snapshot)|rfo model page)|no appendix named|is reserved: |cannot resolve a date|is not present in the current/i;
const GOVERNMENT_DOWN = /government's .{1,60} API (isn't responding|is limiting|is rate limiting|rate limited|returned an error|refused this request)|isn't responding right now|refused this request/i;

// --- What went wrong with a refused request ----------------------------------
//
// A failed call's log line also names the setting that was wrong and the type
// of mistake, so repeat mistakes can be fixed without anyone's request being
// logged. Both come from fixed lists: a setting is logged only when it is one
// of the hosted tools' own setting names, and a made-up setting's name (typed
// by the caller) is never logged. The value sent is never logged.
export type Mistake = "unknown_setting" | "unknown_tool" | "missing" | "wrong_type" | "not_a_choice" | "out_of_range"
  | "bad_format" | "dates" | "conflict" | "several_matches" | "too_many" | "no_match" | "other";

/** Every setting name in the four hosted servers' tools-contract.json files (a test keeps them equal). */
export const SETTING_NAMES: ReadonlySet<string> = new Set(`
  agency agency_slugs any_naics appendix assistance_listing attachment_filename attachment_index
  attachment_max_chars attachment_offset award_amount_max award_amount_min award_id award_ids award_type
  awarding_agency awarding_subagency business_type_code cage_code categories category changes_only chapter
  child_type classification closing_from closing_to contract_pricing_type_codes cost_sharing country
  current_only cursor date date_after date_before date_type deadline_from deadline_to def_codes depth detail
  eligibility entity_name entity_names exclude_retired excluding_agency_code exclusion_program
  extent_competed_type_codes funding_agency funding_instruments generated_award_id generated_idv_id group
  group_by heading hide_edge_cases include_archived include_earlier_versions include_past_deadlines
  include_sections keyword keywords last_modified_after last_modified_before legal_business_name
  legal_business_names limit max_award_ceiling max_characters max_matches max_passages min_award_ceiling naics_codes notice_id notice_ids
  notice_types office_state offset opportunity_id opportunity_number order page page_end page_start part
  part_number per_page piid piids place_of_performance_state posted_from posted_to primary_naics program_numbers
  psc_codes purpose_of_registration query raw_xml recipient_hash recipient_name recipient_names recipient_uei
  registration_status resource sba_business_type_code search_text section section_id set_aside_codes
  set_aside_type_codes since_date since_year size solicitation_number solicitation_numbers sort source_id
  state_code state_province statuses subchapter subpart summary_only term time_period_end time_period_start
  title title_number top uei uei_or_duns ueis until_date updated_since year
`.trim().split(/\s+/));

const MISTAKES: Array<[Mistake, RegExp]> = [
  ["unknown_tool", /there's no tool named/i],
  ["unknown_setting", /doesn't take (a setting|settings) called|^unknown arguments?:/i],
  ["several_matches", /matches (multiple|at least|\d+\+? (awards|idvs))/i],
  ["conflict", /, not both|one list per call|with one notice only|cannot be combined|is in title \d|leave chapter out|is greater than|must not be more than|only exist on/i],
  ["dates", /must be (earlier|on or before)|exceeds the latest available|nothing to compare|is after |real calendar date|text snapshot|yyyy-mm-dd/i],
  ["missing", /is required|are required|requires at least one|requires? (?:attachment_index|opportunity_id)|cannot be empty|empty (list|array)|needs (piid|a time window|chapter|keywords)|^pass (either |notice_id)/i],
  ["too_many", /list at most|takes at most|use at most|accepts at most|too (long|many)|is longer than|exceeds \d+ chars/i],
  ["out_of_range", /paging supports|must be (between|from|>=|<=|at least|at most)|out of range|must select|reaches past|exceeds maximum|must contain \d|may retrieve at most|greater than or equal|is outside the source/i],
  ["wrong_type", /must be (a whole number|text|a list|true or false|an? (integer|number|string|boolean))/i],
  ["not_a_choice", /is not a field|must be (one of|faq)|must be ''|must be [a-z]+, [a-z]+,? or |unknown award_type|is not an ecfr agency|supports only|not supported/i],
  ["bad_format", /not a valid|uppercase alphanumeric|(\d|two|three)-(letter|character)|sba certification code|meaningful name|is not an? |invalid |path characters|control character|null byte|must (come from|be numeric|not contain|be the|be an? )|looks like|contains only empty|no words left|no searchable words|requires keywords of|contains (a )?(null|tab|newline)|is not accepted|in roman numerals|appendix names must/i],
];

/** The fixed mistake type and, when it is one of our own, the setting a failed call's answer names. */
export function mistakeIn(text: string, result: CallResult["result"]): {mistake: Mistake; setting: string | null} | null {
  if (result !== "bad_input" && result !== "not_found" && result !== "tool_error") return null;
  const message = rpcAnswer(text);
  const answer = isObject(message) && isObject(message.result) ? message.result : null;
  if (!answer || answer.isError !== true || !Array.isArray(answer.content)) return {mistake: "other", setting: null};
  const first = answer.content.find(item => isObject(item) && typeof item.text === "string") as {text: string} | undefined;
  let words = (first?.text ?? "").replace(/^Error executing tool \w+: /, "").replace(/^\{"error":\s*"/, "").replaceAll('\\"', '"').slice(0, 2000);
  // Blank out quoted text (what the caller sent is quoted back), except a setting our own message names.
  const said = words;
  words = said.replace(/(?<![A-Za-z0-9])(?:'([^']*)'|"([^"]*)")/g, (quoted: string, a: string | undefined, b: string | undefined, at: number) =>
    SETTING_NAMES.has(a ?? b ?? "") && /^ (must be|is required)/.test(said.slice(at + quoted.length)) ? quoted : "''");
  const mistake = result === "not_found" ? "no_match"
    : result === "tool_error" ? "other"
    : MISTAKES.find(([, pattern]) => pattern.test(words))?.[0] ?? "other";
  // "At least one filter" is about no single setting.
  if (/at least one (filter|of:)/i.test(words) || mistake === "unknown_tool" || mistake === "unknown_setting") return {mistake, setting: null};
  // What the caller sent is quoted back after these; look for our setting names before it.
  words = words.split(/ doesn't take (?:a setting|settings) called|\(got |\. Got |It accepts:/)[0];
  for (const match of words.matchAll(/(['"]?)\b([a-z][a-z_]*)\1(?![a-z_])/g)) {
    const [whole, quote, name] = match;
    if (!SETTING_NAMES.has(name)) continue;
    const next = words[(match.index ?? 0) + whole.length] ?? "";
    const after = words.slice((match.index ?? 0) + whole.length);
    // One-word names ("section", "date") are also plain English: they count only where the message uses them as a setting.
    if (name.includes("_") || quote || next === "=" || /^ (must|is required|entry|contains|cannot|is longer|accepts|takes|exceeds|has no|'|")/.test(after)) {
      return {mistake, setting: name};
    }
  }
  return {mistake, setting: null};
}

function countIn(value: Record<string, unknown>): number | null {
  for (const key of COUNT_KEYS) {
    const n = value[key];
    if (typeof n === "number") return n;
    if (isObject(n) && typeof n.value === "number") return n.value;  // Elasticsearch hits.total
  }
  return null;
}

function emptyAnswer(value: unknown): boolean {
  if (Array.isArray(value)) return value.length === 0;
  if (!isObject(value)) return false;
  if (Object.keys(value).length === 0) return true;
  if (value.no_data === true || value.paged_past_end === true) return true;
  if (typeof value.status === "string" && EMPTY_STATUS.has(value.status.toLowerCase())) return true;
  for (const key of ["summary", "note", "message"]) {
    if (typeof value[key] === "string" && NO_MATCH_TEXT.test((value[key] as string).trim())) return true;
  }
  const counts: number[] = [];
  const top = countIn(value);
  if (top !== null) counts.push(top);
  for (const key of ["meta", "page_metadata", "hits", "pagination"]) {
    if (isObject(value[key])) {
      const n = countIn(value[key] as Record<string, unknown>);
      if (n !== null) counts.push(n);
    }
  }
  if (counts.length) return counts.every(n => n === 0);
  const lists = LIST_KEYS.filter(key => Array.isArray(value[key]) || (isObject(value[key]) && Array.isArray((value[key] as Record<string, unknown>).hits)));
  if (!lists.length) return false;
  return lists.every(key => {
    const list = Array.isArray(value[key]) ? value[key] : (value[key] as Record<string, unknown>).hits;
    return (list as unknown[]).length === 0;
  });
}

/** The JSON-RPC message in an answer body: plain JSON, or the last data: line of an event stream. */
function rpcAnswer(text: string): unknown {
  const trimmed = text.trim();
  try {
    return JSON.parse(trimmed);
  } catch {}
  const data = trimmed.split(/\r?\n/).filter(line => line.startsWith("data:")).pop();
  if (!data) return null;
  try {
    return JSON.parse(data.slice(5));
  } catch {
    return null;
  }
}

/** How a tools/call turned out, from the answer text. `status` is the government
 * source's status the server reported (X-1102tools-Upstream-Status), used when the
 * plain-words error text carries no code. */
export function callResult(text: string, status: number | null = null): CallResult {
  const message = rpcAnswer(text);
  if (!isObject(message)) return {result: "unknown", upstream: null};
  if (isObject(message.error)) {
    const code = message.error.code;
    return {result: code === -32602 || code === -32601 ? "bad_input" : "tool_error", upstream: null};
  }
  const result = message.result;
  if (!isObject(result)) return {result: "unknown", upstream: null};
  const content = Array.isArray(result.content) ? result.content : [];
  const first = content.find(item => isObject(item) && typeof item.text === "string") as {text: string} | undefined;
  const words = first?.text ?? "";
  if (result.isError === true) {
    const code = words.match(/\b(?:HTTP |error )(\d{3})\b/i);
    const upstream = code ? Number(code[1]) : status;
    if (GOVERNMENT_DOWN.test(words) || (upstream !== null && (upstream === 429 || upstream >= 500))) {
      return {result: "upstream_error", upstream: upstream ?? (/limit/i.test(words) ? 429 : null)};
    }
    if (upstream === 404 || NOT_FOUND.test(words)) return {result: "not_found", upstream};
    if (upstream === 400 || upstream === 422 || BAD_INPUT.test(words)) return {result: "bad_input", upstream};
    return {result: "tool_error", upstream};
  }
  let answer: unknown = result.structuredContent;
  if (answer === undefined && words) {
    try {
      answer = JSON.parse(words);
    } catch {
      answer = words;
    }
  }
  if (typeof answer === "string") return {result: NO_MATCH_TEXT.test(answer.trim()) ? "empty" : "ok", upstream: null};
  if (answer === undefined && !content.length) return {result: "empty", upstream: null};
  return {result: emptyAnswer(answer) ? "empty" : "ok", upstream: null};
}

export interface ToolCallRecord {
  event: "tool_call";
  /** The request's random ID (X-1102tools-Request-Id), also in the Origin's logs. */
  rid?: string;
  service: string;
  tool: string;
  client: string;
  program?: string;
  backend: string | null;
  cache: string | null;
  scope?: string;
  archive_yield?: string;
  /** For a SAM.gov call that read archived opportunities: the store that answered. */
  archive_backend?: "origin" | "d1";
  edits?: boolean;
  params?: string[];
  /** Which path answered on the Origin: its local copy or the live government API,
   * or "removed": a notice for a tool the hosted server no longer offers. */
  answer?: "copy" | "live" | "removed";
  /** Time to the Origin's response headers, measured here. */
  origin_ms?: number;
  /** The Origin server's own time for the call, as it reports it. */
  server_ms?: number;
  /** Whether the Origin answered from its own cache. */
  origin_cache?: "hit" | "miss";
  /** For an edge hit, the backend that produced the stored answer. */
  cached_from?: string;
  /** Which release the Origin answered on ("current" or "previous"), or
   * "mismatch" when it ran another release and the fallback answered. */
  origin_release?: "current" | "previous" | "mismatch";
  status: number;
  result: CallResult["result"];
  upstream: number | null;
  /** On a failed request: the type of mistake and the setting it was in, from fixed lists. Never the value sent. */
  mistake?: Mistake;
  setting?: string;
  ms: number;
  meta: string[];
  wall?: Wall;
}

/** Which limit turned a call away, for the Capacity dashboard:
 * person   - a per-person or per-connection limit (a ChatGPT user, or one address)
 * platform - the limit on one Anthropic or OpenAI address, shared by its users
 * shared   - a budget all users share for one government source (USAspending 500 / 5 min, GSA CALC+ 500 / hr)
 * failover - the pace for calls sent straight to a government site, all users together, while the origin server is down
 * source   - the government source itself pushed back (its 429 / Retry-After, or a cooldown after a pass-through call's 429 or 403 block)
 * busy     - the server's queue was full or timed out
 * down     - the server could not be reached */
export type Wall = "person" | "platform" | "shared" | "failover" | "source" | "busy" | "down";
/** Set on an answer that a limit produced, so logToolCall can record which limit. */
export const WALL_HEADER = "X-1102tools-Wall";
const SERVICE_SLUGS: Record<string, string> = {
  "SAM.gov": "sam-gov", "USAspending": "usaspending", "Federal Register": "federal-register",
  "Regulations.gov": "regulations-gov", "GSA CALC+": "gsa-calc", "GSA Per Diem": "gsa-perdiem",
  "eCFR": "ecfr", "BLS OEWS": "bls-oews", "Acquisition.gov": "acquisition-gov",
  "Grants.gov": "grants-gov",
};

/** Logs a call that a limit answered before any server work, which logToolCall never sees.
 * Counts only: no address, user id or arguments are logged. */
export function logTurnedAway(service: string, wall: Wall, body: ArrayBuffer | null, userAgent: string | null): void {
  try {
    console.log(JSON.stringify({
      event: "turned_away", service: SERVICE_SLUGS[service] ?? service, wall,
      tool: toolName(body), client: clientApp(userAgent),
    }));
  } catch {
    // Logging must never change the answer.
  }
}

export interface EdgeAnswerCache {
  match(key: Request): Promise<Response | undefined>;
  put(key: Request, response: Response): Promise<void>;
}

export interface EdgeCacheOptions {
  service: string;
  ttl: Record<string, number> | number;
  defaultTtl?: number;
  release?: string;
  variant?: string;
  request?: Request;
  cache?: EdgeAnswerCache;
  waitUntil?: (promise: Promise<unknown>) => void;
}

function stableJson(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(stableJson);
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.keys(value).sort().map(k => [k, stableJson((value as Record<string, unknown>)[k])]),
    );
  }
  return value;
}

function decodeMcpHeader(value: string | null): string | null {
  if (value === null) return null;
  const match = /^=\?base64\?(.*)\?=$/s.exec(value);
  if (!match) return value;
  const payload = match[1];
  if (!/^[A-Za-z0-9+/]*={0,2}$/.test(payload) || payload.length % 4) return null;
  try {
    const bytes = Uint8Array.from(atob(payload), ch => ch.charCodeAt(0));
    if (btoa(String.fromCharCode(...bytes)) !== payload) return null;
    return new TextDecoder("utf-8", {fatal: true}).decode(bytes);
  } catch {
    return null;
  }
}

// Kept with each edge entry and returned on a hit: which path answered on the
// Origin (copy or live), the release that answered, and the backend it came from.
const PROVENANCE_HEADERS = ["X-1102tools-Answer", "X-1102tools-Release", "X-1102tools-Cached-From", "X-1102tools-Data-Version"];
/** The version of the Origin's local copy (or other data) an answer was read
 * from, sent by the Origin. Versions sort as text (an ISO time or
 * "<data date>/<base>"), so the newest is the greatest. The edge key follows
 * the release, not the data, so each stored answer keeps its data version and
 * is not served once a newer version has been seen for the service: after a
 * nightly copy swap the first answer from the new copy retires the old ones. */
export const DATA_VERSION_HEADER = "X-1102tools-Data-Version";
// How long a colo's newest-version record is trusted per isolate before it is read again.
const DATA_VERSION_RECHECK_MS = 15_000;
const DATA_VERSION_MAX = 128;
// Per isolate: the newest data version seen for each service, and when the colo's record was last read.
const dataVersionSeen = new Map<string, {version: string | null; readAt: number}>();

const dataVersionKey = (service: string) => new Request(`https://answer-cache.${service}.1102tools.com/data-version`);

function validDataVersion(value: string | null): string | null {
  return value !== null && value.length > 0 && value.length <= DATA_VERSION_MAX && /^[\x21-\x7e]+$/.test(value) ? value : null;
}

/** The newest data version this colo has seen for a service, or null. */
async function newestDataVersion(cache: EdgeAnswerCache, service: string): Promise<string | null> {
  const seen = dataVersionSeen.get(service);
  if (seen && Date.now() - seen.readAt < DATA_VERSION_RECHECK_MS) return seen.version;
  const record = await cache.match(dataVersionKey(service)).catch(() => undefined);
  const stored = validDataVersion(record ? (await record.text().catch(() => "")).trim() : null);
  const version = seen?.version && (!stored || seen.version > stored) ? seen.version : stored;
  dataVersionSeen.set(service, {version, readAt: Date.now()});
  return version;
}

/** Records a data version an Origin answered from, when it is newer than any seen. */
async function noteDataVersion(cache: EdgeAnswerCache, service: string, version: string): Promise<void> {
  const newest = await newestDataVersion(cache, service);
  if (newest !== null && newest >= version) return;
  dataVersionSeen.set(service, {version, readAt: Date.now()});
  await cache.put(dataVersionKey(service), new Response(version, {headers: {
    "Content-Type": "text/plain", "Cache-Control": "public, max-age=172800",
  }})).catch(() => {});
}

/** Test hook: forget the data versions seen. */
export function resetDataVersions(): void {
  dataVersionSeen.clear();
}
/** A fallback answer is kept at the edge at most this long (seconds). */
export const FALLBACK_EDGE_TTL = 60;
/** A server may shorten an answer's edge lifetime with this header (seconds):
 * an upper bound on the configured lifetime, and 0 keeps nothing. */
export const EDGE_TTL_HEADER = "X-1102tools-Edge-Ttl";
/** "current" or "previous": which of the Worker's accepted releases the Origin answered on. */
export const ORIGIN_RELEASE_HEADER = "X-1102tools-Origin-Release";
/** Tools that report freshness or status (get_data_status, awards_last_updated,
 * get_latest_date, detect_latest_year, get_access_status) are kept at the edge
 * at most this long: the edge key follows the release, not the Origin's data,
 * so a longer lifetime would report a refresh late. */
export const FRESHNESS_EDGE_TTL = 60;
export const FRESHNESS_TOOL = /(?:^|_)(?:status|last_updated|latest_date|latest_year)$/;

/** Edge L1 answer cache for Origin-backed MCP Workers (Cloudflare caches.default).
 * Caches successful JSON-RPC tools/call results under a SHA-256 fingerprint of
 * (service, release, protocolVariant[:variant], tool, canonical args), never storing
 * queries or user IDs. Cache misses pass through to the Origin (L2) and populate the edge on success. */
export async function withEdgeCache(
  body: ArrayBuffer | null,
  options: EdgeCacheOptions,
  fetchOrigin: () => Promise<Response>,
): Promise<Response> {
  if (!body || !body.byteLength) return fetchOrigin();
  let message: unknown;
  try {
    message = JSON.parse(new TextDecoder().decode(body));
  } catch {
    return fetchOrigin();
  }
  const protocolVersion = options.request?.headers.get("MCP-Protocol-Version") ?? null;
  const protocolVariant = protocolVersion === LISTEN_VERSION ? LISTEN_VERSION : "handshake";
  if (options.request) {
    const accept = options.request.headers.get("Accept");
    if (accept && !/\bapplication\/json\b|\*\/\*/i.test(accept)) {
      return fetchOrigin();
    }
  }
  if (
    !isObject(message)
    || message.jsonrpc !== "2.0"
    || message.method !== "tools/call"
    || message.id === undefined
    || message.id === null
    || typeof message.id === "boolean"
    || (typeof message.id !== "string" && (typeof message.id !== "number" || !Number.isSafeInteger(message.id)))
  ) {
    return fetchOrigin();
  }
  const params = message.params;
  if (!isObject(params) || typeof params.name !== "string") return fetchOrigin();
  const name = params.name;
  // For MCP 2026-07-28, bypass edge cache if mcp-method / mcp-name headers are missing
  // or mismatched so the origin can return the spec-required -32020 HEADER_MISMATCH error.
  if (protocolVariant === LISTEN_VERSION && options.request) {
    if (
      options.request.headers.get("mcp-method") !== "tools/call"
      || decodeMcpHeader(options.request.headers.get("mcp-name")) !== name
    ) {
      return fetchOrigin();
    }
  }
  let seconds = typeof options.ttl === "number"
    ? options.ttl
    : (Object.hasOwn(options.ttl, name) ? options.ttl[name] : (options.defaultTtl ?? 0));
  if (!seconds || seconds <= 0) return fetchOrigin();
  if (FRESHNESS_TOOL.test(name)) seconds = Math.min(seconds, FRESHNESS_EDGE_TTL);

  const cache = options.cache ?? (globalThis as {caches?: {default?: EdgeAnswerCache}}).caches?.default;
  if (!cache) return fetchOrigin();

  if (params.arguments !== undefined && params.arguments !== null && !isObject(params.arguments)) {
    return fetchOrigin();
  }
  const args = isObject(params.arguments) ? params.arguments : {};
  const combinedVariant = options.variant ? `${protocolVariant}:${options.variant}` : protocolVariant;
  const keyParts = [options.service, options.release ?? "", combinedVariant, name, stableJson(args)];
  const digest = await crypto.subtle.digest(
    "SHA-256",
    new TextEncoder().encode(JSON.stringify(keyParts)),
  );
  const hex = [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, "0")).join("");
  const key = new Request(`https://answer-cache.${options.service}.1102tools.com/${hex}`);

  let hit = await cache.match(key).catch(() => undefined);
  const storedVersion = hit ? validDataVersion(hit.headers.get(DATA_VERSION_HEADER)) : null;
  if (hit && storedVersion !== null) {
    // Read from data a newer copy has replaced: answer it afresh.
    const newest = await newestDataVersion(cache, options.service);
    if (newest !== null && storedVersion < newest) {
      await hit.body?.cancel();
      hit = undefined;
    }
  }
  const cachedResult = hit && await hit.json().catch(() => undefined);
  if (hit && cachedResult !== undefined) {
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
      "X-1102tools-Cache": "hit",
      "X-1102tools-Backend": "edge-cache",
    };
    // Where the stored answer came from, kept with the entry.
    for (const name of PROVENANCE_HEADERS) {
      const value = hit.headers.get(name);
      if (value) headers[name] = value;
    }
    return new Response(JSON.stringify({jsonrpc: "2.0", id: message.id, result: cachedResult}), {status: 200, headers});
  }

  const response = await fetchOrigin();
  if (response.headers.has(TURNED_AWAY_HEADER) || response.status === 429) return response;
  const headers = new Headers(response.headers);
  headers.set("X-1102tools-Cache", "miss");
  if (!response.body || response.status !== 200) {
    return new Response(response.body, {status: response.status, statusText: response.statusText, headers});
  }
  const bounded = await readResponseBounded(response, headers);
  if (bounded.text === null) {
    return bounded.response;
  }
  const text = bounded.text;
  const parsed = rpcAnswer(text);
  const answeredVersion = validDataVersion(response.headers.get(DATA_VERSION_HEADER));
  if (answeredVersion !== null && response.headers.get("X-1102tools-Backend") === "origin"
    && response.headers.get(ORIGIN_RELEASE_HEADER) === null) {
    const noted = noteDataVersion(cache, options.service, answeredVersion);
    if (options.waitUntil) options.waitUntil(noted);
    else await noted;
  }
  const skipEdgeStore = response.headers.get("X-1102tools-No-Edge-Cache") === "1"
    || /program_activity_list_complete\\?":\s*false/.test(text)
    || /includes_sub_agencies\\?":\s*false/.test(text)
    || /lookups_failed\\?":\s*[1-9]\d*/.test(text)
    || /posted_comments_error\\?":\s*"/.test(text)
    // Nothing found is not kept: the data may arrive, and a wrong filter
    // should not be repeated back for an hour.
    || callResult(text).result === "empty";
  if (!skipEdgeStore && isObject(parsed) && isObject(parsed.result) && parsed.result.isError !== true && !isObject(parsed.error)) {
    let ttl = seconds;
    // An answer from the fallback (the container or the Worker's own
    // pass-through) is kept briefly, so the Origin's answer replaces it soon.
    const backend = response.headers.get("X-1102tools-Backend");
    if (backend === "container" || backend === "pass-through") ttl = Math.min(ttl, FALLBACK_EDGE_TTL);
    // The server's own limit is an upper bound; 0 (or under a second) keeps nothing.
    const header = response.headers.get(EDGE_TTL_HEADER);
    const limit = header === null || header.trim() === "" ? NaN : Number(header);
    if (Number.isFinite(limit) && limit >= 0) ttl = Math.min(ttl, Math.floor(limit));
    if (ttl >= 1) {
      const stored: Record<string, string> = {"Content-Type": "application/json", "Cache-Control": `public, max-age=${ttl}`};
      for (const name of PROVENANCE_HEADERS) {
        const value = name === "X-1102tools-Cached-From" ? backend : response.headers.get(name);
        if (value) stored[name] = value;
      }
      const put = cache.put(key, new Response(JSON.stringify(parsed.result), {headers: stored})).catch(() => {});
      if (options.waitUntil) {
        options.waitUntil(put);
      } else {
        await put;
      }
    }
  }
  return bounded.response;
}

/** Logs a tools/call with its result and hands back an answer with the same body. */
export async function logToolCall(
  service: string,
  body: ArrayBuffer | null,
  response: Response,
  started: number,
  userAgent: string | null,
  onRecord?: (record: ToolCallRecord) => void,
): Promise<Response> {
  const tool = toolName(body);
  if (tool === null) return response;
  const client = clientApp(userAgent);
  let outcome: CallResult = {result: "unknown", upstream: null};
  let answer = response;
  let wrong: ReturnType<typeof mistakeIn> = null;
  if (response.body && response.status === 200) {
    const bounded = await readResponseBounded(response);
    answer = bounded.response;
    if (bounded.text !== null) {
      outcome = callResult(bounded.text, upstreamStatus(response.headers));
      wrong = mistakeIn(bounded.text, outcome.result);
    }
  } else if (response.status >= 400) {
    outcome = {result: "tool_error", upstream: null};
  }
  const scope = response.headers.get("X-1102tools-Scope");
  const archiveYield = response.headers.get("X-1102tools-Archive-Yield");
  const archiveBackend = response.headers.get("X-1102tools-Archive-Backend");
  const edits = response.headers.get("X-1102tools-Edits") === "1";
  const rawParams = response.headers.get("X-1102tools-Params");
  const params = rawParams ? rawParams.split(",").filter(Boolean) : [];
  const rawAnswer = response.headers.get("X-1102tools-Answer");
  const answerPath = rawAnswer === "copy" || rawAnswer === "live" || rawAnswer === "removed" ? rawAnswer : null;
  // A notice that the tool was removed reads like a success; it is not one.
  if (answerPath === "removed" && response.status === 200) outcome = {result: "removed", upstream: null};
  // Edge hits and Worker-answered calls get their ID here; forwarded calls carry originFirst's.
  let rid = response.headers.get(REQUEST_ID_HEADER);
  if (!rid || !/^[0-9a-f]{8,64}$/.test(rid)) {
    rid = mintRequestId();
    if (answer === response) answer = new Response(response.body, response);
    answer.headers.set(REQUEST_ID_HEADER, rid);
  }
  const originMs = Number(response.headers.get("X-1102tools-Origin-Ms") ?? NaN);
  const serverMs = Number(response.headers.get("X-1102tools-Server-Ms") ?? NaN);
  const originCache = response.headers.get("X-1102tools-Origin-Cache");
  const cachedFrom = response.headers.get("X-1102tools-Cached-From");
  const backend = response.headers.get("X-1102tools-Backend");
  const releaseHeader = response.headers.get(ORIGIN_RELEASE_HEADER);
  const originRelease = releaseHeader === "previous" || releaseHeader === "mismatch" ? releaseHeader
    : backend === "origin" ? "current" : null;
  const record: ToolCallRecord = {
    event: "tool_call", rid, service, tool, client, ...(client === "other" ? {program: programName(userAgent)} : {}),
    backend, cache: response.headers.get("X-1102tools-Cache"),
    ...(scope ? {scope} : {}),
    ...(archiveYield ? {archive_yield: archiveYield} : {}),
    ...(archiveBackend === "origin" || archiveBackend === "d1" ? {archive_backend: archiveBackend} : {}),
    ...(edits ? {edits: true} : {}),
    ...(params.length ? {params} : {}),
    ...(answerPath ? {answer: answerPath} : {}),
    ...(Number.isFinite(originMs) ? {origin_ms: originMs} : {}),
    ...(Number.isFinite(serverMs) ? {server_ms: serverMs} : {}),
    ...(originCache === "hit" || originCache === "miss" ? {origin_cache: originCache} : {}),
    ...(cachedFrom ? {cached_from: cachedFrom} : {}),
    ...(originRelease ? {origin_release: originRelease} : {}),
    status: response.status, result: outcome.result, upstream: outcome.upstream,
    ...(wrong ? {mistake: wrong.mistake} : {}), ...(wrong?.setting ? {setting: wrong.setting} : {}),
    ms: Date.now() - started, meta: metaKeys(body),
  };
  const wall = response.headers.get(WALL_HEADER);
  if (wall) record.wall = wall as Wall;
  console.log(JSON.stringify(record));
  if (onRecord) {
    try {
      onRecord(record);
    } catch {
      // Metrics recording must never fail a tool response.
    }
  }
  return answer;
}

// Requests turned away before the server sees them; the container-backed
// Workers return these before logToolCall runs, so the wrapper skips them too.
const TURNED_AWAY = new Set([403, 413, 429]);
// A per-minute limit answer to a tools/call is a readable 200, so it carries this
// header instead; the call never reached the server and is not logged.
export const TURNED_AWAY_HEADER = "X-1102tools-Turned-Away";

/** Logs each tools/call a Worker answers itself (the D1 services), the same
 * way the container-backed Workers log the calls they forward. */
export function withToolCallLog<E, C = unknown>(
  service: string,
  handler: (request: Request, env: E, ctx?: C) => Promise<Response>,
  onRecord?: (record: ToolCallRecord, env: E) => void,
) {
  return async (request: Request, env: E, ctx?: C): Promise<Response> => {
    request = markOwnCall(request, env);
    if (request.method !== "POST") return handler(request, env, ctx);
    // The body is read once here and handed on; a tee'd clone would stall the
    // handler's cancel of an oversized body.
    const body = await readBounded(request);
    if (body === null) return tooLarge();
    const started = Date.now();
    const response = await handler(new Request(request, {body}), env, ctx);
    if (TURNED_AWAY.has(response.status) || response.headers.has(TURNED_AWAY_HEADER)) return response;
    return logToolCall(service, body, response, started, request.headers.get("User-Agent"), onRecord ? record => onRecord(record, env) : undefined);
  };
}

// --- Per-address request limits ---------------------------------------------
//
// REQUEST_LIMITER and AI_LIMITER are coarse flood guards: Cloudflare's
// per-location rate-limit bindings, with the limit set in each Worker's
// wrangler.jsonc (1200 a minute per address in the SAM.gov Worker). The
// per-person limits (120 a minute, PLATFORM_PER_MINUTE for an AI platform
// address) are the exact tallies below. AI platforms funnel all their users
// through a few addresses: every Claude user arrives from Anthropic's
// outbound range, every ChatGPT user from OpenAI's connector ranges. Calls
// from those published ranges use AI_LIMITER when the Worker has it, so one
// platform address isn't capped like one person. The ranges below come from
// the companies' own allowlists; refresh them with
// scripts/refresh_ai_platform_ranges.py. An address they miss keeps the
// normal limit.

export interface Limiter {
  limit(options: {key: string}): Promise<{success: boolean}>;
}

// BEGIN AI_PLATFORM_RANGES (scripts/refresh_ai_platform_ranges.py)
// Anthropic 160.79.104.0/21; OpenAI ChatGPT connectors (400 ranges), fetched 2026-12-21.
const AI_PLATFORM_RANGES = [
  "160.79.104.0/21", "3.12.200.18/32", "3.140.2.201/32", "3.227.175.240/32", "4.7.10.112/30", "4.7.11.196/30",
  "4.14.111.0/28", "4.17.25.128/29", "4.19.160.0/28", "4.38.166.228/30", "4.53.139.144/28", "4.151.71.176/28",
  "4.151.119.48/28", "4.184.61.192/28", "4.185.216.109/32", "4.189.118.208/28", "4.193.45.192/28", "4.197.64.0/28",
  "4.197.64.48/28", "4.197.115.112/28", "4.201.52.48/28", "4.201.58.144/28", "4.201.67.32/28", "4.201.102.32/28",
  "4.201.102.48/28", "4.201.102.96/28", "4.201.232.64/28", "4.205.27.128/28", "4.205.128.176/28", "4.218.24.64/28",
  "4.226.200.16/28", "4.226.226.32/28", "4.228.101.112/28", "4.232.94.208/28", "8.244.149.100/30", "9.129.0.0/16",
  "9.160.96.16/28", "9.160.107.48/28", "9.160.107.112/28", "9.160.128.16/28", "9.160.128.64/28", "9.205.8.48/28",
  "9.205.8.64/28", "9.205.93.224/28", "9.205.93.240/28", "9.205.94.0/28", "9.205.94.144/28", "9.205.128.32/28",
  "9.205.128.48/28", "9.234.96.192/28", "9.234.97.96/28", "12.12.47.194/32", "12.12.56.24/29", "12.12.56.32/29",
  "12.12.56.224/28", "12.12.56.240/28", "12.77.42.78/32", "12.79.34.30/32", "12.79.201.188/30", "12.79.202.152/30",
  "12.79.202.156/30", "12.79.202.228/30", "12.79.202.232/30", "12.79.225.144/30", "12.105.90.64/27", "12.108.172.96/28",
  "12.117.245.68/30", "12.129.184.64/26", "12.162.186.200/29", "13.65.138.112/28", "13.67.72.16/28", "13.71.2.208/28",
  "13.76.32.208/28", "13.76.116.80/28", "13.78.76.112/28", "13.83.237.176/28", "13.223.161.115/32", "13.237.176.161/32",
  "13.238.110.96/32", "15.168.252.168/32", "18.218.234.253/32", "20.15.237.208/28", "20.17.108.192/28", "20.24.18.144/28",
  "20.24.189.176/28", "20.41.226.160/28", "20.44.100.224/28", "20.45.178.144/28", "20.52.118.0/28", "20.55.229.144/28",
  "20.56.38.160/28", "20.57.199.192/28", "20.59.229.32/28", "20.63.221.64/28", "20.65.156.80/28", "20.65.170.144/28",
  "20.68.151.224/28", "20.70.48.32/28", "20.78.100.240/28", "20.78.130.48/28", "20.78.132.48/28", "20.78.197.96/28",
  "20.80.77.144/28", "20.83.39.160/28", "20.89.220.64/28", "20.98.18.80/28", "20.102.212.144/28", "20.118.254.192/28",
  "20.118.254.208/28", "20.118.254.224/28", "20.118.254.240/28", "20.125.40.252/32", "20.125.112.224/28", "20.165.109.32/28",
  "20.168.7.192/28", "20.169.78.48/28", "20.169.78.64/28", "20.169.86.224/28", "20.169.118.16/28", "20.170.184.16/28",
  "20.170.184.32/28", "20.170.184.48/28", "20.170.184.64/28", "20.170.184.80/28", "20.171.137.175/32", "20.172.29.32/28",
  "20.189.206.112/28", "20.192.5.176/28", "20.194.1.0/28", "20.195.206.224/28", "20.196.92.176/28", "20.196.213.160/28",
  "20.197.251.144/28", "20.199.243.192/28", "20.203.190.208/28", "20.204.112.64/28", "20.206.101.192/28", "20.206.103.80/28",
  "20.208.196.80/28", "20.212.62.208/28", "20.215.187.208/28", "20.215.219.208/28", "20.218.31.128/28", "20.218.47.192/28",
  "20.218.47.208/28", "20.218.47.224/28", "20.218.47.240/28", "20.219.29.208/28", "20.219.30.112/28", "20.219.161.192/28",
  "20.219.184.96/28", "20.221.78.80/28", "20.222.28.96/28", "20.222.59.224/28", "20.226.108.176/28", "20.227.140.32/28",
  "20.228.106.176/28", "20.235.87.224/28", "20.235.167.48/28", "20.241.32.36/32", "20.249.63.208/28", "20.250.136.64/28",
  "20.254.201.208/28", "23.98.186.64/28", "23.98.186.96/28", "23.101.217.176/28", "23.102.141.32/28", "24.82.185.0/29",
  "35.85.104.4/32", "35.164.6.66/32", "35.164.191.49/32", "40.67.164.144/28", "40.74.202.80/28", "40.88.27.77/32",
  "40.119.36.240/28", "40.122.118.93/32", "40.122.118.119/32", "40.122.118.202/32", "40.124.155.160/28", "40.124.161.0/28",
  "40.124.164.32/28", "40.124.218.208/28", "40.124.218.224/28", "40.124.227.208/28", "40.124.234.176/28", "40.124.249.160/28",
  "40.124.249.176/28", "43.202.230.227/32", "44.221.134.118/32", "44.249.227.138/32", "45.147.211.96/29", "48.210.238.0/28",
  "48.215.128.176/28", "48.215.128.192/28", "48.218.181.198/32", "48.221.40.176/28", "48.221.184.80/28", "48.221.184.96/28",
  "50.145.17.208/30", "50.145.17.212/30", "50.145.17.216/29", "50.145.17.224/29", "50.151.105.128/30", "50.151.105.136/29",
  "50.213.205.80/29", "50.235.235.72/29", "51.57.0.96/28", "51.57.158.112/28", "51.57.158.128/28", "51.57.158.144/28",
  "51.57.163.16/28", "51.57.163.32/28", "51.59.24.64/28", "51.59.24.80/28", "51.59.48.80/28", "51.107.73.176/28",
  "51.142.84.16/28", "52.2.184.223/32", "52.6.94.121/32", "52.17.188.55/32", "52.43.161.225/32", "52.119.123.85/32",
  "52.141.1.0/28", "52.141.1.208/28", "52.141.20.16/28", "52.147.52.144/28", "52.148.4.16/28", "52.148.129.32/28",
  "52.165.212.48/28", "52.172.129.160/28", "52.173.221.16/28", "52.173.234.16/28", "52.173.234.80/28", "52.173.235.0/28",
  "52.176.139.64/28", "52.190.137.16/28", "52.190.137.144/28", "52.190.139.48/28", "52.190.142.64/28", "52.190.251.112/28",
  "52.208.217.159/32", "52.231.30.48/28", "52.231.39.144/28", "52.242.132.224/28", "52.242.132.240/28", "52.248.46.224/28",
  "52.253.140.64/28", "52.255.109.80/28", "52.255.109.96/28", "52.255.109.144/28", "52.255.111.0/28", "54.146.117.34/32",
  "54.180.197.31/32", "54.186.130.118/32", "54.204.77.0/32", "54.227.131.66/32", "56.155.71.179/32", "57.133.92.112/31",
  "57.153.213.64/28", "57.154.174.112/28", "57.154.187.32/28", "61.105.58.228/30", "62.96.221.184/29", "64.71.12.112/28",
  "64.124.21.196/32", "64.124.191.96/28", "66.193.99.66/32", "67.207.103.240/28", "68.154.28.96/28", "68.220.57.64/28",
  "68.221.77.176/28", "68.221.180.96/28", "70.153.32.16/28", "70.153.32.32/28", "70.156.152.96/28", "74.7.35.48/28",
  "74.7.35.112/28", "74.7.36.64/28", "74.7.36.80/28", "74.7.36.96/28", "74.7.36.128/28", "74.7.36.144/28",
  "74.7.36.224/28", "74.7.104.240/28", "74.7.108.96/28", "74.152.51.224/28", "74.152.65.144/28", "74.152.67.176/28",
  "74.159.8.16/28", "74.159.51.96/28", "74.159.127.128/28", "74.161.200.96/28", "74.224.217.64/28", "74.226.253.160/28",
  "74.248.37.160/28", "76.77.188.112/29", "77.75.96.48/29", "79.244.198.212/30", "80.169.53.32/28", "85.211.128.16/28",
  "85.211.128.32/28", "98.87.72.221/32", "100.31.168.162/32", "100.60.156.189/32", "104.44.128.240/28", "104.192.219.204/30",
  "104.208.184.192/28", "104.210.139.192/28", "104.210.139.224/28", "104.210.140.16/28", "108.179.20.6/31", "112.220.228.112/29",
  "115.42.241.224/29", "128.177.85.168/30", "128.177.174.162/32", "130.33.24.99/32", "132.196.82.48/28", "134.33.102.192/28",
  "134.138.52.16/28", "134.138.52.64/28", "134.138.57.64/28", "134.138.57.80/28", "134.149.233.80/28", "135.13.64.240/28",
  "135.116.84.112/28", "135.116.136.160/28", "135.119.98.112/28", "135.220.73.208/28", "135.220.208.92/32", "135.233.181.16/28",
  "135.234.27.89/32", "135.237.133.48/28", "137.135.191.176/28", "145.132.136.96/28", "148.76.185.192/27", "148.109.10.28/30",
  "148.109.36.240/28", "149.97.160.16/28", "152.44.170.32/29", "158.158.7.32/28", "158.158.103.32/28", "159.180.234.92/30",
  "172.132.67.96/28", "172.134.248.0/28", "172.134.248.16/28", "172.162.248.64/28", "172.167.32.228/32", "172.167.161.96/32",
  "172.170.1.80/28", "172.170.225.0/28", "172.170.241.80/28", "172.171.234.186/32", "172.172.206.48/28", "172.175.152.224/28",
  "172.177.53.240/28", "172.183.143.224/28", "172.191.70.179/32", "172.191.238.68/32", "172.192.112.208/28", "172.197.163.32/28",
  "172.197.202.176/28", "172.198.52.224/28", "172.198.52.240/28", "172.198.58.176/28", "172.198.79.112/28", "172.199.137.80/28",
  "172.202.52.96/28", "172.204.18.48/28", "172.204.29.176/28", "172.204.29.192/28", "172.204.96.80/28", "172.206.38.240/28",
  "172.207.1.32/28", "172.212.231.96/28", "172.212.231.112/28", "172.215.215.32/28", "173.195.76.0/26", "180.222.194.124/30",
  "184.73.124.134/32", "191.232.238.96/28", "191.234.167.144/28", "191.237.249.64/28", "194.46.223.16/28", "195.171.64.176/28",
  "199.47.142.0/23", "199.241.201.152/29", "203.125.229.136/29", "203.149.223.128/29", "208.52.97.112/29", "208.69.43.136/29",
  "208.80.35.32/27", "208.184.8.84/30", "208.184.8.104/29", "209.247.142.56/30", "209.247.151.176/28", "209.249.37.128/26",
  "209.249.246.178/31", "213.122.44.84/31", "216.64.170.234/32", "217.111.182.45/32", "217.111.242.24/29",
];
// END AI_PLATFORM_RANGES

function ipv4(address: string): number | null {
  const parts = address.split(".");
  if (parts.length !== 4) return null;
  let value = 0;
  for (const part of parts) {
    if (!/^\d{1,3}$/.test(part) || Number(part) > 255) return null;
    value = value * 256 + Number(part);
  }
  return value;
}

function parseRange(range: string): readonly [number, number] | null {
  const [base, bits] = range.split("/");
  const value = ipv4(base);
  const width = Number(bits);
  if (value === null || !Number.isInteger(width) || width < 8 || width > 32) return null;
  const size = 2 ** (32 - width);
  const start = Math.floor(value / size) * size;
  return [start, start + size] as const;
}

const PARSED_RANGES = AI_PLATFORM_RANGES.map(range => parseRange(range)!);

// OpenAI's published ChatGPT connector list, read live so new ranges count without
// a redeploy. Cloudflare caches the download for a day; any failure, or a list that
// looks wrong (under 50 ranges), keeps the built-in ranges above and logs an
// "ai_ranges_refresh_failed" event with the reason (it used to be swallowed, so a
// built-in list two months old, 283 ranges against 400 live, went unnoticed).
export const OPENAI_RANGES_URL = "https://openai.com/chatgpt-connectors.json";
const DAY_MS = 24 * 60 * 60 * 1000;
const RETRY_MS = 60 * 60 * 1000;
let liveRanges: (readonly [number, number])[] = [];
let nextRefresh = 0;
let refreshing: Promise<void> | null = null;

function rangesRefreshFailed(reason: string, detail: Record<string, unknown> = {}): void {
  console.log(JSON.stringify({event: "ai_ranges_refresh_failed", reason, built_in: AI_PLATFORM_RANGES.length,
    live_kept: liveRanges.length, ...detail}));
}

async function refreshLiveRanges(): Promise<void> {
  nextRefresh = Date.now() + RETRY_MS;
  try {
    const response = await fetch(OPENAI_RANGES_URL, {
      headers: {"User-Agent": "1102tools-edge (+https://1102tools.com)"},
      signal: AbortSignal.timeout(1500),
      cf: {cacheTtl: 86400, cacheEverything: true},
    } as RequestInit);
    if (!response.ok) return rangesRefreshFailed("http_status", {status: response.status});
    const data = await response.json() as {prefixes?: {ipv4Prefix?: unknown}[]};
    const parsed = (data.prefixes ?? []).flatMap(p => typeof p.ipv4Prefix === "string" ? [parseRange(p.ipv4Prefix)] : [])
      .filter((r): r is readonly [number, number] => r !== null);
    if (parsed.length >= 50) {
      liveRanges = parsed;
      nextRefresh = Date.now() + DAY_MS;
    } else {
      rangesRefreshFailed("short_list", {ranges: parsed.length});
    }
  } catch (error) {
    rangesRefreshFailed("error", {error: error instanceof Error ? error.name : typeof error});
  }
}

/** Test hook: forget the live list. */
export function resetLiveRanges(): void {
  liveRanges = [];
  nextRefresh = 0;
  refreshing = null;
}

/** True for a built-in range, or one in OpenAI's live connector list.
 * When `waitUntil` is supplied, stale/cold refreshes run in the background so
 * requests never block waiting on openai.com. */
export async function isAiPlatformLive(address: string, waitUntil?: (p: Promise<unknown>) => void): Promise<boolean> {
  if (isAiPlatform(address)) return true;
  const value = ipv4(address);
  if (value === null) return false;
  if (Date.now() >= nextRefresh) {
    refreshing ??= refreshLiveRanges().finally(() => { refreshing = null; });
    if (waitUntil) {
      waitUntil(refreshing);
    } else {
      await refreshing;
    }
  }
  return liveRanges.some(([start, end]) => value >= start && value < end);
}

/** True for an IPv4 address inside a published Anthropic or OpenAI range. */
export function isAiPlatform(address: string): boolean {
  const value = ipv4(address);
  return value !== null && PARSED_RANGES.some(([start, end]) => value >= start && value < end);
}

// ChatGPT attaches an anonymized per-user ID (_meta["openai/subject"]) to each
// tool call, which OpenAI documents for rate limiting. A call from a platform
// address that carries one also counts against REQUEST_LIMITER under a SHA-256
// of that ID, so one ChatGPT user gets the same limit as one address. The ID is
// trusted only from the published platform ranges: anyone else could invent a
// new one per call. It is hashed here and never logged or stored.
const MAX_SUBJECT_LENGTH = 256;
const USER_LIMITED = new WeakSet<Request>();

async function sha256(text: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, "0")).join("");
}

/** For a tools/call, its ChatGPT user ID (null when it has none); null for anything else. */
async function toolCall(request: Request): Promise<{subject: string | null} | null> {
  if (request.method !== "POST") return null;
  if (request.bodyUsed) return null;
  // An oversized body is turned away later; reading a clone of it here would
  // stall the handler's cancel of the original.
  if (Number(request.headers.get("Content-Length") ?? "0") > MAX_BODY_BYTES) return null;
  let clone: Request;
  try {
    clone = request.clone() as Request;
  } catch {
    return null;
  }
  const body = await readBounded(clone).catch(() => null);
  return toolCallIn(body);
}

/** A SHA-256 of the tools/call's ChatGPT user ID, or null when there is none. */
export async function chatgptUser(request: Request): Promise<string | null> {
  const subject = (await toolCall(request))?.subject;
  return subject ? sha256(subject) : null;
}

// --- Exact per-minute tallies -------------------------------------------------
//
// Cloudflare's rate-limit binding counts separately on each of its machines,
// so a burst spread across them rarely trips it (Oct 27: 64 calls a minute
// passed a 20 cap). Tool calls are therefore also counted in one place: a
// RateCounter Durable Object (deploy/shared/rate-counter.ts) holds the
// current minute's tallies in memory, split across COUNTER_SHARDS objects by
// a hash of the caller. Keys are SHA-256 hashes, never addresses or IDs, and
// every tally is dropped when the minute ends. Only tools/call is counted, so
// the Durable Object bill follows real tool use. If the counter can't be
// reached the call is allowed: a counting problem never blocks anyone.

export const PLATFORM_PER_MINUTE = 600;
const COUNTER_SHARDS = 32;

export interface CounterNamespace {
  idFromName(name: string): unknown;
  get(id: unknown): {fetch(input: string, init?: RequestInit): Promise<Response>};
}

/** How long a tool call over its per-person or per-address limit waits in line
 * for its turn before it is turned away. A burst becomes a short wait; only a
 * caller who keeps going well past the limit is refused. */
export const LINE_WAIT_MS = 30_000;
/** Same name as WAIT_HEADER in rate-counter.ts: how long the counter says to hold the call. */
const WAIT_HEADER = "X-Wait-Ms";

/** Counts one hit for `key` (a SHA-256 hex hash) in the current minute.
 * True while within `limit`, false past it, null when the counter can't be
 * reached, so each caller picks its own fallback. With `maxWaitMs`, a call
 * over the limit waits in line (up to that long) for its turn and then
 * returns true; only a longer wait returns false. */
export async function exactCount(counter: CounterNamespace, key: string, limit: number, maxWaitMs = 0): Promise<boolean | null> {
  let wait = 0;
  try {
    const shard = parseInt(key.slice(-6), 16) % COUNTER_SHARDS;
    const stub = counter.get(counter.idFromName(`minute-${shard}`));
    const response = await stub.fetch("https://rate-counter/hit", {method: "POST",
      body: JSON.stringify(maxWaitMs > 0 ? {key, limit, wait: maxWaitMs} : {key, limit})});
    if (response.status === 429) return false;
    if (response.status >= 400) throw new Error(`rate counter ${response.status}`);
    wait = Math.min(maxWaitMs, Number(response.headers.get(WAIT_HEADER)) || 0);
  } catch {
    console.log(JSON.stringify({event: "rate_counter_unavailable"}));
    return null;
  }
  if (wait > 0) {
    // Counts only: how long, never who.
    console.log(JSON.stringify({event: "waited_in_line", wall: "person", ms: wait}));
    await sleep(wait);
  }
  return true;
}

async function exactHit(counter: CounterNamespace, key: string, limit: number): Promise<boolean> {
  return (await exactCount(counter, key, limit, LINE_WAIT_MS)) ?? true;
}

/** Per-colo rate limit (free REQUEST_LIMITER / AI_LIMITER, plus per-ChatGPT-user).
 * Run this before checking L1 caches so cache hits never pay a RATE_COUNTER DO round-trip.
 * Pass `body` when the caller has already read `request.body` (e.g. via `readBounded`). */
export async function withinLocalLimit(
  request: Request,
  env: {REQUEST_LIMITER: Limiter; AI_LIMITER?: Limiter},
  waitUntil?: (p: Promise<unknown>) => void,
  body?: ArrayBuffer | null,
): Promise<boolean> {
  const key = request.headers.get("CF-Connecting-IP") || "unknown";
  const platform = Boolean(env.AI_LIMITER) && await isAiPlatformLive(key, waitUntil);
  const limiter = platform ? env.AI_LIMITER! : env.REQUEST_LIMITER;
  if (!(await limiter.limit({key})).success) return false;
  if (!platform) return true;
  const call = body !== undefined ? toolCallIn(body) : await toolCall(request);
  const user = call?.subject ? await sha256(call.subject) : null;
  if (user !== null && !(await env.REQUEST_LIMITER.limit({key: `chatgpt-user:${user}`})).success) {
    USER_LIMITED.add(request);
    return false;
  }
  return true;
}

/** Exact per-minute tool-call tally via RATE_COUNTER DO.
 * Call this only on L1 cache misses (or uncacheable calls) so cache hits skip the DO RPC.
 * `platformPerMinute` is the tally for a Claude or ChatGPT server address whose call carries no user ID. */
export async function withinExactLimit(
  request: Request,
  body: ArrayBuffer | null,
  env: {AI_LIMITER?: Limiter; RATE_COUNTER?: CounterNamespace},
  perMinute: number,
  waitUntil?: (p: Promise<unknown>) => void,
  platformPerMinute = PLATFORM_PER_MINUTE,
): Promise<boolean> {
  if (!env.RATE_COUNTER || !perMinute) return true;
  const call = toolCallIn(body);
  if (!call) return true;
  const key = request.headers.get("CF-Connecting-IP") || "unknown";
  const platform = Boolean(env.AI_LIMITER) && await isAiPlatformLive(key, waitUntil);
  const user = platform && call.subject ? await sha256(call.subject) : null;
  const within = user !== null
    ? await exactHit(env.RATE_COUNTER, await sha256(`user:${user}`), perMinute)
    : await exactHit(env.RATE_COUNTER, await sha256(`address:${key}`), platform ? platformPerMinute : perMinute);
  if (!within && user !== null) USER_LIMITED.add(request);
  return within;
}

/** Whether this request is within its address's per-minute limit and, for a
 * ChatGPT tool call, its user's. With RATE_COUNTER and `perMinute`, tool calls
 * are also counted exactly: per ChatGPT user, per Anthropic or OpenAI address
 * (PLATFORM_PER_MINUTE) for platform calls without a user ID, otherwise per
 * address at `perMinute`. */
export async function withinLimit(
  request: Request,
  env: {REQUEST_LIMITER: Limiter; AI_LIMITER?: Limiter; RATE_COUNTER?: CounterNamespace},
  perMinute?: number,
  waitUntil?: (p: Promise<unknown>) => void,
): Promise<boolean> {
  const key = request.headers.get("CF-Connecting-IP") || "unknown";
  const platform = Boolean(env.AI_LIMITER) && await isAiPlatformLive(key, waitUntil);
  const limiter = platform ? env.AI_LIMITER! : env.REQUEST_LIMITER;
  if (!(await limiter.limit({key})).success) return false;
  const counting = Boolean(env.RATE_COUNTER && perMinute);
  const call = platform || counting ? await toolCall(request) : null;
  const user = platform && call?.subject ? await sha256(call.subject) : null;
  if (user !== null && !(await env.REQUEST_LIMITER.limit({key: `chatgpt-user:${user}`})).success) {
    USER_LIMITED.add(request);
    return false;
  }
  if (!call || !counting) return true;
  const within = user !== null
    ? await exactHit(env.RATE_COUNTER!, await sha256(`user:${user}`), perMinute!)
    : await exactHit(env.RATE_COUNTER!, await sha256(`address:${key}`), platform ? PLATFORM_PER_MINUTE : perMinute!);
  if (!within && user !== null) USER_LIMITED.add(request);
  return within;
}

const WAIT = "Wait 60 seconds, then try again.";
const LOCAL_INSTALL = "For no shared limit, install it locally: https://1102tools.com/#local-or-hosted";
/** Servers with no local version: their messages don't point to one. */
const HOSTED_ONLY = new Set(["Grants.gov"]);
/** Servers whose limit messages give no number, only the page that has them all. */
const LIMITS_BY_LINK = new Set(["Grants.gov"]);
const LIMITS_PAGE = "The limits are at https://1102tools.com/limits";
/** What follows "try again" for this server: where to install it locally, when it can be. */
const afterWait = (service: string) => HOSTED_ONLY.has(service) ? WAIT : `${WAIT} ${LOCAL_INSTALL}`;

/** A message the AI can relay: a tool call gets a readable tool error, anything else a JSON-RPC error. */
function explain(rpc: {id: unknown; method: string}, message: string, status: number, extra: Record<string, string> = {}): Response {
  const headers = {"Content-Type": "application/json", "Retry-After": "60", ...extra};
  if (rpc.method === "tools/call" && rpc.id !== null) {
    return new Response(JSON.stringify({jsonrpc: "2.0", id: rpc.id, result: {content: [{type: "text", text: message}], isError: true}}), {status: 200, headers});
  }
  return new Response(JSON.stringify({jsonrpc: "2.0", id: rpc.id, error: {code: -32000, message}}), {status, headers});
}

/** The JSON-RPC id and method of a small request body, when it has them. */
function rpcOf(text: string | null): {id: unknown; method: string} {
  try {
    const body = JSON.parse(text ?? "") as {id?: unknown; method?: unknown};
    if (body && typeof body === "object" && !Array.isArray(body)) {
      return {id: body.id ?? null, method: typeof body.method === "string" ? body.method : ""};
    }
  } catch {}
  return {id: null, method: ""};
}

// A Worker that answers most calls from D1 and sends the rest to the Origin
// (eCFR) also counts the calls it sends on, under keys of their own and a
// tighter limit: the Origin's calls to the government are what a busy caller
// could use up for everyone. Claude's and ChatGPT's own addresses keep only
// PLATFORM_PER_MINUTE; a ChatGPT user is counted by ID, as in withinLimit.

/** The tools/call in a body the Worker has already read: its ChatGPT user ID, or null. */
function toolCallIn(body: ArrayBuffer | null): {subject: string | null} | null {
  if (!body?.byteLength) return null;
  let message: unknown;
  try {
    message = JSON.parse(new TextDecoder().decode(body));
  } catch {
    return null;
  }
  if (!isObject(message) || message.method !== "tools/call" || !isObject(message.params)) return null;
  const meta = message.params._meta;
  const subject = isObject(meta) ? meta["openai/subject"] : undefined;
  return {subject: typeof subject === "string" && subject && subject.length <= MAX_SUBJECT_LENGTH ? subject : null};
}

/** Whether a tool call the Worker is about to send to the Origin is within `perMinute` for its caller.
 * `platformPerMinute` counts a Claude or ChatGPT server address whose call carries no user ID; without it, not counted. */
export async function withinOriginLimit(
  request: Request,
  body: ArrayBuffer | null,
  env: {AI_LIMITER?: Limiter; RATE_COUNTER?: CounterNamespace},
  perMinute: number,
  waitUntil?: (p: Promise<unknown>) => void,
  platformPerMinute?: number,
): Promise<boolean> {
  const call = toolCallIn(body);
  if (!env.RATE_COUNTER || !call) return true;
  const key = request.headers.get("CF-Connecting-IP") || "unknown";
  const platform = Boolean(env.AI_LIMITER) && await isAiPlatformLive(key, waitUntil);
  if (platform && !call.subject && platformPerMinute === undefined) return true;
  if (!platform || !call.subject) return exactHit(env.RATE_COUNTER, await sha256(`origin-address:${key}`), platform ? platformPerMinute! : perMinute);
  const within = await exactHit(env.RATE_COUNTER, await sha256(`origin-user:${await sha256(call.subject!)}`), perMinute);
  if (!within) USER_LIMITED.add(request);
  return within;
}

/** The answer for a call over withinOriginLimit; `what` names the calls that limit covers. */
export function originLimited(request: Request, body: ArrayBuffer | null, service: string, perMinute: number, what: string): Response {
  const who = USER_LIMITED.has(request) ? "per person" : "from your connection";
  const message = `You've reached the hosted ${service} limit of ${perMinute} calls per minute ${who} for ${what}. ${afterWait(service)}`;
  logTurnedAway(service, "person", body, request.headers.get("User-Agent"));
  return explain(rpcOf(body ? new TextDecoder().decode(body) : null), message, 429, {[TURNED_AWAY_HEADER]: "1", [WALL_HEADER]: "person"});
}

/** rateLimited's message for a server in LIMITS_BY_LINK. */
const limitByLink = (service: string, wall: Wall, user: boolean) => (wall === "platform"
  ? `The hosted ${service} limit on calls per minute from a shared connection has been reached.`
  : `You've reached the hosted ${service} limit on calls per minute ${user ? "per person" : "from your connection"}.`) + ` ${afterWait(service)} ${LIMITS_PAGE}`;

/** The answer for a request over its address's per-minute limit. */
export async function rateLimited(
  request: Request,
  service: string,
  perMinute: number,
  waitUntil?: (p: Promise<unknown>) => void,
  body?: ArrayBuffer | null,
): Promise<Response> {
  const key = request.headers.get("CF-Connecting-IP") || "unknown";
  // ChatGPT users are counted one by one; other addresses are one connection;
  // an AI platform's address carries many people, so it just reads as busy.
  const wall: Wall = USER_LIMITED.has(request) ? "person" : await isAiPlatformLive(key, waitUntil) ? "platform" : "person";
  const message = LIMITS_BY_LINK.has(service)
    ? limitByLink(service, wall, USER_LIMITED.has(request))
    : USER_LIMITED.has(request)
    ? `You've reached the hosted ${service} limit of ${perMinute} calls per minute per person. ${afterWait(service)}`
    : wall === "platform"
    ? busyMessage(service)
    : `You've reached the hosted ${service} limit of ${perMinute} calls per minute from your connection. ${afterWait(service)}`;
  // Only small bodies are read; when the caller already read the body, reuse it.
  let text: string | null = null;
  if (body !== undefined) {
    text = body ? new TextDecoder().decode(body) : null;
  } else if (!request.bodyUsed) {
    const contentLength = Number(request.headers.get("Content-Length") ?? "0");
    if (!Number.isFinite(contentLength) || contentLength <= MAX_BODY_BYTES) {
      let clone: Request | null = null;
      try {
        clone = request.clone() as Request;
      } catch {
        clone = null;
      }
      if (clone) {
        const raw = await readBounded(clone).catch(() => null);
        text = raw ? new TextDecoder().decode(raw) : null;
      }
    }
  }
  logTurnedAway(service, wall, text === null ? null : new TextEncoder().encode(text).buffer as ArrayBuffer, request.headers.get("User-Agent"));
  return explain(rpcOf(text), message, 429, {[TURNED_AWAY_HEADER]: "1", [WALL_HEADER]: wall});
}

const busyMessage = (service: string) => `The hosted ${service} server is busy right now. ${afterWait(service)}`;

/** The readable answer when the hosted server itself is down, after its retry. */
export function explainUnavailable(body: ArrayBuffer | null, service: string): Response {
  const text = body ? new TextDecoder().decode(body) : null;
  return explain(rpcOf(text), `The hosted ${service} server is temporarily unavailable. ${afterWait(service)}`, 503, {[WALL_HEADER]: "down"});
}

/** A backend's "busy" (429), queue deadline (504) or container failure (plain-text
 * 500/503 after its retry), reworded so the AI can relay it. */
export function explainCapacity(response: Response, body: ArrayBuffer | null, service: string): Response {
  if (isContainerFailure(response)) {
    response.body?.cancel();
    return explainUnavailable(body, service);
  }
  if (response.status !== 429 && response.status !== 504) return response;
  response.body?.cancel();
  const text = body ? new TextDecoder().decode(body) : null;
  return explain(rpcOf(text), busyMessage(service), response.status, {[WALL_HEADER]: "busy"});
}

// --- Failover pace ---------------------------------------------------------
//
// Normally USAspending, eCFR and Acquisition.gov answer through the origin
// server, which serves most calls from its own copies, so the government sites
// see little traffic. When the origin server is down (or its address is
// refused), the Worker falls back to a pass-through: the container or the
// Worker itself asks the government site directly, from Cloudflare's shared
// addresses. Those calls are paced for all users together: FAILOVER_PER_MINUTE
// a minute per service with FAILOVER_BURST at once (Worker vars; defaults set
// by each Worker), a call past the pace waiting up to FAILOVER_WAIT_MS for its
// turn before it is turned away (wall "failover"). The count lives in one
// RateCounter object named "failover" (rate-counter.ts FailoverBudget), so it
// is one count across every Cloudflare location, unlike the rate-limit
// bindings, which count per location. Only a call that is about to go to the
// government takes a turn: edge-cache hits, answers the origin server gave and
// errors answered before any upstream call never reach it, so normal
// operation pays nothing. When the government answers a pass-through call with
// a 429 or a 403 block, the service cools down (FAILOVER_COOLDOWN_SECONDS, or
// the site's Retry-After; FAILOVER_BLOCK_SECONDS after a 403) and answers in
// plain words instead of asking again (wall "source").

/** Longest a pass-through call waits for its turn before it is turned away. */
export const FAILOVER_WAIT_MS = 10_000;
/** Cooldown after a 429 that names no Retry-After (seconds). */
export const FAILOVER_COOLDOWN_SECONDS = 60;
/** Cooldown after a 403 block (seconds). */
export const FAILOVER_BLOCK_SECONDS = 120;
/** Longest cooldown a Retry-After can ask for (seconds). */
export const FAILOVER_MAX_COOLDOWN_SECONDS = 600;
/** Same name as FAILOVER_REASON_HEADER in rate-counter.ts. */
const FAILOVER_REASON_HEADER = "X-Failover-Reason";

/** One service's pass-through pace. `label` names the service in messages and
 * logs ("USAspending"); `site` names the government site ("acquisition.gov"). */
export interface FailoverPace {
  label: string;
  site: string;
  perMinute: number;
  burst: number;
}

/** A turned-away pass-through call: over the pace, or the site's cooldown is running. */
export interface FailoverRefusal {
  reason: "failover" | "source";
  retryAfter: number;
}

function positiveWhole(value: unknown, fallback: number): number {
  const n = typeof value === "number" ? value : typeof value === "string" && value.trim() !== "" ? Number(value) : NaN;
  return Number.isSafeInteger(n) && n > 0 ? n : fallback;
}

/** A service's pace: FAILOVER_PER_MINUTE and FAILOVER_BURST from the Worker's vars, else `defaults`. */
export function failoverPace(
  env: object,
  label: string,
  site: string,
  defaults: {perMinute: number; burst: number},
): FailoverPace {
  const vars = env as {FAILOVER_PER_MINUTE?: unknown; FAILOVER_BURST?: unknown};
  const perMinute = positiveWhole(vars.FAILOVER_PER_MINUTE, defaults.perMinute);
  return {label, site, perMinute, burst: Math.min(perMinute, positiveWhole(vars.FAILOVER_BURST, defaults.burst))};
}

// Per isolate: cooldowns seen (so a refusal during one needs no Durable Object
// round trip), and a stand-in pace for when the "failover" counter can't be reached.
const failoverCooldowns = new Map<string, number>();
const failoverDue = new Map<string, number>();

/** Test hook: forget this isolate's failover cooldowns and stand-in pace. */
export function resetFailover(): void {
  failoverCooldowns.clear();
  failoverDue.clear();
}

function failoverKey(pace: FailoverPace): string {
  return SERVICE_SLUGS[pace.label] ?? pace.label;
}

function coolingFor(key: string, now = Date.now()): number {
  const until = failoverCooldowns.get(key) ?? 0;
  if (until <= now) {
    failoverCooldowns.delete(key);
    return 0;
  }
  return Math.ceil((until - now) / 1000);
}

function coolLocally(key: string, seconds: number, now = Date.now()): void {
  if (Number.isFinite(seconds) && seconds > 0) failoverCooldowns.set(key, Math.max(failoverCooldowns.get(key) ?? 0, now + seconds * 1000));
}

/** The stand-in pace (rate-counter.ts PacedCounter with a burst): ms to wait, or -1 when over. */
function localFailoverWait(key: string, pace: FailoverPace, now = Date.now()): number {
  const interval = 60_000 / pace.perMinute;
  const due = Math.max(failoverDue.get(key) ?? 0, now);
  const wait = Math.max(0, due - (pace.burst - 1) * interval - now);
  if (wait > FAILOVER_WAIT_MS) return -1;
  failoverDue.set(key, due + interval);
  return Math.ceil(wait);
}

/** Takes a turn for one call that is about to go to the government site.
 * Null means go (after any wait in line, done here); a refusal means answer
 * with failoverRefused instead. Call it only once the call is really going
 * upstream, never for calls the origin server or the edge cache answer. */
export async function failoverTurn(
  env: {RATE_COUNTER?: CounterNamespace},
  pace: FailoverPace,
): Promise<FailoverRefusal | null> {
  const key = failoverKey(pace);
  const cooling = coolingFor(key);
  if (cooling > 0) return {reason: "source", retryAfter: cooling};
  let wait: number | null = null;
  if (env.RATE_COUNTER) {
    try {
      const stub = env.RATE_COUNTER.get(env.RATE_COUNTER.idFromName("failover"));
      const response = await stub.fetch("https://rate-counter/failover", {method: "POST",
        body: JSON.stringify({key, limit: pace.perMinute, burst: pace.burst, wait: FAILOVER_WAIT_MS})});
      if (response.status === 429) {
        const reason = response.headers.get(FAILOVER_REASON_HEADER) === "source" ? "source" : "failover";
        const retryAfter = positiveWhole(response.headers.get("Retry-After"), 60);
        if (reason === "source") coolLocally(key, retryAfter);
        return {reason, retryAfter};
      }
      if (response.status >= 400) throw new Error(`failover counter ${response.status}`);
      wait = Math.min(FAILOVER_WAIT_MS, Number(response.headers.get(WAIT_HEADER)) || 0);
    } catch {
      console.log(JSON.stringify({event: "failover_counter_unavailable", service: key}));
    }
  }
  if (wait === null) {
    wait = localFailoverWait(key, pace);
    if (wait < 0) return {reason: "failover", retryAfter: 60};
  }
  if (wait > 0) {
    // Counts only: how long, never who.
    console.log(JSON.stringify({event: "waited_in_line", service: key, wall: "failover", ms: wait}));
    await sleep(wait);
  }
  return null;
}

/** After a pass-through call: when the government site answered 429 or a 403
 * block, start the service's cooldown, here and in the shared counter.
 * `status` is the site's status (X-1102tools-Upstream-Status or the raw
 * response), `retryAfter` its Retry-After when known. Returns the cooldown in
 * seconds (0 when none). */
export function noteFailoverPushback(
  env: {RATE_COUNTER?: CounterNamespace},
  pace: FailoverPace,
  status: number | null,
  retryAfter: string | null,
  waitUntil?: (p: Promise<unknown>) => void,
): number {
  if (status !== 429 && status !== 403) return 0;
  let seconds = FAILOVER_BLOCK_SECONDS;
  if (status === 429) {
    const asked = retryAfter === null ? NaN : Number(retryAfter.trim());
    seconds = Number.isFinite(asked) && asked > 0
      ? Math.min(FAILOVER_MAX_COOLDOWN_SECONDS, Math.ceil(asked))
      : FAILOVER_COOLDOWN_SECONDS;
  }
  const key = failoverKey(pace);
  coolLocally(key, seconds);
  console.log(JSON.stringify({event: "failover_cooldown", service: key, status, seconds}));
  if (env.RATE_COUNTER) {
    const counter = env.RATE_COUNTER;
    const record = (async () => {
      try {
        await counter.get(counter.idFromName("failover")).fetch("https://rate-counter/failover-cooldown", {
          method: "POST", body: JSON.stringify({key, seconds}),
        });
      } catch {
        // This isolate still knows; other isolates learn from their own calls.
      }
    })();
    if (waitUntil) waitUntil(record);
  }
  return seconds;
}

function waitWords(seconds: number): string {
  if (seconds <= 60) return "about a minute";
  const minutes = Math.ceil(seconds / 60);
  return `about ${minutes} minutes`;
}

/** The plain-words answer for a turned-away pass-through call. Over the pace it is
 * marked turned away (logged as wall "failover"); during a cooldown it is a
 * tool error the government caused (wall "source"), logged like other calls.
 * Both read the same to the user; only the wait differs. The cooldown answer
 * carries the upstream status header so callResult still counts it as the
 * government's 429. */
export function failoverRefused(body: ArrayBuffer | null, pace: FailoverPace, refusal: FailoverRefusal, userAgent: string | null = null): Response {
  const opening = `The hosted ${pace.label} server is undergoing maintenance and is operating at a reduced rate.`;
  const rpc = rpcOf(body ? new TextDecoder().decode(body) : null);
  if (refusal.reason === "failover") {
    logTurnedAway(pace.label, "failover", body, userAgent);
    return explain(rpc, `${opening} Try again in about a minute.`,
      429, {[TURNED_AWAY_HEADER]: "1", [WALL_HEADER]: "failover", "Cache-Control": "no-store"});
  }
  const seconds = Math.max(1, refusal.retryAfter);
  return explain(rpc, `${opening} Try again in ${waitWords(seconds)}.`,
    503, {[WALL_HEADER]: "source", [UPSTREAM_STATUS_HEADER]: "429", "Retry-After": String(seconds), "Cache-Control": "no-store"});
}

/** A fetch for a pass-through that reads the government site page by page
 * (Acquisition.gov): the call takes its failover turn at its first fetch, so a
 * call answered without one (an argument error, a page this isolate kept)
 * costs nothing, and a call reading two pages counts once. Each answer is
 * checked for a 429 or a 403 block. After a refusal every fetch throws; ask
 * `refusal()` after the call and answer with failoverRefused. */
export function failoverFetch(
  env: {RATE_COUNTER?: CounterNamespace},
  pace: FailoverPace,
  waitUntil?: (p: Promise<unknown>) => void,
  fetchFn: (input: string, init?: RequestInit) => Promise<Response> = (input, init) => globalThis.fetch(input, init),
): {fetch: (input: string, init?: RequestInit) => Promise<Response>; refusal(): FailoverRefusal | null} {
  let turn: Promise<FailoverRefusal | null> | null = null;
  let refused: FailoverRefusal | null = null;
  const refuse = (refusal: FailoverRefusal): never => {
    refused ??= refusal;
    throw new Error("pass-through turned away");
  };
  return {
    async fetch(input, init) {
      if (refused) refuse(refused);
      if (turn === null) {
        turn = failoverTurn(env, pace);
      } else {
        const cooling = coolingFor(failoverKey(pace));
        if (cooling > 0) refuse({reason: "source", retryAfter: cooling});
      }
      const refusal = await turn;
      if (refusal) refuse(refusal);
      const response = await fetchFn(input, init);
      noteFailoverPushback(env, pace, response.status, response.headers.get("Retry-After"), waitUntil);
      return response;
    },
    refusal: () => refused,
  };
}
