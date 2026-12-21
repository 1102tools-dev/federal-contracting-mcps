// Round 15 (December 2026).
// 1. Silent error added by 1.3.44: a bare one-letter, one-digit keyword was also searched as its split
//    spelling, and the split phrase matches paragraph and clause numbering. Over the 6-year archive "B2"
//    went from 1,047 notices to 16,945 (hosted: 10,661 latest versions vs 678 for "B2" quoted), almost all
//    "(b)(2)" citations and "2.2. B" outlines; "E2" 1,516 -> 8,265 ("(e)(2)"), "5G" picked up "5 g"
//    quantities and "5.g." outlines, "M4" "M.4". Codes whose letter or number part is longer (C130, F35,
//    COVID19, MQ9) are 96-100% the hyphenated code and keep both spellings.
// 2. A hyphenated word typed as a keyword ("sub-contractor") is indexed as two words, so it missed the
//    joined spelling: "sub-contractor" 6,826 archived notices vs "subcontractor" 129,443; "re-compete" 952
//    vs "recompete" 2,050; "on-site" missed 10,351 "onsite" notices. It now also matches the joined word.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {ftsQuery, searchOpportunities, type Database} from "../src/tools.ts";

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
  active.run("a".repeat(32), "FA481427Q0001", "B2 bomber hangar door repair", "Door work.", "ha");
  active.run("b".repeat(32), "36C25627Q0300", "Custodial services", "Offerors must meet FAR 52.204-7(b)(2) before award.", "hb");
  active.run("c".repeat(32), "W912DY27R0002", "Paging system", "Section 2.2. B 2 speakers per room.", "hc");
  active.run("d".repeat(32), "N0018927R0004", "Subcontractor management support", "Oversight of subcontractor plans.", "hd");
  active.run("e".repeat(32), "N0018927R0005", "Sub-contractor reporting tool", "eSRS support.", "he");
  active.run("f".repeat(32), "FA850927R0003", "Recompete of base operations", "Follow-on.", "hf");
  return {act: act.db, hist: hist.db};
}

test("a bare one-letter, one-digit code does not match (b)(2)-style paragraph numbering", async () => {
  const {act, hist} = fixture();
  const b2: any = await searchOpportunities(act, {keywords: "B2"}, NOW, hist);
  assert.deepEqual(b2.results.map((r: any) => r.solicitation_number), ["FA481427Q0001"], "B2 finds the B2 notice only, not (b)(2) or '2.2. B 2'");
  assert.equal(ftsQuery("B2"), '"B2"');
  assert.equal(ftsQuery("E2"), '"E2"');
  assert.equal(ftsQuery("5G"), '"5G"');
  assert.equal(ftsQuery("3D"), '"3D"');
  assert.equal(ftsQuery("H1B"), '"H1B"', "any one-letter/one-digit pair blocks the split");
  // Longer parts keep both spellings (96-100% of the split matches are the hyphenated code).
  assert.ok(ftsQuery("C130")!.startsWith('("C130" OR "C 130" OR '));
  assert.ok(ftsQuery("MQ9")!.startsWith('("MQ9" OR "MQ 9" OR '));
  assert.equal(ftsQuery("COVID19"), '("COVID19" OR "COVID 19")');
  // A hyphenated short code still also matches its joined spelling, which is precise.
  assert.equal(ftsQuery("B-2"), '("B 2" OR "B2")');
});

test("a hyphenated word also matches its joined spelling", async () => {
  const {act, hist} = fixture();
  const sub: any = await searchOpportunities(act, {keywords: "sub-contractor"}, NOW, hist);
  assert.deepEqual(sub.results.map((r: any) => r.solicitation_number).sort(), ["N0018927R0004", "N0018927R0005"]);
  const rec: any = await searchOpportunities(act, {keywords: "re-compete base"}, NOW, hist);
  assert.equal(rec.total_matches, 1);
  assert.equal(ftsQuery("on-site"), '("on site" OR "onsite")');
  assert.equal(ftsQuery("non-personal services"), '("non personal" OR "nonpersonal") AND "services"');
  assert.equal(ftsQuery("follow-on,"), '("follow on" OR "followon")', "trailing punctuation is ignored");
  assert.equal(ftsQuery('"sub-contractor"'), '"sub contractor"', "quoted phrases stay exact");
  assert.equal(ftsQuery("x-ray"), '"x ray"', "a one-letter part is not joined");
  assert.equal(ftsQuery("A&E"), '"A E"', "ampersand codes are not joined");
  assert.equal(ftsQuery("QA/QC"), '"QA QC"', "only hyphens join words");
  assert.equal(ftsQuery("sub-contractor", {prefixDigitTokens: true}), '("sub contractor" OR "subcontractor")', "Explorer form, no prefix without a digit");
});
