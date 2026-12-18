// The eCFR server on the origin server (deploy/origin/compose.yaml, service
// ecfr): the Worker's own code (src/worker.ts) over a local SQLite copy of the
// eCFR, built and kept fresh by scripts/load_ecfr.py with the same schema as D1
// (schema.sql). The copy answers current text; anything it can't answer goes
// from here straight to ecfr.gov (src/live.ts). The Worker sends every call
// here first and becomes a pure pass-through to ecfr.gov only when this server
// is down. Per-address limits are applied by the Worker, not here.
//
//   ECFR_COPY_DB=/data/ecfr.sqlite RELEASE_SHA=<sha> node src/origin.ts
import {statSync} from "node:fs";
import {createServer, type IncomingMessage, type ServerResponse} from "node:http";
import {DatabaseSync} from "node:sqlite";
import {MAX_BODY_BYTES} from "../../shared/edge.ts";
import {makeLiveBackend} from "./live.ts";
import type {Env} from "./rpc.ts";
import {makeWorker} from "./worker.ts";

const PATH = process.env.ECFR_COPY_DB ?? "/data/ecfr.sqlite";
const PORT = Number(process.env.PORT ?? "8080");
const RELEASE = (process.env.RELEASE_SHA ?? "").trim() || "development";
const CACHE_BYTES = Number(process.env.ECFR_ANSWER_CACHE_MB ?? "128") * 1024 * 1024;
const REOPEN_CHECK_MS = 60_000;

/** One read-only connection, reopened when the file is replaced (a fresh seed). */
class Copy {
  private sqlite: DatabaseSync | null = null;
  private inode = -1;
  private checked = 0;

  get(): DatabaseSync {
    const now = Date.now();
    if (this.sqlite && now - this.checked < REOPEN_CHECK_MS) return this.sqlite;
    this.checked = now;
    const inode = statSync(PATH).ino;
    if (!this.sqlite || inode !== this.inode) {
      this.sqlite?.close();
      // The loader writes in place in rollback-journal mode; a reader waits
      // out a commit, and a longer wait fails over to ecfr.gov (Forward).
      this.sqlite = new DatabaseSync(PATH, {readOnly: true, timeout: 2000});
      this.inode = inode;
    }
    return this.sqlite;
  }
}

/** The D1 calls the Worker makes (prepare/bind/all and batch), over SQLite. */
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

/** Answers keyed by tool, arguments and copy version (src/rpc.ts), least recently used out first. */
export class MemoryCache {
  private entries = new Map<string, string>();
  private bytes = 0;
  private limit: number;
  constructor(limit: number) {
    this.limit = limit;
  }

  async match(key: Request): Promise<Response | undefined> {
    const text = this.entries.get(key.url);
    if (text === undefined) return undefined;
    this.entries.delete(key.url);
    this.entries.set(key.url, text);
    return new Response(text);
  }

  async put(key: Request, response: Response): Promise<void> {
    const text = await response.text();
    if (text.length * 2 > this.limit / 8) return;
    const old = this.entries.get(key.url);
    if (old !== undefined) {
      this.bytes -= old.length * 2;
      this.entries.delete(key.url);
    }
    this.entries.set(key.url, text);
    this.bytes += text.length * 2;
    for (const [k, v] of this.entries) {
      if (this.bytes <= this.limit) break;
      this.entries.delete(k);
      this.bytes -= v.length * 2;
    }
  }
}

const copy = new Copy();
const env = {
  DB: sqliteD1(() => copy.get()),
  REQUEST_LIMITER: {limit: async () => ({success: true})},
  RELEASE_SHA: RELEASE,
  ANSWER_CACHE: new MemoryCache(CACHE_BYTES),
} as unknown as Env;
const worker = makeWorker(makeLiveBackend());

async function readBody(req: IncomingMessage): Promise<Buffer | null> {
  const chunks: Buffer[] = [];
  let size = 0;
  for await (const chunk of req) {
    size += chunk.length;
    if (size > MAX_BODY_BYTES) return null;
    chunks.push(chunk);
  }
  return Buffer.concat(chunks);
}

async function handle(req: IncomingMessage, res: ServerResponse): Promise<void> {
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
  const request = new Request(`https://ecfr.1102tools.com${path}`, {method: req.method, headers, body: body ? new Uint8Array(body) : undefined});
  const pending: Promise<unknown>[] = [];
  const response = await worker.fetch(request, env, {waitUntil: (p: Promise<unknown>) => pending.push(p)} as unknown as ExecutionContext);
  const out = Buffer.from(await response.arrayBuffer());
  const outHeaders: Record<string, string> = {};
  response.headers.forEach((value, name) => { outHeaders[name] = value; });
  // The Worker uses this origin server only when its release matches (shared/edge.ts originFirst).
  outHeaders["x-1102tools-release"] = RELEASE;
  outHeaders["content-length"] = String(out.length);
  res.writeHead(response.status, outHeaders).end(out);
  await Promise.allSettled(pending);
}

if (import.meta.main) {
  const server = createServer((req, res) => {
    handle(req, res).catch(error => {
      console.log(JSON.stringify({event: "origin_error", reason: error instanceof Error ? error.name : "Error"}));
      if (!res.headersSent) res.writeHead(500, {"content-type": "application/json"}).end('{"status":"error"}');
      else res.destroy();
    });
  });
  server.keepAliveTimeout = 65_000;
  server.requestTimeout = 60_000;
  server.listen(PORT, "0.0.0.0", () => console.log(JSON.stringify({event: "listening", port: PORT, release: RELEASE})));
  const stop = () => server.close(() => process.exit(0));
  process.on("SIGTERM", stop);
  process.on("SIGINT", stop);
}
