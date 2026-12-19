// Worker behavior against the real bundled data, loaded into node:sqlite by
// scripts/load_gsa_perdiem.py exactly as production D1 is loaded. Output
// parity with the Python server is checked separately (parity/run.ts).
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {TURNED_AWAY_HEADER} from "../../shared/edge.ts";
import {clearYearCache} from "../src/data.ts";
import {REQUEST_DEADLINE_MS, SERVER_VERSION, handleMessage, serve, type Runtime} from "../src/mcp.ts";
import {MODERN_VERSION} from "../src/modern.ts";
import {loads, dumps, repr, round2, float} from "../src/py.ts";
import {DataUnavailable, TOOLS} from "../src/tools.ts";
import {BASE_URL, MAX_SLOT_WAIT, USER_AGENT, Upstream, createPacer, type CacheLike} from "../src/upstream.ts";
import {ROOT, d1, loadedDatabaseFile} from "./d1.ts";

const DB_FILE = loadedDatabaseFile();
const KEY = "test key+/=";
const TODAY = new Date("2026-10-08T12:00:00Z");
const schema = readFileSync(new URL("../schema.sql", import.meta.url), "utf8");

class MemoryCache implements CacheLike {
  entries = new Map<string, string>();
  async match(request: Request) {
    const hit = this.entries.get(request.url);
    return hit === undefined ? undefined : new Response(hit);
  }
  async put(request: Request, response: Response) {
    this.entries.set(request.url, await response.text());
  }
}

interface Seen {url: string; headers: Headers}

function gsa(responses: Record<string, {status?: number; body: unknown; headers?: Record<string, string>}>, seen: Seen[] = []) {
  return (async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    seen.push({url, headers: new Headers(init?.headers)});
    const fixture = responses[url.slice(BASE_URL.length + 1)];
    if (!fixture) return new Response("missing", {status: 404});
    const body = typeof fixture.body === "string" ? fixture.body : JSON.stringify(fixture.body);
    return new Response(body, {status: fixture.status ?? 200, headers: fixture.headers ?? {"content-type": "application/json"}});
  }) as typeof fetch;
}

function setup(options: {db?: ReturnType<typeof d1>; key?: string; runtime?: Runtime} = {}) {
  const db = options.db ?? d1(new DatabaseSync(DB_FILE));
  db.sqlite.exec("DELETE FROM upstream_calls; UPDATE upstream_state SET next_start = 0, cooldown_until = 0;");
  const env = {DB: db, REQUEST_LIMITER: {limit: async () => ({success: true})}, PERDIEM_API_KEY: options.key ?? KEY, RELEASE_SHA: "abc123"};
  const runtime: Runtime = {now: () => TODAY, cache: new MemoryCache(), fetch: gsa({}), upstream: {interval: 0}, ...options.runtime};
  const call = async (name: string, args: Record<string, unknown> = {}) => {
    const response: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}}, env, runtime);
    return response.result as {content: {text: string}[]; structuredContent?: any; isError: boolean};
  };
  return {db, env, runtime, call};
}

const post = (body: unknown, headers: Record<string, string> = {}) =>
  new Request("https://gsa-perdiem.1102tools.com/mcp", {
    method: "POST", body: typeof body === "string" ? body : JSON.stringify(body),
    headers: {"Content-Type": "application/json", ...headers},
  });

const CITY = (city: string, entries: unknown[]) => ({
  body: {rates: [{rate: entries, state: "VA", year: 2027}]},
  path: `city/${encodeURIComponent(city)}/state/VA/year/2027`,
});
const rate = (city: string, county: string, meals: number, value: number) => ({
  city, county, meals, months: {month: ["Jan", "Feb", "Mar"].map((short, i) => ({short, value, number: i + 1}))},
});

test("malformed ZIP+4 is rejected instead of looking up its valid prefix", async () => {
  const {call} = setup();
  for (const zip_code of ["12345-garbage", "12345-1234-extra", "12345-", "12345-123", "１２３４５"]) {
    const r = await call("lookup_zip_perdiem", {zip_code, fiscal_year: 2027});
    assert.equal(r.isError, true);
    assert.match(r.content[0].text, /5-digit US ZIP/);
  }
  assert.equal((await call("lookup_zip_perdiem", {zip_code: "20120-1234", fiscal_year: 2027})).isError, false);
});

test("city-limit rates do not silently ignore a conflicting county", async () => {
  const {call} = setup();
  for (const [city, state, county] of [["Cambridge", "MA", "Essex"], ["Santa Monica", "CA", "San Diego"], ["Sedona", "AZ", "Maricopa"]]) {
    const args = {city, state, county, fiscal_year: 2027};
    const r = (await call("lookup_city_perdiem", args)).structuredContent;
    assert.equal(r.status, "invalid_county");
    assert.equal(r.mie_daily, undefined);
    assert.match(r.note, /city or locality/);
    assert.equal((await call("estimate_travel_cost", {...args, num_nights: 2, travel_month: "Oct"})).structuredContent.grand_total, undefined);
  }
});

test("split-month guidance adds lodging and computes M&IE once per trip", async () => {
  const {call} = setup();
  const estimate = async (num_nights: number, travel_month: string) =>
    JSON.parse((await call("estimate_travel_cost", {city: "Washington", state: "DC", county: "District of Columbia", fiscal_year: 2027, num_nights, travel_month})).content[0].text);
  const a = await estimate(2, "Oct"), b = await estimate(2, "Nov"), all = await estimate(4, "Oct");
  assert.equal(a.status, "resolved", JSON.stringify(a));
  assert.equal(a.mie_total + b.mie_total - all.mie_total, 46);
  assert.equal(all.mie_total, 414);
  assert.match(a.rate_month_note, /lodging_total.*once for the entire trip.*Do not add.*grand_total/);
});

test("comparison rows retain their GSA data source", async () => {
  const {call} = setup();
  const r = (await call("compare_locations", {fiscal_year: 2027, locations: [
    {city: "Cambridge", state: "MA", county: "Middlesex"},
    {city: "Cambridge", state: "MA", county: "Essex"},
  ]})).structuredContent;
  assert.deepEqual(r.locations.map((row: any) => row.status), ["resolved", "invalid_county"]);
  for (const row of r.locations) {
    assert.equal(row.source.kind, "bundled_gsa_files");
    assert.equal(row.source.fiscal_year, 2027);
    assert.match(row.source.rate_file, /gsa.gov/);
  }
});

test("published estimate description separates monthly lodging from trip M&IE", async () => {
  const {env, runtime} = setup();
  const out: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/list"}, env, runtime);
  const description = out.result.tools.find((tool: any) => tool.name === "estimate_travel_cost").description;
  assert.match(description, /add only each month's lodging_total/);
  assert.match(description, /Calculate M&IE once across the actual trip days/);
  assert.match(description, /Do not add[\s\S]*grand_total/);
  assert.doesNotMatch(description, /month's nights separately and add them/);
  const status = out.result.tools.find((tool: any) => tool.name === "get_data_status").description;
  assert.match(status, /supplied county for a bundled year also need no key or network call/);
});

test("tools/list serves exactly the reviewed contract, in the Python server's order", () => {
  const contract = JSON.parse(readFileSync(new URL("../tools-contract.json", import.meta.url), "utf8"));
  const byName = (list: {name: string}[]) => [...list].sort((a, b) => (a.name < b.name ? -1 : 1));
  assert.deepEqual(byName(TOOLS), contract);
  assert.deepEqual(TOOLS.map(t => t.name), [
    "get_data_status", "lookup_city_perdiem", "lookup_zip_perdiem", "lookup_state_rates",
    "get_mie_breakdown", "estimate_travel_cost", "compare_locations",
  ]);
});

test("server version and User-Agent follow the Python package version", () => {
  const version = /^version = "([^"]+)"/m.exec(readFileSync(`${ROOT}servers/gsa-perdiem-mcp/pyproject.toml`, "utf8"))![1];
  assert.equal(SERVER_VERSION, version);
  assert.equal(USER_AGENT, `gsa-perdiem-mcp/${version}`);
});

test("initialize matches the live Python server", async () => {
  const {env} = setup();
  const init: any = await handleMessage({jsonrpc: "2.0", id: 7, method: "initialize", params: {protocolVersion: "2025-06-18"}}, env);
  assert.deepEqual(init, {
    jsonrpc: "2.0", id: 7,
    result: {
      capabilities: {experimental: {}, prompts: {listChanged: false}, resources: {listChanged: false, subscribe: false}, tools: {listChanged: false}},
      protocolVersion: "2025-06-18",
      serverInfo: {name: "gsa-perdiem", version: SERVER_VERSION},
    },
  });
  const fallback: any = await handleMessage({jsonrpc: "2.0", id: 8, method: "initialize", params: {protocolVersion: "2026-07-28"}}, env);
  assert.equal(fallback.result.protocolVersion, "2025-11-25");
  assert.equal(fallback.result.instructions, undefined);
  const discover: any = await handleMessage({jsonrpc: "2.0", id: 9, method: "server/discover"}, env);
  assert.equal(discover.error.code, -32601, "2026-07-28 clients fall back to initialize");
});

test("HTTP edge: health, docs, methods, origin, limits, parse errors, notifications", async () => {
  const {env} = setup();
  const health = await serve(new Request("https://gsa-perdiem.1102tools.com/health"), env);
  assert.deepEqual(await health.json(), {status: "ok", tools: 7, release_sha: "abc123", admission: {processing: 16, waiting: 200, total: 216, deadline_seconds: 55}});
  assert.equal((await serve(new Request("https://gsa-perdiem.1102tools.com/health", {method: "POST"}), env)).status, 405);
  const unreleased = await serve(new Request("https://gsa-perdiem.1102tools.com/health"), {...env, RELEASE_SHA: undefined});
  assert.equal(((await unreleased.json()) as any).release_sha, "development");
  const privacy = await serve(new Request("https://gsa-perdiem.1102tools.com/privacy"), env);
  assert.match(await privacy.text(), /privacy notice/);
  assert.equal((await serve(new Request("https://gsa-perdiem.1102tools.com/"), env)).status, 200);
  assert.equal((await serve(new Request("https://gsa-perdiem.1102tools.com/nope"), env)).status, 404);
  assert.equal((await serve(new Request("https://gsa-perdiem.1102tools.com/mcp"), env)).status, 405);
  assert.equal((await serve(post({jsonrpc: "2.0", id: 1, method: "ping"}, {Origin: "https://evil.example"}), env)).status, 403);
  assert.equal((await serve(post("{"), env)).status, 400);
  assert.equal((await serve(post([{jsonrpc: "2.0", id: 1, method: "ping"}]), env)).status, 400);
  assert.equal((await serve(post("x".repeat(70_000)), env)).status, 413);
  assert.equal((await serve(post({jsonrpc: "2.0", method: "notifications/initialized"}), env)).status, 202);
  const limited = {...env, REQUEST_LIMITER: {limit: async () => ({success: false})}};
  assert.equal((await serve(post({jsonrpc: "2.0", id: 1, method: "ping"}), limited)).status, 429);
  const tool = await serve(post({jsonrpc: "2.0", id: 4, method: "tools/call", params: {name: "lookup_zip_perdiem", arguments: {zip_code: "22201"}}}), limited);
  assert.equal(tool.status, 200);
  assert.equal(tool.headers.get(TURNED_AWAY_HEADER), "1");
  const turned = await tool.json() as any;
  assert.equal(turned.id, 4);
  assert.equal(turned.result.isError, true);
  assert.match(turned.result.content[0].text, /^You've reached the hosted GSA Per Diem limit of 120 calls per minute from your connection\. /);
});

test("tool results: indented text with Python floats, compact structuredContent on the wire", async () => {
  const {env, runtime} = setup();
  const response = await serve(post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "lookup_zip_perdiem", arguments: {zip_code: "02138"}}}), env, runtime);
  const raw = await response.text();
  assert.match(raw, /"mie_first_last_day":69\.0/, "floats keep .0 in structuredContent too");
  const result = JSON.parse(raw).result;
  assert.equal(result.isError, false);
  assert.equal(result.structuredContent.matched_city, "Boston / Cambridge");
  assert.match(result.content[0].text, /^\{\n  "zip_code": "02138",\n/);
  assert.match(result.content[0].text, /\n  "mie_first_last_day": 69\.0,\n/);
  assert.equal(result.structuredContent.source.kind, "bundled_gsa_files");
});

test("bundled lookups never call the GSA API or need the key", async () => {
  const seen: Seen[] = [];
  const {call} = setup({key: "", runtime: {fetch: gsa({}, seen)}});
  assert.equal((await call("lookup_zip_perdiem", {zip_code: "22201"})).structuredContent.status, "resolved");
  assert.equal((await call("lookup_state_rates", {state: "VA", fiscal_year: 2021})).structuredContent.nsa_count > 0, true);
  assert.equal(dumps((await call("get_mie_breakdown")).structuredContent.tiers[0].total), "68.0");
  assert.equal((await call("lookup_city_perdiem", {city: "Arlington", state: "VA", county: "Arlington"})).structuredContent.status, "resolved");
  assert.equal((await call("get_data_status")).structuredContent.live_lookup_access, "hosted_key_missing");
  // Census places McLean in one rate area, so it no longer needs GSA.
  const mclean = (await call("lookup_city_perdiem", {city: "McLean", state: "VA"})).structuredContent;
  assert.equal(mclean.status, "resolved");
  assert.equal(mclean.source.kind === "gsa_per_diem_api", false);
  const city = await call("lookup_city_perdiem", {city: "Zzyzx Springs", state: "VA"});
  assert.equal(city.isError, true);
  assert.match(city.content[0].text, /service credential is not configured/);
  assert.equal(seen.length, 0);
});

test("live lookups send the key only in X-Api-Key, cache for a day, and never echo the key", async () => {
  const seen: Seen[] = [];
  const cache = new MemoryCache();
  const city = CITY("Echo Town", [rate(`Echo ${KEY}`, `county ${encodeURIComponent(KEY)}`, 74, 150)]);
  const {call} = setup({runtime: {fetch: gsa({[city.path]: {body: city.body}}, seen), cache}});
  const first = await call("lookup_city_perdiem", {city: "Echo Town", state: "VA"});
  const second = await call("lookup_city_perdiem", {city: "Echo  Town", state: "VA"});
  assert.equal(seen.length, 1, "second call answered from the cache");
  assert.equal(seen[0].url.includes(encodeURIComponent(KEY)) || seen[0].url.includes(KEY), false);
  assert.equal(seen[0].headers.get("x-api-key"), KEY);
  assert.equal(seen[0].headers.get("user-agent"), USER_AGENT);
  assert.equal(first.content[0].text, second.content[0].text);
  for (const text of [first.content[0].text, ...cache.entries.values(), ...cache.entries.keys()]) {
    assert.equal(text.includes(KEY) || text.includes(encodeURIComponent(KEY)), false);
  }
  assert.match(first.content[0].text, /Echo \[REDACTED\]/);
});

test("a failing cache never fails a lookup", async () => {
  const broken: CacheLike = {match: async () => { throw new Error("cache down"); }, put: async () => { throw new Error("cache down"); }};
  const city = CITY("Boise", [rate("Boise", "Ada", 86, 150)]);
  const {call} = setup({runtime: {cache: broken, fetch: gsa({[city.path]: {body: city.body}})}});
  const result = await call("lookup_city_perdiem", {city: "Boise", state: "VA"});
  assert.equal(result.isError, false);
  assert.equal(result.structuredContent.match_type, "exact");
});

test("upstream errors are redacted and reported as tool errors", async () => {
  const path = CITY("Broken", []).path;
  const {call} = setup({runtime: {fetch: gsa({[path]: {status: 500, body: `oops ${KEY}`, headers: {"content-type": "text/plain"}}})}});
  const result = await call("lookup_city_perdiem", {city: "Broken", state: "VA"});
  assert.equal(result.isError, true);
  assert.equal(result.content[0].text.includes(KEY), false);
  assert.equal(result.content[0].text, "Error executing tool lookup_city_perdiem: The government's GSA Per Diem API isn't responding right now (error 500). This is on the government's side; try again in a few minutes.");
});

test("a garbled or unreachable GSA API gets the plain government message, without its text", async () => {
  const garbled = CITY("Garbled", []).path;
  const {call} = setup({runtime: {fetch: gsa({[garbled]: {body: `<html>oops ${KEY}</html>`, headers: {"content-type": "text/html"}}})}});
  assert.equal((await call("lookup_city_perdiem", {city: "Garbled", state: "VA"})).content[0].text,
    "Error executing tool lookup_city_perdiem: The government's GSA Per Diem API isn't responding right now (sent an unreadable response). This is on the government's side; try again in a few minutes.");
  const refused = (async () => { throw new TypeError(`connect ECONNREFUSED ${KEY}`); }) as typeof fetch;
  const {call: down} = setup({runtime: {fetch: refused}});
  assert.equal((await down("lookup_city_perdiem", {city: "Boise", state: "VA"})).content[0].text,
    "Error executing tool lookup_city_perdiem: The government's GSA Per Diem API isn't responding right now (could not connect). This is on the government's side; try again in a few minutes.");
  const slow = (async () => { throw new DOMException("timed out", "TimeoutError"); }) as typeof fetch;
  const {call: late} = setup({runtime: {fetch: slow}});
  assert.match((await late("lookup_city_perdiem", {city: "Boise", state: "VA"})).content[0].text, /isn't responding right now \(timed out\)\./);
});

test("pacing spaces upstream starts across isolates and honors Retry-After", async () => {
  const db = d1(new DatabaseSync(DB_FILE));
  setup({db});
  let now = 1_000_000_000_000;
  const waits: number[] = [];
  const responses: Record<string, any> = {
    a: {body: {}}, b: {body: {}},
    limited: {status: 429, body: "{}", headers: {"retry-after": "30", "x-ratelimit-remaining": "0"}},
    "limited-silent": {status: 429, body: "{}"},
    "limited-long": {status: 429, body: "{}", headers: {"retry-after": "150"}},
    c: {body: {}},
  };
  const pacer = createPacer();
  const make = () => new Upstream({
    db, key: KEY, pacer, fetch: gsa(responses), clock: () => now, sleep: async ms => { waits.push(ms); now += ms; },
  });
  await make().get("a");
  await make().get("b");
  assert.deepEqual(waits.map(Math.round), [600], "a second isolate waits out the 0.6 s spacing");
  await assert.rejects(make().get("limited"), {message: "The government's GSA Per Diem API is limiting requests right now. This is on the government's side. Try again in about 1 minute."});
  waits.length = 0;
  await make().get("c");
  assert.ok(waits[0] > 29_000 && waits[0] <= 30_001, `waited ${waits[0]} ms for the provider cooldown`);
  await assert.rejects(make().get("limited-silent"), {message: "The government's GSA Per Diem API is limiting requests right now. This is on the government's side. Wait a few minutes before trying again."});
  await assert.rejects(make().get("limited-long"), {message: "The government's GSA Per Diem API is limiting requests right now. This is on the government's side. Try again in about 3 minutes."});
});

const BUSY = "The hosted GSA Per Diem server is busy right now. Wait 60 seconds, then try again. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted";

test("a wait beyond the deadline gets the readable busy answer", async () => {
  const db = d1(new DatabaseSync(DB_FILE));
  const now = Date.now();
  const path = CITY("Boise", []).path;
  const {env} = setup({db});
  const pacer = createPacer();
  pacer.nextStart = now / 1000 + MAX_SLOT_WAIT + 5;
  const response = await serve(post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "lookup_city_perdiem", arguments: {city: "Boise", state: "VA"}}}), env,
    {now: () => TODAY, cache: null, fetch: gsa({[path]: {body: {}}}), upstream: {pacer}});
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("Retry-After"), "60");
  assert.deepEqual(await response.json(), {jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: BUSY}], isError: true}});
});

test("provider cooldown beyond maxWait surfaces limitedMessage and does not burn hourly quota", async () => {
  const db = d1(new DatabaseSync(DB_FILE));
  setup({db});
  let now = 1_000_000_000_000;
  const pacer = createPacer();
  pacer.cooldownUntil = now / 1000 + MAX_SLOT_WAIT + 30;
  const up = new Upstream({db, key: KEY, pacer, fetch: gsa({a: {body: {}}}), clock: () => now, hourlyCap: 1});
  await assert.rejects(
    up.get("a"),
    {message: "The government's GSA Per Diem API is limiting requests right now. This is on the government's side. Try again in about 2 minutes."},
  );
  assert.equal(pacer.calls.size, 0, "cooldown rejection must not burn an hourly slot");
  // Advance past cooldown; the single hourly slot is still intact.
  now += (MAX_SLOT_WAIT + 35) * 1000;
  assert.deepEqual(await up.get("a"), {});
});

test("a request still running at the deadline gets the busy answer", async () => {
  const {env} = setup();
  const hang = (() => new Promise<Response>(() => {})) as typeof fetch;
  const response = await serve(post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "lookup_city_perdiem", arguments: {city: "Boise", state: "VA"}}}), env,
    {now: () => TODAY, cache: null, fetch: hang, upstream: {interval: 0}, deadlineMs: 50});
  assert.equal(response.status, 200);
  assert.equal((await response.json() as any).result.content[0].text, BUSY);
  assert.equal(REQUEST_DEADLINE_MS, 55_000);
});

test("the hourly budget is enforced across isolates via D1", async () => {
  const db = d1(new DatabaseSync(DB_FILE));
  setup({db});
  const make = () => new Upstream({db, key: KEY, pacer: createPacer(), fetch: gsa({a: {body: {}}, b: {body: {}}, c: {body: {}}}), interval: 0, hourlyCap: 2});
  await make().get("a");
  await make().get("b");
  await assert.rejects(make().get("c"), {message: "The hosted GSA Per Diem server has used its shared hourly budget of 2 calls. Try again in about 60 minutes. For no shared limit, install it locally: https://1102tools.com/#local-or-hosted"});
});

test("without a loaded release every tool reports the data as temporarily unavailable", async () => {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(schema);
  const {call} = setup({db: d1(sqlite)});
  for (const [name, args] of [["get_data_status", {}], ["lookup_zip_perdiem", {zip_code: "22201"}], ["lookup_city_perdiem", {city: "A", state: "VA"}]] as const) {
    const result = await call(name, args);
    assert.equal(result.isError, true);
    assert.equal(result.content[0].text, `Error executing tool ${name}: GSA Per Diem data is temporarily unavailable. Try again in a minute.`);
  }
});

test("a D1 hiccup is retried once quietly; a second failure logs one category", async () => {
  const logged: string[] = [];
  const original = console.log;
  console.log = (line: string) => logged.push(line);
  try {
    const real = d1(new DatabaseSync(DB_FILE));
    let failures = 1;
    const flaky = {...real, prepare: (sql: string) => { if (failures-- > 0) throw new Error("D1_ERROR: Network connection lost."); return real.prepare(sql); }};
    const {call} = setup({db: flaky as any});
    const result = await call("lookup_zip_perdiem", {zip_code: "22201"});
    assert.equal(result.isError, false, result.content[0].text);
    assert.equal(logged.length, 0);
    let attempts = 0;
    const broken = {...real, prepare: () => { attempts++; throw new Error("D1_ERROR: secret 22201"); }};
    const {call: fail} = setup({db: broken as any});
    assert.equal((await fail("lookup_zip_perdiem", {zip_code: "22201"})).content[0].text,
      "Error executing tool lookup_zip_perdiem: GSA Per Diem data is temporarily unavailable. Try again in a minute.");
    assert.equal(attempts, 2);
    assert.deepEqual(logged.map(line => JSON.parse(line)), [{event: "tool_failed", tool: "lookup_zip_perdiem", reason: "d1"}]);
    // No release loaded: DataUnavailable keeps its meaning and is not retried.
    logged.length = 0;
    attempts = 0;
    const unloaded = {...real, prepare: () => { attempts++; throw new DataUnavailable("GSA per diem data has not been loaded."); }};
    const {call: none} = setup({db: unloaded as any});
    assert.match((await none("lookup_zip_perdiem", {zip_code: "22201"})).content[0].text, /temporarily unavailable\. Try again in a minute\.$/);
    assert.equal(attempts, 1, "no retry");
    assert.deepEqual(logged.map(line => JSON.parse(line).reason), ["data_unavailable"]);
  } finally {
    console.log = original;
  }
});

test("D1 work per call stays small", async () => {
  const {db, call} = setup();
  const count = async (name: string, args: Record<string, unknown>) => {
    const before = db.reads;
    await call(name, args);
    return db.reads - before;
  };
  assert.ok(await count("lookup_zip_perdiem", {zip_code: "22201"}) <= 2);
  assert.ok(await count("lookup_state_rates", {state: "VA"}) <= 1);
  assert.ok(await count("lookup_city_perdiem", {city: "Cambridge", state: "MA", county: "Middlesex"}) <= 3);
  const rows = db.sqlite.prepare("SELECT length(data) AS n FROM years").all() as {n: number}[];
  assert.ok(rows.every(r => r.n < 100_000), "one year row stays far below D1's 2 MB row limit");
});

test("argument errors carry pydantic's text", async () => {
  const {call} = setup();
  const result = await call("lookup_zip_perdiem", {zip_code: "22201", fiscal_year: "x".repeat(60), extra: 1});
  assert.equal(result.content[0].text, [
    "Error executing tool lookup_zip_perdiem: 2 validation errors for lookup_zip_perdiemArguments",
    "fiscal_year",
    "  Input should be a valid integer, unable to parse string as an integer [type=int_parsing, input_value='xxxxxxxxxxxxxxxxxxxxxxxx...xxxxxxxxxxxxxxxxxxxxxxx', input_type=str]",
    "    For further information visit https://errors.pydantic.dev/2.13/v/int_parsing",
    "extra",
    "  Extra inputs are not permitted [type=extra_forbidden, input_value=1, input_type=int]",
    "    For further information visit https://errors.pydantic.dev/2.13/v/extra_forbidden",
  ].join("\n"));
  const unknown = await call("nope");
  assert.deepEqual(unknown, {content: [{type: "text", text: "Unknown tool: nope"}], isError: true});
});

test("Python number and text helpers", () => {
  assert.equal(round2(0.125).value, 0.12);
  assert.equal(round2(0.375).value, 0.38);
  assert.equal(round2(2.675).value, 2.67, "2.675 is below the tie in binary");
  assert.equal(round2(51.0).value, 51);
  assert.equal(dumps({a: float(51), b: float(1e16), c: float(1e-5), d: [], e: {}}), '{\n  "a": 51.0,\n  "b": 1e+16,\n  "c": 0.00001,\n  "d": [],\n  "e": {}\n}');
  assert.equal(repr(["it's", 'say "x"', "tab\t", 1.5, float(2), null, true]), `["it's", 'say "x"', 'tab\\t', 1.5, 2.0, None, True]`);
  assert.equal(repr(float(1e-5)), "1e-05");
  const parsed = loads('{"a": 1.0, "b": 2, "c": 99999999999999999999}', {bigints: true});
  assert.equal(dumps(parsed, null), '{"a":1.0,"b":2,"c":99999999999999999999}');
});

// P2-1 (content test 2026-10-10): real GSA responses captured 2026-10-10.
// GSA did not recognize Milton, OH and returned every Ohio rate area; "milton"
// is inside "Hamilton" but is not that rate area.
const REAL_CITY = (file: string) => readFileSync(`${ROOT}servers/gsa-perdiem-mcp/tests/fixtures/gsa_city/${file}`, "utf8");

test("a town whose name is inside an NSA name does not get that NSA's rate", async () => {
  const {call} = setup({runtime: {fetch: gsa({
    "city/Milton/state/OH/year/2027": {body: REAL_CITY("city_Milton_state_OH_year_2027.json")},
    "city/Gardiner/state/MT/year/2027": {body: REAL_CITY("city_Gardiner_state_MT_year_2027.json")},
  })}});
  // Census and GSA's county definitions now answer both without GSA's city
  // lookup: Milton's counties are outside every Ohio rate area (the Standard
  // Rate the old "unresolved" answer suggested), and Gardiner is in Park County.
  const milton = (await call("lookup_city_perdiem", {city: "Milton", state: "OH", fiscal_year: 2027})).structuredContent;
  assert.equal(milton.status, "resolved");
  assert.equal(milton.match_type, "standard_local");
  assert.equal(milton.matched_city, "Standard Rate");
  assert.equal(milton.lodging_range, "$113/night");
  assert.equal(milton.mie_daily, 68);
  const row = (await call("compare_locations", {locations: [{city: "Milton", state: "OH"}], fiscal_year: 2027})).structuredContent.locations[0];
  assert.equal(row.status, "resolved");
  const gardiner = (await call("lookup_city_perdiem", {city: "Gardiner", state: "MT", fiscal_year: 2027})).structuredContent;
  assert.equal(gardiner.matched_city, "Big Sky / West Yellowstone/Gardiner");
  assert.equal(gardiner.match_type, "census_local");
});

test("composite names match whole slash-separated parts only", async () => {
  const cases: [string, string, boolean][] = [
    ["Milton", "Hamilton", false],
    ["Overland", "Kansas City / Overland Park", false],
    ["Park", "Kansas City / Overland Park", false],
    ["Fayette", "Lafayette / West Lafayette", false],
    ["Anton", "San Antonio", false],
    ["Columbia", "District of Columbia", false],
    ["Bedford", "Plymouth / Taunton / New Bedford", false],
    ["Overland Park", "Kansas City / Overland Park", true],
    ["west  lafayette", "Lafayette / West Lafayette", true],
    ["St Petersburg", "Tampa / St. Petersburg", true],
    ["Whitefish", "Kalispell/Whitefish", true],
  ];
  for (const [query, name, match] of cases) {
    const path = `city/${encodeURIComponent(query.replace(/\s+/g, " "))}/state/WY/year/2027`;
    const body = {rates: [{rate: [rate(name, "Somewhere", 80, 150)], state: "WY", year: 2027}]};
    const {call} = setup({runtime: {fetch: gsa({[path]: {body}})}});
    const out = (await call("lookup_city_perdiem", {city: query, state: "WY", fiscal_year: 2027})).structuredContent;
    assert.equal(out.match_type === "composite", match, `${query} vs ${name}: ${out.status} ${out.match_type}`);
  }
});

test("a ZIP answer chosen by county keeps the supplied county (P3-4)", async () => {
  // GSA's FY2027 ZIP file lists 20120 under Fairfax County, VA (District of Columbia) and Loudoun County, VA.
  const {call} = setup();
  const out = (await call("lookup_zip_perdiem", {zip_code: "20120", county: "Fairfax", fiscal_year: 2027})).structuredContent;
  assert.equal(out.status, "resolved");
  assert.equal(out.matched_city, "District of Columbia");
  assert.equal(out.county_supplied, "Fairfax");
  assert.notEqual(out.county, "Fairfax");
  assert.match(out.county, /Fairfax/);
});

test("trip estimates say every night uses one month, flag long stays, and cite the current FTR section (P3-1, P3-6)", async () => {
  const {call} = setup();
  const sf = (await call("estimate_travel_cost", {city: "San Francisco", state: "CA", county: "San Francisco", num_nights: 4, travel_month: "Sep", fiscal_year: 2026})).structuredContent;
  assert.equal(sf.rate_month, "Sep");
  assert.match(sf.rate_month_note, /All 4 nights.*each month/);
  const one = (await call("estimate_travel_cost", {city: "San Francisco", state: "CA", county: "San Francisco", num_nights: 1, travel_month: "Sep", fiscal_year: 2026})).structuredContent;
  assert.equal(one.rate_month_note, undefined);
  const long = (await call("estimate_travel_cost", {city: "San Antonio", state: "TX", county: "Bexar", num_nights: 30, fiscal_year: 2027})).structuredContent;
  assert.equal(long.travel_days, 31);
  assert.match(long.long_term_note, /301-11\.22/);
  const short = (await call("estimate_travel_cost", {city: "San Antonio", state: "TX", county: "Bexar", num_nights: 29, fiscal_year: 2027})).structuredContent;
  assert.equal(short.long_term_note, undefined);
  const tools: {name: string; description: string}[] = JSON.parse(readFileSync(new URL("../tools-contract.json", import.meta.url), "utf8"));
  const description = tools.find(t => t.name === "estimate_travel_cost")?.description ?? "";
  assert.match(description, /301-11\.20\b/);
  assert.doesNotMatch(description, /301-11\.101/);
});

test("the M&IE table explains why its file is named FY 2025 (P3-5)", async () => {
  const {call} = setup();
  const fy2027 = (await call("get_mie_breakdown", {fiscal_year: 2027})).structuredContent;
  assert.equal(fy2027.source.mie_file_covers, "FY2025-present");
  assert.match(fy2027.mie_note, /FY2025.*FY2027/);
  assert.equal((await call("get_mie_breakdown", {fiscal_year: 2025})).structuredContent.mie_note, undefined);
});

test("state lists show season months for seasonal areas (P3-2)", async () => {
  // GSA FY2027 rate file: Virginia Beach $129 Oct-May, $212 Jun-Aug, $129 Sep; Richmond is flat.
  const {call} = setup();
  const rows = JSON.parse((await call("lookup_state_rates", {state: "VA", fiscal_year: 2027})).content[0].text).rates;
  const vb = rows.find((r: any) => r.city === "Virginia Beach").lodging_by_month;
  assert.deepEqual([vb.Oct, vb.May, vb.Jun, vb.Jul, vb.Aug, vb.Sep], [129, 129, 212, 212, 212, 129]);
  const richmond = rows.find((r: any) => r.city === "Richmond");
  assert.equal(richmond.seasonal, false);
  assert.equal(richmond.lodging_by_month, undefined);
});

test("White Sands valid accented/plain county completes lookup, ZIP, estimate and comparison", async () => {
  const {call} = setup();
  for (const county of ["Doña Ana", "Dona Ana", "Doña Ana County", "Dona Ana County"]) {
    const args = {city: "White Sands Missile Range", state: "NM", county, fiscal_year: 2027};
    const lookup = (await call("lookup_city_perdiem", args)).structuredContent;
    assert.equal(lookup.status, "resolved");
    assert.equal(lookup.is_standard_rate, true);
    assert.equal(lookup.mie_daily, 68);
    const trip = (await call("estimate_travel_cost", {...args, num_nights: 2, travel_month: "May"})).structuredContent;
    assert.equal(trip.lodging_total, 226);
    assert.equal(trip.mie_total.value, 170);
    assert.equal(trip.grand_total.value, 396);
    const zip = (await call("lookup_zip_perdiem", {zip_code: "88002", county, fiscal_year: 2027})).structuredContent;
    assert.equal(zip.status, "resolved");
    assert.equal(zip.mie_daily, 68);
    const comparison = (await call("compare_locations", {locations: [{city: args.city, state: args.state, county}], fiscal_year: 2027})).structuredContent;
    assert.equal(comparison.locations[0].status, "resolved");
    assert.equal(comparison.locations[0].max_daily_total, 181);
  }
});

// ---------- Silent-Error Audit Regression Tests (2026-12-14) ----------

test("Snapshot.year(fy) evicts rejected Promise so D1 retry succeeds on non-ZIP tools", async () => {
  const real = d1(new DatabaseSync(DB_FILE));
  for (const [tool, args] of [
    ["lookup_state_rates", {state: "VA", fiscal_year: 2027}],
    ["lookup_city_perdiem", {city: "Arlington", state: "VA", fiscal_year: 2027}],
  ] as const) {
    let failures = 1;
    const flaky = {
      ...real,
      batch: async (stmts: any[]) => {
        if (failures-- > 0) throw new Error("D1_ERROR: transient hiccup");
        return real.batch(stmts);
      },
    };
    const {call} = setup({db: flaky as any});
    const result = await call(tool, args);
    assert.equal(result.isError, false, `${tool} should recover on D1 retry: ${result.content[0].text}`);
  }
});

test("YEAR_CACHE async eviction race holds YearData locally and never caches null", async () => {
  clearYearCache();
  const real = d1(new DatabaseSync(DB_FILE));
  // Prime YEAR_CACHE with FY2027.
  const primed = setup({db: real});
  assert.equal((await primed.call("lookup_state_rates", {state: "VA", fiscal_year: 2027})).isError, false);
  // Evict YEAR_CACHE while db.batch is in flight (D1 returns data=NULL for cachedPart).
  let evicted = false;
  const racing = {
    ...real,
    batch: async (stmts: any[]) => {
      if (!evicted) {
        evicted = true;
        clearYearCache();
      }
      return real.batch(stmts);
    },
  };
  const {call} = setup({db: racing as any});
  const first = await call("lookup_state_rates", {state: "VA", fiscal_year: 2027});
  assert.equal(first.isError, false, first.content[0].text);
  // Isolate cache must remain healthy for subsequent requests.
  const second = await primed.call("lookup_state_rates", {state: "VA", fiscal_year: 2027});
  assert.equal(second.isError, false, second.content[0].text);
});

test("withEdgeCache isolates modern vs legacy variants, enforces modern validation, and skips compare_locations errors", async () => {
  const edgeCache = new MemoryCache();
  const {env} = setup();
  const modernHeaders = (method: string, name?: string) => ({
    "Content-Type": "application/json",
    Accept: "application/json",
    "MCP-Protocol-Version": MODERN_VERSION,
    "MCP-Method": method,
    ...(name ? {"MCP-Name": name} : {}),
  });
  const modernBody = (name: string, args: Record<string, unknown>) => JSON.stringify({
    jsonrpc: "2.0",
    id: 1,
    method: "tools/call",
    params: {
      name,
      arguments: args,
      _meta: {
        "io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
        "io.modelcontextprotocol/clientCapabilities": {},
      },
    },
  });
  const legacyReq = post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "lookup_zip_perdiem", arguments: {zip_code: "22201", fiscal_year: 2027}}});
  const modernReq = () => new Request("https://gsa-perdiem.1102tools.com/mcp", {
    method: "POST",
    headers: modernHeaders("tools/call", "lookup_zip_perdiem"),
    body: modernBody("lookup_zip_perdiem", {zip_code: "22201", fiscal_year: 2027}),
  });

  // Prime legacy cache, then verify modern request misses legacy entry and returns modern shape.
  const r1 = await serve(legacyReq, env, {now: () => TODAY, edgeCache});
  assert.equal(r1.headers.get("X-1102tools-Cache"), "miss");
  const r2 = await serve(modernReq(), env, {now: () => TODAY, edgeCache});
  assert.equal(r2.headers.get("X-1102tools-Cache"), "miss");
  const r2Json: any = await r2.json();
  assert.equal(r2Json.result.resultType, "complete");
  assert.ok(r2Json.result._meta?.["io.modelcontextprotocol/serverInfo"]);

  // Second modern request hits modern edge cache.
  const r3 = await serve(modernReq(), env, {now: () => TODAY, edgeCache});
  assert.equal(r3.headers.get("X-1102tools-Cache"), "hit");

  // Invalid modern request (missing Accept: application/json) must NOT hit edge cache.
  const badAccept = new Request("https://gsa-perdiem.1102tools.com/mcp", {
    method: "POST",
    headers: {"Content-Type": "application/json", "MCP-Protocol-Version": MODERN_VERSION, "MCP-Method": "tools/call", "MCP-Name": "lookup_zip_perdiem"},
    body: modernBody("lookup_zip_perdiem", {zip_code: "22201", fiscal_year: 2027}),
  });
  assert.equal((await serve(badAccept, env, {now: () => TODAY, edgeCache})).status, 406);

  // compare_locations with per-row error sets X-1102tools-No-Edge-Cache: 1 and is not cached.
  const cmpBody = {jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "compare_locations", arguments: {locations: [{city: "Boise", state: "VA"}], fiscal_year: 2027}}};
  const failFetch = gsa({[CITY("Boise", []).path]: {status: 500, body: "boom"}});
  const c1 = await serve(post(cmpBody), env, {now: () => TODAY, edgeCache, fetch: failFetch});
  assert.equal(c1.headers.get("X-1102tools-No-Edge-Cache"), "1");
  assert.equal(c1.headers.get("X-1102tools-Cache"), "miss");
  const c2 = await serve(post(cmpBody), env, {now: () => TODAY, edgeCache, fetch: failFetch});
  assert.equal(c2.headers.get("X-1102tools-Cache"), "miss", "per-row error must not be served from edge cache");
});

test("modern.ts (2026-07-28): rejects completion/complete, returns INVALID_PARAMS for prompts/get, and rejects lone surrogates", async () => {
  const {env} = setup();
  const modernPost = (method: string, params: Record<string, unknown>, name?: string) => new Request("https://gsa-perdiem.1102tools.com/mcp", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "application/json",
      "MCP-Protocol-Version": MODERN_VERSION,
      "MCP-Method": method,
      ...(name ? {"MCP-Name": name} : {}),
    },
    body: JSON.stringify({
      jsonrpc: "2.0",
      id: 1,
      method,
      params: {
        ...params,
        _meta: {
          "io.modelcontextprotocol/protocolVersion": MODERN_VERSION,
          "io.modelcontextprotocol/clientCapabilities": {},
        },
      },
    }),
  });

  const comp = await serve(modernPost("completion/complete", {ref: {}, argument: {}}), env, {now: () => TODAY, cache: null});
  assert.equal(comp.status, 404);
  assert.equal((await comp.json() as any).error.code, -32601);

  const prompt = await serve(modernPost("prompts/get", {name: "nope"}, "nope"), env, {now: () => TODAY, cache: null});
  assert.equal(prompt.status, 400);
  const promptJson: any = await prompt.json();
  assert.equal(promptJson.error.code, -32602);
  assert.match(promptJson.error.message, /Unknown prompt: nope/);

  const surrogate = new Request("https://gsa-perdiem.1102tools.com/mcp", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "application/json",
      "MCP-Protocol-Version": MODERN_VERSION,
      "MCP-Method": "tools/call",
      "MCP-Name": "lookup_city_perdiem",
    },
    body: '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"lookup_city_perdiem","arguments":{"city":"\\ud800","state":"VA"},"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}',
  });
  const surRes = await serve(surrogate, env, {now: () => TODAY, cache: null});
  assert.equal(surRes.status, 400);
  assert.equal((await surRes.json() as any).error.code, -32700);
});

test("county validation rejects towns/cities and contradictory city-county pairs, fixes multi-state ZIP S collision and carve-out ZIPs", async () => {
  const {call} = setup();
  // #6: Towns/cities are not counties.
  assert.equal((await call("lookup_city_perdiem", {city: "Chester", state: "MA", fiscal_year: 2027, county: "Chester"})).structuredContent.status, "invalid_county");
  assert.equal((await call("lookup_city_perdiem", {city: "McLean", state: "VA", fiscal_year: 2027, county: "McLean"})).structuredContent.status, "invalid_county");
  assert.equal((await call("lookup_zip_perdiem", {zip_code: "01054", fiscal_year: 2027, county: "Boston"})).structuredContent.status, "invalid_county");

  // #7: Contradictory city vs county rejected outside place_map carve-outs.
  assert.equal((await call("lookup_city_perdiem", {city: "Dallas", state: "TX", fiscal_year: 2027, county: "Harris"})).structuredContent.status, "invalid_county");

  // #8: Cross-state Standard Rate "S" collision in multi-state ZIPs.
  const vestal = (await call("lookup_zip_perdiem", {zip_code: "13850", fiscal_year: 2027, county: "Allegany"})).structuredContent;
  assert.match(vestal.error, /No rate area for this ZIP matches the supplied county/);

  // #9: Sub-county carve-out ZIPs accept their true county.
  const cambridge = (await call("lookup_zip_perdiem", {zip_code: "02138", fiscal_year: 2027, county: "Middlesex"})).structuredContent;
  assert.equal(cambridge.status, "resolved");
  assert.equal(cambridge.matched_city, "Boston / Cambridge");
  const santaMonica = (await call("lookup_zip_perdiem", {zip_code: "90401", fiscal_year: 2027, county: "Los Angeles"})).structuredContent;
  assert.equal(santaMonica.status, "resolved");
  assert.equal(santaMonica.matched_city, "Santa Monica");
  const hershey = (await call("lookup_zip_perdiem", {zip_code: "17033", fiscal_year: 2027, county: "Dauphin"})).structuredContent;
  assert.equal(hershey.status, "resolved");
  assert.equal(hershey.matched_city, "Hershey");
});

test("unbundled county normalization, compare_locations unknown keys / full error / inf safeInt, and M&IE fallback", async () => {
  // #10: Unbundled county normalization & non-empty cq guard.
  const zip2020 = "zip/22030/year/2020";
  const mie2020 = "conus/mie/2020";
  const city2020 = "city/Las%20Cruces/state/NM/year/2020";
  const {call} = setup({
    runtime: {
      fetch: gsa({
        [zip2020]: {
          body: {
            rates: [{
              rate: [{
                city: "District of Columbia",
                county: "Fairfax County",
                meals: 76,
                months: {month: [{short: "Jan", value: 250}]},
              }],
            }],
          },
        },
        [city2020]: {
          body: {
            rates: [{
              rate: [{
                city: "Las Cruces",
                county: "Doña Ana",
                meals: 60,
                months: {month: [{short: "Jan", value: "inf"}]},
              }],
            }],
          },
        },
        [mie2020]: {
          body: [{total: 0}, {total: 68, FirstLastDay: ""}, {total: 80, FirstLastDay: "null"}],
        },
      }),
    },
  });

  // Punctuation-only county must not match all candidates on unbundled years.
  const dotZip = (await call("lookup_zip_perdiem", {zip_code: "22030", fiscal_year: 2020, county: "."})).structuredContent;
  assert.match(dotZip.error, /No rate area for this ZIP matches/);
  const fairfaxZip = (await call("lookup_zip_perdiem", {zip_code: "22030", fiscal_year: 2020, county: "Fairfax County"})).structuredContent;
  assert.equal(fairfaxZip.status, "resolved");
  assert.equal(fairfaxZip.matched_city, "District of Columbia");

  // Accent-folded county + "inf" in lodging value handled without OverflowError crash.
  const lasCruces = (await call("lookup_city_perdiem", {city: "Las Cruces", state: "NM", fiscal_year: 2020, county: "Dona Ana County"})).structuredContent;
  assert.equal(lasCruces.status, "resolved");
  assert.equal(lasCruces.matched_city, "Las Cruces");

  // #12: compare_locations rejects unknown keys.
  const badKey = await call("compare_locations", {locations: [{city: "Austin", state: "TX", conty: "Travis"}], fiscal_year: 2027});
  assert.equal(badKey.isError, true);
  assert.match(badKey.content[0].text, /unknown key\(s\): conty/);

  // #13: get_mie_breakdown unbundled skips total <= 0 and computes 0.75 * total for blank/null FirstLastDay.
  const mie = (await call("get_mie_breakdown", {fiscal_year: 2020})).structuredContent;
  assert.equal(mie.tiers.length, 2);
  assert.equal(mie.tiers[0].first_last_day_75pct.value, 51);
  assert.equal(mie.tiers[1].first_last_day_75pct.value, 60);

  // Empty unbundled M&IE includes a note.
  const {call: callEmpty} = setup({runtime: {fetch: gsa({[mie2020]: {body: []}})}});
  const emptyMie = (await callEmpty("get_mie_breakdown", {fiscal_year: 2020})).structuredContent;
  assert.deepEqual(emptyMie.tiers, []);
  assert.match(emptyMie.note, /no M&IE breakdown data/);
});

test("PD-1: reserveHourly runs before waitForSlot and coordinates budget + 429 cooldown across isolates via D1", async () => {
  const db = d1(new DatabaseSync(DB_FILE));
  setup({db});
  let now = 1_700_000_000_000;
  const sleeps: number[] = [];
  const sleep = async (ms: number) => { sleeps.push(ms); now += ms; };
  // Separate createPacer() per call simulates separate Cloudflare Worker isolates.
  const isolate = (responses: Record<string, any>, hourlyCap = 2) => new Upstream({
    db, key: KEY, pacer: createPacer(), fetch: gsa(responses),
    clock: () => now, sleep, hourlyCap, interval: 0.6,
  });

  // Isolate 1 uses slot 1.
  await isolate({a: {body: {ok: 1}}}).get("a");
  // Isolate 2 uses slot 2 and sleeps 600ms due to D1-coordinated next_start.
  await isolate({b: {body: {ok: 2}}}).get("b");
  assert.equal(sleeps.length, 1);

  // Isolate 3 hits hourlyCap=2: reserveHourly rejects BEFORE waitForSlot, so no sleep and next_start is not advanced.
  const beforeNextStart = (db.sqlite.prepare("SELECT next_start FROM upstream_state WHERE id = 1").get() as any).next_start;
  sleeps.length = 0;
  await assert.rejects(isolate({c: {body: {ok: 3}}}).get("c"), /shared hourly budget of 2 calls/);
  assert.equal(sleeps.length, 0, "exhausted budget must reject before waiting for a pacing slot");
  const afterNextStart = (db.sqlite.prepare("SELECT next_start FROM upstream_state WHERE id = 1").get() as any).next_start;
  assert.equal(afterNextStart, beforeNextStart, "exhausted budget must not advance next_start");

  // 429 cooldown recorded by Isolate 1 is honored by Isolate 2 via D1.
  setup({db});
  await assert.rejects(
    isolate({lim: {status: 429, body: "{}", headers: {"retry-after": "120"}}}, 10).get("lim"),
    /Try again in about 2 minutes/,
  );
  await assert.rejects(
    isolate({after: {body: {ok: 1}}}, 10).get("after"),
    /Try again in about 2 minutes/,
  );
});

test("PD-3: /health returns 503 when the D1 release or D1 itself is missing/unavailable", async () => {
  const {env} = setup();
  // The copy still answers bundled years without the key; health says the GSA API can't be asked.
  const noKey = await serve(new Request("https://gsa-perdiem.1102tools.com/health"), {...env, PERDIEM_API_KEY: ""});
  assert.equal(noKey.status, 200);
  const noKeyBody = await noKey.json() as any;
  assert.equal(noKeyBody.status, "ok");
  assert.equal(noKeyBody.gsa_api, "missing_api_key");
  const withKey = await (await serve(new Request("https://gsa-perdiem.1102tools.com/health"), env)).json() as any;
  assert.equal(withKey.gsa_api, undefined);

  const emptySql = new DatabaseSync(":memory:");
  emptySql.exec(schema);
  const noRelease = await serve(new Request("https://gsa-perdiem.1102tools.com/health"), {...env, DB: d1(emptySql)});
  assert.equal(noRelease.status, 503);
  assert.equal((await noRelease.json() as any).reason, "no_active_release");

  const brokenStmt: any = {bind: () => brokenStmt, all: async () => { throw new Error("D1_ERROR"); }};
  const brokenDb = {
    prepare: () => brokenStmt,
    batch: async () => { throw new Error("D1_ERROR"); },
  };
  const d1Down = await serve(new Request("https://gsa-perdiem.1102tools.com/health"), {...env, DB: brokenDb});
  assert.equal(d1Down.status, 503);
  assert.equal((await d1Down.json() as any).reason, "d1_unavailable");
});

test("PD-4: withEdgeCache keys omitted fiscal_year on UTC date/FY and D1 release", async () => {
  const {db, env} = setup();
  const edgeCache = new MemoryCache();
  const req = () => post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "lookup_zip_perdiem", arguments: {zip_code: "22201"}}});

  // Sep 30, 2026 -> FY 2026
  const sep30 = await serve(req(), env, {now: () => new Date("2026-09-30T23:59:00Z"), edgeCache});
  assert.equal(sep30.headers.get("X-1102tools-Cache"), "miss");
  assert.equal((await sep30.json() as any).result.structuredContent.fiscal_year, 2026);

  // Same UTC day -> cache hit
  const sep30Hit = await serve(req(), env, {now: () => new Date("2026-09-30T23:59:30Z"), edgeCache});
  assert.equal(sep30Hit.headers.get("X-1102tools-Cache"), "hit");

  // Oct 1, 2026 -> FY 2027 rollover must miss edge cache and return FY 2027!
  const oct1 = await serve(req(), env, {now: () => new Date("2026-10-01T00:00:01Z"), edgeCache});
  assert.equal(oct1.headers.get("X-1102tools-Cache"), "miss");
  assert.equal((await oct1.json() as any).result.structuredContent.fiscal_year, 2027);

  // D1 release change must also bust edge cache.
  const origRelease = (db.sqlite.prepare("SELECT release FROM release WHERE id = 1").get() as any).release;
  try {
    db.sqlite.prepare("UPDATE release SET release = ? WHERE id = 1").run(`${origRelease}-v2`);
    const afterLoad = await serve(req(), env, {now: () => new Date("2026-10-01T00:05:00Z"), edgeCache});
    assert.equal(afterLoad.headers.get("X-1102tools-Cache"), "miss");
  } finally {
    db.sqlite.prepare("UPDATE release SET release = ? WHERE id = 1").run(origRelease);
  }
});

test("Polish: HEAD publicDocs and Allow: GET on /health 405", async () => {
  const {env} = setup();
  const headDoc = await serve(new Request("https://gsa-perdiem.1102tools.com/privacy", {method: "HEAD"}), env);
  assert.equal(headDoc.status, 200);
  assert.equal(await headDoc.text(), "");

  const health405 = await serve(new Request("https://gsa-perdiem.1102tools.com/health", {method: "POST"}), env);
  assert.equal(health405.status, 405);
  assert.equal(health405.headers.get("Allow"), "GET");
});

// ---------- origin server first, pure pass-through to the GSA API when it is down ----------

const untouchable = {
  withSession() { return untouchable; },
  prepare() { throw new Error("D1 must not be read"); },
  async batch() { throw new Error("D1 must not be read"); },
};
let originN = 0;
const originEnv = () => ({DB: untouchable, REQUEST_LIMITER: {limit: async () => ({success: true})}, PERDIEM_API_KEY: KEY,
  RELEASE_SHA: "abc123", ORIGIN_URL: `https://gsa-perdiem-origin-${++originN}.test`, ORIGIN_SECRET: "s3cret"}) as any;
const zipCall = (zip: string) => post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "lookup_zip_perdiem", arguments: {zip_code: zip, fiscal_year: 2027}}});

test("with the origin server up, every MCP POST is answered there", async () => {
  const realFetch = globalThis.fetch;
  const seen: string[] = [];
  globalThis.fetch = (async (url: string, init: RequestInit) => {
    seen.push(`${url} ${new Headers(init.headers).get("X-Origin-Auth")}`);
    return new Response('{"jsonrpc":"2.0","id":1,"result":{"content":[],"isError":false}}',
      {headers: {"Content-Type": "application/json", "X-1102tools-Release": "abc123"}});
  }) as typeof fetch;
  try {
    const gsaSeen: Seen[] = [];
    const res = await serve(zipCall("22201"), originEnv(), {now: () => TODAY, fetch: gsa({}, gsaSeen), upstream: {interval: 0}});
    assert.equal(res.headers.get("X-1102tools-Backend"), "origin");
    assert.equal(gsaSeen.length, 0);
    assert.deepEqual(seen.map(s => s.split(" ")[1]), ["s3cret"]);
    assert.ok(seen[0].endsWith("/mcp s3cret"));
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("via the origin server, /health needs the Worker's key only for the pass-through", async () => {
  const realFetch = globalThis.fetch;
  try {
    globalThis.fetch = (async () => new Response('{"status":"ok","tools":7,"release_sha":"abc123"}',
      {headers: {"Content-Type": "application/json", "X-1102tools-Release": "abc123"}})) as typeof fetch;
    const up = await serve(new Request("https://gsa-perdiem.1102tools.com/health"), {...originEnv(), PERDIEM_API_KEY: undefined});
    assert.equal(up.status, 200, "the origin server holds the key; the Worker's own is not needed");
    assert.equal((await up.json() as any).status, "ok");
    globalThis.fetch = (async () => { throw new TypeError("fetch failed"); }) as typeof fetch;
    const down = await serve(new Request("https://gsa-perdiem.1102tools.com/health"), {...originEnv(), PERDIEM_API_KEY: ""});
    assert.equal(down.status, 503, "the pass-through sends every lookup to the GSA API");
    assert.deepEqual(await down.json(), {status: "error", reason: "missing_api_key", mode: "pass_through"});
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("with the origin server down, the Worker passes every lookup to the GSA API and never reads D1", async () => {
  const realFetch = globalThis.fetch;
  globalThis.fetch = (async () => { throw new TypeError("fetch failed"); }) as typeof fetch;
  try {
    const gsaSeen: Seen[] = [];
    const zipRates = {body: [{rate: [rate("Arlington", "Arlington", 79, 276)], state: "VA", year: 2027}]};
    const runtime: Runtime = {now: () => TODAY, cache: null, fetch: gsa({"zip/22201/year/2027": zipRates}, gsaSeen), upstream: {interval: 0}};
    const env = originEnv();
    const res = await serve(zipCall("22201"), env, runtime);
    assert.equal(res.headers.get("X-1102tools-Backend"), "pass-through");
    const body = JSON.parse(await res.text());
    assert.equal(body.result.isError, false, body.result.content?.[0]?.text);
    assert.deepEqual(gsaSeen.map(s => s.url.slice(BASE_URL.length + 1)), ["zip/22201/year/2027"]);
    const status = JSON.parse(await (await serve(post({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "get_data_status", arguments: {}}}), env, runtime)).text());
    assert.deepEqual(status.result.structuredContent.bundled_fiscal_years, []);
    const health = await serve(new Request("https://gsa-perdiem.1102tools.com/health"), env, runtime);
    assert.equal(JSON.parse(await health.text()).mode, "pass_through");
  } finally {
    globalThis.fetch = realFetch;
  }
});

test("the origin server's own code answers bundled years from its SQLite copy", async () => {
  const {sqliteD1, MemoryCache: OriginCache} = await import("../../shared/origin-node.ts");
  const sqlite = new DatabaseSync(DB_FILE, {readOnly: true});
  const gsaSeen: Seen[] = [];
  const env = {DB: sqliteD1(() => sqlite), REQUEST_LIMITER: {limit: async () => ({success: true})}, PERDIEM_API_KEY: KEY, RELEASE_SHA: "abc123"} as any;
  const res = await serve(zipCall("22201"), env, {now: () => TODAY, cache: new OriginCache(1 << 20) as any, fetch: gsa({}, gsaSeen), upstream: {db: undefined, interval: 0}});
  assert.equal(res.headers.get("X-1102tools-Backend"), "d1");
  const body = JSON.parse(await res.text());
  assert.equal(body.result.isError, false);
  assert.equal(gsaSeen.length, 0, "a bundled year never calls the GSA API");
});
