// Regression tests for the December 2026 Explorer audit (D2, D3, D4, D5, D7, D8, D9).
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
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
