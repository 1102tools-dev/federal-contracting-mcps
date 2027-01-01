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
/** The text of a call that is an error because attachments cannot be read, which is nobody's mistake. */
const failed = async (name: string, args: Record<string, unknown>, env: object) => {
  const result = await call(name, args, env);
  assert.deepEqual([result.isError, result.structuredContent], [true, undefined], JSON.stringify(result));
  assert.equal(callResult(JSON.stringify({jsonrpc: "2.0", id: 1, result})).result, "tool_error");
  return result.content[0].text as string;
};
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
  assert.ok(says(await data("get_grant", {opportunity_id: 101}, behind), /^This opportunity was updated on 2026-11-02, and its attachments may not have been read since\. Newer ones may be missing here; see its Grants\.gov page: /));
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
  for (const statuses of [["closed"], ["Archived"], "closed", '["posted", "closed"]', ["posted", "forecasted", "closed", "archived"]]) {
    assert.equal(await refused({keywords: "telehealth", statuses}, "search_attachments"), "'statuses' must be one of: posted, forecasted. The text of attachments covers open and forecasted opportunities only. "
      + "For a closed or archived one, find it with search_grants and open its attachments on its Grants.gov page (link).", JSON.stringify(statuses));
  }
  assert.match(await refused({keywords: "telehealth", statuses: ["soon"]}, "search_attachments"), /must be one of: posted, forecasted \(got 'soon'\)/);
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

// ---------- what the snippet shows ----------

const one = (text: string, more: object = {}) => ({opportunity_id: 101, name: "Announcement.pdf", folder: "Full Announcement", text, ...more});
const over = (rows: any[], meta: Record<string, string> = {}) => ({DB: main, ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", rows, meta))});

test("with a word and a phrase in quotes, the snippet and match_offset are at the phrase, not at the first of the common word", async () => {
  const phrase = "Applicants may count in-kind support.";
  const text = `Tribal lands and tribal governments. ${"Filler words. ".repeat(300)}${phrase} ${"More words. ".repeat(300)}`;
  const env = over([one(text)]);
  for (const keywords of ['tribal "in-kind"', '"in-kind" tribal lands governments', 'tribal \u201cin kind\u201d', 'tribal "in-kind" -"zebra stripes"']) {
    const [{attachments: [file]}] = (await search({keywords}, env)).results;
    assert.ok(file.snippet.includes(phrase), `${keywords}: ${file.snippet}`);
    const {attachment_text} = await data("get_grant", {opportunity_id: 101, attachment_index: file.position, attachment_offset: file.match_offset, attachment_max_chars: 300}, env);
    assert.ok(attachment_text.text.includes(phrase), keywords);
  }
  // A phrase only to leave out, or none, changes nothing.
  for (const keywords of ["tribal", 'tribal -"zebra stripes"', 'tribal NOT "zebra stripes"']) assert.equal((await search({keywords}, env)).results[0].attachments[0].match_offset, 0, keywords);
});

test("a quoted phrase found by its plural or another spelling: the snippet and match_offset are at the wording the text has", async () => {
  for (const [keywords, wording] of [['tribal "letter of intent"', "Letters of intent are due"], ['tribal "letters of intent"', "A letter of intent is due"], ['tribal "institution of higher education"', "Institutions of higher education may apply"],
    ['tribal "SF-424"', "Send the SF424 form"], ['tribal "SF424 form"', "Send the SF-424 form"], ['tribal "nonprofit organization"', "Non-profit organizations may apply"], ['tribal "cost share"', "Cost sharing is required"],
    ['tribal "cost sharing requirement"', "The cost-share requirements apply"], ['tribal "25,000"', "Up to 25000 each"], ['tribal "10% de minimis"', "The 10 percent de minimis rate"], ['tribal "letter* of intent"', "Letters of intent are due"],
    ['tribal "health care" "letter of intent"', "Healthcare letters of intent are due"]] as const) {
    const env = over([one(`Tribal lands, tribal governments and tribes. ${"Filler words. ".repeat(300)}\u{1F600} ${wording}. ${"More words. ".repeat(300)}`)]);
    const {results: [result]} = await search({keywords}, env);
    const [file] = result.attachments;
    assert.ok(file.snippet.includes(wording), `${keywords}: ${file.snippet}`);
    assert.ok(file.match_offset > 3000, keywords);
    const {attachment_text} = await data("get_grant", {opportunity_id: 101, attachment_index: file.position, attachment_offset: file.match_offset, attachment_max_chars: 400}, env);
    assert.equal(attachment_text.text.replace(/\s+/g, " ").indexOf(file.snippet.replaceAll("...", "").trim()), 0, `${keywords}: the text from match_offset starts with the snippet`);
  }
});

test("the longest quoted keywords still get their snippets", async () => {
  const env = over([one(`Tribal lands. ${"Filler words. ".repeat(100)}Letters of intent for non-profit K-12 health care, SF-424. Cost sharing.`)]);
  for (const keywords of [`"letter of intent" ${'"cost share" "SF-424" "K-12" "nonprofit" '.repeat(6)}`.slice(0, 298), '"letter of intent for nonprofit K12 healthcare"']) {
    const [{attachments: [file]}] = (await search({keywords}, env)).results;
    assert.match(file.snippet, /Letters of intent for non-profit K-12/, keywords);
  }
});

test("match_offset is right in a text with control characters, which the snippet leaves out", async () => {
  const before = `${"Filler\u0003 words\u0001 here\u0002. ".repeat(200)}`;
  const env = over([one(`${before}The point\u0003scale at the end of the school year. ${"More words. ".repeat(200)}`)]);
  const [{attachments: [file]}] = (await search({keywords: '"point scale at the end"'}, env)).results;
  assert.ok(file.match_offset > 3000 && file.match_offset <= before.length, String(file.match_offset));
  assert.match(file.snippet, /The point scale at the end of the school year\./);
  assert.doesNotMatch(file.snippet, /[\u0000-\u001f]/);
});

// ---------- versions of an announcement ----------

const FULL = "Full Announcement";
const REVISED = "Revised Full Announcement";
/** As Grants.gov has them, oldest first; the newest amendment is not in the "Revised" folder. */
const VERSIONS = [
  {opportunity_id: 101, name: "NOFO.pdf", folder: FULL, created: "2026-11-17", text: "Deadline: December 17. Deadline, deadline, deadline."},
  {opportunity_id: 101, name: "NOFO_Budget_Template.xlsx", folder: FULL, created: "2026-11-17", text: "Deadline sheet."},
  {opportunity_id: 101, name: "NOFO Amendment 2 Redline.pdf", folder: FULL, created: "2026-12-11", text: "Deadline: December 17 January 19."},
  {opportunity_id: 101, name: "NOFO Amendment 2.pdf", folder: FULL, created: "2026-12-11", text: "Deadline: January 19, with many more words around it than the first one had in all of its text."},
  {opportunity_id: 101, name: "NOFO FAQ.pdf", folder: FULL, created: "2026-12-29", text: "Questions about lobbying."},
  {opportunity_id: 101, name: "NOFO Amended.pdf", folder: REVISED, created: "2026-12-09", text: "Deadline: January 5. Deadline."},
  {opportunity_id: 101, name: "Map notes.pdf", folder: "Other Supporting Documents", created: "2026-12-20", text: "Rivers."},
  {opportunity_id: 102, name: "Only.pdf", folder: FULL, created: "2026-12-01", text: "Deadline: March 1."},
];
const NEWEST_FIRST = ["NOFO Amendment 2.pdf", "NOFO Amendment 2 Redline.pdf", "NOFO Amended.pdf", "NOFO.pdf", "NOFO FAQ.pdf", "NOFO_Budget_Template.xlsx", "Map notes.pdf"];
/** The same rows with what the second layout says of them. */
const RANKED = VERSIONS.map(row => ({...row, folder_name: row.name.startsWith("NOFO Amendment 2") ? "AMENDMENT 2" : row.folder, created_at: `${row.created}T12:00:00Z`, marked_up: /Redline/.test(row.name) ? 1 : 0,
  amendment: /Amendment 2/.test(row.name) ? 2 : null, announcement_rank: ({"NOFO.pdf": 3, "NOFO Amended.pdf": 2, "NOFO Amendment 2.pdf": 1, "NOFO Amendment 2 Redline.pdf": 1, "Only.pdf": 1} as Record<string, number>)[row.name] ?? null}));

test("the newest announcement comes first and is number 0, older ones are marked, and a note says so, whichever layout the file has and wherever it is read", async () => {
  for (const [rows, schema_version] of [[VERSIONS, "1"], [RANKED, "2"]] as const) {
    const env = over(rows as any, {schema_version});
    const grant = await data("get_grant", {opportunity_id: 101}, env);
    const {files} = grant.attachments;
    assert.deepEqual(files.map((f: any) => f.name), NEWEST_FIRST);
    assert.deepEqual(files.map((f: any) => f.position), [0, 1, 2, 3, 4, 5, 6]);
    assert.deepEqual(files.filter((f: any) => f.older_version).map((f: any) => f.position), [2, 3]);
    assert.ok(grant.notes.includes("This opportunity has more than one version of its announcement. The newest is the attachment at position 0: NOFO Amendment 2.pdf, added 2026-12-11. "
      + "Those marked older_version came before it: dates, amounts and rules in them may have changed since, so check the newest first. Some amendments only add to an older version."));
    assert.ok(!says(await data("get_grant", {opportunity_id: 102}, env), /more than one version/));
    assert.match((await data("get_grant", {opportunity_id: 101, attachment_index: 0}, env)).attachment_text.text, /January 19, with/);
    assert.match((await data("get_grant", {opportunity_id: 101, attachment_index: 3}, env)).attachment_text.text, /December 17\. /);
    const second = {DB: main, ATTACHMENTS: buildBucket(buildAttachments(":memory:", rows as any, {schema_version}))};
    for (const args of [{}, {attachment_index: 0}, {attachment_index: 3}, {attachment_filename: "NOFO.pdf"}]) {
      assert.deepEqual(await call("get_grant", {opportunity_id: 101, ...args}, second), await call("get_grant", {opportunity_id: 101, ...args}, env), JSON.stringify(args));
    }
  }
  const [first, second] = (await data("get_grant", {opportunity_id: 101}, over(RANKED, {schema_version: "2"}))).attachments.files;
  assert.deepEqual([first.folder_name, first.amendment, first.marked_up, second.marked_up], ["AMENDMENT 2", 2, undefined, true]);
});

test("search shows each file's date, older versions after the current one however well they match, and names the newest", async () => {
  for (const [rows, schema_version] of [[VERSIONS, "1"], [RANKED, "2"]] as const) {
    const env = over(rows as any, {schema_version});
    const answer = await search({keywords: "deadline"}, env);
    const result = answer.results.find((r: any) => r.opportunity_id === 101);
    assert.equal(result.matching_attachments, 5);
    assert.deepEqual(result.newest_announcement, {position: 0, name: "NOFO Amendment 2.pdf", created: "2026-12-11"});
    assert.deepEqual(result.attachments.map((f: any) => [f.position, f.created, f.older_version]), [[5, "2026-11-17", undefined], [0, "2026-12-11", undefined], [1, "2026-12-11", undefined]]);
    assert.ok(!("newest_announcement" in answer.results.find((r: any) => r.opportunity_id === 102)));
    assert.ok(says(answer, /^1 of the opportunities listed here has more than one version of its announcement\. newest_announcement names the newest/));
    // The newest does not have the words: the older ones that do come newest first, and it is still named.
    const old = (await search({keywords: '"January 5" -lobbying'}, env)).results[0];
    assert.deepEqual([old.attachments.map((f: any) => [f.position, f.older_version]), old.newest_announcement.position], [[[2, true]], 0]);
    // The number leads get_grant to the same file.
    for (const {position, name} of result.attachments) assert.equal((await data("get_grant", {opportunity_id: 101, attachment_index: position}, env)).attachment_text.name, name);
  }
});

test("forms, templates and the like posted with an announcement are not versions of it, and a followed page stays with its pointer", async () => {
  const {attachments, notes} = await data("get_grant", {opportunity_id: 101}, over(["SF424_2_1.pdf", "ED_900B.pdf", "Attachment01.docx", "Q&A.pdf", "Special Notice.pdf", "NOFO.pdf"]
    .map((name, i) => ({opportunity_id: 101, name, folder: FULL, created: `2026-12-0${i === 5 ? 1 : i + 2}`, text: name}))));
  assert.equal(attachments.files[0].name, "NOFO.pdf");
  assert.ok(!notes.some((n: string) => /version/.test(n)) && !attachments.files.some((f: any) => f.older_version));
  const pointer = {opportunity_id: 102, folder: FULL, status: "pointer", reason: "points_to_other_site"};
  const page = {opportunity_id: 102, source: "nih_guide"};
  const pages = await data("get_grant", {opportunity_id: 102}, over([{...pointer, name: "PAR.html", created: "2025-12-11"}, {...page, name: "Guide: old", text: "Old."},
    {...pointer, name: "PAR-Revised.html", folder: REVISED, created: "2025-12-18"}, {...page, name: "Guide: new", text: "New."}]));
  assert.deepEqual(pages.attachments.files.map((f: any) => [f.name, f.older_version]), [["PAR-Revised.html", undefined], ["Guide: new", undefined], ["PAR.html", true], ["Guide: old", true]]);
  assert.ok(says(pages, /The newest is the attachment at position 1: Guide: new\./), "the page, not the file that points to it");
});

test("what a page says of itself is shown", async () => {
  const row = {opportunity_id: 102, name: "Expired PAR", source: "nih_guide", text: "Text.", page_state: "expired", page_state_note: "This notice has expired.", replaced_by: "PAR-25-148", replaced_by_url: null};
  const env = over([row], {schema_version: "2"});
  const [file] = (await data("get_grant", {opportunity_id: 102}, env)).attachments.files;
  assert.deepEqual([file.page_state, file.page_state_note, file.replaced_by, "replaced_by_url" in file], ["expired", "This notice has expired.", "PAR-25-148", false]);
  assert.equal((await search({keywords: "text"}, env)).results[0].attachments[0].page_state, "expired");
});

const PAGE = {source: "nih_guide", text: "Text."};
test("an open opportunity whose own page says it is out of date says so first in get_grant, and on its row in every search", async () => {
  const rows = [
    {...PAGE, opportunity_id: 101, name: "Old", url: "https://grants.nih.gov/a", page_state: "expired", replaced_by: "PAR-25-148", replaced_by_url: "https://grants.nih.gov/b"},
    {...PAGE, opportunity_id: 102, name: "Older", url: "https://nsf.gov/c", source: "nsf", page_state: "replaced", replaced_by: "NSF 26-525", replaced_by_url: null},
    {...PAGE, opportunity_id: 103, name: "Oldest", url: "https://nsf.gov/d", source: "nsf", page_state: "archived"},
    {...PAGE, opportunity_id: 104, name: "Current", url: "https://grants.nih.gov/e", page_state: null},
    {...PAGE, opportunity_id: 105, name: "Expired", url: "https://grants.nih.gov/f", page_state: "expired"}, {...PAGE, opportunity_id: 105, name: "Its successor", url: "https://grants.nih.gov/g", page_state: null},
  ];
  const still = (id: string) => `Grants.gov still lists this opportunity as open, so check the agency's page${id} before applying.`;
  const expected: Record<number, string> = {
    101: `The agency's own page for this announcement (https://grants.nih.gov/a) says it has expired and gives PAR-25-148 (https://grants.nih.gov/b) as its replacement. ${still(" and the replacement")}`,
    102: `The agency's own page for this announcement (https://nsf.gov/c) says it has been replaced by NSF 26-525. ${still(" and the replacement")}`,
    103: `The agency's own page for this announcement (https://nsf.gov/d) says it is archived. ${still("")}`,
  };
  const env = over(rows, {schema_version: "2"});
  const read = buildBucket(buildAttachments(":memory:", rows as any, {schema_version: "2"}));
  const pageNotes = (notes: string[] = []) => notes.filter(text => /own page/.test(text));
  for (const id of [101, 102, 103, 104, 105]) {
    const wanted = expected[id] ? [expected[id]] : [];
    for (const from of [env, {DB: main, ATTACHMENTS: read}]) {
      const {notes} = await data("get_grant", {opportunity_id: id}, from);
      assert.deepEqual(pageNotes(notes), wanted);
      if (wanted.length) assert.equal(notes[0], wanted[0]);
    }
    for (const [name, args] of [["search_grants", {}], ["search_attachments", {keywords: "text"}]] as const) {
      const row = (await data(name, args, env)).results.find((result: any) => result.opportunity_id === id);
      assert.deepEqual(pageNotes(row.notes), wanted, `${name} ${id}`);
    }
  }
  // A forecast is called one, and a search is whole when attachments are not there or cannot be read.
  assert.match((await data("get_grant", {opportunity_id: 105}, over([rows[4]], {schema_version: "2"}))).notes[0], /still lists this opportunity as a forecast,/);
  const plain = await data("search_grants", {}, {DB: main});
  assert.deepEqual(await data("search_grants", {}, over([{...PAGE, opportunity_id: 101, name: "First layout"}])), plain);
  await quiet(async () => {
    let failed = 0;
    const broken = {DB: main, ATTACHMENTS_DB: {batch: () => { throw new Error("unreadable"); }}, ATTACHMENTS_FAILED: () => { failed++; }};
    assert.deepEqual(await data("search_grants", {}, broken), plain);
    assert.equal(failed, 1, "that answer is not kept");
  });
});

test("the third layout is read, with the day a file was changed shown when it is not the day it was added", async () => {
  const row = {opportunity_id: 102, name: "Edited.pdf", text: "Deadline.", created: "2026-11-01"};
  const env = over([{...row, updated: "2026-12-05"}, {...row, name: "Same.pdf", text: "Deadline too.", updated: "2026-11-01"}, {...row, name: "Never.pdf", text: "Deadline three.", updated: null}], {schema_version: "3"});
  const byName = (files: any[]) => Object.fromEntries(files.map(({name, updated}) => [name, updated]));
  const wanted = {"Edited.pdf": "2026-12-05", "Same.pdf": undefined, "Never.pdf": undefined};
  assert.deepEqual(byName((await data("get_grant", {opportunity_id: 102}, env)).attachments.files), wanted);
  assert.deepEqual(byName((await search({keywords: "deadline"}, env)).results[0].attachments), wanted);
});

test("files added on one day keep Grants.gov's order, newest day first", async () => {
  const names = ["Appendix A.pdf", "Appendix B.pdf", "Appendix C.pdf"];
  const rows = [...names.map((name, i) => ({opportunity_id: 101, name, folder: "Other Supporting Documents", created: "2026-12-01", created_at: `2026-12-01T12:00:0${i}Z`, text: name})),
    {opportunity_id: 101, name: "Later.pdf", folder: "Other Supporting Documents", created: "2026-12-02", created_at: "2026-12-02T09:00:00Z", text: "Later"}];
  assert.deepEqual((await data("get_grant", {opportunity_id: 101}, over(rows, {schema_version: "2"}))).attachments.files.map((f: any) => f.name), ["Later.pdf", ...names]);
});

test("matching files past those shown are named by position, and each result says who can apply and whether cost sharing is required", async () => {
  const rows = [1, 2, 3, 4, 5].map(i => ({opportunity_id: 101, name: `${i}.pdf`, text: `Deadline ${"word ".repeat(i)}`}));
  const [result] = (await search({keywords: "deadline"}, over(rows))).results;
  assert.deepEqual([result.matching_attachments, result.attachments.length, result.other_matching_positions], [5, 3, [3, 4]]);
  assert.deepEqual([result.eligibility.length, result.eligibility[0], result.cost_sharing], [3, "Public and State controlled institutions of higher education", false]);
  assert.ok(!("other_matching_positions" in (await search({keywords: "deadline"}, over(rows.slice(0, 3)))).results[0]));
});

test("a blank attachment_filename counts as left out", async () => {
  assert.equal((await data("get_grant", {opportunity_id: 101, attachment_index: 0, attachment_filename: ""})).attachment_text.position, 0);
  assert.equal((await data("get_grant", {opportunity_id: 101, attachment_index: 0, attachment_filename: " "})).attachment_text.position, 0);
  assert.ok(!("attachment_text" in await data("get_grant", {opportunity_id: 101, attachment_filename: ""})));
});

test("more_information is pointed to only when it holds something", async () => {
  const db = buildDatabase();
  addGrant(db, {id: 903, number: "MORE", title: "More", post_date: "2026-12-01", more_info_url: "https://example.gov"});
  addGrant(db, {id: 904, number: "NONE", title: "None", post_date: "2026-12-01", more_info_url: " "});
  const none = async (opportunity_id: number) => (await data("get_grant", {opportunity_id}, {DB: d1(db), ATTACHMENTS_DB: attachmentsD1()})).notes.find((text: string) => /^No attachments/.test(text));
  assert.match(await none(903), /: see more_information and the Grants\.gov page: https/);
  assert.match(await none(904), /: see the Grants\.gov page: https/);
});

test("an attachment search for Education says which matches are filed under another department, as search_grants does", async () => {
  const db = buildDatabase();
  const add = (id: number, agency_code: string, agency_name: string, top_agency_code: string) => addGrant(db, {id, number: `E-${id}`, title: "School", agency_code, agency_name, top_agency_code, top_agency_name: agency_name, post_date: "2026-12-02"});
  add(905, "ED", "Department of Education", "ED");
  add(906, "DOL-OPE", "Office of Postsecondary Education", "DOL");
  add(907, "DOL-OPE", "Office of Postsecondary Education", "DOL");
  const env = {DB: d1(db), ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", [905, 906].map(opportunity_id => ({opportunity_id, name: "a.pdf", text: `School ${opportunity_id}`}))))};
  const answer = await search({keywords: "school", agency: "ED"}, env);
  assert.equal(answer.total_matches, 2);
  assert.ok(says(answer, /^1 of the matches is a Department of Education opportunity that Grants\.gov files under other departments' codes /));
});

// ---------- not read yet, not there, or laid out differently ----------

test("an opportunity new in today's file, which attachments were not read for yet, does not say it has none", async () => {
  const db = buildDatabase();
  // A daily file holds changes up to the day before; the last attachments run had yesterday's file.
  for (const [id, last_updated] of [[901, "2026-12-28"], [902, "2026-12-27"]] as const) addGrant(db, {id, number: `NEW-${id}`, title: "New", post_date: last_updated, last_updated});
  const read = buildAttachments(":memory:", ATTACHMENTS, {daily_file_date: "2026-12-28"});
  for (const env of [{DB: d1(db), ATTACHMENTS_DB: attachmentsD1(read)}, {DB: d1(db), ATTACHMENTS: buildBucket(read)}]) {
    const fresh = await data("get_grant", {opportunity_id: 901}, env);
    assert.ok(fresh.notes.includes("This opportunity was updated on 2026-12-28, and its attachments may not have been read since. If it has any, they are on its Grants.gov page: https://www.grants.gov/search-results-detail/901"));
    assert.ok(!says(fresh, /^No attachments were found/));
    assert.ok(says(await data("get_grant", {opportunity_id: 902}, env), /^No attachments were found/));
  }
});

test("a bundle missing from R2 reads as not readable right now, unless the status shows there are none", async () => {
  const at = async (opportunity_id: number, status: object, without?: number) => {
    let kept = true;
    const env = {DB: main, ATTACHMENTS: buildBucket(undefined, status as any, without), ATTACHMENTS_FAILED: () => { kept = false; }};
    return {answer: await data("get_grant", {opportunity_id}, env), kept, env};
  };
  // 101 has a bundle and it is gone; 106 has none; with no list in the status, neither can be told.
  for (const [id, status, without] of [[101, {}, 101], [101, {opportunity_ids: undefined}, 101], [106, {opportunity_ids: undefined}, undefined]] as const) {
    const {answer, kept, env} = await at(id, status, without);
    assert.deepEqual([answer.attachments, kept], [null, false]);
    assert.match(await failed("get_grant", {opportunity_id: id, attachment_index: 0}, env), /: Attachments could not be read just now\. Try again shortly/);
    assert.ok(says(answer, /^Attachments could not be read just now\./) && !says(answer, /^No attachments were found/));
  }
  const {answer, kept} = await at(106, {});
  assert.deepEqual([answer.attachments.total, kept], [0, true]);
  assert.ok(says(answer, /^No attachments were found/));
  // An archived opportunity is never covered, whatever is missing.
  assert.ok(says(await data("get_grant", {opportunity_id: 109}, {DB: main, ATTACHMENTS: buildBucket(undefined, {opportunity_ids: undefined} as any)}), /^Attachments are read for open and forecasted/));
  const asked = await call("get_grant", {opportunity_id: 109, attachment_index: 0}, {DB: main, ATTACHMENTS: buildBucket(undefined, {opportunity_ids: undefined} as any)});
  assert.match(asked.content[0].text, /attachment_index supports only open and forecasted opportunities/);
});

test("a file or bundle laid out in a way this code does not know says attachments are being updated, and the answer is not kept", async () => {
  const newer = buildAttachments(":memory:", ATTACHMENTS, {schema_version: "4"});
  await quiet(async lines => {
    for (const env of [{DB: main, ATTACHMENTS_DB: attachmentsD1(newer)}, {DB: main, ATTACHMENTS: buildBucket(newer)}]) {
      let kept = true;
      const call = {...env, ATTACHMENTS_FAILED: () => { kept = false; }};
      const grant = await data("get_grant", {opportunity_id: 101}, call);
      assert.deepEqual([grant.attachments, kept], [null, false]);
      assert.match(await failed("get_grant", {opportunity_id: 101, attachment_index: 0}, call), /: Attachments are being updated, .* Try again shortly/);
      const status = (await data("get_data_status", {}, call)).attachments;
      assert.equal(status.loaded, false);
      for (const text of [grant.notes.at(-1), status.note]) {
        assert.equal(text, "Attachments are being updated, so they cannot be listed, read or searched for the moment. Try again shortly, or see the opportunity's Grants.gov page.");
      }
    }
    assert.match(await failed("search_attachments", {keywords: "telehealth"}, {DB: main, ATTACHMENTS_DB: attachmentsD1(newer)}), /: Attachments are being updated, /);
    assert.deepEqual([...new Set(lines)], ['{"event":"attachments_failed","where":"layout"}']);
  });
  // The next layout is read already, and one that names none is the first.
  for (const change of ["UPDATE meta SET value = '2' WHERE key = 'schema_version'", "UPDATE meta SET value = '3' WHERE key = 'schema_version'", "DELETE FROM meta WHERE key = 'schema_version'"]) {
    const db = buildAttachments();
    db.exec(change);
    assert.equal((await data("get_grant", {opportunity_id: 101}, {DB: main, ATTACHMENTS_DB: attachmentsD1(db)})).attachments.total, 5);
    assert.equal((await data("get_grant", {opportunity_id: 101}, {DB: main, ATTACHMENTS: buildBucket(db)})).attachments.total, 5);
  }
});

test("/health says how fresh attachments are, and both copies give the same time", async () => {
  const health = async (env: object) => (await (await worker.fetch(new Request("https://grants-gov.1102tools.com/health"), {REQUEST_LIMITER: {limit: async () => ({success: true})}, ...env} as any)).json() as any).attachments;
  const at = (meta: Record<string, string>) => buildAttachments(":memory:", ATTACHMENTS, meta);
  // It is noon Eastern on December 29, 17:00 UTC, and the opportunities' file is that day's.
  for (const [meta, status] of [[{}, "ok"], [{daily_file_date: "2026-12-28"}, "ok"], [{daily_file_date: "2026-12-27"}, "stale"],
    [{last_run_at: "2026-12-28T05:00:00Z"}, "ok"], [{last_run_at: "2026-12-28T04:59:59Z"}, "stale"]] as const) {
    const db = at(meta as any);
    const wanted = {status, last_read_at: (meta as any).last_run_at ?? READ_AT, based_on_file_date: (meta as any).daily_file_date ?? "2026-12-29"};
    assert.deepEqual(await health({DB: main, ATTACHMENTS_DB: attachmentsD1(db)}), wanted);
    assert.deepEqual(await health({DB: main, ATTACHMENTS: buildBucket(db)}), wanted);
  }
  const gone = {status: "missing", last_read_at: null, based_on_file_date: null};
  assert.deepEqual(await health({DB: main}), gone);
  await quiet(async () => {
    assert.deepEqual(await health({DB: main, ATTACHMENTS_DB: attachmentsD1(at({schema_version: "4"}))}), gone);
    assert.deepEqual(await health({DB: main, ATTACHMENTS_DB: {prepare() { throw new Error("gone"); }}}), gone);
  });
});

// ---------- no attachments file yet ----------

test("a missing, empty or unfinished attachments file reads as not loaded yet, and appears once it is there; the grant is whole either way", async () => {
  const folder = mkdtempSync(join(tmpdir(), "grants-gov-attachments-"));
  const path = join(folder, "attachments.sqlite");
  const copy = new SqliteCopy(path);
  const env = {DB: main, ATTACHMENTS_DB: sqliteD1(() => copy.get())};
  const version = bothVersions({version: () => "2026-12-29T11:00:00Z"}, loadVersion(copy, "last_run_at"));
  const unloaded = async () => quiet(async lines => {
    const grant = await data("get_grant", {opportunity_id: 101}, env);
    assert.deepEqual([grant.attachments, grant.description], [null, "Studies of schools and clinics in rural counties."]);
    for (const [name, args] of [["search_attachments", {keywords: "telehealth"}], ["get_grant", {opportunity_id: 101, attachment_index: 0}]] as const) assert.match(await failed(name, args, env), /: Attachments are not loaded yet, /);
    const {attachments} = await data("get_data_status", {}, env);
    assert.equal(attachments.loaded, false);
    for (const note of [grant.notes.at(-1), attachments.note]) assert.match(note, /^Attachments are not loaded yet, /);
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

test("an attachments file that cannot be read fails only what asks for its text, and the log says where and nothing typed", async () => {
  const fail = () => { throw new Error("disk secretword"); };
  const env = {DB: main, ATTACHMENTS_DB: {prepare: () => ({bind: fail, all: fail}), batch: fail}};
  await quiet(async lines => {
    const grant = await data("get_grant", {opportunity_id: 101}, env);
    assert.deepEqual([grant.opportunity_id, grant.attachments], [101, null]);
    assert.ok(says(grant, /^Attachments could not be read just now\./));
    assert.equal(await failed("search_attachments", {keywords: "secretword"}, env), "Error executing tool search_attachments: Attachment search is unavailable right now. Try again shortly. search_grants still works, and get_grant still opens an opportunity's attachments.");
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

test("search_attachments without the D1 copy (attachments-copy.test.ts) is unavailable there, says so, and reads nothing", async () => {
  const bucket = buildBucket();
  assert.equal(await failed("search_attachments", {keywords: "telehealth"}, {DB: main, ATTACHMENTS: bucket}),
    "Error executing tool search_attachments: Attachment search is unavailable right now. Try again shortly. search_grants still works, and get_grant still opens an opportunity's attachments.");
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
    const {result} = await response.json() as any;
    return {backend: response.headers.get("X-1102tools-Backend"), answer: result.structuredContent, error: result.isError ? result.content[0].text : null};
  };
  try {
    await quiet(async () => {
      assert.equal((await ask("get_grant", {opportunity_id: 101})).answer.attachments, null);
      broken = false;
      const again = await ask("get_grant", {opportunity_id: 101});
      assert.deepEqual([again.backend, again.answer.attachments.total], ["backup", 5]);
      // During a release the origin server is back in a minute: this answer must not outlast it.
      const kept = store.size;
      assert.match((await ask("search_attachments", {keywords: "telehealth"})).error, /: Attachment search is unavailable/);
      const unavailable = await worker.fetch(new Request("https://grants-gov.1102tools.com/mcp", {method: "POST", headers: {"Content-Type": "application/json", Accept: "application/json"},
        body: JSON.stringify({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_attachments", arguments: {keywords: "lung"}}})}), {...env, ORIGIN_URL: undefined});
      assert.equal(unavailable.headers.get("X-1102tools-No-Edge-Cache"), "1");
      assert.equal(store.size, kept);
      const checked = await (await index.fetch(new Request("https://grants-gov.1102tools.com/health"), env, {waitUntil() {}, passThroughOnException() {}} as any)).json() as any;
      assert.deepEqual([checked.mode, checked.attachments], ["d1_backup", {status: "ok", last_read_at: READ_AT, based_on_file_date: "2026-12-29"}]);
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
