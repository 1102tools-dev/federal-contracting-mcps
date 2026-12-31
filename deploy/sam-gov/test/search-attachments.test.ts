// The search_attachments tool: one notice's attachments, over the same small index as attachment-search.test.ts.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {beforeEach, test} from "node:test";
import {gzipSync} from "node:zlib";
import {ATTACHMENT_SEARCH_UNAVAILABLE, attachmentTerms} from "../src/attachment-search.ts";
import {attachmentPassageContext, clearAttachmentBundleCache} from "../src/attachments.ts";
import {boxHealth} from "../src/box-first.ts";
import {handleMessage} from "../src/index.ts";
import {HistoryOriginError} from "../src/remote-sqlite.ts";
import {HANDLERS, searchAttachments} from "../src/tools.ts";
import {A, B, bundles, C, D, E, origin} from "./attachment-index.ts";

const NOW = new Date("2026-12-30T12:00:00Z");
const [BARE, OLD] = ["ab".repeat(16), "cd".repeat(16)];

function notices() {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  const add = (id: string, number: string, posted: string, latest = 1) => {
    const row: Record<string, string | number> = {
      notice_id: id, title: `Notice ${number}`, solicitation_number: number, department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE ARMY", office: "W6QK ACC-APG",
      posted_at: `${posted} 10:00:00`, posted_date: posted, notice_type: "Solicitation", archive_date: "2027-03-01", response_deadline: "2027-01-15T14:00:00-05:00",
      response_deadline_utc: "2027-01-15T19:00:00Z", naics_code: "541512", psc_code: "D302", office_state: "MD", description: "Routine services.", row_hash: id, is_latest: latest,
    };
    sqlite.prepare(`INSERT INTO opportunities (${Object.keys(row)}) VALUES (${Object.keys(row).map(() => "?")})`).run(...Object.values(row));
  };
  add(A, "W9124M-27-Q-A007", "2026-12-20");
  add(B, "SOL-B", "2026-12-28");
  add(C, "SOL-C", "2026-12-01", 0);
  add(E, "SOL-E", "2026-12-10");
  add(BARE, "SOL-BARE", "2026-12-29");
  add(OLD, "SOL-OLD", "2026-05-01");
  for (const [key, value] of Object.entries({file_date: "2026-12-30", loaded_at: "2026-12-30T10:20:00Z"})) sqlite.prepare("INSERT INTO load_status (key, value) VALUES (?, ?)").run(key, JSON.stringify(value));
  const prepare = (sql: string) => ({bind: (...values: any[]) => ({all: async () => ({results: sqlite.prepare(sql).all(...values) as any[]})})});
  return {prepare, batch: async (all: any[]) => Promise.all(all.map(one => one.all()))} as any;
}
const bucket = (held: Record<string, any> = bundles) => ({get: async (key: string) => {
  const found = held[key.replace(/^.*\//, "").replace(/\.json\.gz$/, "")];
  return found ? {body: new Response(gzipSync(JSON.stringify(found))).body} : null;
}}) as any;
const down = {prepare: () => ({bind: () => ({all: async () => {throw new HistoryOriginError("history_origin_timeout", "no index");}})}), batch: async () => {throw new HistoryOriginError("history_origin_timeout", "no index");}} as any;
const search = (args: object, {files = bucket(), index = origin() as any} = {}): Promise<any> => searchAttachments(notices(), args as any, NOW, undefined, undefined, files, index);
beforeEach(() => {boxHealth.downUntil = 0; clearAttachmentBundleCache();});

test("passages come with their file, page, offset and words, and the words found nowhere are named", async () => {
  const found = await search({keywords: '"zero trust architecture" hovercraft', notice_id: A});
  assert.deepEqual([found.total_matches, found.returned, found.offset, found.next_offset, found.data_as_of], [1, 1, 0, null, "2026-12-30"]);
  const [notice] = found.results;
  assert.deepEqual([notice.notice_id, notice.solicitation_number, notice.matching_attachments, notice.attachments_searched, notice.words_not_found], [A, "W9124M-27-Q-A007", 1, 2, ["hovercraft"]]);
  const [file] = notice.attachments;
  assert.deepEqual([file.attachment_index, file.filename, file.passages_found, file.matches_by_word["zero trust architecture"]], [0, "sow.pdf", 2, 2]);
  assert.deepEqual(file.passages.map(({page}: any) => page), [1, 3]);
  assert.ok(file.passages.every((passage: any) => Number.isInteger(passage.match_offset) && !("found_at" in passage)));
  assert.deepEqual(notice.attachments_without_text.map(({attachment_index, filename}: any) => [attachment_index, filename]), [[2, "scan.pdf"]]);
  assert.ok(found.notes.includes(`Not found in any of this notice's attachments that have text: "hovercraft".`));
  assert.ok(found.notes.some((note: string) => note.startsWith("1 of this notice's 3 attachments has no text here, so it was not searched: scan.pdf. Open it on its SAM.gov page: ")));
});

test("a solicitation number finds its notice with or without dashes, in either case", async () => {
  for (const solicitation_number of ["W9124M-27-Q-A007", "W9124M27QA007", "w9124m27qa007"]) {
    assert.equal((await search({keywords: "insurance", solicitation_number})).results[0].notice_id, A, solicitation_number);
  }
});

test("nothing found is an empty list with a note, never an error", async () => {
  const found = await search({keywords: "hovercraft", notice_id: B});
  assert.deepEqual([found.total_matches, found.results], [0, []]);
  assert.match(found.notes[0], /^Not found in any of this notice's attachments/);
});

test("a minus leaves out passages, and the answer says how many", async () => {
  const found = await search({keywords: '"small business" -women', notice_id: E});
  assert.deepEqual(found.results[0].attachments.map(({filename}: any) => filename), ["letter.txt"]);
  assert.ok(found.notes.some((note: string) => note.startsWith('Passages that mention "women" were left out: 1 of the 2 found.')), JSON.stringify(found.notes));
  const none = await search({keywords: "insurance NOT hovercraft", notice_id: E});
  assert.ok(none.notes.some((note: string) => note.startsWith('No passage found mentions "hovercraft", so none was left out.')));
  const all = await search({keywords: "insurance -women", notice_id: B});
  assert.deepEqual(all.results, []);
  assert.ok(all.notes.includes('Found only in passages that were left out: "insurance".'));
});

test("words find their plural and singular, * every ending, and small words are not required", async () => {
  assert.equal((await search({keywords: "concern", notice_id: B})).total_matches, 1);
  assert.equal((await search({keywords: "contract", notice_id: B})).total_matches, 0);
  assert.equal((await search({keywords: "contract*", notice_id: B})).total_matches, 1);
  const found = await search({keywords: "the insurance", notice_id: B});
  assert.ok(found.notes.some((note: string) => note.startsWith('Not required in keywords: "the".')));
  assert.deepEqual(Object.keys(found.results[0].attachments[0].matches_by_word), ["insurance"]);
  const terms = attachmentTerms('52.212-4 "period  of performance" OR Davis-Bacon');
  assert.deepEqual(terms.words.map(({word, quoted}) => [word, quoted]), [["52.212-4", false], ["period of performance", true], ["Davis-Bacon", false]]);
});

test("mistakes get a plain error", async () => {
  const cases: [object, RegExp][] = [
    [{notice_id: A}, /^keywords is required\.$/],
    [{keywords: "insurance"}, /^Pass notice_id or solicitation_number\.$/],
    [{keywords: "-insurance", notice_id: A}, /^keywords only says what to leave out\./],
    [{keywords: "a1 a2 a3 a4 a5 a6 a7 a8 a9 b1 b2", notice_id: A}, /^keywords has 11 words and phrases\. For one notice, use at most 10 in a call\.$/],
    [{keywords: "insurance", notice_id: "f".repeat(32)}, /^No notice with ID f{32} is in SAM\.gov's public daily file of 2026-12-30\./],
    [{keywords: "insurance", solicitation_number: "NOPE-1"}, /^No notice with solicitation number "NOPE-1" is in/],
    [{keywords: "insurance", notice_id: OLD}, /^The text of attachments covers active notices in a rolling 90-day window, and this one was posted on 2026-05-01\./],
    [{keywords: "insurance", notice_id: A, max_passages: 101}, /max_passages/],
    [{keywords: "insurance", notice_id: A, limit: 5}, /^Unknown argument/],
  ];
  for (const [args, message] of cases) await assert.rejects(search(args), (error: Error) => message.test(error.message) || assert.fail(`${JSON.stringify(args)}: ${error.message}`));
});

test("a notice with no attachments says so", async () => {
  const found = await search({keywords: "insurance", notice_id: BARE});
  assert.deepEqual([found.total_matches, found.results], [0, []]);
  assert.match(found.notes[0], /^No attachments were found for this notice\. It may have none, be newly posted,/);
});

test("an earlier version is searched, with a word that a newer one exists", async () => {
  const found = await search({keywords: "submarine", notice_id: C});
  assert.equal(found.results[0].superseded_by_newer_version, true);
  assert.ok(found.notes.some((note: string) => note.startsWith("A newer version of this notice exists;")));
});

test("when the index or the files cannot be read, the answer says so, gives no count and is not an error", async () => {
  const broken = {get: async () => {throw new Error("no files");}} as any;
  for (const how of [{index: down}, {index: undefined as any, files: broken}, {files: broken}]) {
    const found = await search({keywords: "insurance", notice_id: A}, how);
    assert.deepEqual([found.total_matches, found.searched, found.incomplete, found.results], [null, false, true, []]);
    assert.ok(found.notes.includes(ATTACHMENT_SEARCH_UNAVAILABLE));
  }
  const behind = await search({keywords: "insurance", notice_id: BARE}, {files: bucket({[BARE]: bundles[A]})});
  assert.equal(behind.total_matches, null);
  assert.match(behind.notes[0], /attachments are being updated/);
});

test("the tool answers through the server, and get_data_status says what it covers", async () => {
  const db = notices();
  const env: any = {DB: db, ENTITY_DB: db, ATTACHMENTS_R2: bucket()};
  const answer: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_attachments", arguments: {keywords: "insurance", notice_id: A}}}, env);
  assert.notEqual(answer.result.isError, true);
  assert.equal(answer.result.structuredContent.searched, false);  // no index is set up here
  const empty = {prepare: () => ({bind: () => ({all: async () => ({results: []})})})} as any;
  const covers = async (index: any) => ((await HANDLERS.get_data_status(db, {}, empty, undefined, undefined, undefined, bucket(), undefined, index)) as any).attachments.search;
  const {notices_with_text, files_with_text, available} = await covers(origin());
  assert.deepEqual([available, notices_with_text, files_with_text], [true, 17, 26]);
  assert.deepEqual(await covers(down), {available: false, note: ATTACHMENT_SEARCH_UNAVAILABLE});
});

test("passages carry their sheet or slide and what the file, page or sheet says of itself", () => {
  const image = "[This page was read from an image. Check figures against the original file.]", boxes = "[This form has checkboxes. This text lists every option and does not show which boxes are checked. Open the original file to see the selections.]";
  const text = `${boxes}\n\n--- Page 1 ---\n${image}\nalpha\n\n--- Page 2 ---\nbeta\n\n=== Sheet: Rates 2027 ===\n[This sheet is hidden in the file.]\ngamma\n\n=== Slide 4 ===\ndelta`;
  const bundle: any = {notice_id: A, files: [{filename: "all.pdf", status: "ok", text, extractor_version: 3}]};
  const {notes, places} = attachmentPassageContext(bundle, 0, ["alpha", "beta", "gamma", "delta"].map(word => text.indexOf(word)));
  assert.ok(notes.includes(boxes));
  assert.deepEqual(places, [{notes: [image]}, {}, {sheet: "Rates 2027", notes: ["[This sheet is hidden in the file.]"]}, {slide: 4}]);
});
