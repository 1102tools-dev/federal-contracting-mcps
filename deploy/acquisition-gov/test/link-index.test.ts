// The link index (src/link-index.ts): titles, numbers and links the pass-through
// answers from while the origin server is down. Checked here, all offline:
// - building it from the fixture copy: every source the tools read by key, the
//   RFO index's cards and deviations, section titles, and no document text;
//   its size against the saved full acquisition.gov index page;
// - failover parity: every tool case in test/fixture-cases.json answered from
//   the index (and live only for page text) equals the copy's answer, apart
//   from the note; list, lookup and PDF-link answers fetch nothing;
// - a missing, stale or unreadable index leaves the live pass-through as it was;
// - the Durable Object store, the cron refresh from the origin server, the
//   origin server's /link-index, and the production front in both states.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {join} from "node:path";
import {DatabaseSync} from "node:sqlite";
import {gunzipSync} from "node:zlib";
import {beforeEach, test} from "node:test";
import index from "../src/index.ts";
import {
  LINK_INDEX_FORMAT, LINK_INDEX_MAX_AGE_MS, LinkIndexStore, buildLinkIndex, clearLinkIndexMemo, readLinkIndex,
  refreshLinkIndex, validLinkIndex, type LinkIndex,
} from "../src/link-index.ts";
import {RFO_INDEX_URL, clearLiveMemo, liveDatabase, parseHtmlPage, parseIndexPage, pdfUnavailable, type FetchFn} from "../src/live.ts";
import {originHandler} from "../src/origin.ts";
import {LIVE_NOTE, callTool, indexNote} from "../src/rpc.ts";
import {d1} from "./d1.ts";
import {ROOT, fixtureDatabase, fixtureRecording} from "./fixture.ts";

beforeEach(() => {
  clearLiveMemo();
  clearLinkIndexMemo();
});

const copyDb = () => d1(new DatabaseSync(fixtureDatabase(), {readOnly: true}));
const baseEnv = {REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "abc123"};
let built: LinkIndex | undefined;
const fixtureIndex = async (): Promise<LinkIndex> => structuredClone(built ??= (await buildLinkIndex(copyDb()))!);
/** The recording's fetch time: live reads are stamped with it, as the copy's were. */
const now = () => new Date("2026-10-01T12:00:00Z");
/** The fixture index, dated an hour before `now` (the copy itself was loaded today). */
const recentIndex = async () => ({...await fixtureIndex(), as_of: "2026-10-01T11:00:00+00:00"});

/** fetch() over the fixture recording, as test/live.test.ts reads it. */
function recordingFetch(seen: string[] = []): FetchFn {
  const dir = fixtureRecording();
  const manifest = JSON.parse(readFileSync(join(dir, "manifest.json"), "utf8"));
  return async input => {
    const url = String(input);
    seen.push(url);
    const entry = manifest[`${url} text/html`] ?? manifest[`${url} application/pdf`];
    if (!entry) return new Response("not found", {status: 404, headers: {"Content-Type": "text/html"}});
    if (entry.error) {
      const status = Number(/HTTP (\d{3})/.exec(entry.error)?.[1] ?? 500);
      return new Response("<html>error</html>", {status, headers: {"Content-Type": "text/html; charset=utf-8"}});
    }
    return new Response(readFileSync(join(dir, "bodies", entry.sha256)), {headers: {"Content-Type": `${entry.content_type}; charset=utf-8`}});
  };
}

const failoverEnv = (fetch: FetchFn, saved: LinkIndex | null, now: () => Date) =>
  ({...baseEnv, DB: liveDatabase({fetch, now, savedIndex: async () => saved}), PASS_THROUGH: true}) as any;

const CASES = (JSON.parse(readFileSync(join(ROOT, "deploy/acquisition-gov/test/fixture-cases.json"), "utf8")) as any[])
  .filter(c => typeof c.tool === "string");
const isPdf = (c: any) => c.tool === "get_rfo_agency_deviation" || (c.tool === "get_rfo_guidance" && c.arguments?.resource === "deviation_guidance");

/** Every string in a JSON value. */
const strings = (value: unknown): string[] =>
  typeof value === "string" ? [value] : Array.isArray(value) ? value.flatMap(strings)
    : value && typeof value === "object" ? Object.values(value).flatMap(strings) : [];

// ---------- building it ----------

test("the link index built from the copy holds every source, card and deviation, with titles and links only", async () => {
  const ix = await fixtureIndex();
  assert.ok(validLinkIndex(ix));
  const sqlite = new DatabaseSync(fixtureDatabase(), {readOnly: true});
  const current = (sqlite.prepare("SELECT value FROM meta WHERE key = 'current'").get() as any).value;
  const snapshot = sqlite.prepare("SELECT id, completed_at FROM snapshots WHERE id = ?").get(current) as any;
  assert.equal(ix.format, LINK_INDEX_FORMAT);
  assert.equal(ix.snapshot, snapshot.id);
  assert.equal(ix.as_of, snapshot.completed_at);
  const keys = Object.keys(ix.sources).sort();
  assert.deepEqual(keys, ["guidance:faq", "guidance:policy_and_guidance", "index", ...Array.from({length: 53}, (_, i) => `part:${i + 1}`)].sort());
  const indexDoc = (sqlite.prepare("SELECT doc FROM sources WHERE snapshot = ? AND key = 'index'").get(current) as any).doc;
  assert.equal(ix.index_parts.length, (sqlite.prepare("SELECT count(*) AS n FROM index_parts WHERE doc = ?").get(indexDoc) as any).n);
  assert.equal(ix.index_deviations.length, (sqlite.prepare("SELECT count(*) AS n FROM index_deviations WHERE doc = ?").get(indexDoc) as any).n);
  assert.ok(ix.index_deviations.length > 0);
  for (const d of ix.index_deviations) assert.match(d.url, /^https:\/\/www\.acquisition\.gov\//);
  // A page the copy read has its section titles; a part with no page keeps its error.
  assert.ok(ix.sources["part:10"].headings!.some(([key]) => key.startsWith("10.001")));
  assert.match(ix.sources["part:11"].error!, /HTTP 404/);
  assert.equal(ix.sources["part:11"].headings, undefined);
  // No document text: no PDF sources, no streams, and none of a page's body lines.
  assert.ok(!keys.some(k => k.startsWith("pdf:") || k === "guidance:deviation_guidance"));
  const json = JSON.stringify(ix);
  const doc = (sqlite.prepare("SELECT doc FROM sources WHERE snapshot = ? AND key = 'part:10'").get(current) as any).doc;
  const text = (sqlite.prepare("SELECT group_concat(body, '') AS t FROM chunks WHERE doc = ? AND stream = 'text'").get(doc) as any).t as string;
  const titles = new Set(ix.sources["part:10"].headings!.map(([key]) => key));
  const bodyLines = text.split("\n").filter(line => line.length > 30 && !titles.has(line.toLowerCase()));
  assert.ok(bodyLines.length >= 2, String(bodyLines));
  for (const line of bodyLines) assert.ok(!json.includes(JSON.stringify(line).slice(1, -1)), `page text in the index: ${line.slice(0, 60)}`);
  assert.ok(Math.max(...strings(ix).map(s => s.length)) < 1000);
});

test("a full-size index (the saved acquisition.gov index page, every part's titles) stays under 3 MB", async () => {
  const page = gunzipSync(readFileSync(join(ROOT, "deploy/acquisition-gov/test/fixtures/live/index.html.gz")));
  const parsed = await parseIndexPage(new TextDecoder().decode(page), page.byteLength, RFO_INDEX_URL);
  const headings = (file: string, part: number) => {
    const body = gunzipSync(readFileSync(join(ROOT, "deploy/acquisition-gov/test/fixtures/live", file)));
    return parseHtmlPage(new TextDecoder().decode(body), body.byteLength, part, null).headings!.map(([, key, start, end]) => [key, start, end]);
  };
  // Part 15, one of the longest, stands in for every part.
  const titles = headings("part-15.html.gz", 15) as [string, number, number][];
  const source = (key: string) => ({final_url: `https://www.acquisition.gov/${key}`, source_id: "model-part-0123456789abcdef0123",
    retrieved_at: "2026-12-19T09:41:00+00:00", content_sha256: "0".repeat(64), error: null,
    info: {issuance_date: "2025-05-02", updated_date: "2025-08-15", text_error: null}, headings: titles});
  let seq = 0;
  const full: LinkIndex = {
    format: LINK_INDEX_FORMAT, snapshot: 1, as_of: "2026-12-19T10:20:00+00:00",
    sources: {index: {...source("index"), headings: undefined, info: parsed.info}, ...Object.fromEntries(Array.from({length: 53}, (_, i) => [`part:${i + 1}`, source(`part-${i + 1}`)]))},
    index_parts: parsed.parts!.map((p, ordinal) => {
      const {agency_deviations: _deviations, ...item} = p;
      return {ordinal, part: p.part, updated_date: p.updated_date, deviations: p.agency_deviations.length, item};
    }),
    index_deviations: parsed.parts!.flatMap(p => p.agency_deviations.map((d: any) => ({seq: seq++, part: p.part, agency: d.agency, source_id: d.source_id, url: d.source_url, item: d}))),
  };
  assert.ok(validLinkIndex(full));
  const bytes = new TextEncoder().encode(JSON.stringify(full)).byteLength;
  assert.ok(full.index_deviations.length > 1000, String(full.index_deviations.length));
  assert.ok(bytes < 3 * 1024 * 1024, `${bytes} bytes`);
  console.log(JSON.stringify({event: "link_index_size", parts: full.index_parts.length, deviations: full.index_deviations.length, bytes}));
});

// ---------- failover answers ----------

// Calls the index answers alone: nothing is fetched.
const indexOnly = (c: any, copy: any) => copy.isError || isPdf(c) || c.tool === "list_rfo_parts" || c.tool === "list_rfo_agency_deviations";

test("every fixture tool case answered in failover equals the copy's answer; only page text is read live", async () => {
  const ix = await recentIndex();
  const db = copyDb();
  let fromIndex = 0, live = 0;
  for (const c of CASES) {
    clearLiveMemo();
    const seen: string[] = [];
    const copy = await callTool(c.tool, c.arguments ?? {}, {...baseEnv, DB: db} as any) as any;
    const got = await callTool(c.tool, c.arguments ?? {}, failoverEnv(recordingFetch(seen), ix, now)) as any;
    assert.equal(got.isError, copy.isError, `${c.name}: ${got.content[0].text.slice(0, 200)}`);
    if (indexOnly(c, copy)) {
      assert.deepEqual(seen, [], `${c.name}: answered from the index without fetching`);
      fromIndex++;
    } else {
      assert.ok(!seen.includes(RFO_INDEX_URL), `${c.name}: the RFO index comes from the link index`);
      assert.ok(seen.length <= 1, `${c.name}: ${seen}`);
      live++;
    }
    if (copy.isError) {
      assert.equal(got.content[0].text, copy.content[0].text, c.name);
      continue;
    }
    const want = copy.structuredContent, answer = got.structuredContent;
    const warnings = answer.warnings as string[];
    assert.equal(warnings.at(-1), indexOnly(c, copy) ? indexNote(ix.as_of) : LIVE_NOTE, c.name);
    if (!isPdf(c)) {
      assert.deepEqual({...answer, warnings: warnings.slice(0, -1)}, want, c.name);
      continue;
    }
    // PDFs: the official link, from the index, in place of text.
    assert.equal(answer.source_url, want.source_url, c.name);
    assert.equal(answer.source_id, want.source_id, c.name);
    assert.ok(warnings.includes(pdfUnavailable(want.source_url)), c.name);
    assert.equal(answer.text_extraction_status, "not_retrieved", c.name);
    if (c.tool === "get_rfo_agency_deviation") {
      for (const key of ["agency", "far_parts", "source_kind", "index_occurrence", "duplicate_index_entries", "index_retrieved_at"]) {
        assert.deepEqual(answer[key], want[key], `${c.name}: ${key}`);
      }
    }
  }
  assert.ok(fromIndex > 60 && live > 5, `${fromIndex} from the index, ${live} live`);
  console.log(JSON.stringify({event: "failover_cases", from_index: fromIndex, live}));
});

test("the index answers a part with no page and a section that isn't there; a found section is read live", async () => {
  const ix = await recentIndex();
  const seen: string[] = [];
  const env = failoverEnv(recordingFetch(seen), ix, now);
  const missing = await callTool("get_rfo_part", {part: 11}, env) as any;
  assert.match(missing.content[0].text, /FAR part 11 has no RFO model page on Acquisition\.gov\. Parts with model pages in the official RFO index: /);
  const absent = await callTool("get_rfo_part", {part: 10, section: "10.999"}, env) as any;
  assert.match(absent.content[0].text, /section '10\.999' was not found in the official source/);
  const guidance = await callTool("get_rfo_guidance", {resource: "faq", heading: "no such heading anywhere"}, env) as any;
  assert.match(guidance.content[0].text, /was not found in the official source/);
  assert.deepEqual(seen, []);
  const found = await callTool("get_rfo_part", {part: 10, section: "10.001"}, env) as any;
  assert.equal(found.isError, false, found.content[0].text);
  assert.deepEqual(seen, [`${RFO_INDEX_URL}/far-overhaul-part-10`]);
  assert.equal(found.structuredContent.warnings.at(-1), LIVE_NOTE);
  assert.match(found.structuredContent.content, /10\.001/);
});

test("a missing, stale or unreadable index leaves the live pass-through as it was", async () => {
  const ix = await recentIndex();
  const asOf = Date.parse(ix.as_of);
  const cases: [string, LinkIndex | null, () => Date, (() => Promise<LinkIndex | null>)?][] = [
    ["missing", null, now],
    ["stale", ix, () => new Date(asOf + LINK_INDEX_MAX_AGE_MS + 60_000)],
    ["from the future", ix, () => new Date(asOf - 86_400_000)],
    ["unreadable", ix, now, async () => { throw new Error("storage unavailable"); }],
  ];
  for (const [name, saved, now, reader] of cases) {
    clearLiveMemo();
    const seen: string[] = [];
    const env = {...baseEnv, DB: liveDatabase({fetch: recordingFetch(seen), now, savedIndex: reader ?? (async () => saved)}), PASS_THROUGH: true} as any;
    const result = await callTool("list_rfo_parts", {}, env) as any;
    assert.equal(result.isError, false, name);
    assert.equal(result.structuredContent.warnings.at(-1), LIVE_NOTE, name);
    assert.deepEqual(seen, [RFO_INDEX_URL], name);
  }
});

// ---------- keeping it on Cloudflare ----------

function memoryStorage() {
  const data = new Map<string, unknown>();
  return {
    data,
    async get(key: string | string[]): Promise<any> {
      return Array.isArray(key) ? new Map(key.filter(k => data.has(k)).map(k => [k, data.get(k)])) : data.get(key);
    },
    async put(entries: Record<string, unknown>) { for (const [k, v] of Object.entries(entries)) data.set(k, v); },
    async delete(keys: string[]) { let n = 0; for (const k of keys) n += Number(data.delete(k)); return n; },
  };
}

function namespace(store: LinkIndexStore, calls: string[] = []) {
  return {
    idFromName: (name: string) => name,
    get: () => ({fetch: (input: string, init?: RequestInit) => {
      calls.push(init?.method ?? "GET");
      return store.fetch(new Request(input, init));
    }}),
  };
}

test("the Durable Object keeps the index in chunks, skips an index it already has, and drops chunks it no longer needs", async () => {
  const storage = memoryStorage();
  const store = new LinkIndexStore({storage});
  const put = (body: string, snapshot: number, asOf = "2026-12-19T10:00:00+00:00") => store.fetch(new Request("https://link-index/current",
    {method: "PUT", body, headers: {"X-Snapshot": String(snapshot), "X-As-Of": asOf}}));
  assert.equal((await store.fetch(new Request("https://link-index/current"))).status, 404);
  const big = JSON.stringify({pad: "x".repeat(700_000)});
  assert.equal((await put(big, 1)).headers.get("X-Result"), "stored");
  assert.equal([...storage.data.keys()].filter(k => k.startsWith("chunk:")).length, 3);
  assert.equal(await (await store.fetch(new Request("https://link-index/current"))).text(), big);
  assert.equal((await put(big, 1)).headers.get("X-Result"), "unchanged");
  assert.equal((await put("{}", 2)).headers.get("X-Result"), "stored");
  assert.deepEqual([...storage.data.keys()].filter(k => k.startsWith("chunk:")), ["chunk:0"]);
  assert.equal(await (await store.fetch(new Request("https://link-index/current"))).text(), "{}");
  assert.equal((await put("{}", Number.NaN)).status, 400);
  assert.equal((await store.fetch(new Request("https://link-index/current", {method: "POST"}))).status, 405);
});

test("the origin server serves /link-index from its copy, GET only; everything else is the Worker", async () => {
  const handler = originHandler({...baseEnv, DB: copyDb()} as any);
  const response = await handler(new Request("https://acquisition-gov.1102tools.com/link-index"));
  assert.equal(response.status, 200);
  assert.equal(response.headers.get("Cache-Control"), "no-store");
  assert.deepEqual(JSON.parse(await response.text()), await fixtureIndex());
  assert.equal((await handler(new Request("https://acquisition-gov.1102tools.com/link-index", {method: "POST", body: "{}"}))).status, 405);
  const health = await handler(new Request("https://acquisition-gov.1102tools.com/health"));
  assert.equal(JSON.parse(await health.text()).status, "ok");
});

test("the cron refresh stores the origin server's index, and keeps the stored one when the origin fails", async () => {
  const handler = originHandler({...baseEnv, DB: copyDb()} as any);
  const storage = memoryStorage();
  const calls: string[] = [];
  const env = {ORIGIN_URL: "https://acquisition-gov-origin.test", ORIGIN_SECRET: "s3cret", LINK_INDEX: namespace(new LinkIndexStore({storage}), calls)};
  const asked: string[] = [];
  const origin = (async (input: string | URL | Request, init?: RequestInit) => {
    asked.push(`${String(input)} ${new Headers(init?.headers).get("X-Origin-Auth")}`);
    return handler(new Request(String(input).replace("acquisition-gov-origin.test", "acquisition-gov.1102tools.com"), init));
  }) as typeof fetch;
  assert.equal(await refreshLinkIndex(env, origin), "stored");
  assert.deepEqual(asked, ["https://acquisition-gov-origin.test/link-index s3cret"]);
  assert.equal(await refreshLinkIndex(env, origin), "unchanged");
  assert.deepEqual(await readLinkIndex(env), await fixtureIndex());
  const before = new Map(storage.data);
  assert.equal(await refreshLinkIndex(env, (async () => new Response("gone", {status: 404})) as typeof fetch), "origin_error");
  assert.equal(await refreshLinkIndex(env, (async () => { throw new TypeError("fetch failed"); }) as typeof fetch), "origin_unreachable");
  assert.equal(await refreshLinkIndex(env, (async () => new Response('{"format":1}')) as typeof fetch), "invalid");
  assert.equal(await refreshLinkIndex(env, (async () => new Response("not json")) as typeof fetch), "invalid");
  assert.equal(await refreshLinkIndex(env, (async () => new Response("x", {headers: {"Content-Length": String(64 * 1024 * 1024)}})) as typeof fetch), "too_large");
  assert.deepEqual(storage.data, before);
  assert.equal(await refreshLinkIndex({}, origin), "not_configured");
});

// ---------- the production front ----------

let originN = 0;
const productionEnv = (linkIndex?: unknown) => ({
  ...baseEnv, DB: {prepare() { throw new Error("D1 must not be read"); }},
  ORIGIN_URL: `https://acquisition-gov-origin-index-${++originN}.test`, ORIGIN_SECRET: "s3cret",
  ...(linkIndex ? {LINK_INDEX: linkIndex} : {}),
}) as any;

async function withFetch<T>(fake: typeof fetch, run: () => Promise<T>): Promise<T> {
  const real = globalThis.fetch;
  globalThis.fetch = fake;
  try { return await run(); } finally { globalThis.fetch = real; }
}

const toolCall = (name: string, args: Record<string, unknown>) => new Request("https://acquisition-gov.1102tools.com/mcp", {
  method: "POST", headers: {"Content-Type": "application/json", Accept: "application/json, text/event-stream"},
  body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}}),
});

/** A stored index whose as-of date is an hour ago (the front reads the real clock). */
async function storedIndex(calls: string[]) {
  const ix = await fixtureIndex();
  ix.as_of = new Date(Date.now() - 3_600_000).toISOString().replace(/\.\d+Z$/, "+00:00");
  const store = new LinkIndexStore({storage: memoryStorage()});
  await store.fetch(new Request("https://link-index/current", {method: "PUT", body: JSON.stringify(ix),
    headers: {"X-Snapshot": String(ix.snapshot), "X-As-Of": ix.as_of}}));
  return {ix, ns: namespace(store, calls)};
}

test("with the origin server down, the Worker answers lists from the link index without calling acquisition.gov", async () => {
  const calls: string[] = [];
  const {ix, ns} = await storedIndex(calls);
  const seen: string[] = [];
  const fake = (async (input: string | URL | Request) => {
    const url = String(input instanceof Request ? input.url : input);
    seen.push(url);
    throw new TypeError("fetch failed");
  }) as typeof fetch;
  const response = await withFetch(fake, () => index.fetch(toolCall("list_rfo_agency_deviations", {part: 10}), productionEnv(ns)));
  assert.equal(response.headers.get("X-1102tools-Backend"), "pass-through");
  const body = JSON.parse(await response.text());
  assert.equal(body.result.isError, false, body.result.content[0].text);
  assert.equal(body.result.structuredContent.warnings.at(-1), indexNote(ix.as_of));
  assert.match(indexNote(ix.as_of), /^This answer comes from a list of titles, numbers and links as of/);
  assert.ok(body.result.structuredContent.results.length > 0);
  assert.ok(seen.every(url => url.includes("acquisition-gov-origin")), seen.join(" "));
  assert.deepEqual(calls, ["GET"]);
});

test("with the origin server up, the link index is never read", async () => {
  const calls: string[] = [];
  const {ns} = await storedIndex(calls);
  const res = await withFetch((async () => new Response('{"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":"{}"}],"isError":false}}',
    {headers: {"Content-Type": "application/json", "X-1102tools-Release": "abc123"}})) as typeof fetch,
  () => index.fetch(toolCall("list_rfo_parts", {}), productionEnv(ns)));
  assert.equal(res.headers.get("X-1102tools-Backend"), "origin");
  assert.deepEqual(calls, []);
});

test("the scheduled handler refreshes the link index", async () => {
  const waited: Promise<unknown>[] = [];
  const asked: string[] = [];
  const env = productionEnv(namespace(new LinkIndexStore({storage: memoryStorage()})));
  await withFetch((async (input: string | URL | Request) => {
    asked.push(String(input));
    return new Response("unavailable", {status: 503});
  }) as typeof fetch, async () => {
    await index.scheduled!({} as any, env, {waitUntil: (p: Promise<unknown>) => waited.push(p)} as any);
    assert.deepEqual(await Promise.all(waited), ["origin_error"]);
  });
  assert.deepEqual(asked, [`${env.ORIGIN_URL}/link-index`]);
});
