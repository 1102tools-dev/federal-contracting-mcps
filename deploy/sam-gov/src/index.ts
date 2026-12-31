import {publicDocs} from "./public-docs.ts";
import {explorerCorsHeaders, handleExplorerApi} from "./explorer-api.ts";
import {handleAlertsApi, runNightlyAlerts, withAlertCors} from "./alerts.ts";
import {mintRequestId, rateLimited, REQUEST_ID_HEADER, withToolCallLog, withinExactLimit, withinLimit, withinLocalLimit, type ToolCallRecord} from "../../shared/edge.ts";
export {RateCounter} from "../../shared/rate-counter.ts";
import {ARCHIVED_NOTICE_DOWN, getPartialDataStatus, HANDLERS, TOOLS, ToolError, loadingMarkerFresh, type Database} from "./tools.ts";
import type {AttachmentsBucket} from "./attachments.ts";
import {attachmentIndexDb} from "./attachment-search.ts";
import {attachmentsBucket, logBackup, noticesDb, noticesOriginEnabled, type BoxFirstTrace} from "./box-first.ts";
import {ARCHIVE_BUSY_WAIT_MS, createRemoteHistoryDb, HistoryOriginError, originUnreachable} from "./remote-sqlite.ts";
import {createEntityOriginDb, D1_FALLBACK, EntityOriginError, entityOriginFinal, ORIGIN_DEGRADED_NOTES, originEnabled, withOriginFallback, type OriginDataset} from "./entity-origin.ts";

// Stateless MCP over streamable HTTP with JSON responses. Every tool reads the origin server's copies;
// D1 (active notices) and R2 (attachment text) answer only while that server cannot (box-first.ts).
// No session state, no SAM.gov API key.

const SERVER_VERSION = "1.3.54";
const PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const MAX_BODY_BYTES = 65536;

// D1 read replication: a session lets reads go to the nearest replica.
// Writes come only from the GitHub load jobs, so replica lag of a few seconds
// after a load is fine. Test doubles without withSession use the database as is.
type ReplicatedDatabase = Database & {withSession?(constraint: "first-unconstrained"): Database};

const readSession = (db: ReplicatedDatabase): Database => db.withSession?.("first-unconstrained") ?? db;

// Answer cache: Cloudflare's per-location cache. Identical questions skip D1,
// which absorbs bursts such as scheduled agents asking for today's notices.
// Entries are filed under a SHA-256 fingerprint of the tool, its arguments, the
// release and the load stamp of the data the tool reads; only successful
// answers are stored. A new load changes the stamp, so older answers are never
// served again. Data status keeps a short fixed lifetime.
const CACHE_SECONDS: Record<string, number> = {
  get_data_status: 60,
  search_opportunities: 300,
  get_opportunity: 3600,
  // The index follows the attachment files a little later than their stamp says.
  search_attachments: 300,
  summarize_opportunities: 300,
  search_entities: 3600,
  search_exclusions: 3600,
};
const LOAD_KEYED: Record<string, "opportunities" | "public"> = {
  search_opportunities: "opportunities",
  get_opportunity: "opportunities",
  search_attachments: "opportunities",
  summarize_opportunities: "opportunities",
  search_entities: "public",
  search_exclusions: "public",
};
type AnswerCache = {match(key: Request): Promise<Response | undefined>; put(key: Request, response: Response): Promise<void>};

// Both loaders write these stamps after their data, so a stamp never names a
// load that is still being written. Read from the same side as the answer (the
// origin server, or D1 while it is off), which is then at least as new as the
// stamp. Each side loads SAM.gov's file itself, so their stamps differ and one
// side's cached answers are never given for the other. Null (not loaded, mid-refresh or
// unreadable) means no caching for this call. The opportunities loader marks a
// load in progress with loading_started_at; while that marker is fresh, answers
// could mix old and new rows, so none are cached.
const STAMP_MEM_TTL_MS = 30_000;
// The origin's entity and exclusion copy changes at most a few times a day (the daily SAM.gov updates), and every
// stamp read is an origin round trip: remembered for 5 minutes, so a new load reaches answers within 5 minutes.
const ORIGIN_STAMP_MEM_TTL_MS = 5 * 60_000;
const stampMemCache = new Map<string, {value: string; expiresAt: number}>();

async function getLoadStamp(
  useMemCache: boolean,
  kind: "opportunities" | "public",
  db: Database,
  now: Date,
  historyDb?: Database,
  historyDbOlder?: Database,
  backend = "",
): Promise<string | null> {
  const memKey = `${kind}:${backend}:${historyDb ? 1 : 0}:${historyDbOlder ? 1 : 0}`;
  if (useMemCache) {
    const hit = stampMemCache.get(memKey);
    if (hit && hit.expiresAt > Date.now()) return hit.value;
  }
  const val = await loadStamp(kind, db, now, historyDb, historyDbOlder).catch(() => null);
  if (useMemCache && val !== null) {
    stampMemCache.set(memKey, {value: val, expiresAt: Date.now() + (backend === "entity-origin" ? ORIGIN_STAMP_MEM_TTL_MS : STAMP_MEM_TTL_MS)});
  }
  return val;
}

/** When the attachments job last uploaded new or re-extracted text (R2 `_status.json` changed_at), so cached
 *  get_opportunity answers (up to an hour) are not served after new attachment text lands. "" when unknown. */
export async function attachmentsStamp(useMemCache: boolean, bucket: AttachmentsBucket | undefined): Promise<string> {
  if (!bucket) return "";
  if (useMemCache) {
    const hit = stampMemCache.get("attachments");
    if (hit && hit.expiresAt > Date.now()) return hit.value;
  }
  let value = "";
  try {
    const obj = await bucket.get("_status.json");
    if (obj?.body) {
      const st = JSON.parse(await new Response(obj.body).text()) as {changed_at?: unknown; last_run_at?: unknown};
      value = typeof st?.changed_at === "string" ? st.changed_at : "";
    }
  } catch { /* unknown: the answer cache keys on the data load alone, as before */ }
  if (useMemCache) stampMemCache.set("attachments", {value, expiresAt: Date.now() + STAMP_MEM_TTL_MS});
  return value;
}

export async function loadStamp(kind: "opportunities" | "public", db: Database, now = new Date(), historyDb?: Database, historyDbOlder?: Database): Promise<string | null> {
  if (kind === "opportunities") {
    const actOnlyRes = await db.prepare(
      `SELECT (SELECT value FROM load_status WHERE key = 'loaded_at') AS loaded_at,
         (SELECT value FROM load_status WHERE key = 'loading_started_at') AS loading_started_at,
         (SELECT value FROM load_status WHERE key = 'archive_loaded_stamp') AS archive_loaded_stamp,
         (SELECT value FROM load_status WHERE key = 'archive_loading_started_at') AS archive_loading_started_at,
         (SELECT value FROM load_status WHERE key = 'load_incomplete') AS load_incomplete`
    ).bind().all<{
      loaded_at: string | null;
      loading_started_at: string | null;
      load_incomplete?: string | null;
      archive_loaded_stamp?: string | null;
      archive_loading_started_at?: string | null;
    }>();
    const row = actOnlyRes.results[0];
    if (!row?.loaded_at || loadingMarkerFresh(row.loading_started_at, now)) return null;
    // A load that stopped part-way left rows from two files under the same loaded_at; answers cached
    // before it would be served without the incomplete-load note, so nothing is cached until the next load.
    if (row.load_incomplete) return null;
    if (!historyDb && !historyDbOlder) return row.loaded_at;
    if (loadingMarkerFresh(row.archive_loading_started_at, now)) return null;
    if (row.archive_loaded_stamp) {
      try {
        const archParts = JSON.parse(row.archive_loaded_stamp) as (string | null)[];
        if (Array.isArray(archParts)) {
          if (historyDbOlder && archParts[1]) return JSON.stringify([row.loaded_at, archParts[0] ?? null, archParts[1]]);
          if (!historyDbOlder && historyDb && archParts[0]) return JSON.stringify([row.loaded_at, archParts[0]]);
        }
      } catch { /* fall through to direct shard query */ }
    }
    const [histRes, olderRes] = await Promise.all([
      historyDb
        ? historyDb.prepare(`SELECT (SELECT value FROM history_status WHERE key = 'loaded_at') AS loaded_at,
            (SELECT value FROM history_status WHERE key = 'loading_started_at') AS loading_started_at`).bind().all<{loaded_at: string | null; loading_started_at: string | null}>()
        : Promise.resolve({results: [] as {loaded_at: string | null; loading_started_at: string | null}[]}),
      historyDbOlder
        ? historyDbOlder.prepare(`SELECT (SELECT value FROM history_status WHERE key = 'loaded_at') AS loaded_at,
            (SELECT value FROM history_status WHERE key = 'loading_started_at') AS loading_started_at`).bind().all<{loaded_at: string | null; loading_started_at: string | null}>()
        : Promise.resolve({results: [] as {loaded_at: string | null; loading_started_at: string | null}[]}),
    ]);
    const hrow = histRes.results[0];
    if (hrow && loadingMarkerFresh(hrow.loading_started_at, now)) return null;
    const orow = olderRes.results[0];
    if (orow && loadingMarkerFresh(orow.loading_started_at, now)) return null;
    if (orow?.loaded_at) return JSON.stringify([row.loaded_at, hrow?.loaded_at ?? null, orow.loaded_at]);
    return hrow?.loaded_at ? JSON.stringify([row.loaded_at, hrow.loaded_at]) : row.loaded_at;
  }
  const {results} = await db.prepare(`SELECT s.kind, s.sha256, s.loaded_at,
    EXISTS(SELECT 1 FROM public_refresh_runs r WHERE r.kind = s.kind AND r.state = 'applying') AS refreshing
    FROM extract_status s ORDER BY s.kind`).bind().all<{kind: string; sha256: string; loaded_at: string; refreshing: number}>();
  if (!results.length || results.some(r => r.refreshing)) return null;
  return JSON.stringify(results.map(r => [r.kind, r.sha256, r.loaded_at]));
}

function stable(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(stable);
  if (value && typeof value === "object") return Object.fromEntries(Object.keys(value).sort().map(k => [k, stable((value as Record<string, unknown>)[k])]));
  return value;
}

export async function answerKey(name: string, args: unknown, release: string, stamp = ""): Promise<Request> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify([release, stamp, name, stable(args)])));
  const hex = [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, "0")).join("");
  return new Request(`https://answer-cache.sam.1102tools.com/${hex}`);
}

export interface Env {
  DB: ReplicatedDatabase;
  HISTORY_DB?: ReplicatedDatabase;
  HISTORY_DB_OLDER?: ReplicatedDatabase;
  HISTORY_ORIGIN_URL?: string;
  ORIGIN_SECRET?: string;
  // Unbound since 2026-12-21 (entities and exclusions read the origin copy only); kept typed for tests and local runs.
  ENTITY_DB: ReplicatedDatabase;
  // "on": entities are read from the origin server's daily-updated copy (at
  // HISTORY_ORIGIN_URL/entities). No D1 fallback (D1_FALLBACK): an unreachable origin is an error.
  ENTITY_ORIGIN?: string;
  // "on": exclusions are read from the same origin copy (SAM.gov's daily public exclusions file, with
  // its own name index). No D1 fallback either.
  EXCLUSION_ORIGIN?: string;
  ENTITY_ORIGIN_FETCH?: typeof fetch; // tests only
  // "on": active notices and attachment text are read from the origin server's copies first, and from DB (D1)
  // and ATTACHMENTS_R2 only while the origin cannot answer.
  NOTICES_ORIGIN?: string;
  NOTICES_ORIGIN_FETCH?: typeof fetch; // tests only
  // Trigram name index for ENTITY_DB, kept in its own database. Unbound like ENTITY_DB; tests and local runs only.
  NAME_INDEX_DB?: ReplicatedDatabase;
  ALERTS_DB?: ReplicatedDatabase;
  ATTACHMENTS_R2?: AttachmentsBucket;
  AWS_SES_ACCESS_KEY_ID?: string;
  AWS_SES_SECRET_ACCESS_KEY?: string;
  ALERTS_SIGNING_SECRET?: string;
  // Optional: when set, POST /api/explorer/alerts/subscribe verifies a Turnstile token.
  TURNSTILE_SECRET_KEY?: string;
  // Per-address cap on alert sign-ups (5 a minute), separate from REQUEST_LIMITER.
  ALERT_SUBSCRIBE_LIMITER?: {limit(options: {key: string}): Promise<{success: boolean}>};
  REQUEST_LIMITER: {limit(options: {key: string}): Promise<{success: boolean}>};
  AI_LIMITER?: {limit(options: {key: string}): Promise<{success: boolean}>};
  // SES configuration set named on every send, and the SNS topic its bounce
  // and complaint events arrive from (POST /api/explorer/alerts/ses-events).
  SES_CONFIGURATION_SET?: string;
  SES_EVENTS_TOPIC_ARN?: string;
  // Exact per-minute tool-call tallies (deploy/shared/rate-counter.ts), also
  // the exact per-IP alert sign-up count.
  RATE_COUNTER?: {idFromName(name: string): unknown; get(id: unknown): {fetch(input: string, init?: RequestInit): Promise<Response>}};
  RELEASE_SHA?: string;
  MONITOR_SECRET?: string;
  // Cloudflare Workers Analytics Engine (90-day retention, non-PII call metrics).
  METRICS?: {writeDataPoint(event?: {blobs?: string[]; doubles?: number[]; indexes?: string[]}): void};
  ANSWER_CACHE?: AnswerCache; // tests only; production uses caches.default
}

/** env with DB replaced by the box-first notices database, for code that only reads notices from env.DB (alerts). */
const withNoticesDb = (env: Env): Env => ({...env, DB: noticesDb(env, readSession(env.DB), {origin: 0, backup: 0})});

type Message = {jsonrpc?: unknown; id?: unknown; method?: unknown; params?: any};

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {status, headers: {"Content-Type": "application/json"}});
const rpcError = (id: unknown, code: number, message: string) => ({jsonrpc: "2.0", id: id ?? null, error: {code, message}});

async function readBounded(request: Request): Promise<string | null> {
  const reader = request.body?.getReader();
  if (!reader) return "";
  const chunks: Uint8Array[] = [];
  let size = 0;
  for (;;) {
    const {done, value} = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > MAX_BODY_BYTES) {
      await reader.cancel();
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
  return new TextDecoder().decode(out);
}

/** What kind of failure a tool call hit, for the log; never the message text. */
export function failureCategory(error: unknown): string {
  if (error instanceof HistoryOriginError || error instanceof EntityOriginError) return error.category;
  const message = error instanceof Error ? error.message : String(error);
  if (/timed? ?out|timeout/i.test(message)) return "d1_timeout";
  if (/D1_/.test(message)) return "d1";
  return error instanceof Error ? error.name : "unknown";
}

/** Where archived opportunities are read: the origin server, D1, or nowhere. */
export function historyBackend(env: Env): "origin" | "d1" | "none" {
  if (env.HISTORY_ORIGIN_URL?.trim() && env.ORIGIN_SECRET?.trim()) return "origin";
  return env.HISTORY_DB || env.HISTORY_DB_OLDER ? "d1" : "none";
}

/** Resolves the active history backend: unified Origin SQLite origin when configured,
 *  falling back to Cloudflare D1 HISTORY_DB / HISTORY_DB_OLDER bindings. */
export function resolveHistoryDbs(env: Env): {
  historyDb?: Database;
  historyDbOlder?: Database;
  backend: "origin" | "d1" | "none";
} {
  const originUrl = env.HISTORY_ORIGIN_URL?.trim();
  const originSecret = env.ORIGIN_SECRET?.trim();
  if (originUrl && originSecret) {
    return {
      historyDb: createRemoteHistoryDb(originUrl, originSecret, {busyWaitMs: ARCHIVE_BUSY_WAIT_MS}),
      historyDbOlder: undefined,
      backend: "origin",
    };
  }
  const historyDb = env.HISTORY_DB && readSession(env.HISTORY_DB);
  const historyDbOlder = env.HISTORY_DB_OLDER && readSession(env.HISTORY_DB_OLDER);
  return {
    historyDb,
    historyDbOlder,
    backend: historyDb || historyDbOlder ? "d1" : "none",
  };
}

export type OpportunityScope = "active" | "active_enriched" | "archived" | "archived_older";
export type ArchiveYield = "archived_only" | "both" | "active_only";
export interface CallTrace {
  cache?: "hit" | "miss";
  scope?: OpportunityScope;
  archiveYield?: ArchiveYield;
  edits?: boolean;
  params?: string[];
  rateLimited?: boolean;
  /** "origin" when the origin server's copies answered; "backup" when notices or attachments needed D1 or R2. */
  backend?: "origin" | "backup";
  /** This call's request ID, sent to the origin (its gateway logs it as rid) and logged on the tool_call line. */
  requestId?: string;
}

// Per-tool allowlist of schema parameter names so telemetry can never log
// arbitrary client-supplied keys.
const TOOL_PARAM_KEYS = new Map<string, Set<string>>(
  TOOLS.map(t => [t.name, new Set(Object.keys((t.inputSchema as {properties?: Record<string, unknown>}).properties ?? {}))]),
);

/** Sorted non-empty schema parameter names passed to a tool call (never values). */
export function usedParamKeys(name: string, args: Record<string, unknown>): string[] {
  const allowed = TOOL_PARAM_KEYS.get(name);
  if (!allowed) return [];
  const keys: string[] = [];
  for (const [k, v] of Object.entries(args)) {
    if (!allowed.has(k)) continue;
    if (v === undefined || v === null || v === "" || v === false) continue;
    if (Array.isArray(v) && v.length === 0) continue;
    keys.push(k);
  }
  return keys.sort();
}

const wantsArchived = (args: Record<string, unknown>): boolean =>
  args.include_archived === true || args.include_archived === "true";

/** Coarse, non-PII scope label for opportunity tool-call telemetry:
 * - search/summarize: active | archived | archived_older (posted_from < 3y cutoff)
 * - get_opportunity: archived (the notice itself is archived) | active_enriched
 *   (active notice with archived related_notices or change_history) | active */
export function opportunityScope(name: string, args: Record<string, unknown>, data: unknown, now = new Date()): OpportunityScope | undefined {
  if (name === "search_opportunities" || name === "summarize_opportunities") {
    if (!wantsArchived(args)) return "active";
    const cutoff = new Date(Date.UTC(now.getUTCFullYear() - 3, now.getUTCMonth(), now.getUTCDate())).toISOString().slice(0, 10);
    const postedFrom = typeof args.posted_from === "string" ? args.posted_from.trim() : "";
    return /^\d{4}-\d{2}-\d{2}$/.test(postedFrom) && postedFrom < cutoff ? "archived_older" : "archived";
  }
  if (name === "get_opportunity") {
    if (data && typeof data === "object" && !Array.isArray(data)) {
      const rec = data as Record<string, unknown>;
      if (rec.archived === true) return "archived";
      if (Array.isArray(rec.related_notices) && rec.related_notices.some(r => r && typeof r === "object" && (r as Record<string, unknown>).archived === true)) return "active_enriched";
      if ((Array.isArray(rec.revision_history) && rec.revision_history.length > 0) || (Array.isArray(rec.change_history) && rec.change_history.length > 0)) return "active_enriched";
    }
    return "active";
  }
  return undefined;
}

/** Whether a get_opportunity response surfaced tracked in-place edit history. */
export function opportunityEdits(name: string, data: unknown): boolean {
  if (name !== "get_opportunity" || !data || typeof data !== "object" || Array.isArray(data)) return false;
  const rec = data as Record<string, unknown>;
  return (Array.isArray(rec.revision_history) && rec.revision_history.length > 0) || (Array.isArray(rec.change_history) && rec.change_history.length > 0);
}

/** For include_archived searches/summaries, whether the archive actually
 * contributed matches: archived_only (pure rescue), both, or active_only. */
export function archiveYield(name: string, args: Record<string, unknown>, data: unknown): ArchiveYield | undefined {
  if ((name !== "search_opportunities" && name !== "summarize_opportunities") || !wantsArchived(args)) return undefined;
  if (!data || typeof data !== "object" || Array.isArray(data)) return undefined;
  const rec = data as Record<string, unknown>;
  if (typeof rec.active_matches !== "number" || typeof rec.archived_matches !== "number") return undefined;
  if (rec.active_matches === 0 && rec.archived_matches > 0) return "archived_only";
  if (rec.active_matches > 0 && rec.archived_matches > 0) return "both";
  if (rec.active_matches > 0 && rec.archived_matches === 0) return "active_only";
  return undefined;
}

function populateTrace(trace: CallTrace, name: string, args: Record<string, unknown>, data: unknown): void {
  trace.scope = opportunityScope(name, args, data);
  trace.archiveYield = archiveYield(name, args, data);
  if (opportunityEdits(name, data)) trace.edits = true;
}

/** Writes one non-PII data point to Workers Analytics Engine (90-day retention).
 * Schema:
 *   indexes: [tool]
 *   blobs:   [tool, client, scope, archive_yield, result, cache, params_csv, program]
 *   doubles: [ms, status, edits (0|1)] */
export function recordMetrics(record: ToolCallRecord, env: Env): void {
  if (!env.METRICS) return;
  env.METRICS.writeDataPoint({
    indexes: [record.tool],
    blobs: [
      record.tool,
      record.client,
      record.scope ?? "",
      record.archive_yield ?? "",
      record.result,
      record.cache ?? "",
      record.params ? record.params.join(",") : "",
      record.program ?? "",
    ],
    doubles: [record.ms, record.status, record.edits ? 1 : 0],
  });
}

export async function handleMessage(
  message: Message,
  env: Env,
  trace: CallTrace = {},
  waitUntil?: (promise: Promise<unknown>) => void,
  onCacheMiss?: () => Promise<boolean>,
): Promise<object | null> {
  const {id, method, params} = message;
  if (message.jsonrpc !== "2.0" || typeof method !== "string") return rpcError(id, -32600, "Invalid JSON-RPC request.");
  // Notifications (no id) get no response body.
  if (id === undefined) return null;
  switch (method) {
    case "initialize": {
      const requested = params?.protocolVersion;
      return {
        jsonrpc: "2.0", id,
        result: {
          protocolVersion: PROTOCOL_VERSIONS.includes(requested) ? requested : PROTOCOL_VERSIONS[0],
          capabilities: {tools: {listChanged: false}},
          serverInfo: {name: "sam-gov", version: SERVER_VERSION},
        },
      };
    }
    case "ping":
      return {jsonrpc: "2.0", id, result: {}};
    case "tools/list":
      return {jsonrpc: "2.0", id, result: {tools: TOOLS}};
    case "tools/call": {
      const name = params?.name;
      const args = params?.arguments ?? {};
      const handler = typeof name === "string" && Object.hasOwn(HANDLERS, name) ? HANDLERS[name] : undefined;
      if (!handler) return {jsonrpc: "2.0", id, result: {content: [{type: "text", text: `There's no tool named '${name}' on this server. Check the tool list for the right name.`}], isError: true}};
      if (typeof args !== "object" || Array.isArray(args)) {
        return {jsonrpc: "2.0", id, result: {content: [{type: "text", text: "arguments must be an object."}], isError: true}};
      }
      const argRecord = args as Record<string, unknown>;
      const usedParams = usedParamKeys(name, argRecord);
      if (usedParams.length) trace.params = usedParams;
      const box: BoxFirstTrace = {origin: 0, backup: 0};
      const originHeaders = trace.requestId ? {[REQUEST_ID_HEADER]: trace.requestId} : undefined;
      const db = noticesDb(env, readSession(env.DB), box, originHeaders);
      const attachmentIndex = attachmentIndexDb(env, originHeaders);
      const attachments = attachmentsBucket(env, env.ATTACHMENTS_R2, box);
      const entityDb = env.ENTITY_DB && readSession(env.ENTITY_DB);
      const {historyDb, historyDbOlder} = resolveHistoryDbs(env);
      const entityTool = name === "search_entities" || name === "search_exclusions";
      // Entities and exclusions: each is read from the origin's copy (one database with its own name index)
      // when its switch is on, else from D1. search_entities' active-exclusion cross-reference reads the
      // exclusions beside the entities it searched, in the same query.
      const datasets: OriginDataset[] = name === "search_entities" ? ["entities"] : name === "search_exclusions" ? ["exclusions"]
        : name === "get_data_status" ? ["entities", "exclusions"] : [];
      const onOrigin = datasets.filter(dataset => originEnabled(env, dataset));
      const originDb = onOrigin.length
        ? createEntityOriginDb(env.HISTORY_ORIGIN_URL!, env.ORIGIN_SECRET!, env.ENTITY_ORIGIN_FETCH, {requestId: trace.requestId})
        : undefined;
      if (onOrigin.length) trace.backend = "origin";
      const entitySource = onOrigin.includes("entities") ? originDb! : entityDb;
      const exclusionSource = onOrigin.includes("exclusions") ? originDb! : entityDb;
      const toolDb = name === "search_entities" ? entitySource : name === "search_exclusions" ? exclusionSource : db;
      const toolOnOrigin = entityTool && onOrigin.length > 0;
      const acrossAttachments = name === "search_attachments" && !argRecord.notice_id && !argRecord.solicitation_number;
      const usesLiveDeadlines = name === "search_opportunities" || name === "summarize_opportunities" || acrossAttachments;
      const ttl = usesLiveDeadlines ? 300 : CACHE_SECONDS[name];
      const cache = ttl ? env.ANSWER_CACHE ?? (globalThis as {caches?: {default?: AnswerCache}}).caches?.default : undefined;
      const keyed = LOAD_KEYED[name];
      const needsHistory = Boolean(historyDb) && (name === "get_opportunity" || (name === "search_attachments" && !acrossAttachments) || wantsArchived(argRecord));
      const useEdgeMemCache = Boolean((globalThis as {caches?: {default?: AnswerCache}}).caches?.default) && !env.ANSWER_CACHE;
      const rawStamp = cache && keyed
        ? await getLoadStamp(useEdgeMemCache, keyed, toolDb, new Date(), keyed === "opportunities" && needsHistory ? historyDb : undefined, keyed === "opportunities" && needsHistory ? historyDbOlder : undefined, toolOnOrigin ? "entity-origin" : "")
        : "";
      // Bucket deadline-filtered queries into 5-minute UTC intervals (dividing :00/:05/:15/:30/:45 boundaries exactly)
      // so expired solicitation deadlines drop out of cached answers immediately when their deadline passes.
      // Bucket other load-keyed tools (get_opportunity, search_entities, search_exclusions) into hourly UTC intervals
      // so file_age_hours, stale flags, and SBA certification lapsed status never freeze for 24 hours.
      const attStamp = (name === "get_opportunity" || name === "search_attachments") && rawStamp !== null && cache ? await attachmentsStamp(useEdgeMemCache, attachments) : "";
      const stamp = rawStamp === null
        ? null
        : usesLiveDeadlines
          ? `${rawStamp}@${Math.floor(Date.now() / 300_000)}${attStamp ? `|att:${attStamp}` : ""}`
          : keyed
            ? `${rawStamp}@h${Math.floor(Date.now() / 3_600_000)}${attStamp ? `|att:${attStamp}` : ""}`
            : rawStamp;
      const key = cache && stamp !== null ? await answerKey(name, args, env.RELEASE_SHA ?? SERVER_VERSION, stamp) : undefined;
      if (cache && key) {
        const hit = await cache.match(key).catch(() => undefined);
        const data = hit && await hit.json().catch(() => undefined);
        if (data !== undefined) {
          trace.cache = "hit";
          populateTrace(trace, name, argRecord, data);
          return {jsonrpc: "2.0", id, result: {content: [{type: "text", text: JSON.stringify(data)}], structuredContent: data}};
        }
        trace.cache = "miss";
      }
      if (onCacheMiss && !await onCacheMiss()) {
        trace.rateLimited = true;
        return null;
      }
      const toolError = (message: string) => ({jsonrpc: "2.0", id, result: {content: [{type: "text", text: JSON.stringify({error: message})}], structuredContent: {error: message}, isError: true}});
      const nameIndexDb = env.NAME_INDEX_DB && readSession(env.NAME_INDEX_DB);
      const runOn = (target: Database, entities: Database, names: Database | undefined, exclusions: Database) =>
        handler(target, args, entities, names, historyDb, historyDbOlder, attachments, exclusions, attachmentIndex);
      // D1 answers (labeled degraded) only while every dataset this tool read from the origin keeps its fallback.
      const fallback = onOrigin.every(dataset => D1_FALLBACK[dataset])
        ? () => runOn(entityTool ? entityDb : db, entityDb, nameIndexDb, entityDb)
        : undefined;
      const run = async () => originDb
        ? withOriginFallback(
          () => runOn(toolDb, entitySource, toolOnOrigin ? originDb : nameIndexDb, exclusionSource),
          fallback, onOrigin.map(dataset => ORIGIN_DEGRADED_NOTES[dataset]),
          category => console.log(JSON.stringify({event: "entity_origin_fallback", service: "sam-gov", tool: name, error: category})))
        : runOn(toolDb, entityDb, nameIndexDb, entityDb);
      const executeWithRetry = (): Promise<unknown> =>
        // One quiet retry for a transient D1 or origin network hiccup; never retry
        // ToolError, deterministic 4xx, 503 Origin busy, 504 timeouts, or D1 overload (7429).
        // An entity origin timeout is not retried either: the origin may still be running the first query.
        run().catch(async error => {
          if (error instanceof ToolError) throw error;
          if (error instanceof EntityOriginError && entityOriginFinal(error)) throw error;
          if (error instanceof HistoryOriginError && (error.status === 504 || error.status === 503 || (error.status !== undefined && error.status >= 400 && error.status < 500))) {
            throw error;
          }
          const msg = error instanceof Error ? error.message : String(error);
          if (/7429|overloaded|10 second/i.test(msg)) throw error;
          await new Promise(resolve => setTimeout(resolve, 250 + Math.floor(Math.random() * 250)));
          return run();
        });
      // Each call runs its own queries: a promise shared between requests (as until 2026-12-24) fails for everyone
      // waiting on it when the first caller cancels, because its request context ends.
      let data: unknown;
      try {
        data = await executeWithRetry();
      } catch (error) {
        if (error instanceof ToolError) return toolError(error.message);
        // A category only: messages can echo request text.
        console.log(JSON.stringify({event: "tool_failed", service: "sam-gov", tool: name, error: failureCategory(error)}));
        if (name === "get_data_status" && error instanceof EntityOriginError) {
          // The opportunity part lives in D1: answer with it, and say which parts are down.
          const partial = await getPartialDataStatus(db, argRecord, new Date(), historyDb, historyDbOlder, attachments).catch(() => undefined);
          if (partial) {
            populateTrace(trace, name, argRecord, partial);
            return {jsonrpc: "2.0", id, result: {content: [{type: "text", text: JSON.stringify(partial)}], structuredContent: partial}};
          }
        }
        if (entityTool && error instanceof EntityOriginError) {
          const what = name === "search_entities" ? "Vendor registration search" : "Exclusions search";
          const caution = name === "search_exclusions" ? " This is not a clearance." : "";
          return toolError(originUnreachable(error)
            ? `${what} is temporarily unavailable.${caution} Opportunity searches still work. To check now, use SAM.gov.`
            : `${what} is temporarily unavailable.${caution} Try again in a minute.`);
        }
        if (error instanceof HistoryOriginError) {
          if (name === "get_opportunity" || (name === "search_attachments" && !acrossAttachments)) {
            return toolError(ARCHIVED_NOTICE_DOWN);
          }
          return toolError("SAM.gov 6-year historical archive is temporarily unavailable. Live active notices are still searchable (omit include_archived or set include_archived to false).");
        }
        return toolError("SAM.gov data is temporarily unavailable. Try again in a minute.");
      }
      populateTrace(trace, name, argRecord, data);
      if (noticesOriginEnabled(env) && (box.origin || box.backup)) {
        trace.backend = box.backup ? "backup" : "origin";
        logBackup(box, name);
      }
      const isDegradedResult = Boolean(
        data && typeof data === "object" && !Array.isArray(data) && (
          (data as {possibleMatchDegraded?: unknown}).possibleMatchDegraded === true ||
          // A partial answer (a part of the question could not be checked) is never cached.
          (data as {incomplete?: unknown}).incomplete === true ||
          (Array.isArray((data as {notes?: unknown}).notes) &&
            (data as {notes: unknown[]}).notes.some(n => typeof n === "string" && /temporarily unavailable/i.test(n)))
        ),
      );
      if (cache && key && !isDegradedResult) {
        const body = JSON.stringify(data);
        const putPromise = cache.put(key, new Response(body, {headers: {"Content-Type": "application/json", "Cache-Control": `public, max-age=${ttl}`}})).catch(() => {});
        if (waitUntil) waitUntil(putPromise);
        else await putPromise;
      }
      return {jsonrpc: "2.0", id, result: {content: [{type: "text", text: JSON.stringify(data)}], structuredContent: data}};
    }
    default:
      return rpcError(id, -32601, `Method not found: ${method}`);
  }
}

function withExplorerCors(request: Request, response: Response): Response {
  const headers = new Headers(response.headers);
  for (const [k, v] of Object.entries(explorerCorsHeaders(request))) headers.set(k, v);
  return new Response(response.body, {status: response.status, headers});
}

/** Tool calls a minute for one person or address; past it a call waits for its turn. Raised from 120 on
 *  December 28, 2026: every answer comes from the origin server's own copy, which took 3,000 mixed searches a
 *  minute with no error and a 95th percentile of 0.09 s. */
const CALLS_PER_MINUTE = 600;
/** Tool calls a minute for one Claude or ChatGPT server address whose calls carry no user ID: many people share it. */
const SHARED_ADDRESS_PER_MINUTE = 1500;
/** SAM Explorer page requests a minute for one address, answers already in the edge cache not counted. */
const EXPLORER_PER_MINUTE = 600;

async function serve(request: Request, env: Env, ctx?: ExecutionContext): Promise<Response> {
  const url = new URL(request.url);
  const waitUntil = ctx ? (p: Promise<unknown>) => ctx.waitUntil(p) : undefined;
  if (url.pathname === "/api/explorer/alerts/ses-events") {
    return handleAlertsApi(request, url, env);
  }
  if (url.pathname.startsWith("/api/explorer/alerts/")) {
    // The 429 carries the alert CORS headers so the Explorer page can read it.
    if (request.method !== "OPTIONS" && !await withinLimit(request, env, 60)) return withAlertCors(request, await rateLimited(request, "SAM.gov", 60));
    return handleAlertsApi(request, url, withNoticesDb(env));
  }
  if (url.pathname.startsWith("/api/explorer/")) {
    if (request.method !== "OPTIONS" && !await withinLocalLimit(request, env, waitUntil)) return withExplorerCors(request, await rateLimited(request, "SAM.gov", EXPLORER_PER_MINUTE));
    const onExplorerCacheMiss = request.method !== "OPTIONS" && env.RATE_COUNTER
      ? async () => (await withinExactLimit(request, null, env, EXPLORER_PER_MINUTE, waitUntil) ? null : withExplorerCors(request, await rateLimited(request, "SAM.gov", EXPLORER_PER_MINUTE)))
      : undefined;
    const box: BoxFirstTrace = {origin: 0, backup: 0};
    const db = noticesDb(env, readSession(env.DB), box);
    const {historyDb, historyDbOlder, backend: historyBackend} = resolveHistoryDbs(env);
    const historyDbs = [historyDb, historyDbOlder].filter((d): d is Database => Boolean(d));
    const useEdgeMemCache = Boolean((globalThis as {caches?: {default?: AnswerCache}}).caches?.default) && !env.ANSWER_CACHE;
    const rawScope = (url.searchParams.get("scope") ?? "both").trim().toLowerCase();
    const needsHist = rawScope !== "active";
    const isWarm = url.pathname === "/api/explorer/warm";
    const isAttachments = url.pathname.startsWith("/api/explorer/attachments/");
    const stamp = (!isWarm && !isAttachments && (request.method === "GET" || request.method === "HEAD"))
      ? await getLoadStamp(useEdgeMemCache, "opportunities", db, new Date(), needsHist ? historyDbs[0] : undefined, needsHist ? historyDbs[1] : undefined)
      : null;
    const res = await handleExplorerApi(request, url, db, historyDbs, stamp, env.RELEASE_SHA ?? SERVER_VERSION, env.ANSWER_CACHE, env.METRICS, waitUntil, attachmentsBucket(env, env.ATTACHMENTS_R2, box), env.MONITOR_SECRET, onExplorerCacheMiss);
    logBackup(box, "explorer");
    if (request.method !== "OPTIONS" && historyBackend !== "none") {
      const headers = new Headers(res.headers);
      headers.set("X-1102tools-History-Backend", historyBackend);
      return new Response(res.body, {status: res.status, headers});
    }
    return res;
  }
  if (publicDocs[url.pathname] && (request.method === "GET" || request.method === "HEAD")) {
    const headers: Record<string, string> = {"Content-Type": "text/plain; charset=utf-8", "X-Content-Type-Options": "nosniff"};
    if (url.pathname === "/.well-known/openai-apps-challenge") headers["Cache-Control"] = "no-store";
    return new Response(request.method === "HEAD" ? null : publicDocs[url.pathname], {headers});
  }
  if (url.pathname !== "/mcp" && url.pathname !== "/health") {
    return new Response("SAM.gov MCP by 1102tools. Connect at /mcp.", {status: url.pathname === "/" ? 200 : 404});
  }
  const origin = request.headers.get("Origin");
  if (origin && origin !== url.origin) return new Response("Origin not allowed", {status: 403});
  if (!await withinLocalLimit(request, env, waitUntil)) return rateLimited(request, "SAM.gov", CALLS_PER_MINUTE);
  if (url.pathname === "/health") {
    if (request.method !== "GET") return new Response(null, {status: 405, headers: {Allow: "GET"}});
    const {backend: historyBackend} = resolveHistoryDbs(env);
    const withBackend = (res: Response) => {
      if (historyBackend !== "none") res.headers.set("X-1102tools-History-Backend", historyBackend);
      return res;
    };
    try {
      const row = (await readSession(env.DB).prepare("SELECT key FROM load_status LIMIT 1").bind().all<{key: string}>()).results[0];
      if (!row) {
        return withBackend(json({status: "unavailable", error: "Database not loaded", tools: TOOLS.length, release_sha: env.RELEASE_SHA ?? null}, 503));
      }
      return withBackend(json({status: "ok", tools: TOOLS.length, release_sha: env.RELEASE_SHA ?? null}));
    } catch {
      return withBackend(json({status: "unavailable", error: "Database check failed", tools: TOOLS.length, release_sha: env.RELEASE_SHA ?? null}, 503));
    }
  }
  if (request.method !== "POST") return new Response("Use POST for stateless MCP requests.", {status: 405, headers: {Allow: "POST"}});
  if (Number(request.headers.get("Content-Length") ?? "0") > MAX_BODY_BYTES) return new Response("Request body too large.", {status: 413});
  const body = await readBounded(request);
  if (body === null) return new Response("Request body too large.", {status: 413});
  let message: unknown;
  try {
    message = JSON.parse(body);
  } catch {
    return json(rpcError(null, -32700, "Parse error."), 400);
  }
  if (Array.isArray(message) || typeof message !== "object" || message === null) {
    return json(rpcError(null, -32600, "Send one JSON-RPC message per request."), 400);
  }
  const trace: CallTrace = {requestId: mintRequestId()};
  const bodyBuf = env.RATE_COUNTER ? new TextEncoder().encode(body).buffer : null;
  const onCacheMiss = env.RATE_COUNTER
    ? () => withinExactLimit(request, bodyBuf, env, CALLS_PER_MINUTE, waitUntil, SHARED_ADDRESS_PER_MINUTE)
    : undefined;
  const response = await handleMessage(message as Message, env, trace, waitUntil, onCacheMiss);
  // The body was already read: hand it over, so the answer is a tool error with this request's id.
  if (trace.rateLimited) return rateLimited(request, "SAM.gov", CALLS_PER_MINUTE, waitUntil, new TextEncoder().encode(body).buffer as ArrayBuffer);
  if (!response) return new Response(null, {status: 202});
  const out = json(response);
  if (trace.cache) out.headers.set("X-1102tools-Cache", trace.cache);
  // The tool_call line logs this ID, the one the origin's gateway logged for this call's requests.
  if (trace.requestId) out.headers.set(REQUEST_ID_HEADER, trace.requestId);
  if (trace.backend) out.headers.set("X-1102tools-Backend", trace.backend);
  if (trace.scope) out.headers.set("X-1102tools-Scope", trace.scope);
  if (trace.archiveYield) out.headers.set("X-1102tools-Archive-Yield", trace.archiveYield);
  // Which store answered the archive part: the origin server's history copy or D1.
  if (trace.scope === "archived" || trace.scope === "archived_older" || trace.archiveYield) {
    out.headers.set("X-1102tools-Archive-Backend", historyBackend(env));
  }
  if (trace.edits) out.headers.set("X-1102tools-Edits", "1");
  if (trace.params?.length) out.headers.set("X-1102tools-Params", trace.params.join(","));
  return out;
}

const logged = withToolCallLog("sam-gov", serve, recordMetrics);

export default {
  async fetch(request: Request, env: Env, ctx?: ExecutionContext): Promise<Response> {
    const url = new URL(request.url);
    // SNS bounce/complaint webhooks can exceed withToolCallLog's 64 KB MCP cap
    // (alerts.ts enforces its own 256 KB limit) and must not share user IP limits.
    if (url.pathname === "/api/explorer/alerts/ses-events") {
      return handleAlertsApi(request, url, env);
    }
    const response = await logged(request, env, ctx);
    // The body limit answers before serve() runs; on the alert routes its 413
    // carries the alert CORS headers so the Explorer page can show it.
    if (response.status === 413 && url.pathname.startsWith("/api/explorer/alerts/")) {
      return withAlertCors(request, response);
    }
    return response;
  },
  // Every 5 minutes. A tick is two cheap reads once the current SAM.gov file
  // date has been handled; otherwise it sends, or resumes, the nightly digests.
  async scheduled(_controller, env, ctx) {
    ctx.waitUntil(
      runNightlyAlerts(withNoticesDb(env)).catch(err => {
        console.error(JSON.stringify({
          event: "nightly_alerts_unhandled_error",
          error: failureCategory(err),
          message: err instanceof Error ? err.message.slice(0, 200) : String(err).slice(0, 200),
        }));
        throw err;
      }),
    );
  },
} satisfies ExportedHandler<Env>;
