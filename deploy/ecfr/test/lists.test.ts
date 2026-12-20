// find_recent_changes and get_corrections from the saved lists (src/lists.ts)
// against the live code over the same eCFR answers: every local answer must
// equal callLiveTool's byte for byte, and anything the lists can't answer
// exactly must pass to live. test/lists-api.json is a small eCFR (titles,
// versions in eCFR's order, corrections); test/lists-saved.json is what
// `load_ecfr.py lists` saves from it (tests/test_ecfr_loader.py checks that),
// so the two sides share one file format.
import assert from "node:assert/strict";
import {mkdtempSync, renameSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {readFileSync} from "node:fs";
import {Forward} from "../src/args.ts";
import {LISTS_MAX_AGE_HOURS, LIST_TOOLS, answerFromLists, type SavedLists} from "../src/lists.ts";
import {callLiveTool, makeLiveBackend, type FetchFn} from "../src/live.ts";
import {savedListsFile} from "../src/origin.ts";
import {parseJson} from "../src/pyjson.ts";
import {callTool} from "../src/rpc.ts";
import {LIVE_TOOLS} from "../src/tools.ts";
import {makeWorker} from "../src/worker.ts";
import {d1} from "./d1.ts";

type Obj = Record<string, any>;
const read = (name: string) => readFileSync(new URL(name, import.meta.url), "utf8");
const API: Obj = JSON.parse(read("./lists-api.json"));
const HOUR = 3_600_000;

/** eCFR's answers over an API description: versions filtered by issue_date[gte]
 * and part and paged 1,000 at a time, corrections by title. */
function ecfr(api: Obj): FetchFn & {calls: string[]} {
  const calls: string[] = [];
  const fn = async (input: string | URL | Request) => {
    const url = new URL(String(input instanceof Request ? input.url : input));
    calls.push(url.pathname + url.search);
    const json = (body: unknown) => new Response(JSON.stringify(body), {status: 200, headers: {"Content-Type": "application/json"}});
    if (url.pathname === "/api/versioner/v1/titles.json") return json({titles: api.titles, meta: {}});
    const versions = /^\/api\/versioner\/v1\/versions\/title-(\d+)$/.exec(url.pathname);
    if (versions && api.versions[versions[1]]) {
      const since = url.searchParams.get("issue_date[gte]") ?? "";
      const part = url.searchParams.get("part");
      const rows = (api.versions[versions[1]] as Obj[]).filter(v => v.issue_date >= since && (part === null || String(v.part) === part));
      const page = Number(url.searchParams.get("page") ?? "1");
      return json({content_versions: rows.slice((page - 1) * 1000, page * 1000),
        meta: {total_count: rows.length, total_pages: Math.max(1, Math.ceil(rows.length / 1000))}});
    }
    if (url.pathname === "/api/admin/v1/corrections.json" && api.corrections[url.searchParams.get("title")!]) {
      return json(api.corrections[url.searchParams.get("title")!]);
    }
    return new Response(JSON.stringify({error: "not found"}), {status: 404});
  };
  return Object.assign(fn, {calls});
}

/** What `load_ecfr.py lists` would save from `api` at `now` (the window starts at `since`). */
function savedFrom(api: Obj, now: number, since: string): SavedLists {
  const at = new Date(now - HOUR).toISOString();
  const latest = (n: string) => api.titles.find((t: Obj) => String(t.number) === n)?.latest_issue_date;
  return parseJson(JSON.stringify({
    format: 1,
    versions: Object.fromEntries(Object.entries(api.versions).map(([n, rows]) => [n, {
      fetched_at: at, since, latest_issue_date: latest(n), content_versions: (rows as Obj[]).filter(v => v.issue_date >= since)}])),
    corrections: Object.fromEntries(Object.entries(api.corrections).map(([n, response]) => [n, {fetched_at: at, response}])),
  })) as SavedLists;
}

/** test/lists-saved.json, fetched an hour ago. */
function fixture(now = Date.now(), ageHours = 1): SavedLists {
  const lists = parseJson(read("./lists-saved.json")) as SavedLists;
  const at = new Date(now - ageHours * HOUR).toISOString();
  for (const entry of [...Object.values(lists.versions), ...Object.values(lists.corrections)]) entry.fetched_at = at;
  return lists;
}

/** The copy's titles table, as the hourly refresh keeps it. */
function copyDb(api: Obj) {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec("CREATE TABLE titles (number INTEGER PRIMARY KEY, json TEXT NOT NULL, hash TEXT)");
  for (const t of api.titles) sqlite.prepare("INSERT INTO titles (number, json) VALUES (?, ?)").run(t.number, JSON.stringify(t));
  return {sqlite, db: d1(sqlite)};
}

async function same(lists: SavedLists, db: unknown, api: Obj, name: string, args: Obj) {
  const live = await callLiveTool(name, args, ecfr(api));
  const saved = await answerFromLists(name, args, {LISTS: () => lists, DB: db as any});
  assert.ok("result" in saved, `${name} ${JSON.stringify(args)} passed to live (${"reason" in saved ? saved.reason : ""})`);
  assert.equal((saved.result.content as Obj[])[0].text, (live.content as Obj[])[0].text, `${name} ${JSON.stringify(args)}`);
  assert.deepEqual(saved.result, live);
  return live as Obj;
}

async function passes(lists: SavedLists, db: unknown, name: string, args: Obj, reason: string) {
  const saved = await answerFromLists(name, args, {LISTS: () => lists, DB: db as any});
  assert.deepEqual(saved, {reason}, `${name} ${JSON.stringify(args)}`);
}

const RECENT: Obj[] = [
  {since_date: "2026-10-01"},
  {since_date: "2025-12-20"},
  {since_date: "2026-02-10", per_page: 3},
  {since_date: "2026-01-01", per_page: 4, page: 3},
  {since_date: "2026-01-01", per_page: 4, page: 9},
  {since_date: "2026-01-01", part: "52"},
  {since_date: "2026-01-01", part: "FAR Part 15"},
  {since_date: "2026-01-01", part: 52},
  {since_date: "2026-01-01", part: "99"},
  {since_date: "2026-01-01", chapter: "1"},
  {since_date: "2026-01-01", chapter: 2},
  {since_date: "2026-01-01", chapter: "99"},
  {since_date: "2026-01-01", chapter: "2", part: "252"},
  {since_date: "2026-01-01", chapter: "2", part: "52"},
  {since_date: "2026-12-19"},
  {since_date: "2027-01-01"},
  {since_date: "2026-01-01", title: 2},
  {since_date: "2026-01-01", title: 2, part: "200"},
  {since_date: "2026-01-01", title: 2, part: "2 CFR 200"},
  {since_date: "2026/01/01"},
  {since_date: ""},
  {},
  {since_date: "2026-01-01", title: 51},
  {since_date: "2026-01-01", per_page: 0},
  {since_date: "2026-01-01", per_page: 5001},
  {since_date: "2026-01-01", page: 0},
  {since_date: "2026-01-01", unknown: 1},
];
const CORRECTIONS: Obj[] = [
  {}, {limit: 2}, {limit: 1000}, {since_year: 2025}, {since_year: 2100}, {part: "52"}, {part: "FAR Part 52"},
  {section: "52.219-9"}, {section: "48 CFR 52.204-21"}, {chapter: "2"}, {chapter: 99}, {chapter: "1", part: "19"},
  {chapter: "2", section: "52.204-21"}, {title_number: 2}, {title_number: 2, chapter: "II"}, {limit: 0}, {since_year: 1990},
  {title_number: 0}, {part: "15", section: "15.305"},
];

test("find_recent_changes and get_corrections are the live tools the saved lists answer", () => {
  assert.deepEqual([...LIST_TOOLS].sort(), ["find_recent_changes", "get_corrections"]);
  for (const name of LIST_TOOLS) assert.ok(LIVE_TOOLS.has(name), `${name} still goes live whenever the lists can't answer`);
  assert.equal(LISTS_MAX_AGE_HOURS, 26);
});

test("answers from the loader's saved file equal live eCFR byte for byte", async () => {
  const lists = fixture();
  const {db} = copyDb(API);
  for (const args of RECENT) await same(lists, db, API, "find_recent_changes", args);
  for (const args of CORRECTIONS) await same(lists, db, API, "get_corrections", args);
  // A spot check that the comparison is not vacuous.
  const recent = await same(lists, db, API, "find_recent_changes", {since_date: "2026-01-01", chapter: "1"});
  assert.equal(recent.structuredContent.total_count, 10);
  assert.deepEqual(recent.structuredContent.changes.slice(0, 2).map((c: Obj) => c.identifier), ["52.212-5", "52.204-21"]);
  const fixes = await same(lists, db, API, "get_corrections", {part: "52"});
  assert.deepEqual(fixes.structuredContent.corrections.map((c: Obj) => c.id), [104, 101]);
});

test("whatever the saved lists can't answer exactly passes to live", async () => {
  const now = Date.now();
  const {sqlite, db} = copyDb(API);
  const lists = fixture(now);
  // Before the saved window, an unsaved title, a chapter filter that needs eCFR's structure.
  await passes(lists, db, "find_recent_changes", {since_date: "2025-12-19"}, "lists_window");
  await passes(lists, db, "find_recent_changes", {since_date: "2026-01-01", title: 5}, "lists_missing");
  await passes(lists, db, "find_recent_changes", {since_date: "2026-01-01", title: 2, chapter: "II"}, "live_only");
  await passes(lists, db, "get_corrections", {title_number: 5}, "lists_missing");
  // Old lists.
  const old = fixture(now, LISTS_MAX_AGE_HOURS + 0.1);
  await passes(old, db, "find_recent_changes", {since_date: "2026-01-01"}, "lists_stale");
  await passes(old, db, "get_corrections", {}, "lists_stale");
  await same(fixture(now, LISTS_MAX_AGE_HOURS - 0.1), db, API, "get_corrections", {});
  // eCFR issued a version after the list was saved: the copy's titles row says so.
  sqlite.prepare("UPDATE titles SET json = ? WHERE number = 48").run(JSON.stringify({...API.titles[2], latest_issue_date: "2026-12-19"}));
  await passes(lists, db, "find_recent_changes", {since_date: "2026-01-01"}, "lists_behind");
  await same(lists, db, API, "find_recent_changes", {since_date: "2026-01-01", title: 2});
  await same(lists, db, API, "get_corrections", {}); // corrections don't depend on the versions
  sqlite.exec("DELETE FROM titles WHERE number = 48");
  await passes(lists, db, "find_recent_changes", {since_date: "2026-01-01"}, "lists_behind");
  await passes(lists, {prepare: () => { throw new Error("D1_ERROR"); }}, "find_recent_changes", {since_date: "2026-01-01"}, "lists_check_failed");
  // No file, or one in another format.
  await passes(null as any, db, "get_corrections", {}, "lists_missing");
  await passes({...lists, format: 2}, db, "get_corrections", {}, "lists_missing");
  const throwing = await answerFromLists("get_corrections", {}, {LISTS: () => { throw new Error("EIO"); }, DB: db as any});
  assert.deepEqual(throwing, {reason: "lists_missing"});
  // Argument errors are answered whatever the lists hold, as live answers them.
  const error = await answerFromLists("find_recent_changes", {since_date: "bad"}, {LISTS: () => old, DB: db as any});
  assert.ok("result" in error && error.result.isError === true);
});

test("long lists: eCFR's 1,000-version pages, the 25-page cap and paging match live", async () => {
  // A deterministic title 40 with 26,500 versions in the window and some before it.
  let seed = 7;
  const random = () => (seed = (seed * 1103515245 + 12345) % 2 ** 31) / 2 ** 31;
  const day = (n: number) => new Date(Date.UTC(2025, 11, 1) + n * 86_400_000).toISOString().slice(0, 10);
  const rows: Obj[] = [];
  for (let i = 0; i < 27_000; i++) {
    const part = String(50 + Math.floor(random() * 40));
    const issued = day(Math.floor(random() * 380));
    rows.push({date: issued, amendment_date: random() < 0.2 ? day(Math.floor(random() * 380)) : issued, issue_date: issued,
      identifier: `${part}.${i}`, name: `§ ${part}.${i}  Rule ${i}.`, part, substantive: random() < 0.8, removed: random() < 0.05,
      subpart: null, title: "40", type: "section"});
  }
  rows.sort((a, b) => (a.identifier < b.identifier ? -1 : a.identifier > b.identifier ? 1 : 0));
  const api = {titles: [{number: 40, latest_issue_date: "2026-12-15", up_to_date_as_of: "2026-12-15", reserved: false}],
    versions: {"40": rows}, corrections: {}};
  const now = Date.now();
  const lists = savedFrom(api, now, "2025-12-05");
  const {db} = copyDb(api);
  const capped = await same(lists, db, api, "find_recent_changes", {title: 40, since_date: "2025-12-05", per_page: 5000, page: 5});
  assert.equal(capped.structuredContent.truncated, true);
  assert.equal(capped.structuredContent.total_count, 25_000);
  for (const args of [
    {title: 40, since_date: "2026-03-01", per_page: 1000, page: 7},
    {title: 40, since_date: "2026-06-30", per_page: 5000},
    {title: 40, since_date: "2026-01-01", part: "77", per_page: 50, page: 2},
    {title: 40, since_date: "2026-01-01", part: "Part 61"},
    {title: 40, since_date: "2026-12-01", per_page: 7, page: 3},
  ]) await same(lists, db, api, "find_recent_changes", args);
});

test("on the origin server the Worker answers the list tools from the saved lists and passes the rest to live", async () => {
  const {db} = copyDb(API);
  const live = ecfr(API);
  const env = (LISTS?: () => SavedLists | null, extra: Obj = {}) =>
    ({DB: db, REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "lists", LIVE_FETCH: live, ...(LISTS ? {LISTS} : {}), ...extra}) as any;
  const worker = makeWorker(makeLiveBackend());
  const post = async (e: Obj, name: string, args: Obj) => {
    const response = await worker.fetch(new Request("https://ecfr.1102tools.com/mcp", {method: "POST",
      headers: {"Content-Type": "application/json", Accept: "application/json, text/event-stream"},
      body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}})}), e as any);
    return {backend: response.headers.get("X-1102tools-Backend"), body: await response.json() as Obj};
  };
  const args = {since_date: "2026-01-01", chapter: "2"};
  const want = await callLiveTool("find_recent_changes", args, ecfr(API));
  live.calls.length = 0;
  const local = await post(env(() => fixture()), "find_recent_changes", args);
  assert.equal(local.backend, "d1");
  assert.deepEqual(local.body.result, JSON.parse(JSON.stringify(want)));
  assert.deepEqual(live.calls, [], "nothing was read from eCFR");
  // Old lists, no lists, or the Worker's own failover: eCFR live, as before.
  for (const e of [env(() => fixture(Date.now(), 30)), env(), env(() => fixture(), {PASS_THROUGH: true})]) {
    live.calls.length = 0;
    const passed = await post(e, "get_corrections", {limit: 3});
    assert.equal(passed.backend, "live");
    assert.deepEqual(live.calls, ["/api/admin/v1/corrections.json?title=48"]);
  }
  await assert.rejects(callTool("get_corrections", {}, env(() => fixture(Date.now(), 30))), (e: unknown) => e instanceof Forward && e.message === "lists_stale");
  await assert.rejects(callTool("get_corrections", {}, env(() => fixture(), {PASS_THROUGH: true})), (e: unknown) => e instanceof Forward && e.message === "live", "the failover path never reads the lists");
  await assert.rejects(callTool("search_cfr", {query: "x"}, env(() => fixture())), (e: unknown) => e instanceof Forward && e.message === "live");
});

test("the origin server reads the lists file again when it is replaced, and none while it is missing", () => {
  const dir = mkdtempSync(join(tmpdir(), "ecfr-lists-"));
  const path = join(dir, "ecfr-lists.json");
  let now = 0;
  const lists = savedListsFile(path, () => now);
  assert.equal(lists(), null);
  writeFileSync(path, read("./lists-saved.json"));
  assert.equal(lists(), null, "checked again only after 10 seconds");
  now += 10_000;
  assert.equal(lists()!.versions["48"].latest_issue_date, "2026-12-18");
  const first = lists();
  now += 10_000;
  assert.equal(lists(), first, "an unchanged file is not parsed again");
  writeFileSync(join(dir, "next.json"), read("./lists-saved.json").replace('"latest_issue_date":"2026-12-18"', '"latest_issue_date":"2026-12-19"'));
  renameSync(join(dir, "next.json"), path);
  now += 10_000;
  assert.equal(lists()!.versions["48"].latest_issue_date, "2026-12-19");
  writeFileSync(path, "{not json");
  now += 10_000;
  assert.equal(lists(), null);
  rmSync(path);
  now += 10_000;
  assert.equal(lists(), null);
});

test("test/lists-cases.json (scripts/compare-lists.ts on the origin server) is well formed", async () => {
  const cases = JSON.parse(read("./lists-cases.json")) as Obj[];
  assert.equal(new Set(cases.map(c => c.name)).size, cases.length, "names are unique");
  const {db} = copyDb(API);
  for (const c of cases) {
    assert.ok(LIST_TOOLS.has(c.tool), c.name);
    assert.ok(c.expect === undefined || c.expect === "pass", c.name);
    assert.deepEqual(Object.keys(c).filter(k => !["name", "tool", "arguments", "expect"].includes(k)), [], c.name);
    // Argument shapes the tool accepts (since_days_ago aside): answered or passed, never an internal error.
    const {since_days_ago, ...args} = c.arguments;
    if (since_days_ago !== undefined) args.since_date = "2026-06-01";
    const saved = await answerFromLists(c.tool, args, {LISTS: () => fixture(), DB: db as any});
    if ("result" in saved && saved.result.isError) assert.doesNotMatch(String((saved.result.content as Obj[])[0].text), /Something went wrong/, c.name);
  }
  assert.ok(cases.filter(c => c.expect === "pass").length >= 3);
});
