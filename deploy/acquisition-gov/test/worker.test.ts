// The Worker over a real snapshot: the small recording test/fixture_recording.py
// writes, loaded by scripts/load_acquisition_gov.py --replay into SQLite and
// read through a D1-shaped adapter. Tool-by-tool parity with the Python server
// is scripts/parity.py; this covers the contract, snapshot handling, D1 use,
// failures, the HTTP edge and the Python string helpers.
// The fixture copy is built (or named) by test/fixture.ts.
import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import {copyFileSync, existsSync, mkdtempSync, readFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {DatabaseSync} from "node:sqlite";
import {mock, test} from "node:test";
import {fileURLToPath} from "node:url";
import {TURNED_AWAY_HEADER} from "../../shared/edge.ts";
import worker, {callTool, handleMessage} from "../src/worker.ts";
import {casefold} from "../src/casefold.ts";
import {dumps} from "../src/pyjson.ts";
import {cpLen, cpSlice, pySorted, splitlines, squash, strip} from "../src/text.ts";
import {NO_EFFECTIVE_DATE, OVERRIDES, TOOLS, plainSourceError, plainWarning, plainWarnings} from "../src/tools.ts";
import {d1} from "./d1.ts";
import {fixtureDatabase} from "./fixture.ts";

const ROOT = fileURLToPath(new URL("../../../", import.meta.url));
const read = (path: string) => readFileSync(new URL(path, import.meta.url), "utf8");
const SERVER = JSON.parse(read("../../../servers/acquisition-gov-mcp/server.json"));
const FETCHED_AT = "2026-10-01T12:00:00+00:00";
const UPLOADS = "https://www.acquisition.gov/sites/default/files/page_file_uploads";

const FIXTURE = fixtureDatabase();
/** A private copy of the fixture database, so tests can change it. */
function copy() {
  const path = join(mkdtempSync(join(tmpdir(), "acquisition-gov-copy-")), "d1.sqlite");
  copyFileSync(FIXTURE, path);
  const sqlite = new DatabaseSync(path);
  return {sqlite, db: d1(sqlite)};
}

const db = d1(new DatabaseSync(FIXTURE, {readOnly: true}));
const env = (allow = true, DB: unknown = db) => ({DB, REQUEST_LIMITER: {limit: async () => ({success: allow})}, RELEASE_SHA: "abc123"}) as any;
const call = async (name: string, args: Record<string, unknown>, DB: unknown = db) => await callTool(name, args, env(true, DB)) as any;
const data = async (name: string, args: Record<string, unknown>, DB: unknown = db) => {
  const result = await call(name, args, DB);
  assert.equal(result.isError, false, result.content[0].text);
  assert.equal(result.content[0].text, dumps(result.structuredContent, 2));
  return result.structuredContent;
};
const errorText = async (name: string, args: Record<string, unknown>) => {
  const result = await call(name, args);
  assert.equal(result.isError, true);
  assert.equal(result.structuredContent, undefined);
  return result.content[0].text as string;
};
const post = (body: unknown, headers: Record<string, string> = {}) =>
  new Request("https://acquisition-gov.1102tools.com/mcp", {method: "POST", headers: {"Content-Type": "application/json", Accept: "application/json, text/event-stream", ...headers}, body: typeof body === "string" ? body : JSON.stringify(body)});

// ---------- contract and protocol ----------

test("tools/list is the reviewed contract, verbatim", async () => {
  const contract = JSON.parse(read("../tools-contract.json"));
  assert.deepEqual(TOOLS, contract);
  const list = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/list"}, env()) as any;
  assert.equal(JSON.stringify(list.result.tools), JSON.stringify(contract));
  assert.equal(TOOLS.length, 5);
  for (const tool of TOOLS) assert.doesNotMatch(tool.description, /\blive\b/i, `${tool.name} promises live data`);
});

test("initialize matches the Python server", async () => {
  const init = await handleMessage({jsonrpc: "2.0", id: 1, method: "initialize", params: {protocolVersion: "2025-11-25", capabilities: {}, clientInfo: {name: "t", version: "1"}}}, env());
  assert.equal(dumps(init), `{"jsonrpc":"2.0","id":1,"result":{"capabilities":{"experimental":{},"prompts":{"listChanged":false},"resources":{"listChanged":false,"subscribe":false},"tools":{"listChanged":false}},"protocolVersion":"2025-11-25","serverInfo":{"name":"acquisition-gov","version":"${SERVER.version}"}}}`);
  const unknown = await handleMessage({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "nope", arguments: {}}}, env()) as any;
  assert.equal(dumps(unknown.result), `{"content":[{"text":"There's no tool named 'nope' on this server. Check the tool list for the right name.","type":"text"}],"isError":true}`);
});

// ---------- the snapshot ----------

test("answers come from the snapshot and carry its fetch times", async () => {
  const parts = await data("list_rfo_parts", {});
  assert.deepEqual([parts.count, parts.retrieved_at, parts.results.map((p: any) => p.part)], [2, FETCHED_AT, [10, 12]]);
  const part = await data("get_rfo_part", {part: 10, section: "10.001 policy"});
  assert.deepEqual([part.retrieved_at, part.content, part.issuance_date], [FETCHED_AT, "10.001 Policy\nThis is fixture model text, not codified FAR text.", "2025-05-02"]);
  assert.equal(await errorText("get_rfo_part", {part: 11}), "Error executing tool get_rfo_part: FAR part 11 has no RFO model page on Acquisition.gov. "
    + "Parts with model pages in the official RFO index: 10, 12.");
  const deviations = await data("list_rfo_agency_deviations", {part: 10});
  assert.deepEqual(deviations.results.map((d: any) => d.retrieved_at), [FETCHED_AT, FETCHED_AT, FETCHED_AT]);
  const nsf = deviations.results[2];
  const pdf = await data("get_rfo_agency_deviation", {source_id: nsf.source_id});
  assert.deepEqual([pdf.source_url, pdf.total_pages, pdf.page_end, pdf.index_retrieved_at], [`${UPLOADS}/NASA_RFO_Deviation_Part-10.pdf`, 3, 3, FETCHED_AT]);
  assert.match(pdf.page_numbered_text, /^\[Page 1\]\n/);
});

test("one D1 round trip per call; two for a section, heading or agency filter", async () => {
  const trips = async (name: string, args: Record<string, unknown>) => {
    const start = db.log.length;
    await call(name, args);
    const statements = db.log.slice(start);
    for (const s of statements) assert.ok(s.values.length <= 100, "D1 allows 100 bound parameters");
    return new Set(statements.map(s => s.batch)).size;
  };
  const gsa = (await data("list_rfo_agency_deviations", {agency: "general services", limit: 1})).results[0].source_id;
  assert.equal(await trips("list_rfo_parts", {}), 1);
  assert.equal(await trips("list_rfo_parts", {agency: "aeronautics"}), 2);
  assert.equal(await trips("get_rfo_part", {part: 12}), 1);
  assert.equal(await trips("get_rfo_part", {part: 12, section: "12.101 policy."}), 2);
  assert.equal(await trips("get_rfo_part", {part: 11}), 2, "a missing part reads the index's parts");
  assert.equal(await trips("list_rfo_agency_deviations", {part: 10}), 1);
  assert.equal(await trips("list_rfo_agency_deviations", {agency: "aeronautics"}), 2);
  assert.equal(await trips("get_rfo_agency_deviation", {source_id: gsa, page_start: 1, page_end: 25}), 1);
  assert.equal(await trips("get_rfo_guidance", {resource: "deviation_guidance"}), 1);
  assert.equal(await trips("get_rfo_guidance", {resource: "deviation_guidance", heading: "background"}), 2);
  assert.equal(await trips("get_rfo_part", {part: "x"}), 0);
});

test("a page reads only the text rows it overlaps", async () => {
  const {sqlite, db: local} = copy();
  // Re-split part 12's text into 10-character rows.
  const doc = sqlite.prepare("SELECT doc FROM sources WHERE key = 'part:12' AND snapshot = (SELECT value FROM meta WHERE key = 'current')").get()!.doc as string;
  const text = (sqlite.prepare("SELECT group_concat(body, '') AS t FROM (SELECT body FROM chunks WHERE doc = ? AND stream = 'text' ORDER BY seq)").get(doc)!.t) as string;
  sqlite.prepare("DELETE FROM chunks WHERE doc = ? AND stream = 'text'").run(doc);
  for (let i = 0; i * 10 < text.length; i++) {
    sqlite.prepare("INSERT INTO chunks (doc, stream, seq, start, length, body) VALUES (?, 'text', ?, ?, ?, ?)").run(doc, i, i * 10, Math.min(10, text.length - i * 10), text.slice(i * 10, i * 10 + 10));
  }
  const whole = await data("get_rfo_part", {part: 12}, local);
  assert.equal(whole.content, text.slice(0, 20000));
  const start = local.log.length;
  const page = await data("get_rfo_part", {part: 12, cursor: "15", max_characters: 1000}, local);
  assert.equal(page.content, text.slice(15, 1015));
  const rows = local.log.slice(start).find(s => s.sql.includes("start < ?"))!;
  assert.deepEqual(rows.values.slice(-2), [1015, 15]);
});

test("readers see only the current snapshot; a switch is one statement", async () => {
  const {sqlite, db: local} = copy();
  const before = await data("list_rfo_parts", {}, local);
  // A newer snapshot whose index fetch time differs; switching meta.current moves every reader.
  sqlite.exec(`INSERT INTO sources SELECT 99, key, url, final_url, source_id, '2026-10-02T00:00:00+00:00', content_sha256, error, doc
    FROM sources WHERE snapshot = (SELECT value FROM meta WHERE key = 'current')`);
  assert.equal((await data("list_rfo_parts", {}, local)).retrieved_at, before.retrieved_at);
  sqlite.exec("UPDATE meta SET value = '99' WHERE key = 'current'");
  assert.equal((await data("list_rfo_parts", {}, local)).retrieved_at, "2026-10-02T00:00:00+00:00");
});

test("no snapshot or a D1 failure is a generic tool error without arguments in logs", async () => {
  const logged: string[] = [];
  const original = console.log;
  console.log = (line: string) => logged.push(line);
  try {
    const {sqlite, db: empty} = copy();
    sqlite.exec("DELETE FROM meta");
    assert.equal((await call("list_rfo_parts", {agency: "secret-agency"}, empty)).content[0].text,
      "Error executing tool list_rfo_parts: Acquisition.gov data is temporarily unavailable. Try again in a minute.");
    let attempts = 0;
    const fail = () => { attempts++; throw new Error("D1 down secret"); };
    const broken = {prepare: fail, batch: fail};
    const result = await call("get_rfo_part", {part: 9, section: "secret-section"}, broken);
    assert.deepEqual([result.isError, result.structuredContent], [true, undefined]);
    assert.equal(result.content[0].text, "Error executing tool get_rfo_part: Acquisition.gov data is temporarily unavailable. Try again in a minute.");
    assert.equal(attempts, 2, "one quiet retry");
  } finally {
    console.log = original;
  }
  // One line per failed call, with a category and never the error text.
  assert.equal(logged.length, 2);
  assert.deepEqual(logged.map(line => JSON.parse(line).reason), ["no_data", "Error"]);
  for (const line of logged) {
    assert.equal(JSON.parse(line).event, "tool_failed");
    assert.ok(!line.includes("secret"));
    assert.ok(!line.includes("D1 down"));
  }
});

test("a D1 hiccup is retried once quietly; an empty snapshot is not retried", async () => {
  const logged: string[] = [];
  const original = console.log;
  console.log = (line: string) => logged.push(line);
  try {
    let failures = 1;
    const flaky = {
      prepare: (sql: string) => db.prepare(sql),
      batch: (statements: any) => { if (failures-- > 0) throw new Error("D1_ERROR: Network connection lost."); return db.batch(statements); },
    };
    const result = await call("list_rfo_parts", {}, flaky);
    assert.equal(result.isError, false, result.content[0].text);
    assert.equal(failures, -1, "the first try failed");
    assert.equal(logged.length, 0);
    const {sqlite, db: empty} = copy();
    sqlite.exec("DELETE FROM meta");
    let batches = 0;
    const counting = {prepare: (sql: string) => empty.prepare(sql), batch: (statements: any) => { batches++; return empty.batch(statements); }};
    assert.match((await call("list_rfo_parts", {}, counting)).content[0].text, /temporarily unavailable/);
    assert.equal(batches, 1, "no retry when there is no snapshot");
    assert.equal(logged.length, 1);
  } finally {
    console.log = original;
  }
});

// ---------- HTTP ----------

test("HTTP edge: health, docs, origin, rate limit, methods, body limits, message kinds", async () => {
  const url = "https://acquisition-gov.1102tools.com";
  const health = await worker.fetch(new Request(`${url}/health`), env());
  assert.deepEqual(await health.json(), {status: "ok", tools: 5, release_sha: "abc123", admission: {processing: 16, waiting: 200, total: 216, deadline_seconds: 55}});
  const unset = await worker.fetch(new Request(`${url}/health`), {...env(), RELEASE_SHA: undefined});
  assert.equal((await unset.json() as any).release_sha, "development");
  assert.equal((await worker.fetch(new Request(`${url}/`), env())).status, 200);
  assert.equal((await worker.fetch(new Request(`${url}/nope`), env())).status, 404);
  assert.equal((await worker.fetch(post({jsonrpc: "2.0", method: "notifications/initialized"}), env())).status, 202);
  assert.equal((await worker.fetch(post({}, {Origin: "https://evil.example"}), env())).status, 403);
  assert.equal((await worker.fetch(post({}), env(false))).status, 429);
  const limited = await worker.fetch(post({jsonrpc: "2.0", id: 3, method: "tools/call", params: {name: "list_rfo_parts", arguments: {}}}), env(false));
  assert.equal(limited.status, 200);
  assert.equal(limited.headers.get(TURNED_AWAY_HEADER), "1");
  const turned = await limited.json() as any;
  assert.equal(turned.result.isError, true);
  assert.match(turned.result.content[0].text, /^You've reached the hosted Acquisition\.gov limit of 120 calls per minute from your connection\. /);
  assert.equal((await worker.fetch(new Request(`${url}/mcp`), env())).status, 405);
  assert.equal((await worker.fetch(post("{"), env())).status, 400);
  assert.equal((await worker.fetch(post("x".repeat(70000)), env())).status, 413);
  const response = await worker.fetch(post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "list_rfo_parts", arguments: {part: 10}}}), env());
  const body = JSON.parse(await response.text());
  assert.deepEqual(Object.keys(body.result), ["content", "isError", "structuredContent"]);
});

const META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}};
const modern = (method: string, params: Record<string, unknown> = {}, headers: Record<string, string> = {}) =>
  post({jsonrpc: "2.0", id: 7, method, params: {...params, _meta: META}},
    {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": method, ...(typeof params.name === "string" ? {"Mcp-Name": params.name} : {}), ...headers});

test("2026-07-28 tool calls and listen streams", async () => {
  const stamp = `"_meta":{"io.modelcontextprotocol/serverInfo":{"name":"acquisition-gov","version":"${SERVER.version}"}}`;
  const result = JSON.parse(await (await worker.fetch(modern("tools/call", {name: "get_rfo_part", arguments: {part: 10}}), env())).text());
  assert.deepEqual(Object.keys(result.result), ["content", "isError", "resultType", "structuredContent", "_meta"]);
  const error = await (await worker.fetch(modern("tools/call", {name: "get_rfo_part", arguments: {part: 11}}), env())).text();
  assert.ok(error.endsWith(`"isError":true,"resultType":"complete",${stamp}}}`));
  // Fake timers, so the stream's 15-second keepalive does not hold the test open.
  mock.timers.enable({apis: ["setTimeout"]});
  try {
    const response = await worker.fetch(modern("subscriptions/listen", {notifications: {toolsListChanged: true}}), env());
    assert.equal(response.headers.get("Content-Type"), "text/event-stream");
    const reader = response.body!.getReader();
    const first = new TextDecoder().decode((await reader.read()).value);
    assert.match(first, /^event: message\r\ndata: \{"jsonrpc":"2.0","method":"notifications\/subscriptions\/acknowledged"/);
    await new Promise(resolve => setImmediate(resolve));
    await reader.cancel();
  } finally {
    mock.timers.reset();
  }
});

// ---------- Python string helpers ----------

test("casefold, whitespace, splitlines, code points and sorting match Python", () => {
  assert.equal(casefold("Stra\u00dfe \u03a3\u0391\u03a3 \ufb01x \u13a0 \u01c5"), "strasse \u03c3\u03b1\u03c3 fix \u13a0 \u01c6");
  assert.equal(strip("\x1c\u3000 a b \x85"), "a b");
  assert.equal(squash("  a\t\u2003b\nc  "), "a b c");
  assert.equal(squash("\ufeffa"), "\ufeffa", "U+FEFF is not whitespace in Python");
  assert.deepEqual(splitlines("a\r\nb\rc\x1cd\u2028e\n"), ["a", "b", "c", "d", "e"]);
  assert.deepEqual([splitlines(""), splitlines("\n"), splitlines("a\n\nb")], [[], [""], ["a", "", "b"]]);
  assert.equal(cpLen("a\u{1f600}b"), 3);
  assert.equal(cpSlice("a\u{1f600}bc", 1, 3), "\u{1f600}b");
  assert.deepEqual(pySorted(["b", "\u{1f600}", "\uffff", "B"]), ["B", "b", "\uffff", "\u{1f600}"]);
});

test("timestamp letterhead precedes the attached original's standalone date", async () => {
  const source_id = "agency-deviation-20da883fc4477be46f14";
  for (const page_end of [7, 8]) {
    const result = await data("get_rfo_agency_deviation", {source_id, page_start: 7, page_end});
    assert.equal(result.issuance_date, "2026-02-20");
  }
  const original = await data("get_rfo_agency_deviation", {source_id, page_start: 8, page_end: 8});
  assert.equal(original.issuance_date, "2025-09-26");
});

test("explicit effective-date sentence is returned only in its selected range", async () => {
  const source_id = "agency-deviation-20da883fc4477be46f14";
  const result = await data("get_rfo_agency_deviation", {source_id, page_start: 2, page_end: 2});
  assert.equal(result.effective_date, "2026-02-01");
  const other = await data("get_rfo_agency_deviation", {source_id, page_start: 1, page_end: 1});
  assert.equal(other.effective_date, null);
});

test("a hand-checked effective date wins over the PDF's; a missing one says date not stated", async () => {
  const source_id = "agency-deviation-20da883fc4477be46f14";
  const plain = await data("get_rfo_agency_deviation", {source_id, page_start: 1, page_end: 1});
  assert.equal(plain.effective_date, null);
  assert.ok(plain.warnings.includes(NO_EFFECTIVE_DATE));
  const dates = OVERRIDES.effective_dates as Record<string, string>;
  dates[plain.source_url] = "2026-11-16";
  try {
    for (const page_end of [1, 2]) {
      const fixed = await data("get_rfo_agency_deviation", {source_id, page_start: 1, page_end});
      assert.equal(fixed.effective_date, "2026-11-16");
      assert.ok(!fixed.warnings.includes(NO_EFFECTIVE_DATE));
    }
  } finally {
    delete dates[plain.source_url];
  }
});

// Three affected official PDFs saved as three-page excerpts, for bounded regressions.
for (const name of ["doe-part19", "hhs-amendment3", "nasa-part13"]) {
  test(`saved ${name} PDF: loader and Worker match Python for selected ranges`, async () => {
    const project = join(ROOT, "servers/acquisition-gov-mcp");
    const python = process.env.ACQ_PYTHON ?? join(project, ".venv/bin/python");
    const recording = JSON.parse(execFileSync(python, [join(ROOT, "deploy/acquisition-gov/test/content_round_pdf.py"), name], {encoding: "utf8"}));
    const {sqlite, db: sampleDb} = copy();
    sqlite.exec(recording.sql);
    sqlite.prepare("UPDATE sources SET doc = 'content-round-sample' WHERE key = ?").run(`pdf:${UPLOADS}/NASA_RFO_Deviation_Part-10.pdf`);
    const source = (await data("list_rfo_agency_deviations", {part: 10}, sampleDb)).results[2];
    for (const range of recording.ranges) {
      const actual = await data("get_rfo_agency_deviation", {source_id: source.source_id, page_start: range.start, page_end: range.end}, sampleDb);
      const [text, status, warnings, fields, total, end] = range.expected;
      assert.equal(actual.page_numbered_text, text);
      assert.equal(actual.text_extraction_status, status);
      assert.deepEqual(actual.warnings, fields.effective_date === null ? [...warnings, NO_EFFECTIVE_DATE] : warnings);
      for (const [key, value] of Object.entries(fields)) assert.equal(actual[key], value, key);
      assert.equal(actual.total_pages, total);
      assert.equal(actual.page_end, end);
    }
    sqlite.close();
  });
}

test("a page the loader read with OCR is labeled and never a complete extraction", async () => {
  const {sqlite, db: local} = copy();
  const source = (await data("list_rfo_agency_deviations", {part: 10}, local)).results[2];
  const doc = sqlite.prepare("SELECT doc FROM sources WHERE key = ? AND snapshot = (SELECT value FROM meta WHERE key = 'current')")
    .get(`pdf:${UPLOADS}/NASA_RFO_Deviation_Part-10.pdf`)!.doc as string;
  const before = await data("get_rfo_agency_deviation", {source_id: source.source_id, page_start: 1, page_end: 1}, local);
  assert.equal(before.text_extraction_status, "complete");
  sqlite.prepare("UPDATE pages SET failure = 'OCR' WHERE doc = ? AND page = 1").run(doc);
  const ocr = await data("get_rfo_agency_deviation", {source_id: source.source_id, page_start: 1, page_end: 1}, local);
  assert.equal(ocr.text_extraction_status, "partial");
  assert.equal(ocr.page_numbered_text, before.page_numbered_text);
  assert.ok(ocr.warnings.includes("Page 1 text was recovered with OCR from the page image; recognition errors are possible. Check the official PDF before relying on exact wording."));
  assert.ok(!ocr.warnings.some((w: string) => w.includes("extraction failed")));
  // Words missing from a kept text layer (no OCR to recover them) are partial too.
  sqlite.prepare("UPDATE pages SET failure = 'Some words are missing' WHERE doc = ? AND page = 1").run(doc);
  const sparse = await data("get_rfo_agency_deviation", {source_id: source.source_id, page_start: 1, page_end: 1}, local);
  assert.equal(sparse.text_extraction_status, "partial");
  assert.ok(sparse.warnings.includes("Page 1 extraction failed: Some words are missing."));
  sqlite.close();
});

test("audit section phrasing FAR 10.001 resolves the exact section", async () => {
  for (const section of ["FAR 10.001", "Section 10.001", "§ 10.001"]) {
    assert.equal((await data("get_rfo_part", {part: 10, section})).content,
      "10.001 Policy\nThis is fixture model text, not codified FAR text.");
  }
  assert.match(await errorText("get_rfo_part", {part: 10, section: "FAR 10.0010"}), /was not found/);
});

// ---------- get_rfo_part corrects slightly-off inputs (as the package does) ----------

const POLICY = "10.001 Policy\nThis is fixture model text, not codified FAR text.";

test("max_characters outside 1000-40000 is clamped with a warning", async () => {
  for (const [value, used, shown] of [[300, 1000, "300"], [-5, 1000, "-5"], [100000, 40000, "100000"], ["100000000000000000000", 40000, "100000000000000000000"]] as const) {
    const result = await data("get_rfo_part", {part: 12, max_characters: value});
    assert.ok(result.content.length > 0 && result.content.length <= used);
    assert.ok(result.warnings.includes(`max_characters ${shown} is outside 1000 through 40000; ${used} was used.`), shown);
  }
  for (const value of [1000, 40000]) {
    assert.ok(!(await data("get_rfo_part", {part: 12, max_characters: value})).warnings.some((w: string) => w.includes("max_characters")));
  }
});

test("section citations with prefixes or paragraph cites resolve the base section", async () => {
  for (const section of ["10.001(a)(2)", "10.001 (a)", "FAR 10.001(b)(1)(i)", "far part 10.001", "48 CFR 10.001",
    "48 C.F.R. § 10.001(c)", "§10.001(a)", "§§ 10.001", "Section 10.001.", "FAR §10.001"]) {
    const result = await data("get_rfo_part", {part: 10, section});
    assert.deepEqual([result.content, result.section], [POLICY, section]);
    assert.ok(!result.warnings.some((w: string) => w.includes("was read instead")));
  }
});

test("a section from another part reads that part; real misses stay errors", async () => {
  const result = await data("get_rfo_part", {part: 15, section: "FAR 10.001(a)"});
  assert.deepEqual([result.far_parts, result.content], [[10], POLICY]);
  assert.ok(result.warnings.includes("Section 10.001 is in FAR part 10, so part 10 was read instead of part 15."));
  assert.equal(await errorText("get_rfo_part", {part: 10, section: "10.999(a)"}),
    "Error executing tool get_rfo_part: section '10.999(a)' was not found in the official source (searched for section 10.999).");
  // A part number outside 1-53 is not followed; the requested part is searched.
  assert.equal(await errorText("get_rfo_part", {part: 10, section: "99.101"}),
    "Error executing tool get_rfo_part: section '99.101' was not found in the official source.");
});

test("a missing part without index parts keeps the fetch error, in plain words", async () => {
  const {sqlite, db: bare} = copy();
  sqlite.exec("DELETE FROM index_parts");
  const result = await call("get_rfo_part", {part: 11}, bare);
  assert.equal(result.isError, true);
  // The stored text is "Acquisition.gov returned HTTP 404: <!DOCTYPE html>...": never shown as is.
  assert.equal(result.content[0].text, "Error executing tool get_rfo_part: Acquisition.gov doesn't have this page right now; "
    + "it may have moved. Check acquisition.gov directly.");
  sqlite.close();
});

test("stored source errors and PDF warnings read as plain words", () => {
  assert.equal(plainSourceError("Acquisition.gov returned HTTP 403 for this page."), "Acquisition.gov refused this request right now. "
    + "This is on the government's side; try again later, or read the page on acquisition.gov.");
  assert.match(plainSourceError("Acquisition.gov returned HTTP 503: <html>busy</html>"), /^Acquisition.gov isn't responding right now\./);
  assert.match(plainSourceError("Acquisition.gov returned HTTP 429 for this page."), /^Acquisition.gov is limiting requests right now\./);
  assert.equal(plainSourceError("The government's Acquisition.gov API isn't responding right now (error 503). This is on the government's side; try again in a few minutes."),
    "The government's Acquisition.gov API isn't responding right now (it answered with an error). This is on the government's side; try again in a few minutes.");
  assert.match(plainSourceError("Network error calling Acquisition.gov: ConnectTimeout"), /^Acquisition.gov isn't responding right now\./);
  for (const raw of ["Unexpected Content-Type 'text/html' from Acquisition.gov.", "HTML parsing exceeded its 40-second time budget.",
    "Acquisition.gov content exceeds the 5000000-byte limit.", "The returned HTML could not be verified as FAR Overhaul Part 5."]) {
    assert.equal(plainSourceError(raw), "Acquisition.gov sent this page in a form that couldn't be read. Try again later, or read it on acquisition.gov.");
  }
  assert.match(plainSourceError("The Acquisition.gov index structure was not recognized; no results can be confirmed."), /^Acquisition.gov's index page has changed/);
  assert.equal(plainWarning("Page 3 extraction failed: KeyError."), "Page 3 couldn't be read; consult the official PDF for its text.");
  assert.equal(plainWarning("Page 4 OCR failed: TimeoutError."), "Page 4 couldn't be read from its image either; consult the official PDF for its text.");
  assert.match(plainWarning("Page 5 outlined-text check failed: ValueError."), /^Page 5 couldn't be fully checked for missing words/);
  assert.equal(plainWarning("PDF parsing failed: PdfReadError: EOF marker not found"), "The PDF couldn't be read. Consult the official PDF on acquisition.gov.");
  assert.equal(plainWarning("Selected pages contain no extractable text and may be scanned images."), "Selected pages contain no extractable text and may be scanned images.");
});

test("audit State filter excludes United States Treasury token", async () => {
  const {sqlite, db: stateDb} = copy();
  const doc = sqlite.prepare("SELECT doc FROM sources WHERE key = 'index' AND snapshot = (SELECT value FROM meta WHERE key = 'current')").get()!.doc as string;
  const info = JSON.parse(sqlite.prepare("SELECT info FROM docs WHERE id = ?").get(doc)!.info as string);
  info.agencies = [["Department of State (DOS)", "department of state dos", "dos"],
    ["United States Department of Treasury", "united states department of treasury", null]];
  sqlite.prepare("UPDATE docs SET info = ? WHERE id = ?").run(JSON.stringify(info), doc);
  sqlite.prepare("UPDATE index_deviations SET agency = CASE WHEN agency LIKE '%Aeronautics%' THEN 'Department of State (DOS)' ELSE 'United States Department of Treasury' END WHERE doc = ?").run(doc);
  assert.equal((await data("list_rfo_agency_deviations", {agency: "State"}, stateDb)).count, 1);
  sqlite.close();
});

// ---------- Audit R12: edge cache isolation, headers, readPdf, D1 speed ----------

function memoryCache() {
  const store = new Map<string, Response>();
  return {
    store,
    cache: {
      async match(key: Request) {
        return store.get(key.url)?.clone();
      },
      async put(key: Request, response: Response) {
        store.set(key.url, response.clone());
      },
    },
  };
}

test("edge cache isolates 2025 handshake and 2026-07-28 modern eras and validates headers first", async () => {
  const {store, cache} = memoryCache();
  const prevCaches = (globalThis as any).caches;
  (globalThis as any).caches = {default: cache};
  try {
    const legacyReq = () => post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "list_rfo_parts", arguments: {part: 10}}});
    const modernReq = (extraHeaders: Record<string, string> = {}) =>
      modern("tools/call", {name: "list_rfo_parts", arguments: {part: 10}}, extraHeaders);

    // 1. Legacy miss populates handshake variant with 600s TTL.
    const r1 = await worker.fetch(legacyReq(), env());
    assert.equal(r1.status, 200);
    assert.equal(r1.headers.get("X-1102tools-Cache"), "miss");
    const b1 = await r1.json() as any;
    assert.deepEqual(Object.keys(b1.result), ["content", "isError", "structuredContent"]);

    // 2. Modern call with same args must NOT hit legacy cache; must carry _meta and resultType.
    const r2 = await worker.fetch(modernReq(), env());
    assert.equal(r2.status, 200);
    assert.equal(r2.headers.get("X-1102tools-Cache"), "miss");
    const b2 = await r2.json() as any;
    assert.deepEqual(Object.keys(b2.result), ["content", "isError", "resultType", "structuredContent", "_meta"]);

    // 3. Subsequent hits stay isolated per era.
    const r3 = await worker.fetch(legacyReq(), env());
    assert.equal(r3.headers.get("X-1102tools-Cache"), "hit");
    assert.deepEqual(Object.keys((await r3.json() as any).result), ["content", "isError", "structuredContent"]);

    const r4 = await worker.fetch(modernReq(), env());
    assert.equal(r4.headers.get("X-1102tools-Cache"), "hit");
    assert.deepEqual(Object.keys((await r4.json() as any).result), ["content", "isError", "resultType", "structuredContent", "_meta"]);

    // 4. Invalid headers on cached args must still be rejected before cache lookup.
    const badModern = await worker.fetch(modernReq({"Mcp-Name": "wrong_tool"}), env());
    assert.equal(badModern.status, 400);
    assert.equal((await badModern.json() as any).error.code, -32020);

    const badAccept = await worker.fetch(post({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "list_rfo_parts", arguments: {part: 10}}}, {Accept: "text/plain"}), env());
    assert.equal(badAccept.status, 406);

    // 5. Stored cache entries use 600s TTL.
    assert.equal(store.size, 2);
    for (const cached of store.values()) {
      assert.equal(cached.headers.get("Cache-Control"), "public, max-age=600");
    }
  } finally {
    if (prevCaches === undefined) delete (globalThis as any).caches;
    else (globalThis as any).caches = prevCaches;
  }
});

test("text_extraction_status error sets X-1102tools-No-Edge-Cache and is not cached", async () => {
  const {store, cache} = memoryCache();
  const prevCaches = (globalThis as any).caches;
  (globalThis as any).caches = {default: cache};
  try {
    const nsf = (await data("list_rfo_agency_deviations", {part: 10})).results[2].source_id;
    const req = () => post({jsonrpc: "2.0", id: 5, method: "tools/call", params: {name: "get_rfo_agency_deviation", arguments: {source_id: nsf, page_start: 999}}});
    const r1 = await worker.fetch(req(), env());
    assert.equal(r1.status, 200);
    assert.equal(r1.headers.get("X-1102tools-No-Edge-Cache"), "1");
    assert.equal(r1.headers.get("X-1102tools-Cache"), "miss");
    const b1 = await r1.json() as any;
    assert.equal(b1.result.isError, false);
    assert.equal(b1.result.structuredContent.text_extraction_status, "error");
    assert.equal(store.size, 0);

    // Second call must also miss (never cached).
    const r2 = await worker.fetch(req(), env());
    assert.equal(r2.headers.get("X-1102tools-Cache"), "miss");
    assert.equal(store.size, 0);

    // Modern path also marks X-1102tools-No-Edge-Cache.
    const r3 = await worker.fetch(modern("tools/call", {name: "get_rfo_agency_deviation", arguments: {source_id: nsf, page_start: 999}}), env());
    assert.equal(r3.headers.get("X-1102tools-No-Edge-Cache"), "1");
    assert.equal(store.size, 0);
  } finally {
    if (prevCaches === undefined) delete (globalThis as any).caches;
    else (globalThis as any).caches = prevCaches;
  }
});

test("handshake Content-Type check is case-insensitive", async () => {
  const res = await worker.fetch(
    post({jsonrpc: "2.0", id: 9, method: "tools/list"}, {"Content-Type": "Application/JSON; charset=utf-8"}),
    env(),
  );
  assert.equal(res.status, 200);
  assert.equal((await res.json() as any).result.tools.length, 5);
});

test("readPdf suppresses '0 selected page(s)' on over_cap and preserves explicit Effective date when issuance is null", async () => {
  const {sqlite, db: local} = copy();
  const nsf = (await data("list_rfo_agency_deviations", {part: 10}, local)).results[2];
  const doc = sqlite.prepare("SELECT doc FROM sources WHERE key = ? AND snapshot = (SELECT value FROM meta WHERE key = 'current')").get(`pdf:${nsf.source_url}`)!.doc as string;

  // 1. Mark page 1 over_cap with non-empty text -> partial, no "0 selected page(s)" warning.
  sqlite.prepare("UPDATE pages SET over_cap = 1 WHERE doc = ? AND page = 1").run(doc);
  const capped = await data("get_rfo_agency_deviation", {source_id: nsf.source_id, page_start: 1, page_end: 1}, local);
  assert.equal(capped.text_extraction_status, "partial");
  assert.ok(capped.warnings.some((w: string) => w.includes("parser limit")));
  assert.ok(!capped.warnings.some((w: string) => w.includes("0 selected page(s)")));

  // 2. EffectiveRelative present while issuance is null must keep explicit Effective date.
  const info = JSON.parse(sqlite.prepare("SELECT info FROM docs WHERE id = ?").get(doc)!.info as string);
  info.dates = {
    Issued: [], Date: [], Standalone: [],
    Effective: [[0, 10, "2026-04-01"]],
    EffectiveRelative: [[0, 10, "effective immediately"]],
    Expiration: [], Expires: [],
  };
  sqlite.prepare("UPDATE docs SET info = ? WHERE id = ?").run(JSON.stringify(info), doc);
  const dated = await data("get_rfo_agency_deviation", {source_id: nsf.source_id, page_start: 1, page_end: 1}, local);
  assert.equal(dated.issuance_date, null);
  assert.equal(dated.effective_date, "2026-04-01");
  sqlite.close();
});

test("htmlDocument with section skips unused STREAM_END query", async () => {
  const start = db.log.length;
  await data("get_rfo_part", {part: 12, section: "12.101 policy."});
  const queries = db.log.slice(start).map(s => s.sql);
  assert.ok(!queries.some(sql => sql.includes("start + length AS total")), "section lookup should not run STREAM_END");
});

test("exact RATE_COUNTER limit rejection works when overlapped with D1", async () => {
  const rejectingEnv = {
    ...env(),
    RATE_COUNTER: {
      idFromName: (name: string) => name,
      get: () => ({fetch: async () => new Response(null, {status: 429})}),
    },
  };
  const res = await worker.fetch(post({jsonrpc: "2.0", id: 12, method: "tools/call", params: {name: "list_rfo_parts", arguments: {}}}), rejectingEnv);
  assert.equal(res.status, 200);
  assert.equal(res.headers.get(TURNED_AWAY_HEADER), "1");
  const body = await res.json() as any;
  assert.equal(body.result.isError, true);
  assert.match(body.result.content[0].text, /limit of 120 calls per minute/);
});

test("ACQ-8 & ACQ-9: SECTION_CITE resists ReDoS and /health returns 503 when D1 meta.current is missing or failing", async () => {
  // ACQ-8: repeated section symbols must fail fast without catastrophic backtracking
  const start = performance.now();
  const res = await worker.fetch(post({
    jsonrpc: "2.0",
    id: 99,
    method: "tools/call",
    params: {name: "get_rfo_part", arguments: {part: 10, section: "§".repeat(45) + "x"}},
  }), env());
  const elapsed = performance.now() - start;
  assert.equal(res.status, 200);
  assert.ok(elapsed < 500, `ReDoS check took ${elapsed.toFixed(1)}ms`);

  // ACQ-9: /health returns 503 when meta.current is missing or D1 throws
  const url = "https://acquisition-gov.1102tools.com/health";
  const emptyDb = {prepare: () => ({all: async () => ({results: []})}), batch: async () => []};
  const missing = await worker.fetch(new Request(url), {...env(), DB: emptyDb as any});
  assert.equal(missing.status, 503);
  const brokenDb = {prepare: () => ({all: async () => { throw new Error("D1_ERROR"); }}), batch: async () => { throw new Error("D1_ERROR"); }};
  const broken = await worker.fetch(new Request(url), {...env(), DB: brokenDb as any});
  assert.equal(broken.status, 503);
});

test("HTTP edge polish: HEAD publicDocs and Allow: GET on /health 405", async () => {
  const headPrivacy = await worker.fetch(new Request("https://acquisition-gov.1102tools.com/privacy", {method: "HEAD"}), env());
  assert.equal(headPrivacy.status, 200);
  assert.equal(await headPrivacy.text(), "");

  const postHealth = await worker.fetch(new Request("https://acquisition-gov.1102tools.com/health", {method: "POST"}), env());
  assert.equal(postHealth.status, 405);
  assert.equal(postHealth.headers.get("Allow"), "GET");
});

test("a page's generic warning gives way to a specific one for the same page", () => {
  assert.deepEqual(plainWarnings([
    "Page 1 extraction failed: UnreadableFontEncoding.",
    "Page 1 has unreadable font encoding; consult the official PDF for its text.",
    "Page 2 extraction failed: KeyError.",
  ]), [
    "Page 1 has unreadable font encoding; consult the official PDF for its text.",
    "Page 2 couldn't be read; consult the official PDF for its text.",
  ]);
});

// ---------- 2026-12-21 sweep fixes (P2/P3, asked for) ----------

test("section cites with en dashes or alternates, and parent section numbers, resolve the section", async () => {
  const parent = await data("get_rfo_part", {part: 12, section: "12.104"});
  assert.match(parent.content, /^12\.104 Parent section\.\nParent text\.\n12\.104-1 First subsection\./);
  assert.ok(parent.content.includes("12.104-2 Second subsection."));
  const dashed = await data("get_rfo_part", {part: 12, section: "FAR 12.104\u20131"});
  assert.equal(dashed.content, "12.104-1 First subsection.\nFirst subsection text.");
  assert.equal(dashed.section, "FAR 12.104\u20131");
  const alternate = await data("get_rfo_part", {part: 12, section: "12.104-2, Alternate I"});
  const base = await data("get_rfo_part", {part: 12, section: "12.104-2"});
  assert.equal(alternate.content, base.content);
  assert.ok(base.content.includes("Alternate I (Nov 2021)"));
  assert.ok(alternate.warnings.includes("Alternate I of 12.104-2 isn't a separate heading on the RFO model page, so 12.104-2 was returned; "
    + "where the page has the alternate, it is printed in this text after the end of the clause or provision."));
  assert.ok(!base.warnings.some((w: string) => w.includes("Alternate")));
  // Descriptive headings and real ambiguity are unchanged.
  assert.match(await errorText("get_rfo_part", {part: 12, section: "Definitions."}), /matches multiple headings/);
});

test("the default ten-page PDF window says pages were left out; a chosen range doesn't", async () => {
  const gsa = (await data("list_rfo_agency_deviations", {agency: "general services", limit: 1})).results[0].source_id;
  const first = await data("get_rfo_agency_deviation", {source_id: gsa});
  assert.deepEqual([first.total_pages, first.page_end, first.text_truncated], [45, 10, true]);
  assert.ok(first.warnings.includes("Pages 11 through 45 were left out; call again with page_start=11 to read them."));
  const chosen = await data("get_rfo_agency_deviation", {source_id: gsa, page_start: 1, page_end: 3});
  assert.equal(chosen.text_truncated, false);
  assert.ok(!chosen.warnings.some((w: string) => w.includes("left out")));
  const last = await data("get_rfo_agency_deviation", {source_id: gsa, page_start: 44});
  assert.deepEqual([last.page_end, last.text_truncated], [45, false]);
});

test("dead PDF links are marked unavailable in deviation lists", async () => {
  const {sqlite, db: local} = copy();
  sqlite.prepare("UPDATE sources SET error = ?, doc = NULL, final_url = NULL, content_sha256 = NULL WHERE key = ? AND snapshot = (SELECT value FROM meta WHERE key = 'current')")
    .run("Acquisition.gov returned HTTP 404: <!DOCTYPE html>", `pdf:${UPLOADS}/NASA_RFO_Deviation_Part-10.pdf`);
  const before = await data("list_rfo_agency_deviations", {part: 10});
  for (const listed of [before, await data("list_rfo_agency_deviations", {agency: "aeronautics"}, local), await data("list_rfo_agency_deviations", {part: 10}, local)]) {
    const nasa = listed.results.find((d: any) => d.source_url.endsWith("NASA_RFO_Deviation_Part-10.pdf"));
    const dead = listed !== before;
    assert.equal(nasa.text_extraction_status, dead ? "unavailable" : "not_retrieved");
    assert.equal(listed.warnings.some((w: string) => w.startsWith("1 listed link(s) are dead")), dead);
    // Live links are unchanged.
    assert.ok(listed.results.filter((d: any) => d !== nasa).every((d: any) => d.text_extraction_status === "not_retrieved"));
  }
  sqlite.close();
});

test("the off-site link warning shows on agency-filtered lists only when the filter matches its agency", async () => {
  const {sqlite, db: local} = copy();
  const doc = sqlite.prepare("SELECT doc FROM sources WHERE key = 'index' AND snapshot = (SELECT value FROM meta WHERE key = 'current')").get()!.doc as string;
  const skipped = "An agency-deviation link was skipped because it is outside permitted HTTPS Acquisition.gov sources; the deviation count excludes that link.";
  const setCard = (extra: Record<string, unknown>) => {
    const row = sqlite.prepare("SELECT item FROM index_parts WHERE doc = ? AND part = 10").get(doc)!;
    const item = {...JSON.parse(row.item as string), warnings: [skipped], ...extra};
    sqlite.prepare("UPDATE index_parts SET item = ? WHERE doc = ? AND part = 10").run(JSON.stringify(item), doc);
  };
  setCard({skipped_link_agencies: ["Securities and Exchange Commission (SEC)"]});
  const warns = async (args: Record<string, unknown>) => (await data("list_rfo_agency_deviations", args, local)).warnings.includes(skipped);
  assert.equal(await warns({agency: "GSA"}), false);
  assert.equal(await warns({agency: "aeronautics", part: 10}), false);
  assert.equal(await warns({agency: "SEC"}), true);
  assert.equal(await warns({agency: "securities and exchange"}), true);
  assert.equal(await warns({part: 10}), true);
  const parts = await data("list_rfo_parts", {part: 10}, local);
  assert.ok(parts.results.every((p: any) => !("skipped_link_agencies" in p)));
  // A snapshot loaded before the agencies were stored keeps the warning everywhere.
  const row = sqlite.prepare("SELECT item FROM index_parts WHERE doc = ? AND part = 10").get(doc)!;
  const {skipped_link_agencies: _dropped, ...older} = JSON.parse(row.item as string);
  sqlite.prepare("UPDATE index_parts SET item = ? WHERE doc = ? AND part = 10").run(JSON.stringify(older), doc);
  assert.equal(await warns({agency: "GSA"}), true);
  sqlite.close();
});

test("tool descriptions state the rules the tools enforce", () => {
  const description = (name: string) => (TOOLS as any[]).find(t => t.name === name).description as string;
  assert.ok(description("list_rfo_agency_deviations").includes("agency or part is required"));
  assert.ok(description("list_rfo_agency_deviations").includes("limit: 1-250"));
  assert.ok(description("get_rfo_part").includes("max_characters: 1000-40000"));
  assert.ok(description("get_rfo_agency_deviation").includes("\"agency-deviation-\" plus 20 lowercase hex characters"));
});
