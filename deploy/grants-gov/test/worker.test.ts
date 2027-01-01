// The HTTP edge of src/worker.ts over the hand-made database: both protocol
// eras, health, limits, the edge cache and the public pages.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {after, before, mock, test} from "node:test";
import {EDGE_TTL_HEADER, TURNED_AWAY_HEADER} from "../../shared/edge.ts";
import {dumps} from "../src/pyjson.ts";
import {publicDocs} from "../src/public-docs.ts";
import {TOOLS} from "../src/tools.ts";
import worker, {handleMessage} from "../src/worker.ts";
import {d1} from "./d1.ts";
import {NOON, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());

const URL_BASE = "https://grants-gov.1102tools.com";
const read = (path: string) => readFileSync(new URL(path, import.meta.url), "utf8");
const VERSION = JSON.parse(read("../package.json")).version;
const ADMISSION = {processing: 16, waiting: 200, total: 216, deadline_seconds: 55};
const db = d1(buildDatabase());
const env = (allow = true, DB: unknown = db) => ({DB, REQUEST_LIMITER: {limit: async () => ({success: allow})}, RELEASE_SHA: "abc123"}) as any;
const post = (body: unknown, headers: Record<string, string> = {}) => new Request(`${URL_BASE}/mcp`, {method: "POST",
  headers: {"Content-Type": "application/json", Accept: "application/json, text/event-stream", ...headers}, body: typeof body === "string" ? body : JSON.stringify(body)});
const toolCall = (name = "search_grants", args: Record<string, unknown> = {keywords: "cancer"}, headers = {}) =>
  post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}}, headers);
const META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}};
const modern = (method: string, params: Record<string, unknown> = {}, headers: Record<string, string> = {}) =>
  post({jsonrpc: "2.0", id: 7, method, params: {...params, _meta: META}},
    {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": method, ...(typeof params.name === "string" ? {"Mcp-Name": params.name} : {}), ...headers});

test("tools/list is the reviewed contract, verbatim, in both eras", async () => {
  const contract = JSON.parse(read("../tools-contract.json"));
  assert.deepEqual(contract.map((t: any) => t.name), ["get_data_status", "get_grant", "search_attachments", "search_grants", "summarize_grants"]);
  const list = await (await worker.fetch(post({jsonrpc: "2.0", id: 1, method: "tools/list"}), env())).json() as any;
  assert.equal(JSON.stringify(list.result.tools), JSON.stringify(contract));
  const listed = await (await worker.fetch(modern("tools/list"), env())).json() as any;
  assert.deepEqual(listed.result.tools, contract);
  assert.deepEqual(TOOLS, contract);
});

test("initialize handshake, with each supported version and an unknown one", async () => {
  const init = (protocolVersion: string) => handleMessage({jsonrpc: "2.0", id: 1, method: "initialize", params: {protocolVersion, capabilities: {}, clientInfo: {name: "t", version: "1"}}}, env()) as any;
  assert.equal(dumps(await init("2025-11-25")), `{"jsonrpc":"2.0","id":1,"result":{"capabilities":{"experimental":{},"prompts":{"listChanged":false},"resources":{"listChanged":false,"subscribe":false},`
    + `"tools":{"listChanged":false}},"protocolVersion":"2025-11-25","serverInfo":{"name":"grants-gov","version":"${VERSION}"}}}`);
  assert.equal((await init("2024-11-05")).result.protocolVersion, "2024-11-05");
  assert.equal((await init("1999-01-01")).result.protocolVersion, "2025-11-25");
  assert.equal((await handleMessage({jsonrpc: "2.0", id: 1, method: "initialize", params: {}}, env()) as any).error.code, -32602);
  for (const [method, key] of [["prompts/list", "prompts"], ["resources/list", "resources"], ["resources/templates/list", "resourceTemplates"]]) {
    assert.deepEqual((await handleMessage({jsonrpc: "2.0", id: 1, method}, env()) as any).result, {[key]: []});
  }
  assert.deepEqual((await handleMessage({jsonrpc: "2.0", id: 1, method: "ping"}, env()) as any).result, {});
  assert.equal((await handleMessage({jsonrpc: "2.0", id: 1, method: "nope"}, env()) as any).error.code, -32601);
  const unknown = await handleMessage({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "nope", arguments: {}}}, env()) as any;
  assert.deepEqual(unknown.result, {content: [{text: "There's no tool named 'nope' on this server. Check the tool list for the right name.", type: "text"}], isError: true});
});

test("2026-07-28: discover, tool calls, tool errors, header checks and listen streams", async () => {
  const stamp = {"io.modelcontextprotocol/serverInfo": {name: "grants-gov", version: VERSION}};
  const discover = await (await worker.fetch(modern("server/discover"), env())).json() as any;
  assert.deepEqual([discover.result.supportedVersions, discover.result.instructions, discover.result._meta], [["2026-07-28"], undefined, stamp]);
  const result = JSON.parse(await (await worker.fetch(modern("tools/call", {name: "get_grant", arguments: {opportunity_id: 101}}), env())).text()).result;
  assert.deepEqual(Object.keys(result), ["content", "isError", "resultType", "structuredContent", "_meta"]);
  assert.deepEqual([result.structuredContent.opportunity_number, result._meta], ["PAR-26-001", stamp]);
  const refused = JSON.parse(await (await worker.fetch(modern("tools/call", {name: "get_grant", arguments: {}}), env())).text()).result;
  assert.deepEqual([refused.isError, refused.resultType], [true, "complete"]);
  const mismatch = await worker.fetch(modern("tools/call", {name: "get_grant", arguments: {}}, {"Mcp-Name": "search_grants"}), env());
  assert.deepEqual([mismatch.status, (await mismatch.json() as any).error.code], [400, -32020]);
  assert.equal((await worker.fetch(modern("ping"), env())).status, 404);
  const noEnvelope = await worker.fetch(post({jsonrpc: "2.0", id: 7, method: "tools/list"}, {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/list"}), env());
  assert.equal(noEnvelope.status, 400);
  mock.timers.reset();
  mock.timers.enable({apis: ["Date", "setTimeout"], now: NOON});
  try {
    const response = await worker.fetch(modern("subscriptions/listen", {notifications: {toolsListChanged: true}}), env());
    assert.equal(response.headers.get("Content-Type"), "text/event-stream");
    const reader = response.body!.getReader();
    assert.match(new TextDecoder().decode((await reader.read()).value), /notifications\/subscriptions\/acknowledged/);
    await new Promise(resolve => setImmediate(resolve));
    await reader.cancel();
  } finally {
    mock.timers.reset();
    mock.timers.enable({apis: ["Date"], now: NOON});
  }
});

test("health: ok, not loaded, unreadable, and GET only", async () => {
  const health = await worker.fetch(new Request(`${URL_BASE}/health`), env());
  assert.equal(health.status, 200);
  assert.deepEqual(await health.json(), {status: "ok", tools: 5, release_sha: "abc123", admission: ADMISSION, attachments: {status: "missing", last_read_at: null, based_on_file_date: null}});
  assert.equal((await (await worker.fetch(new Request(`${URL_BASE}/health`), {...env(), RELEASE_SHA: undefined})).json() as any).release_sha, "development");
  const unfinished = buildDatabase();
  unfinished.exec("UPDATE meta SET value = '0' WHERE key = 'current'");
  const loading = await worker.fetch(new Request(`${URL_BASE}/health`), env(true, d1(unfinished)));
  assert.deepEqual([loading.status, (await loading.json() as any).detail], [503, "database not initialized"]);
  const broken = await worker.fetch(new Request(`${URL_BASE}/health`), env(true, {prepare() { throw new Error("gone"); }}));
  assert.deepEqual([broken.status, (await broken.json() as any).detail], [503, "database unavailable"]);
  const posted = await worker.fetch(new Request(`${URL_BASE}/health`, {method: "POST"}), env());
  assert.deepEqual([posted.status, posted.headers.get("Allow")], [405, "GET"]);
});

test("landing page, public pages, methods, origins, body limits and message kinds", async () => {
  const landing = await worker.fetch(new Request(`${URL_BASE}/`), env());
  assert.deepEqual([landing.status, await landing.text()], [200, "Grants.gov MCP by 1102tools. Connect at /mcp."]);
  assert.equal((await worker.fetch(new Request(`${URL_BASE}/nope`), env())).status, 404);
  assert.deepEqual(Object.keys(publicDocs), ["/.well-known/openai-apps-challenge", "/support", "/privacy", "/terms"]);
  // The ChatGPT directory's domain check reads this token as the whole page.
  const challenge = await worker.fetch(new Request(`${URL_BASE}/.well-known/openai-apps-challenge`), env());
  assert.deepEqual([challenge.status, await challenge.text()], [200, publicDocs["/.well-known/openai-apps-challenge"]]);
  assert.match(publicDocs["/.well-known/openai-apps-challenge"], /^[A-Za-z0-9_-]{43}$/);
  for (const path of ["/support", "/privacy", "/terms"]) {
    const page = await worker.fetch(new Request(URL_BASE + path), env());
    assert.deepEqual([page.status, page.headers.get("Content-Type")], [200, "text/plain; charset=utf-8"]);
    assert.match(await page.text(), /^Grants\.gov by 1102tools/);
    assert.equal(await (await worker.fetch(new Request(URL_BASE + path, {method: "HEAD"}), env())).text(), "");
  }
  assert.equal((await worker.fetch(new Request(`${URL_BASE}/mcp`), env())).status, 405);
  assert.equal((await worker.fetch(post({}, {Origin: "https://evil.example"}), env())).status, 403);
  assert.equal((await worker.fetch(post("{"), env())).status, 400);
  assert.equal((await worker.fetch(post("[]"), env())).status, 400);
  assert.equal((await worker.fetch(post("x".repeat(70000)), env())).status, 413);
  assert.equal((await worker.fetch(post({jsonrpc: "2.0", method: "notifications/initialized"}), env())).status, 202);
  assert.equal((await worker.fetch(toolCall(undefined, undefined, {Accept: "text/plain"}), env())).status, 406);
  assert.equal((await worker.fetch(toolCall(undefined, undefined, {"Content-Type": "text/plain"}), env())).status, 400);
});

test("privacy notice keeps the Acquisition.gov notice's promises", () => {
  const theirs = read("../../acquisition-gov/src/public-docs.ts");
  const promises = ["No tracking. There are no accounts, cookies or user profiles, and nothing is sold or shared for advertising.",
    "1102tools doesn't log or keep your IP address. Cloudflare, which runs the network, strips it before your request reaches the 1102tools server.",
    "Your searches aren't logged or saved, and nobody at 1102tools reads them.",
    "Recent public answers are kept in Cloudflare's edge cache for up to 1 hour. The cache holds the public answer, not who asked.",
    "These records contain no search terms, results, user IDs, IP address, location or browser details.",
    "The ID itself is never stored, and the scrambled copy is kept only for that one-minute count.",
    "doesn't download or keep IP addresses."];
  for (const promise of promises) {
    assert.ok(theirs.includes(promise), promise);
    assert.ok(publicDocs["/privacy"].includes(promise), promise);
  }
  assert.ok(publicDocs["/privacy"].includes("are downloaded on a schedule too, never because someone asked."));
  assert.ok(publicDocs["/privacy"].includes("No request goes to Grants.gov when you ask a question."));
  assert.doesNotMatch(Object.values(publicDocs).join(), /Acquisition|FAR /);
});

test("the terms, README and data status carry the notice the Grants.gov API terms ask for", async () => {
  const notice = "This product uses the Grants.gov API but is not endorsed or certified by the U.S. Department of Health and Human Services.";
  assert.ok(publicDocs["/terms"].includes(notice));
  // The days this wording and the privacy notice's went live.
  assert.match(publicDocs["/terms"], /^[^\n]*\nEffective December 30, 2026\n/);
  assert.match(publicDocs["/privacy"], /^[^\n]*\nEffective January 1, 2027\n/);
  assert.ok(read("../../../servers/grants-gov-mcp/readme.md").includes(notice));
  assert.ok(read("../src/tools.ts").includes(notice));
});

test("limits: the platform's coarse one and the exact per-minute count", async () => {
  assert.equal((await worker.fetch(post({}), env(false))).status, 429);
  const coarse = await worker.fetch(toolCall(), env(false));
  assert.deepEqual([coarse.status, coarse.headers.get(TURNED_AWAY_HEADER)], [200, "1"]);
  assert.match((await coarse.json() as any).result.content[0].text, /^You've reached the hosted Grants\.gov limit on calls per minute from your connection\. Wait 60 seconds, then try again\. The limits are at https:\/\/1102tools\.com\/limits$/);
  const asked: any[] = [];
  const counter = (status: number) => ({idFromName: (name: string) => name, get: () => ({fetch: async (_url: string, init?: RequestInit) => {
    asked.push(JSON.parse(String(init?.body)));
    return new Response(null, {status});
  }})});
  const over = await worker.fetch(toolCall(), {...env(), RATE_COUNTER: counter(429)});
  assert.equal(over.headers.get(TURNED_AWAY_HEADER), "1");
  assert.equal((await over.json() as any).result.isError, true);
  const under = await worker.fetch(toolCall(), {...env(), RATE_COUNTER: counter(204)});
  assert.equal((await under.json() as any).result.isError, false);
  assert.deepEqual(asked.map(a => a.limit), [3000, 3000]);
});

function memoryCache() {
  const store = new Map<string, Response>();
  return {store, cache: {
    match: async (key: Request) => store.get(key.url)?.clone(),
    put: async (key: Request, response: Response) => { store.set(key.url, response.clone()); },
  }};
}

test("edge cache: kept per era, never past midnight US Eastern, never an error or an empty answer", async () => {
  const previous = (globalThis as any).caches;
  try {
    const {store, cache} = memoryCache();
    (globalThis as any).caches = {default: cache};
    const state = async (request: Request) => (await worker.fetch(request, env())).headers.get("X-1102tools-Cache");
    const modernCall = () => modern("tools/call", {name: "search_grants", arguments: {keywords: "cancer"}});
    assert.deepEqual([await state(toolCall()), await state(modernCall()), await state(toolCall()), await state(modernCall())], ["miss", "miss", "hit", "hit"]);
    assert.equal(store.size, 2);
    await worker.fetch(toolCall("search_grants", {limit: 0}), env());
    await worker.fetch(toolCall("search_grants", {keywords: "unicorns"}), env());
    assert.equal(store.size, 2);
    // Five minutes before midnight US Eastern, an answer is kept until a minute before it.
    mock.timers.setTime(Date.parse("2026-12-30T04:55:00Z"));
    const late = await worker.fetch(toolCall("search_grants", {keywords: "solar"}), env());
    assert.equal(late.headers.get(EDGE_TTL_HEADER), "240");
    assert.equal([...store.values()].at(-1)!.headers.get("Cache-Control"), "public, max-age=240");
  } finally {
    mock.timers.setTime(NOON);
    if (previous === undefined) delete (globalThis as any).caches;
    else (globalThis as any).caches = previous;
  }
});
