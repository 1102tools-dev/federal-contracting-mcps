// The pass-through (src/live.ts): with the origin server down, the Worker reads
// acquisition.gov live. Checked here, all offline:
// - parsing parity: saved acquisition.gov pages (test/fixtures/live, the
//   package's fixtures) parsed by the Worker and by the copy's loader
//   (scripts/load_acquisition_gov.py, through test/live_parity.py) agree exactly;
// - tool parity: every tool case in test/fixture-cases.json answered live from
//   the fixture recording equals the answer from the copy loaded from that same
//   recording, apart from the pass-through note; PDFs answer with a plain note
//   and the official link instead of text;
// - fetching: few requests per call, a 1102tools user agent, plain errors for
//   timeouts, refusals, limits and moved pages, no redirects off acquisition.gov;
// - the production front (src/index.ts) answering live when the origin server is down.
import assert from "node:assert/strict";
import {mkdtempSync, readFileSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {DatabaseSync} from "node:sqlite";
import {gunzipSync} from "node:zlib";
import {beforeEach, test} from "node:test";
import index from "../src/index.ts";
import {
  GUIDANCE_URLS, RFO_INDEX_URL, clearLiveMemo, liveDatabase, parseHtmlPage, parseIndexPage, pdfUnavailable, urljoin, validatedUrl,
  type FetchFn,
} from "../src/live.ts";
import {LIVE_NOTE, callTool} from "../src/rpc.ts";
import {d1} from "./d1.ts";
import {ROOT, fixtureDatabase, fixtureRecording, runPython} from "./fixture.ts";

const FIXTURES = join(ROOT, "deploy/acquisition-gov/test/fixtures/live");
const PACKAGE_FIXTURES = join(ROOT, "servers/acquisition-gov-mcp/tests/fixtures");
const FETCHED_AT = "2026-10-01T12:00:00+00:00";
const now = () => new Date("2026-10-01T12:00:00Z");

beforeEach(() => clearLiveMemo());

// ---------- parsing parity with the copy's loader ----------

const PAGES = [
  {name: "index", kind: "index", file: join(FIXTURES, "index.html.gz"), url: RFO_INDEX_URL},
  {name: "part 1", kind: "html", file: join(FIXTURES, "part-1.html.gz"), part: 1},
  {name: "part 15", kind: "html", file: join(FIXTURES, "part-15.html.gz"), part: 15},
  {name: "part 52 (package fixture)", kind: "html", file: join(PACKAGE_FIXTURES, "rfo-part-52-2026-09-13.html.gz"), part: 52},
  {name: "faq", kind: "html", file: join(FIXTURES, "faqs.html.gz"), resource: "faq"},
  {name: "policy and guidance", kind: "html", file: join(FIXTURES, "policy-and-guidance.html.gz"), resource: "policy_and_guidance"},
  {name: "part 1 page read as part 2", kind: "html", file: join(FIXTURES, "part-1.html.gz"), part: 2},
  {name: "faq page read as policy", kind: "html", file: join(FIXTURES, "faqs.html.gz"), resource: "policy_and_guidance"},
  {name: "package index fixture", kind: "index", file: join(PACKAGE_FIXTURES, "rfo-index.html"), url: RFO_INDEX_URL},
  {name: "package part 10 fixture", kind: "html", file: join(PACKAGE_FIXTURES, "rfo-part-10.html"), part: 10},
  {name: "package faq fixture", kind: "html", file: join(PACKAGE_FIXTURES, "rfo-guidance.html"), resource: "faq"},
  {name: "part 1 page as the index", kind: "index", file: join(FIXTURES, "part-1.html.gz"), url: RFO_INDEX_URL},
  {name: "misfiled deviation links", kind: "index", file: join(FIXTURES, "misfiled-index.html"), url: RFO_INDEX_URL},
];

const bodyOf = (file: string) => {
  const raw = readFileSync(file);
  return file.endsWith(".gz") ? gunzipSync(raw) : raw;
};

test("saved acquisition.gov pages parse exactly as the copy's loader parses them", async () => {
  const specs = join(mkdtempSync(join(tmpdir(), "acq-live-")), "specs.json");
  writeFileSync(specs, JSON.stringify(PAGES));
  const expected = JSON.parse(runPython([join(ROOT, "deploy/acquisition-gov/test/live_parity.py"), specs], true));
  for (const page of PAGES) {
    const body = bodyOf(page.file);
    const text = new TextDecoder().decode(body);
    const parsed = page.kind === "index" ? await parseIndexPage(text, body.byteLength, page.url!)
      : parseHtmlPage(text, body.byteLength, page.part ?? null, page.resource ?? null);
    const want = expected[page.name];
    if (want.info.error && page.kind === "index") {
      // The loader stops on an index it can't read; the pass-through reports it plainly.
      assert.match(parsed.info.error as string, /index structure was not recognized/, page.name);
      continue;
    }
    assert.deepEqual(JSON.parse(JSON.stringify(parsed)), want, page.name);
  }
});

test("acquisition.gov's misfiled deviation links and known dates are corrected", async () => {
  const body = bodyOf(join(FIXTURES, "misfiled-index.html"));
  const parsed = await parseIndexPage(new TextDecoder().decode(body), body.byteLength, RFO_INDEX_URL);
  const part = (n: number) => parsed.parts!.find(p => p.part === n)!;
  const up = "https://www.acquisition.gov/sites/default/files/page_file_uploads/";
  const p42 = part(42).agency_deviations;
  // SEC's Part 42 link goes through a staging host: listed on the real host, as under Part 9.
  assert.equal(p42.length, 4);
  assert.deepEqual(part(42).warnings, []);
  assert.equal(p42[0].source_url, `${up}SEC_RFO_Deviation_Part-9and42.pdf`);
  assert.equal(p42[0].source_id, part(9).agency_deviations[0].source_id);
  // USDA's Part 42 link points at its Part 12 memo.
  assert.equal(p42[1].source_url, `${up}USDA_RFO_Deviation_Part-42.pdf`);
  assert.match(p42[1].warnings.join(" "), /Part 12 memo/);
  // SSA's Part 43 link points at a memo that doesn't cover Part 43.
  assert.deepEqual(part(43).agency_deviations.map((d: any) => d.source_url), [`${up}SSA_RFO_Deviation_Part-6-11-18-39-43.pdf`]);
  assert.deepEqual(p42.map((d: any) => d.effective_date), [null, null, "2025-11-03", "2026-11-16"]);
});

test("URLs join and validate as urllib and the package do", () => {
  const base = "https://www.acquisition.gov/far-overhaul/far-part-deviation-guide";
  assert.equal(urljoin(base, "/sites/default/files/page_file_uploads/PC_RFO_%20Deviation_Part-1.pdf"),
    "https://www.acquisition.gov/sites/default/files/page_file_uploads/PC_RFO_%20Deviation_Part-1.pdf");
  assert.equal(urljoin(base, "far-overhaul-part-1"), "https://www.acquisition.gov/far-overhaul/far-overhaul-part-1");
  assert.equal(urljoin(base, "../a/./b"), "https://www.acquisition.gov/a/b");
  assert.equal(urljoin(base, "//acquisition.gov/x y"), "https://acquisition.gov/x y");
  assert.equal(urljoin(base, "?page=2#top"), `${base}?page=2#top`);
  assert.equal(validatedUrl("https://WWW.Acquisition.gov./a?b=1#frag"), "https://www.acquisition.gov/a?b=1");
  assert.throws(() => validatedUrl("https://login.staging.acquisition.gov/x.pdf"), /allowlist/);
  assert.throws(() => validatedUrl("http://www.acquisition.gov/"), /HTTPS/);
  assert.throws(() => validatedUrl("https://www.acquisition.gov:8443/"), /ports/);
});

// ---------- tool parity over the fixture recording ----------

/** fetch() over the fixture recording: its bodies, and HTTP 404 where it recorded one. */
function recordingFetch(dir: string, seen: string[] = []): FetchFn {
  const manifest = JSON.parse(readFileSync(join(dir, "manifest.json"), "utf8"));
  return async (input, init) => {
    const url = String(input);
    seen.push(url);
    assert.match(new Headers(init?.headers).get("User-Agent") ?? "", /1102tools/);
    const entry = manifest[`${url} text/html`] ?? manifest[`${url} application/pdf`];
    if (!entry) return new Response("not found", {status: 404, headers: {"Content-Type": "text/html"}});
    if (entry.error) {
      const status = Number(/HTTP (\d{3})/.exec(entry.error)?.[1] ?? 500);
      return new Response("<html>error</html>", {status, headers: {"Content-Type": "text/html; charset=utf-8"}});
    }
    return new Response(readFileSync(join(dir, "bodies", entry.sha256)), {headers: {"Content-Type": `${entry.content_type}; charset=utf-8`}});
  };
}

const copyDb = () => d1(new DatabaseSync(fixtureDatabase(), {readOnly: true}));
const baseEnv = {REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "abc123"};
const liveEnv = (fetch: FetchFn) => ({...baseEnv, DB: liveDatabase({fetch, now}), PASS_THROUGH: true}) as any;
const CASES = (JSON.parse(readFileSync(join(ROOT, "deploy/acquisition-gov/test/fixture-cases.json"), "utf8")) as any[])
  .filter(c => typeof c.tool === "string");
const isPdf = (c: any) => c.tool === "get_rfo_agency_deviation" || (c.tool === "get_rfo_guidance" && c.arguments?.resource === "deviation_guidance");

test("every fixture tool case answered live equals the copy's answer, apart from PDFs", async () => {
  const db = copyDb();
  const fetch = recordingFetch(fixtureRecording());
  assert.ok(CASES.length > 40);
  for (const c of CASES) {
    if (isPdf(c)) continue;
    const copy = await callTool(c.tool, c.arguments ?? {}, {...baseEnv, DB: db} as any) as any;
    const live = await callTool(c.tool, c.arguments ?? {}, liveEnv(fetch)) as any;
    assert.equal(live.isError, copy.isError, c.name);
    if (copy.isError) {
      assert.equal(live.content[0].text, copy.content[0].text, c.name);
      continue;
    }
    const warnings = live.structuredContent.warnings as string[];
    assert.equal(warnings.at(-1), LIVE_NOTE, c.name);
    assert.deepEqual({...live.structuredContent, warnings: warnings.slice(0, -1)}, copy.structuredContent, c.name);
  }
});

test("a PDF answered live says its text isn't available right now and links the official PDF", async () => {
  const db = copyDb();
  const fetch = recordingFetch(fixtureRecording());
  let checked = 0;
  for (const c of CASES.filter(isPdf)) {
    const copy = await callTool(c.tool, c.arguments ?? {}, {...baseEnv, DB: db} as any) as any;
    const live = await callTool(c.tool, c.arguments ?? {}, liveEnv(fetch)) as any;
    assert.equal(live.isError, copy.isError, c.name);
    if (copy.isError) {
      assert.equal(live.content[0].text, copy.content[0].text, c.name);
      continue;
    }
    const want = copy.structuredContent, got = live.structuredContent;
    assert.equal(got.source_url, want.source_url, c.name);
    assert.equal(got.source_id, want.source_id, c.name);
    assert.ok(got.warnings.includes(pdfUnavailable(want.source_url)), c.name);
    assert.equal(got.warnings.at(-1), LIVE_NOTE, c.name);
    assert.equal(got.text_extraction_status, "not_retrieved", c.name);
    assert.equal(got.content_sha256, null, c.name);
    assert.equal(got.retrieved_at, null, c.name);
    if (c.tool === "get_rfo_agency_deviation") {
      for (const key of ["agency", "far_parts", "source_kind", "index_occurrence", "duplicate_index_entries"]) assert.deepEqual(got[key], want[key], `${c.name}: ${key}`);
      assert.deepEqual([got.page_numbered_text, got.returned_characters, got.total_pages, got.index_retrieved_at], ["", 0, null, FETCHED_AT], c.name);
    } else {
      assert.deepEqual([got.content, got.total_characters, got.heading], ["", 0, want.heading], c.name);
    }
    checked++;
  }
  assert.ok(checked > 10);
});

// ---------- fetching ----------

test("each call fetches at most two pages, one at a time; pages are shared while fresh", async () => {
  const seen: string[] = [];
  const fetch = recordingFetch(fixtureRecording(), seen);
  const env = liveEnv(fetch);
  const count = async (name: string, args: Record<string, unknown>) => {
    const before = seen.length;
    await callTool(name, args, env);
    return seen.slice(before);
  };
  assert.deepEqual(await count("list_rfo_parts", {}), [RFO_INDEX_URL]);
  assert.deepEqual(await count("list_rfo_agency_deviations", {part: 10}), [], "the index is kept in memory");
  clearLiveMemo();
  assert.deepEqual(await count("get_rfo_part", {part: 11}), [`${RFO_INDEX_URL}/far-overhaul-part-11`, RFO_INDEX_URL], "a missing part reads the index");
  clearLiveMemo();
  assert.deepEqual(await count("get_rfo_guidance", {resource: "deviation_guidance"}), [], "PDFs are not fetched");
  clearLiveMemo();
  const deviations = await callTool("list_rfo_agency_deviations", {part: 10}, env) as any;
  clearLiveMemo();
  assert.deepEqual(await count("get_rfo_agency_deviation", {source_id: deviations.structuredContent.results[0].source_id}), [RFO_INDEX_URL]);
  // Repeated questions within a few minutes cost acquisition.gov one request.
  clearLiveMemo();
  const before = seen.length;
  for (let i = 0; i < 5; i++) await callTool("get_rfo_part", {part: 10}, env);
  assert.equal(seen.length - before, 1);
});

const pageResponse = (status: number, body = "<html></html>", headers: Record<string, string> = {}) =>
  new Response(body, {status, headers: {"Content-Type": "text/html; charset=utf-8", ...headers}});

async function liveError(fetch: FetchFn, name = "get_rfo_part", args: Record<string, unknown> = {part: 10}): Promise<string> {
  clearLiveMemo();
  const result = await callTool(name, args, liveEnv(fetch)) as any;
  assert.equal(result.isError, true, JSON.stringify(result));
  return result.content[0].text;
}

test("acquisition.gov failures are explained plainly", async () => {
  const prefix = "Error executing tool get_rfo_part: ";
  assert.equal(await liveError(async () => pageResponse(503)),
    prefix + "Acquisition.gov isn't responding right now. This is on the government's side; try again in a few minutes.");
  assert.equal(await liveError(async () => pageResponse(429)),
    prefix + "Acquisition.gov is limiting requests right now. This is on the government's side; wait a few minutes before trying again.");
  assert.equal(await liveError(async () => pageResponse(403)),
    prefix + "Acquisition.gov refused this request right now. This is on the government's side; try again later, or read the page on acquisition.gov.");
  const timeout = async () => { throw Object.assign(new Error("timed out"), {name: "TimeoutError"}); };
  assert.equal(await liveError(timeout), prefix + "Acquisition.gov isn't responding right now. This is on the government's side; try again in a few minutes.");
  assert.equal(await liveError(async () => { throw new TypeError("fetch failed"); }),
    prefix + "Acquisition.gov isn't responding right now. This is on the government's side; try again in a few minutes.");
  // A page that isn't the part (a maintenance page served with 200), or isn't HTML.
  assert.equal(await liveError(async () => pageResponse(200, "<main><h1>Site maintenance</h1></main>")),
    prefix + "Acquisition.gov sent this page in a form that couldn't be read. Try again later, or read it on acquisition.gov.");
  assert.equal(await liveError(async () => pageResponse(200, "{}", {"Content-Type": "application/json"})),
    prefix + "Acquisition.gov sent this page in a form that couldn't be read. Try again later, or read it on acquisition.gov.");
  // An index that no longer has the cards the tools read.
  assert.equal(await liveError(async () => pageResponse(200, "<main><h1>FAR Parts</h1></main>"), "list_rfo_parts", {}),
    "Error executing tool list_rfo_parts: Acquisition.gov's index page has changed in a way this server can't read yet, so no results can be confirmed. Read the index on acquisition.gov.");
  // A part with no page, and the index unreachable too: the page's own error.
  assert.equal(await liveError(async () => pageResponse(404)),
    prefix + "Acquisition.gov doesn't have this page right now; it may have moved. Check acquisition.gov directly.");
});

test("redirects stay on acquisition.gov, at most three", async () => {
  const seen: string[] = [];
  const offsite = async (input: string) => {
    seen.push(String(input));
    return new Response(null, {status: 302, headers: {Location: "https://example.com/part-10"}});
  };
  assert.match(await liveError(offsite as FetchFn), /couldn't be read/);
  assert.equal(seen.length, 1, "the off-site location is never requested");
  let hops = 0;
  const loop = async () => new Response(null, {status: 301, headers: {Location: `/far-overhaul/x${++hops}`}});
  assert.match(await liveError(loop), /couldn't be read/);
  assert.equal(hops, 4);
  // A redirect within acquisition.gov is followed, and the final URL is reported.
  const part10 = readFileSync(join(PACKAGE_FIXTURES, "rfo-part-10.html"));
  clearLiveMemo();
  const moved = await callTool("get_rfo_part", {part: 10}, liveEnv(async (input) =>
    String(input).endsWith("part-10") ? new Response(null, {status: 301, headers: {Location: "/far-overhaul/part-10-new"}}) : pageResponse(200, part10.toString()))) as any;
  assert.equal(moved.structuredContent.source_url, "https://www.acquisition.gov/far-overhaul/part-10-new");
});

test("an oversized page is refused without reading it all", async () => {
  const big = async () => pageResponse(200, "x", {"Content-Length": String(6 * 1024 * 1024)});
  assert.match(await liveError(big), /couldn't be read/);
});

// ---------- the production front with the origin server down ----------

let originN = 0;
const productionEnv = () => ({
  ...baseEnv, DB: {prepare() { throw new Error("D1 must not be read"); }},
  ORIGIN_URL: `https://acquisition-gov-origin-live-${++originN}.test`, ORIGIN_SECRET: "s3cret",
}) as any;

async function withFetch<T>(fake: typeof fetch, run: () => Promise<T>): Promise<T> {
  const real = globalThis.fetch;
  globalThis.fetch = fake;
  try { return await run(); } finally { globalThis.fetch = real; }
}

test("with the origin server down, the Worker answers live from acquisition.gov", async () => {
  const recording = recordingFetch(fixtureRecording());
  const fake = (async (input: string | URL | Request, init?: RequestInit) => {
    const url = String(input instanceof Request ? input.url : input);
    if (url.includes("acquisition-gov-origin")) throw new TypeError("fetch failed");
    return recording(url, init);
  }) as typeof fetch;
  const request = new Request("https://acquisition-gov.1102tools.com/mcp", {
    method: "POST", headers: {"Content-Type": "application/json", Accept: "application/json, text/event-stream"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_rfo_part", arguments: {part: 10}}}),
  });
  const response = await withFetch(fake, () => index.fetch(request, productionEnv()));
  assert.equal(response.headers.get("X-1102tools-Backend"), "pass-through");
  const body = JSON.parse(await response.text());
  assert.equal(body.result.isError, false, body.result.content[0].text);
  assert.equal(body.result.structuredContent.source_url, `${RFO_INDEX_URL}/far-overhaul-part-10`);
  assert.equal(body.result.structuredContent.warnings.at(-1), LIVE_NOTE);
  assert.match(body.result.structuredContent.content, /10\.001 Policy/);
  const health = await withFetch(fake, () => index.fetch(new Request("https://acquisition-gov.1102tools.com/health"), productionEnv()));
  assert.equal(health.status, 200);
  const status = JSON.parse(await health.text());
  assert.equal(status.status, "ok");
  assert.equal(status.mode, "pass_through");
  assert.equal(GUIDANCE_URLS.deviation_guidance.endsWith(".pdf"), true);
});
