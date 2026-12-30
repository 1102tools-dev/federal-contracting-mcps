// What answers say about their own limits: forecasts past their dates, groups
// that overlap, filters that leave records out, text the file cuts off, and an
// old file. From the first bug-hunt round (servers/grants-gov-mcp/testing.md).
import assert from "node:assert/strict";
import {after, before, mock, test} from "node:test";
import {TOOLS, maybeCut} from "../src/tools.ts";
import {callTool} from "../src/worker.ts";
import {d1} from "./d1.ts";
import {NOON, TODAY, addGrant, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());

const ALL = ["posted", "forecasted", "closed", "archived"];
const data = async (name: string, args: Record<string, unknown> = {}, sqlite = buildDatabase()) => {
  const result = await callTool(name, args, {DB: d1(sqlite)} as any) as any;
  assert.equal(result.isError, false, result.content[0].text);
  return result.structuredContent;
};
const says = (answer: any, pattern: RegExp) => answer.notes.some((note: string) => pattern.test(note));
const DOI = {top_agency_code: "DOI", top_agency_name: "Department of the Interior"};

test("closing_soonest lists forecasts whose estimated date has passed after those still ahead, marked and counted (they came first)", async () => {
  const sqlite = buildDatabase();
  for (const [id, est_close_date] of [[201, "2019-06-15"], [202, "2026-12-28"], [203, TODAY]] as const) {
    addGrant(sqlite, {id, number: `F-${id}`, title: "Late forecast", record_type: "forecast", post_date: "2019-01-01", est_close_date});
  }
  const answer = await data("search_grants", {statuses: ["forecasted"]}, sqlite);
  assert.deepEqual(answer.results.map((g: any) => g.opportunity_id), [203, 105, 106, 202, 201]);
  assert.ok(answer.notes.includes("2 of the matches are forecasts whose estimated close dates have already passed. Grants.gov still lists them as forecasts; they come after the opportunities with dates still ahead."));
  const passed = " That estimated close date has already passed, so this forecast may be out of date.";
  assert.deepEqual(answer.results.map((g: any) => g.notes[0].endsWith(passed)), [false, false, false, true, true]);
  // Open opportunities with no close date stay ahead of them, and posted ones alone sort as before.
  assert.deepEqual((await data("search_grants", {}, sqlite)).results.map((g: any) => g.opportunity_id), [101, 104, 102, 203, 105, 106, 103, 202, 201]);
  const posted = await data("search_grants", {statuses: ["posted"]}, sqlite);
  assert.deepEqual(posted.results.map((g: any) => g.opportunity_id), [101, 104, 102, 103]);
  assert.ok(!says(posted, /forecast/));
  assert.ok(!says(await data("search_grants"), /already passed/));
});

test("agency counts are whole departments and equal a search for each (the Office of Science was apart from Energy)", async () => {
  const answer = await data("summarize_grants", {group_by: "agency", statuses: ALL});
  assert.deepEqual(answer.groups.map((g: any) => [g.value, g.label, g.count]),
    [["HHS", "Department of Health and Human Services", 5], ["DOE", "Department of Energy", 4], ["DOI", "Department of the Interior", 2]]);
  for (const {value, label, count} of answer.groups) {
    for (const agency of [value, label]) assert.equal((await data("search_grants", {agency, statuses: ALL})).total_matches, count, agency);
  }
  assert.ok(says(answer, /^Each group is a whole department or independent agency, .*No opportunity is in two groups\.$/));
});

test("sub-agency counts equal a search for each code, and the answer says they overlap (USAID gave 763 of 3,074)", async () => {
  const sqlite = buildDatabase();
  for (const [id, agency_code] of [[301, "DOI"], [302, "DOI-BOR"], [303, "DOI-BOR"], [304, "DOI-BOR-GP"]] as const) {
    addGrant(sqlite, {id, number: `I-${id}`, title: "Water", agency_code, agency_name: agency_code === "DOI" ? "Department of the Interior" : agency_code, ...DOI, post_date: "2026-12-01"});
  }
  const answer = await data("summarize_grants", {group_by: "sub_agency", statuses: ALL}, sqlite);
  const row = (code: string) => answer.groups.find((g: any) => g.value === code);
  assert.deepEqual(row("DOI"), {value: "DOI", label: "Department of the Interior", count: 6, part_of: null});
  assert.deepEqual([row("DOI-BOR").count, row("DOI-BOR").part_of, row("DOI-BOR-GP").part_of, row("PAMS-SC").part_of], [3, "DOI", "DOI-BOR", "DOE"]);
  for (const {value, count} of answer.groups) assert.equal((await data("search_grants", {agency: value, statuses: ALL}, sqlite)).total_matches, count, value);
  assert.match(answer.notes[0], /^Each count includes the offices under that agency, .*Groups overlap: .*don't add the counts together; total_matches is the total\.$/);
  // other_count is what no shown group holds, so nothing is counted twice: 16 records, 6 in DOI and 1 with no agency.
  const one = await data("summarize_grants", {group_by: "sub_agency", statuses: ALL, top: 1}, sqlite);
  assert.deepEqual([one.total_matches, one.groups[0].value, one.other_count], [16, "DOI", 9]);
  assert.ok(says(one, /other_count is how many opportunities are in none of them/));
});

test("min_award_ceiling 0 leaves nothing out, and a higher one says how many had no ceiling (0 dropped blanks without a word)", async () => {
  for (const [tool, extra] of [["search_grants", {}], ["summarize_grants", {group_by: "category"}]] as const) {
    const none = await data(tool, {...extra, min_award_ceiling: 0});
    assert.deepEqual([none.total_matches, says(none, /ceiling/)], [6, false]);
    const some = await data(tool, {...extra, min_award_ceiling: 1});
    assert.equal(some.total_matches, 4);
    assert.ok(some.notes.includes("min_award_ceiling left out 2 opportunities that match the other filters but give no award ceiling (blank, $0, or a placeholder such as $1 or $999,999,999)."));
  }
  assert.ok(!says(await data("search_grants", {min_award_ceiling: 1, keywords: "solar"}), /left out/));
});

test("a blank keywords, agency or assistance_listing is left out of the search, and the answer says so", async () => {
  for (const field of ["keywords", "agency", "assistance_listing"]) {
    for (const blank of ["", "  "]) {
      const answer = await data("search_grants", {[field]: blank});
      assert.equal(answer.total_matches, 6);
      assert.ok(answer.notes.includes(`${field} was blank, so it was left out of the search.`));
    }
  }
  assert.ok(!says(await data("search_grants", {keywords: null}), /blank/));
});

test("a posted grant's contact says the file has no separate name or phone; a forecast's gives them", async () => {
  const sqlite = buildDatabase();
  sqlite.exec("UPDATE grants SET contact_name = 'Pat Doe', contact_phone = '555-0100' WHERE id = 105");
  const posted = await data("get_grant", {opportunity_id: 101}, sqlite);
  assert.equal(posted.contact.note, "Grants.gov's daily file has separate contact name and phone fields for forecasts only. If text does not give them, see the opportunity's Grants.gov page: https://www.grants.gov/search-results-detail/101");
  const forecast = await data("get_grant", {opportunity_id: 105}, sqlite);
  assert.deepEqual([forecast.contact.name, forecast.contact.phone, forecast.contact.note], ["Pat Doe", "555-0100", undefined]);
  assert.ok((await data("get_data_status")).limitations.some((text: string) => /separate contact name and phone fields for forecasts only/.test(text)));
});

test("a text at the file's length limit is marked as possibly cut off, with the Grants.gov link", async () => {
  const sqlite = buildDatabase();
  const set = (column: string, text: string) => sqlite.prepare(`UPDATE grants SET ${column} = ? WHERE id = 101`).run(text);
  set("description", `${"word ".repeat(3599)}Patri`);
  set("title", "x".repeat(255));
  const grant = await data("get_grant", {opportunity_id: 101}, sqlite);
  assert.ok(says(grant, /^description may be cut off: .* https:\/\/www\.grants\.gov\/search-results-detail\/101$/));
  assert.ok(says(grant, /^The title may be cut off/));
  assert.ok(says({notes: (await data("search_grants", {keywords: "PAR-26-001"}, sqlite)).results[0].notes}, /^The title may be cut off/));
  assert.ok(!says(await data("get_grant", {opportunity_id: 102}), /cut off/));
  // The file spells an apostrophe with six or seven characters, and those count.
  assert.equal(maybeCut("title", "President\u2019s ".repeat(20).trimEnd()), true);
  assert.equal(maybeCut("title", "Presidents ".repeat(20).trimEnd()), false);
  assert.equal(maybeCut("description", `${"word ".repeat(3599)}end.`), false, "a finished sentence");
  assert.equal(maybeCut("description", null), false);
});

test("few or no keyword matches: the answer says attachments are not searched", async () => {
  const note = /not attachments\. Grants\.gov's own search also reads attachments/;
  assert.ok(says(await data("search_grants", {keywords: "broadband"}), note));
  assert.ok(says(await data("search_grants", {keywords: "cancer"}), note));
  assert.ok(!says(await data("search_grants"), note));
  const sqlite = buildDatabase();
  for (let i = 0; i < 10; i++) addGrant(sqlite, {id: 400 + i, number: `B-${i}`, title: "Broadband", post_date: "2026-12-01"});
  assert.ok(!says(await data("search_grants", {keywords: "broadband"}, sqlite), note));
});

test("a file two or more days old is called out of date; the day-old one of a normal morning is not", async () => {
  const at = async (time: string, name: string, args = {}) => {
    mock.timers.setTime(Date.parse(time));
    try { return await data(name, args); } finally { mock.timers.setTime(NOON); }
  };
  const warning = "This data is out of date: it is from Grants.gov's file of 2026-12-29, 2 days ago, and a new file normally comes out every day. Newer opportunities and changes are missing; check Grants.gov.";
  // The file's own day, just after midnight, before the morning's load, and late that evening.
  for (const time of ["2026-12-29T17:00:00Z", "2026-12-30T05:01:00Z", "2026-12-30T10:00:00Z", "2026-12-31T04:59:00Z"]) {
    assert.equal((await at(time, "get_data_status")).warning, undefined, time);
    assert.ok(!says(await at(time, "search_grants"), /out of date/), time);
  }
  assert.equal((await at("2026-12-31T05:01:00Z", "get_data_status")).warning, warning);
  for (const [name, args] of [["search_grants", {}], ["summarize_grants", {group_by: "status"}], ["get_grant", {opportunity_id: 101}], ["get_grant", {opportunity_number: "DUP-1"}]] as const) {
    assert.ok((await at("2026-12-31T05:01:00Z", name, args)).notes.includes(warning), name);
  }
});

const HHS = {top_agency_code: "HHS", top_agency_name: "Department of Health and Human Services"};
const NIH = {agency_code: "HHS-NIH11", agency_name: "National Institutes of Health", ...HHS};
const ED = {top_agency_code: "ED", top_agency_name: "Department of Education"};
const LABOR = {top_agency_code: "DOL", top_agency_name: "Department of Labor"};
const found = async (agency: string, sqlite: ReturnType<typeof buildDatabase>) =>
  (await data("search_grants", {agency, statuses: ALL}, sqlite)).results.map((g: any) => g.opportunity_id).sort((a: number, b: number) => a - b);

test("Education's opportunities filed under Labor are found under both, counted in both, and the answer says so (they were missed)", async () => {
  const sqlite = buildDatabase();
  addGrant(sqlite, {id: 501, number: "ED-1", title: "Reading", agency_code: "ED", agency_name: "Department of Education", ...ED, post_date: "2026-12-01"});
  addGrant(sqlite, {id: 502, number: "ED-2", title: "Upward Bound", agency_code: "DOL-OPE", agency_name: "Office of Postsecondary Education", ...LABOR, post_date: "2026-12-01"});
  addGrant(sqlite, {id: 503, number: "L-1", title: "Mine safety", agency_code: "DOL-MSHA", agency_name: "Mine Safety and Health Administration", ...LABOR, post_date: "2026-12-01"});
  assert.deepEqual([await found("Department of Education", sqlite), await found("DOL", sqlite), await found("DOL-OPE", sqlite)], [[501, 502], [502, 503], [502]]);
  const answer = await data("search_grants", {agency: "ED"}, sqlite);
  assert.ok(answer.notes.includes("1 of the matches is a Department of Education opportunity that Grants.gov files under other departments' codes (DOL-OPE)."));
  assert.ok(!says(await data("search_grants", {agency: "ED", keywords: "reading"}, sqlite), /files under other departments/), "none among the matches");
  const departments = await data("summarize_grants", {group_by: "agency", statuses: ALL}, sqlite);
  const count = (code: string) => departments.groups.find((g: any) => g.value === code).count;
  assert.deepEqual([count("ED"), count("DOL")], [2, 2]);
  assert.ok(departments.notes.includes("Each group is a whole department or independent agency, with every office under it. "
    + "1 Department of Education opportunity that Grants.gov files under another department is counted in both groups; no other is in two."));
  // What no shown group holds: HHS 5, DOE 4, then DOI and DOL or ED.
  const top = await data("summarize_grants", {group_by: "agency", statuses: ALL, top: 4}, sqlite);
  assert.deepEqual([top.distinct_values, top.groups.map((g: any) => g.value), top.other_count], [5, ["HHS", "DOE", "DOI", "DOL"], 1]);
  const offices = await data("summarize_grants", {group_by: "sub_agency", statuses: ALL}, sqlite);
  assert.deepEqual(offices.groups.filter((g: any) => /^(?:ED|DOL)/.test(g.value)).map((g: any) => [g.value, g.count, g.part_of]), [["ED", 2, null], ["DOL-MSHA", 1, null], ["DOL-OPE", 1, null]]);
  assert.ok(says(offices, /The Department of Education's count includes its opportunities that Grants\.gov files under other departments\.$/));
});

test("an NIH institute given as agency finds the opportunities that name it or have its listing (the note's advice found 0 of 11)", async () => {
  const sqlite = buildDatabase();
  for (const [id, title, cfda] of [[511, "Notice from NIGMS", []], [512, "National Institute of General Medical Sciences awards", []], [513, "Fellowships", ["93.242", "93.859"]], [514, "Other", ["93.242"]]] as const) {
    addGrant(sqlite, {id, number: `N-${id}`, title, ...NIH, post_date: "2026-12-01", cfda: [...cfda]});
  }
  addGrant(sqlite, {id: 515, number: "F-1", title: "With NIGMS", agency_code: "HHS-FDA", agency_name: "Food and Drug Administration", ...HHS, post_date: "2026-12-01"});
  for (const agency of ["NIGMS", "National Institute of General Medical Sciences", "NIH NIGMS"]) assert.deepEqual(await found(agency, sqlite), [511, 512, 513], agency);
  assert.deepEqual(await found("NIGMS and FDA", sqlite), [103, 105, 511, 512, 513, 515]);
  assert.ok((await data("search_grants", {agency: "NIGMS"}, sqlite)).notes.includes("National Institute of General Medical Sciences (NIGMS) has no agency code on Grants.gov. "
    + "Its opportunities are filed under National Institutes of Health, Department of Health and Human Services (HHS-NIH11); those that name it or have its assistance listing (93.859) are included. "
    + "Any that do not are missing: for everything filed there, use that code."));
  const groups = await data("summarize_grants", {agency: "NIGMS", group_by: "sub_agency", statuses: ALL}, sqlite);
  assert.deepEqual([groups.groups[0].count, says(groups, /finds for its code/)], [3, false]);
});

test("an office that is only named in the text is found there: EERE, Office of Minority Health, CESU (each gave zero)", async () => {
  const sqlite = buildDatabase();
  const add = (id: number, title: string, agency_code: string, top_agency_code: string) => addGrant(sqlite, {id, number: `T-${id}`, title, agency_code, agency_name: agency_code, top_agency_code, top_agency_name: top_agency_code, post_date: "2026-12-01"});
  add(521, "The Office of Energy Efficiency and Renewable Energy, wind", "DOE-GFO", "DOE");
  add(522, "EERE vehicles", "DOE-NETL", "DOE");
  add(523, "EERE Exchange", "DOE-ARPAE", "DOE");
  add(524, "Office of Minority Health lupus program", "HHS-OPHS", "HHS");
  add(525, "Titles X", "HHS-OPHS", "HHS");
  add(526, "Cooperative Ecosystem Studies Unit, Great Basin", "DOI-NPS", "DOI");
  add(527, "CESUs", "DOD-COE", "DOD");
  assert.deepEqual([await found("EERE", sqlite), await found("Office of Energy Efficiency & Renewable Energy", sqlite)], [[521, 522], [521, 522]]);
  assert.deepEqual([await found("Office of Minority Health", sqlite), await found("CESU", sqlite), await found("CESUs", sqlite)], [[524], [526, 527], [526, 527]]);
  assert.ok((await data("search_grants", {agency: "CESU"}, sqlite)).notes.includes("Cooperative Ecosystem Studies Units (CESU) has no agency code on Grants.gov. Opportunities of any agency that name it are included."));
});

test("a list of agencies and a name too general are said to be read so", async () => {
  const both = await data("search_grants", {agency: "NIH and DOE", statuses: ALL});
  assert.equal(both.total_matches, 7);
  assert.ok(both.notes.includes("agency 'NIH and DOE' was read as a list, and opportunities from any agency in it are included: Department of Energy (DOE); "
    + "National Institutes of Health, Department of Health and Human Services (HHS-NIH11), with the offices under them."));
  assert.ok(says(await data("search_grants", {agency: "NIH and Narnia"}), / Nothing matched 'Narnia'\.$/));
  const general = await data("search_grants", {agency: "service"});
  assert.equal(general.total_matches, 0);
  assert.ok(general.notes.includes("agency 'service' is too general, so it matched nothing: many agencies have such words in their names. Give a full name, an abbreviation or a code, e.g. Forest Service, NIH or HHS-FDA."));
});

test("the descriptions say how keywords and agencies are read now", async () => {
  for (const name of ["search_grants", "summarize_grants"]) {
    const {keywords, agency} = TOOLS.find(tool => tool.name === name)!.inputSchema.properties as any;
    assert.doesNotMatch(keywords.description, /matched loosely/);
    for (const text of ["plural or singular", "educat*", "cancer -lung"]) assert.ok(keywords.description.includes(text), text);
    assert.match(agency.description, /"NIH and NSF" means both/);
  }
});
