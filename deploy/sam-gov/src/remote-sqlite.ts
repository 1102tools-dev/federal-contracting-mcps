import type {Database, Statement} from "./public-types.ts";

export type HistoryOriginErrorCategory =
  | "history_origin_timeout"
  | "history_origin_http"
  | "history_origin";

export class HistoryOriginError extends Error {
  readonly category: HistoryOriginErrorCategory;
  readonly status?: number;
  /** For a refused query (HTTP 400): the start of the origin's reason, such as "no such table: x". Never logged. */
  readonly detail?: string;
  /** The origin answered, and every search slot was taken. */
  busy = false;

  constructor(category: HistoryOriginErrorCategory, message: string, status?: number, detail?: string) {
    super(message);
    this.name = "HistoryOriginError";
    this.category = category;
    this.status = status;
    this.detail = detail;
  }
}

export interface RemoteSqliteOptions {
  timeoutMs?: number;
  fetchImpl?: typeof fetch;
  retentionYears?: number;
  /** One time budget (ms) shared by every request this client sends: each request gets what is left of it, capped
   *  at timeoutMs, and none starts once it is spent. Unset: each request gets timeoutMs. */
  budgetMs?: number;
  /** How long (ms) a request waits in line, asking again, while the origin answers that every search slot is taken.
   *  Unset: a busy answer is final. For a database with no backup to turn to. */
  busyWaitMs?: number;
  /** Extra request headers (the tool call's request ID, which the origin gateway logs as rid). */
  headers?: Record<string, string>;
}

const REMOTE_STMT = Symbol("remote_sqlite_stmt");
const DEFAULT_TIMEOUT_MS = 12_000;
/** Archive searches wait this long for a free search slot. A burst becomes a few seconds' wait instead of an error. */
export const ARCHIVE_BUSY_WAIT_MS = 10_000;

interface RemoteBoundStatement extends Statement {
  readonly [REMOTE_STMT]: {sql: string; params: unknown[]};
}

/** True when the origin server cannot be reached at all (powered off, tunnel down, or its container gone), as
 *  opposed to busy (503), out of time (504, or the Worker's own timeout) or refusing the query (4xx). */
export function originUnreachable(error: {category: string; status?: number}): boolean {
  if (error.category.endsWith("_timeout")) return false;
  return error.status === undefined || (error.status >= 500 && error.status !== 503 && error.status !== 504);
}

/** One row by the shortest path: asks whether the archive answers, not what it holds. */
export const ARCHIVE_PROBE_SQL = "SELECT 1 AS ok FROM archived_opportunities LIMIT 1";
const ARCHIVE_PROBE_TIMEOUT_MS = 1_500;
/** Whether the archive's server answers, for a caller about to describe the archive from figures kept elsewhere.
 *  Slow or busy counts as reachable. */
export async function archiveReachable(historyDb: Database): Promise<boolean> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const probe = historyDb.prepare(ARCHIVE_PROBE_SQL).bind().all()
    .then(() => true, error => !(error instanceof HistoryOriginError && originUnreachable(error)));
  try {
    return await Promise.race([probe, new Promise<boolean>(resolve => {timer = setTimeout(() => resolve(true), ARCHIVE_PROBE_TIMEOUT_MS);})]);
  } finally {
    clearTimeout(timer);
  }
}

function isRemoteStatement(stmt: Statement): stmt is RemoteBoundStatement {
  return typeof stmt === "object" && stmt !== null && REMOTE_STMT in stmt;
}

/** D1-compatible read-only SQLite client targeting the Origin sam-history origin
 *  over Cloudflare Tunnel with X-Origin-Auth and atomic batch read snapshots. */
export function createRemoteHistoryDb(
  originUrl: string,
  originSecret: string,
  opts: RemoteSqliteOptions = {},
): Database {
  const endpoint = originUrl.replace(/\/+$/, "") + "/query";
  const timeoutMs = opts.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const fetchFn = opts.fetchImpl ?? fetch;
  const retentionYears = opts.retentionYears ?? 6;
  const deadline = opts.budgetMs === undefined ? undefined : performance.now() + opts.budgetMs;

  async function postQuery(payload: unknown): Promise<any> {
    const started = performance.now();
    let waited = false;
    for (;;) {
      try {
        const answer = await postOnce(payload);
        // Counts only: how long, never who or what.
        if (waited) console.log(JSON.stringify({event: "waited_in_line", wall: "shared", ms: Math.round(performance.now() - started)}));
        return answer;
      } catch (error) {
        // The origin holds a request about 2 s for a slot before it says it is busy, so each round is a real wait.
        const pause = 100 + Math.random() * 400;
        if (!(error instanceof HistoryOriginError) || !error.busy || performance.now() - started + pause >= (opts.busyWaitMs ?? 0)) throw error;
        waited = true;
        await new Promise(resolve => setTimeout(resolve, pause));
      }
    }
  }

  async function postOnce(payload: unknown): Promise<any> {
    const left = deadline === undefined ? timeoutMs : Math.ceil(Math.min(timeoutMs, deadline - performance.now()));
    if (left <= 0) throw new HistoryOriginError("history_origin_timeout", "History origin time budget spent.");
    let response: Response;
    try {
      response = await fetchFn(endpoint, {
        method: "POST",
        headers: {
          ...opts.headers,
          "Content-Type": "application/json",
          "X-Origin-Auth": originSecret,
          "User-Agent": "1102tools-sam-worker/1.0",
        },
        body: JSON.stringify(payload),
        signal: AbortSignal.timeout(left),
      });
    } catch (err) {
      const name = err instanceof Error ? err.name : "";
      const msg = err instanceof Error ? err.message : "";
      if (name === "TimeoutError" || name === "AbortError" || /timed? ?out|abort/i.test(msg)) {
        throw new HistoryOriginError("history_origin_timeout", "History origin request timed out.");
      }
      throw new HistoryOriginError("history_origin", "History origin request failed.");
    }

    if (!response.ok) {
      if (response.status === 400) {
        const detail = (await response.text().catch(() => "")).slice(0, 300);
        throw new HistoryOriginError("history_origin_http", `History origin returned HTTP ${response.status}.`, response.status, detail);
      }
      if (response.status === 503) {
        const text = (await response.text().catch(() => "")).slice(0, 300);
        const error = new HistoryOriginError("history_origin_http", "History origin returned HTTP 503.", 503);
        error.busy = text.includes("Origin busy");
        throw error;
      }
      await response.body?.cancel().catch(() => {});
      if (response.status === 504) {
        throw new HistoryOriginError("history_origin_timeout", "History origin query timed out.", 504);
      }
      throw new HistoryOriginError("history_origin_http", `History origin returned HTTP ${response.status}.`, response.status);
    }

    let data: unknown;
    try {
      data = await response.json();
    } catch {
      throw new HistoryOriginError("history_origin", "History origin returned invalid JSON.");
    }
    return data;
  }

  return {
    retentionYears,
    prepare(sql: string) {
      return {
        bind(...values: unknown[]): Statement {
          const spec = {sql, params: values};
          const stmt: RemoteBoundStatement = {
            [REMOTE_STMT]: spec,
            async all<T = Record<string, unknown>>(): Promise<{results: T[]}> {
              const data = await postQuery(spec);
              if (!data || typeof data !== "object" || !Array.isArray((data as {results?: unknown}).results)) {
                throw new HistoryOriginError("history_origin", "History origin returned malformed query response.");
              }
              return {results: (data as {results: T[]}).results};
            },
          };
          return stmt;
        },
      };
    },
    async batch(statements: Statement[]): Promise<{results: any[]}[]> {
      if (!statements.length) return [];
      if (!statements.every(isRemoteStatement)) {
        return Promise.all(statements.map(s => s.all()));
      }
      const data = await postQuery({batch: statements.map(s => s[REMOTE_STMT])});
      const items = (data as {batch?: unknown})?.batch;
      if (!Array.isArray(items) || items.length !== statements.length) {
        throw new HistoryOriginError("history_origin", "History origin returned malformed batch response.");
      }
      return items.map(item => {
        if (!item || typeof item !== "object" || !Array.isArray((item as {results?: unknown}).results)) {
          throw new HistoryOriginError("history_origin", "History origin returned malformed batch item.");
        }
        return {results: (item as {results: any[]}).results};
      });
    },
  };
}
