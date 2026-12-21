import {createRemoteHistoryDb, HistoryOriginError} from "./remote-sqlite.ts";
import type {Database, Statement} from "./public-types.ts";
import {REQUEST_ID_HEADER} from "../../shared/edge.ts";

/** The origin server's SAM.gov public copy: entities (monthly public file + daily Entity Management API
 *  updates) and exclusions (SAM.gov's daily public exclusions file), in one database with its own name index.
 *  Each dataset has its own switch (ENTITY_ORIGIN, EXCLUSION_ORIGIN). While a switch is on the origin is read
 *  first and D1 answers while the origin is unreachable, labeled degraded. The fallback is one entry per
 *  dataset in D1_FALLBACK: once the origin copy is proven, setting it to false makes an unreachable origin an
 *  error ("temporarily unavailable") instead of a D1 answer, with no other change. */
export class EntityOriginError extends Error {
  readonly category: string;
  /** The origin's HTTP status, when it answered with one (400 refused, 503 busy, 504 query timed out). */
  readonly status?: number;
  /** For a refused query (HTTP 400): the start of the origin's reason. Never logged. */
  readonly detail?: string;
  constructor(category: string, status?: number, detail?: string) {
    super("Entity origin unavailable.");
    this.name = "EntityOriginError";
    this.category = category;
    this.status = status;
    this.detail = detail;
  }
}

/** True when sending the same request again cannot help: the origin refused it (4xx), was busy (503) or ran out of
 *  time (504, or the Worker's own timeout, while the origin may still be running the first query). A network
 *  failure with no answer may be retried once. */
export function entityOriginFinal(error: EntityOriginError): boolean {
  return error.status !== undefined || error.category === "entity_origin_timeout";
}

/** Each origin request's limit. The origin stops a query at 8 s; the Worker stops waiting at 6 s. */
export const ENTITY_ORIGIN_TIMEOUT_MS = 6_000;
/** All origin requests of one tool call, its retry included, share this budget, so a slow origin is never sent a
 *  second heavy query while it may still be running the first. */
export const ENTITY_ORIGIN_BUDGET_MS = 8_000;
export const ENTITY_ORIGIN_DEGRADED_NOTE = "The daily-updated SAM.gov entity copy is temporarily unavailable, so this answer comes from the monthly public file (degraded): registrations renewed, changed or excluded since that file are not reflected. Confirm on SAM.gov or try again shortly.";

export const EXCLUSION_ORIGIN_DEGRADED_NOTE = "The origin server's SAM.gov exclusions copy is temporarily unavailable, so this answer comes from the backup copy of SAM.gov's public exclusions file (degraded); it can be a day behind. Check file_date, and confirm on SAM.gov or try again shortly.";

export type OriginDataset = "entities" | "exclusions";
type OriginEnv = {ENTITY_ORIGIN?: string; EXCLUSION_ORIGIN?: string; HISTORY_ORIGIN_URL?: string; ORIGIN_SECRET?: string};

/** Whether D1 still answers while the origin copy of a dataset is unreachable. Kept until each copy is proven;
 *  removing the fallback is then this one change (the code paths and tests for false are already in place). */
export const D1_FALLBACK: Readonly<Record<OriginDataset, boolean>> = {entities: false, exclusions: false};

export const ORIGIN_DEGRADED_NOTES: Readonly<Record<OriginDataset, string>> = {
  entities: ENTITY_ORIGIN_DEGRADED_NOTE,
  exclusions: EXCLUSION_ORIGIN_DEGRADED_NOTE,
};

/** True when the Worker should read this dataset from the origin server (its switch is "on" and the origin is configured). */
export function originEnabled(env: OriginEnv, dataset: OriginDataset): boolean {
  const flag = dataset === "entities" ? env.ENTITY_ORIGIN : env.EXCLUSION_ORIGIN;
  return flag?.trim().toLowerCase() === "on" && Boolean(env.HISTORY_ORIGIN_URL?.trim() && env.ORIGIN_SECRET?.trim());
}

/** True when the Worker should read entities from the origin server. */
export const entityOriginEnabled = (env: OriginEnv) => originEnabled(env, "entities");
/** True when the Worker should read exclusions from the origin server. */
export const exclusionOriginEnabled = (env: OriginEnv) => originEnabled(env, "exclusions");

/** Read-only client for the origin's entity query server (the gateway routes /entities/query to it). Every
 *  origin failure surfaces as EntityOriginError, never HistoryOriginError (that one means the opportunity archive). */
export function createEntityOriginDb(originUrl: string, originSecret: string, fetchImpl?: typeof fetch,
  options: {timeoutMs?: number; budgetMs?: number; requestId?: string} = {}): Database {
  const remote = createRemoteHistoryDb(originUrl.replace(/\/+$/, "") + "/entities", originSecret, {
    timeoutMs: options.timeoutMs ?? ENTITY_ORIGIN_TIMEOUT_MS, budgetMs: options.budgetMs ?? ENTITY_ORIGIN_BUDGET_MS, fetchImpl,
    headers: options.requestId ? {[REQUEST_ID_HEADER]: options.requestId} : undefined,
  });
  const translate = (error: unknown): never => {
    if (error instanceof HistoryOriginError) throw new EntityOriginError(error.category.replace("history_origin", "entity_origin"), error.status, error.detail);
    throw error;
  };
  return {
    prepare(sql: string) {
      return {
        bind(...values: unknown[]): Statement {
          const statement = remote.prepare(sql).bind(...values);
          // Keeps the remote statement's own fields, so a batch of these goes to the origin as one request.
          return {...statement, all: <T>() => statement.all<T>().catch(translate)};
        },
      };
    },
    // One request for the whole batch ({batch: [...]}), read in one snapshot, as D1 runs a batch.
    batch: (statements: Statement[]) => remote.batch!(statements).catch(translate),
  };
}

/** Marks a fallback answer: a note every reader sees, and a flag. The note's "temporarily unavailable" also
 *  keeps the answer out of the answer cache. */
export function markDegraded(data: unknown, notes: string[] = [ENTITY_ORIGIN_DEGRADED_NOTE]): unknown {
  if (!data || typeof data !== "object" || Array.isArray(data)) return data;
  const record = data as Record<string, unknown>;
  const existing = Array.isArray(record.notes) ? record.notes : [];
  return {...record, degraded: true, notes: [...notes, ...existing]};
}

/** Runs a tool on the origin; when the origin cannot answer, on D1 (marked degraded with the notes of the
 *  datasets that fell back), or, with no fallback, the origin's error stands. */
export async function withOriginFallback<T>(origin: () => Promise<T>, fallback: (() => Promise<T>) | undefined,
  notes: string[], log: (category: string) => void = () => {}): Promise<T | unknown> {
  try {
    return await origin();
  } catch (error) {
    if (!(error instanceof EntityOriginError) || !fallback) throw error;
    log(error.category);
    return markDegraded(await fallback(), notes);
  }
}

/** Runs an entity tool on the origin, or on D1 (marked degraded) when the origin cannot answer. */
export const withEntityFallback = <T>(origin: () => Promise<T>, fallback: () => Promise<T>, log?: (category: string) => void) =>
  withOriginFallback(origin, fallback, [ENTITY_ORIGIN_DEGRADED_NOTE], log);
