// What people see while the origin server is powered off (found by turning it off on 2026-12-24).
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {handleExplorerApi} from "../src/explorer-api.ts";
import {handleMessage} from "../src/index.ts";
import {archiveReachable, createRemoteHistoryDb} from "../src/remote-sqlite.ts";
import type {Database} from "../src/public-types.ts";

const SCHEMA = readFileSync(new URL("../schema.sql", import.meta.url), "utf8");
const TODAY = new Date().toISOString().slice(0, 10);
const ID = "a".repeat(32), OLD = "b".repeat(32);

function active(archiveDay = false) {
  const raw = new DatabaseSync(":memory:");
  raw.exec(SCHEMA);
  const set = raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?)");
  const rollup = {total: 1675349, timeline: [{value: "2024-05", count: 1675349}], agency: [], notice_type: [{value: "Solicitation", count: 1675349}], set_aside: [], naics: []};
  for (const [k, v] of Object.entries({
    file_date: TODAY, loaded_at: `${TODAY}T06:00:00Z`, notices: archiveDay ? 2 : 1, latest_versions: archiveDay ? 2 : 1,
    archive_history_meta: {retention_window: "6 years rolling", archived_notices: 1675349, archived_latest_versions: 1675349},
    archive_explorer_overview_rollup: rollup,
    archive_latest_50_rows: Array.from({length: 50}, (_, i) => ({notice_id: i.toString(16).padStart(32, "0"), title: "Old notice", posted_date: "2026-01-01", _archived: true})),
  })) set.run(k, JSON.stringify(v));
  raw.prepare("INSERT INTO opportunities (notice_id, title, solicitation_number, notice_type, posted_date, is_latest, row_hash) VALUES (?, 'Pump repair', 'ABC-1', 'Solicitation', ?, 1, 'h')").run(ID, TODAY);
  if (archiveDay) raw.prepare("INSERT INTO opportunities (notice_id, title, notice_type, posted_date, archive_date, is_latest, row_hash) VALUES (?, 'Archived today', 'Solicitation', ?, '2026-01-02', 1, 'h')").run("c".repeat(32), TODAY);
  const prepare = (sql: string) => ({bind: (...v: unknown[]) => ({all: async () => ({results: raw.prepare(sql).all(...(v as never[]))})})});
  return {prepare, batch: (s: {all(): Promise<unknown>}[]) => Promise.all(s.map(x => x.all()))} as unknown as Database;
}
/** Cloudflare's answer for a tunnel whose server is off. */
const off = (status = 530) => (async () => new Response("error code: 1033", {status})) as unknown as typeof fetch;
const archive = (fetchImpl: typeof fetch) => createRemoteHistoryDb("https://origin.example", "s", {fetchImpl});
const env = (fetchImpl: typeof fetch) => ({DB: active(), HISTORY_DB: archive(fetchImpl), HISTORY_ORIGIN_URL: "https://origin.example", ORIGIN_SECRET: "s",
  ENTITY_ORIGIN: "on", EXCLUSION_ORIGIN: "on", ENTITY_ORIGIN_FETCH: fetchImpl, REQUEST_LIMITER: {limit: async () => ({success: true})}}) as any;
const ask = async (name: string, args: object, e = env(off())) =>
  (await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}}, e) as any).result;
const explore = async (path: string, fetchImpl: typeof fetch) => {
  const url = new URL(`https://sam.example/api/explorer/${path}`);
  const res = await handleExplorerApi(new Request(url), url, active(), [archive(fetchImpl)], "stamp", "sha");
  return {status: res.status, cacheControl: res.headers.get("Cache-Control"), body: await res.json() as any};
};

test("get_data_status still reports active notices, and names what is down", async () => {
  const r = await ask("get_data_status", {});
  assert.notEqual(r.isError, true);
  const d = r.structuredContent;
  assert.equal(d.file_date, TODAY);
  assert.equal(d.active_notices, 1);
  assert.equal(d.degraded, true);
  assert.equal(d.entities.available, false);
  assert.equal(d.exclusions.available, false);
  assert.equal(d.history.available, false);
  assert.match(d.notes[0], /Vendor registration and exclusions searches are temporarily unavailable\. So is the 6-year archive/);
});

test("vendor and exclusion searches name themselves and say opportunity search still works", async () => {
  const vendor = await ask("search_entities", {legal_business_name: "Pelatron"});
  assert.equal(vendor.isError, true);
  assert.equal(vendor.structuredContent.error, "Vendor registration search is temporarily unavailable. Opportunity searches still work. To check now, use SAM.gov.");
  const excluded = await ask("search_exclusions", {entity_name: "Smith"});
  assert.equal(excluded.isError, true);
  assert.equal(excluded.structuredContent.error, "Exclusions search is temporarily unavailable. This is not a clearance. Opportunity searches still work. To check now, use SAM.gov.");
  // A busy origin is not an outage: trying again is the right advice.
  const busy = await ask("search_entities", {legal_business_name: "Pelatron"}, env(off(503)));
  assert.equal(busy.structuredContent.error, "Vendor registration search is temporarily unavailable. Try again in a minute.");
});

test("get_opportunity on an older notice does not mention a setting it does not have", async () => {
  const r = await ask("get_opportunity", {notice_id: OLD});
  assert.equal(r.isError, true);
  assert.doesNotMatch(r.structuredContent.error, /include_archived/);
  assert.match(r.structuredContent.error, /6-year archive of older SAM\.gov notices is temporarily unavailable/);
});

test("the Explorer's opening page says the archive is down instead of showing its saved counts", async () => {
  for (const path of ["overview?scope=both", "search?scope=both"]) {
    const r = await explore(path, off());
    assert.equal(r.status, 200, path);
    assert.equal(r.body.archive_degraded, true, path);
    assert.equal(r.cacheControl, "no-store", path);
    assert.equal(r.body.archived_matches ?? r.body.totals.archived, 0, path);
    assert.equal(r.body.active_matches ?? r.body.totals.active, 1, path);
  }
  for (const path of ["overview?scope=archived", "search?scope=archived"]) {
    const r = await explore(path, off());
    assert.equal(r.status, 503, path);
    assert.equal(r.body.archive_degraded, true, path);
  }
});

test("the saved counts still answer while the archive is up, busy or slow", async () => {
  const up = (async () => Response.json({results: [{ok: 1}]})) as unknown as typeof fetch;
  for (const f of [up, off(503), off(504)]) {
    const r = await explore("search?scope=both", f);
    assert.equal(r.body.archived_matches, 1675349);
    assert.equal(r.body.archive_degraded, undefined);
  }
  const never = (() => new Promise(() => {})) as unknown as typeof fetch;
  assert.equal(await archiveReachable(archive(never)), true);
});

test("an answer saved before the outage is not shown while the archive is down", async () => {
  const kept = new Map<string, Response>();
  const cache = {match: async (k: Request) => kept.get(k.url)?.clone(), put: async (k: Request, r: Response) => {kept.set(k.url, r);}} as any;
  const db = active();
  const up = archive((async () => Response.json({results: [{ok: 1}]})) as unknown as typeof fetch);
  const get = async (path: string, history: Database) => {
    const url = new URL(`https://sam.example/api/explorer/${path}`);
    const res = await handleExplorerApi(new Request(url), url, db, [history], "stamp", "sha", cache);
    return {cache: res.headers.get("X-1102tools-Cache"), body: await res.json() as any};
  };
  assert.equal((await get("overview?scope=both", up)).body.totals.archived, 1675349);
  assert.equal((await get("overview?scope=both", up)).cache, "hit");
  const down = await get("overview?scope=both", archive(off()));
  assert.equal(down.cache, "miss");
  assert.equal(down.body.archive_degraded, true);
  assert.equal(down.body.totals.archived, 0);
  // The saved answer serves again once the archive is back, and live-only answers never depend on it.
  assert.equal((await get("overview?scope=both", up)).cache, "hit");
  await get("search?scope=active", up);
  assert.equal((await get("search?scope=active", archive(off()))).cache, "hit");
});

test("a notice past its archive date counts as archived, and is left out while the archive is down", async () => {
  const run = async (path: string, history: Database) => {
    const url = new URL(`https://sam.example/api/explorer/${path}`);
    return (await handleExplorerApi(new Request(url), url, active(true), [history], "stamp", "sha")).json() as any;
  };
  const up = archive((async () => Response.json({results: [{ok: 1}]})) as unknown as typeof fetch);
  for (const [history, archived] of [[up, 1675350], [archive(off()), 0]] as const) {
    const search = await run("search?scope=both", history), overview = await run("overview?scope=both", history);
    assert.deepEqual([search.active_matches, search.archived_matches], [1, archived]);
    assert.deepEqual([overview.totals.active, overview.totals.archived, overview.status.active_latest_versions], [1, archived, 1]);
    assert.equal(search.opportunities.some((o: any) => o.title === "Archived today"), archived > 0);
  }
});

test("a list of notices still returns the active ones, and is not saved", async () => {
  const saved: string[] = [];
  const e = {...env(off()), ANSWER_CACHE: {match: async () => undefined, put: async (k: Request) => {saved.push(k.url);}}};
  const r = await ask("get_opportunity", {notice_ids: [ID, OLD]}, e);
  assert.notEqual(r.isError, true);
  const d = r.structuredContent;
  assert.equal(d.lookups[0].found, true);
  assert.equal(d.lookups[0].title, "Pump repair");
  assert.match(d.lookups[1].error, /6-year archive of older SAM\.gov notices is temporarily unavailable/);
  assert.equal(d.failedLookups, 1);
  assert.equal(d.incomplete, true);
  assert.deepEqual(saved, []);
});

test("the Markdown export says it holds live notices only", async () => {
  const url = new URL("https://sam.example/api/explorer/export.md?scope=both");
  const res = await handleExplorerApi(new Request(url), url, active(), [archive(off())], "stamp", "sha");
  assert.match(await res.text(), /\*\*Scope:\*\* Live only \(6-year archive temporarily unavailable\)/);
});
