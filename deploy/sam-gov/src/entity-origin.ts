import {createRemoteHistoryDb, HistoryOriginError} from "./remote-sqlite.ts";
import type {Database, Statement} from "./public-types.ts";

/** The origin server's SAM.gov entity copy (monthly public file + daily Entity Management API updates) is
 *  read first; D1's monthly copy answers while the origin is unreachable, labeled degraded. */
export class EntityOriginError extends Error {
  readonly category: string;
  constructor(category: string) {
    super("Entity origin unavailable.");
    this.name = "EntityOriginError";
    this.category = category;
  }
}

export const ENTITY_ORIGIN_TIMEOUT_MS = 6_000;
export const ENTITY_ORIGIN_DEGRADED_NOTE = "The daily-updated SAM.gov entity copy is temporarily unavailable, so this answer comes from the monthly public file (degraded): registrations renewed, changed or excluded since that file are not reflected. Confirm on SAM.gov or try again shortly.";

/** True when the Worker should read entities and exclusions from the origin server. */
export function entityOriginEnabled(env: {ENTITY_ORIGIN?: string; HISTORY_ORIGIN_URL?: string; ORIGIN_SECRET?: string}): boolean {
  return env.ENTITY_ORIGIN?.trim().toLowerCase() === "on" && Boolean(env.HISTORY_ORIGIN_URL?.trim() && env.ORIGIN_SECRET?.trim());
}

/** Read-only client for the origin's entity query server (the gateway routes /entities/query to it). Every
 *  origin failure surfaces as EntityOriginError, never HistoryOriginError (that one means the opportunity archive). */
export function createEntityOriginDb(originUrl: string, originSecret: string, fetchImpl?: typeof fetch): Database {
  const remote = createRemoteHistoryDb(originUrl.replace(/\/+$/, "") + "/entities", originSecret, {timeoutMs: ENTITY_ORIGIN_TIMEOUT_MS, fetchImpl});
  const translate = (error: unknown): never => {
    if (error instanceof HistoryOriginError) throw new EntityOriginError(error.category.replace("history_origin", "entity_origin"));
    throw error;
  };
  return {
    prepare(sql: string) {
      return {
        bind(...values: unknown[]): Statement {
          const statement = remote.prepare(sql).bind(...values);
          return {all: <T>() => statement.all<T>().catch(translate)};
        },
      };
    },
    batch: (statements: Statement[]) => Promise.all(statements.map(s => s.all())),
  };
}

/** Marks a fallback answer: a note every reader sees, and a flag. The note's "temporarily unavailable" also
 *  keeps the answer out of the answer cache. */
export function markDegraded(data: unknown): unknown {
  if (!data || typeof data !== "object" || Array.isArray(data)) return data;
  const record = data as Record<string, unknown>;
  const notes = Array.isArray(record.notes) ? record.notes : [];
  return {...record, degraded: true, notes: [ENTITY_ORIGIN_DEGRADED_NOTE, ...notes]};
}

/** Runs an entity tool on the origin, or on D1 (marked degraded) when the origin cannot answer. */
export async function withEntityFallback<T>(origin: () => Promise<T>, fallback: () => Promise<T>, log: (category: string) => void = () => {}): Promise<T | unknown> {
  try {
    return await origin();
  } catch (error) {
    if (!(error instanceof EntityOriginError)) throw error;
    log(error.category);
    return markDegraded(await fallback());
  }
}
