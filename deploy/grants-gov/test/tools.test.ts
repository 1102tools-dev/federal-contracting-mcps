// The four tools over the hand-made database (test/fixture.ts), with the clock
// held at noon US Eastern on its TODAY.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {after, before, mock, test} from "node:test";
import {callResult, mistakeIn} from "../../shared/edge.ts";
import {matchAgencies} from "../src/agencies.ts";
import {keywordQuery} from "../src/keywords.ts";
import {dumps} from "../src/pyjson.ts";
import {AGENCIES_SQL, TOOLS, easternToday, secondsLeftToday} from "../src/tools.ts";
import {callTool} from "../src/worker.ts";
import {d1} from "./d1.ts";
import {GRANTS, NOON, TODAY, addGrant, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());

const db = d1(buildDatabase());
const ALL = ["posted", "forecasted", "closed", "archived"];
const call = async (name: string, args: Record<string, unknown> = {}, DB: unknown = db) => await callTool(name, args, {DB} as any) as any;
const data = async (name: string, args: Record<string, unknown> = {}, DB: unknown = db) => {
  const result = await call(name, args, DB);
  assert.equal(result.isError, false, result.content[0].text);
  assert.equal(result.content[0].text, dumps(result.structuredContent, 2));
  return result.structuredContent;
};
const ids = async (args: Record<string, unknown>) => {
  const answer = await data("search_grants", args);
  assert.equal(answer.returned, answer.results.length);
  return answer.results.map((grant: any) => grant.opportunity_id) as number[];
};
const sorted = async (args: Record<string, unknown>) => (await ids(args)).sort((a, b) => a - b);
const errorText = async (name: string, args: Record<string, unknown>) => {
  const result = await call(name, args);
  assert.equal(result.isError, true, JSON.stringify(result.structuredContent));
  assert.equal(result.structuredContent, undefined);
  const prefix = `Error executing tool ${name}: `;
  assert.ok(result.content[0].text.startsWith(prefix));
  return result.content[0].text.slice(prefix.length) as string;
};

// ---------- agency list ----------

test("the agency list steps through the index, one record for each code, and never reads the whole table", () => {
  const sqlite = buildDatabase();
  sqlite.exec("CREATE INDEX grants_agency ON grants (agency_code, archive_date, record_type, close_date)"); // the loader's
  assert.deepEqual(sqlite.prepare(AGENCIES_SQL).all(), sqlite.prepare("SELECT agency_code AS code, MAX(agency_name) AS name, MAX(top_agency_code) AS top, "
    + "MAX(top_agency_name) AS topName FROM grants WHERE agency_code IS NOT NULL GROUP BY agency_code ORDER BY 1").all());
  const plan = sqlite.prepare(`EXPLAIN QUERY PLAN ${AGENCIES_SQL}`).all().map(row => String(row.detail));
  assert.ok(plan.some(step => step.includes("grants_agency")), plan.join("; "));
  assert.ok(!plan.some(step => /^SCAN (?:g|grants)\b/.test(step)), plan.join("; "));
});

// ---------- status ----------

test("statuses follow the dates: archived, forecasted, closed, posted, each through its last day", async () => {
  // 101 closes today and 104 archives today: both still open. 107 closed and 108 archived yesterday.
  assert.deepEqual(await sorted({statuses: ["posted"]}), [101, 102, 103, 104]);
  assert.deepEqual(await sorted({statuses: ["forecasted"]}), [105, 106]);
  assert.deepEqual(await sorted({statuses: ["closed"]}), [107]);
  assert.deepEqual(await sorted({statuses: ["archived"]}), [108, 109, 110, 111, 112]);
  assert.deepEqual(await sorted({}), [101, 102, 103, 104, 105, 106]);
});

test("every combination of statuses is the union of its parts, and each result carries its status", async () => {
  const one: Record<string, number[]> = {};
  for (const status of ALL) one[status] = await sorted({statuses: [status]});
  for (let mask = 1; mask < 16; mask++) {
    const statuses = ALL.filter((_, i) => mask & (1 << i));
    const answer = await data("search_grants", {statuses});
    assert.deepEqual(answer.results.map((g: any) => g.opportunity_id).sort(), statuses.flatMap(s => one[s]).sort(), statuses.join());
    assert.equal(answer.total_matches, answer.results.length);
    for (const grant of answer.results) assert.ok(one[grant.status].includes(grant.opportunity_id), `${grant.opportunity_id} ${grant.status}`);
  }
});

test("the date is US Eastern's, not UTC's, and statuses change at its midnight", async () => {
  assert.equal(easternToday(new Date("2026-12-30T04:59:59Z")), TODAY);
  assert.equal(easternToday(new Date("2026-12-30T05:00:00Z")), "2026-12-30");
  assert.equal(easternToday(new Date("2026-07-01T04:00:00Z")), "2026-07-01");
  assert.equal(secondsLeftToday(new Date("2026-12-30T04:59:00Z")), 60);
  assert.equal(secondsLeftToday(new Date("2026-12-30T05:00:00Z")), 86400);
  mock.timers.setTime(Date.parse("2026-12-30T04:59:59Z"));
  assert.deepEqual(await sorted({statuses: ["closed"]}), [107]);
  mock.timers.setTime(Date.parse("2026-12-30T05:00:00Z"));
  assert.deepEqual(await sorted({statuses: ["closed"]}), [101, 107]);
  assert.ok((await sorted({statuses: ["archived"]})).includes(104));
  mock.timers.setTime(NOON);
});

// ---------- search_grants ----------

test("a search result has every field, with labels for codes", async () => {
  const answer = await data("search_grants", {keywords: "rural"});
  assert.deepEqual(Object.keys(answer), ["total_matches", "returned", "offset", "next_offset", "sort", "data_as_of", "results", "notes"]);
  assert.deepEqual([answer.total_matches, answer.returned, answer.offset, answer.next_offset, answer.data_as_of], [1, 1, 0, null, TODAY]);
  assert.deepEqual(answer.results[0], {
    opportunity_id: 101, opportunity_number: "PAR-26-001", title: "Rural mental health research", status: "posted", record_type: "synopsis",
    agency: "National Institutes of Health", agency_code: "HHS-NIH11", top_agency: "Department of Health and Human Services",
    posted_date: "2026-11-01", close_date: TODAY, archive_date: "2027-01-28", last_updated: "2026-11-02",
    funding_instruments: ["Grant"], categories: ["Education", "Health"],
    eligibility: ["Public and State controlled institutions of higher education",
      "Nonprofits having a 501(c)(3) status with the IRS, other than institutions of higher education", "Private institutions of higher education"],
    assistance_listings: ["93.103", "93.242"], award_ceiling: 500000, award_floor: 100000, total_program_funding: 5000000, expected_awards: 10, cost_sharing: false,
    link: "https://www.grants.gov/search-results-detail/101", notes: [],
  });
});

test("forecasts and postings with no close date say so", async () => {
  const {results} = await data("search_grants", {});
  const notes = (id: number) => results.find((g: any) => g.opportunity_id === id).notes;
  assert.deepEqual(notes(105), ["This is a forecast, not an open opportunity. Estimated posting date: 2027-02-01. Estimated close date: 2027-04-01."]);
  assert.deepEqual(notes(106), ["This is a forecast, not an open opportunity. Estimated posting date: not given. Estimated close date: not given."]);
  assert.deepEqual(notes(103), ["No close date is given. The posting says: Accepted at any time."]);
});

test("keywords: every word, phrases, word endings, numbers, listings, other spellings", async () => {
  assert.deepEqual(await sorted({keywords: "health research"}), [101, 102], "health is in the agency's name");
  assert.deepEqual(await sorted({keywords: '"health research"'}), [101]);
  assert.deepEqual(await sorted({keywords: "school"}), [101, 105]);
  assert.deepEqual(await sorted({keywords: "PAR-26-002"}), [102]);
  assert.deepEqual(await sorted({keywords: "93.397"}), [102]);
  assert.deepEqual(await sorted({keywords: "golden field"}), [104]);
  for (const spelling of ["COVID19", "covid-19", "Covid 19"]) assert.deepEqual(await sorted({keywords: spelling}), [103], spelling);
  assert.deepEqual(await sorted({keywords: "cancer AND research"}), [102]);
  const or = await data("search_grants", {keywords: "cancer OR solar"});
  assert.equal(or.total_matches, 0);
  assert.ok(or.notes.some((n: string) => n.startsWith("OR was ignored in keywords")));
  assert.equal((await data("search_grants", {keywords: "  "})).total_matches, 6, "blank keywords are no filter");
});

test("nothing typed in keywords is read as query syntax", async () => {
  for (const keywords of ['"unclosed', "title:rural", "rural*", "(rural", "rural)", "^rural", "-rural", "a\u0000b", "'; DROP TABLE grants; --", "NEAR(a b)", '""rural""', "{x} : y", "+", '"', "AND"]) {
    const result = await call("search_grants", {keywords});
    if (result.isError) assert.match(result.content[0].text, /keywords (?:has no searchable words|only says what to leave out)/, keywords);
  }
  assert.equal(keywordQuery('rural "mental health" B2').match, '("rural" OR "rurals") AND ("mental health" OR "mental healths") AND "B2"');
  assert.equal(keywordQuery("co-operative").match, '("co operative" OR "co operatives" OR "cooperative" OR "cooperatives")');
  assert.equal(await errorText("search_grants", {keywords: "?!"}), "keywords has no searchable words. Use words or numbers, e.g. rural health.");
});

test("agency matches names, codes and departments, with the offices under them", async () => {
  const cases: [string, number[]][] = [["NIH", [101, 102, 110]], ["hhs-fda", [103, 105]], ["HHS", [101, 102, 103, 105, 110]], ["National Institutes of Health", [101, 102, 110]],
    ["Energy", [104, 106, 107, 108]], ["Department of Energy", [104, 106, 107, 108]], ["DOE", [104, 106, 107, 108]], ["Golden Field", [104]],
    ["Ocean Energy", [109, 112]], ["Dept. of the Interior", [109, 112]], ["Food and Drug", [103, 105]], ["Oce", [109, 112]]];
  for (const [agency, expected] of cases) assert.deepEqual(await sorted({agency, statuses: ALL}), expected, agency);
  const answer = await data("search_grants", {agency: "NIH"});
  assert.ok(answer.notes.includes("agency 'NIH' matched National Institutes of Health, Department of Health and Human Services (HHS-NIH11)."));
  // Several agencies: each is named with its code, and the note says how to narrow.
  const water = buildDatabase();
  for (const [id, agency_code, agency_name] of [[401, "DOI-BOR", "Water Office"], [402, "DOI-USGS1", "Water Survey"]] as const) {
    addGrant(water, {id, number: `W-${id}`, title: "Wells", agency_code, agency_name, top_agency_code: "DOI", top_agency_name: "Department of the Interior", post_date: "2026-12-01"});
  }
  assert.ok((await data("search_grants", {agency: "Water"}, d1(water))).notes.includes("agency 'Water' matched Water Office, Department of the Interior (DOI-BOR); "
    + "Water Survey, Department of the Interior (DOI-USGS1). For only one of these, use its code."));
  const none = await data("search_grants", {agency: "Atlantis"});
  assert.equal(none.total_matches, 0);
  assert.ok(none.notes.includes("No agency name or code matched 'Atlantis'. Try a department name, a sub-agency name or a code such as HHS-NIH11. Top-level codes: DOE, DOI, HHS, PAMS."));
  assert.deepEqual(matchAgencies("Treasury", [{code: "USDOT-IRS", name: "Internal Revenue Service", top: "USDOT", topName: "Department of the Treasury"},
    {code: "DOT-FAA", name: "FAA", top: "DOT", topName: "Department of Transportation"}]).codes, ["USDOT-IRS"]);
});

test("assistance_listing takes a whole number or a prefix", async () => {
  assert.deepEqual(await sorted({assistance_listing: "93.103"}), [101, 103, 105]);
  assert.deepEqual(await sorted({assistance_listing: "93"}), [101, 102, 103, 105]);
  assert.deepEqual(await sorted({assistance_listing: "93."}), [101, 102, 103, 105]);
  assert.deepEqual(await sorted({assistance_listing: "93.3"}), [102]);
  assert.deepEqual(await sorted({assistance_listing: "CFDA 81.087"}), [104]);
  assert.match(await errorText("search_grants", {assistance_listing: "health"}), /'health' is not a valid assistance listing number\. Use a number such as 93\.103/);
  assert.equal(await errorText("search_grants", {assistance_listing: 93}), "'assistance_listing' must be text (got 93).");
});

test("funding instruments, eligibility and categories: any listed value matches, codes or names", async () => {
  assert.deepEqual(await sorted({funding_instruments: ["cooperative_agreement"]}), [102, 103, 104]);
  assert.deepEqual(await sorted({funding_instruments: ["Cooperative Agreement", "grant"]}), [101, 102, 103, 104, 105, 106]);
  assert.deepEqual(await sorted({funding_instruments: ["other"], statuses: ALL}), [111, 112]);
  assert.deepEqual(await sorted({eligibility: ["06", "20"]}), [101, 102, 106]);
  assert.deepEqual(await sorted({eligibility: ["small businesses", "6"]}), [101, 102, 104, 105, 106]);
  assert.deepEqual(await sorted({eligibility: ["Unrestricted"]}), [103]);
  assert.deepEqual(await sorted({eligibility: "others", statuses: ["closed"]}), [107], "one bare value");
  assert.deepEqual(await sorted({categories: ["fn", "Energy"]}), [103, 104, 106]);
  assert.ok((await data("search_grants", {eligibility: ["23"]})).notes.some((n: string) => n.includes('add "99" to eligibility')));
  assert.ok(!(await data("search_grants", {eligibility: ["23", "99"]})).notes.some((n: string) => n.includes("99")));
});

test("applicant types as numbers and everyday names are read, and a note says how; names that could be several are refused with the list", async () => {
  for (const [value, codes] of [[7, ["07"]], ["6", ["06"]], [["universities"], ["06", "20"]], [["Colleges and Universities"], ["06", "20"]], [["nonprofits"], ["12", "13"]], [["non-profit organizations"], ["12", "13"]], [["not-for-profits"], ["12", "13"]],
    [["501(c)(3)"], ["12"]], [["small business"], ["23"]], [["for-profit"], ["22", "23"]], [["businesses"], ["22", "23"]], [["other"], ["25"]], [[6, "small businesses"], ["06", "23"]]] as const) {
    // The fixture has no labels for tribes and some others, so only codes it has are read.
    const known = codes.filter(code => ["06", "12", "20", "22", "23", "25"].includes(code));
    if (!known.length) continue;
    const answer = await data("search_grants", {eligibility: value, statuses: ["posted", "forecasted", "closed", "archived"], limit: 100});
    const same = await data("search_grants", {eligibility: known, statuses: ["posted", "forecasted", "closed", "archived"], limit: 100});
    assert.deepEqual(answer.results, same.results, JSON.stringify(value));
    assert.ok(answer.notes.some((text: string) => text.startsWith("eligibility was read as: ")), JSON.stringify(value));
    assert.ok(!same.notes.some((text: string) => /was read as/.test(text)));
  }
  const {notes} = await data("search_grants", {eligibility: ["universities", "Small businesses"]});
  assert.ok(notes.includes("eligibility was read as: 'universities' as 06 (Public and State controlled institutions of higher education) and 20 (Private institutions of higher education)."));
  for (const name of ["schools", "governments", "farmers"]) assert.match(await errorText("search_grants", {eligibility: [name]}), /is not a known applicant type\. Use one of these codes or names: /);
});

test("an unknown applicant type or category lists the valid ones", async () => {
  assert.equal(await errorText("search_grants", {categories: ["housng"]}), "categories: 'housng' is not a known funding category. Use one of these codes or names: "
    + "ED (Education); EN (Energy); FN (Food and Nutrition); HL (Health); NR (Natural Resources); O (Other); ST (Science and Technology and other Research and Development).");
  assert.match(await errorText("summarize_grants", {group_by: "agency", eligibility: ["06", "wizards"]}), /^eligibility: 'wizards' is not a known applicant type\. .*06 \(Public and State controlled.*99 \(Unrestricted/);
});

test("date, award and cost-sharing filters, inclusive at both ends", async () => {
  assert.deepEqual(await sorted({posted_from: "2026-12-01", posted_to: "2026-12-15"}), [102, 104]);
  assert.deepEqual(await sorted({closing_from: TODAY, closing_to: "2027-01-10"}), [101, 104]);
  assert.ok((await data("search_grants", {closing_to: "2027-01-10"})).notes[0].endsWith("those whose estimate is in the range are included."));
  assert.deepEqual(await sorted({min_award_ceiling: 500000}), [101, 102, 104]);
  assert.deepEqual(await sorted({cost_sharing: true}), [103, 104]);
  assert.deepEqual(await sorted({cost_sharing: false}), [101, 102, 105], "106 doesn't say");
  assert.deepEqual(await sorted({keywords: "research", agency: "NIH", eligibility: ["20"], categories: ["HL"], funding_instruments: ["grant"], assistance_listing: "93.2",
    posted_from: "2026-01-01", closing_to: "2027-01-31", min_award_ceiling: 1, cost_sharing: false, statuses: ALL}), [101]);
});

test("sorts, and the default for each kind of search", async () => {
  // Upcoming dates, forecasts by their estimate, none, forecasts past their estimate, then past dates, latest first.
  assert.deepEqual(await ids({sort: "closing_soonest", statuses: ALL}), [101, 104, 102, 105, 106, 103, 110, 107, 108, 109, 112, 111]);
  assert.deepEqual(await ids({sort: "newest"}), [105, 104, 102, 101, 103, 106]);
  assert.deepEqual(await ids({sort: "largest_award"}), [104, 102, 101, 105, 103, 106]);
  assert.equal((await ids({sort: "relevance", keywords: "cancer research"}))[0], 102);
  assert.deepEqual(await ids({keywords: "research", sort: "newest"}), [102, 101]);
  const used = async (args: Record<string, unknown>) => (await data("search_grants", args)).sort;
  assert.deepEqual([await used({}), await used({keywords: "research"}), await used({statuses: ["closed"]}), await used({statuses: ["posted"]})],
    ["closing_soonest", "relevance", "newest", "closing_soonest"]);
  assert.match(await errorText("search_grants", {sort: "relevance"}), /^sort "relevance" needs keywords\./);
});

test("paging walks every match once and says what is left", async () => {
  const seen: number[] = [];
  let offset: number | null = 0;
  while (offset !== null) {
    const page: any = await data("search_grants", {statuses: ALL, limit: 5, offset});
    assert.equal(page.total_matches, GRANTS.length);
    seen.push(...page.results.map((g: any) => g.opportunity_id));
    if (offset === 0) assert.equal(page.notes[0], "Showing 1 through 5 of 12; call again with offset=5 for more.");
    offset = page.next_offset;
  }
  assert.deepEqual([...seen].sort(), GRANTS.map(g => g.id));
  const past = await data("search_grants", {offset: 50});
  assert.deepEqual([past.returned, past.next_offset, past.notes[0]], [0, null, "offset 50 is past the last of 6 matches."]);
});

test("paging stops at offset 5000 and says so", async () => {
  const sqlite = buildDatabase();
  sqlite.exec("BEGIN");
  for (let i = 0; i < 5200; i++) addGrant(sqlite, {id: 1000 + i, number: `X-${i}`, title: "Filler", post_date: "2026-01-01"});
  sqlite.exec("COMMIT");
  const big = d1(sqlite);
  assert.equal((await data("search_grants", {keywords: "filler", limit: 100, offset: 4900}, big)).next_offset, 5000);
  const last = await data("search_grants", {keywords: "filler", limit: 100, offset: 5000}, big);
  assert.deepEqual([last.returned, last.next_offset], [100, null]);
  assert.equal(last.notes[0], "Showing 5001 through 5100 of 5200. Paging stops at offset 5000; narrow the filters to see the rest.");
});

// ---------- get_grant ----------

test("get_grant returns the whole record", async () => {
  const grant = await data("get_grant", {opportunity_id: 101});
  assert.deepEqual([grant.opportunity_number, grant.status, grant.description, grant.eligibility_text, grant.cost_sharing, grant.version, grant.opportunity_category, grant.data_as_of],
    ["PAR-26-001", "posted", "Studies of schools and clinics in rural counties.", "Foreign institutions may apply.", false, "Synopsis 2", "Discretionary", TODAY]);
  assert.deepEqual(grant.contact, {text: "Program office", email: "grants@example.gov", email_label: "Help desk", name: null, phone: null, note: grant.contact.note});
  assert.deepEqual(grant.more_information, {url: "https://example.gov/par-26-001", text: "Full announcement"});
  assert.ok(!("forecast" in grant));
  const standing = await data("get_grant", {opportunity_id: "103"});
  assert.deepEqual([standing.close_date, standing.close_date_explanation, standing.cost_sharing], [null, "Accepted at any time.", true]);
  assert.ok(standing.notes.includes("Opportunity category explanation: Standing announcement"));
  assert.equal((await data("get_grant", {opportunity_id: 106})).cost_sharing, null);
});

test("get_grant returns a forecast's estimates", async () => {
  const grant = await data("get_grant", {opportunity_number: "fc-27-01"});
  assert.deepEqual([grant.opportunity_id, grant.status, grant.close_date], [105, "forecasted", null]);
  assert.deepEqual(grant.forecast, {fiscal_year: 2027, estimated_post_date: "2027-02-01", estimated_close_date: "2027-04-01",
    estimated_close_date_explanation: "By 5 p.m.", estimated_award_date: "2027-08-01", estimated_project_start_date: "2027-09-01"});
});

test("get_grant by number: any case or punctuation, never part of a number; a shared number lists its records", async () => {
  for (const number of ["PAR-26-001", " par-26-001 ", "PAR 26 001"]) assert.equal((await data("get_grant", {opportunity_number: number})).opportunity_id, 101, number);
  assert.match(await errorText("get_grant", {opportunity_number: "PAR-26"}), /^No opportunity with number 'PAR-26' is in Grants\.gov's public daily file of 2026-12-29\./);
  const shared = await data("get_grant", {opportunity_number: "DUP-1"});
  assert.deepEqual([shared.total_matches, shared.results.map((g: any) => g.opportunity_id)], [2, [112, 111]]);
  assert.equal(shared.notes[0], "2 records have this opportunity number. Call get_grant again with one record's opportunity_id.");
});

test("get_grant refuses no input, both inputs and unknown IDs", async () => {
  assert.equal(await errorText("get_grant", {}), "opportunity_id or opportunity_number is required.");
  assert.equal(await errorText("get_grant", {opportunity_id: 101, opportunity_number: "PAR-26-001"}), "Pass opportunity_id or opportunity_number, not both.");
  assert.equal(await errorText("get_grant", {opportunity_id: 999}), "No opportunity with ID 999 is in Grants.gov's public daily file of 2026-12-29. Check it against search_grants results.");
  assert.equal(await errorText("get_grant", {opportunity_id: "PAR-26-001"}), "'opportunity_id' must be a whole number (got 'PAR-26-001').");
  assert.match(await errorText("get_grant", {opportunity_number: "--"}), /is not a valid opportunity number/);
});

// ---------- summarize_grants ----------

const groups = async (args: Record<string, unknown>) => {
  const answer = await data("summarize_grants", args);
  assert.deepEqual(Object.keys(answer), ["total_matches", "group_by", "distinct_values", "groups", "other_count", "data_as_of", "notes"]);
  return answer.groups.map((g: any) => [g.value, g.label, g.count]);
};

test("summaries by each field", async () => {
  assert.deepEqual(await groups({group_by: "status", statuses: ALL}), [["archived", "archived", 5], ["posted", "posted", 4], ["forecasted", "forecasted", 2], ["closed", "closed", 1]]);
  assert.deepEqual(await groups({group_by: "agency"}), [["HHS", "Department of Health and Human Services", 4], ["DOE", "Department of Energy", 2]]);
  assert.deepEqual(await groups({group_by: "sub_agency"}), [["DOE", "Department of Energy", 2], ["HHS-FDA", "Food and Drug Administration", 2],
    ["HHS-NIH11", "National Institutes of Health", 2], ["DOE-GFO", "Golden Field Office", 1]]);
  assert.deepEqual(await groups({group_by: "funding_instrument"}), [["G", "Grant", 4], ["CA", "Cooperative Agreement", 3]]);
  assert.deepEqual(await groups({group_by: "category"}), [["HL", "Health", 4], ["EN", "Energy", 2], ["ED", "Education", 1], ["FN", "Food and Nutrition", 1]]);
  assert.deepEqual((await groups({group_by: "eligibility"})).map((g: any) => [g[0], g[2]]), [["06", 3], ["23", 2], ["12", 1], ["20", 1], ["22", 1], ["99", 1]]);
  assert.deepEqual((await groups({group_by: "posted_year", statuses: ALL})).map((g: any) => [g[0], g[2]]), [["2026", 7], ["2025", 1], ["2020", 1], ["2019", 1], ["2011", 1], ["2010", 1]]);
  assert.deepEqual(await groups({group_by: "assistance_listing"}), [["93.103", "93.103", 3], ["81.087", "81.087", 1], ["93.242", "93.242", 1], ["93.397", "93.397", 1]]);
});

test("summaries say what is not shown, not listed or counted twice, and take the search filters", async () => {
  const listing = await data("summarize_grants", {group_by: "assistance_listing", top: 1});
  assert.deepEqual([listing.total_matches, listing.distinct_values, listing.groups.length, listing.other_count], [6, 4, 1, 3]);
  assert.deepEqual(listing.notes.slice(0, 3), ["An opportunity that lists several values is counted under each, so the counts can add up to more than total_matches.",
    "1 matching opportunity gives no assistance listing and is in no group.",
    "Showing 1 of 4 groups; other_count is the total of the rest. Raise top (up to 100) or narrow the filters to see more."]);
  const agency = await data("summarize_grants", {group_by: "agency", statuses: ["archived"]});
  assert.equal(agency.total_matches, 5);
  assert.equal(agency.notes[1], "1 matching opportunity gives no agency and is in no group.");
  assert.deepEqual(await groups({group_by: "status", keywords: "research", agency: "NIH", statuses: ALL}), [["posted", "posted", 2]]);
  const none = await data("summarize_grants", {group_by: "category", keywords: "unicorns"});
  assert.deepEqual([none.total_matches, none.distinct_values, none.groups, none.other_count], [0, 0, [], 0]);
  // The same filters give both tools the same total.
  for (const filter of [{keywords: "energy", statuses: ALL}, {eligibility: ["06"]}, {posted_from: "2026-12-01"}, {agency: "HHS", statuses: ["archived"]}]) {
    assert.equal((await data("summarize_grants", {group_by: "category", ...filter})).total_matches, (await data("search_grants", filter)).total_matches);
  }
});

// ---------- get_data_status ----------

test("get_data_status reports the file, the totals and the limits", async () => {
  const status = await data("get_data_status");
  assert.deepEqual([status.file_date, status.loaded_at, status.total_opportunities, status.totals_by_status, status.first_posting_year, status.latest_posted_date],
    [TODAY, "2026-12-29T11:00:00Z", 12, {posted: 4, forecasted: 2, closed: 1, archived: 5}, 2010, "2026-12-20"]);
  assert.ok(status.limitations.some((l: string) => /no application packages and no award results/.test(l)));
  assert.ok(!status.limitations.some((l: string) => /no attachments/.test(l)));
  assert.ok(status.limitations.includes("Applications are submitted on Grants.gov."));
  assert.equal(await errorText("get_data_status", {verbose: true}), "get_data_status doesn't take a setting called 'verbose'. It takes no settings.");
});

// ---------- argument checks ----------

test("wrong types, ranges, choices, dates and settings are refused in plain sentences", async () => {
  const cases: [Record<string, unknown>, string][] = [
    [{limit: 0}, "'limit' must be between 1 and 100 (got 0)."],
    [{limit: 101}, "'limit' must be between 1 and 100 (got 101)."],
    [{limit: 2.5}, "'limit' must be a whole number (got 2.5)."],
    [{offset: 5001}, "'offset' must be between 0 and 5000 (got 5001)."],
    [{offset: -1}, "'offset' must be between 0 and 5000 (got -1)."],
    [{min_award_ceiling: -5}, "'min_award_ceiling' must be at least 0 (got -5)."],
    [{min_award_ceiling: "lots"}, "'min_award_ceiling' must be a whole number (got 'lots')."],
    [{cost_sharing: "maybe"}, "'cost_sharing' must be true or false (got 'maybe')."],
    [{statuses: ["open"]}, "'statuses' must be one of: posted, forecasted, closed, archived (got 'open')."],
    [{statuses: []}, "'statuses' was passed as an empty list. Leave it out to search posted and forecasted opportunities, or list every one to search all statuses: [\"posted\", \"forecasted\", \"closed\", \"archived\"]."],
    ...["funding_instruments", "eligibility", "categories"].map((field): [Record<string, unknown>, string] => [{[field]: []}, `'${field}' was passed as an empty list. Leave it out for no filter.`]),
    [{min_award_ceiling: "99999999999999999999"}, "'min_award_ceiling' is out of range: the number is too large (got '99999999999999999999')."],
    [{min_award_ceiling: 99999999999999999999n}, "'min_award_ceiling' is out of range: the number is too large (got 99999999999999999999)."],
    [{min_award_ceiling: -99999999999999999999n}, "'min_award_ceiling' must be at least 0 (got -99999999999999999999)."],
    [{limit: 99999999999999999999n}, "'limit' must be between 1 and 100 (got 99999999999999999999)."],
    [{offset: 1e30}, "'offset' must be between 0 and 5000 (got 1000000000000000019884624838656)."],
    [{min_award_ceiling: "1.5"}, "'min_award_ceiling' must be a whole number (got '1.5')."],
    [{statuses: 5}, "'statuses' must be a list (got 5)."],
    [{sort: "best"}, "'sort' must be one of: relevance, newest, closing_soonest, largest_award (got 'best')."],
    [{keywords: 7}, "'keywords' must be text (got 7)."],
    [{keywords: "x".repeat(301)}, "'keywords' is longer than 300 characters. Shorten it."],
    [{eligibility: [6.5]}, "'eligibility' must be text (got 6.5)."],
    [{categories: [6]}, "'categories' must be text (got 6)."],
    [{posted_from: "12/01/2026"}, "posted_from must use YYYY-MM-DD or YYYY format, e.g. 2026-04-16 or 2026 (got '12/01/2026')."],
    [{closing_to: "2026-02-30"}, "closing_to='2026-02-30' isn't a real calendar date. Check the month and day (YYYY-MM-DD)."],
    [{posted_from: "2026-12-02", posted_to: "2026-12-01"}, "posted_from must be on or before posted_to (got 2026-12-02 and 2026-12-01)."],
    [{limit: 0, stauses: []}, "'limit' must be between 1 and 100 (got 0). search_grants doesn't take a setting called 'stauses'. It accepts: agency, assistance_listing, categories, "
      + "closing_from, closing_to, cost_sharing, eligibility, funding_instruments, keywords, limit, max_award_ceiling, min_award_ceiling, offset, posted_from, posted_to, sort, statuses."],
  ];
  for (const [args, expected] of cases) {
    assert.equal(await errorText("search_grants", args), expected);
    // The shared call log counts each as the caller's mistake, not a server failure.
    const line = JSON.stringify({jsonrpc: "2.0", id: 1, result: await call("search_grants", args)});
    assert.equal(callResult(line).result, "bad_input", expected);
    assert.notEqual(mistakeIn(line, "bad_input")?.mistake, "other", expected);
  }
  assert.equal(await errorText("summarize_grants", {}), "'group_by' is required: one of agency, sub_agency, funding_instrument, eligibility, category, status, posted_year, assistance_listing.");
  assert.equal(await errorText("summarize_grants", {group_by: "agency", top: 101}), "'top' must be between 1 and 100 (got 101).");
  assert.equal(callResult(JSON.stringify({jsonrpc: "2.0", id: 1, result: await call("get_grant", {opportunity_id: 999})})).result, "not_found");
});

test("nulls count as left out, and common spellings of values are read", async () => {
  const nulls = Object.fromEntries(Object.keys((TOOLS as any[]).find(t => t.name === "search_grants").inputSchema.properties).map(key => [key, null]));
  assert.deepEqual((await data("search_grants", nulls)).results, (await data("search_grants")).results);
  assert.deepEqual(await sorted({statuses: '["Closed"]'}), [107]);
  assert.deepEqual(await ids({sort: "Closing Soonest", limit: "1"}), [101]);
  assert.deepEqual(await sorted({cost_sharing: "true"}), [103, 104]);
});

test("the default statuses are said in the notes; chosen ones aren't", async () => {
  const says = async (args: Record<string, unknown>) => (await data("search_grants", args)).notes.some((n: string) => n.startsWith("Only open (posted) and forecasted"));
  assert.deepEqual([await says({}), await says({statuses: null}), await says({statuses: ["posted"]})], [true, true, false]);
});

// ---------- how the database is read ----------

test("an applicant type says how many it leaves out that list only Others, or are unrestricted, with the rest of the search as it is", async () => {
  const sqlite = buildDatabase();
  const add = (id: number, eligibility: string[], more: object = {}) => addGrant(sqlite, {id, number: `E-${id}`, title: "Zebra study", post_date: "2026-12-02", eligibility, ...more});
  add(201, ["25"]); add(202, ["25"]); add(203, ["25", "06"]); add(204, ["25", "12"]); add(205, ["99"]); add(206, ["25", "99"]); add(207, ["06"]); add(208, ["99", "06"]);
  add(209, ["25"], {close_date: "2026-12-01"}); add(210, ["25"], {title: "Horse study"});
  const local = d1(sqlite);
  const notes = async (args: object, name = "search_grants") => (await data(name, {keywords: "zebra", ...args}, local)).notes.filter((n: string) => /code (?:25|99)/.test(n));
  const others = '2 more opportunities match the rest of this search but list only "Others" (code 25) as who can apply, so they are not included. The eligibility text often admits the type asked for: '
    + 'add "25" to eligibility to include them, then read eligibility_text in get_grant, or the announcement, to see who can apply.';
  const unrestricted = '2 more opportunities match the rest of this search but are filed as Unrestricted (code 99), open to any type of applicant, so they are not included; add "99" to eligibility to include them.';
  assert.deepEqual(await notes({eligibility: ["06", "20"]}), [others, unrestricted]);
  assert.deepEqual(await notes({eligibility: ["06"], group_by: "agency"}, "summarize_grants"), [others, unrestricted]);
  assert.deepEqual(await notes({eligibility: ["06", "99"]}), [others]);
  assert.deepEqual(await notes({eligibility: ["06", "25"]}), ['1 more opportunity matches the rest of this search but is filed as Unrestricted (code 99), open to any type of applicant, so it is not included; add "99" to eligibility to include it.']);
  assert.deepEqual(await notes({eligibility: ["06", "25", "99"]}), []);
  assert.deepEqual(await notes({}), []);
  assert.match((await notes({eligibility: ["06"], statuses: ["closed"]}))[0], /^1 more opportunity matches the rest of this search but lists only "Others" \(code 25\) as who can apply, so it is not included\./);
  assert.deepEqual(await notes({eligibility: ["06"], keywords: "wind turbine"}), [], "nothing left out, nothing said");
  // They are said, never added.
  assert.equal((await data("search_grants", {keywords: "zebra", eligibility: ["06"]}, local)).total_matches, 3);
});

test("values are always bound, calls are a few queries, and labels are read once per load", async () => {
  const sqlite = buildDatabase();
  const local = d1(sqlite);
  await call("search_grants", {}, local);
  const start = local.log.length;
  await call("search_grants", {keywords: "zebra", agency: "NIH", eligibility: ["06"], posted_from: "2001-02-03", assistance_listing: "93.777"}, local);
  const statements = local.log.slice(start);
  // The fifth counts what the applicant types leave out, and the sixth, only when nothing matched, what the keywords find alone.
  assert.ok(statements.length <= 6, String(statements.length));
  for (const {sql} of statements) assert.doesNotMatch(sql, /zebra|NIH|2001-02-03|93\.777/);
  sqlite.exec("UPDATE labels SET label = 'Wellness' WHERE code = 'HL'");
  assert.equal((await data("search_grants", {keywords: "cancer"}, local)).results[0].categories[0], "Health");
  sqlite.exec("UPDATE meta SET value = '2026-12-30T11:00:00Z' WHERE key = 'loaded_at'");
  assert.equal((await data("search_grants", {keywords: "cancer"}, local)).results[0].categories[0], "Wellness");
});

test("an unfinished load or a failing database is 'temporarily unavailable', with nothing typed in the log", async () => {
  const logged: string[] = [];
  const log = mock.method(console, "log", (line: string) => { logged.push(line); });
  try {
    const sqlite = buildDatabase();
    sqlite.exec("UPDATE meta SET value = '0' WHERE key = 'current'");
    assert.equal((await call("search_grants", {keywords: "secretword"}, d1(sqlite))).content[0].text,
      "Error executing tool search_grants: Grants.gov data is temporarily unavailable. Try again shortly.");
    let attempts = 0;
    const fail = () => { attempts++; throw new Error("disk secretword"); };
    const broken = await call("get_grant", {opportunity_id: 101}, {prepare: fail, batch: fail});
    assert.deepEqual([broken.isError, broken.content[0].text, attempts], [true, "Error executing tool get_grant: Grants.gov data is temporarily unavailable. Try again shortly.", 2]);
  } finally {
    log.mock.restore();
  }
  assert.deepEqual(logged.map(line => JSON.parse(line)), [{event: "tool_failed", tool: "search_grants", reason: "no_data"}, {event: "tool_failed", tool: "get_grant", reason: "Error"}]);
});

// ---------- wording ----------

test("nothing a reader sees mentions how the data is kept, or says we", async () => {
  const texts = [JSON.stringify(TOOLS), JSON.stringify(await data("get_data_status")), JSON.stringify(await data("search_grants")), readFileSync(new URL("../src/public-docs.ts", import.meta.url), "utf8")];
  for (const text of texts) assert.doesNotMatch(text, /\b(we|our|us|plain English|copy of (the|its) data|origin server|backups?|failover|mirror)\b/);
  for (const tool of TOOLS as any[]) {
    assert.deepEqual(tool.annotations, {destructiveHint: false, openWorldHint: true, readOnlyHint: true, title: tool.annotations.title});
    assert.match(tool.description, /Grants\.gov/);
  }
});
