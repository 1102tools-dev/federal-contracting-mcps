import type {AttachmentsBucket} from "./attachments.ts";
import type {Database, Statement} from "./public-types.ts";
import {createRemoteHistoryDb, HistoryOriginError, originUnreachable} from "./remote-sqlite.ts";

// Active notices and attachment text are answered by the origin server's copies, kept in its memory.
// Cloudflare's own copies (D1 and R2) answer only while the origin server cannot. Both hold the same
// rows under the same schema, so the same SQL gives the same answer from either.

/** Each origin request's limit. The copies answer in milliseconds; past this, Cloudflare answers sooner. */
export const NOTICES_ORIGIN_TIMEOUT_MS = 3_000;
/** After the origin could not be reached, how long this Worker instance goes straight to Cloudflare. */
export const ORIGIN_RETRY_MS = 10_000;

/** Which side answered. One per request; `downUntil` is shared by the instance. */
export interface BoxFirstTrace {
  origin: number;
  backup: number;
  failure?: string;
}
export const boxHealth = {downUntil: 0};

type BoxEnv = {NOTICES_ORIGIN?: string; HISTORY_ORIGIN_URL?: string; ORIGIN_SECRET?: string; NOTICES_ORIGIN_FETCH?: typeof fetch};

/** True when notices and attachments are read from the origin server first. */
export const noticesOriginEnabled = (env: BoxEnv): boolean =>
  env.NOTICES_ORIGIN?.trim().toLowerCase() === "on" && Boolean(env.HISTORY_ORIGIN_URL?.trim() && env.ORIGIN_SECRET?.trim());

function noteFailure(trace: BoxFirstTrace, error: unknown): void {
  trace.failure ??= error instanceof HistoryOriginError ? error.category.replace("history_origin", "notices_origin") : "notices_origin";
  // Off or not answering: skip it for a few seconds rather than make every query wait to find out.
  // Busy (503) and refused (4xx) are about one query, so the next one still goes to the origin.
  if (error instanceof HistoryOriginError && (originUnreachable(error) || error.category === "history_origin_timeout")) {
    boxHealth.downUntil = Date.now() + ORIGIN_RETRY_MS;
  }
}

const PAIR = Symbol("box_first_stmt");
type PairedStatement = Statement & {readonly [PAIR]: {origin: Statement; backup: Statement}};

export function createBoxFirstDb(origin: Database, backup: Database, trace: BoxFirstTrace): Database {
  async function run<T>(ask: () => Promise<T>, fallback: () => Promise<T>): Promise<T> {
    if (Date.now() >= boxHealth.downUntil) {
      try {
        const answer = await ask();
        trace.origin++;
        return answer;
      } catch (error) {
        noteFailure(trace, error);
      }
    } else {
      trace.failure ??= "notices_origin_down";
    }
    trace.backup++;
    return fallback();
  }
  return {
    prepare(sql: string) {
      return {
        bind(...values: unknown[]): Statement {
          const pair = {origin: origin.prepare(sql).bind(...values), backup: backup.prepare(sql).bind(...values)};
          const statement: PairedStatement = {
            [PAIR]: pair,
            all: <T>() => run(() => pair.origin.all<T>(), () => pair.backup.all<T>()),
          };
          return statement;
        },
      };
    },
    // The whole batch goes to one side, so its statements still read one snapshot.
    batch(statements: Statement[]) {
      const pairs = statements.map(s => (s as PairedStatement)[PAIR]);
      return run(
        () => origin.batch!(pairs.map(p => p.origin)),
        () => backup.batch ? backup.batch(pairs.map(p => p.backup)) : Promise.all(pairs.map(p => p.backup.all())),
      );
    },
  };
}

/** The notices database for one request. `backup` is D1. */
export function noticesDb(env: BoxEnv, backup: Database, trace: BoxFirstTrace, headers?: Record<string, string>): Database {
  if (!noticesOriginEnabled(env)) return backup;
  const origin = createRemoteHistoryDb(env.HISTORY_ORIGIN_URL!.trim().replace(/\/+$/, "") + "/notices", env.ORIGIN_SECRET!, {
    timeoutMs: NOTICES_ORIGIN_TIMEOUT_MS, fetchImpl: env.NOTICES_ORIGIN_FETCH, headers,
  });
  return createBoxFirstDb(origin, backup, trace);
}

/** The attachment bundles for one request. `backup` is R2. */
export function attachmentsBucket(env: BoxEnv, backup: AttachmentsBucket | undefined, trace: BoxFirstTrace): AttachmentsBucket | undefined {
  if (!backup || !noticesOriginEnabled(env)) return backup;
  const base = env.HISTORY_ORIGIN_URL!.trim().replace(/\/+$/, "") + "/attachments/";
  return {
    async get(key: string) {
      if (Date.now() >= boxHealth.downUntil) {
        try {
          const response = await (env.NOTICES_ORIGIN_FETCH ?? fetch)(base + key.split("/").map(encodeURIComponent).join("/"), {
            headers: {"X-Origin-Auth": env.ORIGIN_SECRET!, "User-Agent": "1102tools-sam-worker/1.0"},
            signal: AbortSignal.timeout(NOTICES_ORIGIN_TIMEOUT_MS),
          });
          if (response.ok || response.status === 404) {
            // Read in full here, so a connection lost half way still falls back.
            const body = response.ok ? await response.arrayBuffer() : (await response.body?.cancel(), null);
            trace.origin++;
            return body && {body: new Response(body).body};
          }
          await response.body?.cancel().catch(() => {});
          throw new HistoryOriginError("history_origin_http", `Attachments origin returned HTTP ${response.status}.`, response.status);
        } catch (error) {
          noteFailure(trace, error instanceof HistoryOriginError ? error
            : new HistoryOriginError((error as Error)?.name === "TimeoutError" ? "history_origin_timeout" : "history_origin", "Attachments origin request failed."));
        }
      } else {
        trace.failure ??= "notices_origin_down";
      }
      trace.backup++;
      return backup.get(key);
    },
  };
}

/** One line per request that needed Cloudflare's copies: a category only, never request text. */
export function logBackup(trace: BoxFirstTrace, where: string): void {
  if (trace.backup) console.log(JSON.stringify({event: "notices_backup", service: "sam-gov", tool: where, error: trace.failure ?? "unknown", queries: trace.backup}));
}
