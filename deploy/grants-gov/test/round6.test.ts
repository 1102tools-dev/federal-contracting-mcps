// Findings of a third outside test of the live server: notes and counts that were not true when one
// opportunity's attachments are searched, and settings read without a word.
import assert from "node:assert/strict";
import {after, before, mock, test} from "node:test";
import {callResult, mistakeIn} from "../../shared/edge.ts";
import {keywordQuery} from "../src/keywords.ts";
import {TOOLS} from "../src/tools.ts";
import {callTool} from "../src/worker.ts";
import {attachmentsD1, buildAttachments, type Attachment} from "./attachments-fixture.ts";
import {d1} from "./d1.ts";
import {NOON, addGrant, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());

type Sqlite = ReturnType<typeof buildDatabase>;
const gap = (n: number) => "Plain filler goes here. ".repeat(n);
const FILES: Attachment[] = [
  // "indirect" far from "sharing", then beside it; "sharing" by itself at the end.
  {opportunity_id: 102, name: "NOFO.pdf", text: `${gap(20)}Indirect costs are capped. ${gap(20)}Sharing of indirect costs is allowed. ${gap(20)}Data sharing.`},
  {opportunity_id: 102, name: "Terms.pdf", text: `${gap(5)}Tuition sharing.`},
];
const call = async (name: string, args: Record<string, unknown>, rows = FILES, sqlite: Sqlite = buildDatabase()) =>
  await callTool(name, args, {DB: d1(sqlite), ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", rows))} as any) as any;
const data = async (name: string, args: Record<string, unknown>, rows?: Attachment[], sqlite?: Sqlite) => {
  const result = await call(name, args, rows, sqlite);
  assert.equal(result.isError, false, result.content[0].text);
  return result.structuredContent;
};
const inside = async (keywords: string, more: object = {}, rows?: Attachment[]) => await data("search_attachments", {keywords, opportunity_id: 102, ...more}, rows);
/** A refusal's words, its kind of mistake and the setting the log names. */
const refused = async (name: string, args: Record<string, unknown>, sqlite?: Sqlite) => {
  const result = await call(name, args, undefined, sqlite);
  assert.equal(result.isError, true, JSON.stringify(args));
  const answer = JSON.stringify({jsonrpc: "2.0", id: 1, result});
  const wrong = mistakeIn(answer, callResult(answer).result);
  return [result.content[0].text.replace(/^Error executing tool \w+: /, ""), wrong?.mistake, wrong?.setting];
};
const TEXT_ONLY = "Only the text of attachments is searched here, and many opportunities, most forecasts among them, have none. For titles and descriptions, use search_grants.";
const PASSAGES = "With one opportunity, a minus leaves out passages, not whole attachments";

test("1. a word to leave out leaves out passages of the one opportunity, and no word there is said not to be found (364410: indirect -sharing)", async () => {
  for (const keywords of ["indirect -sharing", "indirect --sharing", "indirect NOT sharing"]) {
    const {total_matches, results: [{words_not_found, attachments}], notes} = await inside(keywords);
    assert.deepEqual([total_matches, words_not_found], [1, []]);
    assert.deepEqual(attachments.map((file: any) => [file.name, file.passages_found, file.passages_left_out, file.matches_by_word]), [["NOFO.pdf", 1, 1, {indirect: 2}]]);
    assert.match(attachments[0].passages[0].snippet, /Indirect costs are capped/);
    assert.deepEqual(notes, [`Passages that mention "sharing" were left out: 1 of the 2 found. ${PASSAGES}, and matches_by_word still counts the words in them.`, TEXT_ONLY]);
  }
  // Every passage with "tuition" is left out: it is in the attachments all the same.
  const both = await inside("tuition indirect zebra -sharing");
  assert.deepEqual(both.results[0].words_not_found, ["zebra"]);
  assert.deepEqual(both.notes.slice(0, 2), ['Not found in any of this opportunity\'s attachments that have text: "zebra".', 'Found only in passages that were left out: "tuition".']);
  const none = await inside("tuition -sharing");
  assert.deepEqual([none.total_matches, none.results], [0, []]);
  assert.deepEqual(none.notes, ['Found only in passages that were left out: "tuition".', `Passages that mention "sharing" were left out: 1 of the 1 found. ${PASSAGES}, and matches_by_word still counts the words in them.`, TEXT_ONLY]);
  const kept = await inside("capped -sharing");
  assert.deepEqual([kept.results[0].attachments[0].passages_found, "passages_left_out" in kept.results[0].attachments[0]], [1, false]);
  assert.deepEqual(kept.notes, [`No passage found mentions "sharing", so none was left out. ${PASSAGES}.`, TEXT_ONLY]);
  // The search of all opportunities leaves out attachments, as before.
  const all = await data("search_attachments", {keywords: "indirect -sharing"});
  assert.deepEqual([all.total_matches, all.notes[0]], [0, 'Attachments that mention "sharing" were left out. Another attachment of the same opportunity may still mention it.']);
});

test("2. matches_by_word counts each word's own matches, whatever else is asked for (364410: the, 210 alone and 246 with six more)", async () => {
  // Alone, "alpha" is in one passage; with "omega" before it, in two.
  const rows = [{opportunity_id: 102, name: "a", text: `Omega ${"x ".repeat(80)}alpha ${"x ".repeat(80)}alpha alpha end.`}];
  const count = async (keywords: string) => (await inside(keywords, {max_passages: 100}, rows)).results[0].attachments[0];
  const [alone, both] = [await count("alpha"), await count("alpha omega")];
  assert.deepEqual([alone.matches_by_word, both.matches_by_word], [{alpha: 3}, {alpha: 3, omega: 1}]);
  assert.deepEqual([alone.passages_found, both.passages_found, both.passages.filter((passage: any) => passage.words.includes("alpha")).length], [1, 2, 2], "passages depend on the words asked for together");
  assert.ok(!("passages_by_word" in alone));
  for (const file of [alone, both]) assert.equal(file.passages.length, file.passages_found);
});

test("3. a number several records have is not taken for one of them: their IDs and statuses are given (RG-20100118-124026-7-JM-TEST)", async () => {
  assert.deepEqual(await refused("search_attachments", {keywords: "test", opportunity_number: "DUP-1"}), ["2 records have this opportunity number, so opportunity_id is required: 112 (archived), 111 (archived). "
    + "None is open or forecasted, and the text of attachments covers those only: call get_grant with an opportunity_id for its record and its Grants.gov page.", "missing", "opportunity_id"]);
  assert.equal((await data("get_grant", {opportunity_number: "DUP-1"})).total_matches, 2, "as get_grant finds them");
  const sqlite = buildDatabase();
  addGrant(sqlite, {id: 201, number: "TWO-1", title: "Posting", post_date: "2026-12-10", close_date: "2027-03-01"});
  addGrant(sqlite, {id: 203, number: "TWO-1", title: "Last year's", post_date: "2025-01-01", close_date: "2025-03-01"});
  assert.equal((await refused("search_attachments", {keywords: "test", opportunity_number: "two-1"}, sqlite))[0],
    "2 records have this opportunity number, so opportunity_id is required: 201 (posted), 203 (closed). Call search_attachments again with the opportunity_id of an open or forecasted one.");
});

test("4. an offset with one opportunity is refused with where to go instead, and any limit is taken", async () => {
  const text = (setting: string) => `offset must be 0 with ${setting}: there is only one opportunity to list. For more passages from each attachment, raise max_passages. To read on in one, call get_grant with its attachment_index and attachment_offset.`;
  for (const one of [{opportunity_id: 102}, {opportunity_number: "PAR-26-002"}]) {
    const [words] = await refused("search_attachments", {keywords: "indirect", offset: 1, ...one});
    assert.equal(words, text(Object.keys(one)[0]));
  }
  const plain = await inside("indirect");
  for (const more of [{offset: 0, limit: 10, max_passages: 20}, {limit: 1}, {limit: 50}]) assert.deepEqual(await inside("indirect", more), plain);
  assert.equal((await data("search_attachments", {keywords: "indirect", offset: 1})).notes[0], "offset 1 is past the last of 1 matches.", "without one, as before");
});

test("5. a filter the one opportunity does not match is named, and nothing is said to be searched (364410 with agency NSF)", async () => {
  const says = async (more: object, one: object = {}) => {
    const {total_matches, results, notes} = await inside("indirect zebra -sharing", {...more, ...one});
    assert.deepEqual([total_matches, results], [0, []]);
    assert.ok(!notes.some((text: string) => /^(?:Not found|Found only|Passages|The keywords match)/.test(text)), JSON.stringify(notes));
    return notes.at(-2);
  };
  const base = (settings: string, more = "", last = "that filter") => `This opportunity does not match the ${settings}, so its attachments were not searched and nothing is shown. ${more}To search them, leave out ${last}.`;
  assert.equal(await says({agency: "FDA"}), base("agency filter"));
  assert.equal(await says({agency: "NIH", statuses: ["forecasted"], posted_to: "2026-11-01"}), base("statuses and posted_to filters", "", "those filters"));
  const types = "The applicant types it lists: 06 (Public and State controlled institutions of higher education). ";
  assert.equal(await says({agency: "FDA", eligibility: ["23"], closing_from: "2028", closing_to: "2029", max_award_ceiling: 5}), base("agency, eligibility, closing_from, closing_to and max_award_ceiling filters", types, "those filters"));
  // A ceiling that is not stated matches no minimum.
  assert.equal(await says({min_award_ceiling: 1}, {opportunity_id: 103}), base("min_award_ceiling filter", "It gives no award ceiling (blank, $0, or a placeholder such as $1 or $999,999,999). "));
  const fits = await inside("indirect", {agency: "NIH", statuses: ["posted"], eligibility: ["06"], posted_from: "2026", closing_to: "2027", min_award_ceiling: 1, max_award_ceiling: 2_000_000});
  assert.deepEqual(fits.results, (await inside("indirect")).results);
});

test("6. an & attached to one side of a word is named, and one between two words is not", () => {
  const notes = (keywords: string) => keywordQuery(keywords).notes as string[];
  const beside = (typed: string, as: string) => [`Symbols beside a word or number are not searched: "${typed}" was looked for as "${as}".`];
  for (const [keywords, typed, as] of [["&health", "&health", "health"], ["health&", "health&", "health"], ["health &safety", "&safety", "safety"], ['"&health"', "&health", "health"],
    ["(&health)", "&health", "health"], ["long-term& care", "long-term&", "long-term"], ["&5", "&5", "5"], ["5&", "5&", "5"], ["&&health.", "&&health", "health"]] as const) {
    assert.deepEqual(notes(keywords), beside(typed, as), keywords);
  }
  for (const keywords of ["R&D", "health & safety", "AT&T", "food&nutrition", "R&D&", '"R&D"', "health &", "& health"]) assert.deepEqual(notes(keywords), [], keywords);
  // One left out is not looked for.
  for (const keywords of ["cancer -&lung", "cancer -lung&"]) assert.deepEqual(notes(keywords), ['Opportunities that mention "lung" were left out.'], keywords);
});

test("7. a full date is held to the years a bare one is, in every date setting of every tool", async () => {
  for (const {name, inputSchema} of TOOLS) {
    const dates = Object.keys(inputSchema.properties).filter(setting => /_(?:from|to)$/.test(setting));
    assert.equal(dates.length, /^(?:search|summarize)_/.test(name) ? 4 : 0, name);
    const needed = name === "search_attachments" ? {keywords: "indirect"} : name === "summarize_grants" ? {group_by: "status"} : {};
    for (const setting of dates) {
      for (const date of ["9999-01-01", "0001-01-01", "1899-12-31", "2100-01-01"]) {
        assert.deepEqual(await refused(name, {...needed, [setting]: date}), [`${setting}: the year is out of range (got '${date}'). Use a date from 1900-01-01 to 2099-12-31.`, "out_of_range", setting]);
      }
      for (const date of ["1900-01-01", "2099-12-31"]) await data(name, {...needed, [setting]: date});
    }
  }
});

test("8. for all universities the setting says 06, 20 and 99; the everyday name stays 06 and 20, with what that leaves out", async () => {
  for (const name of ["search_grants", "summarize_grants", "search_attachments"]) {
    const {eligibility} = TOOLS.find(tool => tool.name === name)!.inputSchema.properties as any;
    assert.ok(eligibility.description.endsWith(' so add 99 to include them. For all universities use ["06", "20", "99"].'), name);
  }
  const sqlite = buildDatabase();
  addGrant(sqlite, {id: 201, number: "OTHERS", title: "Others only", post_date: "2026-12-10", close_date: "2027-03-01", eligibility: ["25"]});
  for (const [name, more] of [["search_grants", {}], ["summarize_grants", {group_by: "status"}], ["search_attachments", {keywords: "indirect"}]] as const) {
    const rows = [102, 103, 201].map(opportunity_id => ({opportunity_id, name: "a", text: `Indirect ${opportunity_id}`}));
    const {notes, total_matches} = await data(name, {...more, eligibility: ["universities"]}, rows, sqlite);
    assert.ok(notes.some((text: string) => /^eligibility was read as: 'universities' as 06 \(.*\) and 20 \(.*\)\.$/.test(text)), name);
    assert.ok(notes.some((text: string) => /^1 more opportunity .* only "Others" \(code 25\)/.test(text)), name);
    assert.ok(notes.some((text: string) => /^1 more opportunity .* filed as Unrestricted \(code 99\)/.test(text)), name);
    assert.equal((await data(name, {...more, eligibility: ["06", "20", "99"]}, rows, sqlite)).total_matches, total_matches + 1, name);
  }
});
