// fixtures/attachment-index/index.sqlite is made by the job's own code from bundles.json there
// (tests/test_sam_attachments_index.py, which also checks that it is what that code makes).
import assert from "node:assert/strict";
import {DatabaseSync} from "node:sqlite";
import {beforeEach, test} from "node:test";
import {deflateSync} from "node:zlib";
import {acrossNotices, attachmentIndexDb, attachmentTerms, insideNotice, insideShared, type Filters} from "../src/attachment-search.ts";
import {boxHealth} from "../src/box-first.ts";
import type {Database} from "../src/public-types.ts";
import {HistoryOriginError} from "../src/remote-sqlite.ts";
import {buildQuery} from "../src/tools.ts";
import {A, B, C, D, E, indexWith, N1, N2, N3, N4, N5, N6, N7, N8, MIXED, origin, PLAIN, shownText, SIGNS} from "./attachment-index.ts";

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

test("terms: symbols that touch a word stay with it, other punctuation does not", () => {
  const typed = (words: string) => attachmentTerms(words).words.map(({word, symbols, how: {words, gaps}}) => [word, symbols, words.flat().join(" "), gaps]);
  assert.deepEqual(typed('C++ "C#" .NET, (OASIS+) "50%"? $5,000. R&D @navy'), [
    ["C++", true, "C", ["", "++"]], ["C#", true, "C", ["", "#"]], [".NET", true, "NET", [".", ""]], ["OASIS+", true, "OASIS", ["", "+"]], ["50%", true, "50", ["", "%"]],
    ["$5,000", true, "5 000", ["$", " ", ""]], ["R&D", true, "R D", ["", "&", ""]], ["@navy", true, "navy", ["@", ""]]]);
  assert.deepEqual(typed('"C++ developer" "the .NET, page" "**C++**"'), [["C++ developer", true, "C developer", ["", "++ ", ""]], ["the .NET, page", true, "the NET page", ["", " .", " ", ""]], ["C++", true, "C", ["", "++"]]]);
  for (const plain of ["52.211-12", "follow-on", "site_visit", "contractor's", "24/7", "SF-30", "FA8652-26-R-0001", "36C24E-26-AP-0462", "52.212-4(a)", "insurance.", '"insurance?"', "(insurance)", "...insurance", "R & D", "[insurance],", "insur*", "'insurance'", "<insurance>", "`insurance`"]) {
    const terms = attachmentTerms(plain);
    assert.deepEqual([terms.words.some(({symbols}) => symbols), terms.ignored], [false, []], plain);
  }
  // A minus before a symbol is a minus before a word.
  for (const out of ["-C++", '-"C++"', "NOT C++"]) assert.deepEqual([attachmentTerms(`lathe ${out}`).without?.words, attachmentTerms(`lathe ${out}`).without?.symbols.length], [["C++"], 1], out);
  assert.deepEqual(attachmentTerms("lathe -.NET -bond").without, {words: [".NET", "bond"], match: '"bond"', symbols: [{match: '"NET"', how: {words: [["NET"]], gaps: [".", ""], star: false}}]});
  assert.deepEqual(attachmentTerms("\u00a7508 >50% <b> 3\u00b0").ignored, [{symbols: "\u00a7", typed: "\u00a7508"}, {symbols: ">", typed: ">50%"}, {symbols: "\u00b0", typed: "3\u00b0"}]);
});

test("terms: short codes keep their punctuation and numbers with commas are whole", () => {
  const typed = (words: string) => attachmentTerms(words).words.map(({word, symbols, match, how: {joins, number}}) => [word, symbols, match, joins, number]);
  assert.deepEqual(typed('"8(a)" 8(a), "8 (A)" A-10 "A-10"'), [["8(a)", true, '"8 a"', ["", "(", ")"], undefined], ["8 (A)", true, '"8 A"', ["", "(", ")"], undefined],
    ["A-10", true, '"A 10"', ["", "-", ""], undefined]]);
  assert.deepEqual(typed('675,008.12 "5,000 square feet"'), [["675,008.12", true, '"675 008 12"', undefined, true], ["5,000 square feet", true, '"5 000 square feet"', undefined, true]]);
  for (const plain of ["1.8(a)", "12(ab)", "8 a", "A 10", "1, 2 and 3", "10,20", "2026-12-31"]) assert.deepEqual(attachmentTerms(`"${plain}"`).words.map(({how}) => [how.joins, how.number]), [[undefined, undefined]], plain);
  assert.deepEqual(attachmentTerms('lathe -"8(a)"').without?.symbols.map(({how}) => how.joins), [["", "(", ")"]]);
});

test("terms: a word in capitals does not find its plural, which can be another word", () => {
  const match = (typed: string) => attachmentTerms(typed, {plurals: true}).words.map(({match}) => match);
  assert.deepEqual(match('DOE BIA AGENCY "BIA OFFICE"'), ['"DOE"', '"BIA"', '"AGENCY"', '"BIA OFFICE"']);
  assert.deepEqual(match("Doe bond agency"), ['("Doe" OR "Does")', '("bond" OR "bonds")', '("agency" OR "agencies")']);
  assert.deepEqual(match("BONDS"), ['("BONDS" OR "BOND")']);
});

/** What is typed, and which of the three notices have it. */
const SYMBOLS: [string, string[]][] = [
  ['"C++"', [SIGNS, MIXED]], ["c++", [SIGNS, MIXED]], ["C#", [SIGNS]], ["C", [SIGNS, PLAIN, MIXED]], [".NET", [SIGNS]], ["net", [SIGNS, PLAIN]], ["ASP.NET", [PLAIN]],
  ['"OASIS+"', [SIGNS]], ["OASIS", [SIGNS, PLAIN]], ['"50%"', [SIGNS]], ["50", [SIGNS, PLAIN, MIXED]], ["0.50%", [PLAIN]], ["$5,000", [SIGNS]], ["R&D", [SIGNS]], ['"R D"', [SIGNS, PLAIN]], ["lathe@example.gov", [SIGNS]],
  ['"C++ developer"', [MIXED]], ['"at least 50% of the work"', [SIGNS]], ["C++ C# lathe", [SIGNS]],
  ['lathe -"C++"', [PLAIN]], ["lathe -C++", [PLAIN]], ["Python -C++", [PLAIN]], ["lathe NOT C#", [PLAIN, MIXED]], ['OASIS -"OASIS+"', [PLAIN]], ["lathe -.NET", [PLAIN, MIXED]], ["C -C++", [PLAIN]], ["C++ -OASIS+", [MIXED]], ["lathe -C# -developer", [PLAIN]],
  ["52.222-50", [MIXED]], ["lathe_control", [MIXED]], ["develop*", [MIXED]], ["lathe -clean*", [SIGNS, MIXED]], ["lathe NOT smith", [SIGNS, MIXED]], ["Python?", [SIGNS, PLAIN]],
];

test("terms: a number without commas that could be part of one with them is marked, and only that", () => {
  const marked = (typed: string) => attachmentTerms(typed).words.map(({how: {group}}) => Boolean(group));
  for (const typed of ["250", "(250)", "250.", "5", "000", "250.00", '"250 gallons"', '"qty 250"', '"option year 1"']) assert.deepEqual(marked(typed), [true], typed);
  for (const typed of ["2026", "541512", "SF-1449", "52.211-12", "800-171", "440-RS024-8", "250-300", "24/7", "250*", "$250", "250%", "250,000", "8(a)", "A-10", "services", '"30 days"', '"100 1/2 inch"', '"25 of 2026"']) assert.ok(!marked(typed)[0], typed);
  assert.deepEqual(attachmentTerms('lathe -"250" -bond').without, {words: ["250", "bond"], match: '"bond"', symbols: [], numbers: [{match: '"250"', how: {words: [["250"]], gaps: ["", ""], star: false, group: true}}]});
});

test("a number is not found as part of a longer one, in either mode, and a server without text_has still answers", async () => {
  const page = (page: number, text: string) => ({page, at: page * 1000, text});
  const [LONG, WHOLE] = ["2a".repeat(16), "2b".repeat(16)];
  const more = {[LONG]: {naics_code: "332420"}, [WHOLE]: {naics_code: "332420"}};
  const file = indexWith(LONG, [{filename: "long.pdf", chars: 3000, passages: [page(1, "A tank for $1,250,000 or $250,000."), page(2, "Tank, 500 each.")]}]);
  const whole = (path: string) => {
    const sqlite = new DatabaseSync(path), text = "Up to $250,000 for a tank of 250 gallons.", id = 6_000 * 65_536;
    sqlite.prepare("INSERT INTO notices VALUES (?, 'x')").run(WHOLE);
    sqlite.prepare("INSERT INTO notice_files VALUES (?, 0, 'whole.pdf', 'ok', ?, 6000)").run(WHOLE, text.length);
    sqlite.prepare("INSERT INTO texts VALUES (6000, ?, ?, 1)").run(Buffer.from("whole"), text.length);
    sqlite.prepare("INSERT INTO passages VALUES (?, 1, 0, ?, ?)").run(id, text.length, deflateSync(text));
    sqlite.prepare("INSERT INTO passages_fts (rowid, text) VALUES (?, ?)").run(id, text);
    sqlite.close();
  };
  whole(file);
  const only = {active: filters({naics_codes: ["332420"]})};
  const found = async (words: string, numbers = true) => ids(await across(words, only, numbers ? origin({}, more, {file}) : old())).sort();
  /** As the origin server answers when it does not know a function. */
  const old = () => {
    const db = origin({}, more, {file, numbers: false});
    return {...db, batch: (all: any) => db.batch!(all).catch(error => {throw new HistoryOriginError("history_origin_http", "refused", 400, `{"error":"${error.message}"}`);})} as Database;
  };
  for (const [words, notices] of [["250", [WHOLE]], ["tank 250", [WHOLE]], ["250 gallons", [WHOLE]], ["000", []], ["1", []], ["500", [LONG]], ["tank 500", [LONG]], ['tank -"250"', [LONG]],
    ['"tank of 250"', [WHOLE]], ["250,000", [LONG, WHOLE]], ["$250,000", [LONG, WHOLE]], ["tank", [LONG, WHOLE]]] as const) assert.deepEqual(await found(words), notices, words);
  const [{files: [first]}] = (await across("250", only, origin({}, more, {file}))).notices;
  assert.match(first.snippet, /250 gallons/);
  // Not on one page: 500 is on the second, with the tank, and 250 is not on it.
  assert.equal((await across("250 500", only, origin({}, more, {file}))).total, 0);
  assert.deepEqual([await found("250", false), await found('tank -"250"', false), await found('tank -"900"', false)], [[LONG, WHOLE], [], [LONG, WHOLE]]);

  // With a symbol, and with archived notices too: SQLite takes the whole query.
  for (const [words, notices] of [["$250,000 250", [WHOLE]], ['$250,000 -"250"', [LONG]], ['$250,000 tank "of 250" -"500" -"900"', [WHOLE]], ['tank 250 -"$900"', [WHOLE]], ['250 tank "250 gallons" -bond -"500"', [WHOLE]]] as const)
    for (const filled of [true, false]) assert.deepEqual(ids(await across(words, {...only, archived: every}, origin({}, more, {file, filled}))), notices, words);

  for (const [notice, count] of [[LONG, 0], [WHOLE, 1]] as const) {
    const answer = await insideNotice(origin({}, more, {file}), {noticeId: notice, terms: attachmentTerms('250 tank "$250,000"')}) as any;
    assert.deepEqual([answer.files[0].matches_by_word["250"], answer.files[0].matches_by_word["$250,000"]], [count, 1]);
  }
});

test("across notices: a word with a symbol finds only itself, and leaves out only itself", async () => {
  for (const [typed, notices] of SYMBOLS) {
    const found = await across(typed);
    assert.deepEqual([ids(found).filter(id => [SIGNS, PLAIN, MIXED].includes(id)).sort(), found.total], [notices, ids(found).length], typed);
    if (/[+#%$&]|\.N/.test(typed)) assert.equal(found.total, notices.length, typed);
  }
  const {notices: [first]} = await across("C++", {limit: 1});
  assert.match(first.files[0].snippet, /C\+\+/);
  // Page 1 of its file has only a lone C.
  const [mixed] = (await across('"C++" developer')).notices;
  assert.deepEqual(mixed.files.map(({pages_found, page}) => [pages_found, page]), [[1, 2]]);
  assert.deepEqual([(await across("C++", {limit: 1, offset: 1})).notices.length, (await across("C++", {offset: 2})).notices.length, (await across("C++", {offset: 2})).total], [1, 0, 2]);
  // Nothing passes the filters, or nothing has it at all.
  assert.deepEqual([(await across("C#", {active: filters({naics_codes: ["111"]})})).elsewhere, (await across("OASIS#")).elsewhere], ["together", false]);
  assert.deepEqual((await across("C++", {rankedPages: 0})).order, "newest");
  // Some versions of SQLite refuse a query whose steps, each copied into those that read it, come to 1,000 tables.
  const most = {agency: "Department of Defense", naics_codes: ["333517", "5415"], psc_codes: ["D3"], set_aside_codes: ["SBA", "NONE"], notice_types: ["Solicitation"], posted_from: "2026-10-01"};
  assert.equal((await across("C++ C# .NET OASIS+ 50% R&D $5,000 lathe Python firm -F# -\"A+\" -bond", {active: filters(most), archived: filters(most, true)})).total, 0);
  assert.deepEqual(ids(await across("C++ C# .NET OASIS+ 50% R&D $5,000 lathe Python firm -F# -\"A+\" -bond", {archived: every})), [SIGNS]);
});

const unfilled = () => origin({}, {}, {filled: false});

test("across notices: the table of words with symbols and the pages themselves give the same answers", async () => {
  for (const [typed] of SYMBOLS) for (const more of [{}, {limit: 1}, {active: filters({naics_codes: ["333517"]}), archived: every}]) {
    const {could_have: _, checked: __, ...table} = await across(typed, more), {could_have: ___, checked: ____, ...pages} = await across(typed, more, unfilled());
    assert.deepEqual(table, pages, typed);
  }
  // With the table one search is made of the index, and without it a second one; words without symbols never ask for it.
  const [table, pages, plain] = [origin(), unfilled(), origin()];
  await across("C++ lathe", {}, table);
  await across("C++ lathe", {}, pages);
  await across("lathe -bond", {}, plain);
  const searches = ({asked}: {asked: string[]}) => asked.filter(sql => sql.includes("eligible")).map(sql => sql.includes("symbol_words"));
  assert.deepEqual([searches(table), searches(pages), searches(plain)], [[true], [true, false], [false]]);
  // Only pages with C++ are looked at.
  const {could_have, checked} = await across("C++");
  assert.deepEqual([could_have, checked], [2, 2]);
});

test("across notices: when more pages could have a symbol than are read, the newest notices' are, and the answer has the numbers", async () => {
  const few = {checkedPages: {passing: 2, others: 0}};
  const found = await across("C++", few, unfilled());
  assert.ok(found.checked === 2 && found.could_have > 2);
  assert.deepEqual([ids(found), found.notices[0].same_wording], [[MIXED], null]);
  const all = await across("C++", {}, unfilled());
  assert.ok(all.checked === all.could_have && all.could_have === found.could_have);
  // With those of notices that do not pass the filters unread, how many share the wording is not known.
  const lathes = {active: filters({naics_codes: ["333517"]})};
  assert.deepEqual((await across("C#", lathes, unfilled())).notices.map(({same_wording}) => same_wording), [0]);
  // One whose C++ was not read for is not shown with it.
  assert.deepEqual(ids(await across("lathe -C++", {checkedPages: {passing: 1, others: 0}}, unfilled())), [PLAIN]);
});

test("inside one notice: a word with a symbol counts, shows and leaves out only itself", async () => {
  for (const [typed, notices] of SYMBOLS.filter(([typed]) => attachmentTerms(typed).words.length === 1 && !attachmentTerms(typed).without)) {
    for (const id of [SIGNS, PLAIN, MIXED]) {
      const found = await inside(id, typed);
      assert.deepEqual([found.files.length, found.words_not_found.length], notices.includes(id) ? [1, 0] : [0, 1], `${typed} in ${id}`);
    }
  }
  const {files: [file]} = await inside(SIGNS, "C++ C# C .NET OASIS+ 50%");
  assert.deepEqual(file.matches_by_word, {"C++": 1, "C#": 1, C: 5, ".NET": 1, "OASIS+": 1, "50%": 1});
  const text = shownText(SIGNS, 0);
  for (const typed of ["C++", "C#", ".NET", "OASIS+", "50%"]) {
    const {files: [{passages}]} = await inside(SIGNS, typed);
    assert.deepEqual([passages.length, passages[0].found_at], [1, text.toLowerCase().indexOf(typed.toLowerCase())], typed);
    assert.ok(text.startsWith(passages[0].snippet.replace(/^\.\.\.|\.\.\.$/g, "").slice(0, 30), passages[0].match_offset), typed);
  }
  assert.deepEqual((await inside(MIXED, "lathe -C++ -hovercraft")).files.map(({passages, passages_left_out}) => [passages.map(({page}) => page), passages_left_out]), [[[1], 1]]);
  assert.equal((await inside(PLAIN, "lathe -C++")).passages_left_out, 0);
  // Plurals: of the word at the end, not of one with a symbol after it.
  const plural = await insideNotice(origin(), {noticeId: MIXED, terms: attachmentTerms('"C++ developer" clauses', {plurals: true})});
  assert.ok(plural.state === "ok");
  assert.deepEqual(plural.files[0].matches_by_word, {"C++ developer": 2, clauses: 1});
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

test("inside notices that share a number: each gets a passage first, and a file seen before gets more only where there is room", async () => {
  const number = {solicitation_number: "S-1"};
  const db = origin({}, {[A]: number, [B]: number, [E]: {...number, posted_at: "2026-12-10 10:00:00"}});
  const ask = async (more: object) => {
    const found = await insideShared(db, {forms: ["s-1"], columns: "o.notice_id, o.posted_at", terms: attachmentTerms("contractor insurance women"), ...more});
    assert.equal(found.state, "ok");
    return found as Extract<typeof found, {state: "ok"}>;
  };
  const all = await ask({});
  const total = all.notices.reduce((sum, {inside}) => sum + inside.passages_total, 0);
  assert.deepEqual([all.sharing, all.notices.length], [3, 3]);
  for (const {row, inside} of all.notices) {
    const alone = await insideNotice(db, {noticeId: row.notice_id, terms: attachmentTerms("contractor insurance women")});
    assert.deepEqual({state: "ok", ...inside}, alone);
  }
  const few = await ask({most: 3});
  assert.deepEqual([few.notices.reduce((sum, {inside}) => sum + inside.passages_shown, 0), few.notices.reduce((sum, {inside}) => sum + inside.passages_total, 0)], [3, total]);
  const none = await insideShared(db, {forms: ["S-2"], columns: "o.notice_id, o.posted_at", terms: attachmentTerms("insurance")});
  assert.deepEqual(none, {state: "ok", index_updated_at: all.index_updated_at, sharing: 0, earlier_with_text: 0, newest: null, notices: []});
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

test("inside one notice: a passage and its snippet stay on one sheet or slide", async () => {
  // As the job stores them: spaces for a heading, but for a sheet's name.
  const heading = (name: string) => `${" ".repeat(11)}${name}${" ".repeat(4)}`, slide = " ".repeat(15);
  const book = `Rates 2027    \nCrane | 12 | 30 June 2028\n\n${heading("Rates 2028")}\nCrane | 14 | 30 June 2029`;
  const deck = `Agenda\nOverview\n\n${slide}\nWhy now\nOverview`;
  const at = 11, files = [["rates.xlsx", book], ["day.pptx", deck], ["rates.txt", book]].map(([filename, text]) => ({filename, chars: at + text.length, passages: [{at, text}]}));
  const db = origin({}, {}, {file: indexWith("f".repeat(32), files)});
  const ask = async (words: string) => {
    const found = await insideNotice(db, {noticeId: "f".repeat(32), terms: attachmentTerms(words)});
    assert.equal(found.state, "ok");
    return Object.fromEntries((found as Extract<typeof found, {state: "ok"}>).files.map(({filename, passages, passages_left_out}) => [filename, {passages, passages_left_out}]));
  };
  const sheets = await ask('crane "30 June 2029"');
  assert.deepEqual(sheets["rates.xlsx"].passages.map(({words, snippet}) => [words, snippet]), [[["crane"], "Rates 2027 Crane | 12 | 30 June 2028"], [["crane", "30 June 2029"], "Rates 2028 Crane | 14 | 30 June 2029"]]);
  assert.deepEqual(sheets["rates.xlsx"].passages.map(({match_offset}) => match_offset), [at, at + book.indexOf("Rates 2028")]);
  assert.equal(sheets["rates.txt"].passages.length, 1);  // no sheets there
  const slides = await ask('agenda "why now"');
  assert.deepEqual(slides["day.pptx"].passages.map(({words, snippet}) => [words, snippet]), [[["agenda"], "Agenda Overview"], [["why now"], "Why now Overview"]]);
  // A sheet's name is on its own sheet, and what is left out for a word is not on another.
  assert.deepEqual((await ask('"12" "Rates 2028"'))["rates.xlsx"].passages.map(({words}) => words), [["12"], ["Rates 2028"]]);
  assert.deepEqual((await ask("crane NOT 2029"))["rates.xlsx"], {passages: [sheets["rates.xlsx"].passages[0]], passages_left_out: 1});
  // One match in a passage: nothing to part, so the text is not asked for twice.
  db.asked.length = 0;
  await ask("agenda");
  assert.equal(db.asked.filter(sql => sql.includes("instr(")).length, 0);
});
