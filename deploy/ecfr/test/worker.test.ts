// The Worker over a real copy: the small recording test/fixture_recording.py
// writes, built by scripts/load_ecfr.py build into SQLite and read through a
// D1-shaped adapter. Tool-by-tool parity with the Python server is
// scripts/parity.py; this covers the contract, D1 use, what is forwarded and
// how, failures, the HTTP edge, and the Python helpers.
//
// ECFR_TEST_DB names a database built that way (the hosted tests workflow builds
// it); otherwise the test builds one with ECFR_PYTHON, the package's .venv, or
// `uv run` in the package's project.
import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import {copyFileSync, existsSync, mkdtempSync, readFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {DatabaseSync} from "node:sqlite";
import {mock, test} from "node:test";
import {fileURLToPath} from "node:url";
import {TURNED_AWAY_HEADER} from "../../shared/edge.ts";
import {MinuteCounter} from "../../shared/rate-counter.ts";
import {Forward} from "../src/args.ts";
import {sizeOf} from "../src/assemble.ts";
import {dumps} from "../src/pyjson.ts";
import {pyInt} from "../src/text.ts";
import {LIVE_TOOLS, TOOLS} from "../src/tools.ts";
import {alternateNamed, checkTitle48Chapter, coerceCfrStr, validateDate} from "../src/validate.ts";
import {answerKey, resetVersionCache} from "../src/rpc.ts";
import {canGoLive, callTool, handleMessage, makeWorker} from "../src/worker.ts";
import {d1} from "./d1.ts";

const ROOT = fileURLToPath(new URL("../../../", import.meta.url));
const read = (path: string) => readFileSync(new URL(path, import.meta.url), "utf8");
const SERVER = JSON.parse(read("../../../servers/ecfr-mcp/server.json"));

function fixtureDatabase(): string {
  if (process.env.ECFR_TEST_DB) return process.env.ECFR_TEST_DB;
  const project = join(ROOT, "servers/ecfr-mcp");
  const venv = join(project, ".venv/bin/python");
  // The loader parses with the package, so it needs the package's dependencies.
  const [python, ...prefix] = process.env.ECFR_PYTHON ? [process.env.ECFR_PYTHON]
    : existsSync(venv) ? [venv] : ["uv", "run", "--frozen", "--python", "3.12", "--project", project, "python"];
  const dir = mkdtempSync(join(tmpdir(), "ecfr-"));
  const options = {stdio: ["ignore", "ignore", "inherit"] as any, env: {...process.env, PYTHONPATH: join(project, "src")}};
  execFileSync(python, [...prefix, join(ROOT, "deploy/ecfr/test/fixture_recording.py"), join(dir, "rec")], options);
  execFileSync(python, [...prefix, join(ROOT, "scripts/load_ecfr.py"), "build", "--rec", join(dir, "rec"), "--local", join(dir, "d1.sqlite")], options);
  return join(dir, "d1.sqlite");
}

const FIXTURE = fixtureDatabase();
const db = d1(new DatabaseSync(FIXTURE, {readOnly: true}));
/** A private copy of the fixture database, so tests can change it. */
function copy() {
  const path = join(mkdtempSync(join(tmpdir(), "ecfr-copy-")), "d1.sqlite");
  copyFileSync(FIXTURE, path);
  const sqlite = new DatabaseSync(path);
  return {sqlite, db: d1(sqlite)};
}

/** The answer cache's test double (deployed Workers use caches.default). */
function memoryCache() {
  const store = new Map<string, {body: string; control: string}>();
  return {
    store,
    match: async (key: Request) => {
      const entry = store.get(key.url);
      return entry ? new Response(entry.body, {headers: {"Cache-Control": entry.control}}) : undefined;
    },
    put: async (key: Request, response: Response) => { store.set(key.url, {body: await response.text(), control: response.headers.get("Cache-Control") ?? ""}); },
  };
}
const env = (allow = true, DB: unknown = db, extra: Record<string, unknown> = {}) =>
  ({DB, REQUEST_LIMITER: {limit: async () => ({success: allow})}, RELEASE_SHA: "abc123", ...extra}) as any;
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
const forwards = async (name: string, args: Record<string, unknown>, DB: unknown = db) =>
  await assert.rejects(call(name, args, DB), (error: unknown) => error instanceof Forward);
const post = (body: unknown, headers: Record<string, string> = {}) =>
  new Request("https://ecfr.1102tools.com/mcp", {method: "POST", headers: {"Content-Type": "application/json", Accept: "application/json, text/event-stream", ...headers}, body: typeof body === "string" ? body : JSON.stringify(body)});
const toolCall = (name: string, args: Record<string, unknown>, id = 1) => ({jsonrpc: "2.0", id, method: "tools/call", params: {name, arguments: args}});

/** A Worker whose forwarded requests are recorded and answered with a marker. */
function recordingWorker() {
  const sent: {body: string; headers: Headers}[] = [];
  const worker = makeWorker(async (request, body) => {
    sent.push({body: new TextDecoder().decode(body!), headers: request.headers});
    return new Response('{"forwarded":true}', {headers: {"Content-Type": "application/json", "X-1102tools-Backend": "origin"}});
  });
  return {worker, sent};
}

// ---------- contract and protocol ----------

test("tools/list is the reviewed contract with the hosted tools in place, sorted by name", async () => {
  const contract = JSON.parse(read("../tools-contract.json"));
  const hosted = JSON.parse(read("../tools-hosted.json"));
  assert.deepEqual(hosted.map((t: any) => t.name), ["lookup_far_clause"]);
  const served = contract.map((t: any) => hosted.find((h: any) => h.name === t.name) ?? t);
  const sorted = [...served].sort((a, b) => (a.name < b.name ? -1 : 1));
  assert.deepEqual(TOOLS, sorted);
  const list = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/list"}, env()) as any;
  assert.equal(JSON.stringify(list.result.tools), JSON.stringify(sorted));
  assert.equal(TOOLS.length, 13);
  assert.deepEqual([...LIVE_TOOLS].sort(), ["compare_versions", "find_recent_changes", "get_corrections", "get_version_history", "search_cfr"]);
});

test("hosted lookup_far_clause is the local one plus section_ids and one paragraph", () => {
  // A change to the local tool must be made in tools-hosted.json too: this fails until it is.
  const local = JSON.parse(read("../tools-contract.json")).find((t: any) => t.name === "lookup_far_clause");
  const [hosted] = JSON.parse(read("../tools-hosted.json"));
  const expected = structuredClone(local);
  expected.description = local.description.replace("are handled.\n\n", "are handled.\n\n    To pull several clauses (for example, from a solicitation's clause\n"
    + "    list), pass section_ids (up to 10) in one call instead of one call per\n    clause. Each clause is answered under 'lookups' in the order asked;\n"
    + "    chapter, date and page apply to every clause.\n\n");
  expected.inputSchema.properties.section_id = {anyOf: [{type: "string"}, {type: "integer"}, {type: "null"}], default: null, title: "Section Id"};
  expected.inputSchema.properties.section_ids = {anyOf: [{type: "array", items: {anyOf: [{type: "string"}, {type: "integer"}]}, minItems: 1, maxItems: 10},
    {type: "null"}], default: null, title: "Section Ids"};
  delete expected.inputSchema.required;
  assert.notEqual(expected.description, local.description);
  assert.deepEqual(hosted, expected);
});

test("initialize matches the Python server", async () => {
  const init = await handleMessage({jsonrpc: "2.0", id: 1, method: "initialize", params: {protocolVersion: "2025-11-25", capabilities: {}, clientInfo: {name: "t", version: "1"}}}, env());
  assert.equal(dumps(init), `{"jsonrpc":"2.0","id":1,"result":{"capabilities":{"experimental":{},"prompts":{"listChanged":false},"resources":{"listChanged":false,"subscribe":false},"tools":{"listChanged":false}},"protocolVersion":"2025-11-25","serverInfo":{"name":"ecfr","version":"${SERVER.version}"}}}`);
  const unknown = await handleMessage({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "nope", arguments: {}}}, env()) as any;
  assert.equal(dumps(unknown.result), `{"content":[{"text":"There's no tool named 'nope' on this server. Check the tool list for the right name.","type":"text"}],"isError":true}`);
});

// ---------- answers from the copy ----------

test("answers come from the copy, at its date", async () => {
  const latest = await data("get_latest_date", {});
  assert.deepEqual([latest.title, latest.up_to_date_as_of, latest.reserved], [48, "2026-10-29", false]);
  assert.match(await errorText("get_latest_date", {title_number: 35}), /^Error executing tool get_latest_date: Title 35 has no available content \(reserved=True\)\./);
  // 2.101 is over 85,000 bytes of content, so the loader stored it in chunks.
  const chunked = (db as any).log.length;
  const definitions = await data("get_cfr_content", {section: "FAR 2.101(b)"});
  assert.ok((db as any).log.slice(chunked).some((s: any) => s.sql.includes("JOIN chunks")));
  assert.deepEqual([definitions.section, definitions.page, definitions.date], ["2.101", 1, "2026-10-29"]);
  assert.ok(definitions.total_pages > 1);
  assert.equal(definitions.hierarchy_metadata[0].url, "https://www.ecfr.gov/on/2026-10-29/title-48/section-2.101");
  const clause = await data("lookup_far_clause", {section_id: "FAR 52.212–3(b)"});
  assert.deepEqual([clause.section, clause.chapter, clause.title], ["52.212-3", "1", 48]);
  const subpart = await data("get_cfr_content", {subpart: "Subpart 15.3"});
  assert.deepEqual([subpart.section_count, subpart.sections[0].section], [9, "15.300"]);
  const pending = await data("get_cfr_content", {section: "3052.225-71"});
  assert.match(pending.warning, /^eCFR links an amendment to this text/);
  const appendix = await data("get_cfr_content", {appendix: "Appendix A to Chapter 2", chapter: "2"});
  assert.deepEqual(appendix.tables[0].rows, [["Rule", "Title"], ["1", "Appeals"], ["2", "Notice [fn 1]"]]);
  const sections = await data("list_sections_in_part", {part_number: "FAR Part 15"});
  assert.deepEqual([sections.chapter, sections.section_count, sections.subparts[0].first_section], ["1", 9, "15.300"]);
  const ancestry = await data("get_ancestry", {section: "15.305"});
  assert.deepEqual(ancestry.ancestors.map((a: any) => a.type), ["title", "chapter", "subchapter", "part", "subpart", "section"]);
  const tree = await data("get_cfr_structure", {chapter: "1", depth: 1});
  assert.equal(tree.children[0].children[0].children_omitted, 1);
  const surety = await data("find_far_definition", {term: "individual surety"});
  assert.equal(surety.matches[0].kind, "definition");
  const agencies = await data("list_agencies", {});
  assert.deepEqual(agencies.agencies[0].cfr_references, [{title: 2, chapter: "XI"}, {title: 48, chapter: "2"}]);
});

test("one D1 round trip per tool call", async () => {
  const trips = async (name: string, args: Record<string, unknown>) => {
    const start = (db as any).log.length;
    await call(name, args);
    const statements = (db as any).log.slice(start);
    for (const s of statements) assert.ok(s.values.length <= 100, "D1 allows 100 bound parameters");
    return new Set(statements.map((s: any) => s.batch)).size;
  };
  assert.equal(await trips("get_latest_date", {}), 1);
  assert.equal(await trips("list_agencies", {summary_only: false}), 1);
  assert.equal(await trips("get_cfr_content", {section: "2.101", page: 2}), 1);
  assert.equal(await trips("get_cfr_content", {part: "52", page: 2}), 1);
  assert.equal(await trips("lookup_far_clause", {section_id: "15.305"}), 1);
  assert.equal(await trips("lookup_far_clause", {section_id: "52.219-9 Alt I", date: "2026-10-29"}), 1);
  assert.equal(await trips("get_cfr_structure", {part: "15"}), 1);
  assert.equal(await trips("get_cfr_structure", {}), 1);
  assert.equal(await trips("get_ancestry", {appendix: "Appendix A to Chapter 2"}), 1);
  assert.equal(await trips("list_sections_in_part", {part_number: "52", detail: true}), 1);
  assert.equal(await trips("find_far_definition", {term: "supplies"}), 1);
  // Validation errors never reach D1.
  assert.equal(await trips("get_cfr_content", {section: "15.305", page: 0}), 0);
});

test("section_ids: several clauses from the copy in one call, in order; a missing clause is not found, an older date goes live", async () => {
  const answer = await data("lookup_far_clause", {section_ids: ["15.305", "FAR 52.212–3(b)", "2 CFR 200.320", "52.219-9 Alt I", "15.305"]});
  assert.equal(answer.summary, "Looked up 4 clauses: 3 found, 0 not found, 1 could not be looked up (see error). "
    + "Each clause is listed under lookups in the order asked.");
  assert.deepEqual(answer.lookups.map((l: any) => [l.section_id, l.section ?? null]),
    [["15.305", "15.305"], ["FAR 52.212–3(b)", "52.212-3"], ["2 CFR 200.320", null], ["52.219-9 Alt I", "52.219-9"]]);
  assert.match(answer.lookups[2].error, /is in title 2, but lookup_far_clause reads Title 48/);
  assert.match(answer.lookups[3].note, /^eCFR has no separate section for 52\.219-9 Alternate I/);
  assert.deepEqual([answer.date, answer.title, answer.note], ["2026-10-29", 48, undefined]);
  // Each clause's answer is the single-clause answer, which is unchanged.
  const single = await data("lookup_far_clause", {section_id: "FAR 52.212–3(b)"});
  const {section_id: _, ...own} = answer.lookups[1];
  assert.deepEqual({...own, date: answer.date, title: answer.title}, single);
  // A clause missing from today's copy is not found in its own slot; the rest still come from the copy.
  const missing = await data("lookup_far_clause", {section_ids: ["15.305", "15.399"]});
  assert.equal(missing.summary, "Looked up 2 clauses: 1 found, 1 not found. Each clause is listed under lookups in the order asked.");
  assert.match(missing.lookups[1].error, /^15\.399 is not in FAR title 48 as of the latest eCFR date/);
  // Other copy gaps (here an older date) still send the whole call to eCFR live, which answers section_ids too.
  await forwards("lookup_far_clause", {section_ids: ["15.305"], date: "2026-11-03"});
  assert.match(await errorText("lookup_far_clause", {section_ids: Array.from({length: 11}, (_, i) => `52.204-${i + 1}`)}),
    /section_ids takes at most 10 clauses per call; got 11\. Split the list across calls\.$/);
  assert.match(await errorText("lookup_far_clause", {section_id: "15.305", section_ids: ["15.305"]}), /not both/);
});

// ---------- what is forwarded ----------

test("questions the copy can't answer exactly are forwarded", async () => {
  await forwards("get_version_history", {section: "15.305"});
  await forwards("search_cfr", {query: "x"});
  await forwards("get_cfr_content", {section: "15.305", date: "2026-10-01"});
  await forwards("get_cfr_content", {section: "15.305", raw_xml: true});
  await forwards("get_cfr_content", {section: "15.399"});
  assert.match(await errorText("get_cfr_content", {chapter: "1"}), /cannot return an entire chapter/);
  await forwards("get_cfr_content", {part: "15", section: "15.305", subpart: "15.4"});
  await forwards("get_latest_date", {title_number: 13});
  await forwards("get_cfr_structure", {appendix: "appendix a to chapter 2", chapter: "2"});
  await forwards("find_far_definition", {term: "xyzzy plugh"});
  // Inputs that fail validation are answered here, even with raw_xml.
  assert.match(await errorText("get_cfr_content", {section: "15.305", raw_xml: true, page: 0}), /page must be >= 1\. Got 0\./);
  assert.match(await errorText("get_cfr_content", {title_number: 35, section: "1.1"}), /Cannot resolve a date for title 35: this title is marked 'reserved'/);
});

test("explicit newer dates forward live; clause alternates are answered from the copy with a note", async () => {
  const plain = await data("get_cfr_content", {section: "52.219-9"});
  assert.equal(plain.note, undefined);
  // Explicit date past D1's up_to_date_as_of forwards to live.ts so ecfr.gov is checked before clamping.
  await forwards("get_cfr_content", {section: "52.219-9", date: "2026-11-03"});
  await forwards("lookup_far_clause", {section_id: "52.219-9", date: "2026-11-03"});
  await forwards("lookup_far_clause", {section_id: "52.219-9 Alt I", date: "2026-11-03"});
  assert.equal((await data("lookup_far_clause", {section_id: "52.219-9", date: "2026-10-29"})).note, undefined);
  for (const [raw, alternate] of [["52.219-9 Alt I", "Alternate I"], ["52.219-9 Alt. II", "Alternate II"], ["52.219-9 Alternate III", "Alternate III"],
    ["52.219-9 ALT IV", "Alternate IV"], ["FAR 52.219-9 (Alt I)", "Alternate I"], ["52.219-9, alt 2", "Alternate II"], ["§ 52.219-9(c) Alt I", "Alternate I"]]) {
    for (const [name, args] of [["lookup_far_clause", {section_id: raw}], ["get_cfr_content", {section: raw}]] as const) {
      const answer = await data(name, args);
      assert.equal(answer.section, "52.219-9", raw);
      assert.equal(answer.note, `eCFR has no separate section for 52.219-9 ${alternate}, so this is the basic clause 52.219-9, `
        + `with ${alternate} printed inside it: a paragraph headed ${alternate} and its date, then the changes it makes.`);
      assert.ok(answer.paragraphs.some((p: string) => p.startsWith(`*${alternate}* (`)), raw);
    }
  }
  // An alternate the clause doesn't have is named as missing.
  for (const [name, args] of [["lookup_far_clause", {section_id: "52.219-9 Alt V"}], ["get_cfr_content", {section: "52.219-9 Alt 5"}]] as const) {
    assert.equal((await data(name, args)).note, "eCFR has no separate section for 52.219-9 Alternate V, so this is the basic clause 52.219-9. "
      + "Its text on 2026-10-29 has no paragraph headed Alternate V.");
  }
  // An earlier date is still asked live, a bad date is still an error, and a reserved title has no latest date.
  await forwards("lookup_far_clause", {section_id: "52.219-9 Alt I", date: "2026-10-28"});
  assert.match(await errorText("get_cfr_content", {section: "52.219-9", date: "2026-11-31"}), /date='2026-11-31' isn't a real calendar date\. Check the month and day/);
  assert.match(await errorText("lookup_far_clause", {section_id: "52.219-9", date: "11/03/2026"}), /date must be YYYY-MM-DD/);
  assert.match(await errorText("get_cfr_content", {title_number: 35, section: "1.1", date: "2026-11-03"}), /Cannot resolve a date for title 35/);
  // find_far_definition is unchanged: live backend asks eCFR for any other date.
  await forwards("find_far_definition", {term: "surety", date: "2026-11-03"});
});

test("a forwarded request goes on exactly as sent; local answers are tagged d1", async () => {
  const {worker, sent} = recordingWorker();
  const body = JSON.stringify(toolCall("compare_versions", {section_id: "15.305", date_before: "2025-01-01", date_after: "2026-10-29"}));
  const response = await worker.fetch(post(body, {"Mcp-Session-Id": "x"}), env());
  assert.equal(await response.text(), '{"forwarded":true}');
  assert.equal(response.headers.get("X-1102tools-Backend"), "origin");
  assert.equal(sent.length, 1);
  assert.equal(sent[0].body, body);
  assert.equal(sent[0].headers.get("Mcp-Session-Id"), "x");
  const local = await worker.fetch(post(toolCall("get_cfr_content", {section: "15.305"})), env());
  assert.equal(local.headers.get("X-1102tools-Backend"), "d1");
  assert.equal((await local.json() as any).result.structuredContent.section, "15.305");
  const other = await worker.fetch(post(toolCall("get_ancestry", {section: "15.305", date: "2026-10-28"})), env());
  assert.equal(await other.text(), '{"forwarded":true}');
  assert.equal(sent.length, 2);
});

test("every call counts toward 600 a minute; calls sent to the Origin also toward 60", async () => {
  const counter = new MinuteCounter();
  const RATE_COUNTER = {
    idFromName: (name: string) => name,
    get: () => ({fetch: async (_url: string, init?: RequestInit) => {
      const {key, limit} = JSON.parse(String(init?.body));
      return new Response(null, {status: counter.hit(key, limit, 60_000 * 5 + 1) ? 204 : 429});
    }}),
  };
  const {worker, sent} = recordingWorker();
  const limited = env(true, db, {RATE_COUNTER});
  const from = (body: unknown) => post(body, {"CF-Connecting-IP": "8.8.8.8"});
  for (let i = 0; i < 60; i++) {
    assert.equal(await (await worker.fetch(from(toolCall("search_cfr", {query: "set-aside"})), limited)).text(), '{"forwarded":true}');
  }
  const over = await worker.fetch(from(toolCall("search_cfr", {query: "set-aside"}, 7)), limited);
  const text = (await over.json() as any).result.content[0].text;
  assert.match(text, /^You've reached the hosted eCFR limit of 60 calls per minute from your connection for lookups that go to eCFR live/);
  assert.equal(over.headers.get(TURNED_AWAY_HEADER), "1");
  assert.equal(sent.length, 60);
  // The copy still answers: those calls only count toward 600 (61 used so far).
  for (let i = 0; i < 539; i++) {
    assert.equal((await worker.fetch(from(toolCall("get_latest_date", {})), limited)).headers.get("X-1102tools-Backend"), "d1");
  }
  const capped = await worker.fetch(from(toolCall("get_latest_date", {})), limited);
  assert.match((await capped.json() as any).result.content[0].text, /limit of 600 calls per minute from your connection/);
  // Another address has its own tallies.
  const other = await worker.fetch(post(toolCall("search_cfr", {query: "set-aside"}), {"CF-Connecting-IP": "8.8.4.4"}), limited);
  assert.equal(await other.text(), '{"forwarded":true}');
});

test("a D1 failure or a gap in the copy forwards at once, logging only a category", async () => {
  const logged: string[] = [];
  const original = console.log;
  console.log = (line: string) => logged.push(line);
  try {
    let attempts = 0;
    const fail = () => { attempts++; throw new Error("D1_ERROR: secret-section"); };
    await forwards("get_cfr_content", {section: "secret-section"}, {prepare: fail, batch: fail});
    assert.equal(attempts, 1, "no retry: the Python server answers instead");
    const copy = new DatabaseSync(":memory:");
    copy.exec(readFileSync(join(ROOT, "deploy/ecfr/schema.sql"), "utf8"));
    await forwards("get_latest_date", {}, d1(copy));
  } finally {
    console.log = original;
  }
  assert.deepEqual(logged.map(line => JSON.parse(line).reason), ["d1"]);
  for (const line of logged) assert.ok(!line.includes("secret"));
});

// ---------- HTTP ----------

test("HTTP edge: health, docs, origin, rate limit, methods, body limits, message kinds", async () => {
  const {worker} = recordingWorker();
  const url = "https://ecfr.1102tools.com";
  const health = await worker.fetch(new Request(`${url}/health`), env());
  assert.deepEqual(await health.json(), {status: "ok", tools: 13, release_sha: "abc123", admission: {processing: 16, waiting: 200, total: 216, deadline_seconds: 55}});
  const unset = await worker.fetch(new Request(`${url}/health`), {...env(), RELEASE_SHA: undefined});
  assert.equal((await unset.json() as any).release_sha, "development");
  assert.equal((await worker.fetch(new Request(`${url}/privacy`), env())).status, 200);
  assert.equal((await worker.fetch(new Request(`${url}/`), env())).status, 200);
  assert.equal((await worker.fetch(new Request(`${url}/nope`), env())).status, 404);
  assert.equal((await worker.fetch(post({jsonrpc: "2.0", method: "notifications/initialized"}), env())).status, 202);
  assert.equal((await worker.fetch(post({}, {Origin: "https://evil.example"}), env())).status, 403);
  const limited = await worker.fetch(post(toolCall("get_latest_date", {}, 3)), env(false));
  assert.equal(limited.status, 200);
  assert.equal(limited.headers.get(TURNED_AWAY_HEADER), "1");
  assert.match((await limited.json() as any).result.content[0].text, /^You've reached the hosted eCFR limit of 600 calls per minute from your connection\. /);
  assert.equal((await worker.fetch(new Request(`${url}/mcp`), env())).status, 405);
  assert.equal((await worker.fetch(post("{"), env())).status, 400);
  assert.equal((await worker.fetch(post("x".repeat(70000)), env())).status, 413);
  const response = await worker.fetch(post(toolCall("get_latest_date", {})), env());
  assert.deepEqual(Object.keys((await response.json() as any).result), ["content", "isError", "structuredContent"]);
});

const META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}};
const modern = (method: string, params: Record<string, unknown> = {}, headers: Record<string, string> = {}) =>
  post({jsonrpc: "2.0", id: 7, method, params: {...params, _meta: META}},
    {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": method, ...(typeof params.name === "string" ? {"Mcp-Name": params.name} : {}), ...headers});

test("2026-07-28 tool calls, forwards and listen streams", async () => {
  const {worker, sent} = recordingWorker();
  const stamp = `"_meta":{"io.modelcontextprotocol/serverInfo":{"name":"ecfr","version":"${SERVER.version}"}}`;
  const result = JSON.parse(await (await worker.fetch(modern("tools/call", {name: "get_cfr_content", arguments: {section: "15.305"}}), env())).text());
  assert.deepEqual(Object.keys(result.result), ["content", "isError", "resultType", "structuredContent", "_meta"]);
  const error = await (await worker.fetch(modern("tools/call", {name: "get_cfr_content", arguments: {section: "15.305", page: 0}}), env())).text();
  assert.ok(error.endsWith(`"isError":true,"resultType":"complete",${stamp}}}`));
  const forwarded = await worker.fetch(modern("tools/call", {name: "get_corrections", arguments: {}}), env());
  assert.equal(await forwarded.text(), '{"forwarded":true}');
  assert.equal(sent[0].headers.get("Mcp-Name"), "get_corrections");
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

// ---------- Python helpers ----------

test("identifiers, dates and sizes are read the way the Python server reads them", () => {
  const section = (value: unknown) => coerceCfrStr(value, "section", {stripPrefixes: true, stripCites: true});
  assert.equal(section("  FAR 52.212–4(c)(2)(xviii) "), "52.212-4");
  assert.equal(section("48 C.F.R. §§ 15.305"), "15.305");
  assert.equal(section("DFARS Section 252.204-7012"), "252.204-7012");
  assert.equal(section("Subpart 15.3"), "15.3");
  assert.equal(section("FARx 1"), "FARx 1");
  assert.equal(section(15), "15");
  assert.equal(section("FAR"), null);
  assert.throws(() => section("1".repeat(121)), /section exceeds maximum length of 120 chars\. Got 121\./);
  const clause = (value: unknown) => coerceCfrStr(value, "section_id", {stripPrefixes: true, stripCites: true, stripAlternates: true});
  assert.equal(clause("FAR 52.212-5(b) Alt II"), "52.212-5");
  assert.equal(clause("52.219-9 Alt VI"), "52.219-9 Alt VI");
  assert.equal(clause("52.219-9Alt I"), "52.219-9Alt I");
  assert.equal(clause("(Alt I)"), null);
  assert.equal(section("52.219-9 Alt I"), "52.219-9 Alt I");
  assert.equal(alternateNamed("52.215-20 alternate iv"), "Alternate IV");
  assert.equal(alternateNamed(" 52.215-20 Alt 5 "), "Alternate V");
  assert.equal(alternateNamed(52), null);
  assert.equal(checkTitle48Chapter(null, "252.204-7012"), "2");
  assert.equal(checkTitle48Chapter(null, "1852.215-84"), "18");
  assert.throws(() => checkTitle48Chapter("1", "552.238-81"), /552\.238-81 is in Title 48 chapter 5 \(GSAR \(Parts 500-599\)\), not chapter 1\./);
  assert.equal(validateDate(" 2026-10-29 ", "date"), "2026-10-29");
  assert.throws(() => validateDate("2026-02-30", "date"), /date='2026-02-30' isn't a real calendar date\. Check the month and day/);
  assert.throws(() => validateDate("0000-01-01", "date"), /date='0000-01-01' isn't a real calendar date/);
  assert.equal(pyInt(" ٥٢ "), 52);
  assert.equal(pyInt("1_000"), 1000);
  assert.equal(pyInt("1__0"), null);
  assert.equal(sizeOf({a: ["\u{1f600}", 1]}), 31);
  assert.equal(sizeOf(["x"], 2), 21);
});

// ---------- the answer cache ----------

test("the answer cache gives the same bytes and is keyed to the copy's version", async () => {
  const {sqlite, db: local} = copy();
  const cache = memoryCache();
  const cached = async (name: string, args: Record<string, unknown>) => {
    const trace: {cache?: string} = {};
    const result = await callTool(name, args, env(true, local, {ANSWER_CACHE: cache}), trace as any);
    return {trace: trace.cache, text: dumps(result as any)};
  };
  const first = await cached("get_cfr_content", {section: "15.305"});
  const plain = dumps(await call("get_cfr_content", {section: "15.305"}, local) as any);
  assert.deepEqual([first.trace, first.text], ["miss", plain]);
  assert.equal(cache.store.size, 1);
  assert.equal([...cache.store.values()][0].control, "public, max-age=86400");
  assert.match([...cache.store.keys()][0], /^https:\/\/answer-cache\.ecfr\.1102tools\.com\/[0-9a-f]{64}$/);
  // The same validated arguments (defaults filled in) are the same question.
  assert.deepEqual(await cached("get_cfr_content", {section: "15.305", title_number: 48, page: 1}), {trace: "hit", text: plain});
  assert.equal((await cached("get_cfr_content", {section: "15.305", page: "1"})).trace, "hit");
  assert.equal((await cached("get_cfr_content", {section: "15.306"})).trace, "miss");
  // A load writes a new version: once the 60s version cache expires, older entries are never used again.
  sqlite.exec("UPDATE meta SET value = 'next-load' WHERE key = 'version'");
  resetVersionCache();
  assert.deepEqual(await cached("get_cfr_content", {section: "15.305"}), {trace: "miss", text: plain});
  assert.equal((await cached("get_cfr_content", {section: "15.305"})).trace, "hit");
  assert.equal(cache.store.size, 3);
  // Every tool the copy answers caches its answers, byte for byte.
  for (const [name, args] of [["list_agencies", {}], ["get_latest_date", {}], ["get_cfr_structure", {part: "15"}], ["get_ancestry", {section: "15.305"}],
    ["list_sections_in_part", {part_number: "52", detail: true}], ["find_far_definition", {term: "surety"}], ["lookup_far_clause", {section_id: "2.101", page: 2}]] as const) {
    const miss = await cached(name, args);
    assert.deepEqual([miss.trace, await cached(name, args)], ["miss", {trace: "hit", text: miss.text}], name);
  }
  const keys = await Promise.all(["v1", "v2"].map(version => answerKey("get_latest_date", {title_number: 48}, version, "r")));
  assert.notEqual(keys[0].url, keys[1].url);
  assert.notEqual((await answerKey("get_latest_date", {title_number: 48}, "v1", "r2")).url, keys[0].url);
});

test("errors, forwarded calls, a copy without a version and answers read across a load are not cached", async () => {
  const {sqlite, db: local} = copy();
  const cache = memoryCache();
  const trace: {cache?: string} = {};
  const withCache = env(true, local, {ANSWER_CACHE: cache});
  assert.match((await callTool("get_cfr_content", {section: "15.305", page: "x"}, withCache, trace as any) as any).content[0].text, /'page' must be a whole number \(got 'x'\)\./);
  assert.equal(trace.cache, undefined, "arguments pydantic rejects never reach D1 or the cache");
  assert.match((await callTool("get_cfr_content", {section: "15.305", page: 0}, withCache) as any).content[0].text, /page must be >= 1/);
  assert.equal((await callTool("get_cfr_content", {section: "15.305", page: 9}, withCache) as any).isError, true);
  await assert.rejects(callTool("get_cfr_content", {section: "15.305", date: "2026-10-01"}, withCache), (e: unknown) => e instanceof Forward);
  await assert.rejects(callTool("get_cfr_content", {section: "15.399"}, withCache), (e: unknown) => e instanceof Forward);
  assert.equal(cache.store.size, 0);
  // A load lands between the version read and the answer's reads: the answer is not filed under the old version.
  const racing = {
    prepare: (sql: string) => {
      const statement = local.prepare(sql);
      return sql.includes("FROM meta") ? {...statement, all: async () => {
        const result = await statement.all();
        sqlite.exec("UPDATE meta SET value = 'mid-load' WHERE key = 'version'");
        return result;
      }} : statement;
    },
    batch: local.batch,
  };
  const raced: {cache?: string} = {};
  assert.equal((await callTool("get_cfr_content", {section: "15.305"}, env(true, racing, {ANSWER_CACHE: cache}), raced as any) as any).isError, false);
  assert.deepEqual([raced.cache, cache.store.size], ["miss", 0]);
  sqlite.exec("DELETE FROM meta WHERE key = 'version'");
  resetVersionCache();
  const none: {cache?: string} = {};
  assert.equal((await callTool("get_cfr_content", {section: "15.305"}, withCache, none as any) as any).isError, false);
  assert.deepEqual([none.cache, cache.store.size], [undefined, 0]);
});

test("a broken cache never breaks a call, and responses say hit or miss", async () => {
  const broken = {match: async () => { throw new Error("cache down"); }, put: async () => { throw new Error("cache down"); }};
  assert.equal((await callTool("get_latest_date", {}, env(true, db, {ANSWER_CACHE: broken})) as any).isError, false);
  const corrupt = {match: async () => new Response("{not json"), put: async () => {}};
  assert.equal((await callTool("get_latest_date", {}, env(true, db, {ANSWER_CACHE: corrupt})) as any).structuredContent.title, 48);
  const {worker} = recordingWorker();
  const cached = env(true, db, {ANSWER_CACHE: memoryCache()});
  const first = await worker.fetch(post(toolCall("get_cfr_content", {section: "15.305"})), cached);
  const second = await worker.fetch(post(toolCall("get_cfr_content", {section: "15.305"})), cached);
  assert.deepEqual([first.headers.get("X-1102tools-Cache"), second.headers.get("X-1102tools-Cache")], ["miss", "hit"]);
  assert.equal(second.headers.get("X-1102tools-Backend"), "d1");
  assert.equal(await first.text(), await second.text());
  const modernHit = await worker.fetch(modern("tools/call", {name: "get_cfr_content", arguments: {section: "15.305"}}), cached);
  assert.equal(modernHit.headers.get("X-1102tools-Cache"), "hit");
  assert.equal((await worker.fetch(post(toolCall("get_latest_date", {})), env())).headers.get("X-1102tools-Cache"), null);
});

test("Edge L1 cache isolates 2026-07-28 modern responses from legacy handshake clients", async () => {
  const edgeStore = new Map<string, string>();
  const prevCaches = (globalThis as any).caches;
  (globalThis as any).caches = {
    default: {
      match: async (key: Request) => (edgeStore.has(key.url) ? new Response(edgeStore.get(key.url), {headers: {"Content-Type": "application/json"}}) : undefined),
      put: async (key: Request, res: Response) => { edgeStore.set(key.url, await res.text()); },
    },
  };
  let calls = 0;
  try {
    const worker = makeWorker(async (request, body) => {
      calls++;
      const msg = JSON.parse(new TextDecoder().decode(body!));
      const ver = request.headers.get("MCP-Protocol-Version");
      const isModern = ver !== null && !["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"].includes(ver);
      const result: Record<string, unknown> = {content: [{text: "{}", type: "text"}], isError: false, structuredContent: {ok: true}};
      if (isModern) {
        result.resultType = "complete";
        result._meta = {"io.modelcontextprotocol/serverInfo": {name: "ecfr", version: "1.1.15"}};
      }
      return new Response(JSON.stringify({jsonrpc: "2.0", id: msg.id, result}), {headers: {"Content-Type": "application/json", "X-1102tools-Backend": "live"}});
    });
    const reqArgs = {section: "15.305"};
    const legacy1 = await worker.fetch(post(toolCall("get_corrections", reqArgs), {"MCP-Protocol-Version": "2025-11-25"}), env());
    assert.equal(legacy1.headers.get("X-1102tools-Cache"), "miss");
    const legacy1Json = await legacy1.json() as any;
    assert.equal(legacy1Json.result.resultType, undefined);

    // Subsequent 2026-07-28 call must MISS the legacy cache entry and return modern fields.
    const modern1 = await worker.fetch(modern("tools/call", {name: "get_corrections", arguments: reqArgs}), env());
    assert.equal(modern1.headers.get("X-1102tools-Cache"), "miss");
    const modern1Json = await modern1.json() as any;
    assert.equal(modern1Json.result.resultType, "complete");
    assert.ok(modern1Json.result._meta?.["io.modelcontextprotocol/serverInfo"]);

    // Second modern call hits the modern cache entry; second legacy call hits the legacy entry.
    const modern2 = await worker.fetch(modern("tools/call", {name: "get_corrections", arguments: reqArgs}), env());
    assert.equal(modern2.headers.get("X-1102tools-Cache"), "hit");
    assert.equal((await modern2.json() as any).result.resultType, "complete");
    const legacy2 = await worker.fetch(post(toolCall("get_corrections", reqArgs), {"MCP-Protocol-Version": "2025-11-25"}), env());
    assert.equal(legacy2.headers.get("X-1102tools-Cache"), "hit");
    assert.equal((await legacy2.json() as any).result.resultType, undefined);
    assert.equal(calls, 2);
  } finally {
    (globalThis as any).caches = prevCaches;
  }
});

test("forwarded D1 calls do not double-count RATE_COUNTER and invalid LIVE_TOOLS args burn zero quota", async () => {
  const hits: {key: string; limit: number}[] = [];
  const RATE_COUNTER = {
    idFromName: (name: string) => name,
    get: () => ({fetch: async (_url: string, init?: RequestInit) => {
      const {key, limit} = JSON.parse(String(init?.body));
      hits.push({key, limit});
      return new Response(null, {status: 204});
    }}),
  };
  const {worker, sent} = recordingWorker();
  const limited = env(true, db, {RATE_COUNTER});
  const from = (body: unknown) => post(body, {"CF-Connecting-IP": "1.2.3.4"});

  // Forwarded D1 tool (past date) must charge the 600/min exact counter ONCE (plus 1 live 60/min counter), not twice.
  const res = await worker.fetch(from(toolCall("get_cfr_content", {section: "15.305", date: "2025-01-01"})), limited);
  assert.equal(res.status, 200);
  assert.equal(sent.length, 1);
  assert.equal(hits.filter(h => h.limit === 600).length, 1, "600/min counter must be incremented once, not twice");
  assert.equal(hits.filter(h => h.limit === 60).length, 1, "60/min live counter must be incremented once");

  // Invalid LIVE_TOOLS arguments fail validateArgs before charging any rate limit.
  hits.length = 0;
  const bad = await worker.fetch(from(toolCall("search_cfr", {bogus_param: 1})), limited);
  assert.equal(bad.status, 200);
  const badJson = await bad.json() as any;
  assert.equal(badJson.result.isError, true);
  assert.equal(hits.length, 0, "invalid LIVE_TOOLS args must not charge RATE_COUNTER");
  assert.equal(sent.length, 1);
});

test("D1 validation catches cited-title mismatches and Title 48 chapter conflicts", async () => {
  // lookup_far_clause has no title_number: another title's cite points to get_cfr_content (2026-12-21).
  assert.equal(await errorText("lookup_far_clause", {section_id: "2 CFR 200.320"}), "Error executing tool lookup_far_clause: "
    + "section_id='2 CFR 200.320' is in title 2, but lookup_far_clause reads Title 48 (the FAR and its supplements) only. "
    + "Use get_cfr_content with title_number=2 and section='200.320'.");
  assert.match(await errorText("get_cfr_structure", {title_number: 48, chapter: "1", part: "252", depth: 1}), /252 is in Title 48 chapter 2/);
  assert.match(await errorText("get_cfr_content", {title_number: 48, chapter: "1", part: "252", subpart: "A"}), /252 is in Title 48 chapter 2/);
});

test("reserved Title 48 chapters say reserved; a single section over 4 MB says it can't be narrowed (2026-12-21)", async () => {
  for (const chapter of ["51", "53"]) {
    const text = await errorText("get_cfr_content", {chapter, part: `${chapter}01`});
    assert.match(text, new RegExp(`Title 48 chapter ${chapter} \\(Department of the (Army|Air Force)[^)]*\\) is reserved`));
    assert.doesNotMatch(text, /not a valid/);
  }
  const {sqlite, db: big} = copy();
  const row = sqlite.prepare("SELECT key, structure FROM nodes WHERE title = 48 AND type = 'section' AND identifier = '15.305'").get() as any;
  assert.ok(row, "fixture has 48 CFR 15.305");
  const structure = JSON.parse(row.structure);
  structure.size = 5_000_000;
  sqlite.prepare("UPDATE nodes SET structure = ? WHERE title = 48 AND key = ?").run(JSON.stringify(structure), row.key);
  const result = await call("get_cfr_content", {section: "15.305"}, big);
  assert.equal(result.isError, true);
  assert.equal(result.content[0].text, "Error executing tool get_cfr_content: Section 15.305 of Title 48 is more than 4 MB of XML, "
    + "over the hosted server's limit for one answer, and eCFR can't send part of a section, so it can't be read here. "
    + "Read it on ecfr.gov (https://www.ecfr.gov/current/title-48/section-15.305), or run the local ecfr-mcp package "
    + "(uvx ecfr-mcp), which has no size limit and returns long text in pages.");
  assert.doesNotMatch(result.content[0].text, /section=/);
});

test("/privacy describes the 1102tools server with Cloudflare as the pass-through, in 1102tools voice", async () => {
  const {worker} = recordingWorker();
  const res = await worker.fetch(new Request("https://ecfr.1102tools.com/privacy"), env());
  assert.equal(res.status, 200);
  const text = await res.text();
  assert.ok(!/D1|container|Cloudflare database|Origin\b/.test(text));
  assert.ok(!/\b(we|our|us)\b/i.test(text));
  assert.ok(!/plain\s+english/i.test(text));
  assert.match(text, /encrypted tunnel to a server 1102tools runs/);
  assert.match(text, /If the 1102tools server is down, Cloudflare answers instead/);
});

test("ECFR-3, ECFR-5, ECFR-8: writing- version skips edge cache, punctuation term rejected, and /health checks D1 meta.version", async () => {
  // ECFR-5: punctuation-only term rejected in D1 handler
  assert.match(await errorText("find_far_definition", {term: "---"}), /no words left/);

  // ECFR-8: /health returns 503 when meta.version is missing or D1 throws
  const {worker} = recordingWorker();
  const missingDb = {
    prepare: () => ({all: async () => ({results: []})}),
    batch: async () => [],
  };
  const missingHealth = await worker.fetch(new Request("https://ecfr.1102tools.com/health"), env(true, missingDb));
  assert.equal(missingHealth.status, 503);
  const brokenDb = {
    prepare: () => ({all: async () => { throw new Error("D1_ERROR"); }}),
    batch: async () => { throw new Error("D1_ERROR"); },
  };
  const brokenHealth = await worker.fetch(new Request("https://ecfr.1102tools.com/health"), env(true, brokenDb));
  assert.equal(brokenHealth.status, 503);

  // ECFR-3: writing- sentinel in meta.version bypasses answer cache put/match
  const writingSqlite = new DatabaseSync(":memory:");
  writingSqlite.exec(read("../schema.sql"));
  writingSqlite.prepare("INSERT INTO titles VALUES (?, ?, ?)").run(48, JSON.stringify({number: 48, name: "FAR", up_to_date_as_of: "2026-10-29", reserved: false}), "h1");
  writingSqlite.prepare("INSERT INTO meta VALUES ('version', 'writing-2026-12-14T00:00:00Z-abc12345')").run();
  const writingDb = d1(writingSqlite);
  const stored = new Map<string, Response>();
  const fakeCache = {
    match: async (k: Request) => stored.get(k.url),
    put: async (k: Request, r: Response) => { stored.set(k.url, r); },
  };
  const prevCaches = (globalThis as any).caches;
  (globalThis as any).caches = {default: fakeCache};
  try {
    const res = await worker.fetch(post(toolCall("get_latest_date", {title_number: 48})), env(true, writingDb));
    assert.equal(res.status, 200);
    assert.equal(stored.size, 0, "responses during writing- version must not be cached");
  } finally {
    (globalThis as any).caches = prevCaches;
    writingSqlite.close();
  }
});

test("HTTP edge polish: HEAD publicDocs, Allow: GET on /health 405, and case-insensitive Content-Type", async () => {
  const {worker} = recordingWorker();
  const headPrivacy = await worker.fetch(new Request("https://ecfr.1102tools.com/privacy", {method: "HEAD"}), env());
  assert.equal(headPrivacy.status, 200);
  assert.equal(await headPrivacy.text(), "");

  const postHealth = await worker.fetch(new Request("https://ecfr.1102tools.com/health", {method: "POST"}), env());
  assert.equal(postHealth.status, 405);
  assert.equal(postHealth.headers.get("Allow"), "GET");

  const mixedCt = await worker.fetch(
    post({jsonrpc: "2.0", id: 1, method: "ping"}, {"Content-Type": "Application/JSON; charset=utf-8"}),
    env(),
  );
  assert.equal(mixedCt.status, 200);
});

test("whole-title get_cfr_structure (>MAX_ROWS nodes) answers from D1 in 1 batch without forwarding live", async () => {
  let forwarded = false;
  const worker = makeWorker(async () => { forwarded = true; return new Response("should not forward", {status: 500}); });
  const titleJson = JSON.stringify({number: 48, name: "Federal Acquisition Regulations System", up_to_date_as_of: "2026-12-15", reserved: false});
  const rootRow = {key: "", type: "title", identifier: "48", structure: JSON.stringify({identifier: "48", type: "title", label: "Title 48", children: true}), children: JSON.stringify(["chapter:1"])};
  const chRow = {key: "chapter:1", type: "chapter", identifier: "1", structure: JSON.stringify({identifier: "1", type: "chapter", label: "Chapter 1", children: true}), children: JSON.stringify(["chapter:1/part:1"])};
  const partRow = {key: "chapter:1/part:1", type: "part", identifier: "1", structure: JSON.stringify({identifier: "1", type: "part", label: "Part 1", children: true}), children: JSON.stringify(["chapter:1/part:1/subpart:1.1"])};
  const subRow = {key: "chapter:1/part:1/subpart:1.1", type: "subpart", identifier: "1.1", structure: JSON.stringify({identifier: "1.1", type: "subpart", label: "Subpart 1.1", children: true}), children: JSON.stringify(["chapter:1/part:1/subpart:1.1/subject_group:A"])};
  const grpRow = {key: "chapter:1/part:1/subpart:1.1/subject_group:A", type: "subject_group", identifier: "A", structure: JSON.stringify({identifier: "A", type: "subject_group", label: "Group A", children: true}), children: JSON.stringify(["chapter:1/part:1/subpart:1.1/subject_group:A/section:1.101"])};
  let batches = 0;
  const bigDb = {
    prepare(sql: string) {
      return {
        bind() { return {sql, async all() { return {results: []}; }}; },
      };
    },
    async batch(stmts: any[]) {
      batches++;
      return stmts.map((s: any) => {
        if (/FROM titles/i.test(s.sql)) return {results: [{json: titleJson}]};
        if (/COUNT\(\*\) AS n/i.test(s.sql)) return {results: [{n: 25000, approx_chars: 8_300_000}]};
        if (/key = ''/i.test(s.sql)) return {results: [rootRow]};
        return {results: [chRow, partRow, subRow, grpRow]};
      });
    },
  };
  const res = await worker.fetch(
    post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_cfr_structure", arguments: {title_number: 48}}}),
    {...env(), DB: bigDb as any},
  );
  assert.equal(res.status, 200);
  assert.equal(forwarded, false, "big whole-title structure must not forward to live ecfr.gov");
  assert.equal(batches, 1, "must answer in a single D1 batch");
  assert.equal(res.headers.get("X-1102tools-Backend"), "d1");
  const body = JSON.parse(await res.text());
  const parsed = JSON.parse(body.result.content[0].text);
  assert.match(parsed.note, /8,300,000 characters/);
});

// ---------- origin server first, pure pass-through when it is down ----------

const untouchable = {
  prepare() { throw new Error("the copy must not be read"); },
  async batch() { throw new Error("the copy must not be read"); },
};
let originCounter = 0;
const originEnv = (extra: Record<string, unknown> = {}) =>
  env(true, untouchable, {ORIGIN_URL: `https://ecfr-origin-${++originCounter}.test`, ORIGIN_SECRET: "s3cret", ...extra});

test("with the origin server up, every MCP POST is answered there", async () => {
  const seen: {url: string; headers: Headers}[] = [];
  const fetchMock = mock.method(globalThis, "fetch", async (url: string, init: RequestInit) => {
    seen.push({url, headers: new Headers(init.headers)});
    return new Response('{"jsonrpc":"2.0","id":1,"result":{"content":[],"isError":false}}',
      {headers: {"Content-Type": "application/json", "X-1102tools-Release": "abc123"}});
  });
  try {
    const {worker, sent} = recordingWorker();
    for (const body of [toolCall("get_cfr_content", {section: "15.305"}), toolCall("search_cfr", {query: "novation"}),
      {jsonrpc: "2.0", id: 1, method: "tools/list"}]) {
      const res = await worker.fetch(post(body), originEnv());
      assert.equal(res.headers.get("X-1102tools-Backend"), "origin");
    }
    assert.equal(sent.length, 0, "nothing goes to ecfr.gov from the Worker");
    assert.equal(seen.length, 3);
    assert.ok(seen.every(s => s.url.endsWith("/mcp") && s.headers.get("X-Origin-Auth") === "s3cret"));
  } finally {
    fetchMock.mock.restore();
  }
});

test("with the origin server down or on another release, the Worker is a pure pass-through", async () => {
  for (const failure of ["down", "release"] as const) {
    const fetchMock = mock.method(globalThis, "fetch", async () => {
      if (failure === "down") throw new TypeError("fetch failed");
      return new Response("{}", {headers: {"Content-Type": "application/json", "X-1102tools-Release": "other"}});
    });
    try {
      const {worker, sent} = recordingWorker();
      const e = originEnv();
      // Current text, which the copy answered before, goes to ecfr.gov too: D1 is never read.
      const content = await worker.fetch(post(toolCall("get_cfr_content", {section: "15.305"})), e);
      assert.equal(content.headers.get("X-1102tools-Backend"), "pass-through");
      const live = await worker.fetch(post(toolCall("search_cfr", {query: "novation"})), e);
      assert.equal(live.status, 200);
      assert.deepEqual(sent.map(s => JSON.parse(s.body).params.name), ["get_cfr_content", "search_cfr"]);
      // The protocol is answered in the Worker.
      const list = await worker.fetch(post({jsonrpc: "2.0", id: 1, method: "tools/list"}), e);
      assert.equal(JSON.parse(await list.text()).result.tools.length, 13);
      // Bad arguments are still refused here, without a call to ecfr.gov.
      const bad = await worker.fetch(post(toolCall("get_cfr_content", {title_number: "x"})), e);
      assert.equal(JSON.parse(await bad.text()).result.isError, true);
      assert.equal(sent.length, 2);
      const health = await worker.fetch(new Request("https://ecfr.1102tools.com/health"), e);
      const status = JSON.parse(await health.text());
      assert.equal(status.status, "ok");
      assert.equal(status.mode, "pass_through");
      assert.equal(health.headers.get("X-1102tools-Backend"), "pass-through");
    } finally {
      fetchMock.mock.restore();
    }
  }
});

test("the origin server's own code answers current text from its SQLite copy", async () => {
  const {sqliteD1, MemoryCache} = await import("../src/origin.ts");
  const sqlite = new DatabaseSync(FIXTURE, {readOnly: true});
  const cache = new MemoryCache(1 << 20);
  const {worker, sent} = recordingWorker();
  const e = env(true, sqliteD1(() => sqlite), {ANSWER_CACHE: cache});
  for (let i = 0; i < 2; i++) {
    const res = await worker.fetch(post(toolCall("get_cfr_content", {section: "15.305"})), e);
    assert.equal(res.headers.get("X-1102tools-Backend"), "d1");
    assert.equal(res.headers.get("X-1102tools-Cache"), i ? "hit" : "miss");
    const direct = await callTool("get_cfr_content", {section: "15.305"}, env()) as any;
    assert.equal(JSON.parse(await res.text()).result.content[0].text, direct.content[0].text);
  }
  await worker.fetch(post(toolCall("search_cfr", {query: "novation"})), e);
  assert.equal(sent.length, 1, "live tools go from the origin server to ecfr.gov");
});

test("the origin server's answer cache stays within its size", async () => {
  const {MemoryCache} = await import("../src/origin.ts");
  const cache = new MemoryCache(8000);
  for (let i = 0; i < 20; i++) await cache.put(new Request(`https://k/${i}`), new Response("x".repeat(400)));
  assert.equal(await cache.match(new Request("https://k/0")), undefined);
  assert.equal(await (await cache.match(new Request("https://k/19")))!.text(), "x".repeat(400));
  await cache.put(new Request("https://k/big"), new Response("x".repeat(5000)));
  assert.equal(await cache.match(new Request("https://k/big")), undefined, "one answer may not take over the cache");
});

test("through the origin server, the edge cache reads the request: SSE-only Accept and Mcp-Name checks reach the server", async () => {
  const calls: Headers[] = [];
  const fetchMock = mock.method(globalThis, "fetch", async (_url: string, init: RequestInit) => {
    calls.push(new Headers(init.headers));
    return new Response(JSON.stringify({jsonrpc: "2.0", id: 1, result: {content: [{type: "text", text: "{\"total\":1,\"results\":[1]}"}], isError: false}}),
      {headers: {"Content-Type": "application/json", "X-1102tools-Release": "abc123"}});
  });
  const cache = memoryCache();
  const globals = globalThis as {caches?: unknown};
  const saved = globals.caches;
  globals.caches = {default: cache};
  try {
    const {worker} = recordingWorker();
    const e = originEnv();
    const body = toolCall("get_cfr_content", {section: "15.305"});
    assert.equal((await worker.fetch(post(body), e)).headers.get("X-1102tools-Cache"), "miss");
    assert.equal((await worker.fetch(post(body), e)).headers.get("X-1102tools-Cache"), "hit");
    assert.equal(calls.length, 1);
    // A client that accepts only an event stream gets the server's own answer, not a stored JSON one.
    const sse = await worker.fetch(post(body, {Accept: "text/event-stream"}), e);
    assert.equal(sse.headers.get("X-1102tools-Backend"), "origin");
    assert.equal(calls.length, 2);
    // 2026-07-28: a missing or mismatched Mcp-Name goes to the server for its -32020 answer.
    const modern = {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": "tools/call"};
    await worker.fetch(post(body, {...modern, "Mcp-Name": "get_cfr_content"}), e);
    assert.equal(calls.length, 3);
    assert.equal((await worker.fetch(post(body, {...modern, "Mcp-Name": "get_cfr_content"}), e)).headers.get("X-1102tools-Cache"), "hit");
    await worker.fetch(post(body, {...modern, "Mcp-Name": "search_cfr"}), e);
    await worker.fetch(post(body, modern), e);
    assert.equal(calls.length, 5);
  } finally {
    globals.caches = saved;
    fetchMock.mock.restore();
  }
});

test("the origin server's answer cache honors max-age like the Cache API", async () => {
  const {MemoryCache} = await import("../src/origin.ts");
  let now = 1_000_000;
  const cache = new MemoryCache(1 << 20, () => now);
  await cache.put(new Request("https://k/short"), new Response("a", {headers: {"Cache-Control": "public, max-age=60"}}));
  await cache.put(new Request("https://k/shared"), new Response("b", {headers: {"Cache-Control": "max-age=600, s-maxage=30"}}));
  await cache.put(new Request("https://k/forever"), new Response("c"));
  await cache.put(new Request("https://k/none"), new Response("d", {headers: {"Cache-Control": "max-age=0"}}));
  await cache.put(new Request("https://k/nostore"), new Response("e", {headers: {"Cache-Control": "no-store"}}));
  assert.equal(await (await cache.match(new Request("https://k/short")))!.text(), "a");
  assert.equal(await cache.match(new Request("https://k/none")), undefined);
  assert.equal(await cache.match(new Request("https://k/nostore")), undefined);
  now += 30_000;
  assert.equal(await cache.match(new Request("https://k/shared")), undefined, "s-maxage wins");
  assert.equal(await (await cache.match(new Request("https://k/short")))!.text(), "a");
  now += 30_000;
  assert.equal(await cache.match(new Request("https://k/short")), undefined, "gone once max-age has passed");
  assert.equal(await (await cache.match(new Request("https://k/forever")))!.text(), "c");
});

test("the origin server sends the copy's data version and caps the edge lifetime of copy answers", async () => {
  const {originAnswerHeaders, SqliteCopy} = await import("../../shared/origin-node.ts");
  const copy = {version: () => "2026-12-19T05:00:00.000Z"};
  const saved = process.env.ORIGIN_EDGE_TTL;
  delete process.env.ORIGIN_EDGE_TTL;
  try {
    const copyAnswer: Record<string, string> = {"x-1102tools-answer": "copy"};
    originAnswerHeaders(copyAnswer, {copy, edgeTtl: 3600});
    assert.equal(copyAnswer["x-1102tools-data-version"], "2026-12-19T05:00:00.000Z");
    assert.equal(copyAnswer["x-1102tools-edge-ttl"], "3600");
    const shorter: Record<string, string> = {"x-1102tools-edge-ttl": "60"};
    originAnswerHeaders(shorter, {copy, edgeTtl: 3600});
    assert.equal(shorter["x-1102tools-edge-ttl"], "60", "the server's own shorter limit stays");
    const live: Record<string, string> = {"x-1102tools-answer": "live"};
    originAnswerHeaders(live, {copy, edgeTtl: 3600});
    assert.deepEqual(live, {"x-1102tools-answer": "live"}, "answers read live keep their own lifetime");
    const uncapped: Record<string, string> = {};
    originAnswerHeaders(uncapped, {copy});
    assert.equal(uncapped["x-1102tools-edge-ttl"], undefined);
    process.env.ORIGIN_EDGE_TTL = "900";
    const configured: Record<string, string> = {};
    originAnswerHeaders(configured, {copy, edgeTtl: 3600});
    assert.equal(configured["x-1102tools-edge-ttl"], "900");
  } finally {
    if (saved === undefined) delete process.env.ORIGIN_EDGE_TTL;
    else process.env.ORIGIN_EDGE_TTL = saved;
  }
  // The copy's version is its file's last change, as text that sorts by time.
  const dir = mkdtempSync(join(tmpdir(), "ecfr-version-"));
  const path = join(dir, "copy.sqlite");
  copyFileSync(FIXTURE, path);
  const version = new SqliteCopy(path).version();
  assert.match(version!, /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/);
  assert.equal(new SqliteCopy(join(dir, "missing.sqlite")).version(), null);
});

test("calls that can reach ecfr.gov keep the live limit; current text by number does not count toward it", () => {
  const go = (name: string, args: Record<string, unknown>) => canGoLive(new TextEncoder().encode(JSON.stringify(toolCall(name, args))).buffer as ArrayBuffer);
  assert.equal(go("get_cfr_content", {section: "15.305"}), false);
  assert.equal(go("lookup_far_clause", {section_ids: ["52.212-4"], date: null}), false);
  assert.equal(go("get_cfr_content", {section: "15.305", date: "2025-01-01"}), true);
  assert.equal(go("get_cfr_content", {section: "15.305", raw_xml: true}), true);
  assert.equal(go("find_far_definition", {term: "offeror"}), true);
  assert.equal(go("search_cfr", {query: "set-aside"}), true);
});
