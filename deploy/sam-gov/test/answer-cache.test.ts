// The answer cache returns the stored answer for an identical question, never
// another question's answer, stores only successful answers, and never serves
// an answer from before the latest data load.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import worker, {answerKey, archiveYield, handleMessage, loadStamp, opportunityEdits, opportunityScope, usedParamKeys} from "../src/index.ts";

function memoryCache() {
  const store = new Map<string, {body: string; control: string}>();
  return {
    store,
    match: async (key: Request) => {
      const entry = store.get(key.url);
      return entry ? new Response(entry.body, {headers: {"Cache-Control": entry.control}}) : undefined;
    },
    put: async (key: Request, response: Response) => { store.set(key.url, {body: await response.text(), control: response.headers.get("Cache-Control") ?? ""}); },
  };
}

function countingDb() {
  const db = {queries: 0, loadedAt: "2026-10-12T04:16:07Z", loadingStartedAt: null as string | null, prepare: (sql: string) => ({bind: () => ({all: async () => {
    if (/key = 'loaded_at'/.test(sql)) return {results: [{loaded_at: JSON.stringify(db.loadedAt), loading_started_at: db.loadingStartedAt && JSON.stringify(db.loadingStartedAt)}]};
    db.queries++;
    if (/load_status/.test(sql) && /SELECT key, value/.test(sql)) return {results: [{key: "file_date", value: JSON.stringify("2026-10-12")}, {key: "loaded_at", value: JSON.stringify("2026-10-12T04:16:07Z")}]};
    return {results: [{file_date_json: JSON.stringify("2026-10-12"), related_json: "[]", related_total: 0, notice_id: null}]};
  }})})};
  return db;
}

const call = (name: string, args: Record<string, unknown>, id = 1) => ({jsonrpc: "2.0", id, method: "tools/call", params: {name, arguments: args}});

test("identical questions hit the cache regardless of argument order; different ones miss", async () => {
  const cache = memoryCache(), db = countingDb();
  const env = {DB: db, ENTITY_DB: db, ANSWER_CACHE: cache, RELEASE_SHA: "r1"} as any;
  const first: any = await handleMessage(call("get_opportunity", {notice_id: "a".repeat(32)}), env);
  const used = db.queries;
  const trace: any = {};
  const second: any = await handleMessage(call("get_opportunity", {notice_id: "a".repeat(32)}, 2), env, trace);
  assert.equal(trace.cache, "hit");
  assert.equal(db.queries, used);
  assert.equal(second.id, 2);
  assert.deepEqual(second.result.structuredContent, first.result.structuredContent);
  const other: any = {};
  await handleMessage(call("get_opportunity", {notice_id: "b".repeat(32)}), env, other);
  assert.equal(other.cache, "miss");
});

test("the cache key ignores argument order but not values, tools or releases", async () => {
  const key = async (name: string, args: unknown, release = "r1") => (await answerKey(name, args, release)).url;
  const base = await key("search_opportunities", {keywords: "x", limit: 5, naics_codes: ["5415", "5416"]});
  assert.equal(await key("search_opportunities", {naics_codes: ["5415", "5416"], limit: 5, keywords: "x"}), base);
  for (const [name, args, release] of [
    ["search_opportunities", {keywords: "x", limit: 6, naics_codes: ["5415", "5416"]}, "r1"],
    ["search_opportunities", {keywords: "x", limit: 5, naics_codes: ["5416", "5415"]}, "r1"],
    ["summarize_opportunities", {keywords: "x", limit: 5, naics_codes: ["5415", "5416"]}, "r1"],
    ["search_opportunities", {keywords: "x", limit: 5, naics_codes: ["5415", "5416"]}, "r2"],
  ] as [string, unknown, string][]) assert.notEqual(await key(name, args, release), base);
  assert.match(base, /^https:\/\/answer-cache\.sam\.1102tools\.com\/[0-9a-f]{64}$/);
});

test("errors are not cached, a new release starts fresh, and cache lifetimes are bounded", async () => {
  const cache = memoryCache(), db = countingDb();
  const env = {DB: db, ENTITY_DB: db, ANSWER_CACHE: cache, RELEASE_SHA: "r1"} as any;
  const bad: any = await handleMessage(call("get_opportunity", {notice_id: "zz"}), env);
  assert.equal(bad.result.isError, true);
  assert.equal(cache.store.size, 0);
  await handleMessage(call("get_data_status", {}), env);
  assert.match([...cache.store.values()][0].control, /max-age=60$/);
  await handleMessage(call("get_opportunity", {notice_id: "c".repeat(32)}), env);
  assert.ok([...cache.store.values()].some(e => /max-age=86400$/.test(e.control)));
  const next: any = {};
  await handleMessage(call("get_data_status", {}), {...env, RELEASE_SHA: "r2"}, next);
  assert.equal(next.cache, "miss");
});

test("a broken cache never breaks a tool call, and the HTTP response says hit or miss", async () => {
  const db = countingDb();
  const broken = {match: async () => { throw new Error("cache down"); }, put: async () => { throw new Error("cache down"); }};
  const result: any = await handleMessage(call("get_data_status", {}), {DB: db, ENTITY_DB: db, ANSWER_CACHE: broken} as any);
  assert.equal(result.result.isError, undefined);
  const corrupt = {match: async () => new Response("not json"), put: async () => {}};
  const recovered: any = await handleMessage(call("get_data_status", {}), {DB: db, ENTITY_DB: db, ANSWER_CACHE: corrupt} as any);
  assert.equal(recovered.result.isError, undefined);
  const cache = memoryCache();
  const env = {DB: db, ENTITY_DB: db, ANSWER_CACHE: cache, REQUEST_LIMITER: {limit: async () => ({success: true})}} as any;
  const post = () => new Request("https://sam.1102tools.com/mcp", {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(call("get_data_status", {}))});
  assert.equal((await worker.fetch(post(), env)).headers.get("X-1102tools-Cache"), "miss");
  assert.equal((await worker.fetch(post(), env)).headers.get("X-1102tools-Cache"), "hit");
});

test("a new opportunities load retires older answers at once", async () => {
  const cache = memoryCache(), db = countingDb();
  const env = {DB: db, ENTITY_DB: db, ANSWER_CACHE: cache, RELEASE_SHA: "r1"} as any;
  const ask = async () => { const trace: any = {}; await handleMessage(call("get_opportunity", {notice_id: "d".repeat(32)}), env, trace); return trace.cache; };
  assert.equal(await ask(), "miss");
  assert.equal(await ask(), "hit");
  db.loadedAt = "2026-10-13T04:16:07Z";
  assert.equal(await ask(), "miss");
  assert.equal(await ask(), "hit");
});

test("answers given while an opportunities load is being written are never cached", async (t) => {
  t.mock.timers.enable({apis: ["Date"], now: new Date("2026-10-13T04:20:00Z")});
  const cache = memoryCache(), db = countingDb();
  const env = {DB: db, ENTITY_DB: db, ANSWER_CACHE: cache, RELEASE_SHA: "r1"} as any;
  db.loadingStartedAt = "2026-10-13T04:10:00Z";
  assert.equal(await loadStamp("opportunities", db as any, new Date()), null);
  const trace: any = {};
  await handleMessage(call("search_opportunities", {}), env, trace);
  assert.equal(trace.cache, undefined);
  assert.equal(cache.store.size, 0);
  // A marker over 30 minutes old is left from a crashed load and is ignored.
  db.loadingStartedAt = "2026-10-13T03:40:00Z";
  assert.equal(await loadStamp("opportunities", db as any, new Date()), JSON.stringify(db.loadedAt));
  db.loadingStartedAt = null;
  assert.equal(await loadStamp("opportunities", db as any, new Date()), JSON.stringify(db.loadedAt));
});

function publicDb() {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../entity-schema.sql", import.meta.url), "utf8"));
  for (const kind of ["entities", "exclusions"]) sqlite.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES (?,?,?,?,?,?,?,?,?)").run(kind, "file.zip", "2026-10-12", "https://sam.gov/public", "2026-10-12T10:00:00Z", 0, "sha-" + kind, 1, 1);
  const db = {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => ({results: sqlite.prepare(sql).all(...values as any[]) as any[]})})})};
  return {db, sqlite};
}

test("entity and exclusion stamps change with either load and are withheld mid-refresh", async () => {
  const {db, sqlite} = publicDb();
  const first = await loadStamp("public", db as any);
  assert.ok(first);
  sqlite.exec("UPDATE extract_status SET database_bytes = 2");
  assert.equal(await loadStamp("public", db as any), first);
  sqlite.exec("UPDATE extract_status SET loaded_at = '2026-10-12T14:00:00Z', sha256 = 'sha-new' WHERE kind = 'exclusions'");
  const second = await loadStamp("public", db as any);
  assert.ok(second && second !== first);
  sqlite.exec("INSERT INTO public_refresh_runs VALUES ('exclusions','applying','target','parser','{}',0,100,10,'2026-10','now','now','owner','later')");
  assert.equal(await loadStamp("public", db as any), null);
  const empty = new DatabaseSync(":memory:");
  empty.exec(readFileSync(new URL("../entity-schema.sql", import.meta.url), "utf8"));
  assert.equal(await loadStamp("public", {prepare: (sql: string) => ({bind: () => ({all: async () => ({results: empty.prepare(sql).all() as any[]})})})} as any), null);
});

test("no stamp means no caching, and the tool still answers", async () => {
  const cache = memoryCache(), db = countingDb();
  const broken = {...db, prepare: (sql: string) => /key = 'loaded_at'/.test(sql) ? {bind: () => ({all: async () => { throw new Error("down"); }})} : db.prepare(sql)};
  const env = {DB: broken, ENTITY_DB: broken, ANSWER_CACHE: cache, RELEASE_SHA: "r1"} as any;
  const trace: any = {};
  const result: any = await handleMessage(call("get_opportunity", {notice_id: "e".repeat(32)}), env, trace);
  assert.equal(result.result.isError, undefined);
  assert.equal(trace.cache, undefined);
  assert.equal(trace.scope, "active");
  assert.equal(cache.store.size, 0);
});

test("opportunityScope, archiveYield, opportunityEdits, and usedParamKeys classify telemetry without logging inputs", () => {
  const now = new Date("2026-12-09T12:00:00Z");
  assert.equal(opportunityScope("search_opportunities", {}, {}, now), "active");
  assert.equal(opportunityScope("search_opportunities", {include_archived: false, posted_from: "2020-01-01"}, {}, now), "active");
  assert.equal(opportunityScope("search_opportunities", {include_archived: true}, {}, now), "archived");
  assert.equal(opportunityScope("search_opportunities", {include_archived: true, posted_from: "2024-06-01"}, {}, now), "archived");
  assert.equal(opportunityScope("search_opportunities", {include_archived: true, posted_from: "2022-01-01"}, {}, now), "archived_older");
  assert.equal(opportunityScope("summarize_opportunities", {include_archived: true, posted_from: "2021-10-01"}, {}, now), "archived_older");
  assert.equal(opportunityScope("get_opportunity", {notice_id: "a"}, {found: true}, now), "active");
  assert.equal(opportunityScope("get_opportunity", {notice_id: "a"}, {found: true, archived: true}, now), "archived");
  assert.equal(opportunityScope("get_opportunity", {notice_id: "a"}, {found: true, related_notices: [{archived: true}]}, now), "active_enriched");
  assert.equal(opportunityScope("get_opportunity", {notice_id: "a"}, {found: true, change_history: [{changed_on: "2026-12-09"}]}, now), "active_enriched");
  assert.equal(opportunityScope("get_opportunity", {notice_id: "a"}, {found: true, revision_history: [{detected_date: "2026-12-09"}]}, now), "active_enriched");
  assert.equal(opportunityScope("search_entities", {}, {}, now), undefined);
  assert.equal(opportunityScope("get_data_status", {}, {}, now), undefined);

  assert.equal(opportunityEdits("get_opportunity", {found: true, change_history: [{changed_on: "2026-12-09"}]}), true);
  assert.equal(opportunityEdits("get_opportunity", {found: true, revision_history: [{detected_date: "2026-12-09"}]}), true);
  assert.equal(opportunityEdits("get_opportunity", {found: true, revision_history: []}), false);
  assert.equal(opportunityEdits("get_opportunity", {found: true, change_history: []}), false);
  assert.equal(opportunityEdits("search_opportunities", {change_history: [{}]}), false);

  assert.equal(archiveYield("search_opportunities", {include_archived: false}, {active_matches: 0, archived_matches: 5}), undefined);
  assert.equal(archiveYield("search_opportunities", {include_archived: true}, {active_matches: 0, archived_matches: 5}), "archived_only");
  assert.equal(archiveYield("search_opportunities", {include_archived: true}, {active_matches: 3, archived_matches: 5}), "both");
  assert.equal(archiveYield("search_opportunities", {include_archived: true}, {active_matches: 3, archived_matches: 0}), "active_only");
  assert.equal(archiveYield("search_opportunities", {include_archived: true}, {active_matches: 0, archived_matches: 0}), undefined);
  assert.equal(archiveYield("summarize_opportunities", {include_archived: true}, {active_matches: 0, archived_matches: 2}), "archived_only");

  assert.deepEqual(
    usedParamKeys("search_opportunities", {
      keywords: "secret vendor",
      include_archived: true,
      posted_from: "2024-01-01",
      agency: "",
      include_past_deadlines: false,
      naics_codes: [],
      bogus_pii_key: "never",
    }),
    ["include_archived", "keywords", "posted_from"],
  );
  assert.deepEqual(usedParamKeys("unknown_tool", {query: "x"}), []);
});

test("active-only search skips HISTORY_DB in loadStamp and emits telemetry headers + Analytics Engine data point", async () => {
  const cache = memoryCache(), db = countingDb();
  let historyQueries = 0;
  const historyDb = {prepare: () => ({bind: () => ({all: async () => { historyQueries++; return {results: []}; }})})};
  const points: any[] = [];
  const env = {
    DB: db, HISTORY_DB: historyDb, ENTITY_DB: db, ANSWER_CACHE: cache, RELEASE_SHA: "r1",
    REQUEST_LIMITER: {limit: async () => ({success: true})},
    METRICS: {writeDataPoint: (point: any) => { points.push(point); }},
  } as any;
  const req = () => new Request("https://sam.1102tools.com/mcp", {
    method: "POST",
    headers: {"Content-Type": "application/json", "User-Agent": "Claude-User"},
    body: JSON.stringify(call("get_opportunity", {notice_id: "f".repeat(32)})),
  });
  const miss = await worker.fetch(req(), env);
  assert.equal(miss.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(miss.headers.get("X-1102tools-Scope"), "active");
  assert.equal(miss.headers.get("X-1102tools-Params"), "notice_id");
  assert.equal(points.length, 1);
  assert.deepEqual(points[0].indexes, ["get_opportunity"]);
  assert.equal(points[0].blobs[0], "get_opportunity");
  assert.equal(points[0].blobs[1], "claude");
  assert.equal(points[0].blobs[2], "active");
  assert.equal(points[0].blobs[5], "miss");
  assert.equal(points[0].blobs[6], "notice_id");
  assert.equal(points[0].doubles[1], 200);
  assert.equal(points[0].doubles[2], 0);
  const hit = await worker.fetch(req(), env);
  assert.equal(hit.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(hit.headers.get("X-1102tools-Scope"), "active");
  assert.equal(points.length, 2);
  assert.equal(points[1].blobs[5], "hit");
  // Verify loadStamp skips HISTORY_DB for active-only search_opportunities
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  sqlite.prepare("INSERT INTO load_status VALUES ('file_date', ?), ('loaded_at', ?)").run(JSON.stringify("2026-10-12"), JSON.stringify("2026-10-12T04:16:07Z"));
  const realDb = {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => ({results: sqlite.prepare(sql).all(...values as any[]) as any[]})})})};
  historyQueries = 0;
  const trace: any = {};
  await handleMessage(call("search_opportunities", {naics_codes: ["541512"]}), {...env, DB: realDb}, trace);
  assert.equal(historyQueries, 0);
  assert.equal(trace.scope, "active");
  assert.deepEqual(trace.params, ["naics_codes"]);
});

test("explorer card.svg renders live SVG, supports HEAD, and caches by loadStamp", async () => {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  sqlite.prepare("INSERT INTO load_status VALUES ('file_date', ?), ('loaded_at', ?), ('active_notices', '2'), ('latest_versions', '1')").run(
    JSON.stringify("2026-12-10"), JSON.stringify("2026-12-10T08:20:53Z")
  );
  const db = {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => ({results: sqlite.prepare(sql).all(...values as any[]) as any[]})})})};
  const cache = memoryCache();
  const env = {
    DB: db, ENTITY_DB: db, ANSWER_CACHE: cache, RELEASE_SHA: "r-svg",
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  } as any;

  const getRes = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/card.svg"), env);
  assert.equal(getRes.status, 200);
  assert.equal(getRes.headers.get("Content-Type"), "image/svg+xml; charset=utf-8");
  assert.equal(getRes.headers.get("X-1102tools-Cache"), "miss");
  const svg = await getRes.text();
  assert.ok(svg.startsWith("<svg "));
  assert.ok(svg.includes("SAM.gov Explorer"));
  assert.ok(svg.includes("BOOKMARK · NO LOGIN"));

  const headRes = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/card.svg", {method: "HEAD"}), env);
  assert.equal(headRes.status, 200);
  assert.equal(headRes.headers.get("Content-Type"), "image/svg+xml; charset=utf-8");
  assert.equal(headRes.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(await headRes.text(), "");
});

test("deadline-filtered MCP and Explorer queries roll over at 5-minute UTC boundaries so expired deadlines are never served stale from cache", async (t) => {
  t.mock.timers.enable({apis: ["Date"], now: new Date("2026-12-10T22:40:00Z")});
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  sqlite.prepare("INSERT INTO load_status VALUES ('file_date', ?), ('loaded_at', ?), ('active_notices', '2'), ('latest_versions', '2')").run(
    JSON.stringify("2026-12-10"), JSON.stringify("2026-12-10T08:20:53Z")
  );
  // Notice 1 expires at 23:00:00Z; Notice 2 expires tomorrow
  const ins = sqlite.prepare(`INSERT INTO opportunities (notice_id, row_hash, title, solicitation_number, department, sub_tier, office, posted_date, posted_at, notice_type, base_type, archive_date, set_aside_code, set_aside, response_deadline, response_deadline_utc, naics_code, psc_code, description, is_latest)
    VALUES (?, ?, ?, 'SOL', 'DEPT OF DEFENSE', 'ARMY', 'OFC', '2026-12-08', '2026-12-08 10:00:00', 'Solicitation', 'Solicitation', '2027-01-15', 'SBA', 'Total Small Business', ?, ?, '541512', 'D399', 'Desc', 1)`);
  ins.run("1".repeat(32), "h1", "Due at 23:00Z", "2026-12-10T18:00:00-05:00", "2026-12-10T23:00:00Z");
  ins.run("2".repeat(32), "h2", "Due Tomorrow", "2026-12-11T18:00:00-05:00", "2026-12-11T23:00:00Z");

  const db = {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => ({results: sqlite.prepare(sql).all(...values as any[]) as any[]})})})};
  const cache = memoryCache();
  const env = {
    DB: db, ENTITY_DB: db, ANSWER_CACHE: cache, RELEASE_SHA: "r-h1",
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  } as any;

  // At 22:40Z: both notices are open, cached, and hit within the same 5-minute window
  const t1: any = {};
  const r1: any = await handleMessage(call("search_opportunities", {limit: 25}), env, t1);
  assert.equal(t1.cache, "miss");
  assert.equal(r1.result.structuredContent.total_matches, 2);

  const t1Hit: any = {};
  await handleMessage(call("search_opportunities", {limit: 25}), env, t1Hit);
  assert.equal(t1Hit.cache, "hit");

  const ex1 = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/search?open_only=true&sort=deadline&scope=active&limit=10"), env);
  assert.equal(ex1.headers.get("X-1102tools-Cache"), "miss");
  assert.equal((await ex1.json() as any).total_matches, 2);

  // Advance clock by 22 minutes to 23:02:00Z (after the 23:00:00Z deadline!)
  t.mock.timers.tick(22 * 60_000);
  const t2: any = {};
  const r2: any = await handleMessage(call("search_opportunities", {limit: 25}), env, t2);
  assert.equal(t2.cache, "miss", "5-minute bucket expired so stale 22:40Z answer is not served at 23:02Z");
  assert.equal(r2.result.structuredContent.total_matches, 1);
  assert.equal(r2.result.structuredContent.results[0].title, "Due Tomorrow");

  const ex2 = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/search?open_only=true&sort=deadline&scope=active&limit=10"), env);
  assert.equal(ex2.headers.get("X-1102tools-Cache"), "miss");
  const ex2Body: any = await ex2.json();
  assert.equal(ex2Body.total_matches, 1);
  assert.equal(ex2Body.opportunities[0].title, "Due Tomorrow");
});
