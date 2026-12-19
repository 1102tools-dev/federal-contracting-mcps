// A retired hosted server: the Worker keeps its name and custom domain so
// directory listings and saved connector URLs still resolve, but it answers
// every MCP call with one fixed message that says how to install the server
// locally. No Durable Objects, containers, Origin calls, rate counters, D1,
// KV, secrets or logging. Each retired Worker's src/retired.ts supplies the
// service's details; its wrangler.retired.jsonc deploys that file.
//
// Both protocol eras are served: the initialize handshake (2024-11-05 to
// 2025-11-25) and 2026-07-28 (per-request envelope, server/discover).

// No imports: this file is loaded by the retired Workers and by node's test runner.

export const HANDSHAKE_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
export const MODERN_VERSION = "2026-07-28";
export const SUPPORTED_VERSIONS = [MODERN_VERSION, ...HANDSHAKE_VERSIONS];
export const RETIRED_TOOL = "install_locally";

const REPO = "https://github.com/1102tools-dev/federal-contracting-mcps";
const SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo";
const UNSUPPORTED_PROTOCOL_VERSION = -32022;

export type RetiredService = {
  /** Release slug and subdomain, e.g. "gsa-perdiem". */
  slug: string;
  /** Display name, e.g. "GSA Per Diem". */
  name: string;
  /** Folder under servers/, e.g. "gsa-perdiem-mcp". */
  packageDir: string;
  /** The server's free bulk-download page, e.g. {data: "GSA Per Diem rate", url: "https://1102tools.com/perdiem-downloads"}. */
  downloads?: {data: string; url: string};
  /** The ChatGPT app domain-verification token served at /.well-known/openai-apps-challenge. */
  openaiChallenge?: string;
};

// --- wording (every user-facing sentence lives here) -------------------------

export const RETIRED_DATE = "December 19, 2026";

/** The notice, one paragraph per entry; {name}, {setup}, {data} and {downloads}
 * are filled in per server. The install_locally result and the / page use all
 * of it (DOWNLOADS only for servers with a downloads page); the initialize and
 * server/discover instructions use only the first two sentences. */
export const NOTICE_HEAD = "The hosted {name} server is no longer supported.";
export const NOTICE_LOCAL = "It still works as a free local install in the Claude or ChatGPT desktop app: {setup}.";
export const NOTICE_HELP = "No setup skills needed: give your AI the link and ask it to install the server or walk you through it.";
export const NOTICE_DOWNLOADS = "The official {data} files are also free to download, ready for a spreadsheet or your own AI tools: {downloads}";
export const NOTICE_FOCUS = "To give the core servers long-term support, 1102tools now focuses on SAM.gov, USAspending and eCFR. "
  + "Acquisition.gov stays hosted until the Revolutionary FAR Overhaul (RFO) is complete.";

export const setupUrl = (s: RetiredService) => `${REPO}/tree/main/servers/${s.packageDir}#installation`;

function fill(template: string, s: RetiredService): string {
  return template.replaceAll("{name}", s.name).replaceAll("{setup}", setupUrl(s))
    .replaceAll("{data}", s.downloads?.data ?? "").replaceAll("{downloads}", s.downloads?.url ?? "");
}

export function retiredMessage(s: RetiredService): string {
  const paragraphs = [NOTICE_HEAD, `${NOTICE_LOCAL} ${NOTICE_HELP}`, ...(s.downloads ? [NOTICE_DOWNLOADS] : []), NOTICE_FOCUS];
  return paragraphs.map(p => fill(p, s)).join("\n\n");
}

export function instructions(s: RetiredService): string {
  return fill(`${NOTICE_HEAD} ${NOTICE_LOCAL}`, s);
}

export function retiredTool(s: RetiredService) {
  return {
    name: RETIRED_TOOL,
    title: `${s.name} (no longer supported)`,
    description: `The hosted ${s.name} server is no longer supported. Call this tool to show the user how to install it locally.`,
    inputSchema: {type: "object", properties: {}, additionalProperties: false},
    annotations: {title: `${s.name} (no longer supported)`, readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false},
  };
}

export function homePage(s: RetiredService): string {
  return [
    `${s.name} MCP by 1102tools`,
    "",
    retiredMessage(s),
    "",
    `Privacy: https://${s.slug}.1102tools.com/privacy`,
  ].join("\n") + "\n";
}

export function privacyPage(s: RetiredService): string {
  return [
    `${s.name} by 1102tools privacy notice`,
    `Effective ${RETIRED_DATE}`,
    "",
    `The hosted ${s.name} server is no longer supported. It no longer looks anything up or contacts any government site. Every request gets the same fixed notice.`,
    "- Nothing is collected or kept by 1102tools: no accounts, cookies, search terms, tool arguments, IP addresses or request logs.",
    "- Cloudflare, which runs the network, keeps its own traffic records under its privacy policy: https://www.cloudflare.com/privacypolicy/",
    `- The local version runs on your own computer and sends nothing to 1102tools: ${setupUrl(s)}`,
    "",
    "Contact: james@1102tools.com",
  ].join("\n") + "\n";
}

export function termsPage(s: RetiredService): string {
  return [
    `${s.name} by 1102tools terms of use`,
    `Effective ${RETIRED_DATE}`,
    "",
    `The hosted ${s.name} server is no longer supported and returns only a notice. It is not endorsed by any government agency, Anthropic or OpenAI.`,
    `The local software is distributed under the repository's MIT license, as is and no longer maintained: ${REPO}/blob/main/license`,
    "",
    `Privacy: https://${s.slug}.1102tools.com/privacy`,
  ].join("\n") + "\n";
}

export function supportPage(s: RetiredService): string {
  return [
    `${s.name} by 1102tools support`,
    "",
    `The hosted ${s.name} server is no longer supported, and the local version is no longer maintained.`,
    `Local setup: ${setupUrl(s)}`,
    "Email: james@1102tools.com",
  ].join("\n") + "\n";
}

// --- protocol ----------------------------------------------------------------

export const MAX_BODY_BYTES = 65536;
export const LISTEN_PING_MS = 10_000;
export const LISTEN_MAX_MS = 25_000;

type Json = Record<string, any>;
const isObject = (value: unknown): value is Json =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const validId = (id: unknown) => typeof id === "string" || (typeof id === "number" && Number.isInteger(id));

const TEXT_HEADERS = {"Content-Type": "text/plain; charset=utf-8", "X-Content-Type-Options": "nosniff"};
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {status, headers: {"Content-Type": "application/json", "Cache-Control": "no-store"}});
const accepted = () => new Response(null, {status: 202});
const rpcError = (id: unknown, code: number, message: string, data?: unknown) =>
  ({jsonrpc: "2.0", id: validId(id) ? id : null, error: data === undefined ? {code, message} : {code, message, data}});

function serverInfo(s: RetiredService) {
  return {name: s.slug, title: `${s.name} (no longer supported)`, version: "retired"};
}

function toolResult(s: RetiredService) {
  return {content: [{type: "text", text: retiredMessage(s)}], isError: false};
}

/** The result of one request, or null for a method this server does not have. */
function answer(s: RetiredService, method: string, params: Json | undefined, modern: boolean): Json | null {
  switch (method) {
    case "initialize": {
      if (modern) return null;
      const requested = params?.protocolVersion;
      return {
        protocolVersion: HANDSHAKE_VERSIONS.includes(requested) ? requested : HANDSHAKE_VERSIONS[0],
        capabilities: {tools: {listChanged: false}},
        serverInfo: serverInfo(s),
        instructions: instructions(s),
      };
    }
    case "server/discover":
      if (!modern) return null;
      return {
        supportedVersions: [MODERN_VERSION],
        capabilities: {tools: {listChanged: false}},
        serverInfo: serverInfo(s),
        instructions: instructions(s),
      };
    case "ping":
      return {};
    case "tools/list":
      return {tools: [retiredTool(s)]};
    // Clients may still call a tool name from a list they saved before the
    // retirement; every name gets the same notice.
    case "tools/call":
      return toolResult(s);
    case "prompts/list":
      return {prompts: []};
    case "resources/list":
      return {resources: []};
    case "resources/templates/list":
      return {resourceTemplates: []};
    default:
      return null;
  }
}

function respondOne(s: RetiredService, message: unknown, modern: boolean): Json | null {
  if (!isObject(message) || message.jsonrpc !== "2.0") return rpcError(null, -32600, "Invalid Request");
  // Notifications and client responses get no reply.
  if (typeof message.method !== "string") return null;
  if (!validId(message.id)) return null;
  const params = isObject(message.params) ? message.params : undefined;
  const result = answer(s, message.method, params, modern);
  if (result === null) return rpcError(message.id, -32601, "Method not found", message.method);
  if (modern) {
    result.resultType = "complete";
    result._meta = {...(isObject(result._meta) ? result._meta : {}), [SERVER_INFO_KEY]: serverInfo(s)};
  }
  return {jsonrpc: "2.0", id: message.id, result};
}

const tooLarge = () => new Response("Request body too large.", {status: 413});

async function readBounded(request: Request): Promise<ArrayBuffer | null> {
  const reader = request.body?.getReader();
  if (!reader) return new ArrayBuffer(0);
  const chunks: Uint8Array[] = [];
  let size = 0;
  for (;;) {
    const {done, value} = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_BODY_BYTES) {
      void reader.cancel().catch(() => {});
      return null;
    }
    chunks.push(value);
  }
  const out = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return out.buffer;
}

/** A 2026-07-28 subscriptions/listen stream: the acknowledgement, keepalives,
 * then a graceful end (the client listens again). The tool list never changes. */
export function listenStream(id: unknown, notifications: Json, timing = {pingMs: LISTEN_PING_MS, maxMs: LISTEN_MAX_MS}): Response {
  const meta = {"io.modelcontextprotocol/subscriptionId": id};
  const honored: Json = {};
  for (const key of ["toolsListChanged", "promptsListChanged", "resourcesListChanged"]) {
    if (notifications[key] === true) honored[key] = true;
  }
  const encoder = new TextEncoder();
  const frame = (message: Json) => encoder.encode(`event: message\r\ndata: ${JSON.stringify(message)}\r\n\r\n`);
  let timer: ReturnType<typeof setTimeout> | undefined;
  let waited = 0;
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      controller.enqueue(frame({jsonrpc: "2.0", method: "notifications/subscriptions/acknowledged", params: {_meta: meta, notifications: honored}}));
      // Pings every pingMs while within maxMs, then the final result right after the last ping.
      const tick = () => {
        waited += timing.pingMs;
        controller.enqueue(encoder.encode(": ping\r\n\r\n"));
        if (waited + timing.pingMs <= timing.maxMs) {
          timer = setTimeout(tick, timing.pingMs);
          return;
        }
        controller.enqueue(frame({jsonrpc: "2.0", id, result: {_meta: meta, resultType: "complete"}}));
        controller.close();
      };
      timer = setTimeout(tick, timing.pingMs);
    },
    cancel() {
      clearTimeout(timer);
    },
  });
  return new Response(stream, {headers: {"Content-Type": "text/event-stream", "Cache-Control": "no-cache, no-transform"}});
}

async function handleMcp(s: RetiredService, request: Request, timing: {pingMs: number; maxMs: number}): Promise<Response> {
  if (request.method !== "POST") return new Response("Use POST for stateless MCP requests.", {status: 405, headers: {Allow: "POST"}});
  if (Number(request.headers.get("Content-Length") ?? "0") > MAX_BODY_BYTES) return tooLarge();
  const body = await readBounded(request);
  if (body === null) return tooLarge();
  const version = request.headers.get("MCP-Protocol-Version");
  const modern = version !== null && !HANDSHAKE_VERSIONS.includes(version);
  let message: unknown;
  try {
    message = JSON.parse(new TextDecoder("utf-8", {fatal: true}).decode(body));
  } catch {
    return json(rpcError(null, -32700, "Parse error"), 400);
  }
  if (modern && version !== MODERN_VERSION) {
    const id = isObject(message) ? message.id : null;
    return json(rpcError(id, UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version",
      {supported: SUPPORTED_VERSIONS, requested: version}), 400);
  }
  if (modern && isObject(message) && message.method === "subscriptions/listen" && validId(message.id)
    && isObject(message.params) && isObject(message.params.notifications)) {
    return listenStream(message.id, message.params.notifications, timing);
  }
  if (Array.isArray(message)) {
    if (modern || message.length === 0) return json(rpcError(null, -32600, "Invalid Request"), 400);
    const replies = message.map(m => respondOne(s, m, false)).filter(r => r !== null);
    return replies.length ? json(replies) : accepted();
  }
  const reply = respondOne(s, message, modern);
  return reply ? json(reply, reply.error?.code === -32600 ? 400 : 200) : accepted();
}

/** Stub for a Durable Object class the Worker used before retirement, so its
 * namespace stays valid until a deleted_classes migration removes it. Nothing
 * binds to it and it is never called. */
export class RetiredObject {
  constructor(_state?: unknown, _env?: unknown) {}
  async fetch(): Promise<Response> {
    return new Response(null, {status: 410});
  }
}

export function retiredWorker(s: RetiredService, timing = {pingMs: LISTEN_PING_MS, maxMs: LISTEN_MAX_MS}) {
  const pages: Record<string, string> = {
    "/": homePage(s),
    "/privacy": privacyPage(s),
    "/terms": termsPage(s),
    "/support": supportPage(s),
  };
  if (s.openaiChallenge) pages["/.well-known/openai-apps-challenge"] = s.openaiChallenge;
  return {
    async fetch(request: Request): Promise<Response> {
      const url = new URL(request.url);
      const read = request.method === "GET" || request.method === "HEAD";
      if (url.pathname === "/health") {
        if (!read) return new Response(null, {status: 405, headers: {Allow: "GET"}});
        return request.method === "HEAD" ? new Response(null, {status: 200}) : json({status: "retired", service: s.slug, tools: 1});
      }
      if (pages[url.pathname] !== undefined && read) {
        return new Response(request.method === "HEAD" ? null : pages[url.pathname], {headers: TEXT_HEADERS});
      }
      if (url.pathname !== "/mcp") return new Response(pages["/"], {status: 404, headers: TEXT_HEADERS});
      const origin = request.headers.get("Origin");
      if (origin && origin !== url.origin) return new Response("Origin not allowed", {status: 403});
      return handleMcp(s, request, timing);
    },
  };
}
