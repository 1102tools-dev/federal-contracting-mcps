// fixtures/attachment-index/index.sqlite is made by the job's own code from bundles.json there
// (tests/test_sam_attachments_index.py, which also checks that it is what that code makes).
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {beforeEach, test} from "node:test";
import {inflateSync} from "node:zlib";
import {acrossNotices, attachmentIndexDb, attachmentTerms, insideNotice, MARKS, type Filters} from "../src/attachment-search.ts";
import {cleanAttachmentText} from "../src/attachments.ts";
import {boxHealth} from "../src/box-first.ts";
import type {Database} from "../src/public-types.ts";
import {buildQuery} from "../src/tools.ts";

const at = (path: string) => new URL(path, import.meta.url);
const [A, B, C, D, E] = [..."abcde"].map(letter => letter.repeat(32));
const [N1, N2, N3, N4, N5, N6, N7, N8] = [..."12345678"].map(digit => digit.repeat(32));
const bundles = JSON.parse(readFileSync(at("fixtures/attachment-index/bundles.json"), "utf8"));
const shownText = (notice: string, file: number) => cleanAttachmentText(bundles[notice].files[file].text);

/** _wording in deploy/origin/sam-history/server.py, whose own cases are in tests/test_sam_attachments_index.py. */
function wording(marked: string): string {
  const [before, ...rest] = marked.split(MARKS[0]);
  const after = rest.join("").split(MARKS[1]).slice(1).join("");
  const words = (part: string) => part.toLowerCase().match(/\p{L}+/gu) ?? [];
  const [left, right] = [words(before), words(after)];
  const runs = [["b", ...left.slice(-4), "#", ...right.slice(0, 4)], ...(left.length < 8 ? [] : [["l", ...left.slice(-8)]]), ...(right.length < 8 ? [] : [["r", ...right.slice(0, 8)]])];
  return (/\[\s*\]\s*(?:\(\d+\)\s*)?(?:\S+\s+){0,4}$/.test(before) ? "x" : " ") + runs.map(run => createHash("sha256").update(run.join(" ")).digest("hex").slice(0, 12)).join("");
}

/** The origin server's connection (_index_connection in deploy/origin/sam-history/server.py). Titles are "x" but for these. */
function origin(titles: Record<string, string> = {}): Database & {asked: string[]; sqlite: DatabaseSync} {
  const sqlite = new DatabaseSync(":memory:");
  const [open, close] = MARKS;
  sqlite.exec("PRAGMA trusted_schema = ON");
  sqlite.function("unpack", {deterministic: true}, packed => inflateSync(packed as Uint8Array).toString());
  sqlite.function("wording", {deterministic: true}, marked => wording(String(marked)));
  sqlite.function("match_spans", {deterministic: true}, (marked, own) => {
    const spans: number[] = [];
    let place = 0;
    for (const [i, piece] of String(marked).split(open).entries()) {
      const [match, after] = i ? piece.split(close) : ["", piece];
      if (i && place >= Number(own)) break;
      if (i) spans.push(place, place + match.length);
      place += match.length + after.length;
    }
    return JSON.stringify(spans);
  });
  sqlite.exec(`ATTACH '${at("fixtures/attachment-index/index.sqlite").pathname}' AS idx; ATTACH ':memory:' AS active; ATTACH ':memory:' AS archive`);
  for (const [name, file] of [["active", "../schema.sql"], ["archive", "../history-schema.sql"]]) {
    const table = name === "active" ? "opportunities" : "archived_opportunities";
    for (const kind of [`TABLE IF NOT EXISTS ${table} \\(`, `VIRTUAL TABLE IF NOT EXISTS ${table}_fts USING`])
      sqlite.exec(readFileSync(at(file), "utf8").match(new RegExp(`CREATE ${kind}[\\s\\S]*?\\n\\);`))![0].replace("EXISTS ", `EXISTS ${name}.`));
  }
  const add = (table: string, id: string, naics: string, posted: string) => {
    const row: Record<string, string | number> = {notice_id: id, is_latest: 1, naics_code: naics, posted_date: posted, title: titles[id] ?? "x"};
    const names = sqlite.prepare(`SELECT name, "notnull" AS needed FROM pragma_table_info('${table}')`).all().filter(({name, needed}) => needed || String(name) in row).map(({name}) => String(name));
    sqlite.prepare(`INSERT INTO ${table} (${names}) VALUES (${names.map(() => "?")})`).run(...names.map(name => row[name] ?? "x"));
  };
  add("opportunities", A, "541512", "2026-12-20");
  add("opportunities", B, "561210", "2026-12-28");
  add("opportunities", C, "541512", "2026-12-01");
  add("archived_opportunities", C, "541512", "2026-12-01");
  add("archived_opportunities", D, "541512", "2026-10-01");
  add("opportunities", E, "541512", "2026-12-10");
  for (const [i, id] of [N1, N2, N3, N4, N5, N6, N7, N8].entries()) add("opportunities", id, `11${i + 1}000`, `2026-12-${20 - i}`);
  for (const table of ["opportunities", "archived_opportunities"]) sqlite.exec(`INSERT INTO ${table}_fts (${table}_fts) VALUES ('rebuild')`);
  const asked: string[] = [];
  const statement = (sql: string, values: any[]) => ({all: async () => {asked.push(sql); return {results: sqlite.prepare(sql).all(...values)};}});
  return {asked, sqlite, prepare: sql => ({bind: (...values) => statement(sql, values) as any}), batch: async all => Promise.all(all.map(one => one.all()))};
}
const every: Filters = {where: ["o.is_latest = 1"], params: []};
const filters = (args: Record<string, unknown>, archivedTable = false): Filters => {
  const {where, params} = buildQuery(args, new Date("2026-12-30T12:00:00Z"), {archivedTable});
  return {where, params};
};
const across = async (words: string, more: object = {}, db: Database = origin()) => {
  const found = await acrossNotices(db, {terms: attachmentTerms(words), active: every, limit: 10, offset: 0, ...more});
  assert.equal(found.state, "ok");
  return found as Extract<typeof found, {state: "ok"}>;
};
const inside = async (noticeId: string, words: string, more: object = {}) => {
  const found = await insideNotice(origin(), {noticeId, terms: attachmentTerms(words), ...more});
  assert.equal(found.state, "ok");
  return found as Extract<typeof found, {state: "ok"}>;
};
const ids = ({notices}: {notices: {notice_id: string}[]}) => notices.map(({notice_id}) => notice_id);
beforeEach(() => {boxHealth.downUntil = 0;});

test("terms: words, phrases, minus and NOT, and nothing typed is query syntax", () => {
  const terms = (typed: string) => {const {words, without} = attachmentTerms(typed); return [words.map(({match}) => match), without?.match ?? null];};
  assert.deepEqual(terms('cyber "zero trust" -women'), [['"cyber"', '"zero trust"'], '"women"']);
  assert.deepEqual(terms('\u201czero-trust\u201d follow-on NOT "small business" \u2212women'), [['"zero trust"', '"follow on"'], '("small business" OR "women")']);
  assert.deepEqual(terms('text:x* OR) "a""b" 52.212-4'), [['"text x"', '"OR"', '"a"', '"b"', '"52 212 4"'], null]);
  assert.throws(() => attachmentTerms("-women"), /only says what to leave out/);
  assert.throws(() => attachmentTerms('"" ...'), /no searchable words/);
});

test("inside one notice: exact phrases with file, page and place in the text", async () => {
  const found = await inside(A, '"zero trust architecture"');
  assert.equal(found.indexed, true);
  assert.deepEqual(found.files.map(({attachment_index, filename, passages_found}) => [attachment_index, filename, passages_found]), [[0, "sow.pdf", 2]]);
  assert.deepEqual(found.files[0].passages.map(({page}) => page), [1, 3]);  // page 2 has the words apart
  for (const {match_offset, snippet} of found.files[0].passages) {
    const words = snippet.replace(/^\.\.\.|\.\.\.$/g, "");
    assert.equal(shownText(A, 0).slice(match_offset, match_offset + words.length), words);
    assert.match(words, /zero.trust architecture/);
  }
  assert.deepEqual(found.without_text, [{attachment_index: 2, filename: "scan.pdf", status: "no_text_layer"}]);
  assert.deepEqual([found.files_searched, found.words_not_found], [2, []]);
  assert.equal((await inside(A.toUpperCase(), "caf\u00c9")).passages_total, 1);
});

test("inside one notice: each word on its own, and a minus leaves out passages", async () => {
  const found = await inside(A, "contractor insurance hovercraft");
  assert.deepEqual(found.files.map(({attachment_index, matches_by_word}) => [attachment_index, matches_by_word]), [
    [0, {contractor: 2, insurance: 0, hovercraft: 0}], [1, {contractor: 1, insurance: 1, hovercraft: 0}]]);
  assert.deepEqual(found.words_not_found, ["hovercraft"]);
  const without = await inside(A, "contractor -insurance");
  assert.deepEqual([without.files.map(({attachment_index}) => attachment_index), without.passages_total, without.passages_left_out], [[0], 2, 1]);
});

test("inside one notice: the same file attached twice is one, and a match at a cut counts once", async () => {
  const twice = await inside(B, "insurance");
  assert.deepEqual([twice.files.length, twice.files_searched, twice.files[0].attachment_index], [1, 1, 0]);
  const long = await inside(C, '"liquidated damages"');
  const text = shownText(C, 1);
  assert.equal(long.passages_total, 2);
  assert.equal(long.files[0].matches_by_word["liquidated damages"], text.match(/liquidated damages/gi)!.length);
  for (const {match_offset, snippet} of long.files[0].passages) assert.ok(text.slice(match_offset).startsWith(snippet.replace(/^\.\.\.|\.\.\.$/g, "")));
  const words = await inside(C, "offerors", {perFile: 5, most: 60});
  assert.deepEqual([words.passages_shown, words.passages_total > 5, words.files[0].matches_by_word.offerors], [5, true, 140]);
});

test("inside a notice that is not in the index", async () => {
  const found = await inside("f".repeat(32), "contractor");
  assert.deepEqual([found.indexed, found.files, found.files_searched], [false, [], 0]);
});

test("across notices: one result each, with its files, pages and places", async () => {
  const found = await across('"zero trust architecture"');
  assert.deepEqual([ids(found), found.total, found.order], [[A], 1, "best"]);
  const [{matching_files, files}] = found.notices;
  assert.deepEqual([matching_files, files.map(({filename, pages_found}) => [filename, pages_found])], [1, [["sow.pdf", 2]]]);
  assert.ok([1, 3].includes(files[0].page!));
  assert.ok(shownText(A, 0).slice(files[0].match_offset!).startsWith(files[0].snippet.replace(/^\.\.\.|\.\.\.$/g, "").slice(0, 30)));
  assert.deepEqual((await across("hovercraft")).notices, []);
});

test("across notices: every word in one file; a minus leaves out files", async () => {
  // form.txt has both words, and is attached to three notices.
  assert.deepEqual(ids(await across("contractor insurance")).sort(), [A, B, E]);
  assert.deepEqual(ids(await across("architecture insurance")), []);  // A has them, in two files
  assert.deepEqual(ids(await across('"small business" -women')), [E]);  // in its letter; its form has the word
  assert.deepEqual(ids(await across("contractor -insurance")), [A]);
});

test("across notices: a file attached to several counts for the newest, and the others come last", async () => {
  const found = await across("insurance");
  assert.deepEqual(found.notices.map(({notice_id, repeat}) => [notice_id, repeat]), [[B, false], [A, true], [E, true]]);
  assert.deepEqual([found.total, found.repeats], [3, 2]);
  assert.equal(found.notices[0].matching_files, 1);  // attached to B twice
});

test("across notices: the filters of search_opportunities, active and archived", async () => {
  assert.deepEqual(ids(await across("insurance", {active: filters({naics_codes: ["5612"]})})), [B]);
  assert.deepEqual(ids(await across("insurance", {active: filters({posted_from: "2026-12-15"})})), [B, A]);
  const both = await across('"zero trust architecture"', {active: filters({}), archived: filters({}, true)});
  assert.deepEqual(both.notices.map(({notice_id, archived}) => [notice_id, archived]).sort(), [[A, false], [D, true]]);
  assert.deepEqual(ids(await across('"zero trust architecture"', {active: undefined, archived: every})), [D]);
  assert.equal((await across("quantum", {archived: every})).total, 2);  // C is in both lists
  await assert.rejects(acrossNotices(origin(), {terms: attachmentTerms("x"), limit: 1, offset: 0}), RangeError);
});

test("across notices: pages of results, and the totals past the last one", async () => {
  const pages = await Promise.all([0, 1, 2, 3].map(offset => across("insurance", {limit: 1, offset})));
  assert.deepEqual(pages.map(page => [ids(page), page.total, page.repeats]), [[[B], 3, 2], [[A], 3, 2], [[E], 3, 2], [[], 3, 2]]);
});

test("across notices: a word on too many pages to rank by gives the newest first", async () => {
  const found = await across("contractor", {rankedPages: 1});
  assert.deepEqual([found.order, found.total, found.notices.map(({notice_id, repeat, apart}) => [notice_id, repeat, apart])],
    ["newest", 3, [[B, false, false], [A, false, false], [E, true, false]]]);
  assert.ok(found.notices[1].files[0].snippet.includes("contractor"));
  assert.deepEqual(ids(await across("contractor", {rankedPages: 1}, origin({[A]: "Contractor"}))), [B, A, E]);
});

test("across notices: words only on different pages are left out and counted, unless the title has half of them", async () => {
  // C has "quantum" on page 1 and "submarine" on page 2.
  const none = await across("quantum submarine");
  assert.deepEqual([none.notices, none.total, none.repeats, none.apart_left_out, none.order], [[], 0, 0, 1, "best"]);
  const both = await across("quantum submarine", {archived: {where: [`o.notice_id = '${D}'`], params: []}});
  assert.deepEqual([ids(both), both.total, both.apart_left_out], [[D], 1, 1]);  // D has them together
  const past = await across("quantum submarine", {archived: {where: [`o.notice_id = '${D}'`], params: []}, offset: 1});
  assert.deepEqual([past.notices, past.total, past.apart_left_out], [[], 1, 1]);
  const titled = await across("quantum submarine", {}, origin({[C]: "Submarines"}));
  assert.deepEqual(titled.notices.map(({notice_id, apart, same_wording}) => [notice_id, apart, same_wording]), [[C, true, null]]);
  assert.deepEqual([titled.total, titled.apart_left_out], [1, 0]);
  assert.equal((await across("quantum submarine contractor", {}, origin({[C]: "Submarines"}))).total, 0);
  assert.equal((await across("quantum computing submarine", {}, origin({[C]: "Submarines"}))).apart_left_out, 1);  // a third is too few
});

test("across notices: one result for each wording comes first, and notices with nothing of their own last", async () => {
  // Notices 1 to 6, and four that are in the index only, have the same clause in files that differ. 5 and 6 also have a
  // page of their own, 5's with an empty box, and 7 has only its own words.
  const found = await across("drone");
  assert.deepEqual([found.total, found.repeats], [7, 3]);
  assert.deepEqual(found.notices.map(({notice_id, repeat, same_wording}) => [notice_id, repeat, same_wording]),
    [[N7, false, 0], [N6, false, 0], [N1, false, 9], [N5, false, 0], [N2, true, 9], [N3, true, 9], [N4, true, 9]]);
  const own = (id: string) => found.notices.find(({notice_id}) => notice_id === id)!;
  // Shown by the page that is its own, not by the clause, even where the clause scores higher (5).
  assert.deepEqual([own(N5).files[0].page, own(N6).files[0].page], [2, 2]);
  assert.match(own(N6).files[0].snippet, /radio tower/);
  // Notices the filters leave out still count as having the wording.
  const [one] = (await across("drone", {active: filters({naics_codes: ["112"]})})).notices;
  assert.deepEqual([one.notice_id, one.repeat, one.same_wording], [N2, false, 9]);
});

test("across notices: the title, words close together, and boxes that are not ticked decide the order", async () => {
  // Left alone, the newer or shorter one is first: the word counts the same in both.
  assert.deepEqual(ids(await across("glider", {}, origin({[N7]: "Glider hangar"}))), [N7, N8]);
  assert.deepEqual(ids(await across("glider", {}, origin({[N8]: "Canopies for gliders"}))), [N8, N7]);
  assert.deepEqual(ids(await across("kiln brick")), [N1, N2]);
  assert.deepEqual(ids(await across("kiln brick", {}, origin({[N2]: "Kiln brick"}))), [N2, N1]);
  assert.deepEqual(ids(await across("trampoline")), [N4, N3]);  // 3 is newer, with an empty box
});

test("across notices: an archived notice's title counts too", async () => {
  const words = {archived: filters({}, true)};
  assert.deepEqual(ids(await across('"zero trust architecture"', words, origin({[A]: "Zero trust architecture"}))), [A, D]);
  assert.deepEqual(ids(await across('"zero trust architecture"', words, origin({[D]: "Zero trust architecture"}))), [D, A]);
  // Another notice's title is not taken for it, though rows of the two tables have the same numbers.
  const plain = await across('"zero trust architecture"', words);
  for (const other of [B, C]) assert.deepEqual(ids(await across('"zero trust architecture"', words, origin({[other]: "Zero trust architecture"}))), ids(plain));
});

test("across notices: past the pages that are compared, notices are still listed, never taken for words apart", async () => {
  const found = await across("drone", {comparedPages: 1});
  assert.deepEqual([found.total, found.apart_left_out, found.notices.filter(({apart}) => apart).length], [7, 0, 0]);
  assert.equal(found.notices.filter(({same_wording}) => same_wording === null).length, 6);
  // The pages of notices that pass the filters go first.
  assert.notEqual((await across("drone", {comparedPages: 1, active: filters({naics_codes: ["112"]})})).notices[0].same_wording, null);
  const several = await across("covered drone", {comparedPages: 1});
  assert.deepEqual([several.total, several.apart_left_out], [6, 0]);
});

test("across notices: at most 10 words, as typed", async () => {
  const words = (n: number) => Array.from({length: n}, (_, i) => `word${i}`).join(" ");
  // New versions of SQLite refuse a query that reads its steps too often, and it must not grow with the words.
  assert.equal((await across(`${words(10)} -other`, {active: filters({naics_codes: ["11"], agency: "NASA"}), archived: filters({}, true)})).total, 0);
  await assert.rejects(across(words(11)), RangeError);
  const terms = {words: [{word: "drone", match: '("drone" OR "drones")'}], without: null};
  await assert.rejects(acrossNotices(origin(), {terms, active: every, limit: 1, offset: 0}), RangeError);
});

test("across notices: files past those shown are named", async () => {
  const found = await across("small business", {filesShown: 1});
  const letter = found.notices.find(({notice_id}) => notice_id === E)!;
  assert.deepEqual([letter.matching_files, letter.files.length, letter.other_matching_files.length], [2, 1, 1]);
});

test("the origin server not answering is said, never shown as no matches", async () => {
  const terms = attachmentTerms("x");
  const env = (answer: () => Response | Promise<Response>) => ({NOTICES_ORIGIN: "on", HISTORY_ORIGIN_URL: "https://origin.test/", ORIGIN_SECRET: "s", NOTICES_ORIGIN_FETCH: (async (url: any, init: any) => {asked.push(`${url} ${init.headers["X-Database"]}`); return answer();}) as typeof fetch});
  let asked: string[] = [];
  const ask = async (e: ReturnType<typeof env>) => [await insideNotice(attachmentIndexDb(e), {noticeId: A, terms}), await acrossNotices(attachmentIndexDb(e), {terms, active: every, limit: 1, offset: 0})];
  assert.equal(attachmentIndexDb({...env(() => Response.json({})), NOTICES_ORIGIN: "off"}), undefined);

  // No index yet, or not kept up: the next search asks again, and notice searches are not turned away from the server.
  for (const found of await ask(env(() => Response.json({error: "x"}, {status: 503})))) assert.equal(found.state, "unavailable");
  assert.deepEqual([asked, boxHealth.downUntil], [["https://origin.test/notices/query attachments-index", "https://origin.test/notices/query attachments-index"], 0]);
  // A server from before the index has no such tables.
  for (const found of await ask(env(() => Response.json({error: "no such table: meta"}, {status: 400})))) assert.equal(found.state, "unavailable");
  // Nor does one from before the ranking know this function; notice searches still go to it.
  asked = [];
  const [, ranked] = await ask(env(() => Response.json({error: "no such function: wording"}, {status: 400})));
  assert.deepEqual([ranked.state, asked.length, boxHealth.downUntil], ["unavailable", 2, 0]);
  // Busy: it waits in line.
  let busy = 1;
  const waited = await insideNotice(attachmentIndexDb(env(() => (busy-- > 0 ? Response.json({error: "Origin busy; try again shortly."}, {status: 503})
    : Response.json({batch: [{results: [{key: "schema_version", value: "1"}]}, {results: []}, {results: []}, {results: []}]})))), {noticeId: A, terms});
  assert.equal(waited.state, "ok");

  asked = [];
  for (const found of await ask(env(() => {throw new TypeError("no route");}))) assert.equal(found.state, "unavailable");
  assert.deepEqual([asked.length, boxHealth.downUntil > Date.now()], [1, true]);
});

test("an index of another layout, or one replaced between two questions, is not misread", async () => {
  const db = origin();
  const batch = db.batch!;
  db.batch = async all => {const [, ...rest] = await batch(all); return [{results: [{key: "schema_version", value: "0"}]}, ...rest];};
  assert.equal((await acrossNotices(db, {terms: attachmentTerms("insurance"), active: every, limit: 1, offset: 0})).state, "unavailable");

  const moved = origin();
  const prepare = moved.prepare;
  let times = 0;
  moved.prepare = sql => (sql.includes("WITH listed") && times++ < 1 ? {bind: () => ({all: async () => ({results: []})}) as any} : prepare(sql));
  assert.deepEqual(ids(await across("insurance", {}, moved)), [B, A, E]);
});
