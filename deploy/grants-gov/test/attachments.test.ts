// The text of attachments: get_grant's list and paging, search_attachments, and
// what each says when the attachments file is missing or R2 is read instead.
import assert from "node:assert/strict";
import {mkdtempSync, renameSync, rmSync, writeFileSync} from "node:fs";
import {tmpdir} from "node:os";
import {join} from "node:path";
import {after, before, beforeEach, mock, test} from "node:test";
import {callResult, resetDataVersions, resetOriginProbes} from "../../shared/edge.ts";
import {SqliteCopy, sqliteD1} from "../../shared/origin-node.ts";
import index from "../src/index.ts";
import {bothVersions, loadVersion} from "../src/origin.ts";
import worker, {callTool} from "../src/worker.ts";
import {ATTACHMENTS, LONG, READ_AT, attachmentsD1, buildAttachments, buildBucket} from "./attachments-fixture.ts";
import {d1} from "./d1.ts";
import {NOON, addGrant, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());
beforeEach(() => { resetOriginProbes(); resetDataVersions(); });

const main = d1(buildDatabase());
const origin = {DB: main, ATTACHMENTS_DB: attachmentsD1()};
const call = async (name: string, args: Record<string, unknown>, env: object = origin) => await callTool(name, args, env as any) as any;
const data = async (name: string, args: Record<string, unknown>, env: object = origin) => {
  const result = await call(name, args, env);
  assert.equal(result.isError, false, result.content[0].text);
  return result.structuredContent;
};
const refused = async (args: Record<string, unknown>, name = "get_grant") => {
  const result = await call(name, args);
  assert.equal(result.isError, true);
  assert.equal(callResult(JSON.stringify({jsonrpc: "2.0", id: 1, result})).result, "bad_input", "the log counts it as the caller's mistake");
  return result.content[0].text.replace(`Error executing tool ${name}: `, "");
};
const search = async (args: Record<string, unknown>, env: object = origin) => data("search_attachments", args, env);
const says = (answer: any, pattern: RegExp) => answer.notes.some((note: string) => pattern.test(note));
/** Holds console.log; returns its lines. */
async function quiet<T>(run: (lines: string[]) => Promise<T>): Promise<T> {
  const lines: string[] = [];
  const log = mock.method(console, "log", (line: string) => { lines.push(line); });
  try { return await run(lines); } finally { log.mock.restore(); }
}

// ---------- get_grant ----------

test("get_grant lists the attachments in order, with no text", async () => {
  const {attachments, ...grant} = await data("get_grant", {opportunity_id: 101});
  assert.ok(!("attachment_text" in grant));
  assert.deepEqual([attachments.total, attachments.read_at, attachments.files.map((f: any) => f.position)], [5, READ_AT, [0, 1, 2, 3, 4]]);
  assert.deepEqual(attachments.files[0], {position: 0, source: "grants_gov", folder: "Full Announcement", name: "Announcement.pdf", description: "The whole announcement",
    mime: "application/pdf", size_bytes: 1000, created: "2026-11-01", chars: 30_000, status: "text", reason: null, url: "https://example.gov/101/0"});
  assert.deepEqual([attachments.files[2].status, attachments.files[2].reason, attachments.files[2].chars], ["skipped", "image", null]);
  assert.ok(!JSON.stringify(attachments).includes("letter of intent"));
});

test("an attachment's text comes in parts that join up to the whole, whatever the size, with no character split", async () => {
  for (const attachment_max_chars of [100, 9999, 12_000, 50_000]) {
    let whole = "", offset: number | null = 0, left = Infinity;
    for (let i = 0; offset !== null && i < 400; i++) {
      const {attachment_text: part, notes} = await data("get_grant", {opportunity_id: 101, attachment_index: 0, attachment_offset: offset, attachment_max_chars});
      assert.deepEqual([part.offset, part.total_chars, part.returned_chars, part.remaining_chars], [offset, 30_000, [...part.text].length, 30_000 - offset! - part.returned_chars]);
      assert.ok(part.returned_chars <= attachment_max_chars && part.remaining_chars < left);
      assert.equal(notes.some((n: string) => n.endsWith(`call again with attachment_offset=${part.next_offset}.`)), part.next_offset !== null);
      [whole, offset, left] = [whole + part.text, part.next_offset, part.remaining_chars];
    }
    assert.equal(whole, LONG);
  }
  const first = await data("get_grant", {opportunity_id: 101, attachment_index: 0});
  assert.deepEqual([first.attachment_text.returned_chars, first.attachment_text.next_offset], [12_000, 12_000]);
  assert.ok(first.notes.includes("Characters 1 through 12000 of 30000; 18000 remain. For the next part, call again with attachment_offset=12000."));
});

test("paging edges: the last character, the end, past the end, and sizes out of range", async () => {
  const at = async (attachment_offset: number) => data("get_grant", {opportunity_id: 101, attachment_index: 0, attachment_offset});
  assert.deepEqual([(await at(29_999)).attachment_text.text, (await at(29_999)).attachment_text.next_offset], ["\u{1F600}", null]);
  for (const offset of [30_000, 999_999]) {
    const past = await at(offset);
    assert.deepEqual([past.attachment_text.text, past.attachment_text.returned_chars, past.attachment_text.remaining_chars, past.attachment_text.next_offset], ["", 0, 0, null]);
    assert.ok(past.notes.includes(`attachment_offset ${offset} is past the end of this attachment, which has 30000 characters.`));
  }
  assert.equal(await refused({opportunity_id: 101, attachment_index: 0, attachment_max_chars: 50_001}), "'attachment_max_chars' must be between 100 and 50000 (got 50001).");
  assert.equal(await refused({opportunity_id: 101, attachment_index: 0, attachment_max_chars: 99}), "'attachment_max_chars' must be between 100 and 50000 (got 99).");
  assert.equal(await refused({opportunity_id: 101, attachment_index: 0, attachment_offset: -1}), "'attachment_offset' must be at least 0 (got -1).");
});

test("by name: exact first, then any case, and a name two attachments share says so", async () => {
  const named = async (attachment_filename: string) => data("get_grant", {opportunity_id: 101, attachment_filename});
  assert.equal((await named("Announcement.pdf")).attachment_text.position, 0);
  assert.equal((await named("announcement.PDF")).attachment_text.position, 3, "exact");
  const either = await named(" ANNOUNCEMENT.pdf ");
  assert.equal(either.attachment_text.position, 0);
  assert.ok(either.notes.includes("2 attachments of this opportunity have this name, at positions 0, 3; this is the one at 0. Use attachment_index for another."));
  assert.deepEqual((await named("sf424b.pdf")).attachment_text, (await data("get_grant", {opportunity_id: 101, attachment_index: 1})).attachment_text);
});

test("an unknown attachment, both ways of naming one, and settings that need one are refused, saying what to send", async () => {
  assert.equal(await refused({opportunity_id: 101, attachment_index: 5}), "attachment_index 5 is out of range: this opportunity has 5 attachments, at positions 0 to 4.");
  assert.equal(await refused({opportunity_id: 103, attachment_index: 1}), "attachment_index 1 is out of range: this opportunity has one attachment, at position 0.");
  assert.equal(await refused({opportunity_id: 103, attachment_filename: "nope.pdf"}),
    "attachment_filename 'nope.pdf' is not a valid name for this opportunity's attachments. Use one of these names, or its number as attachment_index: 0: Form.pdf.");
  assert.equal(await refused({opportunity_id: 101, attachment_index: 0, attachment_filename: "Map.png"}), "Pass attachment_index or attachment_filename, not both.");
  assert.match(await refused({opportunity_id: 101, attachment_filename: " "}), /^attachment_filename cannot be empty\./);
  for (const extra of [{attachment_offset: 5}, {attachment_max_chars: 500}]) {
    assert.equal(await refused({opportunity_id: 101, ...extra}), "attachment_offset and attachment_max_chars require attachment_index or attachment_filename.");
  }
  // A client that sends every setting with its default asks for no text.
  assert.ok(!("attachment_text" in await data("get_grant", {opportunity_id: 101, attachment_index: null, attachment_filename: null, attachment_offset: 0, attachment_max_chars: 12_000})));
});

test("an attachment without text says why, from a fixed list, and where the original or the page it points to is", async () => {
  const read = async (opportunity_id: number, attachment_index: number) => {
    const {attachment_text, notes} = await data("get_grant", {opportunity_id, attachment_index});
    assert.equal(attachment_text.text, null);
    return notes.find((n: string) => n.startsWith("This attachment has no text here"));
  };
  assert.equal(await read(101, 2), "This attachment has no text here: it is an image. Open the original: https://example.gov/101/2");
  assert.equal(await read(102, 0), "This attachment has no text here: it only points to a page on another site. The text of that page is the attachment at position 1.");
  assert.equal(await read(104, 1), "This attachment has no text here: it could not be downloaded or read. Open the original: https://example.gov/104/1", "a reason not on the list");
  assert.equal(await read(104, 2), "This attachment has no text here: it is a fillable form that opens only in Adobe Reader. Open the original: https://example.gov/104/2");
});

test("an opportunity with no attachments says which it is: none found, not covered, or changed since", async () => {
  const none = await data("get_grant", {opportunity_id: 106, attachment_index: 0});
  assert.deepEqual([none.attachments.total, none.attachments.files, none.attachment_text], [0, [], null]);
  assert.ok(says(none, /^No attachments were found for this opportunity when they were last checked\./));
  const archived = buildDatabase();
  addGrant(archived, {id: 900, number: "OLD", title: "Old", post_date: "2010-01-01", close_date: "2010-02-01", archive_date: "2010-03-01"});
  assert.ok(says(await data("get_grant", {opportunity_id: 900}, {...origin, DB: d1(archived)}), /^Attachments are read for open and forecasted opportunities only/));
  const behind = {DB: main, ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", ATTACHMENTS, {daily_file_date: "2026-11-01"}))};
  assert.ok(says(await data("get_grant", {opportunity_id: 101}, behind), /^This opportunity was updated on 2026-11-02, after its attachments were last checked/));
  assert.ok(!says(await data("get_grant", {opportunity_id: 101}), /last checked/));
});

// ---------- search_attachments ----------

test("search_attachments finds the opportunities whose attachments have the words, with a snippet and where to read on", async () => {
  const answer = await search({keywords: '"letter of intent"'});
  assert.deepEqual([answer.total_matches, answer.returned, answer.next_offset, answer.attachments_read_at, answer.data_as_of], [1, 1, null, READ_AT, "2026-12-29"]);
  const [{attachments: [file], ...grant}] = answer.results;
  assert.deepEqual([grant.opportunity_id, grant.opportunity_number, grant.title, grant.status, grant.agency, grant.close_date, grant.matching_attachments],
    [101, "PAR-26-001", "Rural mental health research", "posted", "National Institutes of Health", "2026-12-29", 1]);
  assert.deepEqual([file.position, file.name, file.folder, file.chars], [0, "Announcement.pdf", "Full Announcement", 30_000]);
  assert.match(file.snippet, /^\.\.\..*A letter of intent is due first\..*\.\.\.$/);
  const {attachment_text} = await data("get_grant", {opportunity_id: 101, attachment_index: file.position, attachment_offset: file.match_offset, attachment_max_chars: 500});
  assert.equal(attachment_text.text.replace(/\s+/g, " ").indexOf(file.snippet.replaceAll("...", "").trim().slice(0, 60)), 0, "the text from match_offset starts with the snippet");
  assert.ok(says(answer, /^Only the text of attachments is searched here/));
});

test("keywords are read as search_grants reads them: every word, plurals, *, quotes, minus, filler words and OR, with notes that fit attachments", async () => {
  const ids = async (keywords: string) => (await search({keywords})).results.map((r: any) => r.opportunity_id).sort();
  assert.deepEqual(await ids("telehealth"), [101, 102, 105]);
  assert.deepEqual(await ids("telehealth clinic"), [101], "plural");
  assert.deepEqual(await ids("telehealth lobbying"), [102], "every word in one attachment, not spread over several");
  assert.deepEqual(await ids("teleh*"), [101, 102, 105]);
  assert.deepEqual(await ids('"planned telehealth"'), []);
  assert.deepEqual(await ids("telehealth -lung"), [101, 102]);
  assert.ok((await search({keywords: "telehealth -lung"})).notes.includes('Attachments that mention "lung" were left out. Another attachment of the same opportunity may still mention it.'));
  assert.ok(says(await search({keywords: "the telehealth"}), /^Not required in keywords: "the"/));
  assert.ok(says(await search({keywords: "telehealth OR lung"}), /^OR was ignored/));
  assert.ok(says(await search({keywords: "title:telehealth"}), /looked for in the text of attachments\.$/));
  for (const keywords of ["", "?!"]) assert.match(await refused({keywords}, "search_attachments"), /^keywords has no searchable words/);
  assert.equal(await refused({}, "search_attachments"), "'keywords' is required.");
});

test("ranking: the best match comes first, and a form attached to many opportunities counts for one of them, the rest last", async () => {
  assert.equal((await search({keywords: "telehealth"})).results[0].opportunity_id, 102, "said twice");
  const answer = await search({keywords: "lobbying certification"});
  // The form is the better match by itself, but only one of 101, 103 and 104 is ranked by it; 102 has its own text.
  assert.deepEqual(answer.results.map((r: any) => r.opportunity_id), [104, 102, 103, 101]);
  assert.ok(answer.notes.includes("2 opportunities match only through files that are also attached to ones ranked higher, such as a standard form; they come last."));
  assert.equal(answer.results[0].attachments[0].also_attached_to, 2);
  assert.ok(!("also_attached_to" in answer.results[1].attachments[0]));
  assert.deepEqual(answer.results[3].attachments.map((f: any) => f.position), [1], "the same file twice under one opportunity is listed once");
  // With a filter, what is ranked is what is left.
  const one = await search({keywords: "lobbying certification", agency: "NIH"});
  assert.ok(one.results.every((r: any) => r.agency === "National Institutes of Health"));
  assert.equal(one.total_matches, one.results.length);
});

test("agency, statuses and paging", async () => {
  assert.deepEqual((await search({keywords: "telehealth", statuses: ["forecasted"]})).results.map((r: any) => [r.opportunity_id, r.status, r.close_date, r.estimated_close_date]), [[105, "forecasted", null, "2027-04-01"]]);
  assert.ok(!(await search({keywords: "telehealth", statuses: ["posted"]})).results.some((r: any) => r.opportunity_id === 105));
  assert.ok(says(await search({keywords: "telehealth", agency: "Atlantis"}), /^No agency name or code matched/));
  assert.match(await refused({keywords: "telehealth", statuses: ["closed"]}, "search_attachments"), /must be one of: posted, forecasted/);
  const all = (await search({keywords: "telehealth"})).results.map((r: any) => r.opportunity_id);
  const pages = [];
  for (let offset: number | null = 0; offset !== null;) {
    const page: any = await search({keywords: "telehealth", limit: 1, offset});
    pages.push(...page.results.map((r: any) => r.opportunity_id));
    offset = page.next_offset;
  }
  assert.deepEqual(pages, all);
  const past = await search({keywords: "telehealth", offset: 50});
  assert.deepEqual([past.total_matches, past.returned, past.notes[0]], [3, 0, "offset 50 is past the last of 3 matches."]);
  // One that closed since: its text is still there, but it is not open.
  mock.timers.setTime(NOON + 86_400_000);
  try { assert.ok(!(await search({keywords: "telehealth"})).results.some((r: any) => r.opportunity_id === 101)); } finally { mock.timers.setTime(NOON); }
});

// ---------- no attachments file yet ----------

test("a missing, empty or unfinished attachments file reads as not loaded yet, and appears once it is there; the grant is whole either way", async () => {
  const folder = mkdtempSync(join(tmpdir(), "grants-gov-attachments-"));
  const path = join(folder, "attachments.sqlite");
  const copy = new SqliteCopy(path);
  const env = {DB: main, ATTACHMENTS_DB: sqliteD1(() => copy.get())};
  const version = bothVersions({version: () => "2026-12-29T11:00:00Z"}, loadVersion(copy, "last_run_at"));
  const unloaded = async () => quiet(async lines => {
    const grant = await data("get_grant", {opportunity_id: 101, attachment_index: 0}, env);
    assert.deepEqual([grant.attachments, grant.attachment_text, grant.description], [null, null, "Studies of schools and clinics in rural counties."]);
    const answer = await search({keywords: "telehealth"}, env);
    assert.deepEqual([answer.total_matches, answer.results], [null, []]);
    const {attachments} = await data("get_data_status", {}, env);
    assert.equal(attachments.loaded, false);
    for (const note of [grant.notes.at(-1), answer.notes[0], attachments.note]) assert.match(note, /^Attachments are not loaded yet, /);
    assert.equal(version.version(), "2026-12-29T11:00:00Z");
    assert.deepEqual(lines, []);
  });
  try {
    await unloaded();
    writeFileSync(path, "");
    await unloaded();
    const unfinished = buildAttachments(join(folder, "unfinished"));
    unfinished.exec("DELETE FROM meta");
    unfinished.close();
    renameSync(join(folder, "unfinished"), path);
    mock.timers.tick(61_000);
    await unloaded();
    buildAttachments(join(folder, "next")).close();
    renameSync(join(folder, "next"), path);
    mock.timers.tick(61_000);
    assert.equal((await search({keywords: "telehealth"}, env)).total_matches, 3);
    assert.equal((await data("get_grant", {opportunity_id: 101}, env)).attachments.total, 5);
    assert.equal(version.version(), `2026-12-29T11:00:00Z/${READ_AT}`, "a new file retires the answers kept from before");
    assert.ok(version.version()! > "2026-12-29T11:00:00Z" && version.version()! < "2026-12-30T10:31:00Z");
  } finally {
    mock.timers.setTime(NOON);
    rmSync(folder, {recursive: true, force: true});
  }
});

test("an attachments file that cannot be read fails no call, and the log says where and nothing typed", async () => {
  const fail = () => { throw new Error("disk secretword"); };
  const env = {DB: main, ATTACHMENTS_DB: {prepare: () => ({bind: fail, all: fail}), batch: fail}};
  await quiet(async lines => {
    const grant = await data("get_grant", {opportunity_id: 101}, env);
    assert.deepEqual([grant.opportunity_id, grant.attachments], [101, null]);
    assert.ok(says(grant, /^Attachments could not be read just now\./));
    assert.ok(says(await search({keywords: "secretword"}, env), /^Attachment search is unavailable right now\./));
    assert.equal((await data("get_data_status", {}, env)).attachments.loaded, false);
    assert.deepEqual([...new Set(lines)].map(line => JSON.parse(line)), [{event: "attachments_failed", where: "database"}, {event: "attachments_failed", where: "search"}]);
  });
});

// ---------- the Worker, with the origin server not answering ----------

const backup = {DB: main, ATTACHMENTS: buildBucket()};

test("get_grant's attachments are the same read from R2 as from the attachments file", async () => {
  const calls: Record<string, unknown>[] = [
    ...[101, 102, 103, 104, 105, 106].map(opportunity_id => ({opportunity_id})),
    ...[0, 1, 2, 3, 4].map(attachment_index => ({opportunity_id: 101, attachment_index})), {opportunity_id: 102, attachment_index: 0}, {opportunity_id: 104, attachment_index: 1},
    {opportunity_id: 101, attachment_index: 0, attachment_offset: 19_990, attachment_max_chars: 100}, {opportunity_id: 101, attachment_index: 0, attachment_offset: 40_000},
    {opportunity_id: 101, attachment_filename: "ANNOUNCEMENT.pdf"}, {opportunity_id: 101, attachment_filename: "nope"}, {opportunity_id: 101, attachment_index: 9}, {opportunity_id: 106, attachment_index: 0},
  ];
  for (const args of calls) assert.deepEqual(await call("get_grant", args, backup), await call("get_grant", args), JSON.stringify(args));
});

test("search_attachments is unavailable there, says so, and reads nothing", async () => {
  const bucket = buildBucket();
  const answer = await search({keywords: "telehealth"}, {DB: main, ATTACHMENTS: bucket});
  assert.deepEqual([answer.total_matches, answer.results, answer.notes], [null, [],
    ["Attachment search is unavailable right now. Try again shortly. search_grants still works, and get_grant still opens an opportunity's attachments."]]);
  assert.deepEqual(bucket.log, []);
  assert.equal((await call("search_attachments", {keywords: "telehealth", limit: 0}, backup)).isError, true, "a mistake is still named");
});

test("get_data_status reports the last read, from either side", async () => {
  const same = {loaded: true, last_read_at: READ_AT, last_read_complete: true, based_on_file_date: "2026-12-29", files_with_text: 8, covers: "Open and forecasted opportunities"};
  assert.deepEqual((await data("get_data_status", {})).attachments, {...same, all_rechecked_at: "2026-12-27T11:40:00Z", opportunities_with_text: 5});
  assert.deepEqual((await data("get_data_status", {}, backup)).attachments, same);
});

test("an empty bucket reads as not loaded; one that fails is asked once more, and then the answer says so", async () => {
  const empty = {DB: main, ATTACHMENTS: {get: async () => null}};
  assert.ok(says(await data("get_grant", {opportunity_id: 101}, empty), /^Attachments are not loaded yet/));
  assert.equal((await data("get_data_status", {}, empty)).attachments.loaded, false);
  const real = buildBucket();
  let failures = 2;
  const flaky = {get: async (key: string) => { if (failures-- > 0) throw new Error("R2 secretword"); return real.get(key); }};
  assert.equal((await data("get_grant", {opportunity_id: 101}, {DB: main, ATTACHMENTS: flaky})).attachments.total, 5);
  await quiet(async lines => {
    const broken = await data("get_grant", {opportunity_id: 101}, {DB: main, ATTACHMENTS: {get: async () => { throw new Error("R2 secretword"); }}});
    assert.equal(broken.attachments, null);
    assert.ok(says(broken, /^Attachments could not be read just now/));
    assert.deepEqual(lines, ['{"event":"attachments_failed","where":"bucket"}']);
  });
});

test("through the production Worker with the origin server down: R2 answers get_grant, and an answer without attachments because R2 failed is not kept", async () => {
  const store = new Map<string, Response>();
  (globalThis as any).caches = {default: {match: async (key: Request) => store.get(key.url)?.clone(), put: async (key: Request, value: Response) => { store.set(key.url, value.clone()); }}};
  const down = mock.method(globalThis, "fetch", (async () => { throw new TypeError("fetch failed"); }) as any);
  let broken = true;
  const real = buildBucket();
  const env = {DB: main, ATTACHMENTS: {get: async (key: string) => { if (broken) throw new Error("R2"); return real.get(key); }}, REQUEST_LIMITER: {limit: async () => ({success: true})},
    RELEASE_SHA: "abc123", ORIGIN_URL: "https://attachments-origin.test", ORIGIN_SECRET: "s3cret"} as any;
  const ask = async (name: string, args: object) => {
    const response = await index.fetch(new Request("https://grants-gov.1102tools.com/mcp", {method: "POST", headers: {"Content-Type": "application/json", Accept: "application/json"},
      body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: args}})}), env, {waitUntil() {}, passThroughOnException() {}} as any);
    return {backend: response.headers.get("X-1102tools-Backend"), answer: (await response.json() as any).result.structuredContent};
  };
  try {
    await quiet(async () => {
      assert.equal((await ask("get_grant", {opportunity_id: 101})).answer.attachments, null);
      broken = false;
      const again = await ask("get_grant", {opportunity_id: 101});
      assert.deepEqual([again.backend, again.answer.attachments.total], ["backup", 5]);
      assert.ok(says((await ask("search_attachments", {keywords: "telehealth"})).answer, /^Attachment search is unavailable/));
      assert.equal((await ask("search_grants", {keywords: "cancer"})).answer.total_matches > 0, true);
    });
  } finally {
    down.mock.restore();
    delete (globalThis as any).caches;
  }
});

test("the origin server's Worker code answers attachment search over HTTP", async () => {
  const env = {...origin, REQUEST_LIMITER: {limit: async () => ({success: true})}, RELEASE_SHA: "abc123"} as any;
  const response = await worker.fetch(new Request("https://grants-gov.1102tools.com/mcp", {method: "POST", headers: {"Content-Type": "application/json", Accept: "application/json"},
    body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_attachments", arguments: {keywords: "telehealth"}}})}), env);
  assert.equal((await response.json() as any).result.structuredContent.total_matches, 3);
  assert.equal(response.headers.get("X-1102tools-No-Edge-Cache"), null);
});
