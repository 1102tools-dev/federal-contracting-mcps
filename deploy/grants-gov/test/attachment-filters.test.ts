// search_attachments by applicant type, dates and award ceiling, and max_award_ceiling in every tool that has it.
import assert from "node:assert/strict";
import {after, before, mock, test} from "node:test";
import {callResult, mistakeIn} from "../../shared/edge.ts";
import {outcome} from "../src/outcomes.ts";
import {TOOLS} from "../src/tools.ts";
import {callTool} from "../src/worker.ts";
import {attachmentsD1, buildAttachments} from "./attachments-fixture.ts";
import {d1} from "./d1.ts";
import {NOON, addGrant, buildDatabase} from "./fixture.ts";

before(() => mock.timers.enable({apis: ["Date"], now: NOON}));
after(() => mock.timers.reset());

/** The fixture's opportunities, and one that lists only "Others" with a placeholder ceiling. */
function grants() {
  const db = buildDatabase();
  addGrant(db, {id: 201, number: "OTHERS", title: "Others only", post_date: "2026-12-10", close_date: "2027-03-01", award_ceiling: 999_999_999, eligibility: ["25"]});
  return db;
}
// 107 is closed and 108 archived; every one's attachment has the word.
const FILES = [101, 102, 103, 104, 105, 106, 107, 108, 201].map(opportunity_id => ({opportunity_id, name: "NOFO.pdf", text: `Budget rules of ${opportunity_id}.`}));
const files = () => ({ATTACHMENTS_DB: attachmentsD1(buildAttachments(":memory:", FILES))});
const call = async (args: Record<string, unknown>, name = "search_attachments", DB = d1(grants()), env: object = files()) => await callTool(name, args, {DB, ...env} as any) as any;
const search = async (args: Record<string, unknown>, name?: string, DB?: ReturnType<typeof d1>) => {
  const result = await call(name && name !== "search_attachments" ? args : {keywords: "budget", ...args}, name, DB);
  assert.equal(result.isError, false, result.content[0].text);
  return result.structuredContent;
};
const ids = (answer: any): number[] => answer.results.map((row: any) => row.opportunity_id).sort();
const left = (names: string, n: number) => `${names} left out ${n === 1 ? "1 opportunity that matches" : `${n} opportunities that match`} the other filters but ${n === 1 ? "gives" : "give"} no award ceiling (blank, $0, or a placeholder such as $1 or $999,999,999).`;
const CLOSING = "closing_from and closing_to leave out opportunities with no close date. Forecasts have only an estimated close date, which can change; those whose estimate is in the range are included.";

test("each filter, and all of them together, limit what is found", async () => {
  for (const [args, found] of [
    [{}, [101, 102, 103, 104, 105, 106, 201]],
    [{eligibility: ["06"]}, [101, 102, 106]],
    [{eligibility: ["universities"]}, [101, 102, 106]],
    [{eligibility: ["23", "99"]}, [103, 104, 105]],
    [{posted_from: "2026-12-01"}, [102, 104, 105, 201]],
    [{posted_to: "2026-10-01"}, [103, 106]],
    [{posted_from: "2026-10-01", posted_to: "2026-12-01"}, [101, 102, 103]],
    // 105 is a forecast, by its estimated close date.
    [{closing_from: "2027-01-10"}, [102, 104, 105, 201]],
    [{closing_to: "2027-01-10"}, [101, 104]],
    [{closing_from: "2027", closing_to: "2027-04-01", statuses: ["forecasted"]}, [105]],
    [{closing_from: "2027", statuses: ["posted"]}, [102, 104, 201]],
    [{min_award_ceiling: 500_000}, [101, 102, 104]],
    [{max_award_ceiling: 500_000}, [101, 105]],
    [{min_award_ceiling: 500_000, max_award_ceiling: 500_000}, [101]],
    [{max_award_ceiling: 999_999_999}, [101, 102, 104, 105]],
    [{min_award_ceiling: 0, max_award_ceiling: 0}, [101, 102, 103, 104, 105, 106, 201]],
    [{min_award_ceiling: 400_000, max_award_ceiling: 0}, [101, 102, 104]],
    [{agency: "NIH", eligibility: ["06"], posted_from: "2026-11-15", closing_from: "2027-01-01", closing_to: "2027-12-31", min_award_ceiling: 1, max_award_ceiling: 2_000_000}, [102]],
  ] as [Record<string, unknown>, number[]][]) {
    const answer = await search(args);
    assert.deepEqual([ids(answer), answer.total_matches], [found, found.length], JSON.stringify(args));
    // The same filters find the same ones among open opportunities in search_grants.
    assert.deepEqual(ids(await search(args, "search_grants")).filter(id => FILES.some(({opportunity_id}) => opportunity_id === id)), found, `search_grants ${JSON.stringify(args)}`);
  }
});

test("the notes are those of search_grants, counted among the opportunities whose attachments match", async () => {
  const university = await search({eligibility: ["universities"]});
  assert.ok(university.notes.some((text: string) => /^eligibility was read as: /.test(text)));
  assert.ok(university.notes.some((text: string) => text.startsWith('1 more opportunity matches the rest of this search but lists only "Others" (code 25)')));
  assert.ok(university.notes.some((text: string) => text.startsWith("1 more opportunity matches the rest of this search but is filed as Unrestricted (code 99)")));
  assert.ok((await search({closing_from: "2027"})).notes.includes(CLOSING));
  // 103 at $0, 106 blank and 201 a placeholder.
  assert.ok((await search({min_award_ceiling: 1})).notes.includes(left("min_award_ceiling", 3)));
  assert.ok((await search({max_award_ceiling: 1})).notes.includes(left("max_award_ceiling", 3)));
  assert.ok((await search({min_award_ceiling: 1, max_award_ceiling: 9})).notes.includes(left("min_award_ceiling and max_award_ceiling", 3)));
  assert.ok((await search({max_award_ceiling: 9, eligibility: ["06"]})).notes.includes(left("max_award_ceiling", 1)));
  // Only what the keywords match is counted.
  const one = await search({keywords: '"rules of 103"', max_award_ceiling: 9});
  assert.deepEqual([one.total_matches, one.notes.includes(left("max_award_ceiling", 1))], [0, true]);
  assert.ok(!one.notes.some((text: string) => /other filters leave out every/.test(text)), "the count says why");
  assert.ok((await search({posted_from: "2028"})).notes.some((text: string) => /other filters leave out every/.test(text)));
  assert.ok(!(await search({})).notes.some((text: string) => /left out|leave out/.test(text)));
});

test("max_award_ceiling in search_grants and summarize_grants leaves out missing and placeholder ceilings, and counts them", async () => {
  for (const [args, found, names] of [
    [{max_award_ceiling: 500_000}, [101, 105], "max_award_ceiling"],
    [{min_award_ceiling: 400_000, max_award_ceiling: 2_000_000}, [101, 102], "min_award_ceiling and max_award_ceiling"],
    [{max_award_ceiling: 1_000_000, statuses: ["posted", "forecasted", "closed", "archived"]}, [101, 105, 107, 108], "max_award_ceiling"],
  ] as [Record<string, unknown>, number[], string][]) {
    const answer = await search(args, "search_grants");
    assert.deepEqual(ids(answer), found);
    const n = args.statuses ? 7 : 3;
    assert.ok(answer.notes.includes(left(names, n)), JSON.stringify(answer.notes));
    const summary = await search({...args, group_by: "status"}, "summarize_grants");
    assert.equal(summary.total_matches, found.length);
    assert.ok(summary.notes.includes(left(names, n)));
  }
  assert.equal((await search({max_award_ceiling: 0}, "search_grants")).total_matches, 7);
});

test("a minimum above the maximum is refused in every tool, before anything is searched, and labeled", async () => {
  const text = "min_award_ceiling must not be more than max_award_ceiling (got 500000 and 100000).";
  const ceilings = {min_award_ceiling: 500_000, max_award_ceiling: 100_000};
  for (const [name, args] of [["search_grants", {}], ["summarize_grants", {group_by: "agency"}], ["search_attachments", {keywords: "budget"}], ["search_attachments", {keywords: "budget", opportunity_id: 101}]] as const) {
    const result = await call({...args, ...ceilings}, name);
    assert.deepEqual([result.isError, result.content[0].text], [true, `Error executing tool ${name}: ${text}`]);
    const answer = JSON.stringify({jsonrpc: "2.0", id: 1, result});
    assert.equal(callResult(answer).result, "bad_input");
    assert.deepEqual(mistakeIn(answer, "bad_input"), {mistake: "conflict", setting: "min_award_ceiling"});
  }
  for (const [args, pattern] of [[{closing_from: "2027-02-01", closing_to: "2027-01-01"}, /closing_from must be on or before closing_to/], [{posted_from: "May"}, /posted_from must use YYYY-MM-DD/],
    [{eligibility: ["zz"]}, /eligibility/], [{max_award_ceiling: -1}, /'max_award_ceiling' must be at least 0 \(got -1\)/]] as const) {
    for (const one of [{}, {opportunity_id: 101}]) assert.match((await call({keywords: "budget", ...one, ...args})).content[0].text, pattern);
  }
});

test("with one opportunity named, the filters say whether it fits", async () => {
  const fits = {opportunity_id: 101, eligibility: ["universities"], posted_to: "2026-11-01", closing_to: "2026-12-31", min_award_ceiling: 1, max_award_ceiling: 500_000};
  assert.deepEqual(ids(await search(fits)), [101]);
  for (const [args, pattern] of [
    [{opportunity_id: 101, eligibility: ["23"]}, /^This opportunity does not match the eligibility filter, .* The applicant types it lists: 06 \(/],
    [{opportunity_number: "PAR-26-001", closing_from: "2027"}, /^This opportunity does not match the closing_from filter, /],
    [{opportunity_id: 101, max_award_ceiling: 499_999}, /^This opportunity does not match the max_award_ceiling filter, so its attachments were not searched and nothing is shown\. To search/],
    [{opportunity_id: 201, eligibility: ["06"]}, /lists: 25 \(Others .*eligibility_text in get_grant says who the others are\./],
    [{opportunity_id: 103, eligibility: ["06"]}, /lists: 99 \(Unrestricted /],
    [{opportunity_id: 201, min_award_ceiling: 1}, /the min_award_ceiling filter, .* It gives no award ceiling \(blank, \$0, or a placeholder/],
  ] as [Record<string, unknown>, RegExp][]) {
    const answer = await search(args);
    assert.deepEqual([answer.total_matches, answer.results], [0, []], JSON.stringify(args));
    assert.equal(answer.notes.filter((text: string) => /leave out every|left out|not included|does not match/.test(text)).length, 1, JSON.stringify(answer.notes));
    assert.ok(answer.notes.some((text: string) => pattern.test(text)), JSON.stringify(answer.notes));
  }
});

test("without the attachments' file, attachment search is refused before anything is read, and a caller's mistake is still named", async () => {
  for (const one of [{}, {opportunity_id: 101}]) {
    const DB = d1(grants());
    assert.match((await call({keywords: "budget", eligibility: ["06"], ...one}, undefined, DB, {})).content[0].text, /Attachment search is unavailable right now/);
    assert.match((await call({keywords: "budget", closing_to: "soon", ...one}, undefined, DB, {})).content[0].text, /closing_to must use YYYY-MM-DD/);
    assert.deepEqual(DB.log, []);
  }
});

/** The plan of every statement a call ran against the opportunities. */
async function plans(name: string, args: Record<string, unknown>): Promise<string[]> {
  const sqlite = grants();
  // The loader's.
  sqlite.exec("CREATE INDEX grants_award_ceiling ON grants (award_ceiling); CREATE INDEX grants_status ON grants (archive_date, record_type, close_date)");
  const DB = d1(sqlite);
  await search(args, name, DB);
  return DB.log.filter(({sql}) => / WHERE .*award_ceiling/s.test(sql)).flatMap(({sql, values}) => sqlite.prepare(`EXPLAIN QUERY PLAN ${sql}`).all(...values as any[]).map(row => String(row.detail)));
}

test("only the opportunities found are looked at, one by one, and a ceiling never walks the ceilings of archived ones", async () => {
  const among = await plans("search_attachments", {eligibility: ["06"], closing_from: "2026", posted_from: "2026", min_award_ceiling: 1, max_award_ceiling: 9_000_000});
  assert.ok(among.some(step => /^SEARCH g USING INTEGER PRIMARY KEY/.test(step)), among.join("; "));
  assert.ok(!among.some(step => /^SCAN (?!j\b)/.test(step) || /^SEARCH g (?!USING INTEGER PRIMARY KEY)/.test(step)), among.join("; "));
  for (const name of ["search_grants", "summarize_grants"]) {
    const steps = await plans(name, {max_award_ceiling: 500_000, ...(name === "summarize_grants" ? {group_by: "status"} : {})});
    assert.ok(steps.length && !steps.some(step => step.includes("grants_award_ceiling")), steps.join("; "));
  }
});

test("the filters are in the contract in search_grants' words, and in the log by name alone", async () => {
  const settings = (name: string) => (TOOLS.find(tool => tool.name === name)! as any).inputSchema.properties;
  for (const field of ["eligibility", "posted_from", "posted_to", "closing_from", "closing_to", "min_award_ceiling", "max_award_ceiling"]) {
    for (const name of ["search_attachments", "summarize_grants"]) assert.deepEqual(settings(name)[field], settings("search_grants")[field], `${name} ${field}`);
  }
  const args = {keywords: "budget", eligibility: ["06"], max_award_ceiling: 9, limit: 3};
  const label = outcome(JSON.stringify({method: "tools/call", params: {name: "search_attachments", arguments: args}}), JSON.stringify({result: await call(args)}));
  assert.equal(label, "size=0;filters=eligibility,keywords,max_award_ceiling;notes=attachment_text_only,min_ceiling_left_out_blanks");
});
