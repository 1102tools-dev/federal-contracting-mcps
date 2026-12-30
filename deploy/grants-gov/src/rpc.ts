// Pieces both protocol eras share: the Worker environment, tools/call, and
// small JSON-RPC helpers.
import PACKAGE from "../package.json" with {type: "json"};
import {DataMissing, ToolError, unknownToolMessage} from "./args.ts";
import {dumps, type Py} from "./pyjson.ts";
import {HANDLERS, session, type Database, type SessionStart, type ToolEnv} from "./tools.ts";

export const SERVER_INFO = {name: "grants-gov", version: PACKAGE.version as string};

export interface Env extends ToolEnv {
  /** On the origin server its SQLite file (src/origin.ts); in the Worker the D1 copy it answers from while that server is down. */
  DB: Database;
  REQUEST_LIMITER: {limit(options: {key: string}): Promise<{success: boolean}>};
  AI_LIMITER?: {limit(options: {key: string}): Promise<{success: boolean}>};
  // Exact per-minute tool-call tallies (deploy/shared/rate-counter.ts).
  RATE_COUNTER?: {idFromName(name: string): unknown; get(id: unknown): {fetch(input: string, init?: RequestInit): Promise<Response>}};
  // Set only on a call D1 answers because the origin server cannot: what the lower limits are counted with (worker.ts).
  FAILOVER_LIMITS?: Pick<Env, "AI_LIMITER" | "RATE_COUNTER">;
  RELEASE_SHA?: string;
  // Production: the origin server answers (shared/origin-front.ts).
  ORIGIN_URL?: string;
  ORIGIN_SECRET?: string;
  MONITOR_SECRET?: string;
  // Set when the origin server is down and no D1 is bound: there is no database to read.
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

/** Pauses before each new try. D1 turns queries away for a few seconds when it is overloaded, so asking again at once fails too. */
const PAUSES = {overloaded: [300, 700, 1500], other: [300]};

/** What went wrong, as a category: error text can carry arguments or SQL. */
export function failureReason(error: unknown): string {
  if (error instanceof DataMissing) return "no_data";
  if (!(error instanceof Error)) return "unknown";
  if (/overloaded|too many (?:requests|resources)|7429/i.test(error.message)) return "d1_overloaded";
  if (/D1.*(?:timeout|timed out|reset)|exceeded timeout/i.test(error.message)) return "d1_timeout";
  if (/network connection lost|internal error/i.test(error.message)) return "d1_connection";
  return error.message.startsWith("D1_") ? "d1_error" : error.name.slice(0, 40);
}

/** Runs a read again after a pause when it fails unexpectedly. Missing data and
 * deliberate tool errors are final, since the same read gives the same answer. */
async function withRetry<T>(read: () => Promise<T>): Promise<T> {
  for (let attempt = 0; ; attempt++) {
    try {
      return await read();
    } catch (error) {
      if (error instanceof ToolError || error instanceof DataMissing) throw error;
      const pause = PAUSES[failureReason(error) === "d1_overloaded" ? "overloaded" : "other"][attempt];
      if (pause === undefined) throw error;
      await new Promise(resolve => setTimeout(resolve, pause * (0.8 + Math.random() * 0.4)));
    }
  }
}

/** A read of the database, from the nearest D1 copy (as SAM.gov reads). A copy can be a
 * little behind: one that shows no finished load yet is checked against the primary. */
export async function readData<T>(db: Database, read: (db: Database) => Promise<T>): Promise<T> {
  const from = (start: SessionStart) => withRetry(() => read(session(db, start)));
  try {
    return await from("first-unconstrained");
  } catch (error) {
    if (!(error instanceof DataMissing) || !db.withSession) throw error;
    return from("first-primary");
  }
}

/** tools/call result, shaped like the Python SDK's CallToolResult. */
export async function callTool(name: string, args: Record<string, unknown>, env: Env): Promise<{[key: string]: Py}> {
  const handler = Object.hasOwn(HANDLERS, name) ? HANDLERS[name] : undefined;
  if (!handler) return textResult(unknownToolMessage(name), true);
  try {
    const data = await (env.PASS_THROUGH ? handler(env.DB, args, env) : readData(env.DB, db => handler(db, args, env)));
    return {content: [{text: dumps(data, 2), type: "text"}], isError: false, structuredContent: data};
  } catch (error) {
    if (error instanceof ToolError) return textResult(`Error executing tool ${name}: ${error.message}`, true);
    console.log(JSON.stringify({event: "tool_failed", tool: name, reason: env.PASS_THROUGH ? "origin_down" : failureReason(error)}));
    return textResult(`Error executing tool ${name}: ${UNAVAILABLE}`, true);
  }
}

/** Accept header media ranges, as the SDK's check_accept_headers reads them. */
export function accepts(header: string | null): {json: boolean; sse: boolean} {
  const types = (header ?? "").split(",").map(part => part.trim().split(";")[0].trim().toLowerCase());
  const any = types.includes("*/*");
  return {json: any || types.includes("application/json") || types.includes("application/*"),
    sse: any || types.includes("text/event-stream") || types.includes("text/*")};
}
