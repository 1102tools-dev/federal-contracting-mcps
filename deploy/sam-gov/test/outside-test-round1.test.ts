// December 2026, outside test: five items on the hosted server.
// 1. "cybersecurity -hardware" and "cybersecurity NOT hardware" required "hardware" (2,765 notices either way).
// 2. get_opportunity missed a solicitation number typed with or without its dashes ("W912CN27QA011").
// 3. Active-only answers did not say how many matching notices the archive-day rule hides (42,632 of 44,171 counted).
// 4. A vendor search stopped at 1,000 had no sentence about it in notes.
// 5. "2M Solutions, LLC" against "2M Solutions, Inc." was described as letters inside a longer word.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {boxHealth, createBoxFirstDb} from "../src/box-first.ts";
import {searchEntities, TOTAL_RECORDS_CAP, TOTAL_RECORDS_NOTE} from "../src/entity-tools.ts";
import {searchExclusions} from "../src/exclusion-tools.ts";
import {HistoryOriginError} from "../src/remote-sqlite.ts";
import {ftsQuery, getOpportunities, searchOpportunities, summarizeOpportunities, type Database} from "../src/tools.ts";

const NOW = new Date("2026-12-30T15:00:00Z");
const id = (n: number) => n.toString(16).padStart(32, "0");
type Row = Record<string, unknown>;

function open(schemaFile: string): {raw: DatabaseSync; db: Database} {
  const raw = new DatabaseSync(":memory:");
  raw.exec(readFileSync(new URL(`../${schemaFile}`, import.meta.url), "utf8"));
  const db: Database = {
    prepare(sql: string) {
      return {bind(...params: unknown[]) {
        return {async all<T = Row>() { return {results: raw.prepare(sql).all(...(params as any[])) as T[]}; }};
      }};
    },
    async batch(statements) { return Promise.all(statements.map(s => s.all())); },
  };
  return {raw, db};
}

function insert(raw: DatabaseSync, table: string, row: Row) {
  const cols = Object.keys(row);
  raw.prepare(`INSERT INTO ${table} (${cols.join(", ")}) VALUES (${cols.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
}

function notices(active: Row[], archived: Row[] = []) {
  const act = open("schema.sql"), hist = open("history-schema.sql");
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run('"2026-12-30T06:00:00Z"', '"2026-12-30"');
  hist.raw.prepare("INSERT OR REPLACE INTO history_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?), ('retention_cutoff_posted_date', ?), ('retention_window', ?)")
    .run('"2026-12-30T06:21:00Z"', '"2026-12-30"', '"2020-12-30"', '"6 years rolling"');
  active.forEach((fields, i) => insert(act.raw, "opportunities", {
    notice_id: id(i + 1), solicitation_number: `SOL-${i + 1}`, title: `Notice ${i + 1}`, notice_type: "Solicitation", department: "DEPT OF DEFENSE",
    posted_date: "2026-12-15", posted_at: "2026-12-15 09:00:00", response_deadline: "2027-01-15T17:00:00-05:00",
    response_deadline_utc: "2027-01-15T22:00:00Z", archive_date: "2027-01-30", is_latest: 1, description: "Work.", row_hash: `h${i}`, ...fields}));
  archived.forEach((fields, i) => insert(hist.raw, "archived_opportunities", {
    notice_id: id(1001 + i), solicitation_number: `ARCH-${i + 1}`, title: `Archived ${i + 1}`, notice_type: "Solicitation", department: "DEPT OF DEFENSE",
    posted_date: "2025-03-01", posted_at: "2025-03-01 10:00:00", archived_on: "2025-04-01", is_latest: 1,
    source_file: "FY25.csv", description: "Work.", row_hash: `a${i}`, ...fields}));
  return {act: act.db, hist: hist.db};
}

/** The notices database as the Worker has it with the origin server down: every read goes to Cloudflare's copy. */
function originDown(backup: Database): {db: Database; trace: {origin: number; backup: number}} {
  const fail = async () => { throw new HistoryOriginError("history_origin", "down"); };
  const trace = {origin: 0, backup: 0};
  const origin: Database = {prepare: () => ({bind: () => ({all: fail})}), batch: fail};
  return {db: createBoxFirstDb(origin, backup, trace), trace};
}

const LEFT_OUT = (what: string) => `Notices that mention ${what} in the title or description were left out, with those that hold a word of the same root.`;

test("1. a word after a minus or NOT is left out, in search and summary alike, from either copy", async () => {
  const {act, hist} = notices([
    {title: "Cybersecurity assessment"}, {title: "Cybersecurity hardware refresh"}, {title: "Cybersecurity follow-on support"},
    {title: "Cybersecurity tools", description: "Zero trust licenses."}, {title: "Hardware store"},
  ], [{title: "Cybersecurity training"}, {title: "Cybersecurity hardware"}]);
  const down = originDown(act);
  const ids = async (db: Database, keywords: string, include_archived = false) => {
    const search: any = await searchOpportunities(db, {keywords, include_archived}, NOW, hist);
    const summary: any = await summarizeOpportunities(db, {keywords, include_archived, group_by: "notice_type"}, NOW, hist);
    assert.equal(summary.total_matches, search.total_matches, keywords);
    for (const n of search.notes.filter((x: string) => /left out,|a number to look for|sentence|end of keywords/.test(x))) assert.ok(summary.notes.includes(n), n);
    return {found: search.results.map((r: any) => r.title).sort(), notes: search.notes as string[]};
  };
  for (const db of [act, down.db]) {
    for (const keywords of ["cybersecurity -hardware", "cybersecurity NOT hardware", "-hardware cybersecurity", "cybersecurity --hardware", "cybersecurity \u2013hardware", "cybersecurity AND NOT hardware"]) {
      const r = await ids(db, keywords);
      assert.deepEqual(r.found, ["Cybersecurity assessment", "Cybersecurity follow-on support", "Cybersecurity tools"], keywords);
      assert.ok(r.notes.includes(LEFT_OUT('"hardware"')), keywords);
      assert.ok(!r.notes.some(n => /Boolean operator/.test(n)), keywords);
    }
    assert.deepEqual((await ids(db, "cybersecurity -hardware", true)).found, ["Cybersecurity assessment", "Cybersecurity follow-on support", "Cybersecurity tools", "Cybersecurity training"]);
    assert.deepEqual((await ids(db, 'cybersecurity -"zero trust" -follow-on')).found, ["Cybersecurity assessment", "Cybersecurity hardware refresh"]);
    for (const keywords of ['cybersecurity NOT (hardware OR "zero trust")', 'cybersecurity -(hardware "zero trust")']) {
      const r = await ids(db, keywords);
      assert.deepEqual(r.found, ["Cybersecurity assessment", "Cybersecurity follow-on support"], keywords);
      assert.ok(r.notes.includes(LEFT_OUT('"hardware" or "zero trust"')) && !r.notes.some(n => /Boolean operator/.test(n)), keywords);
    }
  }
  assert.ok(down.trace.backup > 0 && down.trace.origin === 0);
  boxHealth.downUntil = 0;

  for (const keywords of ["-hardware", "NOT hardware", '-"zero trust"']) {
    await assert.rejects(searchOpportunities(act, {keywords}, NOW, hist),
      {message: "keywords only says what to leave out. Add at least one word to look for, e.g. cybersecurity -hardware."});
  }
  // Not exclusions, and each says how it was read.
  assert.ok((await ids(act, "cybersecurity NOT")).notes.includes("NOT was ignored at the end of keywords: no word follows it."));
  assert.ok((await ids(act, "F -35")).notes.includes('"-35" was read as "35", a number to look for; write NOT 35 to leave it out.'));
  for (const keywords of ["THIS IS NOT A SOLICITATION", "DO NOT BID"]) {
    assert.ok((await ids(act, keywords)).notes.includes("NOT was read as part of a sentence in keywords, so no word was left out for it. To leave out a word, write -word or NOT word."), keywords);
  }
  assert.equal(ftsQuery("medical supplies -medical gloves"), '"medical" "supplies" "gloves"', "a pasted title's dash");
});

test("1. a dash inside a term is part of it, and other keywords are read as before", async () => {
  assert.equal(ftsQuery("W912CN-27-Q-A011"), '"W912CN 27 Q A011"');
  assert.equal(ftsQuery("52.212-2"), '"52 212 2"');
  assert.equal(ftsQuery("24/7"), '"24 7"');
  assert.equal(ftsQuery("AN/PRC-152"), '"AN PRC 152"');
  assert.equal(ftsQuery("follow-on support"), '("follow on" OR "followon") AND "support"');
  assert.equal(ftsQuery("roof - repair"), '"roof" "repair"');
  // The Explorer and saved alerts search every word.
  assert.equal(ftsQuery("cloud NOT aws -azure", {keepOperatorWords: true}), '"cloud" "NOT" "aws" "azure"');
  const {act, hist} = notices([{solicitation_number: "W912CN-27-Q-A011"}, {title: "Network upgrade"}]);
  const bySol: any = await searchOpportunities(act, {keywords: "W912CN-27-Q-A011"}, NOW, hist);
  assert.equal(bySol.results[0].solicitation_number, "W912CN-27-Q-A011");
  // Other spellings are suggested for the words looked for, never by dropping a minus.
  const few: any = await searchOpportunities(act, {keywords: "network -cybersecurity"}, NOW, hist);
  assert.equal(few.total_matches, 1);
  assert.ok(!few.notes.some((n: string) => /other spellings/.test(n)));
});

test("2. get_opportunity finds a solicitation number with or without its dashes, the number as typed first", async () => {
  const {act, hist} = notices([
    {solicitation_number: "W912CN-27-Q-A011", title: "Dashed"}, {solicitation_number: "N0018927QW052", title: "Undashed"},
    {solicitation_number: "NONE"}, {solicitation_number: "NONE"}, {solicitation_number: "NONE"},
    {solicitation_number: "FA8105-25-Q-0007", title: "Filed with dashes"}, {solicitation_number: "FA810525Q0007", title: "Filed without", notice_type: "Award Notice"},
    {solicitation_number: "N00244-25-Q-0019", title: "Active, dashed"},
  ], [{solicitation_number: "N0024425Q0019", title: "Archived, undashed"}, {solicitation_number: "FA4814-25-Q-0001", title: "Archived, dashed"}]);
  const down = originDown(act);
  for (const db of [act, down.db]) for (const archive of [hist, undefined]) {
    const get = async (solicitation_number: string): Promise<any> => getOpportunities(db, {solicitation_number}, NOW, archive);
    for (const [typed, title] of [["W912CN27QA011", "Dashed"], ["w912cn27qa011", "Dashed"], ["N00189-27-Q-W052", "Undashed"],
      ["FA8105-25-Q-0007", "Filed with dashes"], ["FA810525Q0007", "Filed without"], ["N00244-25-Q-0019", "Active, dashed"]]) {
      assert.equal((await get(typed)).title, title, typed);
    }
    // A notice filed under the number as typed is the answer even when only the archive has it.
    assert.equal((await get("N0024425Q0019")).title, archive ? "Archived, undashed" : "Active, dashed");
    if (archive) assert.equal((await get("FA481425Q0001")).title, "Archived, dashed");
    assert.equal((await get("W912CN27QA012")).found, false);
    assert.equal((await get("NONE")).related_notices.length, 2, "a shared number still lists the other notices");
    const batch: any = await getOpportunities(db, {solicitation_numbers: ["W912CN27QA011", "N00189-27-Q-W052", "NOPE"]}, NOW, archive);
    assert.deepEqual(batch.lookups.map((l: any) => (l.answer ?? l.result ?? l).solicitation_number ?? null).slice(0, 2), ["W912CN-27-Q-A011", "N0018927QW052"]);
  }
  boxHealth.downUntil = 0;
  // The archive is down with the origin server: an active notice is still found by its other spelling.
  const dead: Database = {prepare: () => ({bind: () => ({all: async () => { throw new HistoryOriginError("history_origin", "down"); }})})};
  assert.equal((await getOpportunities(act, {solicitation_number: "W912CN27QA011"}, NOW, dead) as any).title, "Dashed");
});

test("3. an active-only answer says how many matching notices the archive-day rule hides", async () => {
  const {act, hist} = notices([
    {title: "Roof repair", naics_code: "238160"}, {title: "Roof survey", archive_date: null, naics_code: null},
    {title: "Roof award", notice_type: "Award Notice", archive_date: "2026-12-30", naics_code: "236220"},
    {title: "Roof repair, archived today", archive_date: "2026-12-30", response_deadline: null, response_deadline_utc: null},
    {title: "Roof repair, past due", archive_date: "2026-12-29", response_deadline: "2026-12-20T17:00:00-05:00", response_deadline_utc: "2026-12-20T22:00:00Z"},
    {title: "Paving", solicitation_number: "PAVE-1", archive_date: "2026-12-30"},
  ]);
  const note = (n: number) => n === 1
    ? "1 more matching notice is left out because its archive date has come (award notices and justifications too): SAM.gov archives a notice early on that date. Set include_archived to true to see it, along with notices archived earlier."
    : `${n} more matching notices are left out because their archive dates have come (award notices and justifications too): SAM.gov archives a notice early on that date. Set include_archived to true to see them, along with notices archived earlier.`;
  const about = (r: any) => r.notes.filter((n: string) => /archive dates? ha/.test(n));
  for (const db of [act, originDown(act).db]) {
    for (const [args, total, hidden] of [
      [{keywords: "roof"}, 2, 2], [{keywords: "roof", include_past_deadlines: true}, 2, 3], [{keywords: "roof", notice_types: ["Award Notice"]}, 0, 1],
      [{solicitation_number: "PAVE-1"}, 0, 1], [{}, 2, 3], [{naics_codes: ["238160"]}, 1, 0], [{keywords: "roof", include_archived: true}, 5, 0],
    ] as [Row, number, number][]) {
      const search: any = await searchOpportunities(db, args, NOW, hist);
      const summary: any = await summarizeOpportunities(db, {...args, group_by: "naics"}, NOW, hist);
      for (const r of [search, summary]) {
        assert.equal(r.total_matches, total, JSON.stringify(args));
        assert.deepEqual(about(r), hidden ? [note(hidden)] : [], JSON.stringify(args));
      }
      assert.equal(summary.distinct_values, summary.groups.length, "hidden notices add no group");
    }
    // The award notice hidden is not counted among the matches that take no responses.
    assert.ok(!(await searchOpportunities(db, {keywords: "roof"}, NOW, hist) as any).notes.some((n: string) => /take no responses/.test(n)));
  }
  boxHealth.downUntil = 0;
});

test("4. a vendor count stopped at 1,000 says so in notes", async () => {
  const {raw, db} = open("entity-schema.sql");
  raw.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES ('entities','e.zip','2026-12-01','https://sam.gov','2026-12-01T00:00:00Z',1,'sha',1,1)").run();
  const add = raw.prepare("INSERT INTO entities (entity_id,uei,legal_business_name,registration_status,state) VALUES (?,?,?,'Active',?)");
  for (let i = 0; i < TOTAL_RECORDS_CAP + 2; i++) add.run(`e${i}`, `UEI${String(i).padStart(9, "0")}`, `Firm ${i}`, i < TOTAL_RECORDS_CAP ? "TX" : "VA");
  const capNote = "totalRecords stops at 1,000: more registrations may match, and pages past 1,000 still return them. Narrow the filters for an exact count.";
  const capped: any = await searchEntities(db, {}, NOW);
  assert.deepEqual([capped.totalRecords, capped.totalRecordsCapped, capped.totalRecordsNote], [TOTAL_RECORDS_CAP, true, TOTAL_RECORDS_NOTE]);
  assert.equal(capped.notes.filter((n: string) => n === capNote).length, 1);
  const exact: any = await searchEntities(db, {state_code: "TX"}, NOW);
  assert.equal(exact.totalRecords, TOTAL_RECORDS_CAP);
  assert.ok(!exact.notes.includes(capNote), "exactly 1,000 is an exact count");
});

test("5. an exclusion whose name differs by its company suffix is described so, listed and counted as before", async () => {
  const {raw, db} = open("entity-schema.sql");
  raw.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES ('exclusions','x.zip','2026-12-29','https://sam.gov','2026-12-29T00:00:00Z',1,'sha',1,1)").run();
  const add = raw.prepare("INSERT INTO exclusions (exclusion_id, name, first_name, last_name, record_status, classification) VALUES (?,?,?,?,'Active',?)");
  add.run("1", "2M Solutions, Inc.", null, null, "Firm");
  add.run("2", "22M Solutions Group", null, null, "Firm");
  add.run("3", "Robert Jones", "Robert", "Jones", "Individual");
  const ask = async (entity_name: string): Promise<any> => searchExclusions(db, {entity_name}, NOW);
  const counts = (r: any) => [r.totalRecords, r.partialWordMatches, r.crossReferenceMatches, r.listedRecords];
  const suffix = (s: string) => `1 record whose name has every word except the company suffix ${s} (partialWordMatches; matchedOn "partialWord": a different suffix, the same one written another way, or none)`;
  const letters = '1 record whose name matches only partly (partialWordMatches; matchedOn "partialWord": the letters inside a longer word or run together)';
  for (const [name, shown] of [["2M Solutions, LLC", '"LLC"'], ["2M Solutions L.L.C.", '"L.L.C."'], ["2M Solutions Co., Ltd.", '"Co." or "Ltd."']]) {
    const r = await ask(name);
    // SAM.gov's own exclusion name search counts 0 here: the count stays its count.
    assert.deepEqual(counts(r), [0, 2, 0, 2], name);
    assert.deepEqual(r.excludedEntity.map((e: any) => e.matchedOn), ["partialWord", "partialWord"]);
    assert.ok(r.notes[0].includes(`${suffix(shown)}, and ${letters}. listedRecords is all 2;`), r.notes[0]);
  }
  const bare = await ask("2M Solutions");
  assert.deepEqual(counts(bare), [1, 1, 0, 2]);
  assert.ok(bare.notes[0].includes(letters) && !/company suffix/.test(bare.notes[0]));
  const person = await ask("Robert Jones");
  assert.deepEqual([counts(person), person.excludedEntity[0].matchedOn, person.notes[0]], [[1, 0, 0, 1], "name",
    'totalRecords counts the 1 record whose own name has every word of "Robert Jones" as a whole word, in any order (as SAM.gov\'s exclusion name search counts). Each record is marked matchedOn "name".']);
  raw.close();
});
