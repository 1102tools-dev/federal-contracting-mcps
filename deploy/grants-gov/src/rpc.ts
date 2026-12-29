// Pieces both protocol eras share: the Worker environment, tools/call, and
// small JSON-RPC helpers.
import PACKAGE from "../package.json" with {type: "json"};
import {DataMissing, ToolError, unknownToolMessage} from "./args.ts";
import {dumps, type Py} from "./pyjson.ts";
import {HANDLERS, type Database} from "./tools.ts";

export const SERVER_INFO = {name: "grants-gov", version: PACKAGE.version as string};
export const INSTRUCTIONS = "Search and read federal grant opportunities posted on Grants.gov. "
  + "search_grants finds opportunities (open and forecasted ones unless statuses says otherwise), get_grant returns one in full, "
  + "summarize_grants counts them by agency, eligibility, category and other fields, and get_data_status gives the file date and totals. "
  + "The data comes from Grants.gov's public daily file; data_as_of in each answer is that file's date. "
  + "It holds opportunity records only: no attachments, application packages or award results. Applications are submitted on Grants.gov.";

export interface Env {
  /** The origin server's SQLite file (src/origin.ts); the Worker itself has no database. */
  DB: Database;
  REQUEST_LIMITER: {limit(options: {key: string}): Promise<{success: boolean}>};
  AI_LIMITER?: {limit(options: {key: string}): Promise<{success: boolean}>};
  // Exact per-minute tool-call tallies (deploy/shared/rate-counter.ts).
  RATE_COUNTER?: {idFromName(name: string): unknown; get(id: unknown): {fetch(input: string, init?: RequestInit): Promise<Response>}};
  RELEASE_SHA?: string;
  // Production: the origin server answers (shared/origin-front.ts).
  ORIGIN_URL?: string;
  ORIGIN_SECRET?: string;
  MONITOR_SECRET?: string;
  // Set when the origin server is down: there is no database to read.
  PASS_THROUGH?: boolean;
}

export const UNAVAILABLE = "Grants.gov data is temporarily unavailable. Try again shortly.";

// A JSON object (parseJson turns floats into PyFloat objects, which are not).
export const isObject = (value: unknown): value is Record<string, any> =>
  typeof value === "object" && value !== null && Object.getPrototypeOf(value) === Object.prototype;

// A JSON-RPC id the SDK accepts: a string or an integer (not a bool or 1.0).
export const validId = (id: unknown) =>
  typeof id === "string" || typeof id === "bigint" || (typeof id === "number" && Number.isInteger(id));

// Result keys in alphabetical order, as the SDK writes them: content (text, type), isError, structuredContent.
const textResult = (text: string, isError: boolean) => ({content: [{text, type: "text"}], isError});

/** tools/call result, shaped like the Python SDK's CallToolResult. */
export async function callTool(name: string, args: Record<string, unknown>, env: Env): Promise<{[key: string]: Py}> {
  const handler = Object.hasOwn(HANDLERS, name) ? HANDLERS[name] : undefined;
  if (!handler) return textResult(unknownToolMessage(name), true);
  // An unexpected failure gets one quiet retry; missing data and deliberate
  // tool errors don't, since the same read gives the same answer.
  for (let attempt = 1; ; attempt++) {
    try {
      const data = await handler(env.DB, args);
      return {content: [{text: dumps(data, 2), type: "text"}], isError: false, structuredContent: data};
    } catch (error) {
      if (error instanceof ToolError) return textResult(`Error executing tool ${name}: ${error.message}`, true);
      if (attempt < 2 && !env.PASS_THROUGH && !(error instanceof DataMissing)) continue;
      // A category only: error text can carry arguments or SQL.
      const reason = env.PASS_THROUGH ? "origin_down" : error instanceof DataMissing ? "no_data" : error instanceof Error ? error.name.slice(0, 40) : "unknown";
      console.log(JSON.stringify({event: "tool_failed", tool: name, reason}));
      return textResult(`Error executing tool ${name}: ${UNAVAILABLE}`, true);
    }
  }
}

/** Accept header media ranges, as the SDK's check_accept_headers reads them. */
export function accepts(header: string | null): {json: boolean; sse: boolean} {
  const types = (header ?? "").split(",").map(part => part.trim().split(";")[0].trim().toLowerCase());
  const any = types.includes("*/*");
  return {json: any || types.includes("application/json") || types.includes("application/*"),
    sse: any || types.includes("text/event-stream") || types.includes("text/*")};
}
