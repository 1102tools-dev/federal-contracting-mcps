// Findings of a second outside test of the live server: failures that looked like empty answers,
// placeholder amounts, symbols dropped without a word, and notes that said too little.
import assert from "node:assert/strict";
import {after, before, mock, test} from "node:test";
import {callResult} from "../../shared/edge.ts";
import {keywordQuery} from "../src/keywords.ts";
import {outcome} from "../src/outcomes.ts";
import {TOOLS} from "../src/tools.ts";
import {callTool} from "../src/worker.ts";
import {ATTACHMENTS, attachmentsD1, buildAttachments, buildBucket} from "./attachments-fixture.ts";
import {d1} from "./d1.ts";
import {NOON, addGrant, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());

const ALL = ["posted", "forecasted", "closed", "archived"];
type Sqlite = ReturnType<typeof buildDatabase>;
const call = async (name: string, args: Record<string, unknown>, sqlite: Sqlite = buildDatabase(), files: object = {ATTACHMENTS_DB: attachmentsD1()}) => await callTool(name, args, {DB: d1(sqlite), ...files} as any) as any;
const data = async (name: string, args: Record<string, unknown> = {}, sqlite?: Sqlite) => {
  const result = await call(name, args, sqlite);
  assert.equal(result.isError, false, result.content[0].text);
  return result.structuredContent;
};
const refused = async (name: string, args: Record<string, unknown>) => {
  const result = await call(name, args);
  assert.equal(result.isError, true);
  assert.equal(callResult(JSON.stringify({jsonrpc: "2.0", id: 1, result})).result, "bad_input");
  return (result.content[0].text as string).replace(/^Error executing tool \w+: /, "");
};
const ids = (answer: any) => answer.results.map((grant: any) => grant.opportunity_id) as number[];
const notes = (keywords: string) => keywordQuery(keywords).notes as string[];

const HOW = "To leave out a word, put a hyphen directly before it, as in cancer -lung.";
const DASH = `A dash with a space after it was ignored in keywords, so the word after it is not left out. ${HOW}`;
const BANG = `! before a word was ignored in keywords, so the word is not left out. ${HOW}`;
const AFTER = "?, ^ and ~ were ignored after a word in keywords; only a * at the end of a word works, for every word that starts that way.";

test("attachments that cannot be reached are an error for a call that asks for what is in them, and a search that finds nothing is not", async () => {
  const log = mock.method(console, "log", () => {});
  try {
    const failing = {prepare() { throw new Error("gone"); }, batch() { throw new Error("gone"); }};
    const newer = attachmentsD1(buildAttachments(":memory:", ATTACHMENTS, {schema_version: "9"}));
    const search = "Attachment search is unavailable right now. Try again shortly. search_grants still works, and get_grant still opens an opportunity's attachments.";
    const page = "That page is https://www.grants.gov/search-results-detail/101 (leave out attachment_index to read the rest of the record here).";
    const updating = "Attachments are being updated, so they cannot be listed, read or searched for the moment. Try again shortly, or see the opportunity's Grants.gov page.";
    const unloaded = "Attachments are not loaded yet, so none can be listed, read or searched here. See the opportunity's Grants.gov page for them.";
    const unreadable = "Attachments could not be read just now. Try again shortly, or see the opportunity's Grants.gov page.";
    for (const [files, searched, asked, codes] of [
      [{ATTACHMENTS: buildBucket()}, search, null, ["attachment_search_unavailable"]],
      [{ATTACHMENTS_DB: failing}, search, `${unreadable} ${page}`, ["attachment_search_unavailable", "attachments_unavailable"]],
      [{ATTACHMENTS: {get: async () => { throw new Error("R2"); }}}, search, `${unreadable} ${page}`, ["attachment_search_unavailable", "attachments_unavailable"]],
      [{ATTACHMENTS_DB: newer}, updating, `${updating} ${page}`, ["attachments_updating", "attachments_updating"]],
      [{}, search, `${unloaded} ${page}`, ["attachment_search_unavailable", "attachments_not_loaded"]],
    ] as const) {
      for (const [i, [name, args, text]] of ([["search_attachments", {keywords: "telehealth"}, searched], ["get_grant", {opportunity_id: 101, attachment_index: 0}, asked]] as const).entries()) {
        const result = await call(name, args, undefined, files);
        if (text === null) {
          assert.equal(result.structuredContent.attachment_text.position, 0, "the text is read from the other place");
          continue;
        }
        assert.deepEqual(result, {content: [{type: "text", text: `Error executing tool ${name}: ${text}`}], isError: true});
        // Counted under the note's code, and not as a caller's mistake.
        const answer = JSON.stringify({jsonrpc: "2.0", id: 1, result});
        assert.equal(callResult(answer).result, "tool_error");
        assert.match(outcome(JSON.stringify({method: "tools/call", params: {name, arguments: args}}), answer)!, new RegExp(`notes=${codes[i]}$`));
      }
      // The record alone is whole without them.
      assert.equal((await call("get_grant", {opportunity_id: 101}, undefined, files)).isError, false);
    }
  } finally { log.mock.restore(); }
  const none = await data("search_attachments", {keywords: "zzxxqq"});
  assert.deepEqual([none.total_matches, none.results], [0, []]);
});

test("min_award_ceiling takes a placeholder ceiling as none stated, in both tools, and counts it (W912HZ26S0001 at $999,999,999 matched a minimum of $500,000,000)", async () => {
  const sqlite = buildDatabase();
  for (const [id, award_ceiling] of [[401, 999_999_999], [402, 1], [403, 999_999], [404, 600_000_000], [405, 0], [406, null]] as const) addGrant(sqlite, {id, number: `L-${id}`, title: "Lake study", post_date: "2026-12-02", award_ceiling});
  const left = (n: number) => `min_award_ceiling left out ${n} opportunities that match the other filters but give no award ceiling (blank, $0, or a placeholder such as $1 or $999,999,999).`;
  for (const [min_award_ceiling, found] of [[1, [404, 403]], [500_000_000, [404]], [999_999_999, []]] as const) {
    const answer = await data("search_grants", {keywords: "lake", min_award_ceiling, sort: "largest_award"}, sqlite);
    assert.deepEqual(ids(answer), found, String(min_award_ceiling));
    assert.ok(answer.notes.includes(left(4)));
    assert.ok(answer.results.every((grant: any) => grant.award_ceiling >= min_award_ceiling), "what is shown is what was filtered");
    const summary = await data("summarize_grants", {keywords: "lake", min_award_ceiling, group_by: "status"}, sqlite);
    assert.equal(summary.total_matches, found.length);
    assert.ok(summary.notes.includes(left(4)));
  }
  assert.equal((await data("search_grants", {keywords: "lake", min_award_ceiling: 0}, sqlite)).total_matches, 6);
});

test("a dash or ! with nothing left out by it is named (health - cancer and health !cancer required cancer without a word)", () => {
  for (const dash of ["-", "--", "\u2013", "\u2014"]) {
    const {match, notes} = keywordQuery(`health ${dash} cancer`);
    assert.equal(match, keywordQuery("health cancer").match);
    assert.deepEqual(notes, [DASH], dash);
  }
  for (const keywords of ["health !cancer", "health ! cancer", 'health !"lung cancer"', "!cancer health"]) {
    assert.doesNotMatch(keywordQuery(keywords).match, / NOT /);
    assert.deepEqual(notes(keywords), [BANG], keywords);
  }
  // A range, a dash inside a word or in quotes, and the end of a sentence are none of these.
  for (const keywords of ["ages 10 - 20", "health-cancer", '"health - cancer"', "Act Now! health", "health cancer!", "health -"]) assert.deepEqual(notes(keywords).filter(text => text === DASH || text === BANG), [], keywords);
  assert.deepEqual(notes("health -cancer"), ['Opportunities that mention "cancer" were left out.']);
});

test("the schema and the error list every funding instrument that is taken (codes worked but were in neither)", async () => {
  const names = ["grant", "cooperative_agreement", "procurement_contract", "other", "G", "CA", "PC", "O"];
  for (const name of ["search_grants", "summarize_grants"]) {
    const {funding_instruments} = TOOLS.find(tool => tool.name === name)!.inputSchema.properties as any;
    assert.deepEqual(funding_instruments.items.enum, names);
    assert.equal(funding_instruments.description, "Funding instruments to include; an opportunity that lists any of them matches.");
    const more = name === "summarize_grants" ? {group_by: "status"} : {};
    for (const value of names) await data(name, {...more, funding_instruments: [value]});
    assert.equal(await refused(name, {...more, funding_instruments: ["X"]}), `'funding_instruments' must be one of: ${names.join(", ")} (got 'X').`);
  }
});

test("each symbol that is dropped is named once, whichever it is and wherever it stands", () => {
  const beside = (typed: string, as: string) => `Symbols beside a word or number are not searched: "${typed}" was looked for as "${as}".`;
  for (const [keywords, expected] of [["#100", beside("#100", "100")], ["award #1", beside("#1", "1")], ["nih@", beside("nih@", "nih")],
    ["cancer?", AFTER], ["cancer^", AFTER], ["cancer~", AFTER], ["cancer? lung", AFTER], ["cancer~ lung^ skin~", AFTER], ['"lung cancer~"', AFTER],
    ["[cancer]", "Symbols are not searched, so these were ignored in keywords: [ ]."], ["{cancer} [lung]", "Symbols are not searched, so these were ignored in keywords: [ ] { }."],
    ["health = cancer", "Symbols are not searched, so this one was ignored in keywords: =."], ["health > cancer @ school", "Symbols are not searched, so these were ignored in keywords: > @."]] as const) {
    assert.deepEqual(notes(keywords), [expected], keywords);
  }
  // Read as meant, or nothing lost: both words are required anyway.
  for (const keywords of ["health & safety", "health + safety", "R&D", "health (cancer)", "(cancer) lung", "cancer/lung", "CFDA #84.215", "CFDA # 84.215", "FOA# PAR-25-243", "#PAR-25-243", "nih@example.gov"]) assert.deepEqual(notes(keywords).filter(text => !text.startsWith("Not required")), [], keywords);
  for (const question of ["What grants are there for museums?", "Is there funding for museums?", "Which grants? For museums"]) assert.ok(!notes(question).includes(AFTER), question);
  // The note on symbols inside or before a word covers these too.
  assert.equal(notes("can~cer lung~").length, 1);
});

test("a control character in any setting is read as a space (a NUL between two words found nothing)", async () => {
  assert.deepEqual(await data("search_grants", {keywords: "cancer\u0000research"}), await data("search_grants", {keywords: "cancer research"}));
  for (const [name, args, same] of [
    ["search_grants", {agency: "Food\u0001and Drug\u009fAdministration"}, {agency: "Food and Drug Administration"}],
    ["search_grants", {assistance_listing: "93.103\u0007"}, {assistance_listing: "93.103"}],
    ["search_grants", {statuses: ["closed\u0000"], posted_from: "2020-01-01\u0000", sort: "newest\n", eligibility: ["06\u0002"], categories: ["EN\u0000"], funding_instruments: ["G\u0000"]}, {statuses: ["closed"], posted_from: "2020-01-01", sort: "newest", eligibility: ["06"], categories: ["EN"], funding_instruments: ["G"]}],
    ["summarize_grants", {group_by: "status\u0000", keywords: "cancer\u001fresearch"}, {group_by: "status", keywords: "cancer research"}],
    ["search_attachments", {keywords: "telehealth\u0000clinics", agency: "\u0000NIH"}, {keywords: "telehealth clinics", agency: " NIH"}],
    ["get_grant", {opportunity_number: "PAR-26-001\u0000"}, {opportunity_number: "PAR-26-001"}],
    ["get_grant", {opportunity_id: 101, attachment_filename: "Map.png\u0000"}, {opportunity_id: 101, attachment_filename: "Map.png"}],
  ] as const) assert.deepEqual(await data(name, args), await data(name, same), JSON.stringify(args));
  assert.ok((await data("search_grants", {keywords: "\u0000"})).notes.includes("keywords was blank, so it was left out of the search."));
});

test("the note on forecasts whose date has passed counts the matches, on a page without any too", async () => {
  const sqlite = buildDatabase();
  for (const id of [701, 702]) addGrant(sqlite, {id, number: `F-${id}`, title: "Late", record_type: "forecast", post_date: "2019-01-01", est_close_date: "2019-06-15"});
  const {results, notes} = await data("search_grants", {statuses: ALL, offset: 5000}, sqlite);
  assert.deepEqual(results, []);
  assert.ok(notes.includes("2 of the matches are forecasts whose estimated close dates have already passed. Grants.gov still lists them as forecasts."));
  assert.ok((await data("search_grants", {keywords: '"F-701"'}, sqlite)).notes.includes("1 of the matches is a forecast whose estimated close date has already passed. Grants.gov still lists it as a forecast."));
});

test("texts that say 10% or 10 percent come before those that only have the number, and the note says any 10 matches", async () => {
  const sqlite = buildDatabase();
  for (const [id, title, description] of [[801, "10 lakes", "10 10 10"], [802, "Match", "A share of 10% is required, among many other things that this long text goes on to say about it."], [803, "Match", "A share of 10 percent, and many other things that this long text goes on to say about it."],
    [804, "10 rivers", "110% and 3.10% of 10"], [805, "Match", null], [806, "10 % match", null]] as const) addGrant(sqlite, {id, number: `P-10-${id}`, title, post_date: "2026-12-02", description});
  for (const keywords of ["10%", '"10%"', "10 percent"]) {
    const answer = await data("search_grants", {keywords}, sqlite);
    assert.deepEqual(ids(answer).slice(0, 3).sort(), [802, 803, 806], keywords);
    assert.deepEqual(ids(answer).slice(3).sort(), [801, 804, 805]);
  }
  assert.deepEqual(notes("10%"), ['Symbols beside a word or number are not searched: "10%" was looked for as "10" or "10 percent". The percent sign is not searchable, so any mention of the number matches.']);
  assert.doesNotMatch(notes("$500")[0], /percent/);
  // Other settings with it, and more of them than the order can be worked out for.
  assert.deepEqual(ids(await data("search_grants", {keywords: "10% match", statuses: ["posted"], posted_from: "2026-12-01"}, sqlite)).slice(0, 3).sort(), [802, 803, 806]);
  const numbers = Array.from({length: 40}, (_, i) => `${i + 10}%`).join(" ");
  assert.equal((await data("search_grants", {keywords: numbers}, sqlite)).total_matches, 0);
});

test("an attachment asked for with a number several records share is said not to be applied", async () => {
  const base = "2 records have this opportunity number. Call get_grant again with one record's opportunity_id.";
  assert.deepEqual((await data("get_grant", {opportunity_number: "DUP-1"})).notes, [base]);
  for (const [setting, value] of [["attachment_index", 0], ["attachment_filename", "a.pdf"]] as const) {
    const answer = await data("get_grant", {opportunity_number: "DUP-1", [setting]: value});
    assert.deepEqual(answer.notes, [`${base} ${setting} was not applied, since it is about one record's attachments: send it with that opportunity_id.`]);
    assert.equal(answer.total_matches, 2);
  }
});

test("a floor of $1 with no ceiling stated is a placeholder too, and a real one is kept (363510)", async () => {
  const sqlite = buildDatabase();
  const at = async (id: number, award_ceiling: number | null, award_floor: number | null) => {
    addGrant(sqlite, {id, number: `A-${id}`, title: "Award", post_date: "2026-12-02", award_ceiling, award_floor});
    const {notes, ...grant} = await data("get_grant", {opportunity_id: id}, sqlite);
    return [grant.award_ceiling, grant.award_floor, notes.find((text: string) => /placeholder/.test(text)) ?? null];
  };
  const both = (amount: string) => `Grants.gov has $${amount} as the award ceiling and $1 as the award floor, which look like placeholders, so award_ceiling and award_floor are null here: none stated.`;
  const floor = "Grants.gov has $1 as the award floor, which looks like a placeholder, so award_floor is null here: none stated.";
  assert.deepEqual(await at(901, 1, 1), [null, null, both("1")]);
  assert.deepEqual(await at(902, 999_999_999, 1), [null, null, both("999,999,999")]);
  assert.deepEqual(await at(903, null, 1), [null, null, floor]);
  assert.deepEqual(await at(904, 0, 1), [null, null, floor]);
  assert.deepEqual(await at(905, 100_000, 1), [100_000, 1, null]);
  assert.deepEqual(await at(906, 1, 5_000), [null, 5_000, "Grants.gov has $1 as the award ceiling, which looks like a placeholder, so award_ceiling is null here: none stated."]);
  assert.deepEqual(await at(907, null, 0), [null, 0, null]);
});

test("get_grant gives a forecast's dates where search does, and marks a list of attachments that were not read", async () => {
  const forecast = await data("get_grant", {opportunity_id: 105});
  const [row] = (await data("search_grants", {keywords: '"FC-27-01"'})).results;
  for (const field of ["estimated_post_date", "estimated_close_date"]) assert.deepEqual([forecast[field], forecast.forecast[field]], [row[field], row[field]]);
  assert.deepEqual([forecast.estimated_post_date, forecast.estimated_close_date], ["2027-02-01", "2027-04-01"]);
  assert.ok(!("estimated_close_date" in await data("get_grant", {opportunity_id: 101})));
  // 107 is closed and 109 archived; 106 is a forecast with no files.
  for (const opportunity_id of [107, 109]) {
    const {total, covered, files} = (await data("get_grant", {opportunity_id})).attachments;
    assert.deepEqual([total, covered, files], [0, false, []]);
  }
  for (const opportunity_id of [101, 106]) assert.ok(!("covered" in (await data("get_grant", {opportunity_id})).attachments));
});

test("a date error says a year is taken too, and one out of range is said to be", async () => {
  for (const [name, more] of [["search_grants", {}], ["summarize_grants", {group_by: "status"}]] as const) {
    for (const field of ["posted_from", "posted_to", "closing_from", "closing_to"]) {
      assert.equal(await refused(name, {...more, [field]: "June 2026"}), `${field} must use YYYY-MM-DD or YYYY format, e.g. 2026-04-16 or 2026 (got 'June 2026').`);
      for (const year of ["9999", "0000", "1899"]) assert.equal(await refused(name, {...more, [field]: year}), `${field}: the year is out of range (got '${year}'). Use a year from 1900 to 2099, or a date as YYYY-MM-DD.`);
      await data(name, {...more, [field]: "2026"});
    }
  }
});
