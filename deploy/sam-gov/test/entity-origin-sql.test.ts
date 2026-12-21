// SAM.gov entity searches from the origin server's copy (ENTITY_ORIGIN) must answer exactly as the D1 copy does, and
// every statement they send must pass the origin query server's authorizer. Both copies are built from the same
// real public-file rows by the real loaders (tests/sam_exclusion_parity_dbs.py). The origin is reached through the
// Worker's real remote client, as /entities/query. Every statement the origin path sends is kept in
// test/fixtures/entity-origin-sql.json, which tests/test_sam_entities_origin.py runs through the origin query
// server's real authorizer (UPDATE_ENTITY_ORIGIN_SQL=1 rewrites it after an intended SQL change). 1.3.49 shipped a
// name search the authorizer refused (HTTP 400), so name questions fell back to D1 labeled degraded.
import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import {existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {DatabaseSync} from "node:sqlite";
import {after, before, mock, test} from "node:test";
import {fileURLToPath} from "node:url";
import {handleMessage} from "../src/index.ts";

const ROOT = fileURLToPath(new URL("../../../", import.meta.url));
const SQL_FIXTURE = new URL("./fixtures/entity-origin-sql.json", import.meta.url);
const ORIGIN = {HISTORY_ORIGIN_URL: "https://sam-history-origin.example", ORIGIN_SECRET: "test-secret"};
const NOW = new Date("2026-10-11T15:00:00Z");

type Sent = {sql: string; params: unknown[]; batch: boolean};
let dir = "", built: {origin: string; d1: string; names: string; cross_uei: string};
let originSqlite: DatabaseSync, d1Sqlite: DatabaseSync, namesSqlite: DatabaseSync, oppSqlite: DatabaseSync, historySqlite: DatabaseSync;
const realFetch = globalThis.fetch;

before(() => {
  dir = mkdtempSync(join(tmpdir(), "sam-entity-origin-sql-"));
  built = JSON.parse(execFileSync("python3", ["-I", join(ROOT, "tests/sam_exclusion_parity_dbs.py"), dir], {encoding: "utf8"}));
  originSqlite = new DatabaseSync(built.origin, {readOnly: true});
  d1Sqlite = new DatabaseSync(built.d1, {readOnly: true});
  namesSqlite = new DatabaseSync(built.names, {readOnly: true});
  oppSqlite = new DatabaseSync(":memory:");
  oppSqlite.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  historySqlite = new DatabaseSync(":memory:");
  historySqlite.exec(readFileSync(new URL("../history-schema.sql", import.meta.url), "utf8"));
  globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
    assert.equal(String(input), "https://sam-history-origin.example/query");
    const body = JSON.parse(String(init?.body));
    const run = (q: {sql: string; params?: unknown[]}) => ({results: historySqlite.prepare(q.sql).all(...(q.params ?? []) as any[])});
    return Response.json(body.batch ? {batch: body.batch.map(run)} : run(body));
  }) as typeof fetch;
  mock.timers.enable({apis: ["Date"], now: NOW});
});

after(() => {
  mock.timers.reset();
  globalThis.fetch = realFetch;
  for (const db of [originSqlite, d1Sqlite, namesSqlite, oppSqlite, historySqlite]) db?.close();
  if (dir) rmSync(dir, {recursive: true, force: true});
});

function d1(sqlite: DatabaseSync, log: string[] = []) {
  return {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => {
    log.push(sql);
    return {results: sqlite.prepare(sql).all(...values as any[]) as any[]};
  }})})};
}

/** The largest request body sent to the origin: its gateway and query server accept at most 128 KB. */
let largestBody = 0;

/** The origin query server's contract (POST /entities/query, {sql, params} or {batch}) over the origin copy. */
function originFetch(sent: Sent[]): typeof fetch {
  return (async (_input: RequestInfo | URL, init?: RequestInit) => {
    const body = JSON.parse(String(init?.body));
    largestBody = Math.max(largestBody, new TextEncoder().encode(String(init?.body)).length);
    const run = (s: {sql: string; params: unknown[]}, batch: boolean) => {
      sent.push({sql: s.sql, params: s.params ?? [], batch});
      return {results: originSqlite.prepare(s.sql).all(...(s.params as any[]) ?? [])};
    };
    return Response.json(body.batch ? {batch: body.batch.map((s: any) => run(s, true))} : run(body, false));
  }) as typeof fetch;
}

const call = (name: string, args: Record<string, unknown>) => ({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}});
const answer = (response: any) => response.result.structuredContent ?? response.result.content;

/** Questions asked the way the tool description says: names (exact, partial, lowercase, punctuation, DBA, misspelled
 *  for possible matches, none), UEI/CAGE, NAICS (primary and any, 2-6 digits), states, business and SBA codes,
 *  registration status and purpose, sections, and pages. */
const CASES: Record<string, unknown>[] = [
  {legal_business_name: "Sherwin-Williams"}, {legal_business_name: "sherwin williams co"}, {legal_business_name: "JLBB"},
  {legal_business_name: "Kwal-Howells"}, {legal_business_name: "US & World Services"}, {legal_business_name: "Hanger Prosthetics and Orthotics, Inc."},
  {legal_business_name: "Sherwn Wiliams"}, {legal_business_name: "Zzyzx Nonexistent Holdings"}, {legal_business_name: "Veteran", state_code: "IL"},
  {legal_business_name: "LLC", registration_status: "E"}, {legal_business_name: "Sherwin", page: 1, size: 1},
  {legal_business_name: "Geerling", include_sections: ["All"]}, {legal_business_name: "Otopro", business_type_code: "A2"},
  {legal_business_name: "Read Holdings", sba_business_type_code: "A6"}, {legal_business_name: "Ackerson", primary_naics: "423450"},
  {legal_business_name: "Ackerson", any_naics: "4234"},
  {uei: "VZCLHNYYTGM7"}, {uei: "qp53qnnmmpn5"}, {uei: "AAAAAAAAAAAA"}, {cage_code: "21C39"}, {cage_code: "86tl8", include_sections: ["assertions"]},
  {state_code: "TX"}, {state_code: "TX", page: 1, size: 2}, {state_code: "TX", purpose_of_registration: "Z2"}, {purpose_of_registration: "Z2"},
  {state_code: "MO", primary_naics: "562910"}, {primary_naics: "54"}, {primary_naics: "5413"}, {primary_naics: "541330"},
  {any_naics: "541512"}, {any_naics: "4234"}, {any_naics: "423450", state_code: "NE"},
  {business_type_code: "A2"}, {business_type_code: "QF", state_code: "IL"}, {sba_business_type_code: "A6"}, {sba_business_type_code: "XX"},
  {registration_status: "E"}, {state_code: "ZZ"}, {},
];

test("search_entities: every statement the origin path sends passes as D1's answer would, and is kept for the authorizer check", async () => {
  const d1Log: string[] = [], sent: Sent[] = [];
  const base = {DB: d1(oppSqlite), ENTITY_DB: d1(d1Sqlite, d1Log), NAME_INDEX_DB: d1(namesSqlite), ...ORIGIN};
  const d1Env = base as any, originEnv = {...base, ENTITY_ORIGIN: "on", ENTITY_ORIGIN_FETCH: originFetch(sent)} as any;
  for (const args of CASES) {
    const fromD1 = answer(await handleMessage(call("search_entities", args), d1Env));
    const before = sent.length, d1Before = d1Log.length;
    const fromOrigin = answer(await handleMessage(call("search_entities", args), originEnv));
    assert.deepEqual(fromOrigin, fromD1, `answers differ for ${JSON.stringify(args)}`);
    if (!(fromD1 as any).error && !(typeof fromD1 === "object" && Array.isArray(fromD1))) {
      assert.ok(sent.length > before, `the origin answered ${JSON.stringify(args)}`);
      assert.equal(d1Log.length, d1Before, `D1 was not read for ${JSON.stringify(args)}`);
    }
  }
  assert.ok(sent.some(s => /entities_name_index/.test(s.sql)), "name searches used the origin's name index");
  assert.ok(largestBody > 0 && largestBody <= 128 * 1024, `largest origin request body: ${largestBody} bytes`);
  if (process.env.SHOW_ORIGIN_BODY === "1") console.log(`largest entity origin request body: ${largestBody} bytes`);
  writeOrCheckSqlFixture(sent);
});

/** Keeps the fixture of every distinct statement the origin path sends (first parameters seen) current. */
function writeOrCheckSqlFixture(sent: Sent[]) {
  const unique = new Map<string, Sent>();
  for (const s of sent) if (!unique.has(s.sql)) unique.set(s.sql, s);
  const statements = [...unique.values()];
  const text = JSON.stringify(statements, null, 1) + "\n";
  if (process.env.UPDATE_ENTITY_ORIGIN_SQL === "1" || !existsSync(SQL_FIXTURE)) {
    writeFileSync(SQL_FIXTURE, text);
    return;
  }
  const saved: Sent[] = JSON.parse(readFileSync(SQL_FIXTURE, "utf8"));
  assert.deepEqual(statements.map(s => s.sql).sort(), saved.map(s => s.sql).sort(),
    "The entity SQL sent to the origin changed: rerun with UPDATE_ENTITY_ORIGIN_SQL=1 and run tests/test_sam_entities_origin.py");
}
