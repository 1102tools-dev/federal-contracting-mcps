// The failover pace (deploy/shared/edge.ts) on the production front
// (src/index.ts): with the origin server down, reads of acquisition.gov are
// paced for all users together, a page this isolate kept costs nothing, and a
// 429 or 403 block from acquisition.gov starts a cooldown. All offline: the site
// is a saved page.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {join} from "node:path";
import {gunzipSync} from "node:zlib";
import {beforeEach, test} from "node:test";
import {WALL_HEADER, resetFailover, resetOriginProbes} from "../../shared/edge.ts";
import {RateCounter} from "../../shared/rate-counter.ts";
import index from "../src/index.ts";
import {RFO_INDEX_URL, clearLiveMemo} from "../src/live.ts";
import {ROOT} from "./fixture.ts";

const INDEX_PAGE = gunzipSync(readFileSync(join(ROOT, "deploy/acquisition-gov/test/fixtures/live/index.html.gz")));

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
const productionEnv = (RATE_COUNTER: unknown) => ({
  REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "abc123", RATE_COUNTER,
  DB: {prepare() { throw new Error("D1 must not be read"); }},
  ORIGIN_URL: `https://acquisition-gov-origin-failover-${++originN}.test`, ORIGIN_SECRET: "s3cret",
  FAILOVER_PER_MINUTE: "1", FAILOVER_BURST: "1",
}) as any;
const listParts = () => new Request("https://acquisition-gov.1102tools.com/mcp", {
  method: "POST", headers: {"Content-Type": "application/json", Accept: "application/json, text/event-stream", "CF-Connecting-IP": "198.51.100.7"},
  body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "list_rfo_parts", arguments: {}}}),
});

/** Runs with the origin server up or down and acquisition.gov answering `siteStatus`; returns the site URLs read. */
async function withSite<T>(originUp: boolean, siteStatus: () => number, run: (site: string[]) => Promise<T>): Promise<T> {
  const site: string[] = [];
  const real = globalThis.fetch;
  globalThis.fetch = (async (input: string | URL | Request) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url.includes("acquisition-gov-origin-failover")) {
      if (!originUp) throw new TypeError("fetch failed");
      return new Response('{"jsonrpc":"2.0","id":1,"result":{"content":[],"isError":false}}',
        {headers: {"Content-Type": "application/json", "X-1102tools-Release": "abc123"}});
    }
    site.push(url);
    const status = siteStatus();
    return status === 200
      ? new Response(INDEX_PAGE, {headers: {"Content-Type": "text/html; charset=utf-8"}})
      : new Response("<html>no</html>", {status, headers: {"Content-Type": "text/html"}});
  }) as typeof fetch;
  try { return await run(site); } finally { globalThis.fetch = real; }
}

beforeEach(() => { resetFailover(); resetOriginProbes(); clearLiveMemo(); });

test("with the origin server up, no call takes a failover turn", async () => {
  const {namespace, reached} = counterNamespace();
  await withSite(true, () => 200, async (site) => {
    for (let i = 0; i < 3; i++) assert.equal((await index.fetch(listParts(), productionEnv(namespace))).headers.get("X-1102tools-Backend"), "origin");
    assert.equal(site.length, 0);
  });
  assert.equal(reached.filter(name => name === "failover").length, 0);
});

test("with the origin server down, reads of acquisition.gov are paced for everyone together", async () => {
  const {namespace, reached} = counterNamespace();
  await withSite(false, () => 200, async (site) => {
    const first = await index.fetch(listParts(), productionEnv(namespace));
    assert.equal(first.headers.get("X-1102tools-Backend"), "pass-through");
    assert.equal((await first.json() as any).result.isError, false);
    assert.deepEqual(site, [RFO_INDEX_URL]);
    // The index this isolate kept answers again without a read, so it takes no turn.
    const kept = await index.fetch(listParts(), productionEnv(namespace));
    assert.equal((await kept.json() as any).result.isError, false);
    assert.equal(reached.filter(name => name === "failover").length, 1);
    // A call that must read the site again is over the pace (1 a minute) and never reaches it.
    clearLiveMemo();
    const over = await index.fetch(listParts(), productionEnv(namespace));
    assert.equal(over.headers.get(WALL_HEADER), "failover");
    assert.equal((await over.json() as any).result.content[0].text,
      "The 1102tools copy of Acquisition.gov is down right now, so answers come straight from acquisition.gov, which we pace to stay within its limits. Too many people are asking at once; try again in about a minute.");
    assert.equal(site.length, 1);
  });
});

test("a 403 block or 429 from acquisition.gov cools the pass-through down instead of asking again", async () => {
  for (const status of [403, 429]) {
    resetFailover();
    resetOriginProbes();
    clearLiveMemo();
    const {namespace} = counterNamespace();
    await withSite(false, () => status, async (site) => {
      const env = {...productionEnv(namespace), FAILOVER_PER_MINUTE: "30", FAILOVER_BURST: "5"};
      const refused = await index.fetch(listParts(), env);
      assert.equal((await refused.json() as any).result.isError, true);
      const cooled = await index.fetch(listParts(), env);
      assert.equal(cooled.headers.get(WALL_HEADER), "source");
      assert.match((await cooled.json() as any).result.content[0].text, /acquisition\.gov is limiting requests for now\. This is on the government's side/);
      assert.equal(site.length, 1, String(status));
    });
  }
});
