// Regression tests for the December 2026 Explorer audit (D2, D3, D4, D5, D7, D8, D9).
import assert from "node:assert/strict";
import {existsSync, readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import worker from "../src/index.ts";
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
  assert.ok(seen.some(sql => /department LIKE/.test(sql)));
  assert.ok(seen.some(sql => /instr\(lower\(o\.department\)/.test(sql)));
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
  assert.equal(ftsQuery("F-35", {prefixDigitTokens: true}), '"F 35"*');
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

test("D4 + D9: cached CSV keeps its byte-order mark; pages never run past the 3,000 window", async () => {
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

  const res = await get(env, "search?scope=active&offset=2999&limit=50");
  assert.equal(res.status, 200);
  const body: any = await res.json();
  assert.ok(body.offset + body.returned <= 3000);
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
  assert.equal(kwBody.max_window, 3000);
  assert.equal(kwBody.has_more, true);
  assert.equal(kwBody.changes[0].solicitation_number, "GSA-MAS-2");
  assert.ok(seen.some(sql => /INDEXED BY chg_fts_cover/i.test(sql)), "FTS query must use chg_fts_cover covering index");
  assert.ok(seen.some(sql => /FROM opportunity_changes_fts WHERE opportunity_changes_fts MATCH \?/i.test(sql)), "unfiltered FTS count uses FTS index directly");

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
  assert.equal(byId.revision_history?.length, 1);
  assert.equal(byId.revision_history[0].notice_id, id(301));

  // Lookup by solicitation_number matches too.
  const bySol: any = await (await get(env, "notice?solicitation_number=SOL-CHAIN")).json();
  assert.equal(bySol.revision_history?.length, 1);
  assert.equal(bySol.revision_history[0].notice_id, id(301));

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
