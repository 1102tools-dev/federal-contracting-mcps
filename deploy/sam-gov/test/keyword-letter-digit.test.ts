// Round 14 (December 2026) silent error. The keyword index splits words at punctuation only, so a code
// written with or without its hyphen is a different word: "C130" matched 214 notices while "C-130" matched
// 1,497 (7 vs 63 active), "F35" 3 vs "F-35" 8, and "COVID19" answered "No active notices matched" while
// "COVID-19" had 9. Neither answer said the other spelling exists. Keywords now match both spellings.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {ftsQuery, searchOpportunities, summarizeOpportunities, type Database} from "../src/tools.ts";

function sqliteDb(schemaFile: string): {raw: DatabaseSync; db: Database} {
  const raw = new DatabaseSync(":memory:");
  raw.exec(readFileSync(new URL(`../${schemaFile}`, import.meta.url), "utf8"));
  const db: Database = {
    prepare(sql: string) {
      return {bind(...params: unknown[]) {
        return {async all<T = Record<string, unknown>>() { return {results: raw.prepare(sql).all(...(params as any[])) as T[]}; }};
      }};
    },
    async batch(statements) { return Promise.all(statements.map(s => s.all())); },
  };
  return {raw, db};
}

const NOW = new Date("2026-12-21T12:00:00Z");

function fixture() {
  const act = sqliteDb("schema.sql");
  const hist = sqliteDb("history-schema.sql");
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(JSON.stringify("2026-12-21T06:00:00Z"), JSON.stringify("2026-12-21"));
  hist.raw.prepare("INSERT OR REPLACE INTO history_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?), ('retention_cutoff_posted_date', ?), ('retention_window', ?)").run(
    JSON.stringify("2026-12-21T06:21:00Z"), JSON.stringify("2026-12-21"), JSON.stringify("2020-12-21"), JSON.stringify("6 years rolling"));
  const active = act.raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, department, posted_date, posted_at, response_deadline, response_deadline_utc, archive_date, is_latest, description, row_hash)
    VALUES (?, ?, ?, 'Solicitation', 'DEPT OF DEFENSE', '2026-12-15', '2026-12-15 09:00:00', '2027-01-15T17:00:00-05:00', '2027-01-15T22:00:00Z', '2027-01-30', 1, ?, ?)`);
  active.run("a".repeat(32), "SPE4A527Q0140", "KEY,MACHINE, AIRCRAFT, HERCULES C-130", "Spare part.", "ha");
  active.run("b".repeat(32), "FA850927R0001", "C130 propeller overhaul", "Depot work.", "hb");
  active.run("c".repeat(32), "W912BV27RA001", "F35 3-Bay Hangar Construction", "Hangar.", "hc");
  active.run("d".repeat(32), "FA248627RB00X", "Fifth Generation Datalinks", "Support for F-35A and F-22 aircraft.", "hd");
  active.run("e".repeat(32), "75D30127Q0001", "Pandemic response support", "COVID-19 testing supplies.", "he");
  active.run("f".repeat(32), "36C25627Q0238", "Window glass replacement", "Clinic open 8 a.m. to 4 p.m.", "hf");
  hist.raw.prepare(`INSERT INTO archived_opportunities (notice_id, solicitation_number, title, notice_type, department, posted_date, posted_at, archived_on, is_latest, source_file, description, row_hash)
    VALUES (?, ?, ?, 'Sources Sought', 'DEPT OF DEFENSE', '2025-03-01', '2025-03-01 10:00:00', '2025-04-01', 1, 'FY25.csv', ?, 'h1')`).run("1".repeat(32), "FA8105-25-SS-0007", "C-130 depot maintenance", "Market research.");
  return {act: act.db, hist: hist.db};
}

test("a code typed without its hyphen also finds the hyphenated spelling, and the reverse", async () => {
  const {act, hist} = fixture();
  const c130: any = await searchOpportunities(act, {keywords: "C130"}, NOW, hist);
  assert.deepEqual(c130.results.map((r: any) => r.solicitation_number).sort(), ["FA850927R0001", "SPE4A527Q0140"], JSON.stringify(c130.notes));
  const c130dash: any = await searchOpportunities(act, {keywords: "C-130"}, NOW, hist);
  assert.equal(c130dash.total_matches, 2, "C-130 also finds C130");

  const covid: any = await searchOpportunities(act, {keywords: "COVID19"}, NOW, hist);
  assert.equal(covid.total_matches, 1, JSON.stringify(covid.notes));
  assert.equal(covid.results[0].solicitation_number, "75D30127Q0001");
  assert.ok(!covid.notes.some((n: string) => /solicitation number/.test(n)), "a found topic word gets no solicitation-number note");

  const f35: any = await searchOpportunities(act, {keywords: "F35 hangar"}, NOW, hist);
  assert.equal(f35.total_matches, 1, "the other words still all have to match");

  const archived: any = await summarizeOpportunities(act, {keywords: "C130", group_by: "notice_type", include_archived: true}, NOW, hist);
  assert.equal(archived.total_matches, 3, JSON.stringify(archived));
});

test("letter-digit spellings: what is and is not expanded", () => {
  // Designators also match one variant letter (wave 4b), listed after the two spellings.
  assert.ok(ftsQuery("C130")!.startsWith('("C130" OR "C 130" OR "C130a"'));
  assert.ok(ftsQuery("C-130")!.startsWith('("C 130" OR "C130" OR "C 130a"'));
  assert.ok(/^\("F35" OR "F 35" OR .*"F 35z"\) AND "radar"$/.test(ftsQuery("F35 radar")!));
  assert.equal(ftsQuery('"F-35" radar'), '"F 35" "radar"', "quoted phrases stay exact");
  assert.equal(ftsQuery("541512"), '"541512"', "numbers alone are not split");
  assert.equal(ftsQuery("1=1"), '"1 1"', "digits on both sides of a symbol are not joined");
  assert.equal(ftsQuery("8A"), '"8A"', "no split that leaves the English word a or i (8 a.m.)");
  assert.equal(ftsQuery("F-35", {prefixDigitTokens: true}), ftsQuery("F-35"), "the Explorer lists the variant letters too, no prefix");
  assert.equal(ftsQuery("W912DY-26", {prefixDigitTokens: true}), '("W912DY 26"* OR "W912DY26"*)', "other digit codes keep the Explorer's prefix");
  assert.equal(ftsQuery("2024", {prefixDigitTokens: true}), '"2024"');
});

test("8A typed as a keyword does not start matching 8 a.m.", async () => {
  const {act, hist} = fixture();
  const res: any = await searchOpportunities(act, {keywords: "8A"}, NOW, hist);
  assert.equal(res.total_matches, 0);
});
