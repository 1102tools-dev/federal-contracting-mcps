// Production (src/index.ts): every call goes to the origin server. While it
// cannot answer, the Worker answers from D1, with lower limits; with D1 not
// loaded either, tool calls answer "temporarily unavailable" and /health says
// so. No request ever goes to Grants.gov. Also the origin entry itself, over HTTP.
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {mkdtempSync, renameSync, rmSync} from "node:fs";
import {createServer, type AddressInfo} from "node:net";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {beforeEach, mock, test} from "node:test";
import {fileURLToPath} from "node:url";
import {TURNED_AWAY_HEADER, resetOriginProbes} from "../../shared/edge.ts";
import {SqliteCopy, originAnswerHeaders} from "../../shared/origin-node.ts";
import {RateCounter} from "../../shared/rate-counter.ts";
import index from "../src/index.ts";
import {loadVersion} from "../src/origin.ts";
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
/** Attachment search is the origin server's alone, so it is refused without trying to read D1. */
const SEARCH_UNAVAILABLE = "Error executing tool search_attachments: Attachment search is unavailable right now. Try again shortly. search_grants still works, and get_grant still opens an opportunity's attachments.";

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
    for (const [name, args] of [["search_grants", {}], ["get_grant", {opportunity_id: 1}], ["summarize_grants", {group_by: "agency"}], ["search_attachments", {keywords: "x"}], ["get_data_status", {}]] as const) {
      const res = await index.fetch(call(name, args), env(), ctx);
      const {result} = await res.json() as any;
      assert.deepEqual([res.status, res.headers.get("X-1102tools-Backend"), result.isError, result.content[0].text], [200, "backup", true, name === "search_attachments" ? SEARCH_UNAVAILABLE : UNAVAILABLE(name)]);
    }
    const modern = post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_data_status", arguments: {},
      _meta: {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}}},
      {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call", "Mcp-Name": "get_data_status"});
    assert.equal((await (await index.fetch(modern, env(), ctx)).json() as any).result.content[0].text, UNAVAILABLE("get_data_status"));
    // The tool list and a caller's own mistake are still answered.
    const list = await (await index.fetch(post({jsonrpc: "2.0", id: 2, method: "tools/list"}), env(), ctx)).json() as any;
    assert.equal(list.result.tools.length, 5);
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
    assert.deepEqual([res.status, body.status, body.mode, body.tools, body.release_sha, body.origin.reason], [503, "error", "down", 5, "abc123", "origin_unreachable"]);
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
  ...["I'm looking for grants for cancer", "opportunity number DE-FOA-0009001", "cost share", '"center* for research"', "health IT", "cancer zebra"].flatMap((keywords): [string, Record<string, unknown>][] => [["search_grants", {keywords}], ["summarize_grants", {keywords, group_by: "agency"}]]),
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
    assert.deepEqual([broken.status, broken.body.status, broken.body.backup], [200, "ok", {status: "unavailable", reason: "d1_error"}]);
  });
  await withFetch(down, async () => {
    const off = await health(env({DB: d1(buildDatabase())}));
    assert.deepEqual([off.status, off.backend, off.body.status, off.body.mode, off.body.origin.reason, off.body.release_sha, off.body.backup],
      [200, "backup", "ok", "d1_backup", "origin_unreachable", "abc123", loaded]);
  });
});

/** A D1 that turns queries away `times` times, with the message the real one gives, and then answers. */
const overloaded = (times: number) => {
  const db = d1(buildDatabase());
  let left = times;
  const turn = () => { if (left-- > 0) throw new Error("D1_ERROR: D1 DB is overloaded. Too many resources consumed within a 10 second window."); };
  const statement = (inner: any): any => ({...inner, bind: (...values: unknown[]) => statement(inner.bind(...values)), all: async () => { turn(); return inner.all(); }});
  return {prepare: (sql: string) => statement(db.prepare(sql)), batch: async (statements: any[]) => { turn(); return db.batch(statements); }};
};

test("a D1 that is overloaded for a moment still answers calls, and /health does not call it down", async () => {
  await withFetch(down, async (_urls, logged) => {
    const res = await index.fetch(call("search_grants", {keywords: "research"}), env({DB: overloaded(3)}), ctx);
    const {result} = await res.json() as any;
    assert.deepEqual([result.isError, result.structuredContent?.data_as_of], [false, "2026-12-29"]);
    const health = await index.fetch(new Request(`${URL_BASE}/health`), env({DB: overloaded(2)}), ctx);
    assert.deepEqual([health.status, (await health.json() as any).mode], [200, "d1_backup"]);
    // One that stays overloaded is reported, by name.
    const stuck = await index.fetch(call("get_data_status"), env({DB: overloaded(99)}), ctx);
    assert.equal((await stuck.json() as any).result.content[0].text, UNAVAILABLE("get_data_status"));
    assert.deepEqual(logged.filter(line => line.event === "tool_failed"), [{event: "tool_failed", tool: "get_data_status", reason: "d1_overloaded"}]);
  });
});

/** A D1 with a copy nearby: which of the two each session starts on, and what each holds. */
const replicated = (near: ReturnType<typeof d1>, primary: ReturnType<typeof d1>) => {
  const starts: string[] = [];
  const refuse = () => { throw new Error("read outside a session"); };
  return {starts, prepare: refuse, batch: refuse, withSession: (start: string) => { starts.push(start); return start === "first-primary" ? primary : near; }};
};

test("each call reads the nearest D1 copy in one session of its own, and its date is that copy's", async () => {
  const yesterday = buildDatabase();
  yesterday.exec("UPDATE meta SET value = '2026-12-28' WHERE key = 'file_date'");
  const near = d1(yesterday), primary = d1(buildDatabase());
  const DB = replicated(near, primary);
  await withFetch(down, async () => {
    const shared = env({DB});
    for (const [name, args] of [["search_grants", {agency: "HHS"}], ["get_grant", {opportunity_id: 101}], ["summarize_grants", {group_by: "agency"}], ["get_data_status", {}]] as const) {
      const {result} = await (await index.fetch(call(name, args), shared, ctx)).json() as any;
      assert.deepEqual([result.isError, result.structuredContent.data_as_of], [false, "2026-12-28"], name);
    }
    assert.deepEqual(DB.starts, Array(4).fill("first-unconstrained"));
    assert.equal(primary.log.length, 0);
    assert.equal(near.log.filter(({sql}) => sql.includes("FROM labels")).length, 1, "labels and agencies are kept from one session to the next");
  });
});

test("a copy that has not received the finished load yet sends the call and /health to the primary", async () => {
  const behind = buildDatabase();
  behind.exec("DELETE FROM meta");
  const DB = replicated(d1(behind), d1(buildDatabase()));
  await withFetch(down, async () => {
    const {result} = await (await index.fetch(call("get_data_status"), env({DB}), ctx)).json() as any;
    assert.deepEqual([result.isError, result.structuredContent?.file_date], [false, "2026-12-29"]);
    const health = await index.fetch(new Request(`${URL_BASE}/health`), env({DB}), ctx);
    assert.deepEqual([health.status, (await health.json() as any).backup], [200, {status: "ok", file_date: "2026-12-29"}]);
    assert.deepEqual(DB.starts, ["first-unconstrained", "first-primary", "first-unconstrained", "first-primary"]);
  });
});

test("one Worker instance finding the origin server down spares the others the wait, for 30 seconds", async () => {
  const kept = new Map<string, {body: string; until: number}>();
  const cache = {
    match: async (key: Request) => { const hit = kept.get(key.url); return hit && hit.until > Date.now() ? new Response(hit.body) : undefined; },
    put: async (key: Request, value: Response) => {
      kept.set(key.url, {body: await value.text(), until: Date.now() + 1000 * Number(/max-age=(\d+)/.exec(value.headers.get("Cache-Control") ?? "")![1])});
    },
  };
  mock.timers.enable({apis: ["Date"], now: NOON});
  (globalThis as any).caches = {default: cache};
  try {
    const shared = env({DB: d1(buildDatabase())});
    // Each instance has a breaker of its own: clearing it stands for the next call reaching another one.
    const elsewhere = async (request: Request) => { resetOriginProbes(); return index.fetch(request, shared, ctx); };
    await withFetch(down, async urls => {
      for (const keywords of ["research", "health", "water"]) assert.equal((await elsewhere(call("search_grants", {keywords}))).headers.get("X-1102tools-Backend"), "backup");
      const health = await elsewhere(new Request(`${URL_BASE}/health`));
      const body = await health.json() as any;
      assert.deepEqual([health.status, body.mode, body.origin], [200, "d1_backup", {reason: "circuit_open"}]);
      assert.equal(urls.length, 1, "only the first call asks the origin server");
    });
    mock.timers.tick(31_000);
    await withFetch(originServer(), async () => {
      assert.equal((await elsewhere(call("search_grants", {keywords: "energy"}))).headers.get("X-1102tools-Backend"), "origin");
    });
    // An origin server on another release is up: nothing is noted, so its release is still checked.
    kept.clear();
    await withFetch(answered("other"), async () => {
      assert.equal((await elsewhere(call("search_grants", {keywords: "arts"}))).headers.get("X-1102tools-Backend"), "backup");
      assert.ok(![...kept.keys()].some(url => url.includes("origin-state")));
    });
  } finally {
    delete (globalThis as any).caches;
    mock.timers.reset();
  }
});

/** A cache that keeps answers for their max-age, as Cloudflare's does. */
function timedCache() {
  const kept = new Map<string, {body: string; headers: [string, string][]; until: number}>();
  return {
    match: async (key: Request) => { const hit = kept.get(key.url); return hit && hit.until > Date.now() ? new Response(hit.body, {headers: hit.headers}) : undefined; },
    put: async (key: Request, value: Response) => {
      const seconds = Number(/max-age=(\d+)/.exec(value.headers.get("Cache-Control") ?? "")![1]);
      kept.set(key.url, {body: await value.text(), headers: [...value.headers], until: Date.now() + 1000 * seconds});
    },
  };
}
const at = (time: string) => mock.timers.setTime(Date.parse(time));
/** Grant 101 closes on 2026-12-29: posted that day, closed the next. */
const statusOf101 = async (shared: any) =>
  (await (await index.fetch(call("get_grant", {opportunity_id: 101}), shared, ctx)).json() as any).result.structuredContent.status;

test("midnight, origin server up: a call that starts before it and ends after is not kept with yesterday's statuses (it was, for an hour)", async () => {
  mock.timers.enable({apis: ["Date"], now: NOON});
  (globalThis as any).caches = {default: timedCache()};
  try {
    // The origin server's own answer, as src/origin.ts sends it. Midnight passes while it reads the grant.
    const sqlite = d1(buildDatabase());
    let slow = true;
    const DB = {prepare: sqlite.prepare, batch: async (statements: any[]) => {
      const results = await sqlite.batch(statements);
      if (slow) at("2026-12-30T05:00:00.050Z");
      return results;
    }};
    const own = {DB, REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "abc123"} as any;
    const origin = async (url: string, init: RequestInit) => {
      const caches = (globalThis as any).caches;
      delete (globalThis as any).caches; // the origin server has no edge cache
      try {
        const answer = await worker.fetch(new Request(url, init), own, ctx);
        const headers = Object.fromEntries(answer.headers);
        originAnswerHeaders(headers, {edgeTtl: 3600});
        return new Response(await answer.text(), {status: answer.status, headers: {...headers, "X-1102tools-Release": "abc123"}});
      } finally {
        (globalThis as any).caches = caches;
      }
    };
    const shared = env();
    await withFetch(origin, async () => {
      at("2026-12-30T04:59:59.950Z");
      assert.equal(await statusOf101(shared), "posted");
      slow = false;
      at("2026-12-30T05:00:01Z");
      assert.equal(await statusOf101(shared), "closed");
    });
    // Kept close to midnight, an answer is gone by then, however long it took to arrive.
    (globalThis as any).caches = {default: timedCache()};
    await withFetch(origin, async () => {
      at("2026-12-30T04:00:30Z");
      assert.equal(await statusOf101(shared), "posted");
      at("2026-12-30T04:58:00Z");
      assert.equal(await statusOf101(shared), "posted");
      at("2026-12-30T05:00:00Z");
      assert.equal(await statusOf101(shared), "closed");
    });
  } finally {
    delete (globalThis as any).caches;
    mock.timers.reset();
  }
});

test("midnight, D1 answering: an answer used again from the inner cache keeps its midnight limit (the outer cache held it a minute)", async () => {
  mock.timers.enable({apis: ["Date"], now: NOON});
  (globalThis as any).caches = {default: timedCache()};
  try {
    const shared = env({DB: d1(buildDatabase())});
    await withFetch(down, async () => {
      for (const time of ["2026-12-30T04:57:00Z", "2026-12-30T04:58:30Z", "2026-12-30T04:59:50Z"]) {
        at(time);
        assert.equal(await statusOf101(shared), "posted", time);
      }
      for (const time of ["2026-12-30T05:00:00Z", "2026-12-30T05:00:40Z"]) {
        at(time);
        assert.equal(await statusOf101(shared), "closed", time);
      }
    });
  } finally {
    delete (globalThis as any).caches;
    mock.timers.reset();
  }
});

test("public pages need no origin server", async () => {
  await withFetch(down, async urls => {
    for (const path of ["/", "/privacy", "/terms", "/support"]) assert.equal((await index.fetch(new Request(URL_BASE + path), env(), ctx)).status, 200);
    assert.equal(urls.length, 0);
  });
});

const LIMITS_PAGE = "Wait 60 seconds, then try again. The limits are at https://1102tools.com/limits";
const TOO_MANY = `You've reached the hosted Grants.gov limit on calls per minute from your connection. ${LIMITS_PAGE}`;
const TOO_MANY_PERSON = `You've reached the hosted Grants.gov limit on calls per minute per person. ${LIMITS_PAGE}`;
const TOO_MANY_SHARED = `The hosted Grants.gov limit on calls per minute from a shared connection has been reached. ${LIMITS_PAGE}`;
const SHARED_ADDRESS = "160.79.106.12";
/** The exact counter as it runs, with what it was asked; fill() uses up `calls` of one tally. */
function counters() {
  const objects = new Map<string, RateCounter>();
  const asked: {id: string; input: string; body: string; limit: number}[] = [];
  const hit = (id: string, input: string, body: string) => {
    if (!objects.has(id)) objects.set(id, new RateCounter());
    return objects.get(id)!.fetch(new Request(input, {method: "POST", body}));
  };
  return {
    asked,
    limits: () => asked.map(({limit}) => limit),
    fill: async ({id, input, body}: {id: string; input: string; body: string}, calls: number) => {
      for (let i = 0; i < calls; i++) assert.equal((await hit(id, input, body)).status, 204, String(i));
    },
    RATE_COUNTER: {idFromName: (name: string) => name, get: (id: string) => ({fetch: (input: string, init?: RequestInit) => {
      const body = String(init?.body);
      asked.push({id, input, body, limit: JSON.parse(body).limit});
      return hit(id, input, body);
    }})},
  };
}
const NOT_LIMITED = {limit: async () => ({success: true})};
const from = (ip: string, keywords: string, meta?: Record<string, unknown>) => post({jsonrpc: "2.0", id: 1, method: "tools/call",
  params: {name: "search_grants", arguments: {keywords}, ...(meta ? {_meta: meta} : {})}}, {"CF-Connecting-IP": ip});
const textOf = async (response: Response) => (await response.json() as any).result.content[0].text as string;

test("lower limits while D1 answers: 600 calls a minute, the next refused before D1 is read, and the normal limit again once the origin server answers", async () => {
  mock.timers.enable({apis: ["Date"], now: NOON});
  try {
    const db = d1(buildDatabase());
    const counter = counters();
    const shared = env({RATE_COUNTER: counter.RATE_COUNTER, DB: db});
    const ask = (keywords: string, ip = "198.51.100.7") => index.fetch(from(ip, keywords), shared, ctx);
    await withFetch(originServer(), async () => {
      for (const keywords of ["research", "health"]) assert.equal((await ask(keywords)).headers.get("X-1102tools-Backend"), "origin");
      assert.deepEqual(counter.limits(), [3000, 3000], "with the origin server up there is one count and no other request");
    });
    counter.asked.length = 0;
    await withFetch(down, async () => {
      assert.equal((await ask("research")).headers.get("X-1102tools-Backend"), "backup");
      assert.deepEqual(counter.limits(), [3000, 600]);
      assert.notEqual(counter.asked[0].body.match(/"key":"(\w+)"/)![1], counter.asked[1].body.match(/"key":"(\w+)"/)![1], "a count of its own");
      // The rest of the 600, and the 300 that wait in line for up to 30 seconds.
      await counter.fill(counter.asked[1], 899);
      const read = db.log.length;
      const over = await ask("health");
      assert.deepEqual([over.status, over.headers.get(TURNED_AWAY_HEADER), over.headers.get("Retry-After")], [200, "1", "60"]);
      assert.equal(await textOf(over), TOO_MANY);
      assert.equal(db.log.length, read, "a call over the limit reads nothing");
      assert.equal((await ask("health", "198.51.100.8")).headers.get(TURNED_AWAY_HEADER), null, "another address has its own count");
      // Nothing but tool calls is counted.
      counter.asked.length = 0;
      assert.equal((await index.fetch(post({jsonrpc: "2.0", id: 1, method: "tools/list"}), shared, ctx)).status, 200);
      const health = await index.fetch(new Request(`${URL_BASE}/health`), shared, ctx);
      assert.doesNotMatch(await health.text(), /limit|600/);
      assert.deepEqual(counter.limits(), []);
    });
    // 30 seconds on, the origin server is asked again, and the lower limit is out of the way.
    mock.timers.tick(31_000);
    await withFetch(originServer(), async () => {
      const back = await ask("health");
      assert.deepEqual([back.headers.get("X-1102tools-Backend"), back.headers.get(TURNED_AWAY_HEADER)], ["origin", null]);
      assert.deepEqual(counter.limits(), [3000]);
    });
  } finally {
    mock.timers.reset();
  }
});

test("lower limits while D1 answers: 3000 for a shared address, 600 for one ChatGPT user on it", async () => {
  mock.timers.enable({apis: ["Date"], now: NOON});
  try {
    const counter = counters();
    const shared = env({RATE_COUNTER: counter.RATE_COUNTER, AI_LIMITER: NOT_LIMITED, DB: d1(buildDatabase())});
    const user = {"openai/subject": "someone"};
    // The published address ranges cannot be fetched here either: the built-in ones are used.
    await withFetch(down, async () => {
      assert.equal((await index.fetch(from(SHARED_ADDRESS, "research"), shared, ctx)).headers.get(TURNED_AWAY_HEADER), null);
      assert.deepEqual(counter.limits(), [15000, 3000]);
      await counter.fill(counter.asked[1], 4499);
      const over = await index.fetch(from(SHARED_ADDRESS, "health"), shared, ctx);
      assert.equal(over.headers.get(TURNED_AWAY_HEADER), "1");
      assert.equal(await textOf(over), TOO_MANY_SHARED);
      counter.asked.length = 0;
      assert.equal((await index.fetch(from(SHARED_ADDRESS, "research", user), shared, ctx)).headers.get(TURNED_AWAY_HEADER), null);
      assert.deepEqual(counter.limits(), [3000, 600]);
      await counter.fill(counter.asked[1], 899);
      assert.equal(await textOf(await index.fetch(from(SHARED_ADDRESS, "health", user), shared, ctx)), TOO_MANY_PERSON);
    });
  } finally {
    mock.timers.reset();
  }
});

test("lower limits while D1 answers: an answer kept at the edge is still given, and a refusal is never kept", async () => {
  mock.timers.enable({apis: ["Date"], now: NOON});
  (globalThis as any).caches = {default: timedCache()};
  try {
    const db = d1(buildDatabase());
    const counter = counters();
    const shared = env({RATE_COUNTER: counter.RATE_COUNTER, DB: db});
    const ask = (keywords: string) => index.fetch(from("198.51.100.7", keywords), shared, ctx);
    await withFetch(down, async () => {
      const first = await textOf(await ask("research"));
      await counter.fill(counter.asked[1], 899);
      assert.equal(await textOf(await ask("health")), TOO_MANY);
      const read = db.log.length;
      assert.equal(await textOf(await ask("research")), first);
      // Past the minute the front keeps D1's answers, the Worker's own cache has it: still no read, so not counted.
      mock.timers.tick(61_000);
      counter.asked.length = 0;
      assert.equal(await textOf(await ask("research")), first);
      assert.equal(db.log.length, read);
      assert.deepEqual(counter.limits(), [3000]);
      const answer = await ask("health");
      assert.equal(answer.headers.get(TURNED_AWAY_HEADER), null, "the refusal was not kept");
    });
  } finally {
    delete (globalThis as any).caches;
    mock.timers.reset();
  }
});

test("a counter that cannot be reached blocks no one while D1 answers", async () => {
  const RATE_COUNTER = {idFromName: (name: string) => name, get: () => ({fetch: async () => { throw new Error("unreachable"); }})};
  await withFetch(down, async () => {
    const answer = await index.fetch(from("198.51.100.7", "research"), env({RATE_COUNTER, DB: d1(buildDatabase())}), ctx);
    assert.equal(answer.headers.get(TURNED_AWAY_HEADER), null);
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
      assert.match((await over.json() as any).result.content[0].text, /^You've reached the hosted Grants\.gov limit on calls per minute from your connection\./);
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
    assert.equal(res.headers.get("X-1102tools-Data-Version"), "2026-12-29T11:00:00Z");
  } finally {
    server.kill();
    rmSync(folder, {recursive: true, force: true});
  }
});

test("after the daily swap, answers still read from the old file keep the old data version", () => {
  const folder = mkdtempSync(join(tmpdir(), "grants-gov-swap-"));
  const path = join(folder, "grants-gov.sqlite");
  buildDatabase(path).close();
  mock.timers.enable({apis: ["Date"], now: NOON});
  try {
    const copy = new SqliteCopy(path);
    const version = loadVersion(copy);
    const loadedAt = () => (copy.get().prepare("SELECT value FROM meta WHERE key = 'loaded_at'").get() as any).value;
    assert.equal(version.version(), "2026-12-29T11:00:00Z");
    // The next day's file, built beside the live one and renamed into place.
    const next = buildDatabase(join(folder, "next.sqlite"));
    next.prepare("UPDATE meta SET value = '2026-12-30T10:31:00Z' WHERE key = 'loaded_at'").run();
    next.close();
    renameSync(join(folder, "next.sqlite"), path);
    // The open connection reads the old file until its next check, a minute at most.
    mock.timers.tick(30_000);
    assert.deepEqual([loadedAt(), version.version()], ["2026-12-29T11:00:00Z", "2026-12-29T11:00:00Z"]);
    mock.timers.tick(31_000);
    assert.deepEqual([loadedAt(), version.version()], ["2026-12-30T10:31:00Z", "2026-12-30T10:31:00Z"]);
  } finally {
    mock.timers.reset();
    rmSync(folder, {recursive: true, force: true});
  }
});

test("a database with no load time, or one that cannot be read, has no data version", () => {
  const db = buildDatabase();
  db.prepare("DELETE FROM meta WHERE key = 'loaded_at'").run();
  assert.equal(loadVersion({get: () => db}).version(), null);
  assert.equal(loadVersion({get: () => { throw new Error("no file"); }}).version(), null);
});
