// SAM.gov exclusions from the origin server's copy (EXCLUSION_ORIGIN) must answer exactly as the D1 copy does.
// Both copies are built from the same real public-file rows by the real loaders (the D1 loader and its name-index
// sync; the origin loader and its own name index): tests/sam_exclusion_parity_dbs.py. The origin is reached through
// the Worker's real remote client, as /entities/query. Every statement the origin path sends is kept in
// test/fixtures/exclusion-origin-sql.json, which tests/test_sam_entities_origin.py runs through the origin query
// server's authorizer (UPDATE_EXCLUSION_ORIGIN_SQL=1 rewrites it after an intended SQL change).
import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import {existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {DatabaseSync} from "node:sqlite";
import {after, before, mock, test} from "node:test";
import {fileURLToPath} from "node:url";
import {handleMessage} from "../src/index.ts";
import {D1_FALLBACK, ENTITY_ORIGIN_DEGRADED_NOTE, EXCLUSION_ORIGIN_DEGRADED_NOTE} from "../src/entity-origin.ts";

const ROOT = fileURLToPath(new URL("../../../", import.meta.url));
const SQL_FIXTURE = new URL("./fixtures/exclusion-origin-sql.json", import.meta.url);
const ORIGIN = {HISTORY_ORIGIN_URL: "https://sam-history-origin.example", ORIGIN_SECRET: "test-secret"};
const NOW = new Date("2026-10-11T15:00:00Z");

type Sent = {sql: string; params: unknown[]; batch: boolean};
let dir = "", built: {origin: string; d1: string; names: string; cross_uei: string};
let originSqlite: DatabaseSync, d1Sqlite: DatabaseSync, namesSqlite: DatabaseSync, oppSqlite: DatabaseSync, historySqlite: DatabaseSync;
const realFetch = globalThis.fetch;

before(() => {
  dir = mkdtempSync(join(tmpdir(), "sam-exclusion-parity-"));
  built = JSON.parse(execFileSync("python3", ["-I", join(ROOT, "tests/sam_exclusion_parity_dbs.py"), dir], {encoding: "utf8"}));
  originSqlite = new DatabaseSync(built.origin, {readOnly: true});
  d1Sqlite = new DatabaseSync(built.d1, {readOnly: true});
  namesSqlite = new DatabaseSync(built.names, {readOnly: true});
  oppSqlite = new DatabaseSync(":memory:");
  oppSqlite.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  // get_data_status also reads the opportunity archive at the same origin (HISTORY_ORIGIN_URL/query): an empty one.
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

/** A D1 binding over local SQLite; logs each statement it runs. */
function d1(sqlite: DatabaseSync, log: string[] = []) {
  return {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => {
    log.push(sql);
    return {results: sqlite.prepare(sql).all(...values as any[]) as any[]};
  }})})};
}

/** The largest request body sent to the origin: its gateway and query server accept at most 128 KB. */
let largestBody = 0;

/** The origin query server's contract (POST /entities/query, {sql, params} or {batch}) over the origin copy. */
function originFetch(sent: Sent[], urls: string[], fail = false): typeof fetch {
  return (async (input: RequestInfo | URL, init?: RequestInit) => {
    urls.push(String(input));
    if (fail) return new Response("bad gateway", {status: 502});
    const body = JSON.parse(String(init?.body));
    largestBody = Math.max(largestBody, new TextEncoder().encode(String(init?.body)).length);
    // The origin query server's limits: 128 KB a request, 16 statements a batch, 100,000 characters a statement.
    assert.ok(new TextEncoder().encode(String(init?.body)).length <= 128 * 1024, "request over 128 KB");
    if (body.batch) assert.ok(body.batch.length >= 1 && body.batch.length <= 16, `batch of ${body.batch.length} statements`);
    for (const s of body.batch ?? [body]) assert.ok(s.sql.length <= 100_000, `statement of ${s.sql.length} characters`);
    const run = (s: {sql: string; params: unknown[]}, batch: boolean) => {
      sent.push({sql: s.sql, params: s.params ?? [], batch});
      return {results: originSqlite.prepare(s.sql).all(...(s.params as any[]) ?? [])};
    };
    return Response.json(body.batch ? {batch: body.batch.map((s: any) => run(s, true))} : run(body, false));
  }) as typeof fetch;
}

function envs(extra: Record<string, unknown> = {}) {
  const d1Log: string[] = [], namesLog: string[] = [], sent: Sent[] = [], urls: string[] = [];
  const base = {DB: d1(oppSqlite), ENTITY_DB: d1(d1Sqlite, d1Log), NAME_INDEX_DB: d1(namesSqlite, namesLog), ...ORIGIN};
  return {d1Log, namesLog, sent, urls, d1Env: base as any,
    originEnv: {...base, EXCLUSION_ORIGIN: "on", ENTITY_ORIGIN_FETCH: originFetch(sent, urls), ...extra} as any};
}

const call = (name: string, args: Record<string, unknown>) => ({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}});
const answer = (response: any) => response.result.structuredContent ?? response.result.content;

/** Questions asked the way the tool description says: names (exact, partial, "Last, First", lowercase, punctuation,
 *  misspelled for possible matches), UEI/CAGE, states (code and name), agencies, countries, programs, classes,
 *  active and terminated records, pages, and values no record uses (which must refuse, not say "no match"). */
const CASES: Record<string, unknown>[] = [
  {}, {size: 100}, {page: 1, size: 5},
  {entity_name: "2M Solutions"}, {entity_name: "2m solutions inc"}, {entity_name: "Coronado"}, {entity_name: "Jones, Robert Edward"},
  {entity_name: "Robert Jones"}, {entity_name: "Gueringer"}, {entity_name: "0DAY"}, {entity_name: "101 Days Campaign"},
  {entity_name: "1st Community Health Center"}, {entity_name: "24/7 Express"}, {entity_name: "11:11 Lifestyle"},
  {entity_name: "Coronadoo"}, {entity_name: "Hayrapetyn"}, {entity_name: "Zzyzx Nonexistent Holdings"},
  {entity_name: "Jones", state_province: "Texas"}, {entity_name: "Jones", classification: "Individual", excluding_agency_code: "HHS"},
  {uei: "Y8CHG5Y7Z488"}, {uei: "l17wkgmb3kv7"}, {uei: "VZCLHNYYTGM7"}, {cage_code: "L0KT7"}, {cage_code: "21C39"}, {uei: "AAAAAAAAAAAA"},
  {state_province: "AZ"}, {state_province: "Texas"}, {state_province: "ON"}, {state_province: "ontario"}, {state_province: "ZZ"},
  {excluding_agency_code: "HHS"}, {excluding_agency_code: "opm", size: 3}, {excluding_agency_code: "XYZ"},
  {country: "RUS"}, {country: "CAN", classification: "Firm"}, {country: "QQQ"},
  {classification: "Individual"}, {classification: "Vessel"}, {exclusion_program: "NonProcurement"},
  {exclusion_program: "Reciprocal", state_province: "FL", page: 1, size: 3},
  // Cross-reference ("also") names, "Last First" without a comma, a short name, a state blank or in the city field.
  {entity_name: "Coleman"}, {entity_name: "Jason Junior Coleman"}, {entity_name: "Ayvazyan"}, {entity_name: "Hayrapetyan Arman"},
  {entity_name: "DAY"}, {entity_name: "0DAY", country: "RUS", state_province: "Moscow"},
  // The largest name SQL: every spelling, many letters with their own case pairs, and a state filter's second query.
  {entity_name: "Ёжиков Щукин", state_province: "Moscow", country: "RUS"},
  {entity_name: "Ёжиков-Щукинъ Эдуард Юрьевич Фёдорович Ψαλτήρας Ωμέγα Ђорђевић Љубомир Њего, Жанна Зиновий Ћирило Џемаил Ѓорѓи ÆØÅ ÇĞİŞ Œuvre Þórður Ðorđe ẞtraße ĦŻĠ ŁĆŃŚŹ ĚŠČŘŽ ŐŰ ĀĒĪŪ ĄĘĮŲ"},
];

test("search_exclusions: the origin copy answers every fixture question exactly as D1 does, through the name index", async () => {
  const {d1Env, originEnv, d1Log, sent, urls} = envs();
  for (const args of CASES) {
    const fromD1 = answer(await handleMessage(call("search_exclusions", args), d1Env));
    const before = sent.length, d1Before = d1Log.length;
    const fromOrigin = answer(await handleMessage(call("search_exclusions", args), originEnv));
    assert.deepEqual(fromOrigin, fromD1, `answers differ for ${JSON.stringify(args)}`);
    assert.ok(sent.length > before, `the origin answered ${JSON.stringify(args)}`);
    assert.equal(d1Log.length, d1Before, `D1 was not read for ${JSON.stringify(args)}`);
    // A name search used each copy's name index (one main query, started from the index's candidates). The origin
    // copy looks its index up inside that query (the index is in the same database): one request.
    if (typeof args.entity_name === "string" && !(fromD1 as any).error) {
      const mains = (log: string[]) => log.filter(sql => sql.includes("matched_names AS MATERIALIZED"));
      const originMains = mains(sent.slice(before).map(s => s.sql));
      // With a state filter, a second query counts the records it leaves out (state blank or in the city field).
      assert.equal(originMains.length, args.state_province ? 2 : 1, `origin name index used for ${args.entity_name}`);
      for (const sql of originMains) assert.match(sql, /name_idx AS c CROSS JOIN exclusions/);
      assert.ok(!sent.slice(before).some(s => /^SELECT s\.source_sha/.test(s.sql.trim())), "no separate index lookup");
    }
  }
  assert.ok(urls.every(url => url === "https://sam-history-origin.example/entities/query"));
  // The D1 path used its index too: one main query per name search, each from candidates.
  const d1Mains = d1Log.filter(sql => sql.includes("matched_names AS MATERIALIZED"));
  assert.ok(d1Mains.length > 0 && d1Mains.every(sql => /json_each\(\?\) AS c CROSS JOIN exclusions/.test(sql)));
  assert.ok(largestBody > 0 && largestBody <= 128 * 1024, `largest origin request body: ${largestBody} bytes`);
  if (process.env.SHOW_ORIGIN_BODY === "1") console.log(`largest exclusion origin request body: ${largestBody} bytes`);
  writeOrCheckSqlFixture(sent);
});

test("the fixture answers are the real ones: active and terminated records, Last-First, state names, possible matches", async () => {
  const {originEnv} = envs();
  const ask = async (args: Record<string, unknown>) => answer(await handleMessage(call("search_exclusions", args), originEnv)) as any;
  const twoM = await ask({entity_name: "2M Solutions"});
  assert.equal(twoM.totalRecords, 2);
  assert.equal(twoM.activeRecordsInFile, 1);
  assert.deepEqual(twoM.excludedEntity.map((e: any) => e.exclusionActions.listOfActions[0].recordStatus).sort(), ["Active", "Inactive"]);
  const jones = await ask({entity_name: "Jones, Robert Edward", state_province: "Texas"});
  assert.ok(jones.totalRecords >= 1 && jones.notes.some((n: string) => /Last, First/.test(n)) && jones.notes.some((n: string) => /searched as TX/.test(n)));
  assert.ok(Array.isArray((await ask({entity_name: "Coronadoo"})).possibleMatches), "a name with no match lists possible matches");
  const cross = await ask({uei: built.cross_uei});
  assert.equal(cross.totalRecords, 2);
  assert.equal(cross.activeRecordsInFile, 1);
  assert.match(JSON.stringify(await ask({state_province: "ZZ"})), /not used by any record/);
  // Firms listed "also Jason Junior Coleman, Kimberly Djai Coleman" are found by his name, marked and listed last.
  const coleman = await ask({entity_name: "Jason Junior Coleman"});
  assert.ok(coleman.totalRecords === 0 && coleman.crossReferenceMatches >= 2 && coleman.listedRecords === coleman.crossReferenceMatches
    && coleman.excludedEntity.every((e: any) => e.matchedOn === "crossReference" && /Jason Junior Coleman/.test(e.matchedName)));
  const arman = await ask({entity_name: "Hayrapetyan Arman"});
  assert.ok(arman.totalRecords >= 1 && arman.excludedEntity.some((e: any) => e.exclusionIdentification.lastName === "Hayrapetyan"));
  const moscow = await ask({entity_name: "0DAY", country: "RUS", state_province: "Moscow"});
  assert.ok(moscow.notes.some((n: string) => /in the city field instead/.test(n)), JSON.stringify(moscow.notes));
  assert.equal((await ask({excluding_agency_code: "HHS"})).file_date, "2026-10-10");
});

test("search_entities' active-exclusion cross-reference and get_data_status agree between the copies", async () => {
  const {d1Env, originEnv, sent} = envs({ENTITY_ORIGIN: "on"});
  for (const args of [{uei: built.cross_uei}, {entity_name: "JLBB"}, {state: "LA"}]) {
    const fromD1 = answer(await handleMessage(call("search_entities", args), d1Env));
    const fromOrigin = answer(await handleMessage(call("search_entities", args), originEnv));
    assert.deepEqual(fromOrigin, fromD1, `search_entities ${JSON.stringify(args)}`);
  }
  const reg = (answer(await handleMessage(call("search_entities", {uei: built.cross_uei}), originEnv)) as any).entityData[0].entityRegistration;
  assert.match(reg.exclusionStatusNote, /active since 2026-09-30/);
  const status = async (env: any) => {
    const data = answer(await handleMessage(call("get_data_status", {}), env)) as any;
    assert.ok(data.exclusions?.file_name && data.entities?.file_name, JSON.stringify(data).slice(0, 300));
    return {entities: data.entities, exclusions: data.exclusions};
  };
  const [origin, fromD1] = [await status(originEnv), await status(d1Env)];
  assert.deepEqual(origin.exclusions, fromD1.exclusions, "the exclusion status is the same from either copy");
  // The entity status adds the origin's daily-update columns (no updates in this monthly-only build).
  const {updates_through, api_backfill_at, base_sha256, api_rows, ...entities} = origin.entities;
  assert.deepEqual([updates_through, api_backfill_at, api_rows], [null, null, 0]);
  assert.ok(base_sha256);
  assert.deepEqual(entities, fromD1.entities);
  assert.ok(sent.some(s => s.sql.includes("FROM extract_status s WHERE kind IN")));
});

test("each switch moves only its own dataset: EXCLUSION_ORIGIN alone, ENTITY_ORIGIN alone", async () => {
  // Exclusions only: entity searches and the entity status stay on D1.
  let e = envs();
  await handleMessage(call("search_entities", {uei: built.cross_uei}), e.originEnv);
  assert.deepEqual(e.sent, []);
  await handleMessage(call("get_data_status", {}), e.originEnv);
  assert.deepEqual(e.sent.map(s => s.params), [["exclusions"]], "only the exclusion status is read from the origin");
  assert.ok(e.d1Log.some(sql => sql.includes("FROM extract_status s WHERE kind IN")), "the entity status is read from D1");
  // Entities only: exclusion searches stay on D1; the status reads exclusions from D1.
  e = envs({EXCLUSION_ORIGIN: "off", ENTITY_ORIGIN: "on"});
  await handleMessage(call("search_exclusions", {entity_name: "Coronado"}), e.originEnv);
  assert.deepEqual(e.sent, []);
  await handleMessage(call("get_data_status", {}), e.originEnv);
  assert.deepEqual(e.sent.map(s => s.params), [["entities"]]);
  // Both: one read of both kinds from the origin.
  e = envs({ENTITY_ORIGIN: "on"});
  await handleMessage(call("get_data_status", {}), e.originEnv);
  assert.deepEqual(e.sent.map(s => s.params), [["entities", "exclusions"]]);
});

test("an unreachable origin is a temporarily-unavailable error and D1 is never read (no fallback since 2026-12-21)", async () => {
  const sent: Sent[] = [], urls: string[] = [], store = new Map<string, string>();
  const cache = {match: async (key: Request) => store.has(key.url) ? new Response(store.get(key.url)) : undefined,
    put: async (key: Request, response: Response) => { store.set(key.url, await response.text()); }};
  const {d1Env} = envs();
  const log: string[] = [];
  const env = {...d1Env, EXCLUSION_ORIGIN: "on", ENTITY_ORIGIN_FETCH: originFetch(sent, urls, true), ANSWER_CACHE: cache,
    ENTITY_DB: d1(d1Sqlite, log), NAME_INDEX_DB: d1(namesSqlite, log)};
  assert.equal(D1_FALLBACK.exclusions, false);
  const response: any = await handleMessage(call("search_exclusions", {entity_name: "Coronado"}), env);
  assert.ok(urls.length > 0);
  assert.equal(response.result.isError, true);
  assert.match(response.result.content[0].text, /temporarily unavailable/);
  assert.deepEqual(log, []);
  assert.equal(store.size, 0);
});


/** Keeps the fixture of every distinct statement the origin path sends (first parameters seen) current. */
function writeOrCheckSqlFixture(sent: Sent[]) {
  const unique = new Map<string, Sent>();
  for (const s of sent) if (!unique.has(s.sql)) unique.set(s.sql, s);
  const statements = [...unique.values()];
  const text = JSON.stringify(statements, null, 1) + "\n";
  if (process.env.UPDATE_EXCLUSION_ORIGIN_SQL === "1" || !existsSync(SQL_FIXTURE)) {
    writeFileSync(SQL_FIXTURE, text);
    return;
  }
  const saved: Sent[] = JSON.parse(readFileSync(SQL_FIXTURE, "utf8"));
  assert.deepEqual(statements.map(s => s.sql).sort(), saved.map(s => s.sql).sort(),
    "The exclusion SQL sent to the origin changed: rerun with UPDATE_EXCLUSION_ORIGIN_SQL=1 and run tests/test_sam_entities_origin.py");
}
