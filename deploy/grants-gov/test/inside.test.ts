// search_attachments inside one opportunity: each word or phrase looked for by itself,
// every passage that has one, and what was not found or could not be searched.
import assert from "node:assert/strict";
import {after, before, mock, test} from "node:test";
import {callResult, mistakeIn} from "../../shared/edge.ts";
import {keywordQuery} from "../src/keywords.ts";
import {FILTERS, outcome} from "../src/outcomes.ts";
import {TOOLS} from "../src/tools.ts";
import {callTool} from "../src/worker.ts";
import {ATTACHMENTS, READ_AT, attachmentsD1, buildAttachments, buildBucket, type Attachment} from "./attachments-fixture.ts";
import {d1} from "./d1.ts";
import {NOON, addGrant, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());

const page = (id: number) => `https://www.grants.gov/search-results-detail/${id}`;
const gap = (n: number) => "Plain filler goes here. ".repeat(n);
/** An emoji first, so characters and JavaScript's units differ; then four places far apart, the last with two of the words. */
const NOFO = `\u{1F600} ${gap(30)}The indirect cost rate is 15 percent.\n\n${gap(30)}Subawards are allowed. ${gap(30)}A letter of intent is due May 1. ${gap(30)}Indirect costs on each subaward are capped. ${gap(5)}`;
const FILES: Attachment[] = [
  {opportunity_id: 102, name: "NOFO.pdf", folder: "Full Announcement", text: NOFO},
  {opportunity_id: 102, name: "Budget.xlsx", text: `${gap(3)}Indirect rate.`},
  {opportunity_id: 102, name: "Budget again.xlsx", text: `${gap(3)}Indirect rate.`},
  {opportunity_id: 102, name: "Map.png", status: "skipped", reason: "image"},
  {opportunity_id: 102, name: "Locked.pdf", status: "skipped", reason: "password_protected"},
  {opportunity_id: 102, name: "Terms.pdf", text: "Nothing of the kind."},
  // Another opportunity's file is never in the answer.
  {opportunity_id: 101, name: "Other.pdf", text: "Tuition, tuition and indirect tuition."},
  {opportunity_id: 103, name: "PAR.html", status: "pointer", reason: "points_to_other_site", folder: "Full Announcement"},
  {opportunity_id: 103, name: "NIH Guide", source: "nih_guide", text: "Tuition is allowed."},
  {opportunity_id: 104, name: "Scan.pdf", status: "no_text", reason: "no_text_found"},
];
const files = (rows = FILES) => ({ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", rows))});
const call = async (args: Record<string, unknown>, env: object = files(), sqlite = buildDatabase(), name = "search_attachments") => await callTool(name, args, {DB: d1(sqlite), ...env} as any) as any;
const search = async (args: Record<string, unknown>, env?: object, sqlite?: ReturnType<typeof buildDatabase>) => {
  const result = await call(args, env, sqlite);
  assert.equal(result.isError, false, result.content[0].text);
  return result.structuredContent;
};
/** A refusal's words, its kind of mistake and the setting the log names. */
const refused = async (args: Record<string, unknown>) => {
  const result = await call(args);
  assert.equal(result.isError, true);
  const answer = JSON.stringify({jsonrpc: "2.0", id: 1, result});
  const kind = callResult(answer).result;
  const wrong = mistakeIn(answer, kind);
  return [result.content[0].text.replace("Error executing tool search_attachments: ", ""), kind, wrong?.mistake, wrong?.setting];
};
const WORDS = 'indirect subaward tuition "letter of intent"';
const TEXT_ONLY = "Only the text of attachments is searched here, and many opportunities, most forecasts among them, have none. For titles and descriptions, use search_grants.";
const SAME_TEXT = "1 of this opportunity's 6 attachments has the same text as another one, so that text was searched once: position 2 (same as 1).";
const NO_TEXT = `2 of this opportunity's 6 attachments have no text here, so they were not searched: positions 3 and 4. Open them on its Grants.gov page: ${page(102)}`;

test("several words in one call: every passage of each attachment that has any of them, by word, and the words found nowhere", async () => {
  const answer = await search({keywords: WORDS, opportunity_id: 102});
  assert.deepEqual([answer.total_matches, answer.returned, answer.next_offset, answer.attachments_read_at], [1, 1, null, READ_AT]);
  const [{attachments, ...grant}] = answer.results;
  assert.deepEqual([grant.opportunity_id, grant.opportunity_number, grant.status, grant.matching_attachments, grant.attachments_searched], [102, "PAR-26-002", "posted", 2, 3]);
  assert.deepEqual(grant.words_not_found, ["tuition"]);
  assert.deepEqual(grant.attachments_without_text, [{position: 3, name: "Map.png", reason: "image"}, {position: 4, name: "Locked.pdf", reason: "password_protected"}]);
  // The file listed twice is there once; the one with none of the words is not.
  assert.deepEqual(attachments.map((file: any) => [file.position, file.name, file.passages_found]), [[0, "NOFO.pdf", 4], [1, "Budget.xlsx", 1]]);
  assert.deepEqual(attachments[0].matches_by_word, {indirect: 2, subaward: 2, tuition: 0, "letter of intent": 1});
  assert.deepEqual(attachments[0].passages.map((passage: any) => passage.words), [["indirect"], ["subaward"], ["letter of intent"], ["indirect", "subaward"]], "in the order of the text");
  assert.match(attachments[0].passages[2].snippet, /^\.\.\..*A letter of intent is due May 1\..*\.\.\.$/);
  assert.ok(!("snippet" in attachments[0]) && !("match_offset" in attachments[0]));
  assert.deepEqual(answer.notes, ['Not found in any of this opportunity\'s attachments that have text: "tuition".', NO_TEXT, SAME_TEXT, TEXT_ONLY]);
});

test("each match_offset opens get_grant at the passage, in characters, also after an emoji", async () => {
  const {results: [{attachments}]} = await search({keywords: WORDS, opportunity_id: 102});
  for (const file of attachments) for (const {match_offset, snippet} of file.passages) {
    const part = (await call({opportunity_id: 102, attachment_index: file.position, attachment_offset: match_offset}, files(), buildDatabase(), "get_grant")).structuredContent.attachment_text.text;
    const words = snippet.replace(/^\.\.\.|\.\.\.$/g, "");
    assert.ok(part.replace(/\s+/g, " ").startsWith(words), `${match_offset}: ${words}`);
  }
});

test("no word found: no result, the words named, and the files that were not searched", async () => {
  const answer = await search({keywords: 'tuition "graduate student"', opportunity_id: 102});
  assert.deepEqual([answer.total_matches, answer.results], [0, []]);
  assert.deepEqual(answer.notes, ['Not found in any of this opportunity\'s attachments that have text: "tuition", "graduate student".', NO_TEXT, SAME_TEXT, TEXT_ONLY]);
});

test("files with no text: one, one that points to a page that was read, and an opportunity with no attachment", async () => {
  const one = await search({keywords: "tuition", opportunity_id: 104});
  assert.deepEqual(one.notes, [`1 of this opportunity's 1 attachment has no text here, so it was not searched: position 0. Open it on its Grants.gov page: ${page(104)}`, TEXT_ONLY],
    "nothing was searched, so nothing is said not to be found");
  const followed = await search({keywords: "tuition", opportunity_id: 103});
  assert.deepEqual([followed.results[0].attachments.map((file: any) => file.position), followed.results[0].attachments_without_text, followed.notes], [[1], [], [TEXT_ONLY]]);
  const none = await search({keywords: "tuition", opportunity_id: 105});
  assert.deepEqual([none.total_matches, none.notes[0]], [0, `No attachments were found for this opportunity when they were last checked. The full announcement may be on the agency's own site: see the Grants.gov page: ${page(105)}`]);
  const three = await search({keywords: "tuition", opportunity_id: 104}, files([0, 1, 2].map(() => ({opportunity_id: 104, name: "Scan.pdf", status: "no_text"}))));
  assert.match(three.notes[0], /^3 of this opportunity's 3 attachments have no text here, so they were not searched: positions 0, 1 and 2\. Open them /);
});

test("words side by side are looked for one by one, a quoted phrase as a phrase, and OR and a minus are read", async () => {
  const words = (keywords: string) => keywordQuery(keywords, false, "attachments", true).words.map(({word}) => word);
  assert.deepEqual(words('indirect cost rate "letter of intent"'), ["indirect", "cost", "rate", "letter of intent"]);
  assert.deepEqual(words("health care Phase I subaward*"), ["health", "care", "Phase I", "subaward*"]);
  assert.deepEqual(words("tuition OR tuition"), ["tuition"]);
  const rows = files([{opportunity_id: 102, name: "a", text: `Letter to those of good intent. ${gap(20)}Healthcare.`}, {opportunity_id: 102, name: "b", text: "Letters of intent."}, {opportunity_id: 102, name: "c", text: "A letter of intent for clinical trials."}]);
  const by = async (keywords: string) => { const {results, notes} = await search({keywords, opportunity_id: 102}, rows); return [results.flatMap((r: any) => r.attachments.map((file: any) => [file.name, file.matches_by_word])), notes.slice(0, -1)]; };
  assert.deepEqual(await by('"letter of intent"'), [[["b", {"letter of intent": 1}], ["c", {"letter of intent": 1}]], []]);
  assert.deepEqual(await by("health care"), [[["a", {health: 1, care: 1}]], []], "the compound is both");
  assert.deepEqual(await by("clinical OR healthcare"), [[["a", {clinical: 0, healthcare: 1}], ["c", {clinical: 1, healthcare: 0}]], []], "no note says OR was ignored: any word will do");
  assert.deepEqual(await by('"letter of intent" -clinical'), [[["b", {"letter of intent": 1}]],
    ['Passages that mention "clinical" were left out: 1 of the 2 found. With one opportunity, a minus leaves out passages, not whole attachments, and matches_by_word still counts the words in them.']]);
});

test("too many passages: each attachment and each word has one, the best come first, and a note says how many there are", async () => {
  const many = (word: string, n: number) => `${gap(15)}The ${word} clause. `.repeat(n);
  const rows = files([
    {opportunity_id: 102, name: "New.pdf", folder: "Full Announcement", created: "2026-12-01", text: `${many("indirect", 50)}${many("tuition", 1)}${gap(15)}Indirect tuition.`, announcement_rank: 1, marked_up: 0},
    {opportunity_id: 102, name: "Old.pdf", folder: "Full Announcement", created: "2026-11-01", text: many("indirect", 30), announcement_rank: 2, marked_up: 0},
    {opportunity_id: 102, name: "Rates.pdf", text: many("indirect", 40), announcement_rank: null, marked_up: 0}]);
  const shown = async (max_passages?: number) => {
    const {results: [{attachments, newest_announcement}], notes} = await search({keywords: "indirect tuition", opportunity_id: 102, max_passages}, rows);
    assert.equal(newest_announcement.name, "New.pdf");
    return [attachments.map((file: any) => [file.name, file.passages.length, file.passages_found]), notes[0], attachments[0].passages] as const;
  };
  const note = (n: number) => `Showing ${n} of 122 passages. Raise max_passages, or search for fewer words or a longer phrase, to see the rest.`;
  const [counts, says, passages] = await shown();
  assert.deepEqual([counts, says], [[["New.pdf", 20, 52], ["Old.pdf", 20, 30], ["Rates.pdf", 20, 40]], note(60)]);
  assert.ok(passages.some((passage: any) => passage.words.length === 2), "the one with both words");
  assert.deepEqual((await shown(1)).slice(0, 2), [[["New.pdf", 1, 52], ["Old.pdf", 1, 30], ["Rates.pdf", 1, 40]], note(3)]);
  // Room for 60: the older version gives way.
  assert.deepEqual((await shown(45)).slice(0, 2), [[["New.pdf", 45, 52], ["Old.pdf", 1, 30], ["Rates.pdf", 14, 40]], note(60)]);
  assert.deepEqual((await shown(100)).slice(0, 2), [[["New.pdf", 52, 52], ["Old.pdf", 8, 30], ["Rates.pdf", 40, 40]], note(100)]);
  const all = await search({keywords: "tuition", opportunity_id: 102}, rows);
  assert.ok(!all.notes.some((text: string) => text.startsWith("Showing")), "all shown: no note");
});

test("refusals: more than ten words, max_passages by itself, both ways of naming one, closed, archived and unknown ones", async () => {
  const list = (n: number) => Array.from({length: n}, (_, i) => `word${String.fromCharCode(97 + i)}x`).join(" ");
  assert.deepEqual(await refused({keywords: list(14), opportunity_id: 102}), ["keywords has 14 words and phrases. For one opportunity, use at most 10 in a call.", "bad_input", "too_many", null]);
  assert.equal((await search({keywords: list(10), opportunity_id: 102})).total_matches, 0);
  assert.equal((await search({keywords: list(14)})).total_matches, 0, "the search of all opportunities is not limited");
  assert.deepEqual(await refused({keywords: "indirect", max_passages: 5}), ["max_passages requires opportunity_id or opportunity_number.", "bad_input", "missing", "max_passages"]);
  assert.deepEqual(await search({keywords: "indirect", max_passages: 20, opportunity_id: null, opportunity_number: " "}), await search({keywords: "indirect"}), "the default, from a client that sends every setting");
  assert.deepEqual(await refused({keywords: "indirect", opportunity_id: 102, opportunity_number: "PAR-26-002"}), ["Pass opportunity_id or opportunity_number, not both.", "bad_input", "conflict", "opportunity_id"]);
  for (const [id, status] of [[107, "closed"], [108, "archived"]] as const) {
    assert.deepEqual((await refused({keywords: "indirect", opportunity_id: id})).slice(0, 2),
      [`The text of attachments covers open and forecasted opportunities only, and this one is ${status}. Open its attachments on its Grants.gov page: ${page(id)}`, "bad_input"]);
  }
  assert.deepEqual((await refused({keywords: "indirect", opportunity_id: 999})).slice(0, 2), ["No opportunity with ID 999 is in Grants.gov's public daily file of 2026-12-29. Check it against search_grants results.", "not_found"]);
  assert.equal((await refused({keywords: "indirect", opportunity_number: "NOPE-1"}))[1], "not_found");
  for (const max_passages of [0, 101]) assert.equal((await refused({keywords: "a", opportunity_id: 102, max_passages}))[0], `'max_passages' must be between 1 and 100 (got ${max_passages}).`);
});

test("by number, in any case; one that several records have is refused with their IDs and statuses", async () => {
  assert.deepEqual(await search({keywords: WORDS, opportunity_number: " par-26-002 "}), await search({keywords: WORDS, opportunity_id: 102}));
  const sqlite = buildDatabase();
  addGrant(sqlite, {id: 201, number: "TWO-1", title: "Posting", post_date: "2026-12-10", close_date: "2027-03-01"});
  addGrant(sqlite, {id: 202, number: "TWO-1", title: "Forecast", record_type: "forecast", post_date: "2026-06-01", est_close_date: "2027-03-01"});
  addGrant(sqlite, {id: 203, number: "TWO-1", title: "Last year's", post_date: "2025-01-01", close_date: "2025-03-01"});
  const rows = files([{opportunity_id: 201, name: "a", text: "Tuition and indirect costs."}, {opportunity_id: 202, name: "b", text: "Tuition."}, {opportunity_id: 203, name: "c", text: "Tuition."}]);
  const args = {keywords: "tuition indirect zebra", opportunity_number: "TWO-1", statuses: ["posted"], limit: 1};
  const refusal = await call(args, rows, sqlite);
  assert.equal(refusal.content[0].text, "Error executing tool search_attachments: 3 records have this opportunity number, so opportunity_id is required: 201 (posted), 202 (forecasted), 203 (closed). Call search_attachments again with the opportunity_id of an open or forecasted one.");
  const one = await search({keywords: args.keywords, opportunity_id: 202}, rows, sqlite);
  assert.deepEqual(one.results.map((r: any) => [r.opportunity_id, r.status, r.words_not_found]), [[202, "forecasted", ["indirect", "zebra"]]]);
});

test("the other filters still apply, and an answer they empty says so", async () => {
  assert.equal((await search({keywords: "indirect", opportunity_id: 102, agency: "NIH"})).total_matches, 1);
  const none = await search({keywords: "indirect", opportunity_id: 102, statuses: ["forecasted"]});
  assert.equal(none.total_matches, 0);
  assert.ok(none.notes.includes("This opportunity does not match the statuses filter, so its attachments were not searched and nothing is shown. To search them, leave out that filter."));
});

test("without the attachments file it is unavailable as ever, before anything is read from D1", async () => {
  const log = mock.method(console, "log", () => {});
  try {
    const read = {prepare() { throw new Error("read"); }, batch() { throw new Error("read"); }};
    const result = await callTool("search_attachments", {keywords: "indirect", opportunity_id: 102}, {DB: read, ATTACHMENTS: buildBucket()} as any) as any;
    assert.deepEqual(result, await call({keywords: "indirect"}, {ATTACHMENTS: buildBucket()}));
    assert.equal(result.content[0].text, "Error executing tool search_attachments: Attachment search is unavailable right now. Try again shortly. search_grants still works, and get_grant still opens an opportunity's attachments.");
    const gone = await call({keywords: "indirect", opportunity_id: 102}, {ATTACHMENTS_DB: read});
    assert.equal(gone.content[0].text, result.content[0].text);
    const newer = {ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", ATTACHMENTS, {schema_version: "9"}))};
    assert.match((await call({keywords: "indirect", opportunity_id: 102}, newer)).content[0].text, /: Attachments are being updated, /);
  } finally { log.mock.restore(); }
});

test("only the one opportunity's texts are read, by their row", () => {
  const db = buildAttachments(":memory:", FILES);
  const plan = db.prepare("EXPLAIN QUERY PLAN SELECT f.file_id, highlight(files_fts, 0, 'a', 'b') FROM files_fts JOIN files f ON f.rowid = files_fts.rowid WHERE files_fts MATCH ? "
    + "AND files_fts.rowid IN (SELECT rowid FROM files WHERE file_id IN (SELECT file_id FROM attachments WHERE opportunity_id IN (SELECT value FROM json_each(?))))").all("tuition", "[102]").map((row: any) => row.detail as string);
  assert.ok(plan.some(step => /files_fts VIRTUAL TABLE INDEX \d+:=/.test(step)), `the index is read by row: ${plan}`);
  assert.ok(!plan.some(step => /^SCAN (?!files_fts|json_each)/.test(step)), `${plan}`);
});

test("ten common words on three million characters in 15 files stay well under the time a call has", async () => {
  const common = "cost program project application budget research award proposal information indirect";
  const text = `${gap(4)}${common.split(" ").map(word => `The ${word} of it all is here.`).join(" ")} `;
  const rows = files(Array.from({length: 15}, (_, i) => ({opportunity_id: 102, name: `${i}.pdf`, text: `${i} ${text.repeat(Math.ceil(200_000 / text.length))}`})));
  const start = performance.now();
  const answer = await search({keywords: common, opportunity_id: 102}, rows);
  const took = performance.now() - start;
  assert.equal(answer.results[0].attachments.length, 15);
  assert.equal(answer.results[0].attachments.reduce((n: number, file: any) => n + file.passages.length, 0), 60);
  assert.ok(took < 5000, `${Math.round(took)} ms, building the file included`);
});

test("the settings as described, and what the log keeps of a call: the filter's name and the notes' codes", async () => {
  const {inputSchema: {properties}} = TOOLS.find(({name}) => name === "search_attachments")! as any;
  assert.deepEqual([properties.max_passages.default, properties.max_passages.minimum, properties.max_passages.maximum], [20, 1, 100]);
  assert.deepEqual(FILTERS.search_attachments, ["agency", "closing_from", "closing_to", "eligibility", "keywords", "max_award_ceiling", "min_award_ceiling", "opportunity_id", "opportunity_number", "posted_from", "posted_to", "statuses"]);
  const args = {keywords: WORDS, opportunity_id: 102, max_passages: 1};
  const label = outcome(JSON.stringify({method: "tools/call", params: {name: "search_attachments", arguments: args}}), JSON.stringify({result: await call(args)}));
  assert.equal(label, "size=1-9;filters=keywords,opportunity_id;notes=attachment_text_only,attachments_same_text,attachments_without_text,more_passages,words_not_found");
});
