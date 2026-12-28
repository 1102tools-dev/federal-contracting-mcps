// Regression tests for the December 2026 Explorer audit (D2, D3, D4, D5, D7, D8, D9).
import assert from "node:assert/strict";
import {existsSync, readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import worker from "../src/index.ts";
import {archiveRollupSpec, handleExplorerApi} from "../src/explorer-api.ts";
import {HistoryOriginError} from "../src/remote-sqlite.ts";
import {ftsQuery} from "../src/tools.ts";

const schema = readFileSync(new URL("../schema.sql", import.meta.url), "utf8");
const historySchema = readFileSync(new URL("../history-schema.sql", import.meta.url), "utf8");
const id = (n: number) => n.toString(16).padStart(32, "0");
const day = (offsetDays: number) => new Date(Date.now() + offsetDays * 86400_000).toISOString().slice(0, 10);

function d1(sqlite: DatabaseSync, seen: string[] = []) {
  return {
    prepare: (sql: string) => ({
      bind: (...values: unknown[]) => ({
        all: async () => {
          seen.push(sql);
          // D1 refuses LIKE patterns longer than 50 bytes.
          if (/\bLIKE\b/i.test(sql) && values.some(v => typeof v === "string" && v.includes("%") && new TextEncoder().encode(v).length > 50)) {
            throw new Error("D1_ERROR: LIKE or GLOB pattern too complex");
          }
          return {results: sqlite.prepare(sql).all(...(values as any[])) as any[]};
        },
      }),
    }),
    async batch(statements: {all(): Promise<{results: any[]}>}[]) {
      const out = [];
      for (const s of statements) out.push(await s.all());
      return out;
    },
  };
}

function notice(n: number, fields: Record<string, unknown> = {}) {
  return {
    notice_id: id(n), title: `Notice ${n}`, solicitation_number: `SOL-${n}`, department: "DEPT OF DEFENSE",
    sub_tier: "DEPT OF THE ARMY", office: "W6QK ACC-APG", posted_at: `${day(-10)} 10:00:00`, posted_date: day(-10),
    notice_type: "Solicitation", archive_date: day(60), set_aside_code: null, set_aside: null,
    response_deadline: `${day(20)}T14:00:00-04:00`, response_deadline_utc: `${day(20)}T18:00:00Z`,
    naics_code: "541512", psc_code: "D302", pop_state: null, office_state: "MD", description: "Routine services.", row_hash: `h${n}`,
    ...fields,
  };
}

function liveDb(rows: Record<string, unknown>[], seen?: string[]) {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(schema);
  for (const row of rows) {
    const cols = Object.keys(row);
    sqlite.prepare(`INSERT INTO opportunities (${cols.join(", ")}) VALUES (${cols.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
  }
  const status = {file_date: day(0), loaded_at: `${day(0)}T06:20:00Z`, notices: rows.length, source_url: "https://sam.gov/x", by_notice_type: {}};
  for (const [k, v] of Object.entries(status)) sqlite.prepare("INSERT INTO load_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
  return d1(sqlite, seen);
}

function historyDb(rows: Record<string, unknown>[]) {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(historySchema);
  for (const row of rows) {
    const r = {archived_on: day(-400), source_file: "x.csv", ...row};
    const cols = Object.keys(r);
    sqlite.prepare(`INSERT INTO archived_opportunities (${cols.join(", ")}) VALUES (${cols.map(() => "?").join(", ")})`).run(...(Object.values(r) as any[]));
  }
  const st = {file_date: day(0), loaded_at: `${day(0)}T06:21:00Z`, archived_notices: rows.length, latest_versions: rows.length,
    earliest_posted_date: "2021-01-01", latest_posted_date: day(-1), changes_tracked_since: day(-3), logged_changes_count: 0};
  for (const [k, v] of Object.entries(st)) sqlite.prepare("INSERT INTO history_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
  return d1(sqlite);
}

const envFor = (DB: any, HISTORY_DB?: any, extra: Record<string, unknown> = {}) =>
  ({DB, ENTITY_DB: DB, HISTORY_DB, REQUEST_LIMITER: {limit: async () => ({success: true})}, ...extra}) as any;
const get = async (env: any, path: string) => worker.fetch(new Request(`https://sam.1102tools.com/api/explorer/${path}`), env);

test("D3: agency text over 50 bytes searches instead of failing with a 503", async () => {
  const name = "COMMITTEE FOR PURCHASE FROM PEOPLE WHO ARE BLIND OR SEVERELY DISABLED";
  const seen: string[] = [];
  const env = envFor(liveDb([notice(1, {department: name, sub_tier: name}), notice(2)], seen));
  const res = await get(env, `search?scope=active&agency=${encodeURIComponent(name)}`);
  assert.equal(res.status, 200);
  const body: any = await res.json();
  assert.deepEqual(body.opportunities.map((o: any) => o.notice_id), [id(1)]);
  // Case-insensitive, like the LIKE it replaces.
  const lower: any = await (await get(env, "search?scope=active&agency=blind%20or%20severely")).json();
  assert.equal(lower.total_matches, 1);
  // Short text keeps the faster LIKE; long text switches to instr().
  // (Text with spaces reads SAM.gov's doubled spaces as one, so the column may be wrapped in a CASE.)
  assert.ok(seen.some(sql => /(?:o\.department|o\.department END\)) LIKE/.test(sql)));
  assert.ok(seen.some(sql => /instr\(lower\((?:o\.department\)|\(CASE WHEN instr\(o\.department)/.test(sql)));
});

test("D5: open-only drops no-deadline notices posted over a year ago", async () => {
  const env = envFor(liveDb([
    notice(1),
    notice(2, {response_deadline: null, response_deadline_utc: null, posted_date: day(-30), posted_at: `${day(-30)} 09:00:00`}),
    notice(3, {response_deadline: null, response_deadline_utc: null, posted_date: "2015-10-17", posted_at: "2015-10-17 09:00:00"}),
    notice(4, {response_deadline: `${day(-2)}T14:00:00-04:00`, response_deadline_utc: `${day(-2)}T18:00:00Z`}),
  ]));
  const body: any = await (await get(env, "search?scope=active&open_only=true&notice_types=Solicitation")).json();
  assert.deepEqual(body.opportunities.map((o: any) => o.notice_id).sort(), [id(1), id(2)]);
});

test("D7 + D8: operator words are searched as words and digit tokens match longer forms", async () => {
  assert.equal(ftsQuery("research AND development"), '"research" "development"', "MCP tool keeps dropping operators");
  assert.equal(ftsQuery("research AND development", {keepOperatorWords: true}), '"research" "AND" "development"');
  // Designators list their variant letters instead of a prefix (wave 4b): "F 35"* also matched longer numbers.
  const f35Match = ftsQuery("F-35", {prefixDigitTokens: true})!;
  assert.ok(f35Match.includes('"F35"') && f35Match.includes('"F 35a"') && f35Match.includes('"F35a"'), "and the unhyphenated spelling (round 14)");
  assert.ok(!f35Match.includes("*"), f35Match);
  assert.equal(ftsQuery('"F-35" radar', {prefixDigitTokens: true}), '"F 35" "radar"', "quoted phrases stay exact");
  assert.equal(ftsQuery("OR 1=1", {keepOperatorWords: true, prefixDigitTokens: true}), '"OR" "1 1"', "no one-character prefix");
  assert.equal(ftsQuery("2024", {prefixDigitTokens: true}), '"2024"', "single tokens stay exact");

  const env = envFor(liveDb([
    notice(1, {title: "F-35A sustainment parts"}),
    notice(2, {title: "F-35 engine support"}),
    notice(3, {title: "Research and development services"}),
    notice(4, {title: "Research for development", description: "Unrelated wording."}),
  ]));
  const f35: any = await (await get(env, "search?scope=active&keywords=F-35")).json();
  assert.deepEqual(f35.opportunities.map((o: any) => o.notice_id).sort(), [id(1), id(2)]);
  const upper: any = await (await get(env, "search?scope=active&keywords=research%20AND%20development")).json();
  const lower: any = await (await get(env, "search?scope=active&keywords=research%20and%20development")).json();
  assert.equal(upper.total_matches, lower.total_matches);
  assert.deepEqual(upper.opportunities.map((o: any) => o.notice_id), [id(3)]);
});

test("D2: a NAICS code outside one database's top 15 still carries that database's count", async () => {
  // Live: 15 codes with 3 notices each outrank 334516 (2 notices). Archive: 334516 has 40.
  const live = [];
  let n = 1;
  for (let c = 0; c < 15; c++) for (let k = 0; k < 3; k++) live.push(notice(n++, {naics_code: String(541000 + c)}));
  live.push(notice(n++, {naics_code: "334516"}), notice(n++, {naics_code: "334516"}));
  const arch = Array.from({length: 40}, (_, i) => notice(5000 + i, {naics_code: "334516", posted_date: day(-500), posted_at: `${day(-500)} 09:00:00`}));
  const env = envFor(liveDb(live), historyDb(arch));
  const body: any = await (await get(env, "overview?scope=both")).json();
  const row = body.facets.naics.find((r: any) => r.value === "334516");
  assert.deepEqual([row.active, row.archived, row.total], [2, 40, 42]);
  assert.equal(body.facets.naics[0].value, "334516");
});

test("D4 + D9: cached CSV keeps its byte-order mark; pages never run past the 5,000 window", async () => {
  const store = new Map<string, Response>();
  const cache = {
    async match(k: Request) { const r = store.get(k.url); return r ? r.clone() : undefined; },
    async put(k: Request, r: Response) { store.set(k.url, r.clone()); },
  };
  const env = envFor(liveDb([notice(1, {title: "Café – dash"})]), undefined, {ANSWER_CACHE: cache});
  const first = new Uint8Array(await (await get(env, "export.csv?scope=active")).arrayBuffer());
  const second = await get(env, "export.csv?scope=active");
  assert.equal(second.headers.get("X-1102tools-Cache"), "hit");
  const secondBytes = new Uint8Array(await second.arrayBuffer());
  assert.deepEqual([...secondBytes.slice(0, 3)], [0xef, 0xbb, 0xbf]);
  assert.equal(secondBytes.length, first.length);

  const res = await get(env, "search?scope=active&offset=4999&limit=50");
  assert.equal(res.status, 200);
  const body: any = await res.json();
  assert.ok(body.offset + body.returned <= 5000);
});

test("SAM-4/EXP-6: duplicate notice_types and set_aside_codes do not double-count archived rollups", async () => {
  const archSqlite = new DatabaseSync(":memory:");
  archSqlite.exec(historySchema);
  const row = {archived_on: day(-400), source_file: "x.csv", ...notice(5001, {posted_date: day(-500), posted_at: `${day(-500)} 09:00:00`, set_aside_code: "SBA"})};
  const cols = Object.keys(row);
  archSqlite.prepare(`INSERT INTO archived_opportunities (${cols.join(", ")}) VALUES (${cols.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
  const ntRollup = {Solicitation: {total: 1, timeline: [{value: day(-500).slice(0, 7), count: 1}], agency: [{value: "DEPT OF DEFENSE", count: 1}], notice_type: [{value: "Solicitation", count: 1}], set_aside: [{value: "SBA", count: 1}], naics: [{value: "541512", count: 1}]}};
  const saRollup = {SBA: {total: 1, timeline: [{value: day(-500).slice(0, 7), count: 1}], agency: [{value: "DEPT OF DEFENSE", count: 1}], notice_type: [{value: "Solicitation", count: 1}], set_aside: [{value: "SBA", count: 1}], naics: [{value: "541512", count: 1}]}};
  const st = {
    file_date: day(0), loaded_at: `${day(0)}T06:21:00Z`, archived_notices: 1, latest_versions: 1,
    earliest_posted_date: "2021-01-01", latest_posted_date: day(-1), changes_tracked_since: day(-3), logged_changes_count: 0,
    explorer_nt_rollups: ntRollup, explorer_sa_rollups: saRollup,
  };
  for (const [k, v] of Object.entries(st)) archSqlite.prepare("INSERT INTO history_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));

  const env = envFor(liveDb([notice(1, {set_aside_code: "SBA"})]), d1(archSqlite));
  const ntRes: any = await (await get(env, "overview?scope=both&notice_types=Solicitation,Solicitation,solicitation")).json();
  assert.equal(ntRes.totals.archived, 1);
  assert.equal(ntRes.totals.active, 1);
  const saRes: any = await (await get(env, "overview?scope=both&set_aside_codes=SBA,SBA,sba")).json();
  assert.equal(saRes.totals.archived, 1);
});

test("SAM-5/EXP-7: malformed percent-encoding in attachments endpoint returns HTTP 400 JSON with CORS headers", async () => {
  const env = envFor(liveDb([notice(1)]));
  const req = new Request("https://sam.1102tools.com/api/explorer/attachments/%E0%A4%A", {
    headers: {Origin: "https://1102tools.com"},
  });
  const res = await worker.fetch(req, env);
  assert.equal(res.status, 400);
  assert.equal(res.headers.get("Access-Control-Allow-Origin"), "https://1102tools.com");
  const body: any = await res.json();
  assert.match(body.error, /Malformed percent-encoding/);
});

test("EXP-8: handleChanges filters across all comma-separated naics_codes", async () => {
  const archSqlite = new DatabaseSync(":memory:");
  archSqlite.exec(historySchema);
  archSqlite.prepare(
    "INSERT INTO opportunity_changes (notice_id, solicitation_number, detected_date, detected_at, department, naics_code, changed_fields, old_values, new_values) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  ).run(id(101), "SOL-A", day(-1), `${day(-1)}T10:00:00Z`, "DEPT OF DEFENSE", "541512", '["title"]', '{}', '{}');
  archSqlite.prepare(
    "INSERT INTO opportunity_changes (notice_id, solicitation_number, detected_date, detected_at, department, naics_code, changed_fields, old_values, new_values) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  ).run(id(102), "SOL-B", day(-1), `${day(-1)}T11:00:00Z`, "DEPT OF DEFENSE", "541611", '["title"]', '{}', '{}');
  archSqlite.prepare(
    "INSERT INTO opportunity_changes (notice_id, solicitation_number, detected_date, detected_at, department, naics_code, changed_fields, old_values, new_values) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
  ).run(id(103), "SOL-C", day(-1), `${day(-1)}T12:00:00Z`, "DEPT OF DEFENSE", "236220", '["title"]', '{}', '{}');
  const env = envFor(liveDb([notice(1)]), d1(archSqlite));
  const res = await get(env, "changes?naics_codes=5415,5416");
  assert.equal(res.status, 200);
  const body: any = await res.json();
  assert.equal(body.total, 2);
  assert.deepEqual(body.changes.map((c: any) => c.solicitation_number).sort(), ["SOL-A", "SOL-B"]);
});

test("EXP-9: unauthenticated X-1102tools-Monitor header cannot suppress Explorer METRICS", async () => {
  const points: unknown[] = [];
  const metrics = {writeDataPoint: (pt: unknown) => points.push(pt)};
  const env = envFor(liveDb([notice(1)]), undefined, {METRICS: metrics, MONITOR_SECRET: "top-secret-monitor"});

  // Spoofed header without secret MUST still record metrics.
  const spoofed = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/search?scope=active", {
    headers: {"X-1102tools-Monitor": "1"},
  }), env);
  assert.equal(spoofed.status, 200);
  assert.equal(points.length, 1);

  // Wrong secret MUST still record metrics.
  const wrong = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/search?scope=active", {
    headers: {"X-1102tools-Monitor": "1", "X-1102tools-Monitor-Secret": "wrong"},
  }), env);
  assert.equal(wrong.status, 200);
  assert.equal(points.length, 2);

  // Valid secret suppresses metrics.
  const authed = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/search?scope=active", {
    headers: {"X-1102tools-Monitor": "1", "X-1102tools-Monitor-Secret": "top-secret-monitor"},
  }), env);
  assert.equal(authed.status, 200);
  assert.equal(points.length, 2);
});

test("EXP-4: sam-explorer.js preserves comma-separated multi-NAICS links instead of mangling them", (t) => {
  const explorerPath = new URL("../../../../1102tools-deploy/explorer/sam-explorer.js", import.meta.url);
  if (!existsSync(explorerPath)) {
    t.skip("sibling 1102tools-deploy checkout not present");
    return;
  }
  const src = readFileSync(explorerPath, "utf8");
  const fnMatch = src.match(/function parseNaicsList\(raw\)\s*\{[\s\S]*?\n  \}/);
  assert.ok(fnMatch, "parseNaicsList helper exists in sam-explorer.js");
  const parseNaicsList = new Function(`${fnMatch[0]}; return parseNaicsList;`)() as (raw: string) => string;
  assert.equal(parseNaicsList("5415,5416"), "5415,5416");
  assert.equal(parseNaicsList("541512, 541611, 541512, 1, abc"), "541512,541611");
  assert.equal(parseNaicsList("54151299"), "541512");
  assert.equal(parseNaicsList("5"), "");
});

test("Silent Edits P0 + P1 #4 + P2: /changes uses covering index deferred-rowid join, matches sub_tier/office, filters date_from/date_to, returns has_more/max_window", async () => {
  const archSqlite = new DatabaseSync(":memory:");
  archSqlite.exec(historySchema);
  const st = {
    file_date: day(0), loaded_at: `${day(0)}T06:21:00Z`, archived_notices: 0, latest_versions: 0,
    earliest_posted_date: "2021-01-01", latest_posted_date: day(-1), changes_tracked_since: "2021-01-01", logged_changes_count: 3,
  };
  for (const [k, v] of Object.entries(st)) {
    archSqlite.prepare("INSERT INTO history_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
  }
  const ins = archSqlite.prepare(
    `INSERT INTO opportunity_changes
       (notice_id, solicitation_number, detected_date, detected_at, department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
  );
  ins.run(id(201), "W912-ARMY-1", "2026-12-10", "2026-12-10T10:00:00Z", "DEPT OF DEFENSE", "DEPT OF THE ARMY", "W6QK ACC-APG", "541512", '["description"]', '{}', '{}', "-old contract\n+new contract");
  ins.run(id(202), "GSA-MAS-2", "2026-12-12", "2026-12-12T10:00:00Z", "GENERAL SERVICES ADMINISTRATION", "FEDERAL ACQUISITION SERVICE", "GSA/FAS/QSD", "541519", '["description"]', '{}', '{}', "-old contract\n+updated contract");
  ins.run(id(203), "VA-MED-3", "2026-12-15", "2026-12-15T10:00:00Z", "VETERANS AFFAIRS, DEPARTMENT OF", "VETERANS AFFAIRS, DEPARTMENT OF", "245-NETWORK VISN-4", "621111", '["title"]', '{}', '{}', null);

  const seen: string[] = [];
  const env = envFor(liveDb([notice(201), notice(202), notice(203)]), d1(archSqlite, seen));

  // P0: FTS5 keyword query must use deferred-rowid join against chg_fts_cover.
  const kwRes = await get(env, "changes?keywords=contract&limit=1");
  assert.equal(kwRes.status, 200);
  const kwBody: any = await kwRes.json();
  assert.equal(kwBody.total, 2);
  assert.equal(kwBody.returned, 1);
  assert.equal(kwBody.max_window, 5000);
  assert.equal(kwBody.has_more, true);
  assert.equal(kwBody.changes[0].solicitation_number, "GSA-MAS-2");
  assert.ok(seen.some(sql => /INDEXED BY chg_fts_cover/i.test(sql)), "FTS query must use chg_fts_cover covering index");
  assert.ok(seen.some(sql => /WITH fts_hits AS MATERIALIZED/i.test(sql) && /COUNT\(_id\)/i.test(sql)), "FTS /changes uses single-pass fts_hits CTE with COUNT(_id)");
  assert.ok(!seen.some(sql => /WITH fts_hits/i.test(sql) && /COUNT\(\*\)/i.test(sql)), "FTS /changes CTE must never use COUNT(*) (C-authorizer safe)");

  // P1 #4: agency matches sub_tier ("Army") and office ("GSA").
  const armyBody: any = await (await get(env, "changes?agency=Army")).json();
  assert.equal(armyBody.total, 1);
  assert.equal(armyBody.changes[0].solicitation_number, "W912-ARMY-1");
  assert.equal(armyBody.changes[0].sub_tier, "DEPT OF THE ARMY");

  const gsaBody: any = await (await get(env, "changes?agency=GSA")).json();
  assert.equal(gsaBody.total, 1);
  assert.equal(gsaBody.changes[0].solicitation_number, "GSA-MAS-2");
  assert.equal(gsaBody.changes[0].office, "GSA/FAS/QSD");

  // P2: date_from / date_to filtering and validation.
  const dateBody: any = await (await get(env, "changes?date_from=2026-12-11&date_to=2026-12-14")).json();
  assert.equal(dateBody.total, 1);
  assert.equal(dateBody.has_more, false);
  assert.equal(dateBody.changes[0].solicitation_number, "GSA-MAS-2");

  const badRange = await get(env, "changes?date_from=2026-12-15&date_to=2026-12-10");
  assert.equal(badRange.status, 400);
  const badDate = await get(env, "changes?date_from=not-a-date");
  assert.equal(badDate.status, 400);
});

test("Silent Edits P1 #3 + P2: /notice returns full solicitation version-chain revision_history, isolates placeholders/awards, and tolerates malformed JSON", async () => {
  const archSqlite = new DatabaseSync(":memory:");
  archSqlite.exec(historySchema);
  const st = {
    file_date: day(0), loaded_at: `${day(0)}T06:21:00Z`, archived_notices: 1, latest_versions: 1,
    earliest_posted_date: "2021-01-01", latest_posted_date: day(-1), changes_tracked_since: "2021-01-01", logged_changes_count: 5,
  };
  for (const [k, v] of Object.entries(st)) {
    archSqlite.prepare("INSERT INTO history_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
  }
  const ins = archSqlite.prepare(
    `INSERT INTO opportunity_changes
       (notice_id, solicitation_number, detected_date, detected_at, department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
  );
  // Multi-version solicitation SOL-CHAIN: earlier edit on id(301), latest notice is id(302) (no edit on id(302) itself).
  ins.run(id(301), "SOL-CHAIN", "2026-12-01", "2026-12-01T10:00:00Z", "DEPT OF DEFENSE", "DEPT OF THE ARMY", "W6QK ACC-APG", "541512", '["response_deadline"]', '{"response_deadline":"2026-12-10"}', '{"response_deadline":"2026-12-20"}', null);
  // Same sol# in a different sub_tier must NOT bleed into ARMY's notice.
  ins.run(id(303), "SOL-CHAIN", "2026-12-02", "2026-12-02T10:00:00Z", "DEPT OF DEFENSE", "DEPT OF THE NAVY", "NAVSUP", "541512", '["title"]', '{}', '{}', null);
  // Placeholder solicitation "NONE" must stay scoped to notice_id only.
  ins.run(id(304), "NONE", "2026-12-03", "2026-12-03T10:00:00Z", "DEPT OF DEFENSE", "DEPT OF THE ARMY", "W6QK", "541512", '["title"]', '{}', '{}', null);
  // Award Notice under shared MAS must stay scoped to notice_id only.
  ins.run(id(306), "47QSMD20R0001", "2026-12-04", "2026-12-04T10:00:00Z", "GENERAL SERVICES ADMINISTRATION", "FEDERAL ACQUISITION SERVICE", "GSA/FAS", "541512", '["award_amount"]', '{}', '{}', null);
  // A description edit is answered as its changed words, not both full texts.
  ins.run(id(302), "SOL-WORDS", "2026-12-06", "2026-12-06T10:00:00Z", "DEPT OF DEFENSE", "DEPT OF THE ARMY", "W6QK", "541512", '["description"]', '{"description_length":15}', '{"description_length":15}', "--- previous\n+++ 2026-12-06\n@@ -1 +1 @@\n-due 22 December\n+due 28 December");
  // Malformed JSON row on id(308) must not throw 503.
  ins.run(id(308), "SOL-BADJSON", "2026-12-05", "2026-12-05T10:00:00Z", "DEPT OF DEFENSE", "DEPT OF THE ARMY", "W6QK", "541512", '{broken', '{broken', '{broken', null);

  const env = envFor(
    liveDb([
      notice(302, {solicitation_number: "SOL-CHAIN", sub_tier: "DEPT OF THE ARMY"}),
      notice(305, {solicitation_number: "NONE", sub_tier: "DEPT OF THE ARMY"}),
      notice(307, {solicitation_number: "47QSMD20R0001", notice_type: "Award Notice", department: "GENERAL SERVICES ADMINISTRATION", sub_tier: "FEDERAL ACQUISITION SERVICE"}),
      notice(308, {solicitation_number: "SOL-BADJSON", sub_tier: "DEPT OF THE ARMY"}),
    ]),
    d1(archSqlite),
  );

  // Latest notice id(302) sees earlier id(301) edit, NOT Navy's id(303).
  const byId: any = await (await get(env, `notice?notice_id=${id(302)}`)).json();
  assert.equal(byId.found, true);
  assert.equal(byId.revision_history?.length, 2);
  assert.equal(byId.revision_history[0].description_diff, "due [-22-] {+28+} December");
  assert.equal(byId.revision_history[1].notice_id, id(301));

  // Lookup by solicitation_number matches too.
  const bySol: any = await (await get(env, "notice?solicitation_number=SOL-CHAIN")).json();
  assert.equal(bySol.revision_history?.length, 2);
  assert.equal(bySol.revision_history[1].notice_id, id(301));

  // Placeholder "NONE" notice id(305) does NOT pick up id(304).
  const noneRes: any = await (await get(env, `notice?notice_id=${id(305)}`)).json();
  assert.equal(noneRes.revision_history, undefined);

  // Award Notice id(307) under MAS does NOT pick up another award id(306).
  const awdRes: any = await (await get(env, `notice?notice_id=${id(307)}`)).json();
  assert.equal(awdRes.revision_history, undefined);

  // Malformed JSON row returns 200 with safe fallbacks instead of 503.
  const badJsonRes = await get(env, `notice?notice_id=${id(308)}`);
  assert.equal(badJsonRes.status, 200);
  const badJsonBody: any = await badJsonRes.json();
  assert.deepEqual(badJsonBody.revision_history[0].changed_fields, []);
  assert.deepEqual(badJsonBody.revision_history[0].old_values, {});
});

test("Round 3 P2: federal agency acronyms expand cleanly without false substring collisions and keep /overview === /search parity", async () => {
  const archSqlite = new DatabaseSync(":memory:");
  archSqlite.exec(historySchema);
  const st = {
    file_date: day(0), loaded_at: `${day(0)}T06:21:00Z`, archived_notices: 0, latest_versions: 0,
    earliest_posted_date: "2021-01-01", latest_posted_date: day(-1), changes_tracked_since: "2021-01-01", logged_changes_count: 7,
  };
  for (const [k, v] of Object.entries(st)) {
    archSqlite.prepare("INSERT INTO history_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
  }
  const ins = archSqlite.prepare(
    `INSERT INTO opportunity_changes
       (notice_id, solicitation_number, detected_date, detected_at, department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
  );
  // Real targets
  ins.run(id(401), "DHS-1", "2026-12-10", "2026-12-10T10:00:00Z", "HOMELAND SECURITY, DEPARTMENT OF", "US CUSTOMS AND BORDER PROTECTION", "OFFICE OF ACQUISITION", "541512", '["title"]', '{}', '{}', null);
  ins.run(id(402), "EPA-1", "2026-12-10", "2026-12-10T10:00:00Z", "ENVIRONMENTAL PROTECTION AGENCY", "ENVIRONMENTAL PROTECTION AGENCY", "HEADQUARTERS ACQUISITION DIVISION", "541620", '["title"]', '{}', '{}', null);
  ins.run(id(403), "ICE-1", "2026-12-10", "2026-12-10T10:00:00Z", "HOMELAND SECURITY, DEPARTMENT OF", "US IMMIGRATION AND CUSTOMS ENFORCEMENT", "OFFICE OF ACQUISITION MANAGEMENT", "541512", '["title"]', '{}', '{}', null);
  ins.run(id(404), "USACE-1", "2026-12-10", "2026-12-10T10:00:00Z", "DEPT OF DEFENSE", "DEPT OF THE ARMY", "W072 ENDIST LOUISVILLE", "237990", '["title"]', '{}', '{}', null);
  ins.run(id(405), "NOAA-1", "2026-12-10", "2026-12-10T10:00:00Z", "COMMERCE, DEPARTMENT OF", "NATIONAL OCEANIC AND ATMOSPHERIC ADMINISTRATION", "AGO EASTERN ACQUISITION", "541715", '["title"]', '{}', '{}', null);
  // Decoys that previously caused false substring collisions for EPA, IRS, ICE, ED, SBA, DOC
  ins.run(id(406), "VA-DECOY", "2026-12-10", "2026-12-10T10:00:00Z", "VETERANS AFFAIRS, DEPARTMENT OF", "VETERANS AFFAIRS, DEPARTMENT OF", "SAC FREDERICK (36C10X)", "621111", '["title"]', '{}', '{}', null);
  ins.run(id(407), "WHS-DECOY", "2026-12-10", "2026-12-10T10:00:00Z", "DEPT OF DEFENSE", "WASHINGTON HEADQUARTERS SERVICES (WHS)", "EM-CARLSBAD MODOC NATIONAL FOREST", "541512", '["title"]', '{}', '{}', null);

  const liveRows = [
    notice(401, {department: "HOMELAND SECURITY, DEPARTMENT OF", sub_tier: "US CUSTOMS AND BORDER PROTECTION", office: "OFFICE OF ACQUISITION"}),
    notice(402, {department: "ENVIRONMENTAL PROTECTION AGENCY", sub_tier: "ENVIRONMENTAL PROTECTION AGENCY", office: "HEADQUARTERS ACQUISITION DIVISION"}),
    notice(403, {department: "HOMELAND SECURITY, DEPARTMENT OF", sub_tier: "US IMMIGRATION AND CUSTOMS ENFORCEMENT", office: "OFFICE OF ACQUISITION MANAGEMENT"}),
    notice(404, {department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE ARMY", office: "W072 ENDIST LOUISVILLE"}),
    notice(405, {department: "COMMERCE, DEPARTMENT OF", sub_tier: "NATIONAL OCEANIC AND ATMOSPHERIC ADMINISTRATION", office: "AGO EASTERN ACQUISITION"}),
    notice(406, {department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "SAC FREDERICK (36C10X)"}),
    notice(407, {department: "DEPT OF DEFENSE", sub_tier: "WASHINGTON HEADQUARTERS SERVICES (WHS)", office: "EM-CARLSBAD MODOC NATIONAL FOREST"}),
  ];
  const env = envFor(liveDb(liveRows), d1(archSqlite));

  // Verify exact acronym hits and zero false substring matches on /changes
  const checkChanges = async (agency: string, expectedSols: string[]) => {
    const res = await get(env, `changes?agency=${encodeURIComponent(agency)}`);
    assert.equal(res.status, 200, `changes?agency=${agency} should return 200`);
    const body: any = await res.json();
    assert.deepEqual(body.changes.map((c: any) => c.solicitation_number).sort(), expectedSols.sort(), `changes?agency=${agency}`);
  };
  await checkChanges("DHS", ["DHS-1", "ICE-1"]);
  await checkChanges("EPA", ["EPA-1"]);       // must NOT match VETERANS AFFAIRS, D[EPA]RTMENT OF
  await checkChanges("ICE", ["ICE-1"]);       // must NOT match WASHINGTON HEADQUARTERS SERV[ICE]S
  await checkChanges("IRS", []);              // must NOT match VETERANS AFFA[IRS]
  await checkChanges("ED", []);               // must NOT match SAC FR[ED]ERICK
  await checkChanges("SBA", []);              // must NOT match EM-CARL[SBA]D
  await checkChanges("DOC", ["NOAA-1"]);      // must NOT match MO[DOC] NATIONAL FOREST
  await checkChanges("USACE", ["USACE-1"]);   // matches ENDIST
  await checkChanges("NOAA", ["NOAA-1"]);     // >50 bytes falls back to instr() without D1 LIKE error

  // Verify /overview === /search parity for both single-term and multi-term acronyms
  for (const ag of ["DHS", "EPA", "ICE", "USACE", "NOAA"]) {
    const ov: any = await (await get(env, `overview?scope=active&agency=${encodeURIComponent(ag)}`)).json();
    const sr: any = await (await get(env, `search?scope=active&agency=${encodeURIComponent(ag)}`)).json();
    assert.equal(ov.totals.total, sr.total_matches, `/overview === /search parity for agency=${ag}`);
  }
});

test("Full Polish Pass: /notice omits contradictory attachment note when R2 configured, /export.md formats currency, export filenames include notice_type/psc, and /attachments rejects page_start > page_end", async () => {
  const fakeR2 = {get: async () => null};
  const env = envFor(
    liveDb([
      notice(501, {notice_type: "Award Notice", psc_code: "AJ11", award_number: "W912-AWD", award_date: "2026-12-15", award_amount: 1886772, awardee: "ACME CORP"}),
      notice(502, {notice_type: "Award Notice", psc_code: "AJ11", award_number: "W912-AWD2", award_date: "2026-12-15", award_amount: 198004.95, awardee: "BETA LLC"}),
    ]),
    undefined,
    {ATTACHMENTS_R2: fakeR2},
  );

  // #1.2: /notice strips contradictory "Attachments and amendment documents are not included..." note when ATTACHMENTS_R2 is configured
  const noticeBody: any = await (await get(env, `notice?notice_id=${id(501)}`)).json();
  assert.equal(noticeBody.found, true);
  assert.ok(!noticeBody.notes.some((n: string) => /Attachments and amendment documents are not included/i.test(n)));

  // #1.4 & #2.2: /export.md formats award amounts as USD currency and filename includes notice_type & psc_code
  const mdRes = await get(env, "export.md?scope=active&notice_types=Award+Notice&psc_codes=AJ11");
  assert.equal(mdRes.status, 200);
  const mdDisp = mdRes.headers.get("Content-Disposition") ?? "";
  assert.match(mdDisp, /award-notice/);
  assert.match(mdDisp, /aj11/);
  const mdText = await mdRes.text();
  assert.match(mdText, /Amount: \$1,886,772\b/);
  assert.match(mdText, /Amount: \$198,004\.95\b/);

  // /export.csv keeps raw numeric amounts for Excel/Sheets and includes notice_type slug
  const csvRes = await get(env, "export.csv?scope=active&notice_types=Award+Notice&psc_codes=AJ11");
  assert.equal(csvRes.status, 200);
  assert.match(csvRes.headers.get("Content-Disposition") ?? "", /award-notice/);
  const csvText = await csvRes.text();
  assert.match(csvText, /,1886772,/);
  assert.match(csvText, /,198004\.95,/);

  // #2.3: /attachments/<id> rejects page_start > page_end with HTTP 400
  const badPages = await get(env, `attachments/${id(501)}?file=0&page_start=5&page_end=2`);
  assert.equal(badPages.status, 400);
  const badPagesBody: any = await badPages.json();
  assert.match(badPagesBody.error, /page_start/i);
});

test("9-MCP Polish: /health 405 sets Allow: GET, search_entities/search_exclusions accept lowercase enums and list Allowed args", async () => {
  const env = envFor(liveDb([notice(601)]));
  const health405 = await worker.fetch(new Request("https://sam.1102tools.com/health", {method: "POST"}), env);
  assert.equal(health405.status, 405);
  assert.equal(health405.headers.get("Allow"), "GET");

  const mcp = async (name: string, args: Record<string, unknown>) => {
    const res = await worker.fetch(new Request("https://sam.1102tools.com/mcp", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}}),
    }), env);
    return (await res.json() as any).result;
  };

  // Unknown arg on search_exclusions now lists Allowed parameters
  const badArg = await mcp("search_exclusions", {bad_arg: "x"});
  assert.equal(badArg.isError, true);
  assert.match(badArg.structuredContent.error, /Allowed:.*uei/);

  // Lowercase enum params pass validation (no enum ToolError; only fails on missing extract_status table in minimal test DB)
  const entRes = await mcp("search_entities", {registration_status: "a", purpose_of_registration: "z2"});
  assert.doesNotMatch(entRes.structuredContent.error ?? "", /registration_status must be|purpose_of_registration must be/);
  const excRes = await mcp("search_exclusions", {classification: "firm", exclusion_program: "procurement"});
  assert.doesNotMatch(excRes.structuredContent.error ?? "", /classification must be|exclusion_program must be/);
});

test("Wave 6: Explorer /changes?agency=VA uses chg_dept_detected and inline archived title join (1 historyDb batch, 0 extra round-trips)", async () => {
  const act = liveDb([notice(701, {department: "VETERANS AFFAIRS, DEPARTMENT OF"})]);
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(historySchema);
  const archRow = {
    archived_on: day(-400),
    source_file: "x.csv",
    ...notice(702, {
      title: "Archived VA Hospital Boiler Maintenance",
      department: "VETERANS AFFAIRS, DEPARTMENT OF",
      posted_date: "2024-03-15",
      posted_at: "2024-03-15 09:00:00",
    }),
  };
  const cols = Object.keys(archRow);
  sqlite.prepare(`INSERT INTO archived_opportunities (${cols.join(", ")}) VALUES (${cols.map(() => "?").join(", ")})`).run(...(Object.values(archRow) as any[]));
  const st = {
    file_date: day(0), loaded_at: `${day(0)}T06:21:00Z`, archived_notices: 1, latest_versions: 1,
    earliest_posted_date: "2021-01-01", latest_posted_date: day(-1), changes_tracked_since: "2021-01-01", logged_changes_count: 1,
  };
  for (const [k, v] of Object.entries(st)) sqlite.prepare("INSERT INTO history_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
  sqlite.prepare(
    "INSERT INTO opportunity_changes (notice_id, solicitation_number, detected_date, detected_at, department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
  ).run(
    id(702), "VA-BOILER-702", "2024-03-20", "2024-03-20T12:00:00Z",
    "VETERANS AFFAIRS, DEPARTMENT OF", "VETERANS AFFAIRS, DEPARTMENT OF", "NCO 10", "238220",
    '["response_deadline"]', '{"response_deadline":"2024-04-01"}', '{"response_deadline":"2024-04-15"}', null,
  );
  const hist = d1(sqlite);

  const standaloneSql: string[] = [];
  let histBatchCalls = 0;
  const plans: string[] = [];
  const spyHist = {
    ...hist,
    prepare(sql: string) {
      return {
        bind: (...values: unknown[]) => ({
          _sql: sql,
          all: async () => {
            standaloneSql.push(sql);
            if (/FROM opportunity_changes/.test(sql)) {
              const p = sqlite.prepare("EXPLAIN QUERY PLAN " + sql).all(...(values as any[])).map((r: any) => r.detail).join(" | ");
              plans.push(p);
            }
            return hist.prepare(sql).bind(...values).all();
          },
        }),
      };
    },
    async batch(stmts: any[]) {
      histBatchCalls += 1;
      const out = [];
      for (const s of stmts) {
        const res = await s.all();
        standaloneSql.pop(); // counted inside batch
        out.push(res);
      }
      return out;
    },
  };

  const env = envFor(act, spyHist as any);
  const res = await get(env, "changes?agency=VA");
  assert.equal(res.status, 200);
  const body: any = await res.json();
  assert.equal(body.total, 1);
  assert.equal(body.changes[0].title, "Archived VA Hospital Boiler Maintenance");
  assert.equal(body.changes[0].archived, true);
  assert.equal(histBatchCalls, 1, "expected 1 batched historyDb call");
  assert.ok(!standaloneSql.some(s => /FROM archived_opportunities/.test(s)), `expected 0 standalone archived_opportunities title queries, got: ${standaloneSql.join(" | ")}`);
  assert.ok(plans.length >= 2);
  for (const p of plans) {
    assert.match(p, /COVERING INDEX chg_dept_detected/, `expected chg_dept_detected, got: ${p}`);
  }
});

test("Wave 7: Explorer /search and /changes FTS5 use single-pass materialized fts_hits CTE with COUNT(_rid)/COUNT(_id), never COUNT(*)", async () => {
  const actSeen: string[] = [];
  const act = liveDb([
    notice(801, {title: "Cybersecurity Zero Trust Support", description: "Enterprise cybersecurity engineering"}),
    notice(802, {title: "Janitorial Services", description: "Building cleaning"}),
  ], actSeen);

  const archSqlite = new DatabaseSync(":memory:");
  archSqlite.exec(historySchema);
  const st = {
    file_date: day(0), loaded_at: `${day(0)}T06:21:00Z`, archived_notices: 2, latest_versions: 2,
    earliest_posted_date: "2021-01-01", latest_posted_date: day(-1), changes_tracked_since: "2021-01-01", logged_changes_count: 2,
  };
  for (const [k, v] of Object.entries(st)) archSqlite.prepare("INSERT INTO history_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
  for (const [n, title] of [[803, "Archived Cybersecurity Audit"], [804, "Archived Bridge Repair"]] as const) {
    const r = {
      archived_on: day(-20), source_file: "FY2025_archived.csv",
      ...notice(n, {title, posted_date: day(-40), posted_at: `${day(-40)} 10:00:00`}),
    };
    const cols = Object.keys(r);
    archSqlite.prepare(`INSERT INTO archived_opportunities (${cols.join(", ")}) VALUES (${cols.map(() => "?").join(", ")})`).run(...(Object.values(r) as any[]));
  }
  archSqlite.prepare(
    "INSERT INTO opportunity_changes (notice_id, solicitation_number, detected_date, detected_at, department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
  ).run(id(803), "SOL-803", "2026-12-10", "2026-12-10T10:00:00Z", "DEPT OF DEFENSE", "DEPT OF THE ARMY", "ACC", "541512", '["description"]', "{}", "{}", "+cybersecurity requirement");

  const histSeen: string[] = [];
  const env = envFor(act, d1(archSqlite, histSeen));

  // 1. /api/explorer/search with keywords runs single-pass fts_hits on both active and archived
  const srchRes = await get(env, "search?keywords=cybersecurity&scope=both");
  assert.equal(srchRes.status, 200);
  const srchBody: any = await srchRes.json();
  assert.equal(srchBody.total_matches, 2);
  assert.equal(srchBody.active_matches, 1);
  assert.equal(srchBody.archived_matches, 1);

  const actFtsSqls = actSeen.filter(s => /opportunities_fts/i.test(s));
  const histFtsSqls = histSeen.filter(s => /archived_opportunities_fts/i.test(s));
  assert.equal(actFtsSqls.length, 2, "active FTS search: one single-pass statement for live notices, one for archive-day notices");
  for (const sql of actFtsSqls) {
    assert.match(sql, /WITH fts_hits AS MATERIALIZED/i);
    assert.doesNotMatch(sql, /COUNT\(\*\)/i);
  }
  assert.equal(histFtsSqls.length, 1, "archived FTS search must run in 1 single-pass statement");
  assert.match(histFtsSqls[0], /WITH fts_hits AS MATERIALIZED/i);
  assert.match(histFtsSqls[0], /COUNT\(_rid\)/i);
  assert.doesNotMatch(histFtsSqls[0], /COUNT\(\*\)/i);

  // 0-match edge case on /search
  const zeroSrch: any = await (await get(env, "search?keywords=nonexistentxyzzy&scope=both")).json();
  assert.equal(zeroSrch.total_matches, 0);
  assert.deepEqual(zeroSrch.opportunities, []);

  // 2. /api/explorer/changes with keywords + agency runs single-pass fts_hits (1 query, not 2)
  histSeen.length = 0;
  const chgRes = await get(env, "changes?keywords=cybersecurity&agency=DOD");
  assert.equal(chgRes.status, 200);
  const chgBody: any = await chgRes.json();
  assert.equal(chgBody.total, 1);
  assert.equal(chgBody.changes[0].solicitation_number, "SOL-803");
  const chgFtsSqls = histSeen.filter(s => /opportunity_changes_fts/i.test(s));
  assert.equal(chgFtsSqls.length, 1, "filtered FTS /changes must run in 1 single-pass statement");
  assert.match(chgFtsSqls[0], /WITH fts_hits AS MATERIALIZED/i);
  assert.match(chgFtsSqls[0], /COUNT\(_id\)/i);
  assert.doesNotMatch(chgFtsSqls[0], /COUNT\(\*\)/i);

  // offset >= total edge case on /changes
  const pastOffset: any = await (await get(env, "changes?keywords=cybersecurity&agency=DOD&offset=50")).json();
  assert.equal(pastOffset.total, 1);
  assert.deepEqual(pastOffset.changes, []);
});

test("Wave 7: handleOverview parallelizes historyDb when archiveRollupSpec is null (no D1->Origin waterfall)", async () => {
  // Verify archiveRollupSpec export
  assert.notEqual(archiveRollupSpec({scope: "both", notice_types: [], naics_codes: [], psc_codes: [], set_aside_codes: [], open_only: false, closed_only: false}), null);
  assert.equal(archiveRollupSpec({scope: "both", keywords: "cyber", notice_types: [], naics_codes: [], psc_codes: [], set_aside_codes: [], open_only: false, closed_only: false}), null);
  assert.equal(archiveRollupSpec({scope: "both", naics_codes: ["5415"], notice_types: [], psc_codes: [], set_aside_codes: [], open_only: false, closed_only: false}), null);

  const actBase = liveDb([notice(810, {naics_code: "541512"})]);
  const histBase = historyDb([notice(811, {naics_code: "541512", posted_date: day(-40)})]);

  let releaseActiveFacet!: () => void;
  const activeFacetGate = new Promise<void>(resolve => { releaseActiveFacet = resolve; });
  let histStartedBeforeActiveResolved = false;
  let activeFacetResolved = false;

  const slowAct = {
    ...actBase,
    prepare(sql: string) {
      const base = actBase.prepare(sql);
      return {
        bind: (...values: unknown[]) => {
          const stmt = base.bind(...values);
          return {
            all: async () => {
              if (/WITH m AS MATERIALIZED/i.test(sql)) {
                await activeFacetGate;
                activeFacetResolved = true;
              }
              return stmt.all();
            },
          };
        },
      };
    },
  };
  const spyHist = {
    ...histBase,
    prepare(sql: string) {
      const base = histBase.prepare(sql);
      return {
        bind: (...values: unknown[]) => {
          const stmt = base.bind(...values);
          return {
            all: async () => {
              if (/archived_opportunities/i.test(sql) && !activeFacetResolved) {
                histStartedBeforeActiveResolved = true;
                releaseActiveFacet();
              }
              return stmt.all();
            },
          };
        },
      };
    },
  };

  const env = envFor(slowAct as any, spyHist as any);
  const res = await get(env, "overview?naics_codes=541512");
  assert.equal(res.status, 200);
  assert.equal(histStartedBeforeActiveResolved, true, "filtered overview must start historyDb in parallel with active D1");
  const body: any = await res.json();
  assert.equal(body.totals.total, 2);
});

test("Wave 7: neither /mcp nor /api/explorer retries HTTP 503 Origin busy or D1 7429 overload errors", async () => {
  const mkFailingDb = (errFactory: () => Error) => {
    let calls = 0;
    const db = {
      prepare: (sql: string) => ({
        bind: () => ({
          all: async () => {
            if (/load_status|history_status/i.test(sql)) {
              return {results: [{loaded_at: `"${day(0)}T06:20:00Z"`, loading_started_at: null, file_date: `"${day(0)}"`}]};
            }
            calls += 1;
            throw errFactory();
          },
        }),
      }),
      batch: async (stmts: any[]) => {
        const out = [];
        for (const s of stmts) out.push(await s.all());
        return out;
      },
    };
    return {db, getCalls: () => calls};
  };

  // 1. Explorer /search scope=archived with 503 Origin busy -> 0 retries (1 call)
  const exp503 = mkFailingDb(() => new HistoryOriginError("history_origin_http", "Origin busy", 503));
  const exp503Res = await get(envFor(liveDb([notice(820)]), exp503.db as any), "search?scope=archived&naics_codes=541512");
  assert.equal(exp503Res.status, 503);
  assert.equal(exp503.getCalls(), 1, "Explorer must not retry HTTP 503 Origin busy");

  // 2. Explorer /search scope=active with D1 7429 overload -> 0 retries (1 call)
  const exp7429 = mkFailingDb(() => new Error("D1_ERROR: [code: 7429] D1 DB is overloaded"));
  const exp7429Res = await get(envFor(exp7429.db as any), "search?scope=active&naics_codes=541512");
  assert.equal(exp7429Res.status, 503);
  assert.equal(exp7429.getCalls(), 1, "Explorer must not retry D1 7429 overload");

  // 3. MCP /mcp with 503 Origin busy -> 0 retries (1 call)
  const mcp503 = mkFailingDb(() => new HistoryOriginError("history_origin_http", "Origin busy", 503));
  const mcp503Res = await worker.fetch(new Request("https://sam.1102tools.com/mcp", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_opportunities", arguments: {include_archived: true, naics_codes: ["541512"]}}}),
  }), envFor(liveDb([notice(821)]), mcp503.db as any) as any);
  assert.equal(mcp503Res.status, 200);
  const mcp503Body: any = await mcp503Res.json();
  assert.equal(mcp503Body.result.isError, true);
  assert.equal(mcp503.getCalls(), 1, "MCP must not retry HTTP 503 Origin busy");

  // 4. MCP /mcp with D1 7429 overload -> 0 retries (1 call)
  const mcp7429 = mkFailingDb(() => new Error("D1_ERROR: [code: 7429] D1 DB is overloaded"));
  const mcp7429Res = await worker.fetch(new Request("https://sam.1102tools.com/mcp", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "search_opportunities", arguments: {naics_codes: ["541512"]}}}),
  }), envFor(mcp7429.db as any) as any);
  assert.equal(mcp7429Res.status, 200);
  assert.equal(mcp7429.getCalls(), 1, "MCP must not retry D1 7429 overload");
});

test("concurrent identical misses on /mcp and /api/explorer/search each run their own queries (a canceled visitor cannot fail the others)", async () => {
  const mkCache = () => {
    const store = new Map<string, {body: string; headers: [string, string][]}>();
    return {
      async match(req: Request) {
        const hit = store.get(req.url);
        return hit ? new Response(hit.body, {headers: hit.headers}) : undefined;
      },
      async put(req: Request, res: Response) {
        store.set(req.url, {body: await res.text(), headers: [...res.headers.entries()]});
      },
    };
  };

  // 1. Explorer /search. Sharing one promise gave instant 503s after a cancel (production, 2026-12-23).
  const actBase = liveDb([notice(830, {naics_code: "541512"})]);
  let expQueryRuns = 0;
  const slowExpDb = {
    ...actBase,
    prepare(sql: string) {
      const base = actBase.prepare(sql);
      return {
        bind: (...values: unknown[]) => {
          const stmt = base.bind(...values);
          return {
            all: async () => {
              if (/FROM opportunities/i.test(sql) && /SELECT COUNT/i.test(sql)) {
                expQueryRuns += 1;
                await new Promise(r => setTimeout(r, 25));
              }
              return stmt.all();
            },
          };
        },
      };
    },
    async batch(stmts: any[]) {
      const out = [];
      for (const s of stmts) out.push(await s.all());
      return out;
    },
  };
  const expEnv = {...envFor(slowExpDb as any), ANSWER_CACHE: mkCache()};
  const expResponses = await Promise.all(Array.from({length: 5}, () => get(expEnv, "search?scope=active&naics_codes=541512")));
  assert.equal(expQueryRuns, 5);
  for (const r of expResponses) {
    assert.equal(r.status, 200);
    const j: any = await r.json();
    assert.equal(j.total_matches, 1);
  }

  // 2. MCP /mcp
  let mcpQueryRuns = 0;
  const slowMcpDb = {
    ...actBase,
    prepare(sql: string) {
      const base = actBase.prepare(sql);
      return {
        bind: (...values: unknown[]) => {
          const stmt = base.bind(...values);
          return {
            all: async () => {
              if (/FROM opportunities/i.test(sql) && /SELECT COUNT/i.test(sql)) {
                mcpQueryRuns += 1;
                await new Promise(r => setTimeout(r, 25));
              }
              return stmt.all();
            },
          };
        },
      };
    },
    async batch(stmts: any[]) {
      const out = [];
      for (const s of stmts) out.push(await s.all());
      return out;
    },
  };
  const mcpEnv = {...envFor(slowMcpDb as any), ANSWER_CACHE: mkCache()};
  const mkMcpReq = () => worker.fetch(new Request("https://sam.1102tools.com/mcp", {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_opportunities", arguments: {naics_codes: ["541512"]}}}),
  }), mcpEnv as any);
  const mcpResponses = await Promise.all(Array.from({length: 5}, mkMcpReq));
  assert.equal(mcpQueryRuns, 5);
  for (const r of mcpResponses) {
    assert.equal(r.status, 200);
    const j: any = await r.json();
    assert.equal(j.result.structuredContent.total_matches, 1);
  }
});

test("Wave 7: /mcp skips RATE_COUNTER DO RPC on L1 cache hits and enforces it on cache misses", async () => {
  const store = new Map<string, {body: string; headers: [string, string][]}>();
  const cache = {
    async match(req: Request) {
      const hit = store.get(req.url);
      return hit ? new Response(hit.body, {headers: hit.headers}) : undefined;
    },
    async put(req: Request, res: Response) {
      store.set(req.url, {body: await res.text(), headers: [...res.headers.entries()]});
    },
  };
  let doHits = 0;
  let denyNext = false;
  const rateCounter = {
    idFromName: (name: string) => name,
    get: () => ({
      fetch: async () => {
        doHits += 1;
        return new Response(null, {status: denyNext ? 429 : 200});
      },
    }),
  };
  const env = {...envFor(liveDb([notice(840, {naics_code: "541512"})])), ANSWER_CACHE: cache, RATE_COUNTER: rateCounter};
  const call = (naics: string) => worker.fetch(new Request("https://sam.1102tools.com/mcp", {
    method: "POST",
    headers: {"Content-Type": "application/json", "CF-Connecting-IP": "203.0.113.10"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_opportunities", arguments: {naics_codes: [naics]}}}),
  }), env as any);

  // First call: cache miss -> RATE_COUNTER DO called once
  const r1 = await call("541512");
  assert.equal(r1.status, 200);
  assert.equal(r1.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(doHits, 1, "cache miss must call RATE_COUNTER DO once");

  // Second identical call: cache hit -> RATE_COUNTER DO NOT called
  const r2 = await call("541512");
  assert.equal(r2.status, 200);
  assert.equal(r2.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(doHits, 1, "cache hit must skip RATE_COUNTER DO");

  // New uncached call when RATE_COUNTER returns 429 -> turned away. The body was
  // already read, and is handed over: the answer is a tool error for this request's id.
  denyNext = true;
  const r3 = await call("541511");
  assert.equal(r3.status, 200);
  assert.equal(r3.headers.get("X-1102tools-Turned-Away"), "1");
  assert.equal(doHits, 2);
  const j3: any = await r3.json();
  assert.equal(j3.id, 1);
  assert.equal(j3.result?.isError, true);
  assert.match(j3.result.content[0].text, /hosted SAM\.gov limit of 600 calls per minute/);
});

test("Wave 8: /changes slims description_diff by default (opt-in ?include_diffs=1), uses chg_subtier_detected, and Explorer routes new covering archive indexes + narrows FTS CTE", async () => {
  const act = liveDb([
    notice(901, {title: "Active Cybersecurity Support", department: "DEPT OF DEFENSE", sub_tier: "DEFENSE LOGISTICS AGENCY", psc_code: "D302", pop_state: "VA"}),
  ]);
  const archSqlite = new DatabaseSync(":memory:");
  archSqlite.exec(historySchema);
  const st = {
    file_date: day(0), loaded_at: `${day(0)}T06:21:00Z`, archived_notices: 3, latest_versions: 3,
    earliest_posted_date: "2021-01-01", latest_posted_date: day(-1), changes_tracked_since: "2021-01-01", logged_changes_count: 2,
  };
  for (const [k, v] of Object.entries(st)) archSqlite.prepare("INSERT INTO history_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
  const archRows = [
    {archived_on: day(-20), source_file: "FY2025.csv", ...notice(902, {title: "DLA Cybersecurity Spare Parts", department: "DEPT OF DEFENSE", sub_tier: "DEFENSE LOGISTICS AGENCY", office: "DLA LAND", psc_code: "D302", pop_state: "VA", posted_date: "2025-05-10", posted_at: "2025-05-10 10:00:00"})},
    {archived_on: day(-20), source_file: "FY2025.csv", ...notice(903, {title: "USACE Levee Repair", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE ARMY", office: "US ARMY ENGINEER DISTRICT NORFOLK", psc_code: "Z2AA", pop_state: "VA", posted_date: "2025-06-15", posted_at: "2025-06-15 10:00:00"})},
    {archived_on: day(-20), source_file: "FY2024.csv", ...notice(904, {title: "NAVFAC Pier Maintenance", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE NAVY", office: "NAVFAC MIDLANT", psc_code: "Z1QA", pop_state: "MD", posted_date: "2024-08-01", posted_at: "2024-08-01 10:00:00"})},
  ];
  for (const r of archRows) {
    const cols = Object.keys(r);
    archSqlite.prepare(`INSERT INTO archived_opportunities (${cols.join(", ")}) VALUES (${cols.map(() => "?").join(", ")})`).run(...(Object.values(r) as any[]));
  }
  const insChg = archSqlite.prepare(
    "INSERT INTO opportunity_changes (notice_id, solicitation_number, detected_date, detected_at, department, sub_tier, office, naics_code, changed_fields, old_values, new_values, description_diff) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
  );
  insChg.run(id(902), "SOL-902", "2026-12-10", "2026-12-10T10:00:00Z", "DEPT OF DEFENSE", "DEFENSE LOGISTICS AGENCY", "DLA LAND", "541512", '["description"]', "{}", "{}", "-old text\n+new large diff payload");
  insChg.run(id(903), "SOL-903", "2026-12-11", "2026-12-11T10:00:00Z", "DEPT OF DEFENSE", "DEPT OF THE ARMY", "US ARMY ENGINEER DISTRICT NORFOLK", "237990", '["response_deadline"]', '{"response_deadline":"2026-12-15"}', '{"response_deadline":"2026-12-20"}', null);

  const histSeen: string[] = [];
  const env = envFor(act, d1(archSqlite, histSeen));

  // 1. /changes omits description_diff by default, includes it on ?include_diffs=1
  const chgDefault: any = await (await get(env, "changes?agency=DLA")).json();
  assert.equal(chgDefault.total, 1);
  assert.equal(chgDefault.changes[0].has_description_diff, true);
  assert.equal(chgDefault.changes[0].description_diff, null);
  assert.ok(histSeen.some(s => /INDEXED BY chg_subtier_detected/i.test(s)), "DLA /changes must use chg_subtier_detected");
  assert.ok(histSeen.some(s => /AS _has_diff/i.test(s)), "default /changes must select _has_diff instead of raw description_diff");

  const chgWithDiffs: any = await (await get(env, "changes?agency=DLA&include_diffs=1")).json();
  assert.equal(chgWithDiffs.changes[0].has_description_diff, true);
  assert.equal(chgWithDiffs.changes[0].description_diff, "-old text\n+new large diff payload");

  // USACE parent sub_tier containment on /changes
  histSeen.length = 0;
  const chgUsace: any = await (await get(env, "changes?agency=USACE")).json();
  assert.equal(chgUsace.total, 1);
  assert.equal(chgUsace.changes[0].solicitation_number, "SOL-903");
  assert.ok(histSeen.some(s => /INDEXED BY chg_subtier_detected/i.test(s)), "USACE /changes must use chg_subtier_detected");

  // 2. /overview and /search route to new covering archive indexes
  const checkIndex = async (qs: string, expectedIdx: string, expectedTotal: number) => {
    histSeen.length = 0;
    const r = await get(env, qs);
    assert.equal(r.status, 200, `${qs} failed`);
    const j: any = await r.json();
    const tot = j.totals ? j.totals.archived : j.archived_matches;
    assert.equal(tot, expectedTotal, `${qs} archived count mismatch`);
    assert.ok(histSeen.some(s => s.includes(`INDEXED BY ${expectedIdx}`)), `${qs} expected INDEXED BY ${expectedIdx}, saw: ${histSeen.join(" | ")}`);
  };

  await checkIndex("overview?scope=archived&agency=DLA", "arch_subtier_posted", 1);
  await checkIndex("search?scope=archived&agency=USACE", "arch_subtier_posted", 1);
  await checkIndex("search?scope=archived&agency=NAVFAC", "arch_subtier_posted", 1);
  await checkIndex("overview?scope=archived&place_of_performance_state=VA", "arch_pop_state_posted", 2);
  await checkIndex("search?scope=archived&psc_codes=D3", "arch_psc_posted", 1);
  await checkIndex("overview?scope=archived&posted_from=2025-01-01&posted_to=2025-12-31", "arch_posted_facets", 2);

  // 3. Narrowed FTS CTE omits bm25() when sort=newest
  histSeen.length = 0;
  const newestFts = await get(env, "search?scope=archived&keywords=cybersecurity&sort=newest");
  assert.equal(newestFts.status, 200);
  const ftsSql = histSeen.find(s => /WITH fts_hits AS MATERIALIZED/i.test(s)) ?? "";
  assert.ok(ftsSql.length > 0, "expected fts_hits CTE");
  assert.doesNotMatch(ftsSql, /bm25\(/i, "sort=newest must not compute bm25()");
});

test("Explorer skips DO rate-limit RPC on cache hit and skips edge cache when stamp is null", async () => {
  const db = liveDb([notice(950, {title: "Refresh Guard Test"})]);

  const store = new Map<string, Response>();
  let puts = 0;
  const cache = {
    async match(k: Request) { return store.get(k.url)?.clone(); },
    async put(k: Request, r: Response) { puts++; store.set(k.url, r.clone()); },
  };
  let missRateCalls = 0;
  const onCacheMiss = async () => { missRateCalls++; return null; };
  const url = new URL("https://sam.1102tools.com/api/explorer/search?scope=active");
  const req = new Request(url.toString());

  // 1. With stamp === null (active refresh), edge cache is never populated
  const midRefresh = await handleExplorerApi(req, url, db, [], null, "v1", cache, undefined, undefined, undefined, undefined, onCacheMiss);
  assert.equal(midRefresh.status, 200);
  assert.equal(puts, 0, "must not populate edge cache when stamp is null");
  assert.equal(missRateCalls, 1);

  // 2. With valid stamp: first call misses (calls onCacheMiss + populates cache), second hits (skips onCacheMiss!)
  const first = await handleExplorerApi(req, url, db, [], "2026-12-16T00:00:00Z", "v1", cache, undefined, undefined, undefined, undefined, onCacheMiss);
  assert.equal(first.status, 200);
  assert.equal(first.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(puts, 1);
  assert.equal(missRateCalls, 2);

  const second = await handleExplorerApi(req, url, db, [], "2026-12-16T00:00:00Z", "v1", cache, undefined, undefined, undefined, undefined, onCacheMiss);
  assert.equal(second.status, 200);
  assert.equal(second.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(missRateCalls, 2, "warm Explorer cache hit must skip onCacheMiss DO RPC");
});

test("Explorer search: comma lists of agencies and office states match any of them", async () => {
  const db = liveDb([
    notice(1001, {title: "Army buy", office_state: "MD"}),
    notice(1002, {title: "Navy buy", sub_tier: "DEPT OF THE NAVY", office: "NAVSUP FLC NORFOLK", office_state: "VA"}),
    notice(1003, {title: "Air Force buy", sub_tier: "DEPT OF THE AIR FORCE", office: "FA8732 AFLCMC", office_state: "TX"}),
    notice(1004, {title: "Ogden buy", sub_tier: "DEFENSE LOGISTICS AGENCY", office: "DLA AVIATION AT OGDEN, UT", office_state: "UT"}),
    notice(1005, {title: "Utility bait", sub_tier: "DEFENSE LOGISTICS AGENCY", office: "UTILITY OFFICE", office_state: "OH"}),
  ]);
  const titles = async (qs: string) => {
    const url = new URL(`https://sam.1102tools.com/api/explorer/search?scope=active&${qs}`);
    const res = await handleExplorerApi(new Request(url.toString()), url, db, [], null, "v1");
    assert.equal(res.status, 200, qs);
    const body = await res.json() as {opportunities: {title: string}[]};
    return body.opportunities.map(o => o.title).sort();
  };
  assert.deepEqual(await titles("agency=" + encodeURIComponent("Army, Navy")), ["Army buy", "Navy buy"]);
  assert.deepEqual(await titles("agency=" + encodeURIComponent("DLA AVIATION AT OGDEN, UT")), ["Ogden buy"]);
  assert.deepEqual(await titles("office_state=" + encodeURIComponent("tx, va")), ["Air Force buy", "Navy buy"]);
  assert.deepEqual(await titles("agency=Army&office_state=MD,VA"), ["Army buy"]);
});

test("unfiltered active overview reads the loader's stored rollup for the current load, and ignores a stale one", async () => {
  const rows = [notice(1), notice(2, {notice_type: "Sources Sought", naics_code: "236220"}), notice(3, {department: "GENERAL SERVICES ADMINISTRATION"})];
  const build = (stored?: {sha: string; rollupSha: string}) => {
    const seen: string[] = [];
    const sqlite = new DatabaseSync(":memory:");
    sqlite.exec(schema);
    for (const row of rows) {
      const cols = Object.keys(row);
      sqlite.prepare(`INSERT INTO opportunities (${cols.join(", ")}) VALUES (${cols.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
    }
    const status: Record<string, unknown> = {file_date: day(0), loaded_at: `${day(0)}T06:20:00Z`, notices: rows.length, source_url: "https://sam.gov/x", by_notice_type: {}};
    if (stored) {
      status.source_sha256 = stored.sha;
      // Deliberately different from the live answer, so the test can tell which one was served.
      status.active_overview_rollup = {source_sha256: stored.rollupSha, rollup: {total: 99, timeline: [{value: "2026-01", count: 99}], agency: [{value: "STORED", count: 99}], notice_type: [{value: "Solicitation", count: 99}], set_aside: [], naics: []}, archive_days: {}, archive_days_through: "2099-01-01"};
    }
    for (const [k, v] of Object.entries(status)) sqlite.prepare("INSERT INTO load_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
    return {db: d1(sqlite, seen), seen};
  };
  const overview = async (db: any) => (await (await get(envFor(db), "overview?scope=active")).json()) as any;

  const fresh = build({sha: "abc", rollupSha: "abc"});
  const body = await overview(fresh.db);
  assert.equal(body.totals.active, 99);
  assert.ok(body.facets.agency.some((r: any) => r.value === "STORED"));
  assert.ok(!fresh.seen.some(sql => /WITH m AS MATERIALIZED/.test(sql)), "no live rollup scan");

  const stale = build({sha: "new", rollupSha: "old"});
  const live = await overview(stale.db);
  assert.equal(live.totals.active, 3);
  assert.ok(stale.seen.some(sql => /WITH m AS MATERIALIZED/.test(sql)));
  assert.deepEqual(live.facets, (await overview(build().db)).facets);
});

test("Explorer filtered facets seek the filter's index on the active table", async () => {
  const seen: string[] = [];
  const env = envFor(liveDb([notice(1), notice(2, {naics_code: "236220", department: "GENERAL SERVICES ADMINISTRATION"})], seen));
  for (const [qs, idx] of [["naics_codes=541512", "opp_naics"], ["agency=General%20Services%20Administration", "opp_department"], ["office_state=MD", "opp_office_state"]]) {
    seen.length = 0;
    const res = await get(env, `overview?scope=active&${qs}`);
    assert.equal(res.status, 200, qs);
    assert.ok(seen.some(sql => sql.includes(`INDEXED BY ${idx}`)), `${qs} -> ${idx}`);
  }
});

// SAM.gov archives a notice early on its archive date (US Eastern), but that day's file still lists it
// (December 2026: 75H70527Q00002 shown by Live only search with archived: false on its archive date).
const easternToday = () => new Intl.DateTimeFormat("en-CA", {timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit"}).format(new Date());

test("archive day: Live only, open only, overview and search leave out a notice on its archive date (US Eastern)", async () => {
  const env = envFor(liveDb([
    notice(7001, {title: "Still live", solicitation_number: "75H70527Q00001"}),
    notice(7002, {title: "Archive day", solicitation_number: "75H70527Q00002", archive_date: easternToday()}),
    notice(7003, {title: "Archive day sources sought", notice_type: "Sources Sought", archive_date: easternToday()}),
  ]));
  const search = async (qs: string) => (await (await get(env, `search?${qs}`)).json()) as any;

  const byKeyword = await search("scope=active&keywords=75H70527Q00002");
  assert.equal(byKeyword.total_matches, 0, "Live only leaves out a notice on its archive date");
  const active = await search("scope=active");
  assert.deepEqual(active.opportunities.map((o: any) => o.title), ["Still live"]);
  const open = await search("scope=both&open_only=true");
  assert.deepEqual(open.opportunities.map((o: any) => o.title), ["Still live"]);

  const ovActive: any = await (await get(env, "overview?scope=active")).json();
  assert.equal(ovActive.totals.active, active.active_matches);
  assert.equal(ovActive.totals.active, 1);
  const ovNt: any = await (await get(env, "overview?scope=active&notice_types=Sources%20Sought")).json();
  assert.equal(ovNt.totals.active, 0);
  const ovOpen: any = await (await get(env, "overview?scope=active&open_only=true")).json();
  assert.equal(ovOpen.totals.active, 1);

  // Live and Archived still finds it, shown as archived (not yet in the archive tables).
  const both = await search("scope=both&keywords=75H70527Q00002");
  assert.equal(both.opportunities.length, 1);
  assert.equal(both.opportunities[0].archived, true);
  assert.equal(both.opportunities[0].archived_on, easternToday());
  // Counts, charts and cards agree: Live and Archived is Live only plus Archived only.
  for (const filter of ["", "&notice_types=Sources%20Sought", "&keywords=archive", "&sort=deadline"]) {
    const [b, a, h] = await Promise.all(["both", "active", "archived"].map(s => search(`scope=${s}${filter}`)));
    const cards = (r: any, archived: boolean) => r.opportunities.filter((o: any) => o.archived === archived).length;
    assert.equal(b.active_matches, cards(b, false), filter);
    assert.equal(b.archived_matches, cards(b, true), filter);
    assert.equal(b.active_matches, a.total_matches, filter);
    assert.equal(b.archived_matches, h.total_matches, filter);
    const ov = async (s: string) => (await (await get(env, `overview?scope=${s}${filter}`)).json()) as any;
    const [ob, oa, oh] = await Promise.all(["both", "active", "archived"].map(ov));
    assert.deepEqual([ob.totals.active, ob.totals.archived], [b.active_matches, b.archived_matches], filter);
    assert.deepEqual([oa.totals.active, oh.totals.archived], [b.active_matches, b.archived_matches], filter);
    assert.equal(ob.facets.notice_type.reduce((n: number, r: any) => n + r.archived, 0), b.archived_matches, filter);
  }
  const csv = await (await get(env, "export.csv?scope=both&keywords=75H70527Q00002")).text();
  assert.match(csv, /\nArchived,/);
});

test("archive day: the notice page marks a live notice on its archive date as archived", async () => {
  const env = envFor(liveDb([notice(7101, {archive_date: easternToday()}), notice(7102)]));
  const archived: any = await (await get(env, `notice?notice_id=${id(7101)}`)).json();
  assert.equal(archived.archived, true);
  assert.equal(archived.archived_on, easternToday());
  assert.ok(archived.notes.some((n: string) => /archives a notice early on its archive date/.test(n)));
  const live: any = await (await get(env, `notice?notice_id=${id(7102)}`)).json();
  assert.equal(live.archived, undefined);
});

test("archive day: Live only overview takes the loader's archive-day rollups out of the stored rollup", async () => {
  const today = easternToday();
  const rows = [notice(7201), notice(7202, {archive_date: today, department: "GENERAL SERVICES ADMINISTRATION", notice_type: "Sources Sought"})];
  const build = (extra: Record<string, unknown>) => {
    const seen: string[] = [];
    const sqlite = new DatabaseSync(":memory:");
    sqlite.exec(schema);
    for (const row of rows) {
      const cols = Object.keys(row);
      sqlite.prepare(`INSERT INTO opportunities (${cols.join(", ")}) VALUES (${cols.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
    }
    const rollup = {total: 2, timeline: [{value: day(-10).slice(0, 7), count: 2}],
      agency: [{value: "DEPT OF DEFENSE", count: 1}, {value: "GENERAL SERVICES ADMINISTRATION", count: 1}],
      notice_type: [{value: "Solicitation", count: 1}, {value: "Sources Sought", count: 1}], set_aside: [{value: null, count: 2}], naics: [{value: "541512", count: 2}]};
    const status: Record<string, unknown> = {file_date: day(0), loaded_at: `${day(0)}T06:20:00Z`, notices: rows.length, latest_versions: rows.length, source_url: "https://sam.gov/x", by_notice_type: {},
      source_sha256: "abc", active_overview_rollup: {source_sha256: "abc", rollup, ...extra}};
    for (const [k, v] of Object.entries(status)) sqlite.prepare("INSERT INTO load_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
    return {db: d1(sqlite, seen), seen};
  };
  const archiveDay = {[today]: {total: 1, timeline: [{value: day(-10).slice(0, 7), count: 1}], agency: [{value: "GENERAL SERVICES ADMINISTRATION", count: 1}],
    notice_type: [{value: "Sources Sought", count: 1}], set_aside: [{value: null, count: 1}], naics: [{value: "541512", count: 1}]},
    "2099-01-01": {total: 1, timeline: [], agency: [], notice_type: [{value: "Solicitation", count: 1}], set_aside: [], naics: []}};

  const withDays = build({archive_days: archiveDay, archive_days_through: "2099-01-08"});
  const active: any = await (await get(envFor(withDays.db), "overview?scope=active")).json();
  assert.ok(!withDays.seen.some(sql => /WITH m AS MATERIALIZED/.test(sql)), "stored rollup, no live scan");
  assert.equal(active.totals.active, 1);
  assert.deepEqual(active.facets.agency.map((r: any) => r.value), ["DEPT OF DEFENSE"]);
  assert.deepEqual(active.facets.notice_type.map((r: any) => [r.value, r.active]), [["Solicitation", 1]]);
  assert.equal(active.timeline.find((r: any) => r.value === day(-10).slice(0, 7))?.active, 1);
  const search: any = await (await get(envFor(withDays.db), "search?scope=active")).json();
  assert.equal(search.active_matches, active.totals.active);
  // Live and Archived counts it as archived, as search shows it, still without a live scan.
  const both: any = await (await get(envFor(withDays.db), "overview?scope=both")).json();
  assert.deepEqual(both.totals, {total: 2, active: 1, archived: 1});
  assert.equal(both.status.active_latest_versions, 1);
  assert.deepEqual(both.facets.agency.map((r: any) => [r.value, r.active, r.archived]).sort(), [["DEPT OF DEFENSE", 1, 0], ["GENERAL SERVICES ADMINISTRATION", 0, 1]]);
  assert.ok(!withDays.seen.some(sql => /WITH m AS MATERIALIZED/.test(sql)), "stored rollup, no live scan");

  // A stored rollup without archive-day rollups (or past the days they cover) is counted live for Live only.
  for (const extra of [{}, {archive_days: archiveDay, archive_days_through: "2020-01-01"}]) {
    const old = build(extra);
    const body: any = await (await get(envFor(old.db), "overview?scope=active")).json();
    assert.equal(body.totals.active, 1);
    assert.ok(old.seen.some(sql => /WITH m AS MATERIALIZED/.test(sql)));
  }
});

test("Explorer: an agency's official name (\"Department of Veterans Affairs\") finds its notices, not zero", async () => {
  // December 2026: /api/explorer/search?agency=Department of Veterans Affairs returned 0 of 2,216 VA notices.
  const db = liveDb([
    notice(1101, {title: "VA buy", department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "NETWORK CONTRACT OFFICE 17"}),
    notice(1102, {title: "Army buy"}),
  ]);
  for (const [agency, want] of [["Department of Veterans Affairs", ["VA buy"]], ["Department of the Army", ["Army buy"]], ["U.S. Army", ["Army buy"]]] as const) {
    for (const endpoint of ["search", "overview"]) {
      const url = new URL(`https://sam.1102tools.com/api/explorer/${endpoint}?scope=active&agency=${encodeURIComponent(agency)}`);
      const res = await handleExplorerApi(new Request(url.toString()), url, db, [], null, "v1");
      assert.equal(res.status, 200, agency);
      const body = await res.json() as any;
      if (endpoint === "search") assert.deepEqual(body.opportunities.map((o: any) => o.title), want, agency);
      else assert.equal(body.totals.active, want.length, agency);
    }
  }
});

test("Explorer: \"U.S. Coast Guard\", \"U.S. Army Corps of Engineers\" and single-spaced office names find all their notices", async () => {
  // December 2026: "U.S. Coast Guard" matched 1 of 211 Coast Guard notices (an office spelled "U.S. COAST GUARD"),
  // and "U.S. Army Corps of Engineers" matched none of USACE's 917.
  const db = liveDb([
    notice(1111, {title: "USCG buy", department: "HOMELAND SECURITY, DEPARTMENT OF", sub_tier: "US COAST GUARD", office: "SFLC PROCUREMENT BRANCH 3"}),
    notice(1112, {title: "USCG office buy", department: "HOMELAND SECURITY, DEPARTMENT OF", sub_tier: "US COAST GUARD", office: "U.S. COAST GUARD"}),
    notice(1113, {title: "USACE buy", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE ARMY", office: "W071 ENDIST NASHVILLE"}),
    notice(1114, {title: "Ogden buy", department: "DEPT OF DEFENSE", sub_tier: "DEFENSE LOGISTICS AGENCY", office: "DLA  AVIATION AT OGDEN, UT"}),
    notice(1115, {title: "Utah buy", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE ARMY", office: "W6QM UTAH NG"}),
  ]);
  // "DLA Aviation at Ogden, UT" (SAM.gov has two spaces after DLA) used to fail the whole-name check, split at
  // the comma, and match every name containing "UT".
  for (const [agency, want] of [["U.S. Coast Guard", ["USCG buy", "USCG office buy"]], ["U.S. Army Corps of Engineers", ["USACE buy"]], ["DLA Aviation at Ogden, UT", ["Ogden buy"]]] as const) {
    for (const endpoint of ["search", "overview"]) {
      const url = new URL(`https://sam.1102tools.com/api/explorer/${endpoint}?scope=active&agency=${encodeURIComponent(agency)}`);
      const res = await handleExplorerApi(new Request(url.toString()), url, db, [], null, "v1");
      assert.equal(res.status, 200, agency);
      const body = await res.json() as any;
      if (endpoint === "search") assert.deepEqual(body.opportunities.map((o: any) => o.title).sort(), [...want], agency);
      else assert.equal(body.totals.active, want.length, agency);
    }
  }
});

test("Explorer: \"US EPA\" and \"Army, Department of the\" find only that agency's notices", async () => {
  // December 2026 (1.3.36): "US EPA" matched 5,746 active notices (every name with "DEPARTMENT"), and
  // "Army, Department of the" was split at the comma into "Army" or "Department of the" (13,145, half not Army).
  const db = liveDb([
    notice(1211, {title: "EPA buy", department: "ENVIRONMENTAL PROTECTION AGENCY", sub_tier: "ENVIRONMENTAL PROTECTION AGENCY", office: "REGION 5"}),
    notice(1212, {title: "VA buy", department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "NETWORK CONTRACT OFFICE 15"}),
    notice(1213, {title: "Army buy", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE ARMY", office: "W6QK ACC-PICA"}),
    notice(1214, {title: "DOI buy", department: "INTERIOR, DEPARTMENT OF THE", sub_tier: "NATIONAL PARK SERVICE", office: "NPS SER"}),
  ]);
  for (const [agency, want] of [["US EPA", ["EPA buy"]], ["Army, Department of the", ["Army buy"]], ["Defense, Department of", ["Army buy"]], ["Army, Navy", ["Army buy"]]] as const) {
    for (const endpoint of ["search", "overview"]) {
      const url = new URL(`https://sam.1102tools.com/api/explorer/${endpoint}?scope=active&agency=${encodeURIComponent(agency)}`);
      const res = await handleExplorerApi(new Request(url.toString()), url, db, [], null, "v1");
      assert.equal(res.status, 200, agency);
      const body = await res.json() as any;
      if (endpoint === "search") assert.deepEqual(body.opportunities.map((o: any) => o.title).sort(), [...want], agency);
      else assert.equal(body.totals.active, want.length, agency);
    }
  }
});

test("Explorer: \"office, ST\" never reads the state code as an agency; \"and\" matches SAM.gov's \"&\"", async () => {
  // December 2026: "NAVSUP FLC Norfolk, VA" was split at the comma into "NAVSUP FLC Norfolk" or "VA", and "VA" is
  // Veterans Affairs, so the answer was every VA notice (2,216) and none of the Norfolk office's.
  // "Office of Construction and Facilities" matched nothing: SAM.gov writes "OFFICE OF CONSTRUCTION &  FACILITIES MGMT".
  const db = liveDb([
    notice(1301, {title: "VA buy", department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "NETWORK CONTRACT OFFICE 6", office_state: "VA"}),
    notice(1302, {title: "Norfolk buy", sub_tier: "DEPT OF THE NAVY", office: "NAVSUP FLC NORFOLK", office_state: "VA"}),
    notice(1303, {title: "Philadelphia det buy", sub_tier: "DEPT OF THE NAVY", office: "NAVSUP FLC NORFOLK DET PHILADELPHIA", office_state: "PA"}),
    notice(1304, {title: "Ogden buy", sub_tier: "DEFENSE LOGISTICS AGENCY", office: "DLA  AVIATION AT OGDEN, UT", office_state: "UT"}),
    notice(1305, {title: "Army buy", office: "W6QK ACC", office_state: "VA"}),
    notice(1306, {title: "CFM buy", department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "OFFICE OF CONSTRUCTION &  FACILITIES MGMT (36C10F)", office_state: "DC"}),
    notice(1307, {title: "ERDC buy", office: "W2R2 USA ENGR R & D CTR", office_state: "MS"}),
    notice(1308, {title: "AE buy", department: "GENERAL SERVICES ADMINISTRATION", sub_tier: "PUBLIC BUILDINGS SERVICE", office: "OCP CONSTRUCTION AND A&E DIV", office_state: "DC"}),
  ]);
  const cases = [
    ["NAVSUP FLC Norfolk, VA", ["Norfolk buy"]],
    ["NAVSUP FLC Norfolk, PA", ["Philadelphia det buy"]],
    ["Army, Navy, VA", ["Army buy", "ERDC buy", "Norfolk buy"]],
    ["DLA Aviation at Ogden, UT", ["Ogden buy"]],
    ["Office of Construction and Facilities", ["CFM buy"]],
    ["USA Engr R and D Ctr", ["ERDC buy"]],
    ["USA Engr R&D Ctr", ["ERDC buy"]],
    ["Construction and A and E Div", ["AE buy"]],
    ["Construction & A&E Div", ["AE buy"]],
    // Unchanged: a list of agencies, and a leading "VA" (Veterans Affairs).
    ["VA, Army", ["Army buy", "CFM buy", "ERDC buy", "VA buy"]],
  ] as const;
  for (const [agency, want] of cases) {
    for (const endpoint of ["search", "overview"]) {
      const url = new URL(`https://sam.1102tools.com/api/explorer/${endpoint}?scope=active&agency=${encodeURIComponent(agency)}`);
      const res = await handleExplorerApi(new Request(url.toString()), url, db, [], null, "v1");
      assert.equal(res.status, 200, agency);
      const body = await res.json() as any;
      if (endpoint === "search") assert.deepEqual(body.opportunities.map((o: any) => o.title).sort(), [...want].sort(), `${agency} (search)`);
      else assert.equal(body.totals.active, want.length, `${agency} (overview)`);
    }
  }
});

test("Explorer: agency text that matches no SAM.gov name returns the closest real names", async () => {
  // December 2026: "NAVSUP FLC Norfolk" returned 0 with no hint; SAM.gov writes "NAVSUP FLT LOG CTR NORFOLK" (126).
  const db = liveDb([
    notice(1401, {title: "Norfolk buy", sub_tier: "DEPT OF THE NAVY", office: "NAVSUP FLT LOG CTR NORFOLK", office_state: "VA"}),
    notice(1402, {title: "San Diego buy", sub_tier: "DEPT OF THE NAVY", office: "NAVSUP FLT LOG CTR SAN DIEGO", office_state: "CA"}),
  ]);
  for (const agency of ["NAVSUP FLC Norfolk", "NAVSUP FLC Norfolk, VA", "Army, NAVSUP FLC Norfolk"]) {
    for (const endpoint of ["search", "overview"]) {
      const url = new URL(`https://sam.1102tools.com/api/explorer/${endpoint}?scope=active&agency=${encodeURIComponent(agency)}`);
      const res = await handleExplorerApi(new Request(url.toString()), url, db, [], null, "v1");
      assert.equal(res.status, 200, agency);
      const body = await res.json() as any;
      const total = endpoint === "search" ? body.total_matches : body.totals.total;
      if (agency.startsWith("Army")) {
        // The Army part matches; the NAVSUP part matches nothing and still gets its suggestions only if the whole list found nothing.
        assert.ok(total > 0 || body.agency_suggestions?.[0] === "NAVSUP FLT LOG CTR NORFOLK", `${agency} ${endpoint}`);
        continue;
      }
      assert.equal(total, 0, `${agency} ${endpoint}`);
      assert.equal(body.agency_suggestions?.[0], "NAVSUP FLT LOG CTR NORFOLK", `${agency} ${endpoint}: ${JSON.stringify(body.notes)}`);
      assert.match(body.notes?.[0] ?? "", /closest current names/);
    }
  }
});
