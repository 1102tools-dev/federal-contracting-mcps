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

/** A Cache-API-shaped answer cache in memory, least recently used out first. */
export class MemoryCache {
  private entries = new Map<string, {text: string; headers: [string, string][]}>();
  private bytes = 0;
  private limit: number;

  constructor(limit: number) {
    this.limit = limit;
  }

  async match(key: Request | string): Promise<Response | undefined> {
    const url = typeof key === "string" ? key : key.url;
    const entry = this.entries.get(url);
    if (entry === undefined) return undefined;
    this.entries.delete(url);
    this.entries.set(url, entry);
    return new Response(entry.text, {headers: entry.headers});
  }

  async put(key: Request | string, response: Response): Promise<void> {
    const url = typeof key === "string" ? key : key.url;
    const text = await response.text();
    const size = text.length * 2;
    if (size > this.limit / 8) return;
    await this.delete(url);
    this.entries.set(url, {text, headers: [...response.headers]});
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

async function handle(handler: Handler, host: string, release: string, req: IncomingMessage, res: ServerResponse): Promise<void> {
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
export function serveOrigin(host: string, handler: Handler): void {
  const port = Number(process.env.PORT ?? "8080");
  const release = (process.env.RELEASE_SHA ?? "").trim() || "development";
  const server = createServer((req, res) => {
    handle(handler, host, release, req, res).catch(error => {
      console.log(JSON.stringify({event: "origin_error", reason: error instanceof Error ? error.name : "Error"}));
      if (!res.headersSent) res.writeHead(500, {"content-type": "application/json"}).end('{"status":"error"}');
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
