// Runs a Worker's own code on the origin server under Node, over a local
// SQLite copy of what the Worker kept in D1 (same schema). Used by each
// service's src/origin.ts; never bundled into a Worker. The Worker in front
// sends every call here first and is a pure pass-through to the government
// API only when this server is down (shared/edge.ts originFirst).
import {statSync} from "node:fs";
import {createServer, type IncomingMessage, type ServerResponse} from "node:http";
import {DatabaseSync} from "node:sqlite";
import {MAX_BODY_BYTES, REQUEST_ID_HEADER, toolName} from "./edge.ts";

const REOPEN_CHECK_MS = 60_000;

/** One read-only connection, reopened when the file is replaced (a fresh seed or an atomic swap). */
export class SqliteCopy {
  private sqlite: DatabaseSync | null = null;
  private inode = -1;
  private checked = 0;
  private path: string;
  private versionValue: string | null = null;
  private versionChecked = -Infinity;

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

  /** The copy's data version: the file's last change as an ISO time (sorts as
   * text), read at most every VERSION_CHECK_MS; null when it can't be read. A
   * swap or an in-place load both change it. Sent as X-1102tools-Data-Version. */
  version(): string | null {
    const now = Date.now();
    if (now - this.versionChecked < VERSION_CHECK_MS) return this.versionValue;
    this.versionChecked = now;
    try {
      const {mtimeMs} = statSync(this.path);
      this.versionValue = new Date(Math.floor(mtimeMs)).toISOString();
    } catch {
      this.versionValue = null;
    }
    return this.versionValue;
  }
}

const VERSION_CHECK_MS = 5_000;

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

/** The lifetime a response asks of a cache, in ms: Cache-Control s-maxage or
 * max-age (0 for no-store or no-cache), or null when it names none. */
function cacheLifetime(headers: Headers): number | null {
  const control = (headers.get("Cache-Control") ?? "").toLowerCase();
  if (/(?:^|[,\s])(?:no-store|no-cache|private)(?:$|[,\s=])/.test(control)) return 0;
  const shared = /(?:^|[,\s])s-maxage\s*=\s*"?(\d+)/.exec(control);
  const plain = /(?:^|[,\s])max-age\s*=\s*"?(\d+)/.exec(control);
  const seconds = shared ?? plain;
  return seconds ? Number(seconds[1]) * 1000 : null;
}

/** A Cache-API-shaped answer cache in memory, least recently used out first.
 * Like the Cache API, it honors the stored response's Cache-Control max-age
 * (or s-maxage): an entry is gone once that has passed, and one with
 * max-age=0, no-store or no-cache is never kept. */
export class MemoryCache {
  private entries = new Map<string, {text: string; headers: [string, string][]; expires: number}>();
  private bytes = 0;
  private limit: number;
  private now: () => number;

  constructor(limit: number, now: () => number = Date.now) {
    this.limit = limit;
    this.now = now;
  }

  async match(key: Request | string): Promise<Response | undefined> {
    const url = typeof key === "string" ? key : key.url;
    const entry = this.entries.get(url);
    if (entry === undefined) return undefined;
    if (this.now() >= entry.expires) {
      await this.delete(url);
      return undefined;
    }
    this.entries.delete(url);
    this.entries.set(url, entry);
    return new Response(entry.text, {headers: entry.headers});
  }

  async put(key: Request | string, response: Response): Promise<void> {
    const url = typeof key === "string" ? key : key.url;
    const lifetime = cacheLifetime(response.headers);
    const text = await response.text();
    if (lifetime === 0) {
      await this.delete(url);
      return;
    }
    const size = text.length * 2;
    if (size > this.limit / 8) return;
    await this.delete(url);
    this.entries.set(url, {text, headers: [...response.headers], expires: lifetime === null ? Infinity : this.now() + lifetime});
    this.bytes += size;
    for (const [k, v] of this.entries) {
      if (this.bytes <= this.limit) break;
      this.entries.delete(k);
      this.bytes -= v.text.length * 2;
    }
  }

  async delete(key: Request | string): Promise<boolean> {
    const url = typeof key === "string" ? key : key.url;
    const old = this.entries.get(url);
    if (old === undefined) return false;
    this.bytes -= old.text.length * 2;
    return this.entries.delete(url);
  }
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
  /** The local copy: its version is sent as X-1102tools-Data-Version. */
  copy?: {version(): string | null};
  /** Most seconds the edge may keep an answer read from the copy
   * (X-1102tools-Edge-Ttl, an upper bound); ORIGIN_EDGE_TTL overrides it. */
  edgeTtl?: number;
}

/** Adds the copy's data version and the edge lifetime cap to an answer's headers.
 * Answers the server read live (X-1102tools-Answer: live) keep their own. */
export function originAnswerHeaders(headers: Record<string, string>, options: OriginOptions): void {
  if (headers["x-1102tools-answer"] === "live") return;
  const version = options.copy?.version() ?? null;
  if (version !== null) headers["x-1102tools-data-version"] = version;
  const configured = Number(process.env.ORIGIN_EDGE_TTL ?? "");
  const cap = Number.isFinite(configured) && configured >= 0 && process.env.ORIGIN_EDGE_TTL?.trim() ? configured : options.edgeTtl;
  if (cap === undefined) return;
  const current = Number(headers["x-1102tools-edge-ttl"] ?? NaN);
  headers["x-1102tools-edge-ttl"] = String(Math.floor(Number.isFinite(current) && current >= 0 ? Math.min(current, cap) : cap));
}

async function handle(handler: Handler, host: string, release: string, req: IncomingMessage, res: ServerResponse, options: OriginOptions = {}): Promise<void> {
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
  const response = await handler(request, ctx);
  const out = Buffer.from(await response.arrayBuffer());
  const outHeaders: Record<string, string> = {};
  response.headers.forEach((value, name) => { outHeaders[name] = value; });
  // The Worker uses this origin server only when its release matches (shared/edge.ts originFirst).
  outHeaders["x-1102tools-release"] = release;
  originAnswerHeaders(outHeaders, options);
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

/** Serves `handler` on PORT (default 8080) as https://<host> would receive it. */
export function serveOrigin(host: string, handler: Handler, options: OriginOptions = {}): void {
  const port = Number(process.env.PORT ?? "8080");
  const release = (process.env.RELEASE_SHA ?? "").trim() || "development";
  const server = createServer((req, res) => {
    handle(handler, host, release, req, res, options).catch(error => {
      console.log(JSON.stringify({event: "origin_error", reason: error instanceof Error ? error.name : "Error"}));
      // Marked as this server's own failure, so the Worker answers from its fallback
      // instead of passing this on (shared/edge.ts isOriginFailure).
      if (!res.headersSent) res.writeHead(500, {"content-type": "application/json", "x-1102tools-origin-failure": "1"}).end('{"status":"error"}');
      else res.destroy();
    });
  });
  server.keepAliveTimeout = 65_000;
  server.requestTimeout = 60_000;
  server.listen(port, "0.0.0.0", () => console.log(JSON.stringify({event: "listening", port, release})));
  const stop = () => server.close(() => process.exit(0));
  process.on("SIGTERM", stop);
  process.on("SIGINT", stop);
}

export const releaseSha = () => (process.env.RELEASE_SHA ?? "").trim() || "development";
export const cacheBytes = (fallbackMb: number) => Number(process.env.ANSWER_CACHE_MB ?? process.env.ECFR_ANSWER_CACHE_MB ?? String(fallbackMb)) * 1024 * 1024;
