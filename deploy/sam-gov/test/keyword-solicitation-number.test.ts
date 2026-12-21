// Round 13 (December 2026) silent errors. A solicitation number typed as keywords ("N6264927R0010",
// an open Navy solicitation; "N6247027C0001", Ferrovial's $39.9M award notice) answered "No active
// notices matched" because keywords search only titles and descriptions; the Explorer and saved alerts
// already read such a token as a solicitation number too. And set-aside code NONE was flagged only for
// dates before 2025-05-31, though most notices with no set-aside still leave the code blank after it
// (solicitations posted November 1 to December 20, 2026: 7,601 blank vs 822 NONE).
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {searchOpportunities, summarizeOpportunities, type Database} from "../src/tools.ts";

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
  const active = act.raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, department, posted_date, posted_at, response_deadline, response_deadline_utc, archive_date, set_aside_code, award_number, awardee, is_latest, description, row_hash)
    VALUES (?, ?, ?, ?, 'DEPT OF DEFENSE', ?, ?, ?, ?, '2027-01-23', ?, ?, ?, 1, ?, ?)`);
  active.run("a".repeat(32), "N6264927R0010", "USNS WASHINGTON CHAMBERS (T-AKE 11) MTA A0003", "Solicitation", "2026-12-17", "2026-12-17 20:30:01",
    "2027-01-08T10:00:00+08:00", "2027-01-08T02:00:00Z", null, null, null, "Maintenance availability.", "ha");
  active.run("b".repeat(32), "N6247027C0001", "P1012 Munitions Storage Area Expansion in Moron, Spain", "Award Notice", "2026-12-18", "2026-12-18 09:00:00",
    null, null, null, "N6247027C0001", "FERROVIAL CONSTRUCCION SA", "Award notice.", "hb");
  active.run("c".repeat(32), "W912DY-26-R-0001", "Base operations support", "Solicitation", "2026-12-10", "2026-12-10 09:00:00",
    "2027-01-15T17:00:00-05:00", "2027-01-15T22:00:00Z", "NONE", null, null, "No set-aside.", "hc");
  hist.raw.prepare(`INSERT INTO archived_opportunities (notice_id, solicitation_number, title, notice_type, department, posted_date, posted_at, archived_on, is_latest, source_file, description, row_hash)
    VALUES (?, ?, ?, 'Sources Sought', 'DEPT OF DEFENSE', '2025-03-01', '2025-03-01 10:00:00', '2025-04-01', 1, 'FY25.csv', 'Market research.', 'hd')`).run("d".repeat(32), "FA8105-25-SS-0007", "Hangar repair market research");
  return {act: act.db, hist: hist.db};
}

const has = (notes: string[], re: RegExp) => notes.some(n => re.test(n));

test("a solicitation number given as keywords finds the notices filed under it", async () => {
  const {act, hist} = fixture();
  const open: any = await searchOpportunities(act, {keywords: "N6264927R0010"}, NOW, hist);
  assert.equal(open.total_matches, 1, JSON.stringify(open.notes));
  assert.equal(open.results[0].solicitation_number, "N6264927R0010");
  assert.ok(has(open.notes, /read as a solicitation number/), JSON.stringify(open.notes));
  assert.ok(!has(open.notes, /No active notices matched/));

  const award: any = await searchOpportunities(act, {keywords: "n6247027c0001", include_archived: true, sort: "relevance"}, NOW, hist);
  assert.equal(award.total_matches, 1, JSON.stringify(award.notes));
  assert.equal(award.results[0].award.awardee, "FERROVIAL CONSTRUCCION SA");

  const archived: any = await searchOpportunities(act, {keywords: "FA8105-25-SS-0007", include_archived: true}, NOW, hist);
  assert.equal(archived.archived_matches, 1, JSON.stringify(archived.notes));

  const counted: any = await summarizeOpportunities(act, {group_by: "notice_type", keywords: "N6264927R0010"}, NOW, hist);
  assert.equal(counted.total_matches, 1, JSON.stringify(counted.notes));
  assert.ok(has(counted.notes, /read as a solicitation number/));
});

test("a number-like keyword that is no solicitation number says what keywords cannot search", async () => {
  const {act, hist} = fixture();
  const none: any = await searchOpportunities(act, {keywords: "FA850526C0042"}, NOW, hist);
  assert.equal(none.total_matches, 0);
  assert.ok(has(none.notes, /not solicitation or award \(contract\) numbers/), JSON.stringify(none.notes));
  // A keyword that is found in titles or descriptions is left alone, and plain words are not probed.
  const words: any = await searchOpportunities(act, {keywords: "hangar"}, NOW, hist);
  assert.ok(!has(words.notes, /solicitation or award/));
  const title: any = await searchOpportunities(act, {keywords: "P1012"}, NOW, hist);
  assert.equal(title.total_matches, 1);
  assert.ok(!has(title.notes, /read as a solicitation number/));
});

test("set-aside code NONE is flagged after 2025-05-31 too: most notices with no set-aside leave it blank", async () => {
  const {act, hist} = fixture();
  const recent: any = await searchOpportunities(act, {set_aside_codes: ["NONE"], posted_from: "2026-11-01"}, NOW, hist);
  assert.equal(recent.total_matches, 1);
  assert.ok(has(recent.notes, /leave the code blank/), JSON.stringify(recent.notes));
  const counted: any = await summarizeOpportunities(act, {group_by: "notice_type", set_aside_codes: ["NONE"], include_archived: true, posted_from: "2025-06-01"}, NOW, hist);
  assert.ok(has(counted.notes, /leave the code blank/), JSON.stringify(counted.notes));
  const sba: any = await searchOpportunities(act, {set_aside_codes: ["SBA"], posted_from: "2026-11-01"}, NOW, hist);
  assert.ok(!has(sba.notes, /code NONE/));
});
