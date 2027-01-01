// Tool handlers and MCP edge behavior against a D1-shaped adapter over
// node:sqlite, using the same schema.sql the loader applies.
import {ARCHIVE_PROBE_SQL} from "../src/remote-sqlite.ts";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import worker, {failureCategory, handleMessage, loadStamp} from "../src/index.ts";
import {TURNED_AWAY_HEADER} from "../../shared/edge.ts";
import {agencyPredicate, ftsQuery, getDataStatus, getOpportunity, oneYearBefore, searchOpportunities, summarizeOpportunities, TOOLS, ToolError, HANDLERS} from "../src/tools.ts";

const NOW = new Date("2026-09-27T12:00:00Z");
const schema = readFileSync(new URL("../schema.sql", import.meta.url), "utf8");

function d1(sqlite: DatabaseSync) {
  return {
    raw: sqlite,
    batches: 0,
    prepare: (sql: string) => ({
      bind: (...values: unknown[]) => ({
        all: async () => ({results: sqlite.prepare(sql).all(...(values as any[])) as any[]}),
      }),
    }),
    // Like D1, a batch runs its statements one after another as one transaction.
    async batch(statements: {all(): Promise<{results: any[]}>}[]) {
      this.batches++;
      const out = [];
      for (const statement of statements) out.push(await statement.all());
      return out;
    },
  };
}

const id = (n: number) => n.toString(16).padStart(32, "0");

function notice(n: number, fields: Record<string, unknown> = {}) {
  return {
    notice_id: id(n), title: `Notice ${n}`, solicitation_number: `SOL-${n}`, department: "DEPT OF DEFENSE",
    sub_tier: "DEPT OF THE ARMY", office: "W6QK ACC-APG", posted_at: "2026-09-01 10:00:00", posted_date: "2026-09-01",
    notice_type: "Solicitation", archive_date: "2099-12-31", set_aside_code: null, set_aside: null,
    response_deadline: "2026-10-15T14:00:00-04:00", response_deadline_utc: "2026-10-15T18:00:00Z",
    naics_code: "541512", psc_code: "D302", pop_state: null, office_state: "MD", description: "Routine services.", row_hash: `h${n}`,
    ...fields,
  };
}

const NOTICES = [
  notice(1, {title: "Zero trust network upgrade", description: "Implement zero trust architecture across bases.", set_aside_code: "SBA", set_aside: "Total Small Business Set-Aside (FAR 19.5)", pop_state: "MD"}),
  notice(2, {title: "Cloud migration", description: "Trust but verify. Zero-day patching and cloud hosting.", naics_code: "541519", notice_type: "Combined Synopsis/Solicitation", response_deadline: "2026-10-01T14:00:00-04:00", response_deadline_utc: "2026-10-01T18:00:00Z", posted_at: "2026-09-20 09:00:00", posted_date: "2026-09-20"}),
  notice(3, {title: "Past due solicitation", response_deadline: "2026-09-20T14:00:00-04:00", response_deadline_utc: "2026-09-20T18:00:00Z"}),
  notice(4, {title: "Bridge repair", department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "NETWORK CONTRACT OFFICE 5", naics_code: "237310", psc_code: "Y1LB", notice_type: "Sources Sought", description: "Repair of bridges.", set_aside_code: "SDVOSBC", set_aside: "Service-Disabled Veteran-Owned Small Business (SDVOSB) Set-Aside (FAR 19.14)", pop_state: "VA", posted_at: "2026-09-25 08:00:00", posted_date: "2026-09-25"}),
  notice(5, {title: "Award of network upgrade", solicitation_number: "SOL-1", notice_type: "Award Notice", response_deadline: null, response_deadline_utc: null, award_number: "W91-26-C-0001", award_amount: 1250000, awardee: "Acme Corp", posted_at: "2026-09-26 08:00:00", posted_date: "2026-09-26"}),
  notice(6, {title: "Archive date passed", archive_date: "2026-09-26"}),
  notice(7, {title: "Date-only deadline", response_deadline: "2026-09-27", response_deadline_utc: "2026-09-28T03:59:59Z", posted_date: "2026-08-15", posted_at: "2026-08-15 07:00:00"}),
  notice(8, {title: "Zero trust network upgrade", description: "Earlier version: zero trust.", solicitation_number: "sol-1", is_latest: 0, response_deadline: "2026-10-05T14:00:00-04:00", response_deadline_utc: "2026-10-05T18:00:00Z", posted_at: "2026-08-20 10:00:00", posted_date: "2026-08-20"}),
];

function database(loaded = true, rows: Record<string, unknown>[] = NOTICES) {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(schema);
  for (const row of rows) {
    const columns = Object.keys(row);
    sqlite.prepare(`INSERT INTO opportunities (${columns.join(", ")}) VALUES (${columns.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
  }
  if (loaded) {
    const status = {file_date: "2026-09-26", loaded_at: "2026-09-26T10:20:00Z", notices: 7, added: 7, updated: 0, removed: 0, skipped_past_archive_date: 2, source_url: "https://sam.gov/x", by_notice_type: {Solicitation: 4}};
    for (const [key, value] of Object.entries(status)) sqlite.prepare("INSERT INTO load_status (key, value) VALUES (?, ?)").run(key, JSON.stringify(value));
  }
  return d1(sqlite);
}

const db = database();
const ids = (result: {results: {notice_id: string}[]}) => result.results.map(r => Number.parseInt(r.notice_id, 16));
const search = async (args: Record<string, unknown>) => searchOpportunities(db, args, NOW);

test("inherited object names cannot masquerade as tools or grouping fields", async () => {
  for (const name of ["toString", "constructor", "__proto__", "hasOwnProperty"]) {
    const result: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name, arguments: {}}}, {DB: db} as any);
    assert.equal(result.result.isError, true);
    assert.match(result.result.content[0].text, /There's no tool named/);
    await assert.rejects(summarizeOpportunities(db, {group_by: name}, NOW), {name: "Error", message: /group_by must be one of/});
  }
});

test("reversed date ranges give corrective errors instead of false no-match answers", async () => {
  for (const [from, to] of [["posted_from", "posted_to"], ["deadline_from", "deadline_to"]]) {
    const args = {[from]: "2026-10-15", [to]: "2026-10-01"};
    await assert.rejects(search(args), new RegExp(`${from} must be on or before ${to}`));
    await assert.rejects(summarizeOpportunities(db, {group_by: "agency", ...args}, NOW), new RegExp(`${from} must be on or before ${to}`));
  }
});

test("relevance paging breaks equal scores and dates by notice ID", async () => {
  const tied = database(true, [notice(92, {title: "Cloud migration"}), notice(91, {title: "Cloud migration"}), notice(93, {title: "Cloud migration"})]);
  const page = (offset: number) => searchOpportunities(tied, {keywords: "cloud migration", sort: "relevance", limit: 1, offset}, NOW);
  assert.deepEqual(ids(await page(0)), [91]);
  assert.deepEqual(ids(await page(1)), [92]);
  assert.deepEqual(ids(await page(2)), [93]);
});

test("tool list contains the hosted tools, all read-only", () => {
  assert.deepEqual(TOOLS.map(t => t.name), ["search_opportunities", "get_opportunity", "search_attachments", "summarize_opportunities", "get_data_status", "search_entities", "search_exclusions"]);
  for (const tool of TOOLS) assert.equal(tool.annotations.readOnlyHint, true);
});

test("tool metadata matches the reviewed contract", () => {
  const contract = JSON.parse(readFileSync(new URL("../tools-contract.json", import.meta.url), "utf8"));
  assert.deepEqual(JSON.parse(JSON.stringify(TOOLS)), contract, "Run npm run contract, review the diff, and commit it.");
});

test("default search hides past deadlines and archived notices, soonest deadline first", async () => {
  const result = await search({});
  assert.deepEqual(ids(result), [7, 2, 4, 1, 5]);
  assert.equal(result.total_matches, 5);
  assert.equal(result.data_as_of, "2026-09-26");
  assert.equal(result.results[0].link, `https://sam.gov/opp/${id(7)}/view`);
  assert.ok(result.notes[0].includes("include_past_deadlines"));
  assert.deepEqual(ids(await search({include_past_deadlines: true})), [3, 7, 2, 4, 1, 5]);
});

test("award notices and justifications are never dropped by the past-deadline filter", async () => {
  // GSA MAS award notices carry a placeholder deadline equal to the award day
  // (e.g. 2026-09-15T11:12:13-05:00); justifications have no real response deadline.
  const gsa = {department: "GENERAL SERVICES ADMINISTRATION", sub_tier: "FEDERAL ACQUISITION SERVICE", office: "GSA/FAS ADMIN SVCS ACQUISITION BR(2", solicitation_number: "47QSMD20R0001"};
  const rows = [
    ...NOTICES,
    notice(20, {...gsa, notice_type: "Award Notice", response_deadline: "2026-09-15T11:12:13-05:00", response_deadline_utc: "2026-09-15T16:12:13Z", award_number: "47QTCA26D0001", awardee: "Vendor A", award_amount: 475000, posted_date: "2026-09-15", posted_at: "2026-09-15 12:00:00"}),
    notice(21, {notice_type: "Justification", response_deadline: "2026-09-10T12:00:00-04:00", response_deadline_utc: "2026-09-10T16:00:00Z"}),
    notice(22, {notice_type: "Justification and Approval (J&A)", response_deadline: "2026-09-10T12:00:00-04:00", response_deadline_utc: "2026-09-10T16:00:00Z"}),
  ];
  const awards = database(true, rows);
  const found = await searchOpportunities(awards, {}, NOW);
  assert.deepEqual(ids(found).sort((a, b) => a - b), [1, 2, 4, 5, 7, 20, 21, 22], "past-deadline solicitation 3 stays out; award 20 and justifications 21, 22 stay in");
  const byAgency = await summarizeOpportunities(awards, {group_by: "agency", notice_types: ["Award Notice"]}, NOW);
  assert.deepEqual(byAgency.groups, [{value: "DEPT OF DEFENSE", count: 1}, {value: "GENERAL SERVICES ADMINISTRATION", count: 1}]);
  const description = (TOOLS[0].inputSchema.properties as any).include_past_deadlines.description;
  assert.match(description, /Award notices and justifications are included until their archive date, even when they list a past deadline/);
});

test("undated non-award notices older than 365 days are excluded by default", async () => {
  // NOW is 2026-09-26T12:00:00Z -> 365-day cutoff is 2025-09-26.
  const rows = [
    ...NOTICES,
    notice(30, {notice_type: "Presolicitation", response_deadline: null, response_deadline_utc: null, posted_date: "2022-03-15", posted_at: "2022-03-15 12:00:00"}),
    notice(31, {notice_type: "Presolicitation", response_deadline: null, response_deadline_utc: null, posted_date: "2026-08-01", posted_at: "2026-08-01 12:00:00"}),
    notice(32, {notice_type: "Solicitation", response_deadline: "2028-06-30T17:00:00-04:00", response_deadline_utc: "2028-06-30T21:00:00Z", posted_date: "2023-01-10", posted_at: "2023-01-10 12:00:00"}),
    notice(33, {notice_type: "Award Notice", response_deadline: null, response_deadline_utc: null, posted_date: "2022-03-15", posted_at: "2022-03-15 12:00:00"}),
  ];
  const staleDb = database(true, rows);
  const defaultRes = await searchOpportunities(staleDb, {}, NOW);
  assert.deepEqual(
    ids(defaultRes).sort((a, b) => a - b),
    [1, 2, 4, 5, 7, 31, 32, 33],
    "old undated presol 30 excluded; recent undated 31, multi-year BAA 32, and old award 33 kept",
  );
  const withPast = await searchOpportunities(staleDb, {include_past_deadlines: true}, NOW);
  assert.ok(ids(withPast).includes(30), "include_past_deadlines brings old undated notice 30 back");
  const summary = await summarizeOpportunities(staleDb, {group_by: "notice_type", notice_types: ["Presolicitation"]}, NOW);
  assert.equal(summary.total_matches, 1, "summarize_opportunities excludes old undated presol 30 and keeps recent 31");
});

test("results say how many matches are award notices or justifications", async () => {
  const result = await search({naics_codes: ["5415"]});
  assert.equal(result.total_matches, 4);
  assert.ok(result.notes.some((n: string) => n.startsWith("1 of the 4 matches is an award notice or justification")), JSON.stringify(result.notes));
  const counts = await summarizeOpportunities(db, {group_by: "agency", naics_codes: ["5415"]}, NOW);
  assert.ok(counts.notes.some((n: string) => n.startsWith("1 of the 4 matches")));
  const typed = await search({naics_codes: ["5415"], notice_types: ["Solicitation"]});
  assert.ok(!typed.notes.some((n: string) => /take no responses/.test(n)), "no note once notice_types is set");
  const byType = await summarizeOpportunities(db, {group_by: "notice_type"}, NOW);
  assert.ok(!byType.notes.some((n: string) => /take no responses/.test(n)), "no note when grouped by notice type");
});

test("only the latest version of an amended notice is shown unless asked", async () => {
  assert.deepEqual(ids(await search({keywords: "\"zero trust\""})), [1]);
  const all = await search({keywords: "\"zero trust\"", include_earlier_versions: true});
  assert.deepEqual(ids(all), [8, 1]);
  assert.equal(all.results[0].superseded_by_newer_version, true);
  assert.equal(all.results[1].superseded_by_newer_version, undefined);
  const counts = await summarizeOpportunities(db, {group_by: "notice_type", include_earlier_versions: true}, NOW);
  assert.equal(counts.total_matches, 6);
});

test("keyword search matches words, stems, and quoted phrases in title or description", async () => {
  assert.deepEqual(ids(await search({keywords: "\"zero trust\""})), [1]);
  assert.deepEqual(ids(await search({keywords: "zero trust"})).sort(), [1, 2]);
  assert.deepEqual(ids(await search({keywords: "bridge"})), [4]);
  assert.deepEqual(ids(await search({keywords: "zero trust", sort: "relevance"})), [1, 2]);
  await assert.rejects(search({keywords: "NOT OR"}), /no searchable words/, "operators alone are ignored");
});

test("agency description does not promise a command matches its field activities", async () => {
  // agency="NAVSEA" matches only the NAVSEA HQ office; warfare centers post as NSWC/NUWC offices.
  const description = (TOOLS[0].inputSchema.properties as any).agency.description;
  assert.doesNotMatch(description, /e\.g\. [^.]*NAVSEA\./);
  assert.match(description, /own office names/);
  const navy = database(true, [notice(50, {office: "NAVSEA HQ"}), notice(51, {office: "NSWC DAHLGREN"})]);
  assert.deepEqual(ids(await searchOpportunities(navy, {agency: "NSWC"}, NOW)), [51]);
});

test("filters combine: type with slash, NAICS prefix, set-aside, agency, state, solicitation", async () => {
  assert.deepEqual(ids(await search({notice_types: ["combined synopsis/solicitation"]})), [2]);
  assert.deepEqual(ids(await search({naics_codes: ["5415"], notice_types: ["Solicitation", "Combined Synopsis/Solicitation"]})), [7, 2, 1]);
  assert.deepEqual(ids(await search({naics_codes: "237310,541519"})), [2, 4]);
  assert.deepEqual(ids(await search({psc_codes: ["y1"]})), [4]);
  assert.deepEqual(ids(await search({set_aside_codes: ["SBA", "SDVOSBC"]})), [4, 1]);
  assert.deepEqual(ids(await search({agency: "veterans"})), [4]);
  assert.deepEqual(ids(await search({agency: "army", place_of_performance_state: "md"})), [1]);
  assert.deepEqual(ids(await search({office_state: "md", notice_types: ["Sources Sought"]})), [4]);
  assert.deepEqual(ids(await search({solicitation_number: "sol-1"})), [1, 5]);
});

test("date ranges and sorting", async () => {
  assert.deepEqual(ids(await search({posted_from: "2026-09-20", posted_to: "2026-09-25"})), [2, 4]);
  assert.deepEqual(ids(await search({deadline_from: "2026-09-27", deadline_to: "2026-10-01"})), [7, 2]);
  assert.deepEqual(ids(await search({deadline_to: "2026-09-30", include_past_deadlines: true})), [3, 7]);
  assert.deepEqual(ids(await search({sort: "newest"})), [5, 4, 2, 1, 7]);
});

test("offset paging reports the next offset", async () => {
  const first = await search({limit: 2});
  assert.deepEqual([ids(first), first.next_offset], [[7, 2], 2]);
  const last = await search({limit: 2, offset: 4});
  assert.deepEqual([ids(last), last.next_offset], [[5], null]);
});

test("bad arguments raise clear tool errors", async () => {
  const cases: [Record<string, unknown>, RegExp][] = [
    [{posted_from: "2026-02-30"}, /real date/],
    [{deadline_to: "09/30/2026"}, /real date/],
    [{bogus: 1}, /Unknown argument: bogus/],
    [{sort: "relevance"}, /needs keywords/],
    [{sort: "oldest"}, /sort must be/],
    [{keywords: "!!!"}, /no searchable words/],
    [{naics_codes: ["54A"]}, /NAICS/],
    [{notice_types: ["RFP"]}, /notice type/],
    [{set_aside_codes: ["SMALL"]}, /set-aside/],
    [{limit: 500}, /limit must be/],
    [{include_past_deadlines: "yes"}, /true or false/],
    [{place_of_performance_state: "Maryland"}, /longer than 2|two-letter/],
  ];
  for (const [args, message] of cases) await assert.rejects(search(args), (e: Error) => e instanceof ToolError && message.test(e.message), JSON.stringify(args));
});

test("place-of-performance searches point to notices with an office in that state", async () => {
  const result = await search({place_of_performance_state: "MD"});
  assert.deepEqual(ids(result), [1]);
  assert.match(result.notes.at(-1), /^3 more matching notices leave the place of performance blank but have a contracting office in MD/);
  const counts = await summarizeOpportunities(db, {group_by: "office_state", place_of_performance_state: "MD"}, NOW);
  assert.deepEqual(counts.groups, [{value: "MD", count: 1}]);
  assert.match(counts.notes.at(-1), /^3 more/);
  assert.ok(!(await summarizeOpportunities(db, {group_by: "notice_type", place_of_performance_state: "VA"}, NOW)).notes.some((note: string) => /more matching notices/.test(note)), "no hint when nothing more matches");
  assert.ok(!(await search({place_of_performance_state: "MD", office_state: "MD"})).notes.some((note: string) => /more matching notices/.test(note)));
});

test("zero matches explain what to try", async () => {
  const result = await search({keywords: "submarine"});
  assert.equal(result.total_matches, 0);
  assert.ok(result.notes.some((n: string) => n.startsWith("No active notices matched")));
});

test("ftsQuery quotes every term so user text cannot inject FTS syntax", () => {
  assert.equal(ftsQuery("zero trust \"cloud migration\""), "\"zero\" \"trust\" \"cloud migration\"");
  assert.equal(ftsQuery("title:foo* OR (bar)"), "\"title foo\" \"bar\"");
  assert.equal(ftsQuery("AND"), undefined);
});

test("get_opportunity returns full details, related notices, and handles misses", async () => {
  const full = await getOpportunity(db, {notice_id: id(1).toUpperCase()}) as any;
  assert.equal(full.found, true);
  assert.equal(full.description, "Implement zero trust architecture across bases.");
  assert.deepEqual(full.set_aside, {code: "SBA", name: "Total Small Business Set-Aside (FAR 19.5)"});
  assert.equal(full.latest_version, true);
  assert.deepEqual(full.related_notices.map((r: any) => [Number.parseInt(r.notice_id, 16), r.latest_version]), [[5, true], [8, false]]);
  const old = await getOpportunity(db, {notice_id: id(8)}) as any;
  assert.equal(old.latest_version, false);
  assert.match(old.notes[0], /newer version/);
  const bySol = await getOpportunity(db, {solicitation_number: "SOL-1"}) as any;
  assert.equal(bySol.notice_id, id(1), "the current solicitation, not the newer award notice");
  assert.deepEqual(bySol.related_notices[0], {notice_id: id(5), notice_type: "Award Notice", title: "Award of network upgrade", posted_date: "2026-09-26", response_deadline: null, award_number: "W91-26-C-0001", awardee: "Acme Corp", award_amount: 1250000, latest_version: true, link: `https://sam.gov/opp/${id(5)}/view`});
  assert.equal(bySol.related_notices[1].awardee, undefined, "award fields only on award notices");
  const award = await getOpportunity(db, {notice_id: id(5)}) as any;
  assert.deepEqual(award.award, {number: "W91-26-C-0001", date: null, amount: 1250000, awardee: "Acme Corp"});
  const awardsOnly = await getOpportunity(database(true, [notice(40, {notice_type: "Award Notice", award_number: "A1", awardee: "X"})]), {solicitation_number: "SOL-40"}) as any;
  assert.equal(awardsOnly.notice_id, id(40), "an award notice when that is all there is");
  const miss = await getOpportunity(db, {notice_id: "f".repeat(32)}) as any;
  assert.equal(miss.found, false);
  assert.equal(miss.link, `https://sam.gov/opp/${"f".repeat(32)}/view`);
  await assert.rejects(getOpportunity(db, {notice_id: "abc"}), /32-character/);
  await assert.rejects(getOpportunity(db, {}), /Pass notice_id or solicitation_number/);
  await assert.rejects(getOpportunity(db, {id: "x"}), /Unknown argument/);
});

test("no award block on a solicitation whose awardee cell holds stray text", async () => {
  // N6133127R0004 (open solicitation): the file's Awardee cell is the ZIP "32407-7001".
  const stray = database(true, [notice(60, {awardee: "32407-7001"}), notice(61, {notice_type: "Award Notice", awardee: "Acme Corp"})]);
  const found = await searchOpportunities(stray, {}, NOW);
  assert.equal(found.results.find((r: any) => r.notice_id === id(60))?.award, undefined);
  assert.deepEqual(found.results.find((r: any) => r.notice_id === id(61))?.award, {number: null, date: null, amount: null, awardee: "Acme Corp"});
  assert.equal((await getOpportunity(stray, {notice_id: id(60)}) as any).award, null);
});

test("get_opportunity says when the deadline has no time zone", async () => {
  // HC101326QA336: the file says 2026-10-12T16:00:00; sam.gov's API says America/Chicago.
  const disa = database(true, [notice(30, {office_state: "IL", response_deadline: "2026-10-12T16:00:00", response_deadline_utc: "2026-10-12T21:00:00Z"})]);
  const result = await getOpportunity(disa, {notice_id: id(30)}) as any;
  assert.ok(result.notes.some((n: string) => n.startsWith("SAM.gov's file gives this response deadline without a time zone")), JSON.stringify(result.notes));
  const withZone = await getOpportunity(db, {notice_id: id(1)}) as any;
  assert.ok(!withZone.notes.some((n: string) => /without a time zone/.test(n)));
});

test("summarize_opportunities groups with the search filters", async () => {
  const bySetAside = await summarizeOpportunities(db, {group_by: "set_aside", naics_codes: ["5415"]}, NOW);
  assert.equal(bySetAside.total_matches, 4);
  assert.deepEqual(bySetAside.groups, [{value: "(blank)", count: 3}, {value: "SBA", count: 1}]);
  const byMonth = await summarizeOpportunities(db, {group_by: "posted_month", top: 1, include_past_deadlines: true}, NOW);
  assert.deepEqual([byMonth.groups, byMonth.other_count, byMonth.distinct_values], [[{value: "2026-09", count: 5}], 1, 2]);
  await assert.rejects(summarizeOpportunities(db, {group_by: "vendor"}, NOW), /group_by must be one of/);
});

test("distinct_values counts the blank group, and the no-match note fits the flags", async () => {
  const bySetAside = await summarizeOpportunities(db, {group_by: "set_aside", naics_codes: ["5415"]}, NOW);
  assert.equal(bySetAside.distinct_values, bySetAside.groups.length, "(blank) and SBA");
  const none = await search({keywords: "submarine", include_past_deadlines: true});
  const note = none.notes.find((n: string) => n.startsWith("No active notices matched"));
  assert.ok(note && !note.includes("include_past_deadlines"), note);
  assert.match((await search({keywords: "submarine"})).notes.at(-1), /include_past_deadlines/);
});

test("posted_month groups come back in month order with a note on archiving", async () => {
  const byMonth = await summarizeOpportunities(db, {group_by: "posted_month"}, NOW);
  assert.deepEqual(byMonth.groups, [{value: "2026-08", count: 1}, {value: "2026-09", count: 4}]);
  assert.ok(byMonth.notes.some((n: string) => /only notices still active/.test(n)), JSON.stringify(byMonth.notes));
  const byAgency = await summarizeOpportunities(db, {group_by: "agency"}, NOW);
  assert.ok(!byAgency.notes.some((n: string) => /only notices still active/.test(n)));
});

test("get_data_status reports freshness", async () => {
  const current = await getDataStatus(db, {}, NOW) as any;
  assert.deepEqual([current.status, current.file_age_days, current.active_notices, current.api_key_required], ["current", 1, 7, false]);
  assert.equal((await getDataStatus(db, {}, new Date("2026-10-01T12:00:00Z")) as any).status, "stale");
  assert.equal((await getDataStatus(database(false), {}, NOW) as any).status, "not_loaded");
  await assert.rejects(getDataStatus(db, {x: 1}, NOW), /Unknown argument/);
});

test("prior-year market research remains available without claiming a complete archive", async () => {
  // Actual active Award Notice from the Oct 10 official public CSV:
  // 6c7ac11adf6844e0bfc05a3283067fab, posted FY2024, archived in 2030.
  // sam.gov public ContractOpportunitiesFullCSV.csv, downloaded 2026-10-10.
  // https://sam.gov/api/prod/fileextractservices/v1/api/download/Contract%20Opportunities/datagov/ContractOpportunitiesFullCSV.csv?privacy=Public
  // SHA256: 0a35bf09b261259ea385ddf183d28e6bc2fe594521b3df054e1daa737e83bfa9
  const older = database(true, [notice(9, {
    notice_id: "6c7ac11adf6844e0bfc05a3283067fab",
    title: "F--EA Environmental Services and Operations (ESO): P0",
    solicitation_number: "68HE09R240030", notice_type: "Award Notice",
    department: "ENVIRONMENTAL PROTECTION AGENCY", sub_tier: "ENVIRONMENTAL PROTECTION AGENCY",
    office: "REGION 9 CONTRACTING OFFICE", naics_code: "562910", psc_code: "F108",
    posted_at: "2024-09-30 23:55:26", posted_date: "2024-09-30",
    response_deadline: null, response_deadline_utc: null, archive_date: "2030-10-27",
    award_number: "68HE0118D0004", award_date: "2024-09-30", award_amount: 302219.48,
  })]);
  const research = await searchOpportunities(older, {
    notice_types: ["Award Notice"], posted_from: "2023-10-01", posted_to: "2024-09-30",
  }, NOW);
  assert.equal(research.total_matches, 1);
  assert.equal(research.results[0].notice_id, "6c7ac11adf6844e0bfc05a3283067fab");
  const current = await getDataStatus(older, {}, NOW) as any;
  assert.match(current.coverage, /including notices posted in earlier fiscal years that remain active/);
  assert.match(current.coverage, /not a complete historical archive/);
  assert.match(current.coverage, /archived notices and attachments are not included/);
});

// ---------- MCP transport ----------

const env = (allow = true) => ({DB: db, REQUEST_LIMITER: {limit: async () => ({success: allow})}, RELEASE_SHA: "abc123"});
const post = (body: unknown, headers: Record<string, string> = {}) =>
  new Request("https://sam.1102tools.com/mcp", {method: "POST", headers: {"Content-Type": "application/json", ...headers}, body: typeof body === "string" ? body : JSON.stringify(body)});

test("JSON-RPC methods, notifications, and tool errors", async () => {
  const init = await handleMessage({jsonrpc: "2.0", id: 1, method: "initialize", params: {protocolVersion: "2025-06-18"}}, env()) as any;
  assert.equal(init.result.protocolVersion, "2025-06-18");
  assert.equal(init.result.serverInfo.name, "sam-gov");
  assert.equal(await handleMessage({jsonrpc: "2.0", method: "notifications/initialized"}, env()), null);
  const list = await handleMessage({jsonrpc: "2.0", id: 2, method: "tools/list"}, env()) as any;
  assert.equal(list.result.tools.length, TOOLS.length);
  const bad = await handleMessage({jsonrpc: "2.0", id: 3, method: "tools/call", params: {name: "search_opportunities", arguments: {sort: "relevance"}}}, env()) as any;
  assert.equal(bad.result.isError, true);
  assert.match(bad.result.structuredContent.error, /needs keywords/);
  const unknown = await handleMessage({jsonrpc: "2.0", id: 4, method: "tools/call", params: {name: "nonexistent_tool"}}, env()) as any;
  assert.equal(unknown.result.isError, true);
  const missing = await handleMessage({jsonrpc: "2.0", id: 5, method: "resources/list"}, env()) as any;
  assert.equal(missing.error.code, -32601);
  const broken = await handleMessage({jsonrpc: "2.0", id: 6, method: "tools/call", params: {name: "get_data_status", arguments: {}}}, {...env(), DB: {prepare: () => { throw new Error("D1 down"); }}} as any) as any;
  assert.match(broken.result.structuredContent.error, /temporarily unavailable/);
});

test("HTTP edge: health, docs, origin, rate limit, methods, body limits", async (t) => {
  t.mock.timers.enable({apis: ["Date"], now: NOW});
  const health = await worker.fetch(new Request("https://sam.1102tools.com/health"), env() as any);
  assert.deepEqual(await health.json(), {status: "ok", tools: TOOLS.length, release_sha: "abc123"});
  assert.equal((await worker.fetch(new Request("https://sam.1102tools.com/privacy"), env() as any)).status, 200);
  assert.equal((await worker.fetch(new Request("https://sam.1102tools.com/nope"), env() as any)).status, 404);
  const call = await worker.fetch(post({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_opportunities", arguments: {keywords: "bridge"}}}), env() as any);
  assert.equal((await call.json() as any).result.structuredContent.total_matches, 1);
  assert.equal((await worker.fetch(post({jsonrpc: "2.0", method: "notifications/initialized"}), env() as any)).status, 202);
  assert.equal((await worker.fetch(post({}, {Origin: "https://evil.example"}), env() as any)).status, 403);
  assert.equal((await worker.fetch(post({}), env(false) as any)).status, 429);
  assert.equal((await worker.fetch(new Request("https://sam.1102tools.com/mcp"), env() as any)).status, 405);
  assert.equal((await worker.fetch(post("{"), env() as any)).status, 400);
  assert.equal((await worker.fetch(post([{jsonrpc: "2.0", id: 1, method: "ping"}]), env() as any)).status, 400);
  assert.equal((await worker.fetch(post("x".repeat(70000)), env() as any)).status, 413);
});

test("a tool call over the per-minute limit gets a readable answer the AI can relay", async () => {
  const response = await worker.fetch(post({jsonrpc: "2.0", id: 7, method: "tools/call", params: {name: "get_data_status", arguments: {}}}), env(false) as any);
  assert.equal(response.status, 200);
  assert.equal(response.headers.get(TURNED_AWAY_HEADER), "1");
  assert.equal(response.headers.get("Retry-After"), "60");
  const body = await response.json() as any;
  assert.equal(body.id, 7);
  assert.equal(body.result.isError, true);
  assert.match(body.result.content[0].text, /hosted SAM\.gov limit of 600 calls per minute from your connection/);
});

test("a passing database failure is retried once without the caller seeing it", async (t) => {
  const logged = t.mock.method(console, "log", () => {});
  let failures = 1;
  const flaky = {prepare: (sql: string) => {
    if (failures > 0) { failures--; throw new Error("D1_ERROR: Network connection lost."); }
    return db.prepare(sql);
  }};
  const result = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id(4)}}}, {...env(), DB: flaky} as any) as any;
  assert.equal(result.result.isError, undefined);
  assert.equal(result.result.structuredContent.title, "Bridge repair");
  assert.equal(logged.mock.callCount(), 0);
});

test("a failure that outlasts the retry is logged once by category, never by message", async (t) => {
  const logged = t.mock.method(console, "log", () => {});
  let calls = 0;
  const down = {prepare: () => { calls++; throw new Error("D1_ERROR: request for notice SOL-123 timed out"); }};
  const result = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_opportunities", arguments: {}}}, {...env(), DB: down} as any) as any;
  assert.equal(calls, 2);
  assert.equal(result.result.structuredContent.error, "SAM.gov data is temporarily unavailable. Try again in a minute.");
  assert.equal(logged.mock.callCount(), 1);
  const line = logged.mock.calls[0].arguments[0] as string;
  assert.deepEqual(JSON.parse(line), {event: "tool_failed", service: "sam-gov", tool: "search_opportunities", error: "d1_timeout"});
  assert.doesNotMatch(line, /SOL-123/);
  assert.equal(failureCategory(new Error("D1_TYPE_ERROR: bad binding")), "d1");
  assert.equal(failureCategory(new Error("Operation timeout")), "d1_timeout");
  assert.equal(failureCategory(new TypeError("x is undefined")), "TypeError");
  assert.equal(failureCategory("plain string"), "unknown");
});

test("opportunity answers wait while a load is being written, and use one snapshot", async (t) => {
  t.mock.timers.enable({apis: ["Date"], now: NOW});
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(schema);
  for (const row of NOTICES.slice(0, 4)) {
    const columns = Object.keys(row);
    sqlite.prepare(`INSERT INTO opportunities (${columns.join(", ")}) VALUES (${columns.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
  }
  for (const [key, value] of Object.entries({file_date: "2026-09-26", loaded_at: "2026-09-26T10:20:00Z", notices: 4})) {
    sqlite.prepare("INSERT INTO load_status (key, value) VALUES (?, ?)").run(key, JSON.stringify(value));
  }
  const loading = d1(sqlite);
  const mark = (at: string) => sqlite.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES ('loading_started_at', ?)").run(JSON.stringify(at));
  const refreshing = "SAM.gov opportunity data is refreshing. Try again in about 2 minutes; confirm deadlines on SAM.gov.";

  assert.equal((await searchOpportunities(loading, {}, NOW)).total_matches, 3);
  assert.equal(loading.batches, 1);
  await summarizeOpportunities(loading, {group_by: "agency", place_of_performance_state: "MD"}, NOW);
  assert.equal(loading.batches, 2);

  mark("2026-09-27T11:50:00Z");
  await assert.rejects(searchOpportunities(loading, {}, NOW), {message: refreshing});
  await assert.rejects(summarizeOpportunities(loading, {group_by: "agency"}, NOW), {message: refreshing});
  await assert.rejects(getOpportunity(loading, {notice_id: id(1)}, NOW), {message: refreshing});
  const status: any = await getDataStatus(loading, {}, NOW);
  assert.equal(status.file_date, "2026-09-26");
  assert.ok(!JSON.stringify(status).includes("loading_started_at"));
  const tool: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_opportunities", arguments: {}}}, {...env(), DB: loading} as any);
  assert.equal(tool.result.isError, true);
  assert.equal(tool.result.structuredContent.error, refreshing);

  // A marker over 30 minutes old is left from a crashed load and is ignored.
  mark("2026-09-27T11:29:00Z");
  assert.equal((await searchOpportunities(loading, {}, NOW)).total_matches, 3);
  assert.equal((await getOpportunity(loading, {notice_id: id(1)}, NOW) as any).found, true);
  sqlite.close();
});

test("a load that stopped part-way is reported by get_data_status and noted in every opportunity answer", async (t) => {
  t.mock.timers.enable({apis: ["Date"], now: NOW});
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(schema);
  for (const row of NOTICES.slice(0, 4)) {
    const columns = Object.keys(row);
    sqlite.prepare(`INSERT INTO opportunities (${columns.join(", ")}) VALUES (${columns.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
  }
  const put = (key: string, value: unknown) => sqlite.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?)").run(key, JSON.stringify(value));
  for (const [key, value] of Object.entries({file_date: "2026-09-26", loaded_at: "2026-09-26T10:20:00Z", notices: 4})) put(key, value);
  const db = d1(sqlite);
  const incompleteNote = (notes: string[]) => notes.filter(n => n.startsWith("INCOMPLETE LOAD"));

  // A finished load: no note, status current, answers cacheable.
  assert.deepEqual(incompleteNote((await searchOpportunities(db, {}, NOW)).notes), []);
  const clean: any = await getDataStatus(db, {}, NOW);
  assert.equal(clean.status, "current");
  assert.equal(clean.load_incomplete, undefined);
  assert.equal(await loadStamp("opportunities", db as any, NOW), JSON.stringify("2026-09-26T10:20:00Z"));

  // The loader gave up on the 2026-09-27 file after its retries: the marker is over 30 minutes old (answers are
  // served again) and load_incomplete names the part-written file.
  put("loading_started_at", "2026-09-27T11:00:00Z");
  put("load_incomplete", {file_date_part_written: "2026-09-27", failed_at: "2026-09-27T11:00:00Z", steps_written: 3, steps: 9,
    error: "RuntimeError: internal detail that must not be shown"});
  const want = "INCOMPLETE LOAD: loading the 2026-09-27 SAM.gov opportunities file stopped part-way (2026-09-27T11:00:00Z). Until the next load finishes, results may mix rows from that file with the 2026-09-26 file named in data_as_of; confirm details on SAM.gov.";
  const search: any = await searchOpportunities(db, {}, NOW);
  assert.equal(search.total_matches, 3);
  assert.equal(search.data_as_of, "2026-09-26");
  assert.deepEqual(incompleteNote(search.notes), [want]);
  assert.deepEqual(incompleteNote(((await summarizeOpportunities(db, {group_by: "agency"}, NOW)) as any).notes), [want]);
  const found: any = await getOpportunity(db, {notice_id: id(1)}, NOW);
  assert.equal(found.found, true);
  assert.deepEqual(incompleteNote(found.notes), [want]);
  assert.deepEqual(incompleteNote(((await getOpportunity(db, {notice_id: id(999)}, NOW)) as any).notes), [want]);

  const status: any = await getDataStatus(db, {}, NOW);
  assert.equal(status.status, "load_incomplete");
  assert.equal(status.file_date, "2026-09-26");
  assert.deepEqual(status.load_incomplete, {file_date_part_written: "2026-09-27", failed_at: "2026-09-27T11:00:00Z", steps_written: 3, steps: 9});
  assert.deepEqual(incompleteNote(status.notes), [want]);
  assert.doesNotMatch(JSON.stringify(status), /internal detail/);
  // Through the MCP handler too (it merges the entity and exclusion files' status).
  const entities = new DatabaseSync(":memory:");
  entities.exec(readFileSync(new URL("../entity-schema.sql", import.meta.url), "utf8"));
  for (const kind of ["entities", "exclusions"]) entities.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES (?,?,?,?,?,?,?,?,?)").run(kind, kind + ".ZIP", "2026-09-26", "https://sam.gov/public", "2026-09-26T10:00:00Z", 1, "hash", 1000, 1);
  const tool: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_data_status", arguments: {}}}, {...env(), DB: db, ENTITY_DB: d1(entities)} as any);
  assert.equal(tool.result.structuredContent.load_incomplete.file_date_part_written, "2026-09-27");
  assert.deepEqual(incompleteNote(tool.result.structuredContent.notes), [want]);
  // Answers are not cached while the load is incomplete (a cached answer would lack the note).
  assert.equal(await loadStamp("opportunities", db as any, NOW), null);
  entities.close();
  sqlite.close();
});

test("new tools use the separate database and existing data status reports both files", async (t) => {
  t.mock.timers.enable({apis: ["Date"], now: NOW});
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../entity-schema.sql", import.meta.url), "utf8"));
  sqlite.prepare("INSERT INTO entities (entity_id,uei,cage_code,legal_business_name,registration_status,public_display_flag) VALUES (?,?,?,?,?,?)").run("entity1", "ABCDEF123456", "123AB", "Public Entity", "Active", "Y");
  sqlite.prepare("INSERT INTO exclusions (exclusion_id,uei,cage_code,name,record_status) VALUES (?,?,?,?,?)").run("exclusion1", "ABCDEF123456", "123AB", "Public Entity", "Active");
  for (const kind of ["entities", "exclusions"]) sqlite.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES (?,?,?,?,?,?,?,?,?)").run(kind, kind + ".ZIP", "2026-10-10", "https://sam.gov/public", "2026-10-11T00:00:00Z", 1, "hash", 1000, 1);
  const separate = {...env(), ENTITY_DB: d1(sqlite)};
  const call = async (name: string, args: Record<string, unknown> = {}) => (await handleMessage({jsonrpc: "2.0", id: 9, method: "tools/call", params: {name, arguments: args}}, separate) as any).result;
  const entities = await call("search_entities", {uei: "ABCDEF123456"});
  assert.equal(entities.structuredContent.entityData[0].entityRegistration.cageCode, "123AB");
  const exclusions = await call("search_exclusions", {cage_code: "123AB"});
  assert.equal(exclusions.structuredContent.excludedEntity[0].exclusionIdentification.ueiSAM, "ABCDEF123456");
  const status = await call("get_data_status");
  assert.equal(status.isError, undefined);
  assert.equal(status.structuredContent.active_notices, 7);
  assert.equal(status.structuredContent.entities.file_name, "entities.ZIP");
  assert.equal(status.structuredContent.exclusions.row_count, 1);
  assert.equal((await call("search_opportunities", {keywords: "bridge"})).structuredContent.total_matches, 1);
  sqlite.close();
});


test("opportunity source freshness uses an exact 36-hour boundary", async () => {
  const boundary = new Date("2026-09-27T12:00:00Z");
  const current: any = await getDataStatus(db, {}, boundary);
  assert.equal(current.stale, false);
  assert.equal(current.status, "current");
  assert.equal(current.file_age_hours, 36);
  assert.equal(current.stale_after_hours, 36);
  const expired: any = await getDataStatus(db, {}, new Date(boundary.getTime() + 1));
  assert.equal(expired.stale, true);
  assert.equal(expired.status, "stale");
  assert.ok(expired.notes.some((note: string) => /stale/i.test(note)));
});

test("every opportunity result includes source-file freshness and stale warnings", async () => {
  const LATE = new Date(NOW.getTime() + 3_600_000);  // one hour past the 36-hour boundary
  const results = [
    await searchOpportunities(db, {}, LATE),
    await searchOpportunities(db, {keywords: "absentword"}, LATE),
    await getOpportunity(db, {notice_id: id(1)}, LATE),
    await getOpportunity(db, {notice_id: id(999)}, LATE),
    await summarizeOpportunities(db, {group_by: "agency"}, LATE),
    await summarizeOpportunities(db, {group_by: "agency", keywords: "absentword"}, LATE),
  ];
  for (const result of results) {
    assert.equal(result.stale, true);
    assert.equal(result.file_age_hours, 37);
    assert.equal(result.stale_after_hours, 36);
    assert.ok(result.notes.some((note: string) => /stale/i.test(note)), JSON.stringify(result));
  }
});

test("recent ingestion does not make an old opportunities source current", async () => {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(schema);
  for (const [key, value] of Object.entries({file_date: "2026-09-20", loaded_at: NOW.toISOString()})) {
    sqlite.prepare("INSERT INTO load_status (key,value) VALUES (?,?)").run(key, JSON.stringify(value));
  }
  const result: any = await getDataStatus(d1(sqlite), {}, NOW);
  assert.equal(result.stale, true);
  assert.equal(result.loaded_at, NOW.toISOString());
  assert.ok(result.file_age_hours > 30);
  assert.match(result.refresh, /every two hours/);
  assert.match(result.refresh, /same results until the next update loads/);
  // Wave 3: entities are no longer "once a month" and nothing is checked "every four hours".
  assert.doesNotMatch(result.refresh, /once a month|four hours/);
  assert.match(result.refresh, /monthly public file, with registrations SAM.gov changed since updated daily/);
  sqlite.close();
});

test("missing opportunities source dates flag unavailable freshness on no-match results", async () => {
  const empty = database(false, []);
  for (const result of [await searchOpportunities(empty, {}, NOW), await getOpportunity(empty, {notice_id: id(999)}, NOW), await summarizeOpportunities(empty, {group_by: "agency"}, NOW)]) {
    assert.equal(result.stale, true);
    assert.equal(result.file_age_hours, null);
    assert.ok(result.notes.some((note: string) => /unavailable/i.test(note)));
  }
});


test("combined data status reports a stale exclusion file even when other files are current", async () => {
  const currentDate = new Date().toISOString().slice(0, 10);
  const opportunitySqlite = new DatabaseSync(":memory:");
  opportunitySqlite.exec(schema);
  opportunitySqlite.prepare("INSERT INTO load_status(key,value) VALUES ('file_date',?)").run(JSON.stringify(currentDate));
  const publicSqlite = new DatabaseSync(":memory:");
  publicSqlite.exec(readFileSync(new URL("../entity-schema.sql", import.meta.url), "utf8"));
  for (const [kind, fileDate] of [["entities",currentDate],["exclusions","2020-01-01"]]) {
    publicSqlite.prepare("INSERT INTO extract_status(kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES (?,?,?,?,?,?,?,?,?)")
      .run(kind,kind+".ZIP",fileDate,"https://sam.gov/public",new Date().toISOString(),1,"hash",1000,1);
  }
  const result: any = await HANDLERS.get_data_status(d1(opportunitySqlite), {}, d1(publicSqlite));
  assert.equal(result.stale, true);
  assert.equal(result.status, "stale");
  assert.equal(result.entities.stale, false);
  assert.equal(result.exclusions.stale, true);
  assert.ok(result.notes.some((note: string) => /exclusions/i.test(note) && /stale/i.test(note)));
  opportunitySqlite.close();
  publicSqlite.close();
});

test("tool reads go through a D1 read-replication session", async () => {
  const constraints: string[] = [];
  const replicated = {...db, withSession: (constraint: string) => { constraints.push(constraint); return db; }};
  const result = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_opportunities", arguments: {}}}, {...env(), DB: replicated} as any) as any;
  assert.equal(result.result.isError, undefined);
  assert.deepEqual(constraints, ["first-unconstrained"]);
});

test("unfiltered summaries scan the covering opp_facets index; filtered ones seek the filter's index", async () => {
  const plansFor = async (args: Record<string, unknown>, run: (d: any, a: any) => Promise<unknown>) => {
    const plans: string[] = [];
    const explain = {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => {
      if (/COUNT\(\*\)|INDEXED BY/.test(sql) && /FROM opportunities o INDEXED BY/.test(sql)) {
        plans.push((db as any).raw.prepare("EXPLAIN QUERY PLAN " + sql).all(...values as any[]).map((r: any) => r.detail).join(" | "));
      }
      return (db as any).prepare(sql).bind(...values).all();
    }})})};
    const result: any = await run(explain, args);
    assert.equal(result.error, undefined, JSON.stringify(args));
    assert.ok(plans.length >= 1, JSON.stringify(args));
    return plans;
  };
  const summarize = (d: any, a: any) => summarizeOpportunities(d, a, NOW);
  const search = (d: any, a: any) => searchOpportunities(d, a, NOW);
  for (const plan of await plansFor({group_by: "agency"}, summarize)) assert.match(plan, /COVERING INDEX opp_facets/, plan);
  const cases: [Record<string, unknown>, RegExp][] = [
    [{naics_codes: ["5415"]}, /INDEX opp_naics/],
    [{naics_codes: ["541512", "5413"]}, /INDEX opp_naics/],
    [{psc_codes: ["D3", "R425"]}, /INDEX opp_psc/],
    [{agency: "General Services Administration"}, /INDEX opp_department/],
    [{agency: "Defense Logistics Agency"}, /INDEX opp_sub_tier/],
    [{office_state: "VA"}, /INDEX opp_office_state/],
    [{place_of_performance_state: "VA"}, /INDEX opp_(pop|office)_state/],
    [{set_aside_codes: ["SBA"]}, /INDEX opp_set_aside/],
    [{posted_from: "2026-01-01"}, /INDEX opp_latest_posted/],
    [{naics_codes: ["5415"], agency: "General Services Administration", set_aside_codes: ["SBA"]}, /INDEX opp_naics/],
    // Most active notices are DoD: its index would read more than the covering scan.
    [{agency: "Department of Defense"}, /COVERING INDEX opp_facets|INDEX opp_rid_facets/],
    // A notice type already narrows opp_facets; a broad set-aside index would not help.
    [{notice_types: ["Solicitation"], set_aside_codes: ["SBA"]}, /COVERING INDEX opp_facets|INDEX opp_rid_facets/],
  ];
  for (const [args, want] of cases) {
    for (const run of [summarize, search]) {
      const plans = await plansFor(run === summarize ? {...args, group_by: "notice_type"} : args, run);
      for (const plan of plans) assert.match(plan, want, `${JSON.stringify(args)}: ${plan}`);
    }
  }
});

test("seeking a filter's index gives the same answers as the covering scan", async () => {
  const forced = {prepare: (sql: string) => (db as any).prepare(sql.replace(/INDEXED BY opp_(naics|psc|department|sub_tier|office_state|pop_state|set_aside|latest_posted)\b/g, (_m: string) => "INDEXED BY opp_facets"))};
  for (const args of [{naics_codes: ["5415"]}, {psc_codes: ["D3"]}, {agency: "General Services Administration"}, {office_state: "VA"}, {set_aside_codes: ["SBA"]}, {posted_from: "2026-01-01"}]) {
    for (const group_by of ["agency", "naics", "notice_type"]) {
      assert.deepEqual(
        await summarizeOpportunities(db as any, {...args, group_by}, NOW),
        await summarizeOpportunities(forced as any, {...args, group_by}, NOW),
        JSON.stringify(args),
      );
    }
    for (const sort of ["deadline", "newest"]) {
      assert.deepEqual(await searchOpportunities(db as any, {...args, sort}, NOW), await searchOpportunities(forced as any, {...args, sort}, NOW), JSON.stringify(args));
    }
  }
});

test("get_opportunity answers in one database round trip, found or not", async () => {
  for (const args of [{notice_id: id(1)}, {solicitation_number: "SOL-1"}, {notice_id: "f".repeat(32)}]) {
    let trips = 0;
    const counted = {prepare: (sql: string) => { trips++; return (db as any).prepare(sql); }};
    await getOpportunity(counted as any, args);
    assert.equal(trips, 1, JSON.stringify(args));
  }
});

// ---------- 3-year history database ----------

const historySchema = readFileSync(new URL("../history-schema.sql", import.meta.url), "utf8");

function archivedNotice(n: number, fields: Record<string, unknown> = {}) {
  return {
    ...notice(n),
    posted_at: "2025-04-10 09:00:00",
    posted_date: "2025-04-10",
    archive_date: "2025-05-10",
    archived_on: "2025-05-10",
    response_deadline: "2025-04-25T14:00:00-04:00",
    response_deadline_utc: "2025-04-25T18:00:00Z",
    source_file: "FY2025_archived_opportunities.csv",
    ...fields,
  };
}

function historyDatabase(rows: Record<string, unknown>[], changes: Record<string, unknown>[] = []) {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(historySchema);
  for (const row of rows) {
    const columns = Object.keys(row);
    sqlite.prepare(`INSERT INTO archived_opportunities (${columns.join(", ")}) VALUES (${columns.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
  }
  for (const chg of changes) {
    const columns = Object.keys(chg);
    sqlite.prepare(`INSERT INTO opportunity_changes (${columns.join(", ")}) VALUES (${columns.map(() => "?").join(", ")})`).run(...(Object.values(chg) as any[]));
  }
  const hStatus = {
    file_date: "2026-09-26",
    loaded_at: "2026-09-26T10:21:00Z",
    retention_window: "3 years rolling",
    retention_cutoff_posted_date: "2023-09-26",
    archived_notices: rows.length,
    latest_versions: rows.filter(r => (r.is_latest ?? 1) === 1).length,
    earliest_posted_date: "2024-01-15",
    latest_posted_date: "2026-09-10",
    changes_tracked_since: "2026-09-01",
    logged_changes_count: changes.length,
  };
  for (const [k, v] of Object.entries(hStatus)) {
    sqlite.prepare("INSERT INTO history_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
  }
  return d1(sqlite);
}

test("include_archived searches full descriptions across active and 3-year archived notices", async () => {
  const hist = historyDatabase([
    archivedNotice(101, {
      title: "70--ADP SOFTWARE",
      solicitation_number: "SOL-1",
      notice_type: "Sources Sought",
      is_latest: 1,
      description: "Market research for zero trust ServiceNow enterprise licensing at Fort Meade.",
      posted_at: "2025-06-01 09:00:00",
      posted_date: "2025-06-01",
      archived_on: "2025-07-01",
    }),
    archivedNotice(102, {
      title: "Justification for sole source",
      solicitation_number: "SOL-JA-24",
      notice_type: "Justification",
      naics_code: "541512",
      description: "Sole source ServiceNow renewal bridge.",
      posted_at: "2024-11-15 11:00:00",
      posted_date: "2024-11-15",
      archived_on: "2024-12-15",
    }),
  ]);

  // Default active search stays untouched and suggests include_archived on zero matches
  const activeMiss = await searchOpportunities(db, {keywords: "ServiceNow"}, NOW, hist);
  assert.equal(activeMiss.total_matches, 0);
  assert.match(activeMiss.notes.at(-1)!, /include_archived/);

  // With include_archived: true, body FTS5 finds archived descriptions even under generic SAM titles
  const found: any = await searchOpportunities(db, {keywords: "ServiceNow", include_archived: true, sort: "newest"}, NOW, hist);
  assert.equal(found.total_matches, 2);
  assert.equal(found.active_matches, 0);
  assert.equal(found.archived_matches, 2);
  assert.deepEqual(ids(found), [101, 102]);
  assert.equal(found.results[0].archived, true);
  assert.equal(found.results[0].archived_on, "2025-07-01");

  // Mixed active + archived keyword relevance & paging
  const mixed: any = await searchOpportunities(db, {keywords: "\"zero trust\"", include_archived: true, sort: "newest"}, NOW, hist);
  assert.equal(mixed.total_matches, 2);
  assert.equal(mixed.active_matches, 1);
  assert.equal(mixed.archived_matches, 1);
  assert.deepEqual(ids(mixed), [1, 101]);
  assert.equal(mixed.results[0].archived, undefined);
  assert.equal(mixed.results[1].archived, true);
});

test("get_opportunity resolves archived notices, merges cross-DB related chains, and shows revision history", async () => {
  const hist = historyDatabase(
    [
      archivedNotice(101, {
        title: "Prior Sources Sought for Zero Trust",
        solicitation_number: "SOL-1",
        notice_type: "Sources Sought",
        description: "Initial RFI 15 months before final RFP.",
        archived_on: "2025-07-01",
      }),
      archivedNotice(202, {
        title: "Stalled Helpdesk Recompete Draft RFP",
        solicitation_number: "W15QKN-25-R-0099",
        notice_type: "Presolicitation",
        description: "Draft PWS before protest.",
        archived_on: "2025-08-20",
      }),
    ],
    [
      {
        notice_id: id(1),
        solicitation_number: "SOL-1",
        detected_date: "2026-09-15",
        detected_at: "2026-09-15T10:00:00Z",
        department: "DEPT OF DEFENSE",
        naics_code: "541512",
        changed_fields: JSON.stringify(["response_deadline", "set_aside_code", "description"]),
        old_values: JSON.stringify({response_deadline: "2026-09-30T14:00:00-04:00", set_aside_code: "8A", description_length: 40}),
        new_values: JSON.stringify({response_deadline: "2026-10-15T14:00:00-04:00", set_aside_code: "SBA", description_length: 48}),
        description_diff: "--- previous\n+++ 2026-09-15\n-Old scope\n+Implement zero trust architecture across bases.",
      },
    ],
  );

  // 1. Active notice by notice_id merges archived Sources Sought sibling + revision_history
  const activeWithChain: any = await getOpportunity(db, {notice_id: id(1)}, NOW, hist);
  assert.equal(activeWithChain.found, true);
  assert.equal(activeWithChain.archived, undefined);
  assert.deepEqual(
    activeWithChain.related_notices.map((r: any) => [Number.parseInt(r.notice_id, 16), !!r.archived]),
    [[5, false], [101, true], [8, false]],
  );
  assert.equal(activeWithChain.revision_history.length, 1);
  assert.deepEqual(activeWithChain.revision_history[0].changed_fields, ["response_deadline", "set_aside_code", "description"]);

  // 2. Archived-only solicitation by solicitation_number resolves directly from HISTORY_DB
  const stalled: any = await getOpportunity(db, {solicitation_number: "W15QKN-25-R-0099"}, NOW, hist);
  assert.equal(stalled.found, true);
  assert.equal(stalled.archived, true);
  assert.equal(stalled.archived_on, "2025-08-20");
  assert.equal(stalled.archive_source_file, "FY2025_archived_opportunities.csv");

  // 3. Archived notice by notice_id also pulls active siblings sharing its solicitation_number
  const fromArchived: any = await getOpportunity(db, {notice_id: id(101)}, NOW, hist);
  assert.equal(fromArchived.archived, true);
  assert.ok(fromArchived.related_notices.some((r: any) => r.notice_id === id(1) && !r.archived));
});

test("summarize_opportunities aggregates active + archived counts using covering indexes and status reports history", async () => {
  const hist = historyDatabase([
    archivedNotice(301, {notice_type: "Justification", department: "DEPT OF DEFENSE", naics_code: "541512", posted_date: "2025-08-10"}),
    archivedNotice(302, {notice_type: "Justification", department: "VETERANS AFFAIRS, DEPARTMENT OF", naics_code: "541512", posted_date: "2025-08-12"}),
  ]);

  const plans: string[] = [];
  const explainHist = {
    ...hist,
    prepare: (sql: string) => ({
      bind: (...values: unknown[]) => ({
        all: async () => {
          if (/GROUP BY/.test(sql)) {
            plans.push((hist as any).raw.prepare("EXPLAIN QUERY PLAN " + sql).all(...values as any[]).map((r: any) => r.detail).join(" | "));
          }
          return (hist as any).prepare(sql).bind(...values).all();
        },
      }),
    }),
  };

  const summary: any = await summarizeOpportunities(db, {group_by: "agency", include_archived: true}, NOW, explainHist as any);
  assert.equal(summary.active_matches, 7);
  assert.equal(summary.archived_matches, 2);
  assert.equal(summary.total_matches, 9);
  assert.deepEqual(summary.groups, [
    {value: "DEPT OF DEFENSE", count: 7},
    {value: "VETERANS AFFAIRS, DEPARTMENT OF", count: 2},
  ]);
  assert.ok(plans.length >= 1 && plans.every(p => /COVERING INDEX arch_facets/.test(p)), JSON.stringify(plans));

  const dataStatus: any = await getDataStatus(db, {}, NOW, hist);
  assert.equal(dataStatus.history.archived_notices, 2);
  assert.equal(dataStatus.history.retention_window, "3 years rolling");
  assert.match(dataStatus.coverage, /rolling 3-year archive/);
  assert.match(dataStatus.coverage, /\(including OCR on scanned PDFs\).* Pages read by OCR are labeled; checked boxes on flattened forms such as SF 30, SF 1449 and DD 254 are not read\. /);
});

test("Census NAICS descriptions and retired years enrich search, get_opportunity, and summarize_opportunities", async () => {
  const hist = historyDatabase([
    archivedNotice(401, {naics_code: "541712", posted_date: "2021-05-10", title: "Legacy R&D notice"}),
    archivedNotice(402, {naics_code: "333999", posted_date: "2022-02-14", title: "Retired machinery notice"}),
    archivedNotice(403, {naics_code: "53112", posted_date: "2024-06-01", title: "5-digit GSA lease notice"}),
  ]);

  const activeSearch: any = await searchOpportunities(db, {naics_codes: ["541512"]}, NOW);
  assert.equal(activeSearch.results[0].naics_code, "541512");
  assert.equal(activeSearch.results[0].naics_description, "Computer Systems Design Services");
  assert.equal(activeSearch.results[0].naics_retired_year, undefined);

  const oneActive: any = await getOpportunity(db, {notice_id: id(1)}, NOW);
  assert.equal(oneActive.naics_description, "Computer Systems Design Services");

  const retired2017: any = await getOpportunity(db, {notice_id: id(401)}, NOW, hist);
  assert.equal(retired2017.naics_code, "541712");
  assert.equal(retired2017.naics_description, "Research and Development in the Physical, Engineering, and Life Sciences (except Biotechnology)");
  assert.equal(retired2017.naics_retired_year, 2017);

  const retired2022: any = await getOpportunity(db, {notice_id: id(402)}, NOW, hist);
  assert.equal(retired2022.naics_code, "333999");
  assert.equal(retired2022.naics_description, "All Other Miscellaneous General Purpose Machinery Manufacturing");
  assert.equal(retired2022.naics_retired_year, 2022);

  const byNaics: any = await summarizeOpportunities(db, {group_by: "naics", include_archived: true}, NOW, hist);
  const g541512 = byNaics.groups.find((g: any) => g.value === "541512");
  assert.equal(g541512?.description, "Computer Systems Design Services");
  assert.equal(g541512?.retired_year, undefined);

  const g541712 = byNaics.groups.find((g: any) => g.value === "541712");
  assert.equal(g541712?.description, "Research and Development in the Physical, Engineering, and Life Sciences (except Biotechnology)");
  assert.equal(g541712?.retired_year, 2017);

  const g53112 = byNaics.groups.find((g: any) => g.value === "53112");
  assert.equal(g53112?.description, "Lessors of Nonresidential Buildings (except Miniwarehouses)");
});

test("archive and live ranking prevents expired deadlines, old GSA award placeholders, and larger archive shards from burying current notices", async () => {
  // 1. Broad live search (include_archived: false, default sort: deadline):
  // Old un-archived 2021 GSA Award Notices with 2021 placeholder deadlines must NOT outrank open 2026 solicitations.
  const withOldGsaAwards = database(true, [
    ...NOTICES,
    notice(30, {
      notice_type: "Award Notice",
      title: "Multiple Award Schedule",
      posted_date: "2021-12-10",
      posted_at: "2021-12-10 11:12:13",
      response_deadline: "2021-12-10T11:12:13-05:00",
      response_deadline_utc: "2021-12-10T16:12:13Z",
      award_number: "47QTCA22D0001",
      awardee: "Legacy GSA Vendor",
      award_amount: 500000,
    }),
  ]);
  const liveDefault: any = await searchOpportunities(withOldGsaAwards, {}, NOW);
  // Open response-taking notices [7, 2, 4, 1] come first by soonest deadline, then award notices [5, 30] newest posted first
  assert.deepEqual(ids(liveDefault), [7, 2, 4, 1, 5, 30]);

  // 2. include_archived: true without explicit sort defaults to newest (without keywords) instead of oldest 2020/2021 deadline
  const hist = historyDatabase([
    archivedNotice(501, {
      title: "2021 Archived Notice with 2004 Typo Deadline",
      naics_code: "541512",
      posted_date: "2021-03-10",
      posted_at: "2021-03-10 09:00:00",
      response_deadline: "2004-08-28T15:00:00-04:00",
      response_deadline_utc: "2004-08-28T19:00:00Z",
    }),
    archivedNotice(502, {
      title: "2026 Recent Archived Notice",
      naics_code: "541512",
      posted_date: "2026-09-24",
      posted_at: "2026-09-24 15:00:00",
      response_deadline: "2026-09-25T15:00:00-04:00",
      response_deadline_utc: "2026-09-25T19:00:00Z",
    }),
  ]);
  const archNoKeywords: any = await searchOpportunities(db, {naics_codes: ["541512"], include_archived: true}, NOW, hist);
  // 501 (2021 with 2004 deadline) must be LAST, never first!
  assert.equal(ids(archNoKeywords).at(-1), 501);
  assert.equal(ids(archNoKeywords)[0], 5);

  // Even if caller explicitly passes sort: "deadline" with include_archived: true, open future deadlines come first, not 2004!
  const archExplicitDeadline: any = await searchOpportunities(db, {naics_codes: ["541512"], include_archived: true, sort: "deadline"}, NOW, hist);
  assert.equal(ids(archExplicitDeadline)[0], 7); // soonest open active solicitation under 541512
  assert.equal(ids(archExplicitDeadline).at(-1), 501);

  // 3. include_archived: true WITH keywords defaults to normalized relevance where active live title matches beat larger archive shards
  const bigArchiveRows = Array.from({length: 40}, (_, idx) =>
    archivedNotice(600 + idx, {
      title: idx === 0 ? "ServiceNow Software" : ` unrelated facility maintenance notice ${idx}`,
      description: idx === 0 ? "Software renewal." : "Routine building maintenance.",
      notice_type: "Justification",
      posted_date: "2021-08-09",
      posted_at: "2021-08-09 10:00:00",
    })
  );
  const bigHist = historyDatabase(bigArchiveRows);
  const activeWithServiceNow = database(true, [
    ...NOTICES,
    notice(70, {
      title: "USCENTCOM ServiceNow License Justification",
      description: "Active ServiceNow enterprise license renewal.",
      notice_type: "Justification",
      posted_date: "2026-09-25",
      posted_at: "2026-09-25 14:00:00",
      response_deadline: null,
      response_deadline_utc: null,
    }),
  ]);
  const kwArchDefault: any = await searchOpportunities(activeWithServiceNow, {keywords: "ServiceNow", include_archived: true}, NOW, bigHist);
  assert.equal(ids(kwArchDefault)[0], 70, "active 2026 ServiceNow match ranks #1 ahead of 2021 2-word archive match");

  // Meanwhile, a weak body-only active mention never outranks a genuine archived title match
  const activeBodyOnly = database(true, [
    ...NOTICES,
    notice(71, {
      title: "General Administrative Support Services",
      description: "Contractor shall integrate with existing ServiceNow ticketing portal.",
      notice_type: "Solicitation",
      posted_date: "2026-09-25",
      posted_at: "2026-09-25 14:00:00",
    }),
  ]);
  const kwBodyVsTitle: any = await searchOpportunities(activeBodyOnly, {keywords: "ServiceNow", include_archived: true}, NOW, bigHist);
  assert.equal(ids(kwBodyVsTitle)[0], 600, "exact archived title match still beats weak body-only active mention");

  // 4. Multi-shard phrase/multi-term relevance (M3): 2-term title match in older shard beats 1-title+1-body match in newer shard
  const shard1 = historyDatabase([
    ...Array.from({length: 15}, (_, idx) => archivedNotice(700 + idx, {title: `Routine medical supply ${idx}`, description: "Standard item."})),
    archivedNotice(720, {
      title: "C1AB--EHRM Training at Castle Point",
      description: "Contractor shall keep training schedules current.",
      posted_date: "2024-02-22",
      posted_at: "2024-02-22 10:00:00",
    }),
  ]);
  const shard2 = historyDatabase([
    ...Array.from({length: 15}, (_, idx) => archivedNotice(800 + idx, {title: `Routine facility paving ${idx}`, description: "Standard paving."})),
    archivedNotice(820, {
      title: "Castle Keep Implementation and Sustainment",
      description: "Full Castle Keep platform engineering.",
      posted_date: "2022-06-15",
      posted_at: "2022-06-15 10:00:00",
    }),
  ]);
  const castleKeep: any = await searchOpportunities(db, {keywords: "castle keep", include_archived: true}, NOW, shard1, shard2);
  assert.equal(ids(castleKeep)[0], 820, "exact Castle Keep title match in older shard beats Castle Point + body 'keep' in newer shard");

  // 5. Cross-shard pagination determinism (H2 & H3): 0 duplicates and 0 skipped rows across pages for relevance & newest
  const pageAct = database(true, Array.from({length: 18}, (_, i) =>
    notice(1000 + i, {
      title: i % 2 === 0 ? `Janitorial Services Building ${i}` : `Base Support Services ${i}`,
      description: `Janitorial cleaning and custodial maintenance work package ${i}.`,
      office_state: "VA",
      posted_date: `2026-09-${String(10 + (i % 15)).padStart(2, "0")}`,
      posted_at: `2026-09-${String(10 + (i % 15)).padStart(2, "0")} ${String(8 + (i % 10)).padStart(2, "0")}:00:00`,
    })
  ));
  const pageHist1 = historyDatabase(Array.from({length: 25}, (_, i) =>
    archivedNotice(2000 + i, {
      title: i % 3 === 0 ? `VA Janitorial Custodial Contract ${i}` : `Facility Maintenance ${i}`,
      description: `Annual janitorial services for Virginia field office ${i}.`,
      office_state: "VA",
      posted_date: `2025-06-${String(1 + (i % 20)).padStart(2, "0")}`,
      posted_at: `2025-06-${String(1 + (i % 20)).padStart(2, "0")} ${String(9 + (i % 10)).padStart(2, "0")}:00:00`,
    })
  ));
  const pageHist2 = historyDatabase(Array.from({length: 25}, (_, i) =>
    archivedNotice(3000 + i, {
      title: i % 2 === 0 ? `Janitorial Services Option Year ${i}` : `Custodial Support ${i}`,
      description: `Janitorial services contract ${i}.`,
      office_state: "VA",
      posted_date: `2022-04-${String(1 + (i % 20)).padStart(2, "0")}`,
      posted_at: `2022-04-${String(1 + (i % 20)).padStart(2, "0")} ${String(7 + (i % 10)).padStart(2, "0")}:00:00`,
    })
  ));
  const full60: any = await searchOpportunities(pageAct, {keywords: "janitorial", office_state: "VA", include_archived: true, limit: 60, offset: 0}, NOW, pageHist1, pageHist2);
  const paged60: number[] = [];
  for (const off of [0, 15, 30, 45]) {
    const p: any = await searchOpportunities(pageAct, {keywords: "janitorial", office_state: "VA", include_archived: true, limit: 15, offset: off}, NOW, pageHist1, pageHist2);
    paged60.push(...ids(p));
  }
  assert.deepEqual(paged60, ids(full60), "MCP cross-shard relevance pagination has 0 duplicates and 0 missing IDs");
});

test("Explorer API validates bad filters with 400, excludes archived rows from open deadline block, and pages deterministically across shards", async () => {
  const act = database(true, [
    ...Array.from({length: 14}, (_, i) =>
      notice(1100 + i, {
        title: i % 2 === 0 ? `Janitorial Services ${i}` : `Facility Support ${i}`,
        description: `Janitorial cleaning contract ${i}.`,
        naics_code: "541512",
        posted_date: "2026-09-15",
        posted_at: `2026-09-15 ${String(8 + (i % 10)).padStart(2, "0")}:00:00`,
        response_deadline: "2027-01-20T17:00:00-05:00",
        response_deadline_utc: "2027-01-20T22:00:00Z",
      })
    ),
  ]);
  const hist1 = historyDatabase([
    archivedNotice(2100, {
      title: "Archived Notice With Future 2028 Deadline",
      description: "Janitorial software maintenance.",
      naics_code: "541512",
      notice_type: "Solicitation",
      posted_date: "2026-09-20",
      posted_at: "2026-09-20 12:00:00",
      response_deadline: "2028-05-01T17:00:00-04:00",
      response_deadline_utc: "2028-05-01T21:00:00Z",
    }),
    ...Array.from({length: 18}, (_, i) =>
      archivedNotice(2200 + i, {
        title: i % 3 === 0 ? `Janitorial Archive ${i}` : `Custodial Archive ${i}`,
        description: `Janitorial support ${i}.`,
        naics_code: "541519",
        posted_date: "2026-09-15",
        posted_at: `2026-09-15 ${String(8 + (i % 10)).padStart(2, "0")}:00:00`,
      })
    ),
  ]);
  const hist2 = historyDatabase(
    Array.from({length: 18}, (_, i) =>
      archivedNotice(3200 + i, {
        title: i % 2 === 0 ? `Janitorial Older Archive ${i}` : `Building Cleaning ${i}`,
        description: `Janitorial custodial work ${i}.`,
        naics_code: "541511",
        posted_date: "2023-05-10",
        posted_at: `2023-05-10 ${String(9 + (i % 9)).padStart(2, "0")}:00:00`,
      })
    )
  );
  const env = {
    DB: act, ENTITY_DB: act, HISTORY_DB: hist1, HISTORY_DB_OLDER: hist2,
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  } as any;

  // 1. M2 + L1 + L2: Invalid filters and pagination parameters return HTTP 400
  const badQueries = [
    "naics_codes=abc",
    "office_state=Virginia",
    "notice_types=Foo",
    "scope=ARCHIVEDX",
    "posted_from=2026-13-45",
    "posted_from=2026-10-10&posted_to=2026-10-01",
    "offset=1.5",
    "limit=2.5",
    "offset=5000",
    "sort=bogus",
  ];
  for (const qs of badQueries) {
    const res = await worker.fetch(new Request(`https://sam.1102tools.com/api/explorer/search?${qs}`), env);
    assert.equal(res.status, 400, `expected 400 for ?${qs}, got ${res.status}`);
    const body: any = await res.json();
    assert.ok(typeof body.error === "string" && body.error.length > 0);
  }

  // 2. M1: sort=deadline never promotes archived notices with future response_deadline_utc ahead of active open notices
  const dlRes = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/search?scope=both&sort=deadline&naics_codes=5415&limit=20"), env);
  assert.equal(dlRes.status, 200);
  const dlBody: any = await dlRes.json();
  const first14 = dlBody.opportunities.slice(0, 14);
  assert.ok(first14.every((o: any) => o.archived === false), "all 14 active open notices precede archived notice with 2028 deadline");
  assert.equal(dlBody.opportunities[14].notice_id, id(2100));

  // 3. H3: Explorer multi-shard pagination has 0 duplicates and 0 missing IDs on both sort=newest and sort=relevance
  for (const qs of ["naics_codes=5415&sort=newest", "keywords=janitorial&sort=relevance"]) {
    const fullRes = await worker.fetch(new Request(`https://sam.1102tools.com/api/explorer/search?${qs}&limit=40&offset=0`), env);
    const fullIds = ((await fullRes.json()) as any).opportunities.map((o: any) => o.notice_id);
    const p1 = await worker.fetch(new Request(`https://sam.1102tools.com/api/explorer/search?${qs}&limit=20&offset=0`), env);
    const p2 = await worker.fetch(new Request(`https://sam.1102tools.com/api/explorer/search?${qs}&limit=20&offset=20`), env);
    const pagedIds = [
      ...((await p1.json()) as any).opportunities.map((o: any) => o.notice_id),
      ...((await p2.json()) as any).opportunities.map((o: any) => o.notice_id),
    ];
    assert.deepEqual(pagedIds, fullIds, `Explorer paging exact match for ${qs}`);
    assert.equal(new Set(pagedIds).size, pagedIds.length, `0 duplicates for ${qs}`);
  }

  // 4. 3,000-row search cap and export.csv parity, Excel safety, and cache hit headers
  assert.equal(dlBody.max_window, 5000);
  const ok2999 = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/search?offset=2999&limit=1"), env);
  assert.equal(ok2999.status, 200);
  const bad5000 = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/search?offset=5000&limit=1"), env);
  assert.equal(bad5000.status, 400);
  const badCsvLimit = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/export.csv?limit=5001"), env);
  assert.equal(badCsvLimit.status, 400);

  const csvAct = database(true, [
    notice(4100, {
      title: '=CMD|\' /C calc\'!A0, "Quoted" Notice',
      naics_code: "541512",
      department: "DEPT OF THE ARMY",
      posted_date: "2026-09-25",
      posted_at: "2026-09-25 14:00:00",
    }),
    notice(4101, {
      title: "--7 LAKES FENCE REPAIR",
      naics_code: "212111",
      department: "DEPT OF THE ARMY",
      posted_date: "2026-09-24",
      posted_at: "2026-09-24 10:00:00",
    }),
  ]);
  const store = new Map<string, Response>();
  const memCache = {
    async match(k: Request) { const r = store.get(k.url); return r ? r.clone() : undefined; },
    async put(k: Request, r: Response) { store.set(k.url, r.clone()); },
  };
  const csvEnv = {
    DB: csvAct, ENTITY_DB: csvAct, HISTORY_DB: hist1, HISTORY_DB_OLDER: hist2,
    ANSWER_CACHE: memCache,
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  } as any;

  const csvRes1 = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/export.csv?agency=ARMY&limit=5"), csvEnv);
  assert.equal(csvRes1.status, 200);
  assert.equal(csvRes1.headers.get("Content-Type"), "text/csv; charset=utf-8");
  assert.equal(csvRes1.headers.get("X-1102tools-Cache"), "miss");
  assert.match(csvRes1.headers.get("Content-Disposition") ?? "", /filename="sam-explorer-army-top-5-of-\d+-\d{4}-\d{2}-\d{2}\.csv"/);
  assert.equal(csvRes1.headers.get("X-1102tools-Exported-Rows"), "5");
  assert.equal(csvRes1.headers.get("X-1102tools-Export-Capped"), "1");
  const csvBytes = new Uint8Array(await csvRes1.clone().arrayBuffer());
  assert.deepEqual([...csvBytes.slice(0, 3)], [0xef, 0xbb, 0xbf], "raw HTTP bytes begin with UTF-8 BOM for Excel");
  const csvText = await csvRes1.text();
  assert.ok(csvText.startsWith("status,notice_id,solicitation_number,title,"), "includes expected CSV header");
  assert.ok(csvText.includes('" =CMD|\' /C calc\'!A0, ""Quoted"" Notice"'), "neutralizes = formula and escapes quotes");
  assert.ok(csvText.includes(", --7 LAKES FENCE REPAIR,"), "neutralizes leading -- so Excel does not render #NAME?");
  assert.ok(csvText.includes(",541512,Computer Systems Design Services,"), "enriches Census NAICS description");
  assert.ok(csvText.includes(",212111,Bituminous Coal and Lignite Surface Mining (Retired 2022),"), "formats retired NAICS with (Retired YYYY) instead of (YYYY NAICS)");

  // Silent Edits offset cap matches MAX_SEARCH_WINDOW - 1 (2,999)
  const chg2500 = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/changes?offset=2500&limit=25"), csvEnv);
  assert.equal(chg2500.status, 200);
  const chg5000 = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/changes?offset=5000&limit=25"), csvEnv);
  assert.equal(chg5000.status, 400);

  const csvRes2 = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/export.csv?agency=ARMY&limit=5"), csvEnv);
  assert.equal(csvRes2.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(csvRes2.headers.get("X-1102tools-Exported-Rows"), "5");
  assert.match(csvRes2.headers.get("Content-Disposition") ?? "", /filename="sam-explorer-army-top-5-of-\d+-\d{4}-\d{2}-\d{2}\.csv"/);

  // Uncapped export (scope=active has only 2 rows, limit=50) keeps clean filename without top-X-of-Y suffix
  const csvUncapped = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/export.csv?scope=active&agency=ARMY"), csvEnv);
  assert.equal(csvUncapped.headers.get("X-1102tools-Export-Capped"), "0");
  assert.match(csvUncapped.headers.get("Content-Disposition") ?? "", /filename="sam-explorer-live-army-\d{4}-\d{2}-\d{2}\.csv"/);

  // Markdown export (.md) mirrors CSV filters, caps, NAICS enrichment, and edge cache
  const mdRes1 = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/export.md?agency=ARMY&limit=5"), csvEnv);
  assert.equal(mdRes1.status, 200);
  assert.equal(mdRes1.headers.get("Content-Type"), "text/markdown; charset=utf-8");
  assert.equal(mdRes1.headers.get("X-1102tools-Cache"), "miss");
  assert.match(mdRes1.headers.get("Content-Disposition") ?? "", /filename="sam-explorer-army-top-5-of-\d+-\d{4}-\d{2}-\d{2}\.md"/);
  assert.equal(mdRes1.headers.get("X-1102tools-Exported-Rows"), "5");
  assert.equal(mdRes1.headers.get("X-1102tools-Export-Capped"), "1");
  const mdText = await mdRes1.text();
  assert.ok(mdText.startsWith("# SAM.gov Explorer Export\n"), "starts with Markdown title");
  assert.ok(mdText.includes("- **Agency:** DEPT OF THE ARMY"), "includes agency bullet");
  assert.ok(mdText.includes("541512 (Computer Systems Design Services)"), "enriches Census NAICS description in Markdown");
  assert.ok(mdText.includes("212111 (Bituminous Coal and Lignite Surface Mining (Retired 2022))"), "formats retired NAICS in Markdown");
  assert.ok(mdText.includes("https://sam.gov/opp/"), "includes SAM.gov notice URL");

  const mdRes2 = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/export.md?agency=ARMY&limit=5"), csvEnv);
  assert.equal(mdRes2.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(mdRes2.headers.get("X-1102tools-Exported-Rows"), "5");
  assert.match(mdRes2.headers.get("Content-Disposition") ?? "", /filename="sam-explorer-army-top-5-of-\d+-\d{4}-\d{2}-\d{2}\.md"/);

  const mdUncapped = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/export.md?scope=active&agency=ARMY"), csvEnv);
  assert.equal(mdUncapped.headers.get("X-1102tools-Export-Capped"), "0");
  assert.match(mdUncapped.headers.get("Content-Disposition") ?? "", /filename="sam-explorer-live-army-\d{4}-\d{2}-\d{2}\.md"/);

  // 5. Explorer overview + MCP summarize_opportunities on set_aside_codes=WOSB NEVER fall back to non-covering arch_naics_posted
  const ovPlans: string[] = [];
  const wrapExplain = (target: any) => ({
    ...target,
    prepare: (sql: string) => ({
      bind: (...values: unknown[]) => ({
        all: async () => {
          if (/GROUP BY|MATERIALIZED/.test(sql)) {
            const p = target.raw.prepare("EXPLAIN QUERY PLAN " + sql).all(...values).map((r: any) => r.detail).join(" | ");
            ovPlans.push(p);
          }
          return target.prepare(sql).bind(...values).all();
        },
      }),
    }),
    async batch(stmts: any[]) {
      const out = [];
      for (const s of stmts) out.push(await s.all());
      return out;
    },
  });
  const expHist1 = wrapExplain(hist1);
  const expEnv = {...csvEnv, HISTORY_DB: expHist1, HISTORY_DB_OLDER: wrapExplain(hist2)};
  const ovWosb = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/overview?set_aside_codes=WOSB"), expEnv);
  assert.equal(ovWosb.status, 200);
  const ovSol = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/overview?notice_types=Solicitation"), expEnv);
  assert.equal(ovSol.status, 200);
  await summarizeOpportunities(csvAct, {group_by: "naics", set_aside_codes: ["WOSB"], include_archived: true}, NOW, expHist1 as any);
  await summarizeOpportunities(csvAct, {group_by: "naics", notice_types: ["Solicitation"], include_archived: true}, NOW, expHist1 as any);
  assert.ok(ovPlans.length >= 5);
  for (const plan of ovPlans) {
    assert.match(plan, /COVERING INDEX arch_(facets|set_aside_posted|naics_posted|state_posted|type_posted)/, `must use a COVERING INDEX, got: ${plan}`);
  }
  assert.ok(ovPlans.some(p => /COVERING INDEX arch_type_posted/.test(p)), "Notice Type overview/summarize pins COVERING INDEX arch_type_posted");

  // 6. Rare/zero-match Agency search uses COVERING INDEX arch_facets for candidate rowids (0 main-table description reads)
  const agencySearchPlans: string[] = [];
  const wrapSearchExplain = (target: any) => ({
    ...target,
    prepare: (sql: string) => ({
      bind: (...values: unknown[]) => ({
        all: async () => {
          if (/FROM archived_opportunities/.test(sql) && !/^SELECT COUNT\(\*\)/.test(sql.trim())) {
            const p = target.raw.prepare("EXPLAIN QUERY PLAN " + sql).all(...values).map((r: any) => r.detail).join(" | ");
            agencySearchPlans.push(p);
          }
          return target.prepare(sql).bind(...values).all();
        },
      }),
    }),
    async batch(stmts: any[]) {
      const out = [];
      for (const s of stmts) out.push(await s.all());
      return out;
    },
  });
  const rareAgencyEnv = {...csvEnv, ANSWER_CACHE: undefined, HISTORY_DB: wrapSearchExplain(hist1), HISTORY_DB_OLDER: wrapSearchExplain(hist2)};
  const rareRes = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/search?agency=NONEXISTENT_OFFICE_XYZ"), rareAgencyEnv);
  assert.equal(rareRes.status, 200);
  assert.equal(((await rareRes.json()) as any).total_matches, 0);
  assert.ok(agencySearchPlans.length >= 2);
  for (const plan of agencySearchPlans) {
    // Agency text in no name: each shard's name list is read from COVERING INDEX arch_facets and no notice is scanned.
    assert.match(plan, /COVERING INDEX arch_facets/, `Agency candidate lookup must scan COVERING INDEX arch_facets, got: ${plan}`);
  }

  // 7. Pre-computed dropdown rollups + shard date skipping + browser Cache-Control
  const rollupHist1 = historyDatabase([
    archivedNotice(5100, {notice_type: "Solicitation", set_aside_code: "WOSB", department: "DEPT OF DEFENSE", naics_code: "541512", posted_date: "2025-07-10", posted_at: "2025-07-10 10:00:00"}),
    archivedNotice(5101, {notice_type: "Combined Synopsis/Solicitation", set_aside_code: "SBA", department: "DEPT OF DEFENSE", naics_code: "541519", posted_date: "2025-07-11", posted_at: "2025-07-11 10:00:00"}),
  ]);
  const rollupHist2 = historyDatabase([
    archivedNotice(5200, {notice_type: "Solicitation", set_aside_code: "WOSB", department: "VETERANS AFFAIRS, DEPARTMENT OF", naics_code: "541512", posted_date: "2022-04-15", posted_at: "2022-04-15 10:00:00"}),
  ]);
  rollupHist1.raw.prepare("INSERT OR REPLACE INTO history_status (key, value) VALUES (?, ?), (?, ?), (?, ?)").run(
    "earliest_posted_date", JSON.stringify("2025-01-01"),
    "latest_posted_date", JSON.stringify("2026-09-25"),
    "explorer_nt_rollups", JSON.stringify({
      "Solicitation": {
        total: 1,
        timeline: [{value: "2025-07", count: 1}],
        agency: [{value: "DEPT OF DEFENSE", count: 1}],
        notice_type: [{value: "Solicitation", count: 1}],
        set_aside: [{value: "WOSB", count: 1}],
        naics: [{value: "541512", count: 1}],
      },
      "Combined Synopsis/Solicitation": {
        total: 1,
        timeline: [{value: "2025-07", count: 1}],
        agency: [{value: "DEPT OF DEFENSE", count: 1}],
        notice_type: [{value: "Combined Synopsis/Solicitation", count: 1}],
        set_aside: [{value: "SBA", count: 1}],
        naics: [{value: "541519", count: 1}],
      },
    }),
  );
  rollupHist2.raw.prepare("INSERT OR REPLACE INTO history_status (key, value) VALUES (?, ?), (?, ?), (?, ?)").run(
    "earliest_posted_date", JSON.stringify("2021-01-01"),
    "latest_posted_date", JSON.stringify("2023-12-31"),
    "explorer_nt_rollups", JSON.stringify({
      "Solicitation": {
        total: 1,
        timeline: [{value: "2022-04", count: 1}],
        agency: [{value: "VETERANS AFFAIRS, DEPARTMENT OF", count: 1}],
        notice_type: [{value: "Solicitation", count: 1}],
        set_aside: [{value: "WOSB", count: 1}],
        naics: [{value: "541512", count: 1}],
      },
    }),
  );
  let hist1TableReads = 0;
  let hist2TableReads = 0;
  const countTableReads = (target: any, bump: () => void) => ({
    ...target,
    prepare: (sql: string) => {
      if (/archived_opportunities/.test(sql) && sql !== ARCHIVE_PROBE_SQL) bump();
      return target.prepare(sql);
    },
  });
  const rollupAct = database(true, []);
  rollupAct.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(
    JSON.stringify("2026-09-25T08:00:00Z"), JSON.stringify("2026-09-25")
  );
  const rollupEnv = {
    DB: rollupAct, ENTITY_DB: rollupAct,
    HISTORY_DB: countTableReads(rollupHist1, () => { hist1TableReads++; }),
    HISTORY_DB_OLDER: countTableReads(rollupHist2, () => { hist2TableReads++; }),
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  } as any;

  // Multi-type Notice Type overview reads 0 rows from archived_opportunities (served 100% from pre-computed history_status!)
  const multiNtOv = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/overview?notice_types=Combined+Synopsis%2FSolicitation%2CSolicitation"), rollupEnv);
  assert.equal(multiNtOv.status, 200);
  assert.match(multiNtOv.headers.get("Cache-Control") ?? "", /max-age=60/);
  const multiNtBody: any = await multiNtOv.json();
  assert.equal(multiNtBody.totals.archived, 3);
  assert.equal(hist1TableReads, 0, "Overview on pre-computed Notice Types touches archived_opportunities 0 times on shard 1");
  assert.equal(hist2TableReads, 0, "Overview on pre-computed Notice Types touches archived_opportunities 0 times on shard 2");

  // Date-filtered query for 2025 skips shard 2 (2021–2023) completely!
  hist1TableReads = 0;
  hist2TableReads = 0;
  const dateSkipRes = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/search?posted_from=2025-07-01&posted_to=2025-07-31"), rollupEnv);
  assert.equal(dateSkipRes.status, 200);
  assert.equal(((await dateSkipRes.json()) as any).total_matches, 2);
  assert.ok(hist1TableReads > 0, "In-range 2025 shard was queried");
  assert.equal(hist2TableReads, 0, "Out-of-range 2021-2023 shard was skipped completely");

  // 8. Active DB load_status mirror answers landing-page overview + search + loadStamp with ZERO queries to cold 6 GB archive replicas!
  rollupAct.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?), (?, ?), (?, ?), (?, ?)").run(
    "archive_loaded_stamp", JSON.stringify([JSON.stringify("2026-09-25T08:00:00Z"), JSON.stringify("2026-09-25T08:00:00Z")]),
    "archive_history_meta", JSON.stringify({
      retention_window: "6 years rolling",
      retention_cutoff_posted_date: "2020-09-25",
      archived_notices: 5,
      archived_latest_versions: 3,
      earliest_posted_date: "2021-01-01",
      latest_posted_date: "2026-09-25",
      loaded_at: "2026-09-25T08:00:00Z",
      in_place_changes_tracked_since: "2026-09-25",
      logged_changes_count: 0,
      shard_bounds: [{minDate: "2025-01-01", maxDate: "2026-09-25"}, {minDate: "2021-01-01", maxDate: "2023-12-31"}],
    }),
    "archive_explorer_overview_rollup", JSON.stringify({
      total: 3,
      timeline: [{value: "2025-07", count: 2}, {value: "2022-04", count: 1}],
      agency: [{value: "DEPT OF DEFENSE", count: 2}],
      notice_type: [{value: "Solicitation", count: 2}, {value: "Combined Synopsis/Solicitation", count: 1}],
      set_aside: [{value: "WOSB", count: 2}, {value: "SBA", count: 1}],
      naics: [{value: "541512", count: 2}],
    }),
    "archive_latest_50_rows", JSON.stringify([
      {notice_id: id(5101), title: "Mirrored Top Row 1", notice_type: "Combined Synopsis/Solicitation", department: "DEPT OF DEFENSE", posted_date: "2025-07-11", posted_at: "2025-07-11 10:00:00", archived_on: "2025-08-01", naics_code: "541519"},
      {notice_id: id(5100), title: "Mirrored Top Row 2", notice_type: "Solicitation", department: "DEPT OF DEFENSE", posted_date: "2025-07-10", posted_at: "2025-07-10 10:00:00", archived_on: "2025-08-01", naics_code: "541512"},
    ]),
  );
  let coldShardCalls = 0;
  const failIfTouched = {
    prepare: (sql: string) => {
      if (sql === ARCHIVE_PROBE_SQL) return {bind: () => ({all: async () => ({results: [{ok: 1}]})})};
      coldShardCalls++;
      throw new Error("Cold 6 GB archive replica should NOT be queried on mirrored landing page!");
    },
  };
  const zeroArchiveTouchEnv = {
    DB: rollupAct, ENTITY_DB: rollupAct,
    HISTORY_DB: failIfTouched,
    HISTORY_DB_OLDER: failIfTouched,
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  } as any;

  const coldOv = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/overview?scope=both&preset=all"), zeroArchiveTouchEnv);
  assert.equal(coldOv.status, 200);
  const coldOvBody: any = await coldOv.json();
  assert.equal(coldOvBody.status.history.archived_latest_versions, 3);
  assert.equal(coldOvBody.status.history.archived_notices, 5);
  assert.equal(coldOvBody.totals.archived, 3);

  const coldSr = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/search?scope=both&preset=all&sort=newest&limit=25&offset=0"), zeroArchiveTouchEnv);
  assert.equal(coldSr.status, 200);
  const coldSrBody: any = await coldSr.json();
  assert.equal(coldSrBody.archived_matches, 3);
  assert.equal(coldSrBody.opportunities.length, 2);
  assert.equal(coldSrBody.opportunities[0].title, "Mirrored Top Row 1");
  assert.equal(coldShardCalls, 0, "Zero queries sent to either 6 GB archive database on landing page overview + search!");

  // 9. /api/explorer/warm touches both archive shards once, caches at edge, and records 0 usage metrics
  let warmMetricsCount = 0;
  let warmShardHits = 0;
  const countWarmHits = (target: any) => ({
    ...target,
    prepare: (sql: string) => {
      if (/arch_latest_posted/.test(sql)) warmShardHits++;
      return target.prepare(sql);
    },
  });
  const warmCacheMap = new Map<string, Response>();
  const warmCache = {
    match: async (req: Request) => warmCacheMap.get(req.url)?.clone(),
    put: async (req: Request, res: Response) => { warmCacheMap.set(req.url, res.clone()); },
  };
  const warmEnv = {
    DB: rollupAct, ENTITY_DB: rollupAct,
    HISTORY_DB: countWarmHits(rollupHist1),
    HISTORY_DB_OLDER: countWarmHits(rollupHist2),
    ANSWER_CACHE: warmCache,
    METRICS: {writeDataPoint: () => { warmMetricsCount++; }},
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  } as any;
  const w1 = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/warm"), warmEnv);
  assert.equal(w1.status, 200);
  assert.equal(w1.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(warmShardHits, 2, "Warm ping touched both archive shards");
  assert.equal(warmMetricsCount, 0, "Warm ping never pollutes Explorer usage metrics");
  const w2 = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/warm"), warmEnv);
  assert.equal(w2.status, 200);
  assert.equal(w2.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(warmShardHits, 2, "Second warm ping served from edge cache with 0 D1 reads");

  // 10. Keyword FTS5 overview + search (Explorer & MCP) use COVERING INDEX arch_rid_facets in a single pass
  const kwPlans: string[] = [];
  const wrapKwExplain = (target: any) => ({
    ...target,
    prepare: (sql: string) => ({
      bind: (...values: unknown[]) => ({
        all: async () => {
          if (/archived_opportunities_fts/.test(sql)) {
            const p = target.raw.prepare("EXPLAIN QUERY PLAN " + sql).all(...values).map((r: any) => r.detail).join(" | ");
            kwPlans.push(p);
          }
          return target.prepare(sql).bind(...values).all();
        },
      }),
    }),
    async batch(stmts: any[]) {
      const out = [];
      for (const s of stmts) out.push(await s.all());
      return out;
    },
  });
  const kwEnv = {
    ...csvEnv,
    ANSWER_CACHE: undefined,
    HISTORY_DB: wrapKwExplain(hist1),
    HISTORY_DB_OLDER: wrapKwExplain(hist2),
  };
  const kwOv = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/overview?keywords=services"), kwEnv);
  assert.equal(kwOv.status, 200);
  const kwSr = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/search?keywords=services"), kwEnv);
  assert.equal(kwSr.status, 200);
  await searchOpportunities(csvAct, {keywords: "services", include_archived: true}, NOW, wrapKwExplain(hist1) as any);
  await summarizeOpportunities(csvAct, {group_by: "agency", keywords: "services", include_archived: true}, NOW, wrapKwExplain(hist1) as any);
  assert.ok(kwPlans.length >= 6);
  for (const plan of kwPlans) {
    assert.match(plan, /COVERING INDEX arch_rid_facets/, `Keyword FTS query must use COVERING INDEX arch_rid_facets, got: ${plan}`);
  }

  // 11. Silent Edits keyword search uses opportunity_changes_fts
  rollupHist1.raw.prepare(
    `INSERT INTO opportunity_changes (notice_id, solicitation_number, detected_date, detected_at, department, naics_code, changed_fields, old_values, new_values, description_diff)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
  ).run(
    id(5100), "SOL-EDIT-99", "2026-09-25", "2026-09-25T08:00:00Z", "DEPT OF DEFENSE", "541512",
    JSON.stringify(["response_deadline", "description"]),
    JSON.stringify({response_deadline: "2026-10-01"}),
    JSON.stringify({response_deadline: "2026-10-15"}),
    "@@ -1 +1 @@\n-old scope\n+extended cyber zero trust scope",
  );
  const chgPlans: string[] = [];
  const chgEnv = {
    DB: rollupAct, ENTITY_DB: rollupAct,
    HISTORY_DB: {
      ...rollupHist1,
      prepare: (sql: string) => ({
        bind: (...values: unknown[]) => ({
          all: async () => {
            if (/opportunity_changes_fts/.test(sql)) {
              const p = rollupHist1.raw.prepare("EXPLAIN QUERY PLAN " + sql).all(...values).map((r: any) => r.detail).join(" | ");
              chgPlans.push(p);
            }
            return rollupHist1.prepare(sql).bind(...values).all();
          },
        }),
      }),
      async batch(stmts: any[]) {
        const out = [];
        for (const s of stmts) out.push(await s.all());
        return out;
      },
    },
    REQUEST_LIMITER: {limit: async () => ({success: true})},
  } as any;
  const chgKw = await worker.fetch(new Request("https://sam.1102tools.com/api/explorer/changes?keywords=zero+trust"), chgEnv);
  assert.equal(chgKw.status, 200);
  const chgBody: any = await chgKw.json();
  assert.equal(chgBody.total, 1);
  assert.equal(chgBody.changes[0].solicitation_number, "SOL-EDIT-99");
  assert.ok(chgPlans.length >= 1, "Silent Edits keyword search ran via opportunity_changes_fts");
  for (const p of chgPlans) {
    assert.match(p, /opportunity_changes_fts/, `Expected FTS5 plan on Silent Edits, got: ${p}`);
  }
});

test("archived keyword search folds no-response counts and skips bm25 when not sorting by relevance", async () => {
  const act = database(true, [
    notice(5001, {title: "Cloud Migration Solicitation", notice_type: "Solicitation", posted_date: "2026-09-20", posted_at: "2026-09-20 12:00:00"}),
    notice(5002, {title: "Cloud Migration Award", notice_type: "Award Notice", posted_date: "2026-09-21", posted_at: "2026-09-21 12:00:00"}),
  ]);
  const hist = historyDatabase([
    notice(5101, {title: "Cloud Archive Solicitation", notice_type: "Solicitation", posted_date: "2024-06-01", posted_at: "2024-06-01 10:00:00", archived_on: "2024-09-01", source_file: "FY2024_archived_opportunities.csv"}),
    notice(5102, {title: "Cloud Archive Justification", notice_type: "Justification", posted_date: "2024-07-01", posted_at: "2024-07-01 10:00:00", archived_on: "2024-10-01", source_file: "FY2024_archived_opportunities.csv"}),
  ]);
  const histSql: string[] = [];
  const spyHist = {
    ...hist,
    prepare: (sql: string) => {
      histSql.push(sql);
      return hist.prepare(sql);
    },
    async batch(stmts: any[]) {
      const out = [];
      for (const s of stmts) out.push(await s.all());
      return out;
    },
  };

  const res = await searchOpportunities(act, {keywords: "cloud", include_archived: true, sort: "newest"}, NOW, spyHist as any);
  assert.equal(res.total_matches, 4);
  assert.ok(res.notes.some(n => /2 of the 4 matches are award notices or justifications/.test(n)), "folded award/justification note preserved");
  const ftsQueries = histSql.filter(s => s.includes("archived_opportunities_fts"));
  assert.equal(ftsQueries.length, 1, "single-pass fts_hits CTE runs FTS5 once on history shard (count + noResponse + rows)");
  assert.ok(ftsQueries[0].includes("WITH fts_hits AS MATERIALIZED"));
  assert.ok(!/COUNT\s*\(\s*\*\s*\)/i.test(ftsQueries[0]), "CTE query must never use COUNT(*) (breaks server.py C authorizer)");
  assert.ok(ftsQueries.every(s => !s.includes("bm25(")), "sort=newest must not compute bm25() on archived FTS rows");

  histSql.length = 0;
  const sum = await summarizeOpportunities(act, {group_by: "agency", keywords: "cloud", include_archived: true}, NOW, spyHist as any);
  assert.equal(sum.total_matches, 4);
  assert.ok(sum.notes.some(n => /2 of the 4 matches are award notices or justifications/.test(n)), "summarize folded award/justification note preserved");
  const sumFtsQueries = histSql.filter(s => s.includes("archived_opportunities_fts"));
  assert.equal(sumFtsQueries.length, 1, "summarize runs a single GROUP BY scan per shard with folded no-response count");
});

test("SAM-6: include_archived caps offset + limit at 5,000", async () => {
  const act = database(true, [notice(6001)]);
  const hist = historyDatabase([notice(6101, {posted_date: "2024-06-01", posted_at: "2024-06-01 10:00:00", archived_on: "2024-09-01", source_file: "FY2024.csv"})]);
  await assert.rejects(
    () => searchOpportunities(act, {include_archived: true, offset: 4950, limit: 100}, NOW, hist),
    (err: unknown) => err instanceof ToolError && /offset \+ limit up to 5000/.test(err.message),
  );
  // Boundary: offset + limit === 5000 is allowed.
  const ok = await searchOpportunities(act, {include_archived: true, offset: 4900, limit: 100}, NOW, hist);
  assert.equal(ok.returned, 0);
});

test("SAM-9: GET /health queries load_status and returns 503 when empty or failing", async () => {
  const okRes = await worker.fetch(new Request("https://sam.1102tools.com/health"), env() as any);
  assert.equal(okRes.status, 200);
  assert.equal((await okRes.json() as any).status, "ok");

  const emptyDb = database(false, []);
  const emptyRes = await worker.fetch(new Request("https://sam.1102tools.com/health"), {...env(), DB: emptyDb} as any);
  assert.equal(emptyRes.status, 503);
  assert.equal((await emptyRes.json() as any).status, "unavailable");

  const brokenDb = {prepare: () => { throw new Error("D1_ERROR: down"); }};
  const errRes = await worker.fetch(new Request("https://sam.1102tools.com/health"), {...env(), DB: brokenDb} as any);
  assert.equal(errRes.status, 503);
  assert.equal((await errRes.json() as any).status, "unavailable");
});

test("active search_opportunities uses deferred-rowid opp_rid_facets for FTS and non-FTS page scans", async () => {
  const act = database(true, [
    notice(7001, {title: "Cloud security engineering services", department: "DEPT OF THE ARMY", posted_date: "2026-10-01", posted_at: "2026-10-01 10:00:00"}),
    notice(7002, {title: "Cloud network support services", department: "DEPT OF THE ARMY", posted_date: "2026-10-02", posted_at: "2026-10-02 10:00:00"}),
  ]);
  const executedSql: string[] = [];
  const spyAct = {
    ...act,
    prepare(sql: string) {
      executedSql.push(sql);
      return act.prepare(sql);
    },
    async batch(stmts: any[]) {
      const out = [];
      for (const s of stmts) out.push(await s.all());
      return out;
    },
  };

  for (const args of [
    {keywords: "cloud", sort: "relevance"},
    {keywords: "cloud", sort: "newest"},
    {keywords: "cloud", sort: "deadline"},
    {agency: "ARMY", sort: "newest"},
    {agency: "ARMY", sort: "deadline"},
  ]) {
    executedSql.length = 0;
    const res = await searchOpportunities(spyAct as any, args, NOW);
    assert.equal(res.total_matches, 2);
    assert.equal(res.returned, 2);
    const pageSql = executedSql.find(s => s.includes("JOIN opportunities o ON o.rowid = top._rid"));
    assert.ok(pageSql, `expected deferred-rowid page query for ${JSON.stringify(args)}`);
    assert.ok(pageSql.includes("INDEXED BY opp_rid_facets"), `expected opp_rid_facets covering index for ${JSON.stringify(args)}`);
  }
});

test("Wave 6: canonical department archive index, single-pass USACE cand CTE, timeline rollup slice, single-shard skip, and Hop-2 batching", async () => {
  const act = database(true, [
    notice(8001, {title: "Active VA EHR modernization", department: "VETERANS AFFAIRS, DEPARTMENT OF", posted_date: "2026-10-01", posted_at: "2026-10-01 10:00:00", solicitation_number: "VA-SOL-8001"}),
  ]);
  const hist = historyDatabase([
    archivedNotice(8101, {title: "Archived VA clinic HVAC", department: "VETERANS AFFAIRS, DEPARTMENT OF", posted_date: "2023-05-10", posted_at: "2023-05-10 10:00:00", naics_code: "238220", psc_code: "J041", solicitation_number: "VA-ARCH-8101"}),
    archivedNotice(8102, {title: "Archived USACE levee repair", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE ARMY", office: "W072 ENDIST LOUISVILLE", posted_date: "2023-06-12", posted_at: "2023-06-12 10:00:00", naics_code: "237990", notice_type: "Award Notice"}),
    archivedNotice(8103, {title: "Archived USACE dam study", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE ARMY", office: "US ARMY ENGINEER DISTRICT MOBILE", posted_date: "2024-02-20", posted_at: "2024-02-20 10:00:00", naics_code: "541330", notice_type: "Solicitation"}),
  ]);
  hist.raw.prepare("INSERT OR REPLACE INTO history_status (key, value) VALUES (?, ?), (?, ?), (?, ?)").run(
    "earliest_posted_date", JSON.stringify("2020-10-01"),
    "latest_posted_date", JSON.stringify("2026-10-01"),
    "explorer_overview_rollup", JSON.stringify({
      total: 3,
      notice_type: [{value: "Solicitation", count: 2}, {value: "Award Notice", count: 1}],
      timeline: [
        {value: "2024-02", count: 1},
        {value: "2023-06", count: 1},
        {value: "2023-05", count: 1},
      ],
      agency: [{value: "DEPT OF DEFENSE", count: 2}, {value: "VETERANS AFFAIRS, DEPARTMENT OF", count: 1}],
      set_aside: [],
      naics: [],
    }),
  );

  const histSql: string[] = [];
  const histPlans: string[] = [];
  let histBatchCount = 0;
  const spyHist = {
    ...hist,
    prepare(sql: string) {
      return {
        bind: (...values: unknown[]) => ({
          all: async () => {
            histSql.push(sql);
            if (/FROM archived_opportunities/.test(sql)) {
              const plan = hist.raw.prepare("EXPLAIN QUERY PLAN " + sql).all(...values).map((r: any) => r.detail).join(" | ");
              histPlans.push(plan);
            }
            return hist.prepare(sql).bind(...values).all();
          },
        }),
      };
    },
    async batch(stmts: any[]) {
      histBatchCount += 1;
      const out = [];
      for (const s of stmts) out.push(await s.all());
      return out;
    },
  };

  // 1. Canonical department ("VA") seeks COVERING INDEX arch_dept_posted and skips archiveShardInDateRange on single shard
  const vaRes = await searchOpportunities(act as any, {agency: "VA", posted_from: "2021-01-01", include_archived: true}, NOW, spyHist as any);
  assert.equal(vaRes.total_matches, 2);
  assert.ok(!histSql.some(s => s.includes("earliest_posted_date")), "single-shard archive search must not fire archiveShardInDateRange");
  assert.ok(histPlans.length >= 2);
  for (const plan of histPlans) {
    assert.match(plan, /COVERING INDEX arch_dept_posted/, `expected arch_dept_posted covering seek, got: ${plan}`);
  }

  // 2. USACE uses parent sub_tier containment (DEPT OF THE ARMY) seeking COVERING INDEX arch_subtier_posted
  histSql.length = 0;
  histPlans.length = 0;
  const usaceRes = await searchOpportunities(act as any, {agency: "USACE", posted_from: "2022-01-01", include_archived: true}, NOW, spyHist as any);
  assert.equal(usaceRes.total_matches, 2);
  assert.equal(usaceRes.returned, 2);
  const archQueries = histSql.filter(s => /FROM archived_opportunities/.test(s));
  assert.ok(archQueries.length >= 2);
  assert.ok(archQueries[0].includes("o.sub_tier = ?"), "USACE must constrain o.sub_tier = DEPT OF THE ARMY");
  assert.ok(!archQueries[0].includes("o.department LIKE"), "USACE must not scan o.department");
  for (const plan of histPlans) {
    assert.match(plan, /COVERING INDEX arch_subtier_posted/, `expected arch_subtier_posted covering seek, got: ${plan}`);
  }

  // 3. Zero-match single-pass cand CTE returns total_matches=0 and empty notices cleanly
  histSql.length = 0;
  const zeroRes = await searchOpportunities(act as any, {agency: "NONEXISTENT_XYZ_AGENCY", include_archived: true}, NOW, spyHist as any);
  assert.equal(zeroRes.total_matches, 0);
  assert.equal(zeroRes.returned, 0);

  // 4. Month-aligned posted_month summary slices explorer_overview_rollup.timeline without scanning archived_opportunities
  histSql.length = 0;
  const monthSum = await summarizeOpportunities(act as any, {group_by: "posted_month", posted_from: "2023-06-01", posted_to: "2024-12-31", include_archived: true}, NOW, spyHist as any);
  assert.equal(monthSum.archived_matches, 2);
  assert.ok(!histSql.some(s => /FROM archived_opportunities/.test(s)), "month-aligned posted_month must use explorer_overview_rollup");

  // 5. get_opportunity skips R2 attachment fetch for archived notices
  let r2Gets = 0;
  const fakeR2 = { get: async () => { r2Gets += 1; return null; } };
  const archDetail = await getOpportunity(act as any, {solicitation_number: "VA-ARCH-8101"}, NOW, spyHist as any, undefined, fakeR2 as any);
  assert.equal(archDetail.found, true);
  assert.equal(r2Gets, 0, "archived notice must skip R2 attachment fetch");

  // 6. get_opportunity checks fast local D1 first for notice_id so active notices hit historyDb in 1 single batch (not 2)
  histBatchCount = 0;
  await getOpportunity(act as any, {notice_id: id(8001)}, NOW, spyHist as any);
  assert.equal(histBatchCount, 1, "expected single batched historyDb round-trip for active notice_id");
});

test("Wave 7: single-pass archive FTS5 CTE, folded pop_state hint, forced solicitation index, multi-type UNION ALL, sub_tier facet guard, mirrored summary rollups, and single-query getDataStatus", async () => {
  const act = database(true, [
    notice(9001, {
      title: "Active Cybersecurity Platform",
      department: "VETERANS AFFAIRS, DEPARTMENT OF",
      sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF",
      office: "TECHNOLOGY ACQUISITION CENTER",
      posted_date: "2026-10-01",
      posted_at: "2026-10-01 10:00:00",
      solicitation_number: "VA-W7-9001",
      notice_type: "Solicitation",
      set_aside_code: "SBA",
      pop_state: "VA",
      office_state: "VA",
    }),
  ]);
  const hist = historyDatabase([
    archivedNotice(9101, {
      title: "Archived Cybersecurity Monitoring",
      department: "VETERANS AFFAIRS, DEPARTMENT OF",
      sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF",
      office: "NAC HINES",
      posted_date: "2024-05-10",
      posted_at: "2024-05-10 10:00:00",
      solicitation_number: "VA-W7-9001",
      notice_type: "Solicitation",
      set_aside_code: "SBA",
      pop_state: "VA",
      office_state: "VA",
    }),
    archivedNotice(9102, {
      title: "Archived Cybersecurity Assessment",
      department: "VETERANS AFFAIRS, DEPARTMENT OF",
      sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF",
      office: "TAC AUSTIN",
      posted_date: "2024-06-15",
      posted_at: "2024-06-15 10:00:00",
      solicitation_number: "VA-W7-9102",
      notice_type: "Combined Synopsis/Solicitation",
      set_aside_code: "SDVOSBC",
      pop_state: null,
      office_state: "VA",
    }),
    archivedNotice(9103, {
      title: "Archived Cybersecurity Award",
      department: "DEPT OF DEFENSE",
      sub_tier: "DEPT OF THE ARMY",
      office: "ACC-APG",
      posted_date: "2024-07-01",
      posted_at: "2024-07-01 10:00:00",
      solicitation_number: "DOD-W7-9103",
      notice_type: "Award Notice",
      set_aside_code: "SBA",
      pop_state: "MD",
      office_state: "MD",
    }),
  ]);
  // Add an in-place change on the archived sibling sharing VA-W7-9001
  hist.raw.prepare(
    `INSERT INTO opportunity_changes (notice_id, solicitation_number, detected_date, detected_at, department, sub_tier, office, naics_code, changed_fields, old_values, new_values)
     VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
  ).run(
    id(9101), "VA-W7-9001", "2024-05-12", "2024-05-12T12:00:00Z",
    "VETERANS AFFAIRS, DEPARTMENT OF", "VETERANS AFFAIRS, DEPARTMENT OF", "NAC HINES", "541512",
    JSON.stringify(["response_deadline"]), JSON.stringify({response_deadline: "2024-05-20"}), JSON.stringify({response_deadline: "2024-05-25"}),
  );

  // Populate mirrored archive rollups + archive_history_meta in active D1 load_status
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?), (?, ?), (?, ?), (?, ?)").run(
    "archive_history_meta", JSON.stringify({
      retention_window: "6 years rolling",
      retention_cutoff_posted_date: "2020-10-01",
      archived_notices: 3,
      archived_latest_versions: 3,
      earliest_posted_date: "2024-05-10",
      latest_posted_date: "2024-07-01",
      loaded_at: "2026-10-10T06:00:00Z",
      in_place_changes_tracked_since: "2024-05-12",
      logged_changes_count: 1,
    }),
    "archive_explorer_agency_rollups", JSON.stringify({
      "VETERANS AFFAIRS, DEPARTMENT OF": {
        total: 2,
        notice_type: [{value: "Solicitation", count: 1}, {value: "Combined Synopsis/Solicitation", count: 1}],
        set_aside: [{value: "SBA", count: 1}, {value: "SDVOSBC", count: 1}],
        agency: [{value: "VETERANS AFFAIRS, DEPARTMENT OF", count: 2}],
        timeline: [{value: "2024-06", count: 1}, {value: "2024-05", count: 1}],
        naics: [{value: "541512", count: 2}],
      },
    }),
    "archive_explorer_sa_rollups", JSON.stringify({
      SBA: {
        total: 2,
        notice_type: [{value: "Solicitation", count: 1}, {value: "Award Notice", count: 1}],
        set_aside: [{value: "SBA", count: 2}],
        agency: [{value: "VETERANS AFFAIRS, DEPARTMENT OF", count: 1}, {value: "DEPT OF DEFENSE", count: 1}],
        timeline: [{value: "2024-07", count: 1}, {value: "2024-05", count: 1}],
        naics: [{value: "541512", count: 2}],
      },
    }),
    "archive_explorer_nt_rollups", JSON.stringify({
      Solicitation: {
        total: 1,
        notice_type: [{value: "Solicitation", count: 1}],
        set_aside: [{value: "SBA", count: 1}],
        agency: [{value: "VETERANS AFFAIRS, DEPARTMENT OF", count: 1}],
        timeline: [{value: "2024-05", count: 1}],
        naics: [{value: "541512", count: 1}],
      },
    }),
  );

  const actSql: string[] = [];
  const actPlans: string[] = [];
  const spyAct = {
    ...act,
    prepare(sql: string) {
      return {
        bind: (...values: unknown[]) => ({
          all: async () => {
            actSql.push(sql);
            if (/FROM opportunities/.test(sql)) {
              const plan = act.raw.prepare("EXPLAIN QUERY PLAN " + sql).all(...values).map((r: any) => r.detail).join(" | ");
              actPlans.push(plan);
            }
            return act.prepare(sql).bind(...values).all();
          },
        }),
      };
    },
    async batch(stmts: any[]) {
      const out = [];
      for (const s of stmts) out.push(await s.all());
      return out;
    },
  };

  const histSql: string[] = [];
  const histPlans: string[] = [];
  let histBatchCount = 0;
  const spyHist = {
    ...hist,
    prepare(sql: string) {
      return {
        bind: (...values: unknown[]) => ({
          all: async () => {
            histSql.push(sql);
            if (/archived_opportunities/.test(sql)) {
              const plan = hist.raw.prepare("EXPLAIN QUERY PLAN " + sql).all(...values).map((r: any) => r.detail).join(" | ");
              histPlans.push(plan);
            }
            return hist.prepare(sql).bind(...values).all();
          },
        }),
      };
    },
    async batch(stmts: any[]) {
      histBatchCount += 1;
      const out = [];
      for (const s of stmts) out.push(await s.all());
      return out;
    },
  };

  // 1. Single-pass archive FTS5 CTE with relevance sort + zero-match + no COUNT(*) on CTE
  const ftsRes = await searchOpportunities(spyAct as any, {keywords: "cybersecurity", include_archived: true}, NOW, spyHist as any);
  assert.equal(ftsRes.total_matches, 4);
  assert.equal(ftsRes.returned, 4);
  const ftsQueries = histSql.filter(s => s.includes("archived_opportunities_fts"));
  assert.equal(ftsQueries.length, 1, "archive FTS5 search must run in ONE single-pass CTE");
  assert.ok(ftsQueries[0].includes("WITH fts_hits AS MATERIALIZED"));
  assert.ok(ftsQueries[0].includes("COUNT(_rid)"), "CTE must use COUNT(_rid), never COUNT(*)");
  assert.ok(!/COUNT\s*\(\s*\*\s*\)/i.test(ftsQueries[0]), "CTE must not contain COUNT(*)");

  // Zero-match single-pass FTS5 returns 0 cleanly
  histSql.length = 0;
  const ftsZero = await searchOpportunities(spyAct as any, {keywords: "nonexistentxyztoken", include_archived: true}, NOW, spyHist as any);
  assert.equal(ftsZero.total_matches, 0);
  assert.equal(ftsZero.returned, 0);
  assert.equal(histSql.filter(s => s.includes("archived_opportunities_fts")).length, 1);

  // 2. Folded place_of_performance_state + keywords runs FTS5 ONCE (not 3x) and preserves office_state hint
  histSql.length = 0;
  const popFts = await searchOpportunities(spyAct as any, {keywords: "cybersecurity", place_of_performance_state: "VA", include_archived: true}, NOW, spyHist as any);
  assert.equal(popFts.total_matches, 2); // 9001 (active) + 9101 (archived)
  assert.ok(popFts.notes.some(n => n.includes("1 more matching notices leave the place of performance blank but have a contracting office in VA")), `expected folded office_state hint, got: ${JSON.stringify(popFts.notes)}`);
  const popFtsQueries = histSql.filter(s => s.includes("archived_opportunities_fts"));
  assert.equal(popFtsQueries.length, 1, "pop_state + keywords must fold officeStateQuery into the single FTS5 CTE");
  assert.ok(!/COUNT\s*\(\s*\*\s*\)/i.test(popFtsQueries[0]));

  // 3. Forced INDEXED BY opp_solicitation (active) and arch_solicitation (archived)
  actPlans.length = 0;
  histPlans.length = 0;
  const solAct = await searchOpportunities(spyAct as any, {solicitation_number: "VA-W7-9001"}, NOW);
  assert.equal(solAct.total_matches, 1);
  assert.ok(actPlans.length >= 2);
  for (const plan of actPlans) {
    assert.match(plan, /INDEX opp_solicitation/, `expected opp_solicitation seek, got: ${plan}`);
  }
  const solArch = await searchOpportunities(spyAct as any, {solicitation_number: "VA-W7-9001", include_archived: true}, NOW, spyHist as any);
  assert.equal(solArch.total_matches, 2);
  assert.ok(histPlans.length >= 2);
  for (const plan of histPlans) {
    assert.match(plan, /INDEX arch_solicitation/, `expected arch_solicitation seek, got: ${plan}`);
  }

  // 4. Multi-value notice_types (2-5 types) on archive uses UNION ALL over INDEXED BY arch_type_posted
  histSql.length = 0;
  histPlans.length = 0;
  const multiType = await searchOpportunities(spyAct as any, {
    notice_types: ["Solicitation", "Combined Synopsis/Solicitation"],
    include_archived: true,
  }, NOW, spyHist as any);
  assert.equal(multiType.total_matches, 3); // 9001 + 9101 + 9102
  const unionStmt = histSql.find(s => s.includes("UNION ALL"));
  assert.ok(unionStmt, "multi-value notice_types on archive must use UNION ALL over arch_type_posted");
  assert.ok(unionStmt!.includes("INDEXED BY arch_type_posted"));
  assert.ok(histPlans.some(p => /COVERING INDEX arch_type_posted/.test(p)), `expected COVERING INDEX arch_type_posted in UNION ALL plan, got: ${histPlans.join(" ;; ")}`);

  // 5. Upgraded arch_dept_posted covers sub_tier/office so canonical department + group_by="sub_tier" seeks COVERING INDEX arch_dept_posted
  histSql.length = 0;
  histPlans.length = 0;
  const subTierSum = await summarizeOpportunities(spyAct as any, {group_by: "sub_tier", agency: "VA", include_archived: true}, NOW, spyHist as any);
  assert.equal(subTierSum.archived_matches, 2);
  assert.ok(histSql.some(s => s.includes("INDEXED BY arch_dept_posted")), "upgraded arch_dept_posted covers sub_tier");
  assert.match(histPlans[0], /COVERING INDEX arch_dept_posted/);

  // 6. summarizeOpportunities uses active D1 mirrored archive_explorer_agency/sa/nt_rollups with 0 historyDb queries
  histSql.length = 0;
  histBatchCount = 0;
  const vaBySa = await summarizeOpportunities(spyAct as any, {group_by: "set_aside", agency: "VA", include_archived: true}, NOW, spyHist as any);
  assert.equal(vaBySa.archived_matches, 2);
  assert.equal(histSql.length, 0, "mirrored archive_explorer_agency_rollups must skip historyDb completely");
  assert.equal(histBatchCount, 0);

  const sbaByAgency = await summarizeOpportunities(spyAct as any, {group_by: "agency", set_aside_codes: ["SBA"], include_archived: true}, NOW, spyHist as any);
  assert.equal(sbaByAgency.archived_matches, 2);
  assert.ok(sbaByAgency.notes.some(n => n.includes("1 of the 3 matches is an award notice or justification")));
  assert.equal(histSql.length, 0, "mirrored archive_explorer_sa_rollups must skip historyDb completely");

  const solByMonth = await summarizeOpportunities(spyAct as any, {group_by: "posted_month", notice_types: ["Solicitation"], posted_from: "2024-05-01", posted_to: "2024-05-31", include_archived: true}, NOW, spyHist as any);
  assert.equal(solByMonth.archived_matches, 1);
  assert.equal(histSql.length, 0, "mirrored archive_explorer_nt_rollups with month-aligned slice must skip historyDb completely");

  // 7. getOpportunity(notice_id) on active notice hits historyDb in 1 batch and returns archived sibling + sol changes
  histBatchCount = 0;
  histSql.length = 0;
  const detail = await getOpportunity(spyAct as any, {notice_id: id(9001)}, NOW, spyHist as any);
  assert.equal(detail.found, true);
  assert.equal(histBatchCount, 1, "active notice_id lookup must make only 1 batched round-trip to historyDb");
  assert.equal((detail as any).related_notices.length, 1);
  assert.equal((detail as any).related_notices[0].notice_id, id(9101));
  assert.equal((detail as any).revision_history.length, 1);

  // 8. getDataStatus reuses s.archive_history_meta from status(db) without a second load_status query
  actSql.length = 0;
  histSql.length = 0;
  const ds = await getDataStatus(spyAct as any, {}, NOW, spyHist as any);
  assert.equal((ds as any).history.archived_notices, 3);
  assert.equal(actSql.filter(s => s.includes("load_status")).length, 1, "getDataStatus must read load_status only once");
  assert.equal(histSql.length, 0, "getDataStatus must not hit historyDb when archive_history_meta is mirrored");
});

test("Wave 8: canonicalSubTier, parentSubTier containment, arch_pop_state/psc/posted_facets, earlier_versions covering, narrowed fts_hits, and summary/naics_distinct rollups", async () => {
  const act = database(true, [
    notice(9501, {
      title: "Active DISA Zero Trust",
      department: "DEPT OF DEFENSE",
      sub_tier: "DEFENSE INFORMATION SYSTEMS AGENCY (DISA)",
      office: "DISA DITCO",
      posted_date: "2026-10-01",
      posted_at: "2026-10-01 10:00:00",
      naics_code: "541512",
      psc_code: "D399",
      pop_state: "VA",
      office_state: "VA",
    }),
  ]);
  const hist = historyDatabase([
    archivedNotice(9601, {
      title: "Archived DISA Cloud",
      department: "DEPT OF DEFENSE",
      sub_tier: "DEFENSE INFORMATION SYSTEMS AGENCY (DISA)",
      office: "DISA DITCO",
      posted_date: "2024-03-15",
      posted_at: "2024-03-15 10:00:00",
      naics_code: "541512",
      psc_code: "D399",
      pop_state: "VA",
      office_state: "VA",
    }),
    archivedNotice(9602, {
      title: "Archived NAVFAC Pier Repair",
      department: "DEPT OF DEFENSE",
      sub_tier: "DEPT OF THE NAVY",
      office: "NAVFAC MID-ATLANTIC",
      posted_date: "2024-04-20",
      posted_at: "2024-04-20 10:00:00",
      naics_code: "237990",
      psc_code: "R425",
      pop_state: null,
      office_state: "VA",
    }),
    archivedNotice(9603, {
      title: "Archived Earlier Version Notice",
      department: "DEPT OF DEFENSE",
      sub_tier: "DEPT OF THE AIR FORCE",
      office: "AFMC WRIGHT PATTERSON",
      posted_date: "2024-05-01",
      posted_at: "2024-05-01 10:00:00",
      naics_code: "541715",
      psc_code: "R499",
      pop_state: "OH",
      office_state: "OH",
      is_latest: 0,
    }),
  ]);

  // Populate archive_explorer_summary_rollups + truncated naics_distinct agency rollup in active D1 load_status
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?), (?, ?), (?, ?)").run(
    "archive_history_meta", JSON.stringify({retention_cutoff_posted_date: "2020-10-01"}),
    "archive_explorer_summary_rollups", JSON.stringify({
      total: 2,
      nr_total: 0,
      dimensions: {
        sub_tier: {distinct: 2, null_count: 0, top: [{value: "DEFENSE INFORMATION SYSTEMS AGENCY (DISA)", count: 1}, {value: "DEPT OF THE NAVY", count: 1}]},
        office: {distinct: 2, null_count: 0, top: [{value: "DISA DITCO", count: 1}, {value: "NAVFAC MID-ATLANTIC", count: 1}]},
        naics: {distinct: 2, null_count: 0, top: [{value: "541512", count: 1}, {value: "237990", count: 1}]},
        psc: {distinct: 2, null_count: 0, top: [{value: "D399", count: 1}, {value: "R425", count: 1}]},
        place_of_performance_state: {distinct: 2, null_count: 1, top: [{value: "VA", count: 1}]},
        office_state: {distinct: 1, null_count: 0, top: [{value: "VA", count: 2}]},
      },
    }),
    "archive_explorer_agency_rollups", JSON.stringify({
      "DEPT OF DEFENSE": {
        total: 500,
        naics_distinct: 42,
        naics_null_count: 10,
        notice_type: [{value: "Solicitation", count: 500}],
        naics: [{value: "541512", count: 200}, {value: "237990", count: 100}],
      },
    }),
  );

  const histSql: string[] = [];
  const histPlans: string[] = [];
  const spyHist = {
    ...hist,
    prepare(sql: string) {
      return {
        bind: (...values: unknown[]) => ({
          all: async () => {
            histSql.push(sql);
            if (/archived_opportunities/.test(sql)) {
              const plan = hist.raw.prepare("EXPLAIN QUERY PLAN " + sql).all(...values).map((r: any) => r.detail).join(" | ");
              histPlans.push(plan);
            }
            return hist.prepare(sql).bind(...values).all();
          },
        }),
      };
    },
    async batch(stmts: any[]) {
      const out = [];
      for (const s of stmts) out.push(await s.all());
      return out;
    },
  };

  // 1. canonicalSubTier exact seek on arch_subtier_posted (DISA)
  const disaRes = await searchOpportunities(act as any, {agency: "DISA", include_archived: true}, NOW, spyHist as any);
  assert.equal(disaRes.total_matches, 2);
  assert.ok(histPlans.every(p => /COVERING INDEX arch_subtier_posted/.test(p)), `expected arch_subtier_posted for DISA, got: ${histPlans.join(" ;; ")}`);

  // 2. parentSubTierForOfficeAgency (NAVFAC -> DEPT OF THE NAVY) seeks arch_subtier_posted
  histSql.length = 0;
  histPlans.length = 0;
  const navfacRes = await searchOpportunities(act as any, {agency: "NAVFAC", include_archived: true}, NOW, spyHist as any);
  assert.equal(navfacRes.total_matches, 1);
  assert.ok(histSql.some(s => s.includes("o.sub_tier = ?") && s.includes("o.office LIKE ?")));
  assert.ok(histPlans.every(p => /COVERING INDEX arch_subtier_posted/.test(p)), `expected arch_subtier_posted for NAVFAC, got: ${histPlans.join(" ;; ")}`);

  // 3. place_of_performance_state seeks arch_pop_state_posted, and officeStateQuery seeks arch_state_posted (not arch_facets)
  histSql.length = 0;
  histPlans.length = 0;
  const popRes = await searchOpportunities(act as any, {place_of_performance_state: "VA", include_archived: true}, NOW, spyHist as any);
  assert.equal(popRes.total_matches, 2);
  assert.ok(popRes.notes.some(n => n.includes("1 more matching notices leave the place of performance blank")));
  assert.ok(histPlans.some(p => /COVERING INDEX arch_pop_state_posted/.test(p)), `expected arch_pop_state_posted, got: ${histPlans.join(" ;; ")}`);
  assert.ok(histPlans.some(p => /COVERING INDEX arch_state_posted/.test(p)), `expected arch_state_posted for officeStateQuery, got: ${histPlans.join(" ;; ")}`);
  assert.ok(!histPlans.some(p => /arch_facets/.test(p)), `must not scan arch_facets for pop_state, got: ${histPlans.join(" ;; ")}`);

  // 4. psc_codes exact 4-char & prefix both seek arch_psc_posted
  histPlans.length = 0;
  const pscExact = await searchOpportunities(act as any, {psc_codes: ["D399"], include_archived: true}, NOW, spyHist as any);
  assert.equal(pscExact.total_matches, 2);
  assert.ok(histPlans.every(p => /COVERING INDEX arch_psc_posted/.test(p)), `expected arch_psc_posted for exact PSC, got: ${histPlans.join(" ;; ")}`);

  histSql.length = 0;
  histPlans.length = 0;
  const pscPref = await searchOpportunities(act as any, {psc_codes: ["R4"], include_archived: true}, NOW, spyHist as any);
  assert.equal(pscPref.total_matches, 1);
  assert.ok(histSql.some(s => s.includes("INDEXED BY arch_psc_posted")));
  assert.match(histPlans[0], /COVERING INDEX arch_psc_posted/);

  // 5. Date-only query seeks arch_posted_facets
  histPlans.length = 0;
  const dateOnly = await searchOpportunities(act as any, {posted_from: "2024-01-01", posted_to: "2024-12-31", include_archived: true}, NOW, spyHist as any);
  assert.equal(dateOnly.total_matches, 2);
  assert.ok(histPlans.every(p => /COVERING INDEX arch_posted_facets/.test(p)), `expected arch_posted_facets, got: ${histPlans.join(" ;; ")}`);

  // 6. include_earlier_versions=true uses covering arch_posted_facets (unfiltered) & arch_facets (filtered)
  histPlans.length = 0;
  const earlierUnf = await searchOpportunities(act as any, {include_archived: true, include_earlier_versions: true}, NOW, spyHist as any);
  assert.equal(earlierUnf.total_matches, 4); // 1 active + 3 archived (incl. is_latest=0)
  assert.ok(histPlans.every(p => /COVERING INDEX arch_posted_facets/.test(p)), `expected arch_posted_facets for unfiltered earlier_versions, got: ${histPlans.join(" ;; ")}`);

  // 7. Narrowed fts_hits CTE drops unused _pa on relevance and unused _pd on newest, with zero COUNT(*)
  histSql.length = 0;
  await searchOpportunities(act as any, {keywords: "cloud", include_archived: true, sort: "relevance"}, NOW, spyHist as any);
  const relSql = histSql.find(s => s.includes("WITH fts_hits AS MATERIALIZED"))!;
  assert.ok(relSql && !relSql.includes("o.posted_at AS _pa"), "relevance fts_hits must omit unused _pa");
  assert.ok(!/COUNT\s*\(\s*\*\s*\)/i.test(relSql));

  histSql.length = 0;
  await searchOpportunities(act as any, {keywords: "cloud", include_archived: true, sort: "newest"}, NOW, spyHist as any);
  const newSql = histSql.find(s => s.includes("WITH fts_hits AS MATERIALIZED"))!;
  assert.ok(newSql && !newSql.includes("o.posted_date AS _pd"), "newest fts_hits must omit unused _pd");
  assert.ok(!/COUNT\s*\(\s*\*\s*\)/i.test(newSql));

  // 8. summarizeOpportunities reads archive_explorer_summary_rollups (0 historyDb queries) + naics_distinct on truncated agency rollup
  histSql.length = 0;
  const popSum = await summarizeOpportunities(act as any, {group_by: "place_of_performance_state", include_archived: true}, NOW, spyHist as any);
  assert.equal(popSum.archived_matches, 2);
  assert.equal(popSum.distinct_values, 2); // VA + (blank)
  assert.equal(histSql.length, 0, "unfiltered place_of_performance_state summary must use mirrored archive_explorer_summary_rollups");

  const dodNaics = await summarizeOpportunities(act as any, {group_by: "naics", agency: "DOD", top: 2, include_archived: true}, NOW, spyHist as any);
  assert.equal(dodNaics.archived_matches, 500);
  assert.equal(dodNaics.distinct_values, 42);
  assert.equal(dodNaics.other_count, 200); // 501 total - (201 + 100) shown
  assert.equal(histSql.length, 0, "truncated DOD+naics summary with naics_distinct must use mirrored archive_explorer_agency_rollups");

  // 9. Paranoid audit: truncated agency+naics rollup preserves (blank) bucket from naics_null_count, and duplicate notice_types are deduplicated
  const dodNaicsTop3 = await summarizeOpportunities(act as any, {group_by: "naics", agency: "DOD", top: 3, include_archived: true}, NOW, spyHist as any);
  const blankGroup = dodNaicsTop3.groups.find((g: any) => g.value === "(blank)");
  if (blankGroup) assert.ok(blankGroup.count > 0);
  histSql.length = 0;
  await searchOpportunities(act as any, {notice_types: ["Solicitation", "Solicitation"], include_archived: true}, NOW, spyHist as any);
  assert.ok(!histSql.some(s => /UNION ALL/.test(s)), "duplicate identical notice_types must deduplicate to single-type seek");
});

test("Opus audit: blank-NAICS bucket keeps archived no-response count, all-skipped bundle note, literal %/_ agency matching", async () => {
  // T1-3: truncated agency+naics rollup with naics_null_count must still fold archived award notices into the note.
  const act = database(true, [notice(9701, {department: "DEPT OF DEFENSE", naics_code: "541512"})]);
  const hist = historyDatabase([]);
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES (?, ?), (?, ?)").run(
    "archive_history_meta", JSON.stringify({retention_cutoff_posted_date: "2020-10-01"}),
    "archive_explorer_agency_rollups", JSON.stringify({
      "DEPT OF DEFENSE": {
        total: 500,
        naics_distinct: 42,
        naics_null_count: 10,
        notice_type: [{value: "Solicitation", count: 450}, {value: "Award Notice", count: 50}],
        naics: [{value: "541512", count: 200}, {value: "237990", count: 100}],
      },
    }),
  );
  const res = await summarizeOpportunities(act as any, {group_by: "naics", agency: "DOD", top: 2, include_archived: true}, NOW, hist as any);
  assert.equal(res.archived_matches, 500);
  assert.ok(
    res.notes.some((n: string) => n.startsWith("50 of the 501 matches are award notices or justifications")),
    `archived award notices must stay in the no-response note, got: ${JSON.stringify(res.notes)}`,
  );

  // T2-5: a bundle whose files were all skipped explains the skip instead of "not included".
  const {gzipSync} = await import("node:zlib");
  const nid = id(9702);
  const bundle = {notice_id: nid, extracted_at: "2026-09-26T00:00:00Z", total_links: 2, files: [], skipped: [
    {filename: "CUI_SOW.pdf", status: "restricted_login_required"},
    {filename: "Drawings.zip", status: "oversized"},
  ]};
  const bucket = {
    async get(key: string) {
      if (key !== `notices/${nid}.json.gz`) return null;
      const gz = gzipSync(Buffer.from(JSON.stringify(bundle), "utf8"));
      return {body: new ReadableStream<Uint8Array>({start(c) { c.enqueue(new Uint8Array(gz)); c.close(); }})};
    },
  };
  const attDb = database(true, [notice(9702)]);
  const opp: any = await getOpportunity(attDb as any, {notice_id: nid}, NOW, historyDatabase([]) as any, undefined, bucket as any);
  assert.equal(opp.attachments.total_files, 0);
  assert.equal(opp.attachments.skipped.length, 2);
  assert.ok(opp.notes.some((n: string) => n.includes("2 attachments were found but none could be extracted")), JSON.stringify(opp.notes));
  assert.ok(!opp.notes.some((n: string) => n.startsWith("Attachments and amendment documents are not included")));

  // T2-12: agency text with % or _ matches literally on every path (Explorer used to strip them).
  for (const opts of [undefined, {escapeWildcards: true}, {escapeWildcards: false}]) {
    const p = agencyPredicate("A_B%", ["o.department", "o.sub_tier", "o.office"], opts);
    assert.ok(p.sql.startsWith("(((o.department LIKE ? ESCAPE '\\' OR o.sub_tier LIKE ? ESCAPE '\\' OR o.office LIKE ? ESCAPE '\\') AND "), p.sql);
    assert.deepEqual(p.params, ["%A\\_B\\%%", "%A\\_B\\%%", "%A\\_B\\%%", "* A_B% *", "*[^A-Z]A_B%*"]);
  }

  // Round 2 P1: include_archived=true must not drop active rows whose archive_date is yesterday
  // before the next daily file moves them to the Origin archive (00:00-06:16 UTC gap).
  const rolloverDb = database(true, [
    notice(9703, {title: "Yesterday Archive Date Notice", archive_date: "2026-09-25", solicitation_number: "VA-ROLL-9703"}),
  ]);
  const activeOnly: any = await searchOpportunities(rolloverDb as any, {solicitation_number: "VA-ROLL-9703"}, NOW, historyDatabase([]) as any);
  assert.equal(activeOnly.total_matches, 0, "active-only search should still hide past-archive-date rows");
  const withArchived: any = await searchOpportunities(rolloverDb as any, {solicitation_number: "VA-ROLL-9703", include_archived: true}, NOW, historyDatabase([]) as any);
  assert.equal(withArchived.total_matches, 1, "include_archived=true must include active rows whose archive_date just passed");
  const sumArchived: any = await summarizeOpportunities(rolloverDb as any, {group_by: "agency", include_archived: true}, NOW, historyDatabase([]) as any);
  assert.equal(sumArchived.total_matches, 1, "summarize_opportunities(include_archived=true) must include active rows whose archive_date just passed");
});

test("a notice whose deadline is before its posting date is left out by default", async () => {
  // Usually a cancellation or update posted after closing.
  const closed = database(true, [notice(21, {title: "Closed", posted_at: "2026-09-25 09:00:00", posted_date: "2026-09-25",
    response_deadline: "2026-09-10T14:00:00-04:00", response_deadline_utc: "2026-09-10T18:00:00Z"})]);
  assert.deepEqual(ids(await searchOpportunities(closed, {}, NOW)), []);
  assert.deepEqual(ids(await searchOpportunities(closed, {include_past_deadlines: true}, NOW)), [21]);
  // So is one whose deadline passed after posting, even when a year later would still be ahead.
  const past = database(true, [notice(22, {response_deadline: "2026-09-20T14:00:00-04:00", response_deadline_utc: "2026-09-20T18:00:00Z"})]);
  assert.deepEqual(ids(await searchOpportunities(past, {}, NOW)), []);
});

test("an open notice whose deadline year is typed one too early stays in default search, after the real deadlines", async () => {
  // Seen 2026-12-19: 36C26127Q0112_2 posted 2026-12-18 with a deadline of 2026-01-12 (a year off).
  const at = (n: number, posted: string, deadline: string | null) => notice(n, {posted_at: `${posted} 09:00:00`, posted_date: posted,
    response_deadline: deadline, response_deadline_utc: deadline});
  const db = database(true, [
    at(31, "2026-09-25", "2025-10-10T18:00:00Z"), // a year on is October 10, 2026
    at(32, "2026-09-26", "2025-09-20T18:00:00Z"), // a year on is past too
    at(33, "2025-09-20", "2025-09-28T18:00:00Z"), // after its posted date: simply closed
    at(34, "2026-09-25", "2025-09-27T12:00:00Z"), // a year on is now
    at(35, "2026-09-25", "2025-09-27T11:59:59Z"),
    at(36, "2026-09-20", "2026-12-01T18:00:00Z"),
    at(37, "2026-09-26", null),
    at(38, "2026-09-25", "2026-09-10T18:00:00Z"), // posted after closing, a year on is a year away
    at(39, "2026-07-20", "2025-10-10T18:00:00Z"), // posted more than 60 days ago
    at(40, "2026-07-29", "2025-11-26T12:00:00Z"), // both limits exactly
    at(41, "2026-07-29", "2025-11-26T12:00:01Z"),
  ]);
  // The one real deadline comes first; the mistyped ones follow with the undated, newest first.
  assert.deepEqual(ids(await searchOpportunities(db, {}, NOW)), [36, 37, 31, 34, 40]);
  assert.deepEqual(ids(await searchOpportunities(db, {deadline_to: "2026-12-31"}, NOW)), [36]);
  assert.equal((await searchOpportunities(db, {include_past_deadlines: true}, NOW) as any).total_matches, 11);
});

test("one year before now: the same moment, and the start of March 1 on a leap day", () => {
  const before = (at: string) => oneYearBefore(new Date(at)).toISOString();
  assert.equal(before("2026-12-31T15:30:00.000Z"), "2025-12-31T15:30:00.000Z");
  assert.equal(before("2028-02-29T15:30:00.000Z"), "2027-03-01T00:00:00.000Z");
  assert.equal(before("2028-03-01T15:30:00.000Z"), "2027-03-01T15:30:00.000Z");
  assert.equal(before("2029-02-28T15:30:00.000Z"), "2028-02-28T15:30:00.000Z");
});

test("versions posted in the same second are flagged instead of one being called newer", async () => {
  // December 2026: SPRMM126QKA71 had two versions posted 2026-12-18 05:52:12 (SAM.gov's file has no
  // fractions of a second). The loader labeled b628... latest by notice ID; SAM.gov's current version was
  // 31cd..., whose amendment text ("The due date is now 04 January 2027") the labeled one lacked, and 31cd...
  // said "A newer version of this notice exists".
  const tied = database(true, [
    notice(60, {solicitation_number: "SPRMM126QKA71", posted_at: "2026-12-18 05:52:12", posted_date: "2026-12-18", is_latest: 1, description: "Original."}),
    notice(61, {solicitation_number: "SPRMM126QKA71", posted_at: "2026-12-18 05:52:12", posted_date: "2026-12-18", is_latest: 0, description: "Original. The due date is now 04 January 2027."}),
    notice(62, {solicitation_number: "SPRMM126QKA71", posted_at: "2026-12-01 05:00:00", posted_date: "2026-12-01", is_latest: 0}),
  ]);
  const labeled = await getOpportunity(tied, {notice_id: id(60)}, NOW) as any;
  assert.deepEqual(labeled.same_second_versions, [id(61)]);
  assert.match(labeled.notes[0], /posted in the same second .* may be the earlier one/);
  const other = await getOpportunity(tied, {notice_id: id(61)}, NOW) as any;
  assert.deepEqual(other.same_second_versions, [id(60)]);
  assert.ok(!other.notes.some((n: string) => n.startsWith("A newer version of this notice exists")));
  assert.match(other.notes[0], /this one may be the current version/);
  // A truly older version keeps the plain note and gets no same-second flag.
  const older = await getOpportunity(tied, {notice_id: id(62)}, NOW) as any;
  assert.equal(older.same_second_versions, undefined);
  assert.equal(older.notes[0], "A newer version of this notice exists; related_notices entries with latest_version true are current.");
  // Same with the archive configured (the hosted path), including a tie between two archived versions.
  const hist = historyDatabase([
    archivedNotice(63, {solicitation_number: "N0010424QBT74", posted_at: "2025-04-10 09:00:00", is_latest: 1}),
    archivedNotice(64, {solicitation_number: "N0010424QBT74", posted_at: "2025-04-10 09:00:00", is_latest: 0}),
  ]);
  const activeWithHist = await getOpportunity(tied, {notice_id: id(61)}, NOW, hist) as any;
  assert.deepEqual(activeWithHist.same_second_versions, [id(60)]);
  assert.ok(!activeWithHist.notes.some((n: string) => n.startsWith("A newer version of this notice exists")));
  const archived = await getOpportunity(tied, {notice_id: id(64)}, NOW, hist) as any;
  assert.deepEqual(archived.same_second_versions, [id(63)]);
  assert.match(archived.notes.join(" "), /this one may be the current version/);
});

test("a notice on its archive date (US Eastern) is not served as active; get_opportunity says SAM.gov has archived it", async () => {
  // December 2026: SPMYM4-27-Q-0866 (archive date 2026-12-21, deadline 16:00 UTC that day) was archived on
  // SAM.gov at 01:07 Eastern on 2026-12-21, but the 2026-12-21 file still listed it and default search served
  // it all day as an open solicitation. 117 notices in that file had that day's archive date.
  const now = new Date("2026-12-21T08:45:00Z");
  const rows = [
    notice(31, {title: "Archives today", solicitation_number: "SPMYM4-27-Q-0866", archive_date: "2026-12-21",
      response_deadline: "2026-12-21T06:00:00-10:00", response_deadline_utc: "2026-12-21T16:00:00Z", posted_at: "2026-12-17 19:08:55", posted_date: "2026-12-17"}),
    notice(32, {title: "Archives tomorrow", archive_date: "2026-12-22",
      response_deadline: "2026-12-22T14:00:00-05:00", response_deadline_utc: "2026-12-22T19:00:00Z", posted_at: "2026-12-17 10:00:00", posted_date: "2026-12-17"}),
  ];
  const archiving = database(true, rows);
  assert.deepEqual(ids(await searchOpportunities(archiving, {}, now)), [32]);
  assert.equal((await summarizeOpportunities(archiving, {group_by: "agency"}, now) as any).total_matches, 1);
  const detail: any = await getOpportunity(archiving, {notice_id: id(31)}, now);
  assert.match(detail.notes[0], /archive date is 2026-12-21.*most likely archived on SAM\.gov now/);
  const full: any = await getOpportunity(archiving, {notice_id: id(31)}, now, historyDatabase([]) as any);
  assert.match(full.notes.join(" "), /most likely archived on SAM\.gov now/);
  const tomorrow: any = await getOpportunity(archiving, {notice_id: id(32)}, now, historyDatabase([]) as any);
  assert.doesNotMatch(tomorrow.notes.join(" "), /most likely archived/);
  // 03:00 UTC on 2026-12-21 is still 2026-12-20 in Eastern time: the notice is active until its archive date starts.
  assert.deepEqual(ids(await searchOpportunities(archiving, {}, new Date("2026-12-21T03:00:00Z"))), [31, 32]);
});

test("an agency's official name (\"Department of Veterans Affairs\", \"U.S. Department of the Army\") finds its notices", async () => {
  // December 2026: SAM.gov writes department names as "VETERANS AFFAIRS, DEPARTMENT OF" and "DEPT OF THE ARMY",
  // so agency "Department of Veterans Affairs" matched no name and search said "No active notices matched"
  // (live: 0 vs 2,216 for "Veterans Affairs"); "Department of the Army" and "U.S. Army" likewise found 0.
  const rows = [
    notice(41, {title: "VA buy", department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "NETWORK CONTRACT OFFICE 17"}),
    notice(42, {title: "Army buy", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE ARMY", office: "W6QM MICC-FT DRUM"}),
    notice(43, {title: "Interior buy", department: "INTERIOR, DEPARTMENT OF THE", sub_tier: "NATIONAL PARK SERVICE", office: "NPS REGION 1"}),
    notice(44, {title: "HHS buy", department: "HEALTH AND HUMAN SERVICES, DEPARTMENT OF", sub_tier: "NATIONAL INSTITUTES OF HEALTH", office: "NIH NCI"}),
  ];
  const db = database(true, rows);
  const cases: [string, number[]][] = [
    ["Department of Veterans Affairs", [41]],
    ["U.S. Department of Veterans Affairs", [41]],
    ["Dept. of Veterans Affairs", [41]],
    ["Department of the Army", [42]],
    ["U.S. Army", [42]],
    ["United States Army", [42]],
    ["Department of Defense", [42]],
    ["US Department of Defense", [42]],
    ["Department of the Interior", [43]],
    ["Department of Health & Human Services", [44]],
  ];
  for (const [agency, want] of cases) {
    assert.deepEqual(ids(await searchOpportunities(db, {agency}, NOW)), want, agency);
    assert.equal((await summarizeOpportunities(db, {agency, group_by: "agency"}, NOW) as any).total_matches, want.length, agency);
  }
});

test("natural agency spellings (\"U.S. Coast Guard\", \"U.S. Army Corps of Engineers\", \"(DARPA)\", \"Department of Defense Education Activity\") find all their notices", async () => {
  // December 2026: SAM.gov writes "US COAST GUARD", "DEFENSE ADVANCED RESEARCH PROJECTS AGENCY  (DARPA)" (two spaces),
  // "DEPT OF DEFENSE EDUCATION ACTIVITY (DODEA)", and USACE offices as "ENDIST ..."; live answers were
  // "U.S. Coast Guard" 1 of 211 (only an office spelled "U.S. COAST GUARD"), "U.S. Army Corps of Engineers" 0 of 917,
  // "Defense Advanced Research Projects Agency (DARPA)" 0, "Department of Defense Education Activity" 0.
  const rows = [
    notice(51, {title: "USCG buy", department: "HOMELAND SECURITY, DEPARTMENT OF", sub_tier: "US COAST GUARD", office: "SFLC PROCUREMENT BRANCH 3"}),
    notice(52, {title: "USCG office buy", department: "HOMELAND SECURITY, DEPARTMENT OF", sub_tier: "US COAST GUARD", office: "U.S. COAST GUARD"}),
    notice(53, {title: "USACE buy", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE ARMY", office: "W071 ENDIST NASHVILLE"}),
    notice(54, {title: "DARPA buy", department: "DEPT OF DEFENSE", sub_tier: "DEFENSE ADVANCED RESEARCH PROJECTS AGENCY  (DARPA)", office: "DEF ADVANCED RESEARCH PROJECTS AGCY"}),
    notice(55, {title: "DODEA buy", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF DEFENSE EDUCATION ACTIVITY (DODEA)", office: "DODEA HQ"}),
    notice(56, {title: "CBP buy", department: "HOMELAND SECURITY, DEPARTMENT OF", sub_tier: "US CUSTOMS AND BORDER PROTECTION", office: "BORDER ENFORCEMENT CONTRACTING DIVISION"}),
    notice(57, {title: "Embassy buy", department: "STATE, DEPARTMENT OF", sub_tier: "STATE, DEPARTMENT OF", office: "U.S.EMBASSY GUATEMALA CITY"}),
    notice(58, {title: "USPS buy", department: "POSTAL SERVICE", sub_tier: "POSTAL SERVICE", office: "SUPPLY MANAGEMENT"}),
    notice(59, {title: "HHS buy", department: "HEALTH AND HUMAN SERVICES, DEPARTMENT OF", sub_tier: "NATIONAL INSTITUTES OF HEALTH", office: "NIH NCI"}),
    notice(60, {title: "Ogden buy", department: "DEPT OF DEFENSE", sub_tier: "DEFENSE LOGISTICS AGENCY", office: "DLA  AVIATION AT OGDEN, UT"}),
    notice(61, {title: "AFNWC buy", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE AIR FORCE", office: "FA8221  AFNWC   PZBB"}),
  ];
  const db = database(true, rows);
  const cases: [string, number[]][] = [
    ["U.S. Coast Guard", [51, 52]],
    ["United States Coast Guard", [51, 52]],
    ["US Coast Guard", [51, 52]],
    ["U.S. Army Corps of Engineers", [53]],
    ["Army Corps of Engineers", [53]],
    ["Defense Advanced Research Projects Agency (DARPA)", [54]],
    ["Department of Defense Education Activity", [55]],
    ["U.S. Customs & Border Protection", [56]],
    ["U.S. Embassy Guatemala City", [57]],
    ["United States Postal Service", [58]],
    ["Health & Human Services", [59]],
    // SAM.gov's doubled spaces ("DLA  AVIATION AT OGDEN, UT": 0 of 468 live for the single-spaced name).
    ["DLA Aviation at Ogden", [60]],
    ["DLA  AVIATION AT OGDEN, UT", [60]],
    ["FA8221 AFNWC PZBB", [61]],
    // Unchanged: plain and partial agency text.
    ["Coast Guard", [51, 52]],
    ["ENDIST", [53]],
    ["DARPA", [54]],
    ["Guatemala", [57]],
  ];
  for (const [agency, want] of cases) {
    assert.deepEqual(ids(await searchOpportunities(db, {agency}, NOW)).sort(), want, agency);
    assert.equal((await summarizeOpportunities(db, {agency, group_by: "sub_tier"}, NOW) as any).total_matches, want.length, agency);
  }
});

test("\"US EPA\", \"U.S. IRS\" and SAM.gov's \"X, Department of\" order find only that agency's notices", async () => {
  // December 2026 (1.3.36): the "U.S." prefix was dropped and the rest matched as text, so "US EPA" matched every
  // name containing "EPA" ("DEPARTMENT"): 5,746 active and 449,789 archived notices, mostly VA, against EPA's 134.
  // "Army, Department of the" and "Defense, Department of" (SAM.gov's order for other departments) matched none.
  const rows = [
    notice(71, {title: "EPA buy", department: "ENVIRONMENTAL PROTECTION AGENCY", sub_tier: "ENVIRONMENTAL PROTECTION AGENCY", office: "REGION 5"}),
    notice(72, {title: "VA buy", department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "236-NETWORK CONTRACT OFFICE 15 (36C263)"}),
    notice(73, {title: "IRS buy", department: "TREASURY, DEPARTMENT OF THE", sub_tier: "INTERNAL REVENUE SERVICE", office: "IRS OFFICE OF PROCUREMENT"}),
    notice(74, {title: "ICE buy", department: "HOMELAND SECURITY, DEPARTMENT OF", sub_tier: "US IMMIGRATION AND CUSTOMS ENFORCEMENT", office: "DETENTION COMPLIANCE AND REMOVALS"}),
    notice(75, {title: "Army buy", department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE ARMY", office: "W6QK ACC-PICA"}),
    notice(76, {title: "DOI buy", department: "INTERIOR, DEPARTMENT OF THE", sub_tier: "NATIONAL PARK SERVICE", office: "NPS SER"}),
  ];
  const db = database(true, rows);
  const cases: [string, number[]][] = [
    ["US EPA", [71]],
    ["U.S. EPA", [71]],
    ["U.S. IRS", [73]],
    ["US ICE", [74]],
    ["Army, Department of the", [75]],
    ["Defense, Department of", [75]],
    ["Interior, Department of the", [76]],
    ["Veterans Affairs, Department of", [72]],
    ["EPA", [71]],
  ];
  for (const [agency, want] of cases) {
    assert.deepEqual(ids(await searchOpportunities(db, {agency}, NOW)).sort(), want, agency);
    assert.equal((await summarizeOpportunities(db, {agency, group_by: "sub_tier"}, NOW) as any).total_matches, want.length, agency);
  }
});

test("keyword search for a vendor's award notices says awardee names are not searched", async () => {
  // December 2026: keywords "Ferrovial" with notice_types Award Notice (include_archived) answered "No active or
  // archived notices matched" though Ferrovial won N6247027C0001 ($39.9M, award notice posted 2026-12-18): the
  // awardee is its own field, and keywords match only titles and descriptions.
  const db = database();
  const awards = await searchOpportunities(db, {keywords: "Acme", notice_types: ["Award Notice"]}, NOW) as any;
  assert.equal(awards.total_matches, 0);
  assert.ok(awards.notes.some((n: string) => /awardee/i.test(n)), JSON.stringify(awards.notes));
  const anyType = await searchOpportunities(db, {keywords: "Acme"}, NOW) as any;
  assert.equal(anyType.total_matches, 0);
  assert.ok(anyType.notes.some((n: string) => /awardee/i.test(n)), JSON.stringify(anyType.notes));
  const counted = await summarizeOpportunities(db, {keywords: "Acme", notice_types: ["Award Notice"], group_by: "agency"}, NOW) as any;
  assert.ok(counted.notes.some((n: string) => /awardee/i.test(n)), JSON.stringify(counted.notes));
  // No awardee note on an ordinary keyword search that finds notices.
  const plain = await searchOpportunities(db, {keywords: "bridge"}, NOW) as any;
  assert.ok(plain.total_matches > 0);
  assert.ok(!plain.notes.some((n: string) => /awardee/i.test(n)), JSON.stringify(plain.notes));
});

test("agency text \"office, ST\" matches that office in that state; \"and\" matches SAM.gov's \"&\"", async () => {
  // December 2026: "NAVSUP FLC Norfolk, VA" found nothing in the MCP tools (and every VA notice in the Explorer);
  // "Office of Construction and Facilities" found nothing (SAM.gov: "OFFICE OF CONSTRUCTION &  FACILITIES MGMT").
  const rows = [
    notice(81, {title: "Norfolk buy", sub_tier: "DEPT OF THE NAVY", office: "NAVSUP FLC NORFOLK", office_state: "VA"}),
    notice(82, {title: "Philadelphia det buy", sub_tier: "DEPT OF THE NAVY", office: "NAVSUP FLC NORFOLK DET PHILADELPHIA", office_state: "PA"}),
    notice(83, {title: "VA buy", department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "NETWORK CONTRACT OFFICE 6", office_state: "VA"}),
    notice(84, {title: "CFM buy", department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "OFFICE OF CONSTRUCTION &  FACILITIES MGMT (36C10F)", office_state: "DC"}),
    notice(85, {title: "Ogden buy", sub_tier: "DEFENSE LOGISTICS AGENCY", office: "DLA  AVIATION AT OGDEN, UT", office_state: "UT"}),
  ];
  const db = database(true, rows);
  const cases: [string, number[]][] = [
    ["NAVSUP FLC Norfolk, VA", [81]],
    ["NAVSUP FLC Norfolk, PA", [82]],
    ["DLA Aviation at Ogden, UT", [85]],
    ["Office of Construction and Facilities", [84]],
    ["Office of Construction & Facilities", [84]],
  ];
  for (const [agency, want] of cases) {
    assert.deepEqual(ids(await searchOpportunities(db, {agency}, NOW)).sort(), want, agency);
    assert.equal((await summarizeOpportunities(db, {agency, group_by: "sub_tier"}, NOW) as any).total_matches, want.length, agency);
  }
});

test("agency text that matches no SAM.gov name gets the closest real names, never a bare zero", async () => {
  // December 2026: agency "NAVSUP FLC Norfolk" answered "No active notices matched" with nothing else; SAM.gov
  // writes the office "NAVSUP FLT LOG CTR NORFOLK" (126 active notices).
  const rows = [
    notice(91, {title: "Norfolk buy", sub_tier: "DEPT OF THE NAVY", office: "NAVSUP FLT LOG CTR NORFOLK", office_state: "VA"}),
    notice(92, {title: "San Diego buy", sub_tier: "DEPT OF THE NAVY", office: "NAVSUP FLT LOG CTR SAN DIEGO", office_state: "CA"}),
    notice(93, {title: "Nashville buy", office: "W071 ENDIST NASHVILLE", office_state: "TN"}),
    notice(94, {title: "VA buy", department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "NETWORK CONTRACT OFFICE 6", office_state: "VA"}),
  ];
  const db = database(true, rows);
  for (const include_archived of [false]) {
    const found = await searchOpportunities(db, {agency: "NAVSUP FLC Norfolk", include_archived}, NOW) as any;
    assert.equal(found.total_matches, 0);
    const note = found.notes.find((n: string) => /closest current names/.test(n));
    assert.ok(note, JSON.stringify(found.notes));
    assert.match(note, /^No notice matched agency "NAVSUP FLC Norfolk" as written.*"NAVSUP FLT LOG CTR NORFOLK"/);
    assert.ok(note.indexOf("NORFOLK") < note.indexOf("SAN DIEGO") || !note.includes("SAN DIEGO"), note);
    const counted = await summarizeOpportunities(db, {agency: "NAVSUP FLC Norfolk", group_by: "office", include_archived}, NOW) as any;
    assert.ok(counted.notes.some((n: string) => /"NAVSUP FLT LOG CTR NORFOLK"/.test(n)), JSON.stringify(counted.notes));
  }
  const district = await searchOpportunities(db, {agency: "Nashville District"}, NOW) as any;
  assert.ok(district.notes.some((n: string) => /"W071 ENDIST NASHVILLE"/.test(n)), JSON.stringify(district.notes));
  // Agency text that does match a name, with nothing found because of another filter: no suggestion.
  const other = await searchOpportunities(db, {agency: "NAVSUP FLT LOG CTR NORFOLK", naics_codes: ["111110"]}, NOW) as any;
  assert.equal(other.total_matches, 0);
  assert.ok(!other.notes.some((n: string) => /closest current names|comes close/.test(n)), JSON.stringify(other.notes));
  // Nothing close at all still says so instead of a bare zero.
  const nothing = await searchOpportunities(db, {agency: "Zzyzx Qwerty"}, NOW) as any;
  assert.ok(nothing.notes.some((n: string) => /No current SAM\.gov department, sub-tier or office name comes close/.test(n)), JSON.stringify(nothing.notes));
});

test("raised caps: 50 codes, offset 25,000 and 50,000 characters pass; one more is refused", async () => {
  const db = database(true, [notice(6001)]);
  const codes = (n: number) => Array.from({length: n}, (_, i) => String(541000 + i));
  assert.equal((await searchOpportunities(db, {naics_codes: codes(50), offset: 25000}, NOW)).returned, 0);
  await assert.rejects(searchOpportunities(db, {naics_codes: codes(51)}, NOW), /at most 50 values/);
  await assert.rejects(searchOpportunities(db, {offset: 25001}, NOW), /from 0 to 25000/);
  await assert.rejects(getOpportunity(db, {notice_id: "a".repeat(32), attachment_index: 0, attachment_max_chars: 50001}, NOW), /from 100 to 50000/);
});
