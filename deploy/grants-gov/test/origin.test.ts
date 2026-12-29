// Production (src/index.ts): every call goes to the origin server. While it
// cannot answer, the Worker answers from D1, with the same limits; with D1 not
// loaded either, tool calls answer "temporarily unavailable" and /health says
// so. No request ever goes to Grants.gov. Also the origin entry itself, over HTTP.
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {mkdtempSync, rmSync} from "node:fs";
import {createServer, type AddressInfo} from "node:net";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {beforeEach, mock, test} from "node:test";
import {fileURLToPath} from "node:url";
import {TURNED_AWAY_HEADER, resetOriginProbes} from "../../shared/edge.ts";
import {RateCounter} from "../../shared/rate-counter.ts";
import index from "../src/index.ts";
import worker from "../src/worker.ts";
import {d1} from "./d1.ts";
import {NOON, buildDatabase} from "./fixture.ts";

let n = 0;
const env = (extra: Record<string, unknown> = {}) => ({
  REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "abc123",
  ORIGIN_URL: `https://grants-gov-origin-${++n}.test`, ORIGIN_SECRET: "s3cret", ...extra,
}) as any;
const ctx = {waitUntil() {}, passThroughOnException() {}} as any;
const URL_BASE = "https://grants-gov.1102tools.com";
const post = (body: unknown, headers: Record<string, string> = {}) => new Request(`${URL_BASE}/mcp`, {method: "POST",
  headers: {"Content-Type": "application/json", Accept: "application/json, text/event-stream", "CF-Connecting-IP": "198.51.100.7", ...headers}, body: JSON.stringify(body)});
const call = (name: string, args: Record<string, unknown> = {}) => post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}});
const UNAVAILABLE = (name: string) => `Error executing tool ${name}: Grants.gov data is temporarily unavailable. Try again shortly.`;

/** Runs with fetch replaced and the log held; returns the URLs asked for and the log lines. */
async function withFetch<T>(fake: (url: string, init: RequestInit) => Promise<Response>, run: (urls: string[], logged: any[]) => Promise<T>): Promise<T> {
  const urls: string[] = [];
  const logged: any[] = [];
  const fetchMock = mock.method(globalThis, "fetch", (async (input: string | URL | Request, init: RequestInit = {}) => {
    urls.push(String(input instanceof Request ? input.url : input));
    return fake(urls.at(-1)!, init);
  }) as typeof fetch);
  const log = mock.method(console, "log", (line: string) => { logged.push(JSON.parse(line)); });
  try { return await run(urls, logged); } finally { fetchMock.mock.restore(); log.mock.restore(); }
}
const down = async (): Promise<Response> => { throw new TypeError("fetch failed"); };
const answered = (release = "abc123") => async (_url: string, init: RequestInit) => {
  assert.equal(new Headers(init.headers).get("X-Origin-Auth"), "s3cret");
  assert.equal(new Headers(init.headers).get("CF-Connecting-IP"), null, "the caller's address is not passed on");
  return new Response('{"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":"{}"}],"isError":false}}',
    {headers: {"Content-Type": "application/json", "X-1102tools-Release": release}});
};

beforeEach(() => resetOriginProbes());

test("with the origin server up, tool calls are answered there and logged by tool name", async () => {
  await withFetch(answered(), async (urls, logged) => {
    const res = await index.fetch(call("search_grants", {keywords: "secretword"}), env(), ctx);
    assert.equal(res.headers.get("X-1102tools-Backend"), "origin");
    await res.text();
    assert.equal(urls.length, 1);
    assert.ok(urls[0].endsWith("/mcp"));
    await new Promise(resolve => setImmediate(resolve));
    const line = logged.find(entry => entry.event === "tool_call");
    assert.deepEqual([line.service, line.tool], ["grants-gov", "search_grants"]);
    assert.ok(!JSON.stringify(logged).includes("secretword"));
  });
});

test("with the origin server down and no D1 to read, every tool says temporarily unavailable, in both eras, and Grants.gov is never asked", async () => {
  await withFetch(down, async urls => {
    for (const [name, args] of [["search_grants", {}], ["get_grant", {opportunity_id: 1}], ["summarize_grants", {group_by: "agency"}], ["get_data_status", {}]] as const) {
      const res = await index.fetch(call(name, args), env(), ctx);
      const {result} = await res.json() as any;
      assert.deepEqual([res.status, res.headers.get("X-1102tools-Backend"), result.isError, result.content[0].text], [200, "backup", true, UNAVAILABLE(name)]);
    }
    const modern = post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_data_status", arguments: {},
      _meta: {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}}},
      {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": "get_data_status"});
    assert.equal((await (await index.fetch(modern, env(), ctx)).json() as any).result.content[0].text, UNAVAILABLE("get_data_status"));
    // The tool list and a caller's own mistake are still answered.
    const list = await (await index.fetch(post({jsonrpc: "2.0", id: 2, method: "tools/list"}), env(), ctx)).json() as any;
    assert.equal(list.result.tools.length, 4);
    assert.match((await (await index.fetch(call("search_grants", {limit: 0}), env(), ctx)).json() as any).result.content[0].text, /'limit' must be between 1 and 100/);
    assert.ok(urls.length > 0 && urls.every(url => url.startsWith("https://grants-gov-origin-")));
  });
});

test("/health is the origin server's when it is up, and 503 with the reason when it is down and D1 cannot answer", async () => {
  const health = () => new Request(`${URL_BASE}/health`);
  await withFetch(async () => new Response('{"status":"ok","tools":4,"release_sha":"abc123"}', {headers: {"Content-Type": "application/json", "X-1102tools-Release": "abc123"}}), async () => {
    const res = await index.fetch(health(), env(), ctx);
    assert.deepEqual([res.status, (await res.json() as any).status], [200, "ok"]);
  });
  await withFetch(down, async () => {
    const res = await index.fetch(health(), env(), ctx);
    const body = await res.json() as any;
    assert.deepEqual([res.status, body.status, body.mode, body.tools, body.release_sha, body.origin.reason], [503, "error", "down", 4, "abc123", "origin_unreachable"]);
  });
  // The origin server is up, but its database isn't loaded.
  await withFetch(async () => new Response('{"status":"error"}', {status: 503, headers: {"Content-Type": "application/json"}}), async () => {
    assert.equal((await index.fetch(health(), env(), ctx)).status, 503);
  });
});

/** The origin server as it runs: the same code over its own database (src/origin.ts). */
const originServer = () => {
  const own = {DB: d1(buildDatabase()), REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "abc123"} as any;
  return async (url: string, init: RequestInit) => {
    const answer = await worker.fetch(new Request(url, init), own, ctx);
    const headers = new Headers(answer.headers);
    headers.set("X-1102tools-Release", "abc123");
    return new Response(answer.body, {status: answer.status, headers});
  };
};
const CALLS: [string, Record<string, unknown>][] = [
  ["get_data_status", {}], ["get_grant", {opportunity_id: 101}], ["get_grant", {opportunity_number: "dup-1"}], ["get_grant", {opportunity_id: 999}],
  ["search_grants", {}], ["search_grants", {keywords: "research"}], ["search_grants", {agency: "HHS", statuses: ["posted", "closed", "archived", "forecasted"], sort: "newest"}],
  ["search_grants", {assistance_listing: "93", eligibility: ["06"]}], ["search_grants", {limit: 0}],
  ...["agency", "sub_agency", "funding_instrument", "eligibility", "category", "status", "posted_year", "assistance_listing"].map((group_by): [string, Record<string, unknown>] => ["summarize_grants", {group_by}]),
];

test("the origin server answers while it is up, D1 while it is down, with the same answers, and then the origin server again", async () => {
  mock.timers.enable({apis: ["Date"], now: NOON});
  try {
    const db = d1(buildDatabase());
    const shared = env({DB: db});
    const ask = async (name: string, args: Record<string, unknown>) => {
      const res = await index.fetch(call(name, args), shared, ctx);
      return {backend: res.headers.get("X-1102tools-Backend"), body: await res.json() as any};
    };
    const origin = originServer();
    const up = await withFetch(origin, async () => Promise.all(CALLS.map(([name, args]) => ask(name, args))));
    assert.ok(up.every(({backend}) => backend === "origin"));
    assert.equal(db.log.length, 0, "D1 is not read while the origin server answers");

    const downAnswers = await withFetch(down, async (urls, logged) => {
      const answers = [];
      for (const [name, args] of CALLS) answers.push(await ask(name, args));
      assert.equal(urls.length, 1, "after the first failure the origin server is left alone for a while");
      await new Promise(resolve => setImmediate(resolve));
      assert.ok(logged.some(line => line.event === "tool_call" && line.backend === "backup"));
      return answers;
    });
    assert.ok(downAnswers.every(({backend}) => backend === "backup"));
    assert.deepEqual(downAnswers.map(({body}) => body), up.map(({body}) => body));

    mock.timers.tick(31_000);
    const back = await withFetch(origin, async () => ask("get_data_status", {}));
    assert.equal(back.backend, "origin");
  } finally {
    mock.timers.reset();
  }
});

test("an answer from D1 carries D1's own file date, not the origin server's", async () => {
  const sqlite = buildDatabase();
  sqlite.exec("UPDATE meta SET value = '2026-12-27' WHERE key = 'file_date'");
  sqlite.exec("UPDATE meta SET value = '2026-12-27T11:00:00Z' WHERE key = 'loaded_at'");
  await withFetch(down, async () => {
    const shared = env({DB: d1(sqlite)});
    const read = async (name: string) => (await (await index.fetch(call(name), shared, ctx)).json() as any).result.structuredContent;
    const status = await read("get_data_status");
    assert.deepEqual([status.file_date, status.loaded_at, status.data_as_of], ["2026-12-27", "2026-12-27T11:00:00Z", "2026-12-27"]);
    assert.equal((await read("search_grants")).data_as_of, "2026-12-27");
  });
});

test("the 2026-07-28 protocol is answered from D1 too", async () => {
  await withFetch(down, async () => {
    const modern = post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_data_status", arguments: {},
      _meta: {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}}},
      {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": "get_data_status"});
    const res = await index.fetch(modern, env({DB: d1(buildDatabase())}), ctx);
    const {result} = await res.json() as any;
    assert.deepEqual([res.headers.get("X-1102tools-Backend"), result.isError, result.structuredContent.file_date], ["backup", false, "2026-12-29"]);
  });
});

test("a first load that has not finished is never served", async () => {
  const sqlite = buildDatabase();
  sqlite.exec("DELETE FROM meta");
  await withFetch(down, async () => {
    const shared = env({DB: d1(sqlite)});
    assert.equal((await (await index.fetch(call("search_grants"), shared, ctx)).json() as any).result.content[0].text, UNAVAILABLE("search_grants"));
    const res = await index.fetch(new Request(`${URL_BASE}/health`), shared, ctx);
    assert.deepEqual([res.status, (await res.json() as any).backup], [503, {status: "not_loaded"}]);
  });
});

test("/health says which side answers and what D1 holds", async () => {
  const health = async (shared: any) => {
    const res = await index.fetch(new Request(`${URL_BASE}/health`), shared, ctx);
    return {status: res.status, backend: res.headers.get("X-1102tools-Backend"), body: await res.json() as any};
  };
  const loaded = {status: "ok", file_date: "2026-12-29"};
  await withFetch(originServer(), async () => {
    const up = await health(env({DB: d1(buildDatabase())}));
    assert.deepEqual([up.status, up.backend, up.body.status, up.body.mode, up.body.origin_release, up.body.backup], [200, "origin", "ok", undefined, "current", loaded]);
    // A D1 that cannot answer is reported, and is no outage.
    const broken = await health(env({DB: {prepare() { throw new Error("D1_ERROR"); }}}));
    assert.deepEqual([broken.status, broken.body.status, broken.body.backup], [200, "ok", {status: "unavailable"}]);
  });
  await withFetch(down, async () => {
    const off = await health(env({DB: d1(buildDatabase())}));
    assert.deepEqual([off.status, off.backend, off.body.status, off.body.mode, off.body.origin.reason, off.body.release_sha, off.body.backup],
      [200, "backup", "ok", "d1_backup", "origin_unreachable", "abc123", loaded]);
  });
});

test("public pages need no origin server", async () => {
  await withFetch(down, async urls => {
    for (const path of ["/", "/privacy", "/terms", "/support"]) assert.equal((await index.fetch(new Request(URL_BASE + path), env(), ctx)).status, 200);
    assert.equal(urls.length, 0);
  });
});

for (const [side, network] of [["origin server", answered()], ["D1 copy", down]] as const) test(`the exact limit with the ${side} answering: 3000 calls a minute, 30 seconds of calls held in line, and the next is turned away before either sees it`, async () => {
  const objects = new Map<string, RateCounter>();
  const asked: {id: string; input: string; body: string}[] = [];
  const hit = (id: string, input: string, body: string) => {
    if (!objects.has(id)) objects.set(id, new RateCounter());
    return objects.get(id)!.fetch(new Request(input, {method: "POST", body}));
  };
  const RATE_COUNTER = {idFromName: (name: string) => name, get: (id: string) => ({fetch: (input: string, init?: RequestInit) => {
    asked.push({id, input, body: String(init?.body)});
    return hit(id, input, String(init?.body));
  }})};
  mock.timers.enable({apis: ["Date"], now: Date.parse("2026-12-29T17:00:00Z")});
  try {
    await withFetch(network, async urls => {
      const db = d1(buildDatabase());
      const shared = env({RATE_COUNTER, DB: db});
      assert.equal((await index.fetch(call("get_data_status"), shared, ctx)).headers.get(TURNED_AWAY_HEADER), null);
      const [first] = asked;
      assert.equal(JSON.parse(first.body).limit, 3000);
      // The rest of the minute's calls, and the 1,500 that wait in line, straight to the counter.
      for (let i = 1; i < 4500; i++) assert.equal((await hit(first.id, first.input, first.body)).status, 204, String(i));
      const read = db.log.length;
      assert.equal(read > 0, side === "D1 copy");
      const over = await index.fetch(call("get_data_status"), shared, ctx);
      assert.equal(over.headers.get(TURNED_AWAY_HEADER), "1");
      assert.match((await over.json() as any).result.content[0].text, /limit of 3000 calls per minute/);
      assert.equal(urls.filter(url => url.endsWith("/mcp")).length, 1, urls.join());
      assert.equal(db.log.length, read, "a call over the limit reads nothing");
    });
  } finally {
    mock.timers.reset();
  }
});

test("the origin entry serves the database file over HTTP with its release and data version", async () => {
  const folder = mkdtempSync(join(tmpdir(), "grants-gov-origin-"));
  const path = join(folder, "grants-gov.sqlite");
  buildDatabase(path).close();
  const port = await new Promise<number>(resolve => {
    const probe = createServer().listen(0, "127.0.0.1", () => { const {port} = probe.address() as AddressInfo; probe.close(() => resolve(port)); });
  });
  const server = spawn(process.execPath, ["--disable-warning=ExperimentalWarning", fileURLToPath(new URL("../src/origin.ts", import.meta.url))],
    {env: {...process.env, COPY_DB: path, PORT: String(port), RELEASE_SHA: "abc123"}, stdio: ["ignore", "pipe", "inherit"]});
  try {
    await new Promise<void>((resolve, reject) => { server.stdout.once("data", () => resolve()); server.once("exit", code => reject(new Error(`exited ${code}`))); });
    const health = await fetch(`http://127.0.0.1:${port}/health`);
    assert.deepEqual([health.status, (await health.json() as any).release_sha], [200, "abc123"]);
    const res = await fetch(`http://127.0.0.1:${port}/mcp`, {method: "POST", headers: {"Content-Type": "application/json", Accept: "application/json"},
      body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_grant", arguments: {opportunity_number: "PAR-26-001"}}})});
    assert.equal((await res.json() as any).result.structuredContent.opportunity_id, 101);
    assert.equal(res.headers.get("X-1102tools-Release"), "abc123");
    assert.ok(Number(res.headers.get("X-1102tools-Edge-Ttl")) <= 3600);
    assert.match(res.headers.get("X-1102tools-Data-Version") ?? "", /^\d{4}-\d{2}-\d{2}T/);
  } finally {
    server.kill();
    rmSync(folder, {recursive: true, force: true});
  }
});
