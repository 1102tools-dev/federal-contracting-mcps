// The origin server's shared Node pieces (deploy/shared/origin-node.ts): the
// answer cache's lifetimes, limits and counts, /health's "cache", and eCFR's
// live-answer cache on the origin server (src/live.ts configureLiveCache).
import assert from "node:assert/strict";
import type {AddressInfo} from "node:net";
import {test} from "node:test";
import {MemoryCache, freshSeconds, originServer} from "../../shared/origin-node.ts";
import {callLiveTool, configureLiveCache, configureLiveGate, liveCacheSeconds, type FetchFn} from "../src/live.ts";

const keep = (seconds: number | string, extra: Record<string, string> = {}) =>
  ({headers: {"Cache-Control": typeof seconds === "number" ? `max-age=${seconds}` : seconds, ...extra}});

test("freshSeconds reads Cache-Control and Expires as the Cache API does", () => {
  const now = Date.parse("2026-12-18T12:00:00Z");
  const h = (init: Record<string, string>) => new Headers(init);
  assert.equal(freshSeconds(h({"Cache-Control": "public, max-age=86400"}), now), 86400);
  assert.equal(freshSeconds(h({"Cache-Control": "max-age=60, s-maxage=600"}), now), 600, "s-maxage wins");
  assert.equal(freshSeconds(h({"Cache-Control": "no-store, max-age=60"}), now), 0);
  assert.equal(freshSeconds(h({"Cache-Control": "private, max-age=60"}), now), 0);
  assert.equal(freshSeconds(h({"Cache-Control": "max-age=60", "Set-Cookie": "a=b"}), now), 0);
  assert.equal(freshSeconds(h({Expires: "Fri, 18 Dec 2026 13:00:00 GMT"}), now), 3600);
  assert.equal(freshSeconds(h({Expires: "Thu, 17 Dec 2026 13:00:00 GMT"}), now), 0);
  assert.equal(freshSeconds(h({Expires: "soon"}), now), 0);
  assert.equal(freshSeconds(h({"Cache-Control": "max-age=60"}), now), 60);
  assert.equal(freshSeconds(h({}), now), 0, "no lifetime, not kept");
});

test("an entry lives only as long as its Cache-Control allows", async () => {
  let now = 1_000_000;
  const cache = new MemoryCache(1 << 20, () => now);
  await cache.put("https://k/rates", new Response("old rates", keep(86400)));
  await cache.put("https://k/none", new Response("no lifetime"));
  await cache.put("https://k/nostore", new Response("x", keep("no-store")));
  assert.equal(await (await cache.match("https://k/rates"))!.text(), "old rates");
  assert.equal(await cache.match("https://k/none"), undefined);
  assert.equal(await cache.match("https://k/nostore"), undefined);
  now += 86_399_000;
  assert.ok(await cache.match("https://k/rates"), "still fresh a second before it expires");
  now += 1000;
  assert.equal(await cache.match("https://k/rates"), undefined, "expired at max-age");
  assert.equal(cache.stats().entries, 0, "an expired entry is dropped when it is looked up");
  assert.equal(cache.stats().bytes, 0);
});

test("expired entries are deleted even if nobody asks for them again", async () => {
  let now = 0;
  const cache = new MemoryCache(1 << 20, () => now);
  await cache.put("https://k/a", new Response("a", keep(10)));
  await cache.put("https://k/b", new Response("b", keep(3600)));
  now = 61_000;
  assert.equal(cache.stats().entries, 1);
  assert.equal(cache.stats().bytes, 2);
});

test("a full cache drops expired entries before fresh ones", async () => {
  let now = 0;
  // 1,800 bytes each (UTF-16): eight fit in 16,000; the ninth needs room.
  const cache = new MemoryCache(16000, () => now);
  await cache.put("https://k/short", new Response("s".repeat(900), keep(1)));
  await cache.put("https://k/long", new Response("l".repeat(900), keep(3600)));
  now = 5000;
  for (let i = 0; i < 7; i++) await cache.put(`https://k/new${i}`, new Response("n".repeat(900), keep(3600)));
  assert.ok(await cache.match("https://k/long"), "the fresh, recently used entry stays");
  assert.equal(await cache.match("https://k/short"), undefined);
  assert.equal(cache.stats().entries, 8);
  assert.ok(cache.stats().bytes <= 16000);
});

test("replacing an entry with an unkeepable answer removes the old one", async () => {
  const cache = new MemoryCache(1 << 20);
  await cache.put("https://k/a", new Response("first", keep(60)));
  await cache.put("https://k/a", new Response("second", keep("no-store")));
  assert.equal(await cache.match("https://k/a"), undefined);
  assert.deepEqual(cache.stats(), {hits: 0, misses: 1, entries: 0, bytes: 0, monitor: {hits: 0, misses: 0}});
});

test("/health on the origin server reports the caches' counts, monitors apart", async () => {
  const cache = new MemoryCache(1 << 20);
  await cache.put("https://k/a", new Response("answer", keep(60)));
  const handler = async (request: Request) => {
    if (new URL(request.url).pathname === "/health") {
      return new Response(JSON.stringify({status: "ok", tools: 3}), {headers: {"Content-Type": "application/json"}});
    }
    await cache.match("https://k/a");
    await cache.match("https://k/missing");
    return new Response("{}", {headers: {"Content-Type": "application/json"}});
  };
  const server = originServer("svc.1102tools.com", handler, {caches: [cache]}, "abc123");
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  const base = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
  try {
    await fetch(`${base}/mcp`, {method: "POST", body: "{}"}).then(r => r.text());
    await fetch(`${base}/mcp`, {method: "POST", body: "{}", headers: {"X-1102tools-Monitor": "1"}}).then(r => r.text());
    const health = await fetch(`${base}/health`);
    assert.equal(health.status, 200);
    assert.equal(health.headers.get("x-1102tools-release"), "abc123");
    assert.deepEqual(await health.json(), {
      status: "ok", tools: 3,
      cache: {hits: 1, misses: 1, entries: 1, bytes: 12, monitor: {hits: 1, misses: 1}},
    });
  } finally {
    await new Promise(resolve => server.close(resolve));
  }
});

test("/health without caches is passed through unchanged", async () => {
  const server = originServer("svc.1102tools.com",
    async () => new Response('{"status":"ok"}', {headers: {"Content-Type": "application/json"}}), {}, "abc123");
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  try {
    const health = await fetch(`http://127.0.0.1:${(server.address() as AddressInfo).port}/health`);
    assert.deepEqual(await health.json(), {status: "ok"});
  } finally {
    await new Promise(resolve => server.close(resolve));
  }
});

test("eCFR live answers: lifetimes by endpoint", () => {
  const now = Date.parse("2026-12-18T12:00:00Z");
  assert.equal(liveCacheSeconds("/api/versioner/v1/full/2020-01-01/title-48.xml", now), 86400, "past dates a day");
  assert.equal(liveCacheSeconds("/api/versioner/v1/structure/2026-12-15/title-48.json", now), 21600, "the last week 6 hours");
  assert.equal(liveCacheSeconds("/api/versioner/v1/ancestry/2026-12-11/title-48.json", now), 21600);
  assert.equal(liveCacheSeconds("/api/versioner/v1/ancestry/2026-12-10/title-48.json", now), 86400);
  assert.equal(liveCacheSeconds("/api/versioner/v1/titles.json", now), 900, "latest dates 15 minutes");
  assert.equal(liveCacheSeconds("/api/admin/v1/agencies.json", now), 86400);
  assert.equal(liveCacheSeconds("/api/search/v1/results", now), 3600);
  assert.equal(liveCacheSeconds("/api/admin/v1/corrections.json", now), 3600);
  assert.equal(liveCacheSeconds("/api/versioner/v1/versions/title-48.json", now), 3600);
});

test("eCFR live answers are kept on the origin server for their lifetime, errors never", async () => {
  let now = Date.parse("2026-12-18T12:00:00Z");
  const urls: string[] = [];
  let fail = false;
  const fetchFn: FetchFn = async input => {
    urls.push(String(input));
    if (fail) return new Response("down", {status: 503});
    return new Response(JSON.stringify({titles: [{number: 48, name: "FAR", up_to_date_as_of: "2026-12-16", reserved: false}]}),
      {headers: {"Content-Type": "application/json"}});
  };
  configureLiveGate(fetchFn, {minIntervalMs: 0, now: () => now});
  const cache = new MemoryCache(1 << 20, () => now);
  configureLiveCache(fetchFn, cache);
  try {
    const first = await callLiveTool("get_latest_date", {title_number: 48}, fetchFn);
    const again = await callLiveTool("get_latest_date", {title_number: 48}, fetchFn);
    assert.deepEqual(again, first);
    assert.equal(urls.length, 1, "the repeat is answered from memory");
    const stats = cache.stats();
    assert.equal(stats.hits, 1);
    assert.equal(stats.entries, 1);
    assert.ok(cache["entries"].keys().next().value!.startsWith("https://live-cache.ecfr.1102tools.com/"), "filed under a fingerprint");
    now += 15 * 60 * 1000;
    fail = true;
    const down = await callLiveTool("get_latest_date", {title_number: 48}, fetchFn);
    assert.equal(down.isError, true, "after 15 minutes the latest date is asked again");
    assert.equal(urls.length, 2);
    assert.equal(cache.stats().entries, 0, "the error is not kept");
    fail = false;
    await callLiveTool("get_latest_date", {title_number: 48}, fetchFn);
    assert.equal(urls.length, 3);
  } finally {
    configureLiveCache(fetchFn, null);
  }
});

test("eCFR live answers: without a configured cache every call goes to eCFR", async () => {
  let calls = 0;
  const fetchFn: FetchFn = async () => {
    calls++;
    return new Response(JSON.stringify({titles: [{number: 48, up_to_date_as_of: "2026-12-16", reserved: false}]}),
      {headers: {"Content-Type": "application/json"}});
  };
  configureLiveGate(fetchFn, {minIntervalMs: 0});
  await callLiveTool("get_latest_date", {title_number: 48}, fetchFn);
  await callLiveTool("get_latest_date", {title_number: 48}, fetchFn);
  assert.equal(calls, 2);
});
