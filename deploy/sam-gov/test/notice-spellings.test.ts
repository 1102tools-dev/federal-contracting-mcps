// Wave 4b (December 2026): notice keyword spellings. Suggest other spellings, never widen silently.
// 1. A solicitation number typed without its dashes ("N0024427Q0019") found nothing filed as "N00244-27-Q-0019".
// 2. "Department of War", the Department of Defense's secondary name since 2025, matched no agency.
// 3. Few or no keyword matches now name other spellings from a short reviewed list ("also try cybersecurity").
// 4. "C-130" missed "C-130J"/"C-130H" and "F-35" missed "F-35A"; "B52" matched "(b) 52.212-4" clause citations; the
//    Explorer's prefix form matched "U.S.C. 1792" for "C17" and gave C17 and C-17 different totals.
// 5. Agency text no notice has took 5-7 s over the archive to answer zero; it is answered without the scan.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import worker from "../src/index.ts";
import {resetAgencyNameMemo} from "../src/agency-suggest.ts";
import {keywordSuggestions, KEYWORD_VARIANTS} from "../src/keyword-variants.ts";
import {canonicalDepartment, expandAgencyTerms, searchOpportunities, solicitationNumberForms, summarizeOpportunities, type Database} from "../src/tools.ts";

const schema = readFileSync(new URL("../schema.sql", import.meta.url), "utf8");
const historySchema = readFileSync(new URL("../history-schema.sql", import.meta.url), "utf8");
const NOW = new Date("2026-12-21T12:00:00Z");
const id = (n: number) => n.toString(16).padStart(32, "0");

function wrap(raw: DatabaseSync, seen: string[] = []): Database {
  return {
    prepare(sql: string) {
      return {bind(...params: unknown[]) {
        return {async all<T = Record<string, unknown>>() {
          seen.push(sql);
          return {results: raw.prepare(sql).all(...(params as any[])) as T[]};
        }};
      }};
    },
    async batch(statements) { return Promise.all(statements.map(s => s.all())); },
  };
}

type Row = Record<string, unknown>;

function activeNotice(n: number, fields: Row = {}): Row {
  return {
    notice_id: id(n), solicitation_number: `SOL-${n}`, title: `Notice ${n}`, notice_type: "Solicitation",
    department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE AIR FORCE", office: "FA8501 AFSC PZIMA",
    posted_date: "2026-12-15", posted_at: "2026-12-15 09:00:00", response_deadline: "2027-01-15T17:00:00-05:00",
    response_deadline_utc: "2027-01-15T22:00:00Z", archive_date: "2027-01-30", is_latest: 1, description: "Routine work.",
    naics_code: "541512", row_hash: `h${n}`, ...fields,
  };
}

function archivedNotice(n: number, fields: Row = {}): Row {
  return {
    notice_id: id(1000 + n), solicitation_number: `ARCH-${n}`, title: `Archived ${n}`, notice_type: "Sources Sought",
    department: "DEPT OF DEFENSE", sub_tier: "DEPT OF THE AIR FORCE", office: "FA8501 AFSC PZIMA",
    posted_date: "2025-03-01", posted_at: "2025-03-01 10:00:00", archived_on: "2025-04-01", is_latest: 1,
    source_file: "FY25.csv", description: "Market research.", row_hash: `a${n}`, ...fields,
  };
}

function insert(raw: DatabaseSync, table: string, row: Row) {
  const cols = Object.keys(row);
  raw.prepare(`INSERT INTO ${table} (${cols.join(", ")}) VALUES (${cols.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
}

function fixture(active: Row[], archived: Row[] = [], seen: {act: string[]; hist: string[]} = {act: [], hist: []}) {
  resetAgencyNameMemo();
  const act = new DatabaseSync(":memory:");
  act.exec(schema);
  const hist = new DatabaseSync(":memory:");
  hist.exec(historySchema);
  act.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(JSON.stringify("2026-12-21T06:00:00Z"), JSON.stringify("2026-12-21"));
  hist.prepare("INSERT OR REPLACE INTO history_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?), ('retention_cutoff_posted_date', ?), ('retention_window', ?)").run(
    JSON.stringify("2026-12-21T06:21:00Z"), JSON.stringify("2026-12-21"), JSON.stringify("2020-12-21"), JSON.stringify("6 years rolling"));
  for (const r of active) insert(act, "opportunities", r);
  for (const r of archived) insert(hist, "archived_opportunities", r);
  return {act: wrap(act, seen.act), hist: wrap(hist, seen.hist), seen};
}

const has = (notes: string[], re: RegExp) => notes.some(n => re.test(n));
const sols = (res: any) => res.results.map((r: any) => r.solicitation_number).sort();

// ---------- 1. solicitation numbers with and without dashes ----------

test("a solicitation number typed without dashes finds the notice filed with them, and the reverse", async () => {
  const {act, hist} = fixture([
    activeNotice(1, {solicitation_number: "N00244-27-Q-0019", title: "Fleet logistics support"}),
    activeNotice(2, {solicitation_number: "W912DY26R0001", title: "Base operations"}),
  ], [archivedNotice(1, {solicitation_number: "FA8105-25-SS-0007", title: "Hangar repair market research"})]);
  const undashed: any = await searchOpportunities(act, {keywords: "N0024427Q0019"}, NOW, hist);
  assert.equal(undashed.total_matches, 1, JSON.stringify(undashed.notes));
  assert.equal(undashed.results[0].solicitation_number, "N00244-27-Q-0019");
  assert.ok(has(undashed.notes, /read as a solicitation number/));

  const dashed: any = await searchOpportunities(act, {keywords: "W912DY-26-R-0001"}, NOW, hist);
  assert.equal(dashed.total_matches, 1, JSON.stringify(dashed.notes));
  const explicit: any = await searchOpportunities(act, {solicitation_number: "n0024427q0019"}, NOW, hist);
  assert.equal(explicit.total_matches, 1);
  const archived: any = await searchOpportunities(act, {keywords: "FA810525SS0007", include_archived: true}, NOW, hist);
  assert.equal(archived.archived_matches, 1, JSON.stringify(archived.notes));
  const counted: any = await summarizeOpportunities(act, {group_by: "notice_type", keywords: "N0024427Q0019"}, NOW, hist);
  assert.equal(counted.total_matches, 1);
});

test("solicitation spellings: ordinary words and numbers keep their one spelling", () => {
  assert.deepEqual(solicitationNumberForms("N0024427Q0019"), ["N0024427Q0019", "N00244-27-Q-0019"]);
  assert.deepEqual(solicitationNumberForms("N00244-27-Q-0019"), ["N00244-27-Q-0019", "N0024427Q0019"]);
  assert.deepEqual(solicitationNumberForms("FA8105-25-SS-0007"), ["FA8105-25-SS-0007", "FA810525SS0007"]);
  assert.deepEqual(solicitationNumberForms("cybersecurity"), ["cybersecurity"]);
  assert.deepEqual(solicitationNumberForms("RFQ1234"), ["RFQ1234"]);
  assert.deepEqual(solicitationNumberForms("GS/07F.0123"), ["GS/07F.0123"]);
});

test("an ordinary keyword is not read as a solicitation number", async () => {
  const {act, hist} = fixture([activeNotice(1, {solicitation_number: "N00244-27-Q-0019", title: "Hangar door repair"})]);
  const res: any = await searchOpportunities(act, {keywords: "hangar"}, NOW, hist);
  assert.equal(res.total_matches, 1);
  assert.ok(!has(res.notes, /solicitation number/));
});

// ---------- 2. Department of War ----------

test("Department of War is read as the Department of Defense", async () => {
  for (const text of ["Department of War", "U.S. Department of War", "Dept. of War", "War, Department of", "War Department"]) {
    assert.deepEqual(expandAgencyTerms(text), ["DEPT OF DEFENSE"], text);
    assert.equal(canonicalDepartment(text), "DEPT OF DEFENSE", text);
  }
  assert.notDeepEqual(expandAgencyTerms("War Memorial Commission"), ["DEPT OF DEFENSE"]);
  const {act, hist} = fixture([activeNotice(1), activeNotice(2, {department: "VETERANS AFFAIRS, DEPARTMENT OF", sub_tier: "VETERANS AFFAIRS, DEPARTMENT OF", office: "246-NETWORK CONTRACT OFFICE 6"})]);
  const res: any = await searchOpportunities(act, {agency: "Department of War"}, NOW, hist);
  assert.equal(res.total_matches, 1, JSON.stringify(res.notes));
  assert.equal(res.results[0].department, "DEPT OF DEFENSE");
});

// ---------- 3. other-spelling suggestions ----------

test("the reviewed variant list is short and every entry has two or more spellings", () => {
  assert.ok(KEYWORD_VARIANTS.length >= 18 && KEYWORD_VARIANTS.length <= 25, String(KEYWORD_VARIANTS.length));
  for (const group of KEYWORD_VARIANTS) assert.ok(group.length >= 2, group.join());
  assert.deepEqual(keywordSuggestions("cyber security"), ["cybersecurity"]);
  assert.deepEqual(keywordSuggestions("Cybersecurity assessment"), ["cyber security assessment"]);
  assert.deepEqual(keywordSuggestions("A&E services"), ["architect-engineer services"]);
  assert.deepEqual(keywordSuggestions("A/E"), ["architect-engineer"]);
  assert.deepEqual(keywordSuggestions("architect-engineer"), ["A&E"]);
  assert.deepEqual(keywordSuggestions("O&M"), ["operations and maintenance"]);
  assert.deepEqual(keywordSuggestions("R&D"), ["research and development"]);
  assert.deepEqual(keywordSuggestions("defence logistics"), ["defense logistics"]);
  assert.deepEqual(keywordSuggestions("programme"), ["program"]);
  assert.deepEqual(keywordSuggestions('"health care" staffing'), ['"healthcare" staffing']);
  assert.deepEqual(keywordSuggestions("owner\u2019s representative"), ["owners representative"]);
  assert.deepEqual(keywordSuggestions("women's"), [], "women's is never widened to women-owned set-asides");
  assert.deepEqual(keywordSuggestions("janitorial"), []);
});

test("few matches name the other spelling with its count; totals and results are unchanged", async () => {
  const {act, hist} = fixture([
    activeNotice(1, {title: "Cyber security assessment"}),
    activeNotice(2, {title: "Cybersecurity support"}),
    activeNotice(3, {title: "Cybersecurity training"}),
    activeNotice(4, {title: "Cybersecurity audit", naics_code: "236220"}),
  ]);
  const res: any = await searchOpportunities(act, {keywords: "cyber security"}, NOW, hist);
  assert.equal(res.total_matches, 1);
  assert.deepEqual(res.results.map((r: any) => r.notice_id), [id(1)]);
  assert.ok(has(res.notes, /also try keywords "cybersecurity" \(3 active notices with the same filters\)/i), JSON.stringify(res.notes));

  const filtered: any = await searchOpportunities(act, {keywords: "cyber security", naics_codes: ["541512"]}, NOW, hist);
  assert.ok(has(filtered.notes, /"cybersecurity" \(2 active notices/), "the count keeps the other filters");

  const zero: any = await searchOpportunities(act, {keywords: "defence"}, NOW, hist);
  assert.equal(zero.total_matches, 0);
  assert.ok(!has(zero.notes, /also try/i), "a suggestion that finds nothing more is not shown");

  const summary: any = await summarizeOpportunities(act, {keywords: "cyber security", group_by: "naics"}, NOW, hist);
  assert.equal(summary.total_matches, 1);
  assert.ok(has(summary.notes, /"cybersecurity" \(3 active notices/), JSON.stringify(summary.notes));

  const archived: any = await searchOpportunities(act, {keywords: "cyber security", include_archived: true}, NOW, hist);
  assert.equal(archived.total_matches, 1);
  assert.ok(has(archived.notes, /also try keywords "cybersecurity"\./i), "over the archive the suggestion has no count");
});

test("many matches get no suggestion, and searches without list words are unchanged", async () => {
  const rows = Array.from({length: 12}, (_, i) => activeNotice(i + 1, {title: `Cybersecurity task ${i + 1}`}));
  const {act, hist} = fixture([...rows, activeNotice(50, {title: "Cyber security review"})]);
  const many: any = await searchOpportunities(act, {keywords: "cybersecurity"}, NOW, hist);
  assert.equal(many.total_matches, 12);
  assert.ok(!has(many.notes, /also try/i));
  const plain: any = await searchOpportunities(act, {keywords: "review"}, NOW, hist);
  assert.ok(!has(plain.notes, /also try/i));
});

// ---------- 4. aircraft-style designators ----------

test("a designator also matches one variant letter, not longer numbers or clause citations", async () => {
  const {act, hist} = fixture([
    activeNotice(1, {title: "C-130J propeller overhaul"}),
    activeNotice(2, {title: "C-130H depot work"}),
    activeNotice(3, {title: "C-130 wing parts"}),
    activeNotice(4, {title: "Records", description: "Subject to 18 U.S.C. 1301 and 41 U.S.C. 1792."}),
    activeNotice(5, {title: "F-35A sustainment"}),
    activeNotice(6, {title: "Custodial services", description: "(b) 52.212-4 Contract Terms and Conditions apply."}),
    activeNotice(7, {title: "B-52H bomber parts"}),
    activeNotice(8, {title: "B-52 hydraulic cooler"}),
    activeNotice(9, {title: "C-17 cargo loader", description: "Also see (c) 17 days."}),
  ]);
  const c130: any = await searchOpportunities(act, {keywords: "C-130"}, NOW, hist);
  assert.deepEqual(c130.results.map((r: any) => r.notice_id).sort(), [id(1), id(2), id(3)]);
  const c130joined: any = await searchOpportunities(act, {keywords: "C130"}, NOW, hist);
  assert.equal(c130joined.total_matches, 3);
  const f35: any = await searchOpportunities(act, {keywords: "F-35"}, NOW, hist);
  assert.deepEqual(f35.results.map((r: any) => r.notice_id), [id(5)]);
  const b52: any = await searchOpportunities(act, {keywords: "B52"}, NOW, hist);
  assert.deepEqual(b52.results.map((r: any) => r.notice_id).sort(), [id(7), id(8)], "no (b) 52.212-4 clause citation");
  const b52dash: any = await searchOpportunities(act, {keywords: "B-52"}, NOW, hist);
  assert.equal(b52dash.total_matches, 2);
  const c17: any = await searchOpportunities(act, {keywords: "C17"}, NOW, hist);
  assert.deepEqual(sols(c17), ["SOL-9"], "not U.S.C. 1792");
});

function explorerDb(rows: Row[]) {
  const raw = new DatabaseSync(":memory:");
  raw.exec(schema);
  for (const r of rows) insert(raw, "opportunities", r);
  const status = {file_date: "2026-12-21", loaded_at: "2026-12-21T06:20:00Z", notices: rows.length, source_url: "https://sam.gov/x", by_notice_type: {}};
  for (const [k, v] of Object.entries(status)) raw.prepare("INSERT INTO load_status (key, value) VALUES (?, ?)").run(k, JSON.stringify(v));
  return wrap(raw);
}
const envFor = (DB: any, HISTORY_DB?: any) => ({DB, ENTITY_DB: DB, HISTORY_DB, REQUEST_LIMITER: {limit: async () => ({success: true})}}) as any;
const explorer = async (env: any, path: string) => (await worker.fetch(new Request(`https://sam.1102tools.com/api/explorer/${path}`), env)).json() as Promise<any>;

test("Explorer: C17 and C-17 match the same notices, and no U.S.C. 17xx citation", async () => {
  resetAgencyNameMemo();
  const far = "2099-01-15";
  const env = envFor(explorerDb([
    activeNotice(1, {title: "C-17A landing gear", response_deadline: `${far}T17:00:00-05:00`, response_deadline_utc: `${far}T22:00:00Z`, archive_date: "2099-01-30"}),
    activeNotice(2, {title: "C17 cargo loader", response_deadline: `${far}T17:00:00-05:00`, response_deadline_utc: `${far}T22:00:00Z`, archive_date: "2099-01-30"}),
    activeNotice(3, {title: "Records", description: "Per 41 U.S.C. 1792.", response_deadline: `${far}T17:00:00-05:00`, response_deadline_utc: `${far}T22:00:00Z`, archive_date: "2099-01-30"}),
  ]));
  const joined = await explorer(env, "search?scope=active&keywords=C17");
  const dashed = await explorer(env, "search?scope=active&keywords=C-17");
  assert.deepEqual(joined.opportunities.map((o: any) => o.notice_id).sort(), [id(1), id(2)]);
  assert.deepEqual(dashed.opportunities.map((o: any) => o.notice_id).sort(), [id(1), id(2)]);
});

test("Explorer: a solicitation number without dashes finds the dashed one, and few matches suggest spellings", async () => {
  resetAgencyNameMemo();
  const far = "2099-01-15";
  const open = {response_deadline: `${far}T17:00:00-05:00`, response_deadline_utc: `${far}T22:00:00Z`, archive_date: "2099-01-30"};
  const env = envFor(explorerDb([
    activeNotice(1, {solicitation_number: "N00244-27-Q-0019", ...open}),
    activeNotice(2, {title: "Cyber security assessment", ...open}),
  ]));
  const sol = await explorer(env, "search?scope=active&keywords=N0024427Q0019");
  assert.deepEqual(sol.opportunities.map((o: any) => o.solicitation_number), ["N00244-27-Q-0019"]);
  const few = await explorer(env, "search?scope=active&keywords=cyber%20security");
  assert.equal(few.total_matches, 1);
  assert.deepEqual(few.keyword_suggestions, ["cybersecurity"]);
  assert.ok(few.notes.some((n: string) => /Also try "cybersecurity"/.test(n)), JSON.stringify(few.notes));
});

// ---------- 5. agency text no notice has ----------

test("agency text in no current or archived name answers zero without scanning notices", async () => {
  const seen = {act: [] as string[], hist: [] as string[]};
  const {act, hist} = fixture([activeNotice(1)], [archivedNotice(1, {office: "OLD HANGAR SUPPORT OFFICE"})], seen);
  const text = "Department of Silly Walks Regional Procurement Office";
  const res: any = await searchOpportunities(act, {agency: text, include_archived: true}, NOW, hist);
  assert.equal(res.total_matches, 0);
  assert.ok(has(res.notes, /No current SAM.gov department, sub-tier or office name comes close/), JSON.stringify(res.notes));
  const scans = [...seen.act, ...seen.hist].filter(sql => /LIKE|instr\(lower/.test(sql));
  assert.deepEqual(scans, [], "no notice was scanned for the agency text");

  // An office found only in the archive is still searched: the shortcut never changes a total.
  const old: any = await searchOpportunities(act, {agency: "Old Hangar Support Office", include_archived: true}, NOW, hist);
  assert.equal(old.archived_matches, 1, JSON.stringify(old.notes));
  const counted: any = await summarizeOpportunities(act, {agency: "Old Hangar Support Office", include_archived: true, group_by: "office"}, NOW, hist);
  assert.equal(counted.total_matches, 1);
  // Active-only: the archive's names are not read.
  seen.hist.length = 0;
  const live: any = await searchOpportunities(act, {agency: text}, NOW, hist);
  assert.equal(live.total_matches, 0);
  assert.deepEqual(seen.hist, []);
});

test("if an agency name list cannot be read, the search runs as before", async () => {
  const {act} = fixture([activeNotice(1)], [archivedNotice(1, {office: "OLD HANGAR SUPPORT OFFICE"})]);
  const broken: Database = {
    prepare() { return {bind() { return {async all() { throw new Error("origin down"); }}; }}; },
    async batch() { throw new Error("origin down"); },
  } as unknown as Database;
  await assert.rejects(searchOpportunities(act, {agency: "Old Hangar Support Office", include_archived: true}, NOW, broken));
});
