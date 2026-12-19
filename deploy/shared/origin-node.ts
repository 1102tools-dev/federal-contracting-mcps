// Runs a Worker's own code on the origin server under Node, over a local
// SQLite copy of what the Worker kept in D1 (same schema). Used by each
// service's src/origin.ts; never bundled into a Worker. The Worker in front
// sends every call here first and is a pure pass-through to the government
// API only when this server is down (shared/edge.ts originFirst).
import {AsyncLocalStorage} from "node:async_hooks";
import {statSync} from "node:fs";
import {createServer, type IncomingMessage, type Server, type ServerResponse} from "node:http";
import {DatabaseSync} from "node:sqlite";
import {MAX_BODY_BYTES, REQUEST_ID_HEADER, toolName} from "./edge.ts";

const REOPEN_CHECK_MS = 60_000;

/** One read-only connection, reopened when the file is replaced (a fresh seed or an atomic swap). */
export class SqliteCopy {
  private sqlite: DatabaseSync | null = null;
  private inode = -1;
  private checked = 0;
  private path: string;

  constructor(path: string) {
    this.path = path;
  }

  get(): DatabaseSync {
    const now = Date.now();
    if (this.sqlite && now - this.checked < REOPEN_CHECK_MS) return this.sqlite;
    this.checked = now;
    const inode = statSync(this.path).ino;
    if (!this.sqlite || inode !== this.inode) {
      this.sqlite?.close();
      // Loaders write in place in rollback-journal mode; a reader waits out a commit.
      this.sqlite = new DatabaseSync(this.path, {readOnly: true, timeout: 2000});
      this.inode = inode;
    }
    return this.sqlite;
  }
}

/** The D1 calls the Workers make (prepare/bind/all and batch), over SQLite. */
export function sqliteD1(open: () => DatabaseSync) {
  const run = (sql: string, values: unknown[]) => ({results: open().prepare(sql).all(...(values as any[])) as any[]});
  const statement = (sql: string, values: unknown[] = []): any => ({
    sql, values,
    bind: (...next: unknown[]) => statement(sql, next),
    all: async () => run(sql, values),
  });
  return {
    prepare: (sql: string) => statement(sql),
    // One read transaction, so a batch sees one version of the copy, as in D1.
    batch: async (statements: {sql: string; values: unknown[]}[]) => {
      const db = open();
      db.exec("BEGIN");
      try {
        return statements.map(s => run(s.sql, s.values));
      } finally {
        db.exec("COMMIT");
      }
    },
  };
}

/** Seconds a response may be kept, from its headers as the Cache API reads
 * them: no-store or private keeps nothing; s-maxage, then max-age, then
 * Expires. With none of them this cache keeps nothing (every caller sets
 * max-age; Cloudflare would apply a default edge TTL instead). */
export function freshSeconds(headers: Headers, now = Date.now()): number {
  const control = (headers.get("Cache-Control") ?? "").toLowerCase();
  const directives = new Map<string, string>();
  for (const part of control.split(",")) {
    const [name, value = ""] = part.trim().split("=", 2);
    if (name) directives.set(name.trim(), value.trim().replace(/^"|"$/g, ""));
  }
  if (directives.has("no-store") || directives.has("private") || directives.has("no-cache")) return 0;
  if (headers.has("Set-Cookie")) return 0;
  for (const name of ["s-maxage", "max-age"]) {
    const value = directives.get(name);
    if (value !== undefined && /^\d+$/.test(value)) return Number(value);
  }
  const expires = headers.get("Expires");
  if (expires !== null) {
    const at = Date.parse(expires);
    return Number.isNaN(at) ? 0 : Math.max(0, Math.floor((at - now) / 1000));
  }
  return 0;
}

// 1102tools' own monitoring calls (X-1102tools-Monitor: 1, re-set by the
// Worker only for authenticated monitors) use the cache like anyone else but
// are counted apart, so /health's hits and misses describe real users, as the
// Python servers' ResponseCache.stats() does.
const monitorCall = new AsyncLocalStorage<boolean>();

const SWEEP_MS = 60_000;

export type CacheStats = {hits: number; misses: number; entries: number; bytes: number; monitor: {hits: number; misses: number}};

/** A Cache-API-shaped answer cache in memory: each entry lives as long as its
 * response's Cache-Control allows (freshSeconds) and is deleted within a
 * minute or so after it expires (on the next put or stats); least recently
 * used out first when the byte limit is reached. */
export class MemoryCache {
  private entries = new Map<string, {text: string; headers: [string, string][]; expires: number}>();
  private bytes = 0;
  private limit: number;
  private clock: () => number;
  private counts = {hits: 0, misses: 0, monitorHits: 0, monitorMisses: 0};
  private swept = 0;

  constructor(limit: number, clock: () => number = Date.now) {
    this.limit = limit;
    this.clock = clock;
  }

  async match(key: Request | string): Promise<Response | undefined> {
    const url = typeof key === "string" ? key : key.url;
    let entry = this.entries.get(url);
    if (entry !== undefined && entry.expires <= this.clock()) {
      this.drop(url);
      entry = undefined;
    }
    this.count(entry !== undefined);
    if (entry === undefined) return undefined;
    this.entries.delete(url);
    this.entries.set(url, entry);
    return new Response(entry.text, {headers: entry.headers});
  }

  async put(key: Request | string, response: Response): Promise<void> {
    const url = typeof key === "string" ? key : key.url;
    const now = this.clock();
    this.sweep(now);
    const seconds = freshSeconds(response.headers, now);
    const text = await response.text();
    const size = text.length * 2;
    this.drop(url);
    if (seconds <= 0 || size > this.limit / 8) return;
    this.entries.set(url, {text, headers: [...response.headers], expires: now + seconds * 1000});
    this.bytes += size;
    if (this.bytes <= this.limit) return;
    // Expired entries go first, then the least recently used.
    this.sweep(now, true);
    for (const k of this.entries.keys()) {
      if (this.bytes <= this.limit) break;
      this.drop(k);
    }
  }

  async delete(key: Request | string): Promise<boolean> {
    return this.drop(typeof key === "string" ? key : key.url);
  }

  /** Counts since start, shaped like the Python servers' /health "cache". */
  stats(): CacheStats {
    this.sweep(this.clock());
    const c = this.counts;
    return {hits: c.hits, misses: c.misses, entries: this.entries.size, bytes: this.bytes, monitor: {hits: c.monitorHits, misses: c.monitorMisses}};
  }

  /** Deletes expired entries: at most once a minute, or now when `force`. */
  private sweep(now: number, force = false): void {
    if (!force && now - this.swept < SWEEP_MS) return;
    this.swept = now;
    for (const [k, v] of this.entries) if (v.expires <= now) this.drop(k);
  }

  private drop(url: string): boolean {
    const old = this.entries.get(url);
    if (old === undefined) return false;
    this.bytes -= old.text.length * 2;
    return this.entries.delete(url);
  }

  private count(hit: boolean): void {
    const monitor = monitorCall.getStore() === true;
    if (hit) this.counts[monitor ? "monitorHits" : "hits"] += 1;
    else this.counts[monitor ? "monitorMisses" : "misses"] += 1;
  }
}

/** Several caches' stats added together (one service, more than one cache). */
export function sumStats(caches: MemoryCache[]): CacheStats {
  const out: CacheStats = {hits: 0, misses: 0, entries: 0, bytes: 0, monitor: {hits: 0, misses: 0}};
  for (const s of caches.map(c => c.stats())) {
    out.hits += s.hits; out.misses += s.misses; out.entries += s.entries; out.bytes += s.bytes;
    out.monitor.hits += s.monitor.hits; out.monitor.misses += s.monitor.misses;
  }
  return out;
}

/** Per-address limits are the Worker's job; the origin server admits everything it is sent. */
export const ADMIT_ALL = {limit: async () => ({success: true})};

type Handler = (request: Request, ctx: ExecutionContext) => Promise<Response>;

async function readBody(req: IncomingMessage): Promise<ArrayBuffer | null> {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > MAX_BODY_BYTES) return null;
    chunks.push(chunk);
  }
  const joined = Buffer.concat(chunks);
  return joined.buffer.slice(joined.byteOffset, joined.byteOffset + joined.byteLength) as ArrayBuffer;
}

const REQUEST_ID = /^[0-9a-f]{8,64}$/;

export interface OriginOptions {
  /** This server's answer caches, reported on /health as "cache". */
  caches?: MemoryCache[];
}

/** /health as the Worker's code answers it, plus this server's cache counts. */
async function withCacheStats(response: Response, caches: MemoryCache[]): Promise<Response> {
  if (!caches.length || !(response.headers.get("Content-Type") ?? "").startsWith("application/json")) return response;
  const text = await response.text();
  let status: unknown;
  try {
    status = JSON.parse(text);
  } catch {
    status = null;
  }
  const headers = new Headers(response.headers);
  if (status === null || typeof status !== "object" || Array.isArray(status)) {
    return new Response(text, {status: response.status, headers});
  }
  return new Response(JSON.stringify({...status, cache: sumStats(caches)}), {status: response.status, headers});
}

async function handle(handler: Handler, host: string, release: string, options: OriginOptions, req: IncomingMessage, res: ServerResponse): Promise<void> {
  const started = Date.now();
  const body = req.method === "POST" ? await readBody(req) : null;
  if (req.method === "POST" && body === null) {
    res.writeHead(413).end();
    return;
  }
  const headers = new Headers();
  for (const [name, value] of Object.entries(req.headers)) {
    if (value === undefined || ["host", "origin", "content-length", "connection"].includes(name)) continue;
    headers.set(name, Array.isArray(value) ? value.join(", ") : value);
  }
  const path = (req.url ?? "/").split("?")[0];
  const request = new Request(`https://${host}${path}`, {method: req.method, headers, body: body ?? undefined});
  const pending: Promise<unknown>[] = [];
  const ctx = {waitUntil: (p: Promise<unknown>) => { pending.push(p); }, passThroughOnException() {}} as unknown as ExecutionContext;
  const monitor = headers.get("X-1102tools-Monitor") === "1";
  let response = await monitorCall.run(monitor, () => handler(request, ctx));
  if (path === "/health" && req.method === "GET") response = await withCacheStats(response, options.caches ?? []);
  const out = Buffer.from(await response.arrayBuffer());
  const outHeaders: Record<string, string> = {};
  response.headers.forEach((value, name) => { outHeaders[name] = value; });
  // The Worker uses this origin server only when its release matches (shared/edge.ts originFirst).
  outHeaders["x-1102tools-release"] = release;
  outHeaders["content-length"] = String(out.length);
  // This server's own answer cache, under its own name: the Worker's
  // X-1102tools-Cache describes the edge.
  const cache = outHeaders["x-1102tools-cache"];
  delete outHeaders["x-1102tools-cache"];
  if (cache === "hit" || cache === "miss") outHeaders["x-1102tools-origin-cache"] = cache;
  const ms = Date.now() - started;
  outHeaders["x-1102tools-server-ms"] = String(ms);
  res.writeHead(response.status, outHeaders).end(out);
  // One line per tool call: the request's ID, the tool, time and cache; never arguments or addresses.
  const tool = path === "/mcp" ? toolName(body) : null;
  if (tool !== null) {
    const rid = headers.get(REQUEST_ID_HEADER);
    const answer = outHeaders["x-1102tools-answer"];
    console.log(JSON.stringify({
      event: "tool_call", rid: rid && REQUEST_ID.test(rid) ? rid : null, tool, status: response.status, ms,
      origin_cache: cache === "hit" || cache === "miss" ? cache : null,
      ...(answer === "copy" || answer === "live" ? {answer} : {}),
      ...(outHeaders["x-1102tools-no-edge-cache"] === "1" ? {edge_cache: "skip"} : {}),
    }));
  }
  await Promise.allSettled(pending);
}

/** An HTTP server that hands each request to `handler` as https://<host> would receive it (not yet listening). */
export function originServer(host: string, handler: Handler, options: OriginOptions = {}, release = releaseSha()): Server {
  const server = createServer((req, res) => {
    handle(handler, host, release, options, req, res).catch(error => {
      console.log(JSON.stringify({event: "origin_error", reason: error instanceof Error ? error.name : "Error"}));
      if (!res.headersSent) res.writeHead(500, {"content-type": "application/json"}).end('{"status":"error"}');
      else res.destroy();
    });
  });
  server.keepAliveTimeout = 65_000;
  server.requestTimeout = 60_000;
  return server;
}

/** Serves `handler` on PORT (default 8080) as https://<host> would receive it. */
export function serveOrigin(host: string, handler: Handler, options: OriginOptions = {}): void {
  const port = Number(process.env.PORT ?? "8080");
  const release = releaseSha();
  const server = originServer(host, handler, options, release);
  server.listen(port, "0.0.0.0", () => console.log(JSON.stringify({event: "listening", port, release})));
  const stop = () => server.close(() => process.exit(0));
  process.on("SIGTERM", stop);
  process.on("SIGINT", stop);
}

export const releaseSha = () => (process.env.RELEASE_SHA ?? "").trim() || "development";
export const cacheBytes = (fallbackMb: number) => Number(process.env.ANSWER_CACHE_MB ?? process.env.ECFR_ANSWER_CACHE_MB ?? String(fallbackMb)) * 1024 * 1024;
