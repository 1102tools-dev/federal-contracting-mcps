// Round 12 (December 2026) silent errors in archive answers: a posted-date range reaching back past the
// 6-year archive's start, the set-aside code NONE (used only since 2025-05-31), and notice types SAM.gov
// no longer posts all answered small or zero counts with no word that the rest exists.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {searchOpportunities, summarizeOpportunities, TOOLS, type Database} from "../src/tools.ts";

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
const CUTOFF = "2020-12-21";

function fixture() {
  const act = sqliteDb("schema.sql");
  const hist = sqliteDb("history-schema.sql");
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(JSON.stringify("2026-12-21T06:00:00Z"), JSON.stringify("2026-12-21"));
  hist.raw.prepare("INSERT OR REPLACE INTO history_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?), ('retention_cutoff_posted_date', ?), ('earliest_posted_date', ?), ('latest_posted_date', ?), ('retention_window', ?)").run(
    JSON.stringify("2026-12-21T06:21:00Z"), JSON.stringify("2026-12-21"), JSON.stringify(CUTOFF), JSON.stringify("2020-02-04"), JSON.stringify("2026-12-19"), JSON.stringify("6 years rolling"));
  const rows: [string, string, string, string | null][] = [
    // id digit, posted_date, notice_type, set_aside_code
    ["1", "2020-12-28", "Justification", null],
    ["2", "2021-01-15", "Justification", null],
    ["3", "2023-03-01", "Solicitation", null],
    ["4", "2025-07-01", "Solicitation", "NONE"],
  ];
  for (const [d, posted, type, sa] of rows) {
    hist.raw.prepare(`INSERT INTO archived_opportunities (notice_id, solicitation_number, title, notice_type, department, posted_date, posted_at, archived_on, set_aside_code, is_latest, source_file, description, row_hash)
      VALUES (?, ?, ?, ?, 'DEPT OF DEFENSE', ?, ?, '2026-01-01', ?, 1, 'FY.csv', 'desc', ?)`).run(d.repeat(32), `SOL-${d}`, `T${d}`, type, posted, `${posted} 10:00:00`, sa, `h${d}`);
  }
  return {act: act.db, hist: hist.db};
}

const has = (notes: string[], re: RegExp) => notes.some(n => re.test(n));

test("a posted-date range reaching back before the archive's start says those dates are incomplete", async () => {
  const {act, hist} = fixture();
  const fy21: any = await summarizeOpportunities(act, {group_by: "posted_month", include_archived: true, notice_types: ["Justification"], posted_from: "2020-10-01", posted_to: "2021-09-30"}, NOW, hist);
  assert.equal(fy21.archived_matches, 2);
  assert.ok(has(fy21.notes, /posted on or after 2020-12-21/), JSON.stringify(fy21.notes));
  assert.ok(has(fy21.notes, /from 2020-10-01 before 2020-12-21/));

  const before: any = await searchOpportunities(act, {include_archived: true, posted_from: "2020-06-01", posted_to: "2020-11-30"}, NOW, hist);
  assert.ok(has(before.notes, /fall far short of what SAM\.gov posted/), JSON.stringify(before.notes));

  const onlyTo: any = await searchOpportunities(act, {include_archived: true, posted_to: "2020-11-30"}, NOW, hist);
  assert.ok(has(onlyTo.notes, /fall far short/));

  // Months shown reach the cutoff month with no posted_from: still flagged.
  const months: any = await summarizeOpportunities(act, {group_by: "posted_month", include_archived: true, top: 100}, NOW, hist);
  assert.ok(has(months.notes, /fall far short/), JSON.stringify(months.notes));

  // Inside the window: no such note.
  const inside: any = await summarizeOpportunities(act, {group_by: "notice_type", include_archived: true, posted_from: "2022-10-01", posted_to: "2023-09-30"}, NOW, hist);
  assert.ok(!has(inside.notes, /fall far short/), JSON.stringify(inside.notes));
  const recentMonths: any = await summarizeOpportunities(act, {group_by: "posted_month", include_archived: true, top: 2}, NOW, hist);
  assert.ok(!has(recentMonths.notes, /fall far short/), JSON.stringify(recentMonths.notes));
});

test("set-aside code NONE says SAM.gov only began using it on 2025-05-31", async () => {
  const {act, hist} = fixture();
  const old: any = await summarizeOpportunities(act, {group_by: "posted_month", include_archived: true, set_aside_codes: ["NONE"], posted_from: "2022-10-01", posted_to: "2025-09-30"}, NOW, hist);
  assert.equal(old.archived_matches, 1);
  assert.ok(has(old.notes, /began using it on 2025-05-31/), JSON.stringify(old.notes));
  const search: any = await searchOpportunities(act, {set_aside_codes: ["NONE"], include_archived: true}, NOW, hist);
  assert.ok(has(search.notes, /began using it on 2025-05-31/));
  // Round 13: after 2025-05-31 most notices with no set-aside still leave the code blank, so the note stays.
  const recent: any = await searchOpportunities(act, {set_aside_codes: ["NONE"], include_archived: true, posted_from: "2025-06-01"}, NOW, hist);
  assert.ok(has(recent.notes, /code NONE/));
  const sba: any = await searchOpportunities(act, {set_aside_codes: ["SBA"], include_archived: true}, NOW, hist);
  assert.ok(!has(sba.notes, /code NONE/));
});

test("notice types SAM.gov no longer posts point to the type it uses now", async () => {
  const {act, hist} = fixture();
  const ja: any = await summarizeOpportunities(act, {group_by: "posted_month", include_archived: true, notice_types: ["Justification and Approval (J&A)"]}, NOW, hist);
  assert.equal(ja.total_matches, 0);
  assert.ok(has(ja.notes, /stopped posting the type "Justification and Approval \(J&A\)"/), JSON.stringify(ja.notes));
  const both: any = await searchOpportunities(act, {include_archived: true, notice_types: ["Justification", "Justification and Approval (J&A)"]}, NOW, hist);
  assert.ok(!has(both.notes, /stopped posting/));

  const mod: any = await searchOpportunities(act, {include_archived: true, notice_types: ["Modification/Amendment/Cancel"], posted_from: "2025-01-01"}, NOW, hist);
  assert.equal(mod.total_matches, 0);
  assert.ok(has(mod.notes, /amendments and cancellations as new versions/), JSON.stringify(mod.notes));
  const activeOnly: any = await searchOpportunities(act, {notice_types: ["Modification/Amendment/Cancel"]}, NOW, hist);
  assert.ok(has(activeOnly.notes, /amendments and cancellations as new versions/));
});

test("summarize_opportunities description no longer promises 6 full fiscal years", () => {
  const tool = TOOLS.find(t => t.name === "summarize_opportunities")!;
  assert.ok(!/6 fiscal years/.test(tool.description));
  assert.match(tool.description, /oldest fiscal year in it is only partly covered/);
});
