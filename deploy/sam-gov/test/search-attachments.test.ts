// The search_attachments tool, in one notice's attachments and across notices, over the same small index as attachment-search.test.ts.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {beforeEach, test} from "node:test";
import {gzipSync} from "node:zlib";
import {ATTACHMENT_SEARCH_TOO_LONG, ATTACHMENT_SEARCH_UNAVAILABLE, attachmentTerms} from "../src/attachment-search.ts";
import {attachmentPassageContext, clearAttachmentBundleCache, cleanAttachmentText, extractAttachmentFileSlice, IMAGE_PAGE_TEXT, shownPlaces, UNREADABLE_PAGE_TEXT, VIEWER_PLACEHOLDER_PAGE_TEXT} from "../src/attachments.ts";
import {boxHealth} from "../src/box-first.ts";
import {handleMessage} from "../src/index.ts";
import {HistoryOriginError} from "../src/remote-sqlite.ts";
import {sameSecondKey, sameSecondVersions} from "../src/same-second.ts";
import {HANDLERS, searchAttachments} from "../src/tools.ts";
import {A, B, bundles, C, D, E, indexWith, N1, N2, N3, N4, N5, N6, N7, N8, origin, PLAIN, SCANNED, shownText, SIGNS} from "./attachment-index.ts";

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
  add(SCANNED, "36C24E-26-AP-0462", "2026-12-05");
  add(SIGNS, "SOL-SIGNS", "2026-11-10");
  add(PLAIN, "SOL-PLAIN", "2026-11-11");
  add(BARE, "SOL-BARE", "2026-12-29");
  add(OLD, "SOL-OLD", "2026-05-01");
  for (const [i, id] of [N1, N2, N3, N4, N5, N6, N7, N8].entries()) add(id, `SOL-${i + 1}`, `2026-12-${20 - i}`);
  for (const [key, value] of Object.entries({file_date: "2026-12-30", loaded_at: "2026-12-30T10:20:00Z"})) sqlite.prepare("INSERT INTO load_status (key, value) VALUES (?, ?)").run(key, JSON.stringify(value));
  return asked(sqlite);
}
function asked(sqlite: DatabaseSync) {
  const prepare = (sql: string) => ({bind: (...values: any[]) => ({all: async () => ({results: sqlite.prepare(sql).all(...values) as any[]})})});
  return {sqlite, prepare, batch: async (all: any[]) => Promise.all(all.map(one => one.all()))} as any;
}
/** The archive, with one notice whose attachments are in the index. */
function archive() {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../history-schema.sql", import.meta.url), "utf8"));
  const row: Record<string, string | number> = {notice_id: D, title: "Notice D", solicitation_number: "SOL-D", department: "DEPT OF DEFENSE", posted_date: "2026-10-01", notice_type: "Solicitation", archived_on: "2026-11-15", is_latest: 1};
  for (const {name, needed} of sqlite.prepare("SELECT name, \"notnull\" AS needed FROM pragma_table_info('archived_opportunities')").all() as any[]) if (needed && !(name in row)) row[name] = "x";
  sqlite.prepare(`INSERT INTO archived_opportunities (${Object.keys(row)}) VALUES (${Object.keys(row).map(() => "?")})`).run(...Object.values(row));
  return asked(sqlite);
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

/** search_attachments with these notices under one solicitation number, in the notices and in the index's copy of them. */
type Shared = Record<string, {posted: string; type: string; number?: string; latest?: number}>;
function sharing(shared: Shared) {
  const fields = Object.fromEntries(Object.entries(shared).map(([id, {posted, type, number = "SOL-SHARED", latest = 1}]) =>
    [id, {solicitation_number: number, posted_date: posted, posted_at: `${posted} 10:00:00`, notice_type: type, is_latest: latest}]));
  const [db, history] = [notices(), archive()];
  for (const [id, row] of Object.entries(fields)) {
    for (const [on, table] of [[db, "opportunities"], [history, "archived_opportunities"]]) {
      on.sqlite.prepare(`UPDATE ${table} SET ${Object.keys(row).map(key => `${key} = ?`).join(", ")} WHERE notice_id = ?`).run(...Object.values(row), id);
    }
  }
  // The index's server has the same rows.
  const index = origin({}, Object.fromEntries(Object.keys(shared).map(id => {
    const row = db.sqlite.prepare("SELECT * FROM opportunities WHERE notice_id = ?").get(id) ?? history.sqlite.prepare("SELECT * FROM archived_opportunities WHERE notice_id = ?").get(id);
    return [id, Object.fromEntries(Object.entries(row).filter(([key, value]) => key !== "rowid" && value !== null)) as Record<string, string | number>];
  })));
  return {index, ask: (args: object, {files = bucket(), archived = false, from = index as any} = {}): Promise<any> =>
    searchAttachments(db, {solicitation_number: "SOL-SHARED", ...args} as any, NOW, archived ? history : undefined, undefined, files, from)};
}
const SHARED_NOTE = / notices share this solicitation number; /;

test("a shared solicitation number: an old notice without files does not hide a newer one that has them", async () => {
  // get_opportunity opens the special notice: justifications come after other types there.
  const {ask, index} = sharing({[BARE]: {posted: "2026-11-01", type: "Special Notice"}, [A]: {posted: "2026-12-20", type: "Justification"}});
  const found = await ask({keywords: '"zero trust architecture"'});
  assert.deepEqual([found.total_matches, found.returned, found.next_offset], [1, 1, null]);
  const [notice] = found.results;
  assert.deepEqual([notice.notice_id, notice.notice_type, notice.posted_date, notice.link], [A, "Justification", "2026-12-20", `https://sam.gov/opp/${A}/view`]);
  assert.deepEqual(notice.attachments[0].passages.map(({page}: any) => page), [1, 3]);
  // One notice was searched, so the answer is that notice's own, but for the note on the number.
  const alone = await search({keywords: '"zero trust architecture"', notice_id: A});
  assert.deepEqual(found.notes, ["2 notices share this solicitation number; the 1 with searchable attachment text was searched.", ...alone.notes]);
  assert.deepEqual(notice.attachments, alone.results[0].attachments);
  assert.equal(index.asked.filter(sql => sql.includes("match_spans")).length, 1, "the attachments are searched once, not once for each notice");
  const nothing = await ask({keywords: "hovercraft"});
  assert.deepEqual([nothing.total_matches, nothing.results], [0, []]);
  assert.match(nothing.notes[1], /^Not found in any of this notice's attachments that have text: "hovercraft"\.$/);
});

test("a shared solicitation number: every notice with text is searched, newest first, and the answer says so", async () => {
  const {ask, index} = sharing({[E]: {posted: "2026-10-20", type: "Sources Sought"}, [BARE]: {posted: "2026-11-01", type: "Solicitation"}, [A]: {posted: "2026-12-20", type: "Justification"}});
  const found = await ask({keywords: "insurance hovercraft"});
  assert.deepEqual([found.total_matches, found.returned], [2, 2]);
  assert.deepEqual(found.results.map(({notice_id, notice_type, posted_date}: any) => [notice_id, notice_type, posted_date]), [[A, "Justification", "2026-12-20"], [E, "Sources Sought", "2026-10-20"]]);
  // Both have the same form: each shows it, under its own attachment_index.
  for (const {attachments, words_not_found} of found.results) {
    assert.deepEqual([attachments.length, attachments[0].passages.length > 0, words_not_found], [1, true, ["hovercraft"]]);
  }
  assert.equal(found.notes[0], "3 notices share this solicitation number; the 2 with searchable attachment text were all searched.");
  assert.ok(found.notes.includes(`Not found in any of these notices' attachments that have text: "hovercraft".`));
  const scan = found.notes.find((note: string) => note.includes("scan.pdf"));
  assert.match(scan, new RegExp(`^1 of these notices' \\d+ attachments has no text here, so it was not searched: scan\\.pdf\\. Open it on SAM\\.gov: https://sam\\.gov/opp/${A}/view$`));
  assert.ok(!found.notes.some((note: string) => /this notice|No attachments/.test(note)), JSON.stringify(found.notes));
  assert.equal(index.asked.filter(sql => sql.includes("match_spans")).length, 2, "one search for each word");
  // Words that only one of them has: it alone is a result, and the others are still said to have been searched.
  const one = await ask({keywords: '"zero trust architecture"'});
  assert.deepEqual([one.results.map(({notice_id}: any) => notice_id), one.total_matches], [[A], 1]);
  assert.match(one.notes[0], SHARED_NOTE);
  const none = await ask({keywords: "hovercraft"});
  assert.deepEqual([none.total_matches, none.results], [0, []]);
  assert.match(none.notes[0], SHARED_NOTE);
  const minus = await ask({keywords: "insurance -women"});
  assert.ok(minus.notes.some((note: string) => note.includes("With a solicitation number, a minus leaves out passages, not whole attachments")), JSON.stringify(minus.notes));
});

test("a shared solicitation number: earlier versions are left out, and not counted, unless asked for", async () => {
  const versions = sharing({[A]: {posted: "2026-12-20", type: "Solicitation"}, [E]: {posted: "2026-12-10", type: "Solicitation", latest: 0}});
  const latest = await versions.ask({keywords: "insurance"});
  assert.deepEqual(latest.results.map(({notice_id}: any) => notice_id), [A]);
  assert.ok(!latest.notes.some((note: string) => SHARED_NOTE.test(note)), "one notice, however many versions");
  assert.deepEqual(await versions.ask({keywords: "insurance", include_earlier_versions: false}), latest);
  const all = await versions.ask({keywords: "insurance", include_earlier_versions: true});
  assert.deepEqual(all.results.map(({notice_id, superseded_by_newer_version}: any) => [notice_id, superseded_by_newer_version]), [[A, undefined], [E, true]]);
  assert.match(all.notes[0], /^2 notices share this solicitation number; the 2 with /);
  // Another type of notice under the number is no version of it.
  const mixed = sharing({[A]: {posted: "2026-12-20", type: "Solicitation"}, [E]: {posted: "2026-12-10", type: "Solicitation", latest: 0}, [B]: {posted: "2026-12-28", type: "Justification"}});
  const two = await mixed.ask({keywords: "insurance"}, {archived: true});
  assert.deepEqual(two.results.map(({notice_id}: any) => notice_id), [B, A]);
  assert.match(two.notes[0], /^2 notices share this solicitation number; the 2 with /);
  // A number under which every notice listed is an earlier version still opens the one get_opportunity does.
  assert.deepEqual((await sharing({[E]: {posted: "2026-12-10", type: "Solicitation", latest: 0}}).ask({keywords: "insurance"})).results.map(({notice_id}: any) => notice_id), [E]);
});

test("a shared solicitation number: with text only in earlier versions, the answer says so and how to search them", async () => {
  const none = (found: any) => found.notes.some((note: string) => note.startsWith("No attachments were found"));
  const current: Shared = {[BARE]: {posted: "2026-12-29", type: "Solicitation"}}, award: Shared = {[OLD]: {posted: "2026-12-28", type: "Award Notice"}};
  const [first, second]: Shared[] = [{[A]: {posted: "2026-12-20", type: "Solicitation", latest: 0}}, {[E]: {posted: "2026-12-10", type: "Solicitation", latest: 0}}];
  const cases: [Shared, string][] = [
    [{...current, ...first}, "An earlier version of this notice has attachment text. Set include_earlier_versions to true to search it."],
    [{...current, ...first, ...second}, "Earlier versions of this notice have attachment text. Set include_earlier_versions to true to search them."],
    [{...current, ...award, ...first}, "An earlier version of one of these notices has attachment text. Set include_earlier_versions to true to search it."],
    [{...current, ...award, ...first, ...second}, "Earlier versions of these notices have attachment text. Set include_earlier_versions to true to search them."],
  ];
  for (const [shared, note] of cases) {
    const {ask, index} = sharing(shared);
    for (const archived of [false, true]) {
      index.asked.length = 0;
      const found = await ask({keywords: "insurance"}, {archived});
      assert.deepEqual([found.total_matches, found.results, found.notes[0], none(found)], [0, [], note, false]);
      assert.equal(index.asked.length, 5, "one request: the four of any search, and the notices");
    }
    const all = await ask({keywords: "insurance", include_earlier_versions: true});
    assert.ok(all.total_matches > 0 && !all.notes.some((said: string) => said.includes("include_earlier_versions")));
  }
  // An archived earlier version counts, and one without text is not mentioned.
  const old = sharing({...current, [D]: {posted: "2026-10-01", type: "Solicitation", latest: 0}});
  assert.equal((await old.ask({keywords: "quantum"}, {archived: true})).notes[0], cases[0][1]);
  const bare = await sharing({...current, [OLD]: {posted: "2026-12-01", type: "Solicitation", latest: 0}}).ask({keywords: "insurance"});
  assert.ok(none(bare) && !bare.notes.some((note: string) => note.includes("include_earlier_versions")));
  // A current notice too old for the index does not turn it into an error.
  assert.equal((await sharing({[BARE]: {posted: "2026-08-01", type: "Solicitation"}, ...first}).ask({keywords: "insurance"})).notes[0], cases[0][1]);
});

test("a shared solicitation number: text only an earlier version has is mentioned beside current notices that were searched", async () => {
  const hints = (found: any) => found.notes.filter((note: string) => note.includes("include_earlier_versions"));
  const older: Shared = {[A]: {posted: "2026-12-10", type: "Solicitation", latest: 0}};
  const beside = [
    [{[B]: {posted: "2026-12-28", type: "Solicitation"}, ...older}, "An earlier version of this notice has attachment text. Set include_earlier_versions to true to search it."],
    [{[BARE]: {posted: "2026-12-28", type: "Solicitation"}, [E]: {posted: "2026-11-01", type: "Presolicitation"}, ...older}, "An earlier version of one of these notices has attachment text. Set include_earlier_versions to true to search it."],
    [{[B]: {posted: "2026-12-28", type: "Solicitation"}, [E]: {posted: "2026-11-01", type: "Presolicitation"}, ...older}, "An earlier version of one of these notices has attachment text. Set include_earlier_versions to true to search it."],
  ] as [Shared, string][];
  for (const [shared, note] of beside) {
    const {ask, index} = sharing(shared);
    const found = await ask({keywords: '"zero trust architecture"'});
    assert.deepEqual([found.total_matches, hints(found)], [0, [note]]);
    assert.equal(index.asked.length, 5, "one request");
    assert.deepEqual(hints(await ask({keywords: '"zero trust architecture"', include_earlier_versions: true})), []);
  }
  // B's only text is one of A's: nothing in it was left unsearched.
  assert.deepEqual(hints(await sharing({[A]: {posted: "2026-12-20", type: "Solicitation"}, [B]: {posted: "2026-12-10", type: "Solicitation", latest: 0}}).ask({keywords: "insurance"})), []);
});

test("versions posted in the same second: a solicitation number searches both, whichever has the files", async () => {
  // 36C25926Q0880: a presolicitation with a file, the solicitation labeled latest with none, and its twin with them all.
  const posted = "2026-12-20", type = "Solicitation";
  const {ask, index} = sharing({[E]: {posted: "2026-12-01", type: "Presolicitation"}, [BARE]: {posted, type}, [A]: {posted, type, latest: 0}});
  for (const archived of [false, true]) {
    index.asked.length = 0;
    const found = await ask({keywords: '"zero trust architecture"'}, {archived});
    assert.deepEqual([found.total_matches, found.results.map(({notice_id, superseded_by_newer_version}: any) => [notice_id, superseded_by_newer_version])], [1, [[A, undefined]]]);
    assert.equal(found.notes[0], "3 notices share this solicitation number; the 2 with searchable attachment text were all searched.");
    assert.ok(!found.notes.some((note: string) => /include_earlier_versions|newer version|No attachments/.test(note)), JSON.stringify(found.notes));
    assert.equal(index.asked.length, 6, "one request, and the text of what was found");
  }
  // The twin alone has text.
  const alone = await sharing({[BARE]: {posted, type}, [A]: {posted, type, latest: 0}}).ask({keywords: '"zero trust architecture"'});
  assert.deepEqual([alone.results[0].notice_id, alone.results[0].superseded_by_newer_version], [A, undefined]);
  assert.equal(alone.notes[0], "2 notices share this solicitation number; the 1 with searchable attachment text was searched.");
  assert.ok(!alone.notes.some((note: string) => note.includes("newer version")));
  // An archived twin of an active notice, as get_opportunity has it.
  const old = await sharing({[BARE]: {posted: "2026-10-01", type}, [D]: {posted: "2026-10-01", type, latest: 0}}).ask({keywords: "quantum"}, {archived: true});
  assert.deepEqual(old.results.map(({notice_id}: any) => notice_id), [D]);
});

test("versions posted in the same second: with text in both, each is a result and a file they share is searched once", async () => {
  const posted = "2026-12-20", type = "Solicitation";
  const {ask, index} = sharing({[A]: {posted, type}, [E]: {posted, type, latest: 0}});
  const found = await ask({keywords: "insurance"});
  assert.deepEqual([found.total_matches, found.results.map(({notice_id}: any) => notice_id)], [2, [A, E]]);
  assert.equal(found.notes[0], "2 notices share this solicitation number; the 2 with searchable attachment text were all searched.");
  assert.equal(index.asked.filter(sql => sql.includes("match_spans")).length, 1);
  // Each count is the notice's own, as by its notice_id.
  for (const {notice_id, attachments} of found.results) {
    const [own] = (await ask({keywords: "insurance", solicitation_number: undefined, notice_id})).results;
    assert.deepEqual(attachments.map(({passages_found, matches_by_word}: any) => [passages_found, matches_by_word]), own.attachments.map(({passages_found, matches_by_word}: any) => [passages_found, matches_by_word]));
  }
});

test("versions posted in the same second: a notice_id searches that one, and names the other when it has text", async () => {
  const posted = "2026-12-20", type = "Solicitation";
  const {ask, index} = sharing({[E]: {posted: "2026-12-01", type: "Presolicitation"}, [BARE]: {posted, type}, [A]: {posted, type, latest: 0}});
  const by = (notice_id: string, on = ask) => on({keywords: '"zero trust architecture"', solicitation_number: undefined, notice_id});
  const twin = (id: string) => `Another version of this notice (${id}) was posted in the same second (2026-12-20T10:00:00-05:00) and has searchable attachment text; SAM.gov's file does not say which one is newer, so search it too, by its notice_id.`;
  const labeled = await by(BARE);
  assert.deepEqual([labeled.total_matches, labeled.notes[0]], [0, twin(A)]);
  assert.match(labeled.notes[1], /^No attachments were found for this notice\./);
  assert.equal(index.asked.length, 5, "one request");
  // The twin: found, and not called superseded. The other has no text, so what is said is get_opportunity's own sentence.
  const other = await by(A);
  assert.deepEqual([other.results[0].notice_id, other.results[0].superseded_by_newer_version], [A, undefined]);
  assert.deepEqual(other.notes.filter((note: string) => /same second|newer version/.test(note)), [`Another version of this notice (${BARE}) was posted in the same second (2026-12-20T10:00:00-05:00) and is labeled the latest version, but SAM.gov's file does not say which one is newer; this one may be the current version. Compare both on SAM.gov.`]);
  assert.ok(!(await by(E)).notes.some((note: string) => note.includes("same second")));
  // Both have text: each names the other.
  const both = sharing({[A]: {posted, type}, [E]: {posted, type, latest: 0}}).ask;
  for (const [id, its] of [[A, E], [E, A]]) assert.deepEqual((await by(id, both)).notes.filter((note: string) => /same second|newer version/.test(note)), [twin(its)]);
});

test("versions posted in the same second: the query's rule is get_opportunity's", () => {
  const db = new DatabaseSync(":memory:");
  const base = {notice_id: "a", solicitation_number: "S-1", posted_at: "2026-12-20 10:00:00", notice_type: "Solicitation", award_number: null, awardee: null};
  const award = {...base, notice_type: "Award Notice", award_number: "W1", awardee: "ACME"};
  const pairs: [object, object][] = [
    [base, base], [base, {...base, solicitation_number: "s-1"}], [base, {...base, posted_at: "2026-12-20 10:00:01"}], [base, {...base, notice_type: "Presolicitation"}],
    [base, {...base, award_number: "W1"}], [{...base, posted_at: null}, {...base, posted_at: null}], [{...base, posted_at: ""}, {...base, posted_at: ""}],
    [award, award], [award, {...award, award_number: "W2"}], [award, {...award, awardee: null}], [{...award, awardee: null}, {...award, awardee: null}],
  ];
  for (const [one, other] of pairs) {
    const row = (of: object) => `(SELECT ${Object.entries(of).map(([key, value]) => `${value === null ? "NULL" : `'${value}'`} AS ${key}`).join(", ")})`;
    const {same} = db.prepare(`SELECT coalesce(${sameSecondKey("o")} = ${sameSecondKey("t")}, 0) AS same FROM ${row(one)} o, ${row(other)} t`).get() as any;
    assert.equal(Boolean(same), sameSecondVersions(one, [{...other, notice_id: "b"}]).length === 1, JSON.stringify([one, other]));
  }
});

test("a shared solicitation number: with no attachments under it, the answer names the newest notice", async () => {
  const {ask} = sharing({[OLD]: {posted: "2026-05-01", type: "Solicitation"}, [BARE]: {posted: "2026-12-29", type: "Award Notice"}});
  const found = await ask({keywords: "insurance"});
  assert.deepEqual([found.total_matches, found.results], [0, []]);
  assert.equal(found.notes[0], `No attachments were found for this notice. It may have none, be newly posted, or have them on another site or behind a sign-in: see its SAM.gov page: https://sam.gov/opp/${BARE}/view`);
  assert.ok(!found.notes.some((note: string) => SHARED_NOTE.test(note)));
});

test("a solicitation number only one notice has is answered as its notice_id is", async () => {
  const {ask} = sharing({[A]: {posted: "2026-12-20", type: "Solicitation"}});
  for (const keywords of ['"zero trust architecture" hovercraft', "insurance -women", "hovercraft"]) {
    assert.deepEqual(await ask({keywords}), await ask({keywords, solicitation_number: undefined, notice_id: A}), keywords);
  }
});

test("a shared solicitation number: other spellings and archived notices count, and each notice once", async () => {
  const {ask} = sharing({[A]: {posted: "2026-12-20", type: "Solicitation", number: "W9124M-27-Q-A007"}, [E]: {posted: "2026-12-10", type: "Special Notice", number: "w9124m27qa007"}});
  for (const solicitation_number of ["W9124M27QA007", "W9124M-27-Q-A007"]) assert.equal((await ask({keywords: "insurance", solicitation_number})).total_matches, 2, solicitation_number);
  const old = sharing({[A]: {posted: "2026-12-20", type: "Award Notice"}, [D]: {posted: "2026-10-01", type: "Solicitation"}});
  const found = await old.ask({keywords: '"zero trust architecture"'}, {archived: true});
  assert.deepEqual(found.results.map(({notice_id, archived}: any) => [notice_id, archived]), [[A, undefined], [D, true]]);
  assert.match(found.notes[0], /^2 notices share this solicitation number; the 2 with /);
  assert.equal(found.source, (await old.ask({keywords: "quantum", solicitation_number: undefined, notice_id: D}, {archived: true})).source);
  // C is in both lists of the index's copy, as on the day a notice is archived.
  const both = sharing({[C]: {posted: "2026-12-01", type: "Solicitation"}, [A]: {posted: "2026-12-20", type: "Award Notice"}});
  const twice = await both.ask({keywords: "offerors contractor", max_passages: 1}, {archived: true});
  assert.deepEqual(twice.results.map(({notice_id}: any) => notice_id), [A, C]);
  assert.match(twice.notes[0], /^2 notices share /);
});

test("a shared solicitation number: when the index or any of the files cannot be read, the answer gives no count", async () => {
  const {ask} = sharing({[A]: {posted: "2026-12-20", type: "Solicitation"}, [E]: {posted: "2026-12-10", type: "Award Notice"}});
  const broken = {get: async (key: string) => {if (key.includes(E)) throw new Error("no file"); return bucket().get(key);}} as any;
  for (const how of [{from: down}, {files: broken}]) {
    const found = await ask({keywords: "insurance"}, how);
    assert.deepEqual([found.total_matches, found.searched, found.incomplete, found.results], [null, false, true, []]);
    assert.ok(found.notes.includes(ATTACHMENT_SEARCH_UNAVAILABLE));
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
    [{keywords: "-insurance", notice_id: A}, /^keywords only says what to leave out\./],
    [{keywords: "a1 a2 a3 a4 a5 a6 a7 a8 a9 b1 b2", notice_id: A}, /^keywords has 11 words and phrases\. Use at most 10 in a call\.$/],
    [{keywords: "a1 a2 a3 a4 a5 a6 a7 a8 a9 b1 b2"}, /^keywords has 11 words and phrases\. Use at most 10 in a call\.$/],
    [{keywords: "insurance", notice_id: "f".repeat(32)}, /^No notice with ID f{32} is in SAM\.gov's public daily file of 2026-12-30\./],
    [{keywords: "insurance", solicitation_number: "NOPE-1"}, /^No notice with solicitation number "NOPE-1" is in/],
    [{keywords: "insurance", notice_id: OLD}, /^The text of attachments covers active notices in a rolling 90-day window, and this one was posted on 2026-05-01\./],
    [{keywords: "insurance", notice_id: A, max_passages: 101}, /max_passages/],
    [{keywords: "insurance", sort: "newest"}, /^Unknown argument: sort\./],
    [{keywords: "insurance", notice_id: A, offset: 10}, /^offset must be 0 with notice_id: there is only one notice to list\./],
    [{keywords: "insurance", solicitation_number: "SOL-B", agency: "Army", naics_codes: ["541"]}, /^Leave out naics_codes and agency with solicitation_number: only the attachments of notices with that number are searched\.$/],
    [{keywords: "insurance", notice_id: B, agency: "Army"}, /^Leave out agency with notice_id: only that notice's attachments are searched\.$/],
    [{keywords: "insurance", solicitation_number: "SOL-B", offset: 10}, /^offset must be 0 with solicitation_number: its notices are all listed at once\./],
    [{keywords: "insurance", max_passages: 5}, /^max_passages requires notice_id or solicitation_number\.$/],
    [{keywords: "insurance", limit: 51}, /^limit must be a whole number from 1 to 50\.$/],
    [{keywords: "insurance", naics_codes: ["x"]}, /naics_codes/],
    [{keywords: "insurance", office_state: "ZZ"}, /^office_state "ZZ" is not a US state/],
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
  assert.deepEqual([available, notices_with_text, files_with_text], [true, 21, 30]);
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

const shown = ({results}: any) => results.map(({notice_id}: any) => notice_id);
const says = (found: any, start: string) => found.notes.some((note: string) => note.startsWith(start)) || assert.fail(`${start}: ${JSON.stringify(found.notes)}`);
const across = (args: object, index: any = origin(), history: any = archive()): Promise<any> => searchAttachments(notices(), args as any, NOW, history, undefined, undefined, index);

test("across notices: each result is a notice as search_opportunities gives it, with its attachments, page and place", async () => {
  const found = await across({keywords: '"zero trust architecture"'});
  assert.deepEqual([found.total_matches, found.returned, found.next_offset, found.order, found.apart_left_out, found.data_as_of], [1, 1, null, "best", 0, "2026-12-30"]);
  assert.equal(typeof found.attachments_updated_at, "string");
  const [notice] = found.results;
  assert.deepEqual([notice.notice_id, notice.title, notice.solicitation_number, notice.naics_code, notice.link], [A, "Notice W9124M-27-Q-A007", "W9124M-27-Q-A007", "541512", `https://sam.gov/opp/${A}/view`]);
  assert.deepEqual([notice.matching_attachments, notice.same_wording, "repeat" in notice, "words_on_different_pages" in notice], [1, 0, false, false]);
  const [file] = notice.attachments;
  assert.deepEqual([file.attachment_index, file.filename, file.pages_found], [0, "sow.pdf", 2]);
  assert.ok([1, 3].includes(file.page) && Number.isInteger(file.match_offset) && /zero.trust/.test(file.snippet));
  says(found, "Notices whose response deadline has passed");
  says(found, "Only the text of attachments is searched here");
});

test("across notices: a notice whose deadline is before its posted date is left out by default unless the year looks mistyped", async () => {
  const db = notices(), index = origin();
  // B was posted 2026-12-28, after its deadline.
  const due = (id: string, day: string) => {
    for (const {sqlite} of [db, index])
      sqlite.prepare("UPDATE opportunities SET response_deadline = ?, response_deadline_utc = ? WHERE notice_id = ?").run(`${day}T14:00:00-05:00`, `${day}T19:00:00Z`, id);
  };
  due(A, "2027-01-15"); due(B, "2026-12-20"); due(E, "2027-01-15");
  const ask = async (args: object) => shown(await searchAttachments(db, {keywords: "insurance", ...args} as any, NOW, undefined, undefined, undefined, index as any));
  assert.deepEqual(await ask({}), [A, E]);
  assert.deepEqual(await ask({deadline_to: "2027-01-31"}), [A, E]);
  assert.deepEqual(await ask({include_past_deadlines: true}), [B, A, E]);
  // A year on, January 12 is still ahead: the year is likely mistyped.
  due(B, "2026-01-12");
  assert.deepEqual((await ask({})).sort(), [A, B, E].sort());
  assert.deepEqual(await ask({deadline_to: "2027-01-31"}), [A, E]);
});

test("across notices: the filters, and what clients send for one left alone", async () => {
  assert.deepEqual(shown(await across({keywords: "drone", naics_codes: ["112"]})), [N2]);
  assert.deepEqual(shown(await across({keywords: "insurance", posted_from: "2026-12-15"})), [B, A]);
  assert.deepEqual(shown(await across({keywords: "insurance", notice_id: "", solicitation_number: null, agency: "", naics_codes: [], max_passages: 20, limit: 10, offset: 0, include_archived: false})), [B, A, E]);
  // A word finds only itself here; its plural too in one notice.
  assert.equal((await across({keywords: "concern"})).total_matches, 0);
  const small = await across({keywords: "the insurance"});
  assert.equal(small.total_matches, 3);
  says(small, 'Not required in keywords: "the".');
  assert.equal((await search({keywords: "insurance", notice_id: B, limit: 10, offset: 0, agency: "", include_archived: true, include_past_deadlines: true})).total_matches, 1);
});

test("across notices: archived ones when asked for, marked as such", async () => {
  const keywords = '"zero trust architecture"';
  assert.deepEqual(shown(await across({keywords})), [A]);
  const both = await across({keywords, include_archived: true});
  assert.deepEqual(both.results.map(({notice_id, archived, archived_on}: any) => [notice_id, archived, archived_on]).sort(), [[A, undefined, undefined], [D, true, "2026-11-15"]]);
  const without = await across({keywords, include_archived: true}, origin(), null);
  assert.deepEqual(shown(without), [A]);
  says(without, "Archived notice history is not configured");
});

test("across notices: pages of results, and what comes last", async () => {
  const [first, last, past] = await Promise.all([0, 2, 9].map(offset => across({keywords: "insurance", limit: 1, offset})));
  assert.deepEqual([shown(first), first.total_matches, first.next_offset, "repeat" in first.results[0]], [[B], 3, 1, false]);
  says(first, "Showing 1 through 1 of 3; call again with offset=1 for more.");
  says(first, "2 notices match only in the same words or files as ones listed before them, such as a standard clause or form; they come last, each marked repeat.");
  assert.deepEqual([shown(last), last.next_offset, last.results[0].repeat], [[E], null, true]);
  assert.deepEqual([past.results, past.total_matches, past.next_offset], [[], 3, null]);
  says(past, "offset 9 is past the last of 3 matches.");
});

test("what the reader says of a scanned page is not searched, and is still said of its passages", async () => {
  assert.equal(shownText(SCANNED, 0).split(IMAGE_PAGE_TEXT).length, 4);  // get_opportunity shows it on each page
  const phrase = '"Check figures against the original file"';
  assert.deepEqual((await across({keywords: phrase})).results, []);
  const none = await search({keywords: "image figures", notice_id: SCANNED});
  assert.deepEqual([none.total_matches, none.results], [0, []]);
  says(none, `Not found in any of this notice's attachments that have text: "image", "figures".`);

  // A word to leave out that only the note has leaves out nothing.
  assert.deepEqual(shown(await across({keywords: "36C24E-26-AP-0462 -image"})), [SCANNED]);
  const kept = (await search({keywords: "36C24E-26-AP-0462 -image", notice_id: SCANNED})).results[0].attachments[0];
  assert.deepEqual([kept.passages_found, "passages_left_out" in kept], [1, false]);

  const [notice] = (await search({keywords: "engineer image", notice_id: SCANNED})).results;
  assert.deepEqual([notice.words_not_found, notice.attachments[0].matches_by_word], [["image"], {engineer: 1, image: 0}]);
  const [passage, ...more] = notice.attachments[0].passages;
  assert.deepEqual([more, passage.page, passage.notes, passage.snippet], [[], 2, [IMAGE_PAGE_TEXT], "The boiler \u{1f600} is inspected by the plant engineer."]);
  assert.ok(shownText(SCANNED, 0).slice(passage.match_offset).startsWith(passage.snippet));
  const [file] = (await across({keywords: "engineer"})).results[0].attachments;
  assert.deepEqual([file.page, file.match_offset, file.snippet], [2, passage.match_offset, passage.snippet]);
});

test("across notices: with nothing found, the answer says why", async () => {
  says(await across({keywords: "hovercraft insurance"}), "Nothing matched: every word in keywords is required, all in one attachment.");
  const filtered = await across({keywords: "insurance", naics_codes: ["111"]});
  assert.deepEqual([filtered.total_matches, filtered.results], [0, []]);
  says(filtered, "The keywords match attachments, but the other filters, or what is left out by default, leave out every notice that has them. Change or remove a filter, or set include_past_deadlines, include_archived or include_earlier_versions to true, rather than change the keywords.");
  says(await across({keywords: "insurance", naics_codes: ["111"], include_archived: true, include_earlier_versions: true}), "The keywords match attachments, but the other filters leave out every notice that has them. Change or remove a filter rather than the keywords.");
  says(await across({keywords: "insurance", posted_to: "2026-09-01"}), "Attachments are read for notices in a rolling 90-day window, so notices posted before 2026-10-01 are not in these results.");
  assert.ok(!(await across({keywords: "insurance", posted_from: "2026-12-01"})).notes.some((note: string) => note.includes("90-day")));
  const apart = await across({keywords: "quantum submarine"});
  assert.deepEqual([apart.total_matches, apart.apart_left_out], [0, 1]);
  says(apart, "1 notice has every word in one attachment but never on the same page or part of it, so it is neither listed nor counted.");
  assert.ok(!apart.notes.some((note: string) => note.startsWith("Nothing matched")));
  const titled = await across({keywords: "quantum submarine"}, origin({[C]: "Submarines"}));
  assert.deepEqual([shown(titled), titled.results[0].words_on_different_pages, "same_wording" in titled.results[0]], [[C], true, false]);
});

test("across notices: a search that takes too long says what to do, and one that cannot be made says so; neither gives a count", async () => {
  const off = {prepare: down.prepare, batch: async () => {throw new HistoryOriginError("history_origin", "refused");}};
  for (const [index, note] of [[down, ATTACHMENT_SEARCH_TOO_LONG], [off, ATTACHMENT_SEARCH_UNAVAILABLE], [null, ATTACHMENT_SEARCH_UNAVAILABLE]]) {
    boxHealth.downUntil = 0;
    const found = await across({keywords: "insurance", include_archived: true}, index);
    assert.deepEqual([found.total_matches, found.returned, found.searched, found.incomplete, found.results, found.data_as_of], [null, 0, false, true, [], "2026-12-30"]);
    says(found, note);
  }
});

test("across notices: a notice gone from the daily file since is not listed", async () => {
  const db = notices();
  db.batch = async (all: any[]) => (await Promise.all(all.map(one => one.all()))).map(({results}: any) => ({results: results.filter(({notice_id}: any) => notice_id !== B)}));
  const found: any = await searchAttachments(db, {keywords: "insurance"}, NOW, undefined, undefined, undefined, origin());
  assert.deepEqual([shown(found), found.returned, found.total_matches], [[A, E], 2, 3]);
});

test("across notices, through the server: an answer is kept for a few minutes at most, by the clock its deadlines are read by, and a failed search not at all", async t => {
  t.mock.timers.enable({apis: ["Date"], now: new Date("2026-12-30T12:01:00Z")});
  const index = origin(), db = notices(), kept = new Map<string, string>();
  let up = false;
  const env: any = {
    DB: db, ENTITY_DB: db, ATTACHMENTS_R2: bucket(), NOTICES_ORIGIN: "on", HISTORY_ORIGIN_URL: "https://origin.test", ORIGIN_SECRET: "s", RELEASE_SHA: "r1",
    ANSWER_CACHE: {match: async (key: Request) => (kept.has(key.url) ? new Response(kept.get(key.url)) : undefined), put: async (key: Request, answer: Response) => {kept.set(key.url, await answer.text());}},
    NOTICES_ORIGIN_FETCH: async (_: any, {headers, body}: any) => {
      if (!body) return new Response(null, {status: 404});  // the files themselves
      const from = headers["X-Database"] === "attachments-index" ? index : db;
      if (from === index && !up) return Response.json({error: "Query timed out."}, {status: 504});
      const {batch, sql, params} = JSON.parse(body);
      return Response.json(batch ? {batch: await from.batch!(batch.map((one: any) => from.prepare(one.sql).bind(...one.params)))} : await from.prepare(sql).bind(...params).all());
    },
  };
  const ask = async (args: object) => {
    const trace: any = {};
    const answer: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_attachments", arguments: args}}, env, trace);
    assert.notEqual(answer.result.isError, true, JSON.stringify(answer));
    return [trace.cache, answer.result.structuredContent.total_matches];
  };
  assert.deepEqual([await ask({keywords: "insurance"}), kept.size], [["miss", null], 0]);
  up = true;
  assert.deepEqual([await ask({keywords: "insurance"}), await ask({keywords: "insurance"}), await ask({keywords: "insurance", limit: 1})], [["miss", 3], ["hit", 3], ["miss", 3]]);
  t.mock.timers.tick(5 * 60_000);
  assert.deepEqual(await ask({keywords: "insurance"}), ["miss", 3]);
});

test("symbols: those matched change the answer, and those ignored are said", async () => {
  const noted = (found: any, start: RegExp) => found.notes.filter((note: string) => start.test(note));
  const signs = await search({keywords: '"C++" C#'});
  assert.equal(signs.total_matches, 1);
  assert.deepEqual(noted(signs, /ignored|Only [\d,]+ of/), []);
  const said = '\u00a7 was ignored in "\u00a7508": the only symbols matched are +, #, %, $, & and @, and a dot in front of a word.';
  assert.deepEqual(noted(await search({keywords: "\u00a7508"}), /ignored/), [said]);
  assert.deepEqual(noted(await search({keywords: "\u00a7508", notice_id: A}), /ignored/), [said]);
  assert.deepEqual(noted(await search({keywords: "insurance -50%"}), /was read as/), ['"-50%" was read as "50%", a number to look for; write NOT 50% to leave it out.']);
  assert.deepEqual(noted(await search({keywords: "insurance -$50"}), /was read as/), ['"-$50" was read as "$50", a number to look for; write NOT $50 to leave it out.']);
  // More pages than are read for a symbol.
  const index = origin(), prepare = index.prepare;
  const fewer = (sql: string) => ({bind: (...values: any[]) => {const bound: any = prepare(sql).bind(...values); return {all: async () => {
    const {results} = await bound.all();
    return {results: results.map((row: any) => (row.looked_at ? {...row, looked_at: "[392075,200000,1]"} : row))};
  }};}});
  const cut = {...index, prepare: fewer} as any;
  const end = "Add a filter or another word to have more of them read.";
  assert.deepEqual(noted(await search({keywords: "C++"}, {index: cut}), /^Only [\d,]+ of/), [`Only 200,000 of the 392,075 attachment pages that could have "C++" were read for it, those of the newest notices, so some notices may be missing. ${end}`]);
  assert.deepEqual(noted(await search({keywords: "lathe -C++"}, {index: cut}), /^Only [\d,]+ of/), [`Only 200,000 of the 392,075 attachment pages that could have "C++" were read for it, those of the newest notices, so some notices listed may have it. ${end}`]);
});

/** A notice of its own whose stored files are these, in the index as the job puts them there. */
const EXTRA = "ef".repeat(16);
function extra(files: {filename: string; text: string; passages: {page?: number; at: number; text: string}[]; status?: string; chars?: number}[]) {
  const texts = files.map(({text}) => text);
  const index = origin({}, {}, {file: indexWith(EXTRA, files.map(({filename, text, passages, chars = text.length}, i) => (texts.indexOf(text) < i ? {filename, chars, same: texts.indexOf(text)} : {filename, chars, passages})))});
  const db = notices();
  db.sqlite.prepare("UPDATE opportunities SET notice_id = ? WHERE notice_id = ?").run(EXTRA, BARE);
  const bundle = {notice_id: EXTRA, files: files.map(({filename, text, status = "ok"}) => ({filename, text, status, extractor_version: 2, text_rev: 1}))};
  return {bundle, ask: (args: object): Promise<any> => searchAttachments(db, {notice_id: EXTRA, ...args} as any, NOW, undefined, undefined, bucket({[EXTRA]: bundle}), index)};
}

test("after a page that is not shown, match_offset is still where get_opportunity has the words", async () => {
  const codes = "\u0001\u0002\u0003\u0004 ".repeat(200).trim(), viewer = "To view the full contents of this document, you need a later version of the PDF viewer.";
  const pages = ["Cover page", codes, "The boiler is inspected \u0003\nby the plant engineer.", viewer, "Payment is monthly."];
  const text = pages.map((page, i) => `--- Page ${i + 1} ---\n${page}`).join("\n\n").replace(/ +\n/g, "\n");
  const places = pages.map((page, i) => ({page: i + 1, at: text.indexOf(page), text: page}));
  const {ask, bundle} = extra([{filename: "specs.pdf", text, passages: places}]);
  assert.ok(cleanAttachmentText(text).length !== text.length);
  const [file] = (await ask({keywords: "boiler engineer monthly viewer"})).results[0].attachments;
  assert.equal(file.chars, cleanAttachmentText(text).length);
  const read = (offset: number) => extractAttachmentFileSlice(bundle as any, {index: 0}, {offset, maxChars: 200})!.text;
  assert.deepEqual(file.passages.map(({page}: any) => page), [3, 4, 5]);
  const [boiler, hidden, payment] = file.passages.map(({match_offset}: any) => read(match_offset));
  assert.ok(boiler.startsWith("The boiler is inspected"));
  assert.ok(payment.startsWith("Payment is monthly."));
  // What is on a page that is not shown leads to the note in its place.
  assert.ok(hidden.startsWith(`--- Page 4 ---\n${VIEWER_PLACEHOLDER_PAGE_TEXT}`));
  const after = text.indexOf("engineer");
  assert.ok(read(shownPlaces(bundle as any, 0, text.length, [after])[0]).startsWith("engineer."));
  assert.ok(read(shownPlaces(bundle as any, 0, text.length, [text.indexOf(codes) + 9])[0]).startsWith(`--- Page 2 ---\n${UNREADABLE_PAGE_TEXT}`));
  // An index of another text than the file's: its places stay.
  assert.deepEqual(shownPlaces(bundle as any, 0, text.length + 7, [after]), [after]);
});

test("a workbook cut short says so when a word is not found, and not when all are", async () => {
  const text = `=== Sheet: Calls ===\n${Array.from({length: 500}, (_, i) => `call ${i + 1} | pump`).join("\n")}\n... [truncated >500 rows]`;
  const {ask} = extra([{filename: "calls.xlsx", text, passages: [{at: 11, text: "Calls    \ncall 1 | pump"}]}, {filename: "notes.txt", text: "valve", passages: [{at: 0, text: "valve"}]}]);
  const note = `1 of this notice's 2 attachments was too long to be read whole, so part of it was not searched: calls.xlsx. Open it on its SAM.gov page: https://sam.gov/opp/${EXTRA}/view`;
  const none = await ask({keywords: "23010978"});
  assert.deepEqual([none.total_matches, none.notes[0], none.notes[1]], [0, `Not found in any of this notice's attachments that have text: "23010978".`, note]);
  assert.ok((await ask({keywords: "valve 23010978"})).notes.includes(note));
  const found = await ask({keywords: "valve pump"});
  assert.ok(!found.notes.some((note: string) => note.includes("too long")));
  assert.ok(found.results[0].attachments[0].notes.some((note: string) => note.startsWith("[This file is too long to be read whole. Left out: rows after 500 on sheet Calls.")));
});

test("files with the same text as another one are named, found or not", async () => {
  const file = (filename: string, text: string) => ({filename, text, passages: [{at: 0, text}]});
  const {ask} = extra([file("a.txt", "valve"), file("b.txt", "pump"), file("copy of a.txt", "valve"), file("b.txt", "pump")]);
  const note = "2 of this notice's 4 attachments have the same text as another one, so that text was searched once: attachment_index 2 (same as 0) and 3 (same as 1).";
  for (const keywords of ["valve", "hovercraft"]) assert.ok((await ask({keywords})).notes.includes(note), keywords);
  const one = extra([file("a.txt", "valve"), file("c.txt", "valve")]);
  assert.ok((await one.ask({keywords: "valve"})).notes.includes("1 of this notice's 2 attachments has the same text as another one, so that text was searched once: attachment_index 1 (same as 0)."));
});

test("across notices: OR between the words is said to be ignored; in one notice it does what it says", async () => {
  const said = (found: any) => found.notes.filter((note: string) => note.startsWith("OR was ignored"));
  const note = "OR was ignored: every word in keywords is required. To find notices with any one of the words, search for each in a call of its own.";
  assert.deepEqual(said(await across({keywords: "insurance OR hovercraft"})), [note]);
  assert.deepEqual(said(await across({keywords: '"zero trust" OR "small business"'})), [note]);
  for (const keywords of ["insurance hovercraft", '"insurance OR hovercraft"', "insurance or hovercraft", "ORDER"]) assert.deepEqual(said(await across({keywords})), [], keywords);
  const inside = await search({keywords: "insurance OR hovercraft", notice_id: A});
  assert.deepEqual([said(inside), inside.total_matches], [[], 1]);
});

test("across notices: when the filters leave out all that has the words, the advice is true of words on different pages too", async () => {
  const apart = await across({keywords: "computing hulls", naics_codes: ["111"]});
  assert.equal(apart.total_matches, 0);
  says(apart, "The other filters, or what is left out by default, leave out every notice with an attachment that has every word, and in those attachments the words are never all on the same page or part of it. Try fewer words.");
  assert.ok(!apart.notes.some((note: string) => note.startsWith("The keywords match")));
  says(await across({keywords: "C++ lathe", naics_codes: ["111"], include_archived: true, include_earlier_versions: true}), "The other filters leave out every notice with an attachment that has every word, and in those attachments the words may not be all on the same page or part of it. Try fewer words, or change or remove a filter.");
  says(await across({keywords: "C++", naics_codes: ["111"]}), "The keywords match attachments, but the other filters");
});

test("a solicitation number typed without an ending such as _1 searches the notices that have one too", async () => {
  const [base, next] = ["36C24626B0041", "36C24626B0041_1"];
  const both = sharing({[BARE]: {posted: "2026-10-23", type: "Presolicitation", number: base}, [A]: {posted: "2026-12-18", type: "Solicitation", number: next}});
  for (const solicitation_number of [base, "36C246-26-B-0041", base.toLowerCase()]) {
    const found = await both.ask({keywords: '"zero trust architecture"', solicitation_number});
    assert.deepEqual([found.results.map(({notice_id}: any) => notice_id), found.notes[0]], [[A], "2 notices share this solicitation number, counting those with an ending such as _1; the 1 with searchable attachment text was searched."], solicitation_number);
  }
  // Typed with its ending, only that one.
  const exact = await both.ask({keywords: '"zero trust architecture"', solicitation_number: next});
  assert.deepEqual([exact.total_matches, exact.notes.some((note: string) => SHARED_NOTE.test(note))], [1, false]);
  // Both have text.
  const two = sharing({[E]: {posted: "2026-10-23", type: "Presolicitation", number: base}, [A]: {posted: "2026-12-18", type: "Solicitation", number: "36C24626B0041_0002"}});
  assert.deepEqual((await two.ask({keywords: "insurance", solicitation_number: base})).results.map(({notice_id}: any) => notice_id), [A, E]);
  // Posted only with an ending.
  const only = sharing({[A]: {posted: "2026-12-18", type: "Solicitation", number: next}});
  const found = await only.ask({keywords: "insurance", solicitation_number: base});
  assert.deepEqual([found.results.map(({notice_id}: any) => notice_id), found.data_as_of], [[A], "2026-12-30"]);
  await assert.rejects(only.ask({keywords: "insurance", solicitation_number: "36C24626B0042"}), /No notice with solicitation number "36C24626B0042"/);
  // A short number or a name is no such number.
  const short = sharing({[A]: {posted: "2026-12-18", type: "Solicitation", number: "27_01"}});
  await assert.rejects(short.ask({keywords: "insurance", solicitation_number: "27"}), /No notice with/);
});
