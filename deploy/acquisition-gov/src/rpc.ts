// Pieces both protocol eras share: the Worker environment, tools/call, and
// small JSON-RPC helpers.
import SERVER from "../../../servers/acquisition-gov-mcp/server.json" with {type: "json"};
import {dumps, type Py} from "./pyjson.ts";
import {DataMissing, HANDLERS, StoredSourceError, ToolError, plainSourceError, type Database} from "./tools.ts";
import {unknownToolMessage} from "./args.ts";

// The package version (server.json is kept equal to pyproject.toml by
// scripts/validate_versions.py), reported as serverInfo.version.
export const SERVER_INFO = {name: "acquisition-gov", version: SERVER.version as string};

// D1 read replication: a session lets reads go to the nearest replica.
type ReplicatedDatabase = Database & {withSession?(constraint: "first-unconstrained"): Database};
export const readSession = (db: ReplicatedDatabase): Database => db.withSession?.("first-unconstrained") ?? db;

export interface Env {
  DB: ReplicatedDatabase;
  REQUEST_LIMITER: {limit(options: {key: string}): Promise<{success: boolean}>};
  AI_LIMITER?: {limit(options: {key: string}): Promise<{success: boolean}>};
  // Exact per-minute tool-call tallies (deploy/shared/rate-counter.ts).
  RATE_COUNTER?: {idFromName(name: string): unknown; get(id: unknown): {fetch(input: string, init?: RequestInit): Promise<Response>}};
  RELEASE_SHA?: string;
  // Production: the origin server answers (shared/origin-front.ts).
  ORIGIN_URL?: string;
  ORIGIN_SECRET?: string;
  MONITOR_SECRET?: string;
  // Set when the origin server is down: DB reads acquisition.gov live (src/live.ts).
  PASS_THROUGH?: boolean;
}

/** The note a pass-through answer carries (src/live.ts), kept here so the origin server never loads live.ts. */
export const LIVE_NOTE = "The 1102tools copy of Acquisition.gov is unavailable right now, so this was read live from acquisition.gov.";

// A JSON object (parseJson turns floats into PyFloat objects, which are not).
export const isObject = (value: unknown): value is Record<string, any> =>
  typeof value === "object" && value !== null && Object.getPrototypeOf(value) === Object.prototype;

// A JSON-RPC id the SDK accepts: a string or an integer (not a bool or 1.0).
export const validId = (id: unknown) =>
  typeof id === "string" || typeof id === "bigint" || (typeof id === "number" && Number.isInteger(id));

// The SDK writes result keys in alphabetical order: content (text, type), isError, structuredContent.
const textResult = (text: string, isError: boolean) => ({content: [{text, type: "text"}], isError});

/** tools/call result, shaped like the Python SDK's CallToolResult. */
export async function callTool(name: string, args: Record<string, unknown>, env: Env): Promise<{[key: string]: Py}> {
  const handler = Object.hasOwn(HANDLERS, name) ? HANDLERS[name] : undefined;
  if (!handler) return textResult(unknownToolMessage(name), true);
  const db = readSession(env.DB);
  // An unexpected failure (a D1 hiccup) gets one quiet retry; missing data and
  // deliberate tool errors don't, since the same read gives the same answer.
  for (let attempt = 1; ; attempt++) {
    try {
      const data = await handler(db, args);
      const warnings = isObject(data) ? (data as Record<string, unknown>).warnings : undefined;
      if (env.PASS_THROUGH && Array.isArray(warnings)) warnings.push(LIVE_NOTE);
      return {content: [{text: dumps(data, 2), type: "text"}], isError: false, structuredContent: data};
    } catch (error) {
      if (error instanceof ToolError) {
        const text = error instanceof StoredSourceError ? plainSourceError(error.message) : error.message;
        return textResult(`Error executing tool ${name}: ${text}`, true);
      }
      if (attempt < 2 && !(error instanceof DataMissing)) continue;
      // A category only: error text can carry arguments or SQL.
      if (env.PASS_THROUGH) {
        console.log(JSON.stringify({event: "tool_failed", tool: name, reason: failureReason(error), backend: "pass-through"}));
        return textResult(`Error executing tool ${name}: Something went wrong reading acquisition.gov live. Try again in a minute, or read the page on acquisition.gov.`, true);
      }
      console.log(JSON.stringify({event: "tool_failed", tool: name, reason: failureReason(error)}));
      return textResult(`Error executing tool ${name}: Acquisition.gov data is temporarily unavailable. Try again in a minute.`, true);
    }
  }
}

/** A loggable category for an unexpected tool failure. */
function failureReason(error: unknown): string {
  if (error instanceof DataMissing) return "no_data";
  if (!(error instanceof Error)) return "unknown";
  if (/timed? ?out|timeout/i.test(error.message)) return "d1_timeout";
  if (/D1_/.test(error.message)) return "d1";
  return error.name.slice(0, 40) || "Error";
}

/** Accept header media ranges, as the SDK's check_accept_headers reads them. */
export function accepts(header: string | null): {json: boolean; sse: boolean} {
  const types = (header ?? "").split(",").map(part => part.trim().split(";")[0].trim().toLowerCase());
  const any = types.includes("*/*");
  return {json: any || types.includes("application/json") || types.includes("application/*"),
    sse: any || types.includes("text/event-stream") || types.includes("text/*")};
}
