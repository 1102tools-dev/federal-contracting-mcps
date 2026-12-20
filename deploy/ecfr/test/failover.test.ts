// The failover pace (deploy/shared/edge.ts): with the origin server down, tool
// calls the Worker sends straight to ecfr.gov are paced for all users together,
// and a 429 or 403 block from ecfr.gov starts a cooldown. All offline: the
// backend that would call ecfr.gov is a recording stand-in.
import assert from "node:assert/strict";
import {beforeEach, mock, test} from "node:test";
import {WALL_HEADER, resetFailover, resetOriginProbes} from "../../shared/edge.ts";
import {RateCounter} from "../../shared/rate-counter.ts";
import {makeWorker} from "../src/worker.ts";

const untouchable = {
  withSession() { return untouchable; },
  prepare() { throw new Error("D1 must not be read"); },
  async batch() { throw new Error("D1 must not be read"); },
};

/** A RATE_COUNTER namespace over real RateCounter objects, recording which object each call reached. */
function counterNamespace() {
  const objects = new Map<string, RateCounter>();
  const reached: string[] = [];
  return {
    reached,
    namespace: {
      idFromName: (name: string) => name,
      get: (id: unknown) => {
        const name = String(id);
        if (!objects.has(name)) objects.set(name, new RateCounter());
        const object = objects.get(name)!;
        return {fetch: async (input: string, init?: RequestInit) => { reached.push(name); return object.fetch(new Request(input, init)); }};
      },
    },
  };
}

let originN = 0;
const env = (RATE_COUNTER: unknown, extra: Record<string, unknown> = {}) => ({
  DB: untouchable, REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "abc123", RATE_COUNTER,
  ORIGIN_URL: `https://ecfr-origin-failover-${++originN}.test`, ORIGIN_SECRET: "s3cret",
  FAILOVER_PER_MINUTE: "2", FAILOVER_BURST: "2", ...extra,
}) as any;
const post = (name: string, args: Record<string, unknown>, id = 1) => new Request("https://ecfr.1102tools.com/mcp", {
  method: "POST", headers: {"Content-Type": "application/json", Accept: "application/json, text/event-stream", "CF-Connecting-IP": "198.51.100.7"},
  body: JSON.stringify({jsonrpc: "2.0", id, method: "tools/call", params: {name, arguments: args}}),
});

/** A Worker whose calls to ecfr.gov are recorded and answered with `status` as the upstream status. */
function recordingWorker(upstream: () => number | null = () => null) {
  const sent: string[] = [];
  const worker = makeWorker(async (_request, body) => {
    sent.push(JSON.parse(new TextDecoder().decode(body!)).params.name);
    const status = upstream();
    return new Response(JSON.stringify({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: "{}"}], isError: status !== null}}),
      {headers: {"Content-Type": "application/json", "X-1102tools-Backend": "live", ...(status !== null ? {"X-1102tools-Upstream-Status": String(status)} : {})}});
  });
  return {worker, sent};
}

beforeEach(() => { resetFailover(); resetOriginProbes(); });

function originAnswers(up: () => boolean) {
  return mock.method(globalThis, "fetch", async (url: string) => {
    if (!String(url).includes("ecfr-origin-failover")) throw new Error(`unexpected fetch ${url}`);
    if (!up()) throw new TypeError("fetch failed");
    return new Response('{"jsonrpc":"2.0","id":1,"result":{"content":[],"isError":false}}',
      {headers: {"Content-Type": "application/json", "X-1102tools-Release": "abc123"}});
  });
}

test("with the origin server up, no call takes a failover turn", async () => {
  const fetchMock = originAnswers(() => true);
  try {
    const {namespace, reached} = counterNamespace();
    const {worker, sent} = recordingWorker();
    const e = env(namespace);
    for (let i = 0; i < 5; i++) assert.equal((await worker.fetch(post("search_cfr", {query: "novation"}), e)).headers.get("X-1102tools-Backend"), "origin");
    assert.equal(sent.length, 0);
    assert.equal(reached.filter(name => name === "failover").length, 0);
  } finally {
    fetchMock.mock.restore();
  }
});

test("with the origin server down, calls to ecfr.gov are paced for everyone together", async () => {
  const fetchMock = originAnswers(() => false);
  try {
    const {namespace, reached} = counterNamespace();
    const {worker, sent} = recordingWorker();
    // Two Worker environments (two locations) share one count through the "failover" object.
    const here = env(namespace);
    const there = env(namespace);
    // A call refused for its arguments never reaches ecfr.gov and takes no turn.
    const bad = await worker.fetch(post("get_cfr_content", {title_number: "x"}), here);
    assert.equal((await bad.json() as any).result.isError, true);
    assert.equal(reached.filter(name => name === "failover").length, 0);
    assert.equal((await worker.fetch(post("get_cfr_content", {section: "15.305"}), here)).headers.get("X-1102tools-Backend"), "pass-through");
    assert.equal((await worker.fetch(post("search_cfr", {query: "novation"}), there)).headers.get("X-1102tools-Backend"), "pass-through");
    const over = await worker.fetch(post("search_cfr", {query: "set-aside"}, 9), here);
    assert.equal(over.status, 200);
    assert.equal(over.headers.get(WALL_HEADER), "failover");
    const answer = await over.json() as any;
    assert.equal(answer.id, 9);
    assert.equal(answer.result.isError, true);
    assert.equal(answer.result.content[0].text,
      "The 1102tools copy of eCFR is down right now, so answers come straight from eCFR, which we pace to stay within its limits. Too many people are asking at once; try again in about a minute.");
    assert.deepEqual(sent, ["get_cfr_content", "search_cfr"], "the refused call never reached ecfr.gov");
  } finally {
    fetchMock.mock.restore();
  }
});

test("a 403 block or 429 from ecfr.gov cools the pass-through down instead of asking again", async () => {
  for (const status of [403, 429]) {
    resetFailover();
    resetOriginProbes();
    const fetchMock = originAnswers(() => false);
    try {
      const {namespace} = counterNamespace();
      let answered = 0;
      const {worker, sent} = recordingWorker(() => (answered++ === 0 ? status : null));
      const e = env(namespace, {FAILOVER_PER_MINUTE: "60", FAILOVER_BURST: "10"});
      await worker.fetch(post("search_cfr", {query: "novation"}), e);
      const cooled = await worker.fetch(post("search_cfr", {query: "set-aside"}), e);
      assert.equal(cooled.headers.get(WALL_HEADER), "source");
      assert.match((await cooled.json() as any).result.content[0].text,
        /^The 1102tools copy of eCFR is down right now, so answers come straight from eCFR, and eCFR is limiting requests for now\. This is on the government's side; try again in about (a minute|\d+ minutes)\.$/);
      assert.equal(sent.length, 1, String(status));
    } finally {
      fetchMock.mock.restore();
    }
  }
});
