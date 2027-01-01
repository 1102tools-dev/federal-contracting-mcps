// What the tool-call log keeps about a call (src/outcomes.ts, src/notes.ts): filter
// names, note codes and a rough count, all from fixed lists. Nothing a caller typed
// and nothing from an answer may ever be in it.
import assert from "node:assert/strict";
import {readFileSync, readdirSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {after, before, beforeEach, mock, test} from "node:test";
import {resetDataVersions, resetOriginProbes} from "../../shared/edge.ts";
import index from "../src/index.ts";
import {keywordQuery} from "../src/keywords.ts";
import {NOTES, UNLABELED, note, noteCode} from "../src/notes.ts";
import {ATTACHMENT_READS, FILTERS, SCOPE_HEADER, SIZES, outcome} from "../src/outcomes.ts";
import {publicDocs} from "../src/public-docs.ts";
import {TOOLS} from "../src/tools.ts";
import worker, {callTool} from "../src/worker.ts";
import {attachmentsD1, buildAttachments} from "./attachments-fixture.ts";
import {d1} from "./d1.ts";
import {NOON, addGrant, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());
beforeEach(() => { resetOriginProbes(); resetDataVersions(); });

const ALL = ["posted", "forecasted", "closed", "archived"];
const request = (name: string, args: unknown) => JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}});
const answer = (data: unknown, isError = false) => JSON.stringify({jsonrpc: "2.0", id: 1, result: {content: [], isError, ...(isError ? {} : {structuredContent: data})}});

/** Every note an answer carries. */
const notesOf = (data: any): string[] => [data.warning, data.contact?.note, data.attachments?.note, ...(data.notes ?? []), ...(data.results ?? []).flatMap((r: any) => r.notes)].filter(Boolean);

/** The hand-made records, with ones added for the notes they do not bring about. */
function fullDatabase(): DatabaseSync {
  const db = buildDatabase();
  db.exec("BEGIN");
  for (let id = 1000; id < 6200; id++) addGrant(db, {id, number: `N-${id}`, title: "Filler", post_date: "2026-12-02"});
  for (let id = 7000; id < 7060; id++) addGrant(db, {id, number: "SAME-1", title: "Same", post_date: "2026-12-02"});
  addGrant(db, {id: 8000, number: "LATE", title: "Late forecast", record_type: "forecast", post_date: "2019-01-01", est_close_date: "2019-06-15"});
  addGrant(db, {id: 8001, number: "LONG", title: "x".repeat(255), description: `${"word ".repeat(3599)}Patri`, post_date: "2026-12-02"});
  const add = (id: number, agency_code: string, agency_name: string, top_agency_code: string, top_agency_name: string) =>
    addGrant(db, {id, number: `A-${id}`, title: "Agency", agency_code, agency_name, top_agency_code, top_agency_name, post_date: "2026-12-02"});
  add(8002, "ED", "Department of Education", "ED", "Department of Education");
  add(8003, "DOL-OPE", "Office of Postsecondary Education", "DOL", "Department of Labor");
  add(8004, "DOI-BOR", "Water Office", "DOI", "Department of the Interior");
  add(8005, "DOI-USGS1", "Water Survey", "DOI", "Department of the Interior");
  addGrant(db, {id: 8006, number: "OTHERS", title: "Others only", post_date: "2026-12-02", eligibility: ["25"]});
  addGrant(db, {id: 8007, number: "FILLED", title: "Placeholder ceiling", post_date: "2026-12-02", award_ceiling: 999_999_999});
  addGrant(db, {id: 8008, number: "FILLED-2", title: "Placeholder amounts", post_date: "2026-12-02", award_ceiling: 1, award_floor: 1});
  addGrant(db, {id: 8009, number: "FILLED-3", title: "Placeholder floor", post_date: "2026-12-02", award_floor: 1});
  db.exec("COMMIT");
  return db;
}

const search = (args: object): [string, object] => ["search_grants", args];
const CALLS: [string, object][] = [
  search({}), search({keywords: "", agency: " ", assistance_listing: ""}), search({agency: "Atlantis"}), search({agency: "NIH"}), search({agency: "Water"}), search({agency: "Office"}), search({agency: "ED"}), search({agency: "NCI"}), search({agency: "NIH and DOE"}), search({agency: "Oceani"}),
  search({agency: "Bureau of Oce"}), search({agency: "'quoted' \"both\"\nlines"}),
  search({keywords: "grants for cancer"}), search({keywords: "cancer -lung"}), search({keywords: "cancer OR lung | heart NEAR brain"}), search({keywords: "cancer|lung"}),
  ...["ab* cancer", "title:cancer", "COVID -19", "cancer not lung", "can*cer", "cancer NOT", '"cancer', "don't stop cancer", '"cancer* research"', "cancer zebra", "health - cancer !lung [rural] school~", "cancer 'lung care'", "no cost sharing"].map(keywords => search({keywords})),
  search({keywords: "cancer", agency: "DOE"}), search({eligibility: ["universities"]}),
  search({funding_instruments: ["G"], posted_from: "2026"}), search({sort: "largest_award"}), search({keywords: "10% cancer"}),
  search({eligibility: ["06"]}), search({closing_from: "2026-12-29"}), search({min_award_ceiling: 1}), search({limit: 1}), search({offset: 5000, limit: 100, statuses: ALL}),
  search({offset: 50, keywords: "cancer"}), search({statuses: ["forecasted"]}), search({keywords: "LONG"}), search({keywords: "placeholder"}),
  ...[101, 103, 105, 8000, 8001].map((opportunity_id): [string, object] => ["get_grant", {opportunity_id}]), ["get_grant", {opportunity_number: "SAME-1"}], ["get_grant", {opportunity_number: "dup-1"}],
  ...["agency", "sub_agency", "eligibility", "status", "posted_year"].map((group_by): [string, object] => ["summarize_grants", {group_by, top: 1, statuses: ALL}]),
  ["get_data_status", {}],
  ...[{attachment_index: 0}, {attachment_index: 2}, {attachment_filename: "ANNOUNCEMENT.pdf"}, {attachment_index: 1, attachment_offset: 90_000}].map((args): [string, object] => ["get_grant", {opportunity_id: 101, ...args}]),
  ["get_grant", {opportunity_id: 106}], ["get_grant", {opportunity_id: 109}],
  ...["lobbying certification", "telehealth -lung", "telehealth zebra"].map((keywords): [string, object] => ["search_attachments", {keywords}]),
  ["search_attachments", {keywords: "telehealth zebra", opportunity_id: 102, max_passages: 1}],
  ["search_attachments", {keywords: "telehealth -services", opportunity_id: 102}],
];
/** Where attachments are read from: a finished run, one with two versions of an announcement, one whose own page has expired, one with a file to search inside, one laid out in a way not known, one from before opportunity 101 changed, none yet, a file that fails, and no file to search. */
const fail = () => { throw new Error("unreadable"); };
const REVISED = [{opportunity_id: 101, name: "NOFO.pdf", folder: "Full Announcement", created: "2026-11-01", text: "Lobbying certification."},
  {opportunity_id: 101, name: "NOFO Amendment 1.pdf", folder: "Revised Full Announcement", created: "2026-12-01", text: "Lobbying certification, amended."},
  {opportunity_id: 101, name: "ANNOUNCEMENT.pdf", text: "Telehealth."}];
const EXPIRED = [{opportunity_id: 101, name: "PAR.html", status: "pointer", reason: "points_to_other_site"},
  {opportunity_id: 101, name: "Expired PAR", source: "nih_guide", url: "https://grants.nih.gov/par", text: "Lobbying certification, expired.", page_state: "expired"},
  {opportunity_id: 101, name: "ANNOUNCEMENT.pdf", text: "Telehealth."}];
const LONGER = [{opportunity_id: 102, name: "NOFO.pdf", text: `Telehealth. ${"Filler words. ".repeat(40)}Telehealth.`}, {opportunity_id: 102, name: "NOFO again.pdf", text: `Telehealth. ${"Filler words. ".repeat(40)}Telehealth.`}, {opportunity_id: 102, name: "Map.png", status: "skipped", reason: "image"},
  ...["ANNOUNCEMENT.pdf", "Terms.pdf", "Forms.pdf"].map(name => ({opportunity_id: 101, name, text: "Telehealth."}))];
const SOURCES = [{ATTACHMENTS_DB: attachmentsD1()}, {ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", REVISED))}, {ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", EXPIRED))}, {ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", LONGER))}, {ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", undefined, {schema_version: "4"}))},
  {ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", undefined, {daily_file_date: "2026-11-01"}))},
  {ATTACHMENTS_DB: attachmentsD1(new DatabaseSync(":memory:"))}, {ATTACHMENTS_DB: {prepare: fail, batch: fail}}, {}];

test("every note has a code: all answers' notes are counted, each under its own code, and every code is one a note can have", async () => {
  const DB = d1(fullDatabase());
  const seen = new Set<string>();
  const lines: string[] = [];
  const log = mock.method(console, "log", (line: string) => { lines.push(line); });
  try {
    for (const time of [NOON, NOON + 3 * 86_400_000]) {
      mock.timers.setTime(time);
      const calls = [...CALLS.map(call => [call, SOURCES[0]] as const),
        ...SOURCES.slice(1).flatMap(source => CALLS.filter(([name]) => /^get_|attachments/.test(name)).map(call => [call, source] as const))];
      for (const [[name, args], source] of calls) {
        const {isError, structuredContent, content} = await callTool(name, args as any, {DB, ...source} as any) as any;
        if (isError) {
          // Asked for what is in attachments while they cannot be read: the refusal has that note's words and code.
          const label = outcome(request(name, args), JSON.stringify({result: {isError, content}}));
          const code = label?.match(/notes=([a-z_]+)$/)?.[1];
          assert.ok(source !== SOURCES[0] && code, content[0].text);
          seen.add(code);
          continue;
        }
        for (const text of notesOf(structuredContent)) {
          assert.notEqual(noteCode(text), UNLABELED, `no code in src/notes.ts for: ${text}`);
          seen.add(noteCode(text));
        }
      }
    }
  } finally {
    log.mock.restore();
    mock.timers.setTime(NOON);
  }
  // note() logs a line when a note's words no longer fit the code it was made with.
  assert.deepEqual(lines.filter(line => !line.startsWith('{"event":"attachments_failed","where":')), []);
  assert.deepEqual([...seen].sort(), Object.keys(NOTES).sort(), "add a call here that brings about the new note");
});

test("a note can only be made with a code, and one whose words don't fit it is reported by code alone", () => {
  for (const file of readdirSync(new URL("../src/", import.meta.url))) {
    if (file === "notes.ts") continue;
    const source = readFileSync(new URL(`../src/${file}`, import.meta.url), "utf8");
    assert.doesNotMatch(source, /\bas Note\b(?!\[)|note: ["'`]|notes\.(?:push|unshift)\(["'`\[(]/, `${file}: make notes with note(code, text)`);
    for (const [, code] of source.matchAll(/\b(?:note|say)\("([^"]*)"/g)) assert.ok(Object.hasOwn(NOTES, code), code);
  }
  const lines: string[] = [];
  const log = mock.method(console, "log", (line: string) => { lines.push(line); });
  try {
    assert.equal(note("default_statuses", "New words about secretword."), "New words about secretword.");
  } finally { log.mock.restore(); }
  assert.deepEqual(lines, ['{"event":"note_miscounted","code":"default_statuses"}']);
  assert.equal(noteCode("New words about secretword."), UNLABELED);
});

test("what a note quotes never decides its code", () => {
  for (const text of ["was ignored in keywords: every word must match", "This data is out of date: ", "For only one of these, use its code."]) {
    for (const made of keywordQuery(`cancer -"${text}"`).notes) assert.equal(noteCode(made), "keywords_exclusion");
    assert.equal(noteCode(`No agency name or code matched '${text}'.`), "agency_not_matched");
    assert.equal(noteCode(`No close date is given. The posting says: ${text}`), "no_close_date");
  }
});

test("the label: a rough count, filters by name, and note codes, each only where it applies", () => {
  const {inputSchema} = TOOLS.find(tool => tool.name === "search_grants")!;
  assert.deepEqual(FILTERS.search_grants, Object.keys(inputSchema.properties).filter(name => !["limit", "offset", "sort"].includes(name)).sort());
  assert.deepEqual(FILTERS.summarize_grants, FILTERS.search_grants);
  assert.deepEqual(FILTERS.search_attachments, ["agency", "closing_from", "closing_to", "eligibility", "keywords", "max_award_ceiling", "min_award_ceiling", "opportunity_id", "opportunity_number", "posted_from", "posted_to", "statuses"]);
  assert.deepEqual(Object.keys(FILTERS), ["search_attachments", "search_grants", "summarize_grants"]);
  const size = (total_matches: number) => outcome(request("search_grants", {}), answer({total_matches, notes: []}));
  assert.deepEqual([0, 1, 9, 10, 99, 100, 90000].map(size), ["0", "1-9", "1-9", "10-99", "10-99", "100+", "100+"].map(s => `size=${s};filters=none`));
  assert.equal(outcome(request("search_grants", {statuses: ["posted"], keywords: "x", agency: null, assistance_listing: "  ", limit: 5, sort: "newest", madeup: "x"}),
    answer({total_matches: 3, notes: ["Not required in keywords: \"a\".", "brand new wording"], results: [{notes: ["No close date is given."]}, {notes: ["No close date is given."]}]})),
  "size=1-9;filters=keywords,statuses;notes=keywords_filler_dropped,no_close_date,unlabeled");
  assert.equal(outcome(request("search_grants", {keywords: "x"}), answer(null, true)), "filters=keywords", "a refused call");
  assert.equal(outcome(request("get_grant", {opportunity_id: 1}), answer({notes: []})), null);
  assert.equal(outcome(request("nope", {keywords: "x"}), answer(null, true)), null);
  assert.equal(outcome(request("constructor", {}), answer(null, true)), null);
  for (const odd of ["", "{", "[]", "null", '{"method":"tools/call"}', '{"method":"tools/call","params":7}', '{"method":"tools/list"}']) assert.equal(outcome(odd, odd), null, odd);
  assert.equal(outcome(request("search_grants", ["keywords"]), "not json"), "filters=none");
});

test("the label says when get_grant gave an attachment's text, and whether from its start or further in", async () => {
  const env = {DB: d1(fullDatabase()), ...SOURCES[0]} as any;
  const label = async (name: string, args: object) => outcome(request(name, args), JSON.stringify({result: await callTool(name, args as any, env)}));
  const read = async (args: object) => (await label("get_grant", {opportunity_id: 101, ...args}))?.match(/(?:^|;)(attachment=.*)$/)?.[1];
  assert.equal(await read({attachment_index: 0}), "attachment=read");
  assert.equal(await read({attachment_index: 0, attachment_offset: 0, attachment_max_chars: 1000}), "attachment=read");
  assert.equal(await read({attachment_filename: "SF424B.pdf"}), "attachment=read");
  assert.equal(await read({attachment_index: 0, attachment_offset: 100}), "attachment=more");
  assert.equal(await read({attachment_filename: "SF424B.pdf", attachment_offset: 5}), "attachment=more");
  // It comes last, after the parts there were before it.
  assert.match((await label("get_grant", {opportunity_id: 101, attachment_index: 0, attachment_offset: 100}))!, /^notes=[a-z_,]+;attachment=more$/);
  // Nothing read: a plain lookup, blank settings, a file with no text, past the end, a shared number, refusals.
  for (const args of [{}, {attachment_index: null, attachment_filename: null}, {attachment_filename: ""}, {attachment_index: 2}, {attachment_index: 1, attachment_offset: 90_000},
    {attachment_index: 99}, {attachment_filename: "Zyxwort"}, {attachment_index: 0, attachment_offset: -1}, {attachment_offset: 100}]) assert.equal(await read(args), undefined, JSON.stringify(args));
  assert.doesNotMatch((await label("get_grant", {opportunity_number: "SAME-1", attachment_index: 0}))!, /attachment=/);
  for (const source of SOURCES.slice(-3)) {
    const {isError, content} = await callTool("get_grant", {opportunity_id: 101, attachment_index: 0}, {...env, ATTACHMENTS_DB: undefined, ...source}) as any;
    assert.equal(isError, true);
    assert.doesNotMatch(outcome(request("get_grant", {opportunity_id: 101, attachment_index: 0}), JSON.stringify({result: {isError, content}}))!, /attachment=/);
  }
  // No other tool has it, whatever it was sent or answered.
  for (const [name, args] of CALLS) if (name !== "get_grant") assert.doesNotMatch(await label(name, args) ?? "", /attachment=/, name);
  const given = {attachment_text: {name: "Zyxwort", offset: 8675309, text: "Zyxwort"}, notes: []};
  for (const {name} of TOOLS) assert.equal(outcome(request(name, {attachment_index: 0, attachment_offset: 8675309}), answer(given)),
    name === "get_grant" ? "attachment=more" : Object.hasOwn(FILTERS, name) ? "filters=none" : null, name);
  for (const attachment_text of [null, "Zyxwort", [], {}, {text: null, reason: "image"}, {text: "", offset: 9}]) assert.equal(outcome(request("get_grant", {opportunity_id: 1}), answer({attachment_text})), null);
});

/** Runs calls through the production Worker over an origin server with this database; returns the log lines. */
async function logged(calls: [string, unknown][], options: {up?: boolean; cache?: boolean; headers?: Record<string, string>; extra?: Record<string, string>} = {}) {
  const lines: any[] = [];
  const own = {DB: d1(fullDatabase()), ATTACHMENTS_DB: attachmentsD1(), REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "abc123"} as any;
  const fetchMock = mock.method(globalThis, "fetch", (async (url: string, init: RequestInit) => {
    if (options.up === false) throw new TypeError("fetch failed");
    const response = await worker.fetch(new Request(url, init), own);
    return new Response(response.body, {status: response.status, headers: {...Object.fromEntries(response.headers), "X-1102tools-Release": "abc123", ...options.extra}});
  }) as any);
  const log = mock.method(console, "log", (line: string) => { lines.push(JSON.parse(line)); });
  const previous = (globalThis as any).caches;
  const store = new Map<string, Response>();
  if (options.cache) (globalThis as any).caches = {default: {match: async (key: Request) => store.get(key.url)?.clone(), put: async (key: Request, value: Response) => { store.set(key.url, value.clone()); }}};
  const answers: any[] = [];
  try {
    const env = {...own, ORIGIN_URL: `https://outcomes-${Math.random()}.test`, ORIGIN_SECRET: "s3cret", OWN_CALLS_SECRET: "mine"};
    for (const [name, args] of calls) {
      const response = await index.fetch(new Request("https://grants-gov.1102tools.com/mcp", {method: "POST",
        headers: {"Content-Type": "application/json", Accept: "application/json", "User-Agent": "Claude-User", ...options.headers}, body: request(name, args)}), env, {waitUntil() {}, passThroughOnException() {}} as any);
      answers.push(await response.json());
    }
  } finally {
    fetchMock.mock.restore();
    log.mock.restore();
    if (previous === undefined) delete (globalThis as any).caches;
    else (globalThis as any).caches = previous;
  }
  return {lines: lines.filter(line => line.event === "tool_call"), all: lines, answers, own};
}

test("the log line has the label whichever side answers, on a kept answer too, and the answer is unchanged", async () => {
  const call: [string, unknown] = ["search_grants", {keywords: "grants for cancer", agency: "NIH"}];
  const label = "size=1-9;filters=agency,keywords;notes=agency_matched,attachments_not_searched,default_statuses,keywords_filler_dropped";
  const {lines, answers, own} = await logged([call, call], {cache: true, extra: {[SCOPE_HEADER]: "from=elsewhere"}});
  assert.deepEqual(lines.map(line => [line.backend, line.cache, line.result, line.scope]), [["origin", "miss", "ok", label], ["edge-cache", "hit", "ok", label]]);
  const direct = await callTool("search_grants", call[1] as any, own);
  for (const {result} of answers) assert.deepEqual(result, JSON.parse(JSON.stringify(direct)));
  const backup = await logged([call, ["search_grants", {limit: 0, agency: "NIH"}], ["get_data_status", {}]], {up: false});
  assert.deepEqual(backup.lines.map(line => [line.backend, line.result, line.mistake, line.setting, line.scope]),
    [["backup", "ok", undefined, undefined, label], ["backup", "bad_input", "out_of_range", "limit", "filters=agency"], ["backup", "ok", undefined, undefined, undefined]]);
  const own2 = await logged([call], {headers: {"X-1102tools-Own": "mine"}});
  assert.deepEqual([own2.lines[0].client, own2.lines[0].scope], ["1102tools", label], "the owner's own calls stay marked as such");
});

test("nothing typed and nothing from an answer is ever logged: every word of the label is from a fixed list", async () => {
  const typed = ["Zyxwort", "8675309", "2027-03-14", "19.471", "SF424B"];
  const calls: [string, unknown][] = [
    ...CALLS,
    ["search_grants", {keywords: 'Zyxwort -"Zyxwort" the Zyx*wort', agency: "Zyxwort", posted_from: "2027-03-14", closing_to: "2027-03-14", min_award_ceiling: 8675309, assistance_listing: "19.471"}],
    ["search_grants", {Zyxwort: "Zyxwort", "keywords=Zyxwort;notes": 1, eligibility: ["Zyxwort"], sort: "Zyxwort"}],
    ["search_grants", {keywords: ["Zyxwort"], agency: {Zyxwort: 1}, categories: "Zyxwort", statuses: [8675309], cost_sharing: "Zyxwort"}],
    ["summarize_grants", {group_by: "Zyxwort", keywords: "Zyxwort"}], ["summarize_grants", {group_by: "agency", agency: "Zyxwort"}],
    ["search_attachments", {keywords: 'Zyxwort -"Zyxwort"', agency: "Zyxwort"}], ["search_attachments", {keywords: "telehealth", Zyxwort: "Zyxwort"}], ["search_attachments", {keywords: "Zyxwort 8675309", opportunity_id: 102}], ["search_attachments", {keywords: "Zyxwort", opportunity_number: "Zyxwort"}],
    ["get_grant", {opportunity_id: 101, attachment_filename: "Zyxwort"}], ["get_grant", {opportunity_id: 101, attachment_index: 8675309}],
    ["get_grant", {opportunity_id: 101, attachment_index: 0, attachment_max_chars: 1234}], ["get_grant", {opportunity_id: 101, attachment_filename: "SF424B.pdf", attachment_offset: 7}],
    ["get_grant", {opportunity_number: "Zyxwort"}], ["get_grant", {opportunity_id: 8675309}], ["get_data_status", {Zyxwort: 1}], ["Zyxwort", {keywords: "Zyxwort"}],
  ];
  const {lines, all} = await logged(calls);
  assert.equal(lines.length, calls.length);
  const words = {size: SIZES as readonly string[], filters: [...FILTERS.search_grants, ...FILTERS.search_attachments, "none"], notes: [...Object.keys(NOTES), UNLABELED], attachment: ATTACHMENT_READS as readonly string[]};
  for (const {scope} of lines) {
    for (const part of scope?.split(";") ?? []) {
      const [kind, list] = part.split("=");
      for (const word of list.split(",")) assert.ok(words[kind as keyof typeof words].includes(word), `${kind}: ${word}`);
    }
  }
  assert.ok(lines.some(line => line.scope?.includes("agency_not_matched")));
  for (const read of ATTACHMENT_READS) assert.ok(lines.some(line => line.tool === "get_grant" && line.scope?.endsWith(`;attachment=${read}`)), read);
  // The rest of the record too, apart from the request's random ID and the times.
  const kept = JSON.stringify(all.map(({rid, ms, origin_ms, server_ms, ...line}) => line));
  for (const text of typed) assert.ok(!kept.includes(text), text);
  // Titles, agencies, numbers and links of the records.
  for (const text of ["Announcement.pdf", "elehealth", "Lobbying", "Cancer research", "National Institutes", "PAR-26", "grants.gov/", "example.gov"]) assert.ok(!kept.includes(text), text);
});

test("the privacy notice says these labels are kept, and never what was entered", () => {
  assert.ok(publicDocs["/privacy"].includes("roughly how many results it found, which filters were used (by name, such as agency, never what was entered), which standard notes the answer carried"));
  assert.ok(publicDocs["/privacy"].includes("whether it opened an attachment's text (from the start or further in, never which attachment)"));
});
