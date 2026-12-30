// Findings of an outside test of the live server: symbols in keywords, values summaries give
// that search refused, placeholder award ceilings, and what an answer left unsaid.
import assert from "node:assert/strict";
import {after, before, mock, test} from "node:test";
import {callResult} from "../../shared/edge.ts";
import {keywordQuery} from "../src/keywords.ts";
import {agreedTitle} from "../src/listings.ts";
import {callTool} from "../src/worker.ts";
import {attachmentsD1, buildAttachments} from "./attachments-fixture.ts";
import {d1} from "./d1.ts";
import {NOON, addGrant, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());

const ALL = ["posted", "forecasted", "closed", "archived"];
const call = async (name: string, args: Record<string, unknown>, sqlite = buildDatabase()) => await callTool(name, args, {DB: d1(sqlite), ATTACHMENTS_DB: attachmentsD1()} as any) as any;
const data = async (name: string, args: Record<string, unknown> = {}, sqlite?: ReturnType<typeof buildDatabase>) => {
  const result = await call(name, args, sqlite);
  assert.equal(result.isError, false, result.content[0].text);
  return result.structuredContent;
};
const refused = async (name: string, args: Record<string, unknown>) => {
  const result = await call(name, args);
  assert.equal(result.isError, true);
  assert.equal(callResult(JSON.stringify({jsonrpc: "2.0", id: 1, result})).result, "bad_input");
  return result.content[0].text as string;
};
const ids = (answer: any) => answer.results.map((grant: any) => grant.opportunity_id) as number[];
const PERCENT = " The percent sign is not searchable, so any mention of the number matches.";
const IGNORED = "*, ?, ^ and ~ were ignored inside or before a word in keywords; only a * at the end of a word works, for every word that starts that way.";

test("--word, and a longer dash right before a word, leave it out as -word does (health --cancer found 78, both required)", () => {
  for (const [typed, same] of [["health --cancer", "health -cancer"], ["health ---cancer", "health -cancer"], ["health \u2013cancer", "health -cancer"], ["health \u2014cancer", "health -cancer"], ["health \u2014\u2014cancer", "health -cancer"],
    ['health --"lung cancer"', 'health -"lung cancer"'], ["health --(cancer lung)", "health -(cancer lung)"], ["(--cancer) health", "(-cancer) health"], ["COVID --19", "COVID 19"]]) {
    assert.equal(keywordQuery(typed).match, keywordQuery(same).match, typed);
  }
  assert.ok(keywordQuery("health --cancer").notes.includes('Opportunities that mention "cancer" were left out.' as any));
  for (const keywords of ["--cancer", "\u2014cancer"]) assert.throws(() => keywordQuery(keywords), /keywords only says what to leave out\./);
  // With a space after it, or inside a word, it is a dash.
  for (const keywords of ["health -- cancer", "health \u2014 cancer", "health--cancer", "health\u2014cancer"]) assert.doesNotMatch(keywordQuery(keywords).match, / NOT /, keywords);
});

test("can?cer is cancer, like can*cer, can^cer and can~cer (it found 0)", () => {
  for (const keywords of ["can?cer", "can*cer", "can^cer", "can~cer", '"can?cer"']) {
    const {match, notes} = keywordQuery(keywords);
    assert.equal(match, keywordQuery("cancer").match, keywords);
    assert.ok(notes.includes(IGNORED as any), keywords);
  }
  // Where the file lost an apostrophe or a dash, there are two words.
  assert.match(keywordQuery("Program?Improving").match, /"Program Improving"/);
  assert.deepEqual(keywordQuery("What is there for cancer?").notes.filter(text => text.startsWith("?")), []);
});

test("a symbol before a word is said to be ignored, whichever it is (only * was)", () => {
  for (const symbol of ["*", "?", "^", "~"]) {
    const {match, notes} = keywordQuery(`${symbol}cancer`);
    assert.equal(match, keywordQuery("cancer").match);
    assert.deepEqual(notes, [IGNORED], symbol);
    assert.equal(keywordQuery(`${symbol}non-profit`).match, keywordQuery("non-profit").match);
  }
});

test("a symbol that changes the meaning and is not searched is named", () => {
  const said = (keywords: string) => keywordQuery(keywords).notes.filter(note => note.startsWith("Symbols beside")).map(note => note.replace("Symbols beside a word or number are not searched: ", ""));
  for (const [keywords, expected] of [["10%", '"10%" was looked for as "10" or "10 percent".' + PERCENT], ['"10%"', '"10%" was looked for as "10" or "10 percent".' + PERCENT], ["10 % match", '"10 %" was looked for as "10" or "10 percent".' + PERCENT],
    ["C++", '"C++" was looked for as "C".'], ["C# training", '"C#" was looked for as "C".'], ["$25,000", '"$25,000" was looked for as "25,000".'], ["<$500", '"<$500" was looked for as "500".'],
    ["65+ adults", '"65+" was looked for as "65".'], ["@home", '"@home" was looked for as "home".'], ["#STEM", '"#STEM" was looked for as "STEM".'],
    ['C++ "up to $500"', '"C++" was looked for as "C"; "$500" was looked for as "500".']] as const) assert.deepEqual(said(keywords), [expected], keywords);
  // Nothing is lost here: the parts are looked for side by side, "#" says "number", and the phrase is also looked for with "percent".
  for (const keywords of ["R&D", "food&nutrition", "CFDA #84.215", "CFDA#84.215", "FOA# PAR-25-243", "#PAR-25-243", '"10% de minimis"', "10 percent", "grants@nih.gov", "health +cancer", "25,000"]) assert.deepEqual(said(keywords), [], keywords);
});

test("10% finds what 10 does, those that say 10 percent first; dollar amounts and 15 percent are as before", async () => {
  const sqlite = buildDatabase();
  for (const [id, description] of [[301, "10 schools 10 10"], [302, "A share of 10 percent"], [303, "10 clinics 10 10"]] as const) addGrant(sqlite, {id, number: `P-${id}`, title: "Study", post_date: "2026-12-02", description});
  for (const keywords of ["10%", "10 %", "10 percent", '"10%"']) {
    const found = ids(await data("search_grants", {keywords}, sqlite));
    assert.equal(found[0], 302, keywords);
    assert.deepEqual([...found].sort(), ids(await data("search_grants", {keywords: "10"}, sqlite)).sort(), keywords);
  }
  assert.equal(keywordQuery("15%").match, keywordQuery("15 percent").match);
  assert.equal(keywordQuery("$25,000").match, keywordQuery("25,000").match);
});

test("every value summarize_grants gives is one search_grants takes, with the same count (instrument codes and years were refused)", async () => {
  const filters: Record<string, (value: string) => object> = {
    agency: agency => ({agency}), sub_agency: agency => ({agency}), funding_instrument: value => ({funding_instruments: [value]}), eligibility: value => ({eligibility: [value]}), category: value => ({categories: [value]}),
    status: value => ({statuses: [value]}), posted_year: value => ({posted_from: value, posted_to: value}), assistance_listing: assistance_listing => ({assistance_listing}),
  };
  for (const [group_by, filter] of Object.entries(filters)) {
    const {groups} = await data("summarize_grants", {group_by, statuses: ALL});
    assert.ok(groups.length > 1);
    for (const {value, count} of groups) assert.equal((await data("search_grants", {statuses: ALL, ...filter(value)})).total_matches, count, `${group_by} ${value}`);
  }
  const {notes, total_matches} = await data("search_grants", {funding_instruments: ["ca", "G", "grant"]});
  assert.equal(total_matches, (await data("search_grants", {funding_instruments: ["cooperative_agreement", "grant"]})).total_matches);
  assert.ok(notes.includes("funding_instruments was read as: 'CA' as cooperative_agreement; 'G' as grant."));
  const years = (await data("search_grants", {posted_from: "2026", posted_to: "2026"})).notes;
  assert.ok(years.includes("posted_from '2026' was read as 2026-01-01.") && years.includes("posted_to '2026' was read as 2026-12-31."));
  assert.match(await refused("search_grants", {funding_instruments: ["X"]}), /'funding_instruments' must be one of: grant, cooperative_agreement, procurement_contract, other, G, CA, PC, O \(got 'X'\)\./);
});

test("an empty list of statuses for attachments says what leaving it out does", async () => {
  assert.match(await refused("search_attachments", {keywords: "budget", statuses: []}),
    /'statuses' was passed as an empty list\. Leave it out to search posted and forecasted opportunities, which are all it takes\.$/);
});

test("an attachment asked for on a closed or archived opportunity is refused with the reason (it was null without one)", async () => {
  assert.equal(await refused("get_grant", {opportunity_id: 107, attachment_index: 0}), "Error executing tool get_grant: attachment_index supports only open and forecasted opportunities: the text of attachments covers those only, and this one is closed. "
    + "Open its attachments on its Grants.gov page: https://www.grants.gov/search-results-detail/107 (leave out attachment_index to read the rest of the record here).");
  assert.match(await refused("get_grant", {opportunity_id: 109, attachment_filename: "NOFO.pdf"}), /attachment_filename supports only open and forecasted opportunities: .* this one is archived\./);
  // As a position that is not there is, on an open one.
  assert.match(await refused("get_grant", {opportunity_id: 101, attachment_index: 99}), /attachment_index 99 is out of range/);
  assert.ok((await data("get_grant", {opportunity_id: 107})).notes.some((text: string) => /^Attachments are read for open and forecasted/.test(text)));
});

test("a number too large for any setting is said to be out of range", async () => {
  for (const name of ["opportunity_id", "attachment_index", "attachment_offset"]) {
    assert.match(await refused("get_grant", {opportunity_id: 101, attachment_index: 0, [name]: 99999999999999999999n}), new RegExp(`'${name}' is out of range: the number is too large \\(got 9{20}\\)\\.`));
  }
});

test("largest_award puts placeholder ceilings with those not stated, and says so ($999,999,999 came first)", async () => {
  const sqlite = buildDatabase();
  for (const [id, award_ceiling] of [[401, 999_999_999], [402, 1], [403, 999_999], [404, 99_999_999]] as const) addGrant(sqlite, {id, number: `L-${id}`, title: "Lake study", post_date: "2026-12-02", award_ceiling});
  const answer = await data("search_grants", {sort: "largest_award"}, sqlite);
  assert.deepEqual(ids(answer), [104, 102, 403, 101, 105, 404, 402, 401, 103, 106]);
  assert.ok(answer.notes.includes("3 of the matches have an award ceiling that looks like a placeholder, such as $1 or $999,999,999, so they were sorted as not stated, after every stated ceiling."));
  // None stated is null, whether the file has nothing, $0 or a placeholder, which is named.
  assert.deepEqual(answer.results.map((grant: any) => grant.award_ceiling), [25_000_000, 2_000_000, 999_999, 500_000, 300_000, null, null, null, null, null]);
  const filled = answer.results.find((grant: any) => grant.opportunity_id === 401);
  assert.ok(filled.notes.includes("Grants.gov has $999,999,999 as the award ceiling, which looks like a placeholder, so award_ceiling is null here: none stated."));
  for (const args of [{sort: "newest"}, {sort: "largest_award", keywords: "solar"}]) assert.ok(!(await data("search_grants", args, sqlite)).notes.some((text: string) => /placeholder/.test(text)));
});

test("an assistance listing is labelled with its title when enough descriptions agree on one, and with its number when not", async () => {
  const sqlite = buildDatabase();
  const add = (id: number, number: string, description: string) => addGrant(sqlite, {id, number: `T-${id}`, title: "Program", post_date: "2026-12-02", cfda: [number], description});
  ["CFDA Number: 19.040 - Public Diplomacy Programs Date Opened: May", "CFDA 19.040 \u2013 Public Diplomacy Programs. Apply", "19.040, Public Diplomacy Programs", "19.040 Public Diplomacy Program", "19.040: Public Diplomacy Programs (PDP)", "CFDA 19.040 ELIGIBILITY Eligibility is limited"]
    .forEach((text, i) => add(501 + i, "19.040", text));
  add(520, "45.024", "Listing 45.024 Promotion of the Arts");
  const {groups} = await data("summarize_grants", {group_by: "assistance_listing"}, sqlite);
  const row = (value: string) => groups.find((group: any) => group.value === value);
  assert.deepEqual(row("19.040"), {value: "19.040", label: "Public Diplomacy Programs", count: 6});
  assert.equal(row("45.024").label, "45.024", "one description is not enough");
  assert.equal(row("93.103").label, "93.103");
  // The law cited after the number is not the program.
  assert.equal(agreedTitle(Array(6).fill(", Fish and Wildlife Coordination Act of 1934, Public Law 85-624")), null);
});

test("newest_announcement in attachment search gives the day the file was replaced too", async () => {
  const at = async (dates: object) => {
    const files = [{opportunity_id: 101, name: "Revised.pdf", folder: "Full Announcement", text: "Budget rules, new.", announcement_rank: 1, marked_up: 0, ...dates},
      {opportunity_id: 101, name: "First.pdf", folder: "Full Announcement", text: "Budget rules, old.", created: "2026-07-09", announcement_rank: 2, marked_up: 0}];
    const env = {DB: d1(buildDatabase()), ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", files, {schema_version: "3"}))};
    return (await callTool("search_attachments", {keywords: "budget"}, env as any) as any).structuredContent.results[0].newest_announcement;
  };
  assert.deepEqual(await at({created: "2026-07-09", updated: "2026-10-09"}), {position: 0, name: "Revised.pdf", created: "2026-07-09", updated: "2026-10-09"});
  assert.deepEqual(await at({created: "2026-10-09", updated: null}), {position: 0, name: "Revised.pdf", created: "2026-10-09"});
});

test("the note on versions gives the day a file was replaced, not only the day it was first added (361754 gave July for a file of October)", async () => {
  const at = async (dates: object) => {
    const files = [{opportunity_id: 101, name: "Revised.pdf", folder: "Full Announcement", text: "New.", announcement_rank: 1, marked_up: 0, ...dates},
      {opportunity_id: 101, name: "First.pdf", folder: "Full Announcement", text: "Old.", created: "2026-07-09", announcement_rank: 2, marked_up: 0}];
    const env = {DB: d1(buildDatabase()), ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", files, {schema_version: "3"}))};
    return (await callTool("get_grant", {opportunity_id: 101}, env as any) as any).structuredContent.notes.find((text: string) => /more than one version/.test(text)) as string;
  };
  assert.match(await at({created: "2026-07-09", updated: "2026-10-09"}), /^This opportunity has more than one version of its announcement\. The newest is the attachment at position 0: Revised\.pdf, added 2026-07-09 and updated 2026-10-09\. Those marked/);
  assert.match(await at({created: "2026-10-09", updated: null}), /: Revised\.pdf, added 2026-10-09\. Those marked/);
});

test("closing_from and closing_to find forecasts by their estimated close date, marked as estimated (every forecast was left out)", async () => {
  const sqlite = buildDatabase();
  const add = (id: number, more: object) => addGrant(sqlite, {id, number: `C-${id}`, title: "Planned", record_type: "forecast", post_date: "2026-12-01", ...more});
  add(601, {est_close_date: "2027-01-15", est_post_date: "2027-01-02"});
  add(602, {est_close_date: "2027-03-31", archive_date: "2027-12-01"});
  add(603, {est_close_date: "2027-01-20", archive_date: "2026-12-01"}); // archived
  add(604, {});
  const find = async (args: object) => await data("search_grants", {closing_from: "2027-01-01", closing_to: "2027-04-01", ...args}, sqlite);
  const answer = await find({sort: "closing_soonest"});
  // Close dates first, then forecasts by their estimates.
  assert.deepEqual(ids(answer), [104, 102, 601, 602, 105]);
  assert.ok(answer.notes.includes("closing_from and closing_to leave out opportunities with no close date. Forecasts have only an estimated close date, which can change; those whose estimate is in the range are included."));
  const forecast = answer.results[2];
  assert.deepEqual([forecast.close_date, forecast.estimated_post_date, forecast.estimated_close_date], [null, "2027-01-02", "2027-01-15"]);
  assert.match(forecast.notes[0], /^This is a forecast, not an open opportunity\. .*Estimated close date: 2027-01-15\.$/);
  assert.ok(!("estimated_close_date" in answer.results[0]), "a posted opportunity has none");
  // Posted opportunities are found as before, and forecasts only where they are asked for.
  const posted = await find({statuses: ["posted"]});
  assert.deepEqual(ids(posted), [104, 102]);
  assert.ok(posted.notes.includes("closing_from and closing_to leave out opportunities with no close date."));
  assert.deepEqual(ids(await find({statuses: ["forecasted"]})), [601, 602, 105]);
  assert.deepEqual(ids(await find({statuses: ["forecasted"], closing_from: null, closing_to: "2027-02-01"})), [601]);
  assert.deepEqual(ids(await find({statuses: ALL})).sort(), [102, 104, 105, 601, 602]);
  assert.equal((await data("summarize_grants", {group_by: "status", closing_from: "2027-01-01", closing_to: "2027-04-01"}, sqlite)).total_matches, 5);
  // The whole record has them in its forecast object and, as here, beside the other dates.
  const record = await data("get_grant", {opportunity_id: 601}, sqlite);
  assert.deepEqual([record.estimated_close_date, record.forecast.estimated_close_date], ["2027-01-15", "2027-01-15"]);
});
