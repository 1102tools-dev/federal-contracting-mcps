// MCP 2026-07-28 (per-request envelope, no initialize handshake) for GSA Per Diem.
// Long-lived subscriptions/listen streams are served by deploy/shared/edge.ts first.
import {dumps, loads} from "./py.ts";
import {TOOLS} from "./tools.ts";
import {PACKAGE_VERSION} from "./upstream.ts";

export const MODERN_VERSION = "2026-07-28";
const SERVER_INFO = {name: "gsa-perdiem", version: PACKAGE_VERSION};
const PROTOCOL_KEY = "io.modelcontextprotocol/protocolVersion";
const CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities";
const CLIENT_INFO_KEY = "io.modelcontextprotocol/clientInfo";
const SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo";

const PARSE_ERROR = -32700;
const INVALID_REQUEST = -32600;
const METHOD_NOT_FOUND = -32601;
const INVALID_PARAMS = -32602;
const HEADER_MISMATCH = -32020;
const UNSUPPORTED_PROTOCOL_VERSION = -32022;
const HTTP_STATUS: Record<number, number> = {
  [PARSE_ERROR]: 400, [INVALID_REQUEST]: 400, [INVALID_PARAMS]: 400, [HEADER_MISMATCH]: 400,
  [UNSUPPORTED_PROTOCOL_VERSION]: 400, [METHOD_NOT_FOUND]: 404,
};
const SURFACE = new Set(["prompts/get", "prompts/list", "resources/list", "resources/read",
  "resources/templates/list", "server/discover", "subscriptions/listen", "tools/call", "tools/list"]);
const NAME_PARAM: Record<string, string> = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"};
const DISCOVER_CAPABILITIES = {
  prompts: {listChanged: true}, resources: {listChanged: true, subscribe: true}, tools: {listChanged: true},
};

// With the u flag a surrogate pair is one code point; only a lone half matches.
const LONE_SURROGATE = /\p{Cs}/u;

export function wellFormed(value: unknown): boolean {
  if (typeof value === "string") return !LONE_SURROGATE.test(value);
  if (Array.isArray(value)) return value.every(wellFormed);
  if (value && typeof value === "object") return Object.entries(value).every(([k, v]) => !LONE_SURROGATE.test(k) && wellFormed(v));
  return true;
}

const isObject = (value: unknown): value is Record<string, any> =>
  typeof value === "object" && value !== null && Object.getPrototypeOf(value) === Object.prototype;
const validId = (id: unknown) =>
  typeof id === "string" || typeof id === "bigint" || (typeof id === "number" && Number.isInteger(id));

function accepts(header: string | null): {json: boolean; sse: boolean} {
  const types = (header ?? "").split(",").map(part => part.trim().split(";")[0].trim().toLowerCase());
  const any = types.includes("*/*");
  return {
    json: any || types.includes("application/json") || types.includes("application/*"),
    sse: any || types.includes("text/event-stream") || types.includes("text/*"),
  };
}

class RpcError extends Error {
  readonly code: number;
  readonly data?: unknown;
  constructor(code: number, message: string, data?: unknown) {
    super(message);
    this.code = code;
    this.data = data;
  }
}
const invalidParams = () => new RpcError(INVALID_PARAMS, "Invalid request parameters", "");

function respond(body: unknown, status = 200): Response {
  return new Response(dumps(body, null), {status, headers: {"Content-Type": "application/json"}});
}

function errorResponse(id: unknown, error: RpcError): Response {
  const detail: Record<string, unknown> = {code: error.code, message: error.message};
  if (error.data !== undefined && error.data !== null) detail.data = error.data;
  const body = id === null ? {jsonrpc: "2.0", error: detail, id: null} : {jsonrpc: "2.0", id, error: detail};
  return respond(body, HTTP_STATUS[error.code] ?? 200);
}

function decorate(result: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const key of Object.keys(result).sort()) out[key] = result[key];
  out._meta = {[SERVER_INFO_KEY]: {...SERVER_INFO}};
  return out;
}
const cached = (result: Record<string, unknown>) => decorate({cacheScope: "private", resultType: "complete", ttlMs: 0, ...result});

function decodeHeader(value: string | null): string | null {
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

function ladder(message: Record<string, any>, headers: Headers): RpcError | null {
  const meta = isObject(message.params) ? message.params._meta : undefined;
  if (!isObject(meta)) {
    return new RpcError(INVALID_PARAMS, `params._meta must be an object carrying the required '${PROTOCOL_KEY}' and '${CAPABILITIES_KEY}' envelope keys`);
  }
  const missing = [PROTOCOL_KEY, CAPABILITIES_KEY].filter(key => !Object.hasOwn(meta, key));
  if (missing.length) return new RpcError(INVALID_PARAMS, `params._meta is missing the required envelope key(s): ${missing.join(", ")}`);
  const version = meta[PROTOCOL_KEY];
  if (headers.get("mcp-protocol-version") !== version) {
    return new RpcError(HEADER_MISMATCH, "mcp-protocol-version header does not match the request envelope's protocol version");
  }
  if (headers.get("mcp-method") !== message.method) {
    return new RpcError(HEADER_MISMATCH, "mcp-method header does not match the request body's method");
  }
  const nameKey = NAME_PARAM[message.method];
  const named = nameKey ? message.params[nameKey] : undefined;
  if (named !== undefined && named !== null && decodeHeader(headers.get("mcp-name")) !== named) {
    return new RpcError(HEADER_MISMATCH, `mcp-name header does not match the request body's '${nameKey}' parameter`);
  }
  if (version !== MODERN_VERSION) {
    return new RpcError(UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version", {supported: [MODERN_VERSION], requested: version});
  }
  return null;
}

const optionalString = (value: unknown) => value === undefined || value === null || typeof value === "string";
const optionalObject = (value: unknown) => value === undefined || value === null || isObject(value);

function checkParams(method: string, params: Record<string, any>) {
  const meta = params._meta;
  const caps = meta[CAPABILITIES_KEY];
  const info = meta[CLIENT_INFO_KEY];
  const capsOk = isObject(caps) && Object.entries(caps).every(([key, value]) =>
    !["roots", "sampling", "elicitation", "experimental", "tasks", "extensions"].includes(key) || optionalObject(value));
  const infoOk = info === undefined || info === null || (isObject(info) && typeof info.name === "string" && typeof info.version === "string");
  if (!capsOk || !infoOk) throw invalidParams();
  const ok = (() => {
    switch (method) {
      case "tools/list": case "prompts/list": case "resources/list": case "resources/templates/list":
        return optionalString(params.cursor);
      case "tools/call":
        return typeof params.name === "string" && optionalObject(params.arguments);
      case "resources/read":
        return typeof params.uri === "string";
      case "prompts/get":
        return typeof params.name === "string" && optionalObject(params.arguments);
      case "subscriptions/listen":
        return isObject(params.notifications);
      default:
        return true;
    }
  })();
  if (!ok) throw invalidParams();
}

/** True only when a 2026-07-28 request passes Accept, JSON, envelope, and tools/call checks. */
export function isCacheableModernToolCall(request: Request, body: ArrayBuffer): boolean {
  if (!accepts(request.headers.get("Accept")).json) return false;
  let message: unknown;
  try {
    message = loads(new TextDecoder("utf-8", {fatal: true}).decode(body), {bigints: true});
    if (!wellFormed(message)) return false;
  } catch {
    return false;
  }
  if (!isObject(message) || message.jsonrpc !== "2.0" || !validId(message.id) || message.method !== "tools/call"
    || !isObject(message.params)) {
    return false;
  }
  if (ladder(message, request.headers) !== null) return false;
  try {
    checkParams("tools/call", message.params);
  } catch {
    return false;
  }
  return true;
}

export async function handleModern(
  request: Request,
  body: ArrayBuffer,
  runTool: (name: string, args: Record<string, unknown>) => Promise<Record<string, unknown>>,
): Promise<Response> {
  const accept = accepts(request.headers.get("Accept"));
  if (!accept.json) return new Response(null, {status: 406});
  let message: unknown;
  try {
    message = loads(new TextDecoder("utf-8", {fatal: true}).decode(body), {bigints: true});
    if (!wellFormed(message)) throw new SyntaxError("lone surrogate");
  } catch {
    return errorResponse(null, new RpcError(PARSE_ERROR, "Parse error"));
  }
  if (!isObject(message) || message.jsonrpc !== "2.0" || !validId(message.id) || typeof message.method !== "string"
    || !(message.params === undefined || message.params === null || isObject(message.params))) {
    return errorResponse(null, new RpcError(INVALID_REQUEST, "Body must be a single JSON-RPC request object"));
  }
  const id = message.id;
  if (message.method === "subscriptions/listen" && !accept.sse) return new Response(null, {status: 406});
  const rejection = ladder(message, request.headers);
  if (rejection) return errorResponse(id, rejection);
  try {
    const method = message.method;
    const params = message.params;
    if (!SURFACE.has(method)) throw new RpcError(METHOD_NOT_FOUND, "Method not found", method);
    checkParams(method, params);
    let result: Record<string, unknown>;
    switch (method) {
      case "server/discover":
        result = cached({capabilities: DISCOVER_CAPABILITIES, supportedVersions: [MODERN_VERSION]});
        break;
      case "tools/list":
        result = cached({tools: TOOLS});
        break;
      case "prompts/list":
        result = cached({prompts: []});
        break;
      case "resources/list":
        result = cached({resources: []});
        break;
      case "resources/templates/list":
        result = cached({resourceTemplates: []});
        break;
      case "tools/call":
        result = decorate({...await runTool(params.name, params.arguments ?? {}), resultType: "complete"});
        break;
      case "resources/read":
        throw new RpcError(INVALID_PARAMS, `Unknown resource: ${params.uri}`, {uri: params.uri});
      case "prompts/get":
        throw new RpcError(INVALID_PARAMS, `Unknown prompt: ${params.name}`, {name: params.name});
      case "subscriptions/listen":
        throw invalidParams();
      default:
        throw new RpcError(METHOD_NOT_FOUND, "Method not found", method);
    }
    return respond({jsonrpc: "2.0", id, result});
  } catch (error) {
    if (error instanceof RpcError) return errorResponse(id, error);
    throw error;
  }
}
