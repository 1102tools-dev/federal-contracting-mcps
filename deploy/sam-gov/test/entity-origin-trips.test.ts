// SAM.gov entity and exclusion questions read only the origin server's copy (POST /entities/query). These tests
// guard the December 2026 cleanup (wave 2, group 9): a question makes as few origin round trips as it can without
// changing any answer, an origin error that a retry cannot fix is not retried, a quarantine read that fails is
// said and not cached, and every origin request carries the tool call's request ID.
import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import {mkdtempSync, readFileSync, rmSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {DatabaseSync} from "node:sqlite";
import {after, before, mock, test} from "node:test";
import {fileURLToPath} from "node:url";
import worker, {handleMessage} from "../src/index.ts";
import {createEntityOriginDb, EntityOriginError} from "../src/entity-origin.ts";
import {REQUEST_ID_HEADER} from "../../shared/edge.ts";

const ROOT = fileURLToPath(new URL("../../../", import.meta.url));
const ORIGIN = {HISTORY_ORIGIN_URL: "https://sam-history-origin.example", ORIGIN_SECRET: "test-secret"};
const NOW = new Date("2026-10-11T15:00:00Z");
const call = (name: string, args: Record<string, unknown>) => ({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}});
const answer = (response: any) => response.result.structuredContent ?? response.result.content;

let dir = "", built: {origin: string; d1: string; names: string};
let originSqlite: DatabaseSync, oppSqlite: DatabaseSync;
const realCaches = (globalThis as any).caches;

function memoryCache() {
  const store = new Map<string, string>();
  return {store, match: async (key: Request) => store.has(key.url) ? new Response(store.get(key.url)) : undefined,
    put: async (key: Request, response: Response) => { store.set(key.url, await response.text()); }};
}

before(() => {
  dir = mkdtempSync(join(tmpdir(), "sam-entity-trips-"));
  built = JSON.parse(execFileSync("python3", ["-I", join(ROOT, "tests/sam_exclusion_parity_dbs.py"), dir], {encoding: "utf8"}));
  originSqlite = new DatabaseSync(built.origin, {readOnly: true});
  oppSqlite = new DatabaseSync(":memory:");
  oppSqlite.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  mock.timers.enable({apis: ["Date"], now: NOW});
});

after(() => {
  mock.timers.reset();
  (globalThis as any).caches = realCaches;
  originSqlite?.close();
  oppSqlite?.close();
  if (dir) rmSync(dir, {recursive: true, force: true});
});

const d1 = (sqlite: DatabaseSync) => ({prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () =>
  ({results: sqlite.prepare(sql).all(...values as any[]) as any[]})})})});

type Request_ = {statements: {sql: string; params: unknown[]}[]; bytes: number; headers: Headers};
/** The origin query server's contract ({sql, params} or {batch}) over a local SQLite copy; records each request. */
function originFetch(sqlite: DatabaseSync, requests: Request_[]): typeof fetch {
  return (async (_input: RequestInfo | URL, init?: RequestInit) => {
    const text = String(init?.body);
    const body = JSON.parse(text);
    const statements = body.batch ?? [body];
    requests.push({statements, bytes: new TextEncoder().encode(text).length, headers: new Headers(init?.headers)});
    const run = (s: {sql: string; params: unknown[]}) => ({results: sqlite.prepare(s.sql).all(...(s.params as any[]) ?? [])});
    return Response.json(body.batch ? {batch: body.batch.map(run)} : run(body));
  }) as typeof fetch;
}

const isStamp = (r: Request_) => r.statements.length === 1 && /^SELECT s\.kind, s\.sha256, s\.loaded_at/.test(r.statements[0].sql.trim());

test("each question makes the fewest origin requests, and the load stamp is read once per five minutes", async () => {
  // Production has no ANSWER_CACHE binding: the edge cache (caches.default) and the per-isolate stamp memo answer.
  (globalThis as any).caches = {default: memoryCache()};
  const requests: Request_[] = [];
  const env = {DB: d1(oppSqlite), ...ORIGIN, ENTITY_ORIGIN: "on", EXCLUSION_ORIGIN: "on",
    ENTITY_ORIGIN_FETCH: originFetch(originSqlite, requests)} as any;
  const ask = async (name: string, args: Record<string, unknown>) => {
    const start = requests.length;
    const data = answer(await handleMessage(call(name, args), env));
    assert.equal(data.error, undefined, `${name} ${JSON.stringify(args)} answered`);
    const sent = requests.slice(start);
    return {data, total: sent.length, stamps: sent.filter(isStamp).length, sent};
  };
  const cold = await ask("search_entities", {legal_business_name: "Sherwin-Williams"});
  assert.equal(cold.stamps, 1, "the first question in an isolate reads the load stamp");
  const counts: Record<string, number> = {};
  for (const [label, name, args] of [
    ["name search", "search_entities", {legal_business_name: "Kwal-Howells"}],
    ["UEI search", "search_entities", {uei: "VZCLHNYYTGM7"}],
    ["exclusion name search", "search_exclusions", {entity_name: "Coronado"}],
    ["\"Last, First\" exclusion", "search_exclusions", {entity_name: "Jones, Robert Edward"}],
    ["no-match search", "search_entities", {legal_business_name: "Zzyzx Nonexistent Holdings"}],
    ["exclusion no-match search", "search_exclusions", {entity_name: "Zzyzx Nonexistent Holdings"}],
  ] as [string, string, Record<string, unknown>][]) {
    const asked = await ask(name, args);
    assert.equal(asked.stamps, 0, `${label}: the stamp is remembered`);
    counts[label] = asked.total;
  }
  assert.deepEqual(counts, {
    "name search": 1, "UEI search": 1, "exclusion name search": 1, "\"Last, First\" exclusion": 1,
    "no-match search": 2, "exclusion no-match search": 2,
  });
  // Every batched request stays inside the origin's 128 KB request limit and 100,000-character statement limit.
  for (const r of requests) {
    assert.ok(r.bytes <= 128 * 1024, `request of ${r.bytes} bytes`);
    for (const s of r.statements) assert.ok(s.sql.length <= 100_000);
  }
  mock.timers.setTime(NOW.getTime() + 4 * 60_000);
  assert.equal((await ask("search_entities", {legal_business_name: "Geerling"})).stamps, 0, "still remembered after 4 minutes");
  mock.timers.setTime(NOW.getTime() + 6 * 60_000);
  assert.equal((await ask("search_entities", {legal_business_name: "Otopro"})).stamps, 1, "read again after 5 minutes");
  mock.timers.setTime(NOW.getTime());
});

// ---- Errors a retry cannot fix are not retried ----

/** A small origin copy with one registration and one quarantined (skipped) record. */
function smallOrigin() {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../entity-schema.sql", import.meta.url), "utf8"));
  sqlite.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds,rejected_rows) VALUES (?,?,?,?,?,?,?,?,?,?)")
    .run("entities", "SAM_PUBLIC_UTF-8_MONTHLY_V2_20261004.ZIP", "2026-10-04", "https://sam.gov/public", "2026-10-11T07:00:00Z", 1, "sha", 0, 0, 2);
  sqlite.prepare("INSERT INTO entities (entity_id,uei,legal_business_name,registration_status,state) VALUES (?,?,?,?,?)")
    .run("e1", "ABCDEFGHIJK1", "Alpha Systems LLC", "Active", "VA");
  sqlite.exec("INSERT INTO entity_quarantine VALUES ('QQQQQQQQQQQ1','7WTV1','SC INDUSTRIAL SALES, LLC','ambiguous_merged_registration'), ('QQQQQQQQQQQ2','','VOSTOCK LLC','entity_api_unreadable_record')");
  return sqlite;
}

for (const [label, reply, expected] of [
  ["HTTP 400 (the query was refused)", () => new Response("{}", {status: 400}), 1],
  ["HTTP 503 Origin busy", () => Response.json({error: "Origin busy; try again shortly."}, {status: 503}), 1],
  ["HTTP 504 (the origin's query timed out)", () => new Response("", {status: 504}), 1],
  ["a Worker-side timeout", () => { throw new DOMException("The operation timed out.", "TimeoutError"); }, 1],
  ["a network failure", () => { throw new TypeError("fetch failed"); }, 2],
] as [string, () => Response, number][]) {
  test(`an entity origin ${label} is tried ${expected === 1 ? "once, not retried" : "twice (one retry)"}`, async () => {
    let calls = 0;
    const env = {DB: d1(oppSqlite), ...ORIGIN, ENTITY_ORIGIN: "on", EXCLUSION_ORIGIN: "on",
      ENTITY_ORIGIN_FETCH: (async () => { calls++; return reply(); }) as typeof fetch} as any;
    for (const [name, args] of [["search_entities", {uei: "ABCDEFGHIJK1"}], ["search_exclusions", {uei: "ABCDEFGHIJK1"}]] as const) {
      calls = 0;
      const response: any = await handleMessage(call(name, args), env);
      assert.equal(response.result.isError, true);
      assert.match(response.result.content[0].text, /temporarily unavailable/);
      assert.equal(calls, expected, `${name}: ${calls} origin requests`);
    }
  });
}

test("the entity origin error keeps its HTTP status", async () => {
  const db = createEntityOriginDb("https://o.example", "s", (async () => Response.json({error: "busy"}, {status: 503})) as typeof fetch);
  const error = await db.prepare("SELECT 1").bind().all().catch(e => e);
  assert.ok(error instanceof EntityOriginError);
  assert.equal(error.status, 503);
  assert.equal(error.category, "entity_origin_http");
});

test("one question's origin requests share one time budget, so a slow origin cannot run two heavy queries at once", async () => {
  let calls = 0;
  const slow = (async (_input: RequestInfo | URL, init?: RequestInit) => {
    calls++;
    await new Promise((resolve, reject) => {
      const timer = setTimeout(resolve, 200);
      init?.signal?.addEventListener("abort", () => { clearTimeout(timer); reject(init.signal!.reason); });
    });
    return Response.json({results: []});
  }) as typeof fetch;
  const db = createEntityOriginDb("https://o.example", "s", slow, {timeoutMs: 150, budgetMs: 250});
  const started = performance.now();
  const first = await db.prepare("SELECT 1").bind().all().catch(e => e);
  assert.equal(first.category, "entity_origin_timeout");
  const second = await db.prepare("SELECT 2").bind().all().catch(e => e);
  assert.equal(second.category, "entity_origin_timeout");
  const third = await db.prepare("SELECT 3").bind().all().catch(e => e);
  assert.equal(third.category, "entity_origin_timeout");
  assert.ok(performance.now() - started < 400, "the budget bounds the whole question");
  assert.equal(calls, 2, "no request starts once the budget is spent");
});

// ---- A quarantine read that fails is said, and the answer is not cached ----

test("when the quarantine list cannot be read, the answer says it is incomplete and is not cached", async () => {
  const sqlite = smallOrigin();
  const requests: Request_[] = [];
  const fetchImpl = originFetch(sqlite, requests);
  const failing = (async (input: RequestInfo | URL, init?: RequestInit) => {
    if (/entity_quarantine/.test(String(init?.body))) return Response.json({error: "no such table: entity_quarantine"}, {status: 400});
    return fetchImpl(input, init);
  }) as typeof fetch;
  const cache = memoryCache();
  const env = {DB: d1(oppSqlite), ...ORIGIN, ENTITY_ORIGIN: "on", ENTITY_ORIGIN_FETCH: failing, ANSWER_CACHE: cache} as any;
  const data = answer(await handleMessage(call("search_entities", {uei: "QQQQQQQQQQQ1"}), env));
  assert.equal(data.error, undefined, "the registration answer still comes back");
  assert.equal(data.totalRecords, 0);
  assert.equal(data.incomplete, true);
  assert.ok(data.notes.some((n: string) => /skipped|left out/.test(n) && /check SAM\.gov/i.test(n)), JSON.stringify(data.notes));
  assert.equal(cache.store.size, 0, "an incomplete answer is not cached");
  // A question the quarantine list cannot affect is answered and cached as before.
  const plain = answer(await handleMessage(call("search_entities", {state_code: "VA"}), env));
  assert.equal(plain.incomplete, undefined);
  assert.equal(cache.store.size, 1);
});

test("a registration skipped from SAM.gov's daily API is described as the last good version; monthly-file skips keep their wording", async () => {
  const sqlite = smallOrigin();
  const env = {DB: d1(oppSqlite), ...ORIGIN, ENTITY_ORIGIN: "on", ENTITY_ORIGIN_FETCH: originFetch(sqlite, [])} as any;
  const daily = answer(await handleMessage(call("search_entities", {uei: "QQQQQQQQQQQ2"}), env));
  assert.ok(daily.notes.some((n: string) => /a newer SAM\.gov update for VOSTOCK LLC \(UEI QQQQQQQQQQQ2\) couldn't be read; this shows the last good version/i.test(n) && /check SAM\.gov/i.test(n)), JSON.stringify(daily.notes));
  assert.ok(!daily.notes.some((n: string) => /malformed record for VOSTOCK/.test(n)));
  const monthly = answer(await handleMessage(call("search_entities", {uei: "QQQQQQQQQQQ1"}), env));
  assert.ok(monthly.notes.some((n: string) => /public file had a malformed record for SC INDUSTRIAL SALES, LLC \(UEI QQQQQQQQQQQ1\), so it is not in this hosted copy/.test(n)));
});

// ---- Logs ----

test("tool_call lines name the origin backend, origin requests carry the call's request ID, and failures name the service", async () => {
  const sqlite = smallOrigin();
  (globalThis as any).caches = undefined; // no answer cache: every call reaches the origin
  const requests: Request_[] = [];
  const env = {DB: d1(oppSqlite), ...ORIGIN, ENTITY_ORIGIN: "on", EXCLUSION_ORIGIN: "on", ENTITY_ORIGIN_FETCH: originFetch(sqlite, requests),
    REQUEST_LIMITER: {limit: async () => ({success: true})}} as any;
  // get_data_status also reads the opportunity archive at the same origin (/query): an empty answer, never the network.
  const history = mock.method(globalThis, "fetch", async () => Response.json({results: []}));
  const lines: any[] = [];
  const log = mock.method(console, "log", (line: unknown) => { try { lines.push(JSON.parse(String(line))); } catch { /* not a log line */ } });
  try {
    const post = (name: string, args: Record<string, unknown>) => worker.fetch(new Request("https://sam.1102tools.com/mcp",
      {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(call(name, args))}), env);
    for (const name of ["search_entities", "search_exclusions", "get_data_status"]) {
      const start = requests.length;
      const response = await post(name, name === "get_data_status" ? {} : {uei: "ABCDEFGHIJK1"});
      const line = lines.filter(l => l.event === "tool_call").at(-1);
      assert.equal(line.tool, name);
      assert.equal(line.backend, "origin", `${name} tool_call backend`);
      const sent = requests.slice(start);
      assert.ok(sent.length > 0);
      for (const r of sent) assert.equal(r.headers.get(REQUEST_ID_HEADER), line.rid, "the origin sees the tool call's rid");
      assert.equal(response.headers.get(REQUEST_ID_HEADER), line.rid);
    }
    const failing = {...env, ENTITY_ORIGIN_FETCH: (async () => Response.json({error: "busy"}, {status: 503})) as typeof fetch};
    await worker.fetch(new Request("https://sam.1102tools.com/mcp", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(call("search_entities", {uei: "ABCDEFGHIJK1"}))}), failing);
    const failed = lines.filter(l => l.event === "tool_failed").at(-1);
    assert.equal(failed.service, "sam-gov");
    assert.equal(failed.error, "entity_origin_http");
  } finally {
    log.mock.restore();
    history.mock.restore();
  }
});
