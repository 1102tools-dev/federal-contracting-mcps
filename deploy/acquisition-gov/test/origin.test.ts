// Production: every call goes to the origin server; with it down there is no
// Cloudflare copy, and tool calls read acquisition.gov live (test/live.test.ts).
import assert from "node:assert/strict";
import {test} from "node:test";
import index from "../src/index.ts";

let n = 0;
const env = () => ({
  DB: {prepare() { throw new Error("D1 must not be read"); }, async batch() { throw new Error("D1 must not be read"); }},
  REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "abc123",
  ORIGIN_URL: `https://acquisition-gov-origin-${++n}.test`, ORIGIN_SECRET: "s3cret",
}) as any;
const call = (name: string) => new Request("https://acquisition-gov.1102tools.com/mcp", {
  method: "POST",
  headers: {"Content-Type": "application/json", Accept: "application/json, text/event-stream"},
  body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: {}}}),
});

async function withFetch<T>(fake: typeof fetch, run: () => Promise<T>): Promise<T> {
  const real = globalThis.fetch;
  globalThis.fetch = fake;
  try { return await run(); } finally { globalThis.fetch = real; }
}

test("with the origin server up, tool calls are answered there", async () => {
  const seen: string[] = [];
  const res = await withFetch((async (url: string, init: RequestInit) => {
    seen.push(`${url} ${new Headers(init.headers).get("X-Origin-Auth")}`);
    return new Response('{"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":"{}"}],"isError":false}}',
      {headers: {"Content-Type": "application/json", "X-1102tools-Release": "abc123"}});
  }) as typeof fetch, () => index.fetch(call("list_rfo_parts"), env()));
  assert.equal(res.headers.get("X-1102tools-Backend"), "origin");
  assert.equal(seen.length, 1);
  assert.ok(seen[0].endsWith("/mcp s3cret"));
});

test("with the origin server and acquisition.gov both down, a tool call says acquisition.gov isn't responding", async () => {
  const seen: string[] = [];
  const res = await withFetch((async (url: string) => { seen.push(String(url)); throw new TypeError("fetch failed"); }) as typeof fetch,
    () => index.fetch(call("list_rfo_parts"), env()));
  const body = JSON.parse(await res.text());
  assert.equal(res.headers.get("X-1102tools-Backend"), "pass-through");
  assert.equal(body.result.isError, true);
  assert.equal(body.result.content[0].text, "Error executing tool list_rfo_parts: Acquisition.gov isn't responding right now. "
    + "This is on the government's side; try again in a few minutes.");
  assert.ok(seen.some(url => url.startsWith("https://www.acquisition.gov/far-overhaul/far-part-deviation-guide")));
  // A fallback-capable server: /health says it answers as a pass-through, not that it is down.
  const health = await withFetch((async () => { throw new TypeError("fetch failed"); }) as typeof fetch,
    () => index.fetch(new Request("https://acquisition-gov.1102tools.com/health"), env()));
  assert.equal(health.status, 200);
  const status = JSON.parse(await health.text());
  assert.equal(status.mode, "pass_through");
  assert.equal(status.origin.reason, "origin_unreachable");
});
