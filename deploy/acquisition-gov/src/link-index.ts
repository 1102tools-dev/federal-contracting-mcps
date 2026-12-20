// The link index: a small list, kept on Cloudflare, of what the tools can
// point to (every RFO part card and agency deviation in the official index,
// and each part and guidance page with its section titles), with numbers,
// titles and official acquisition.gov links. Never document text.
//
// The origin server builds it from its copy (buildLinkIndex, served at
// GET /link-index by src/origin.ts behind the origin's secret). A cron trigger
// on the Worker (wrangler.jsonc) fetches it every six hours and keeps it in the
// LinkIndexStore Durable Object, which stores it only when the copy's snapshot
// changed. Nothing reads it while the origin server is up. When the origin
// server is down, the pass-through (src/live.ts) answers from it first: the list
// tools, lookups by part, section title or deviation id, and PDF links never
// call acquisition.gov; only reading a page's text still goes live. An index
// that is missing, unreadable or older than LINK_INDEX_MAX_AGE_MS (by the
// copy's as-of date) is ignored, and the pass-through reads acquisition.gov
// live as before.
//
// No imports beyond types: node's test runner and the origin server load it.
import type {Database} from "./tools.ts";

export const LINK_INDEX_FORMAT = 1;
/** An index whose copy is older than this is not used. */
export const LINK_INDEX_MAX_AGE_MS = 3 * 86_400_000;
/** Largest index the Worker accepts from the origin server. */
export const LINK_INDEX_MAX_BYTES = 8 * 1024 * 1024;
/** How long an isolate reuses the index it read from the Durable Object (none found: a minute). */
const KEEP_MS = 10 * 60_000;
const KEEP_MISSING_MS = 60_000;
const REFRESH_TIMEOUT_MS = 30_000;
// Durable Object values stay well under the storage limit per key.
const CHUNK_CHARS = 256 * 1024;

/** One source the tools read by key, without its text: where it is, when the copy
 * read it, its parse outcome (dates or an error), and for a page its headings. */
export interface IndexedSource {
  final_url: string | null;
  source_id: string | null;
  retrieved_at: string | null;
  content_sha256: string | null;
  error: string | null;
  info: Record<string, unknown> | null;
  /** Casefolded heading titles with their section's span: [key, start, end], in page order. */
  headings?: [string, number, number][];
}

export interface LinkIndex {
  format: number;
  snapshot: number;
  /** When the copy's snapshot was completed. */
  as_of: string;
  /** index, part:<n>, guidance:faq, guidance:policy_and_guidance */
  sources: Record<string, IndexedSource>;
  /** The RFO index's part cards and agency deviations, as the copy stores them. */
  index_parts: {ordinal: number; part: number; updated_date: string | null; deviations: number; item: Record<string, unknown>}[];
  index_deviations: {seq: number; part: number; agency: string; source_id: string; url: string; item: Record<string, unknown>}[];
}

const SOURCE_KEY = /^(?:index|part:[0-9]{1,2}|guidance:(?:faq|policy_and_guidance))$/;
const isRecord = (v: unknown): v is Record<string, any> => typeof v === "object" && v !== null && !Array.isArray(v);
const strOrNull = (v: unknown) => v === null || typeof v === "string";

/** True when `value` has the link index's shape (checked before it is stored or used). */
export function validLinkIndex(value: unknown): value is LinkIndex {
  if (!isRecord(value) || value.format !== LINK_INDEX_FORMAT || !Number.isInteger(value.snapshot)) return false;
  if (typeof value.as_of !== "string" || Number.isNaN(Date.parse(value.as_of))) return false;
  if (!isRecord(value.sources) || !isRecord(value.sources.index)) return false;
  for (const [key, s] of Object.entries(value.sources)) {
    if (!SOURCE_KEY.test(key) || !isRecord(s)) return false;
    if (!["final_url", "source_id", "retrieved_at", "content_sha256", "error"].every(f => strOrNull(s[f]))) return false;
    if (s.info !== null && !isRecord(s.info)) return false;
    if (s.headings !== undefined && !(Array.isArray(s.headings) && s.headings.every((h: unknown) => Array.isArray(h) && h.length === 3
      && typeof h[0] === "string" && Number.isInteger(h[1]) && Number.isInteger(h[2])))) return false;
  }
  const index = value.sources.index;
  if (index.error !== null || !isRecord(index.info) || !Array.isArray(index.info.agencies)) return false;
  if (!Array.isArray(value.index_parts) || !value.index_parts.length || !Array.isArray(value.index_deviations)) return false;
  if (!value.index_parts.every((r: any) => isRecord(r) && Number.isInteger(r.ordinal) && Number.isInteger(r.part) && strOrNull(r.updated_date)
    && Number.isInteger(r.deviations) && isRecord(r.item))) return false;
  return value.index_deviations.every((r: any) => isRecord(r) && Number.isInteger(r.seq) && Number.isInteger(r.part)
    && typeof r.agency === "string" && typeof r.source_id === "string" && typeof r.url === "string" && isRecord(r.item));
}

/** True when the index's copy is recent enough to answer from at `now`. */
export const linkIndexFresh = (index: LinkIndex, now: Date) => {
  const age = now.getTime() - Date.parse(index.as_of);
  return age > -3_600_000 && age <= LINK_INDEX_MAX_AGE_MS;
};

// ---------- building it from the copy (origin server) ----------

/** The link index of the copy's current snapshot, or null when it has none.
 * One batch, so every read sees the same snapshot. */
export async function buildLinkIndex(db: Database): Promise<LinkIndex | null> {
  const current = "(SELECT CAST(value AS INTEGER) FROM meta WHERE key = 'current')";
  const pages = "(s.key LIKE 'part:%' OR s.key IN ('guidance:faq', 'guidance:policy_and_guidance'))";
  const indexDoc = `(SELECT doc FROM sources WHERE snapshot = ${current} AND key = 'index')`;
  const [snap, sources, headings, parts, deviations] = await db.batch([
    db.prepare(`SELECT id, completed_at FROM snapshots WHERE id = ${current}`),
    db.prepare("SELECT s.key, s.final_url, s.source_id, s.retrieved_at, s.content_sha256, s.error, s.doc, d.info FROM sources s "
      + `LEFT JOIN docs d ON d.id = s.doc WHERE s.snapshot = ${current} AND (s.key = 'index' OR ${pages})`),
    db.prepare("SELECT doc, key, start, end FROM headings WHERE doc IN "
      + `(SELECT s.doc FROM sources s WHERE s.snapshot = ${current} AND ${pages}) ORDER BY doc, idx`),
    db.prepare(`SELECT ordinal, part, updated_date, deviations, item FROM index_parts WHERE doc = ${indexDoc} ORDER BY ordinal`),
    db.prepare(`SELECT seq, part, agency, source_id, url, item FROM index_deviations WHERE doc = ${indexDoc} ORDER BY seq`),
  ]);
  const snapshot = snap.results[0];
  const indexRow = sources.results.find(r => r.key === "index");
  if (!snapshot?.completed_at || !indexRow?.doc || indexRow.error || !parts.results.length) return null;
  const byDoc = new Map<string, [string, number, number][]>();
  for (const h of headings.results) {
    let list = byDoc.get(h.doc);
    if (!list) byDoc.set(h.doc, list = []);
    list.push([h.key, h.start, h.end]);
  }
  const out: Record<string, IndexedSource> = {};
  for (const r of sources.results) {
    if (!SOURCE_KEY.test(r.key)) continue;
    out[r.key] = {
      final_url: r.final_url, source_id: r.source_id, retrieved_at: r.retrieved_at, content_sha256: r.content_sha256,
      error: r.error, info: r.info === null ? null : JSON.parse(r.info),
      ...(r.key !== "index" && r.doc && !r.error ? {headings: byDoc.get(r.doc) ?? []} : {}),
    };
  }
  return {
    format: LINK_INDEX_FORMAT, snapshot: snapshot.id, as_of: snapshot.completed_at, sources: out,
    index_parts: parts.results.map(r => ({ordinal: r.ordinal, part: r.part, updated_date: r.updated_date, deviations: r.deviations, item: JSON.parse(r.item)})),
    index_deviations: deviations.results.map(r => ({seq: r.seq, part: r.part, agency: r.agency, source_id: r.source_id, url: r.url, item: JSON.parse(r.item)})),
  };
}

// ---------- keeping it on Cloudflare (Worker) ----------

interface Storage {
  get<T>(key: string): Promise<T | undefined>;
  get<T>(keys: string[]): Promise<Map<string, T>>;
  put(entries: Record<string, unknown>): Promise<void>;
  delete(keys: string[]): Promise<number>;
}
interface Head {snapshot: number; as_of: string; chunks: number; bytes: number; stored_at: string}

/** The Durable Object that keeps the latest link index (one instance, "current").
 * PUT stores an index (headers name its snapshot and as-of date; an index already
 * stored is not written again); GET returns it, or 404 when none is stored. */
export class LinkIndexStore {
  #storage: Storage;
  constructor(state: {storage: Storage}) {
    this.#storage = state.storage;
  }

  async fetch(request: Request): Promise<Response> {
    const head = await this.#storage.get<Head>("head");
    if (request.method === "GET") {
      if (!head) return new Response(null, {status: 404});
      const keys = Array.from({length: head.chunks}, (_, i) => `chunk:${i}`);
      const chunks = await this.#storage.get<string>(keys);
      if (keys.some(k => typeof chunks.get(k) !== "string")) return new Response(null, {status: 404});
      return new Response(keys.map(k => chunks.get(k)).join(""), {headers: {"Content-Type": "application/json", "X-As-Of": head.as_of}});
    }
    if (request.method !== "PUT") return new Response(null, {status: 405});
    const snapshot = Number(request.headers.get("X-Snapshot"));
    const asOf = request.headers.get("X-As-Of") ?? "";
    if (!Number.isInteger(snapshot) || Number.isNaN(Date.parse(asOf))) return new Response(null, {status: 400});
    if (head && head.snapshot === snapshot && head.as_of === asOf) return new Response(null, {status: 204, headers: {"X-Result": "unchanged"}});
    const text = await request.text();
    const entries: Record<string, unknown> = {};
    let chunks = 0;
    for (let at = 0; at < text.length; at += CHUNK_CHARS) entries[`chunk:${chunks++}`] = text.slice(at, at + CHUNK_CHARS);
    entries.head = {snapshot, as_of: asOf, chunks, bytes: text.length, stored_at: new Date().toISOString()} satisfies Head;
    // One put: the head and its chunks change together.
    await this.#storage.put(entries);
    if (head && head.chunks > chunks) await this.#storage.delete(Array.from({length: head.chunks - chunks}, (_, i) => `chunk:${chunks + i}`));
    return new Response(null, {status: 204, headers: {"X-Result": "stored"}});
  }
}

type Namespace = {idFromName(name: string): unknown; get(id: unknown): {fetch(input: string, init?: RequestInit): Promise<Response>}};
export interface LinkIndexEnv {
  LINK_INDEX?: Namespace;
  ORIGIN_URL?: string;
  ORIGIN_SECRET?: string;
}

const storeOf = (ns: Namespace) => ns.get(ns.idFromName("current"));

let kept: {at: number; value: LinkIndex | null} | undefined;

/** The stored link index (kept in this isolate for a few minutes), or null when
 * there is none or it can't be read. Freshness is checked by the caller. */
export async function readLinkIndex(env: LinkIndexEnv, now = Date.now()): Promise<LinkIndex | null> {
  if (!env.LINK_INDEX) return null;
  if (kept && now - kept.at < (kept.value ? KEEP_MS : KEEP_MISSING_MS)) return kept.value;
  let value: LinkIndex | null = null;
  try {
    const response = await storeOf(env.LINK_INDEX).fetch("https://link-index/current");
    if (response.ok) {
      const parsed: unknown = JSON.parse(await response.text());
      value = validLinkIndex(parsed) ? parsed : null;
    } else {
      await response.body?.cancel();
    }
  } catch {
    value = null;
  }
  kept = {at: now, value};
  return value;
}

/** Forget the index kept in memory (tests). */
export function clearLinkIndexMemo(): void {
  kept = undefined;
}

async function boundedText(response: Response, limit: number): Promise<string | null> {
  if (Number(response.headers.get("Content-Length") ?? "0") > limit) {
    await response.body?.cancel();
    return null;
  }
  if (!response.body) return "";
  const reader = response.body.getReader();
  const parts: Uint8Array[] = [];
  let size = 0;
  for (;;) {
    const {done, value} = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > limit) {
      await reader.cancel();
      return null;
    }
    parts.push(value);
  }
  const bytes = new Uint8Array(size);
  let at = 0;
  for (const part of parts) {
    bytes.set(part, at);
    at += part.byteLength;
  }
  return new TextDecoder("utf-8", {fatal: true}).decode(bytes);
}

/** The cron trigger's work: fetch the index from the origin server and store it.
 * Every outcome is one log line; a failure leaves the stored index as it was. */
export async function refreshLinkIndex(env: LinkIndexEnv, fetchFn: typeof fetch = (input, init) => fetch(input, init)): Promise<string> {
  const log = (result: string, extra: Record<string, unknown> = {}) => {
    console.log(JSON.stringify({event: "link_index_refresh", result, ...extra}));
    return result;
  };
  const base = env.ORIGIN_URL?.replace(/\/+$/, "");
  if (!base || !env.ORIGIN_SECRET || !env.LINK_INDEX) return log("not_configured");
  let text: string | null;
  try {
    const response = await fetchFn(`${base}/link-index`, {
      method: "GET", headers: {"X-Origin-Auth": env.ORIGIN_SECRET, Accept: "application/json"},
      signal: AbortSignal.timeout(REFRESH_TIMEOUT_MS),
    });
    if (!response.ok) {
      await response.body?.cancel();
      return log("origin_error", {status: response.status});
    }
    text = await boundedText(response, LINK_INDEX_MAX_BYTES);
  } catch (error) {
    return log("origin_unreachable", {reason: error instanceof Error ? error.name : "Error"});
  }
  if (text === null) return log("too_large");
  let index: unknown;
  try {
    index = JSON.parse(text);
  } catch {
    return log("invalid");
  }
  if (!validLinkIndex(index)) return log("invalid");
  const stored = await storeOf(env.LINK_INDEX).fetch("https://link-index/current", {
    method: "PUT", body: text,
    headers: {"Content-Type": "application/json", "X-Snapshot": String(index.snapshot), "X-As-Of": index.as_of},
  });
  if (!stored.ok) return log("store_failed", {status: stored.status});
  const result = stored.headers.get("X-Result") ?? "stored";
  if (result === "stored") clearLinkIndexMemo();
  return log(result, {as_of: index.as_of, bytes: text.length, parts: index.index_parts.length, deviations: index.index_deviations.length});
}
