// December 27, 2026: agency text SAM.gov does not use as an official name ("DLA Aviation", "Bureau of Prisons")
// read every archived notice with LIKE, about half a second of one core for each search. One caller working down a
// list of agencies filled the archive's lane and 95 searches ran past the 10-second limit. The text is now matched
// against the archive's list of names first; the rows must be the same ones LIKE finds.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {handleExplorerApi} from "../src/explorer-api.ts";
import {agencyPredicate, exactArchivedAgency, searchOpportunities, summarizeOpportunities, type Database} from "../src/tools.ts";

function sqliteDb(schemaFile: string, seen?: string[]): {raw: DatabaseSync; db: Database} {
  const raw = new DatabaseSync(":memory:");
  raw.exec(readFileSync(new URL(`../${schemaFile}`, import.meta.url), "utf8"));
  const db: Database = {
    prepare(sql: string) {
      return {bind(...params: unknown[]) {
        return {async all<T = Record<string, unknown>>() { seen?.push(sql); return {results: raw.prepare(sql).all(...(params as any[])) as T[]}; }};
      }};
    },
    async batch(statements) { return Promise.all(statements.map(s => s.all())); },
  };
  return {raw, db};
}

const NOW = new Date("2026-12-28T12:00:00Z");
type Name = [string | null, string | null, string | null, string | null];
const NAMES: Name[] = [
  ["DEPT OF DEFENSE", "DEFENSE LOGISTICS AGENCY", "DLA  AVIATION AT OGDEN, UT", "UT"],
  ["DEPT OF DEFENSE", "DEFENSE LOGISTICS AGENCY", "DLA AVIATION", "VA"],
  ["DEPT OF DEFENSE", "DEFENSE LOGISTICS AGENCY", "DLA MARITIME", "PA"],
  ["DEPT OF DEFENSE", "DEPT OF THE NAVY", "NAVSUP FLT LOG CTR NORFOLK", "VA"],
  ["DEPT OF DEFENSE", "DEPT OF THE NAVY", "NAVSUP FLT LOG CTR NORFOLK", "CA"],
  ["JUSTICE, DEPARTMENT OF", "FEDERAL PRISON SYSTEM / BUREAU OF PRISONS", "FCI BUTNER", "NC"],
  ["PEACE CORPS", "PEACE CORPS", null, "DC"],
  ["PEACE CORPS", "PEACE CORPS", "OFFICE OF ACQUISITIONS", "DC"],
  ["SMALL AGENCY", null, "NO SUB OFFICE", "MD"],
  ["SMALL AGENCY", "SMALL SUB", "ANOTHER", "MD"],
  ["INTERIOR, DEPARTMENT OF THE", "100%_REAL BUREAU", "Office of 100% Things", "CO"],
];

function fixture() {
  const sql: string[] = [];
  const act = sqliteDb("schema.sql");
  const hist = sqliteDb("history-schema.sql", sql);
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(JSON.stringify("2026-12-28T06:00:00Z"), JSON.stringify("2026-12-28"));
  hist.raw.prepare("INSERT OR REPLACE INTO history_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(JSON.stringify(`exact-${Math.random()}`), JSON.stringify("2026-12-28"));
  NAMES.forEach(([department, sub, office, state], i) => {
    for (const latest of [1, 0]) {
      const id = `${i}${latest}`.padStart(32, "a");
      hist.raw.prepare(`INSERT INTO archived_opportunities (notice_id, solicitation_number, title, notice_type, department, sub_tier, office, office_state, posted_date, posted_at, archived_on, is_latest, source_file, description, row_hash)
        VALUES (?, ?, 'T', 'Solicitation', ?, ?, ?, ?, ?, ?, '2026-06-01', ?, 'FY.csv', 'widget', ?)`).run(id, `S-${id}`, department, sub, office, state, `2025-01-1${i}`, `2025-01-1${i} 10:00:00`, latest, id);
    }
  });
  return {act: act.db, hist, sql};
}

const TEXTS = ["DLA Aviation", "dla  aviation", "DLA Aviation at Ogden, UT", "NAVSUP FLT LOG CTR NORFOLK, VA", "Bureau of Prisons", "Peace Corps",
  "Office of Acquisitions", "100%", "100%_REAL", "FCI", "Norfolk", "prison", "a", "FCI BUTNER, VA", "Justice Prison", "No Sub Office"];

test("exact archived names find the same notices as the LIKE form", () => {
  const {hist} = fixture();
  const triples = hist.raw.prepare("SELECT DISTINCT department, sub_tier, office FROM archived_opportunities WHERE is_latest = 1").all().map((r: any) => [r.department, r.sub_tier, r.office] as [string | null, string | null, string | null]);
  const ids = (p: {sql: string; params: unknown[]}) => hist.raw.prepare(`SELECT notice_id FROM archived_opportunities o WHERE o.is_latest = 1 AND ${p.sql} ORDER BY 1`).all(...(p.params as any[])).map((r: any) => r.notice_id);
  for (const text of TEXTS) {
    const exact = exactArchivedAgency(text, triples);
    assert.ok(exact, text);
    assert.deepEqual(ids(exact), ids(agencyPredicate(text)), text);
  }
  assert.equal(exactArchivedAgency("VA", triples), undefined); // already seeks an index
  // A whole department needs only its name; a notice without a sub-tier is found through its department.
  assert.equal(exactArchivedAgency("Peace Corps", triples)?.sql, "o.department IN (?)");
  assert.equal(exactArchivedAgency("Butner", [["X", null, "FCI BUTNER"], ["X", "Y", "Z"]])?.index, "arch_dept_posted");
  assert.equal(exactArchivedAgency("Nowhere Office", triples)?.sql, "1 = 0");
  // Too many names keep the LIKE form.
  assert.equal(exactArchivedAgency("depot", Array.from({length: 300}, (_, i) => ["X", "Y", i === 0 ? "OTHER" : `DEPOT ${i}`] as [string, string, string])), undefined);
});

test("archived agency searches, keyword searches and counts seek the names instead of scanning with LIKE", async () => {
  const {act, hist, sql} = fixture();
  const r: any = await searchOpportunities(act, {include_archived: true, agency: "DLA Aviation"}, NOW, hist.db);
  assert.equal(r.archived_matches, 2);
  assert.deepEqual(r.results.map((x: any) => x.office_state ?? x.office).length, 2);
  const paged: any = await searchOpportunities(act, {include_archived: true, agency: "DLA Aviation", offset: 1, limit: 1, sort: "newest"}, NOW, hist.db);
  assert.equal(paged.results[0].notice_id, "00".padStart(32, "a").replace(/00$/, "01"));
  const kw: any = await searchOpportunities(act, {include_archived: true, agency: "Peace Corps", keywords: "widget"}, NOW, hist.db);
  assert.equal(kw.archived_matches, 2);
  const due: any = await searchOpportunities(act, {include_archived: true, agency: "Bureau of Prisons", deadline_from: "2020-01-01"}, NOW, hist.db);
  assert.equal(due.archived_matches, 0);
  const sum: any = await summarizeOpportunities(act, {include_archived: true, agency: "DLA Aviation", group_by: "office"}, NOW, hist.db);
  assert.equal(sum.archived_matches, 2);
  assert.ok(sql.some(q => q.includes("arch_subtier_posted") && q.includes("o.sub_tier IN")));
  assert.ok(!sql.some(q => /LIKE \?/.test(q) && /is_latest = 1/.test(q)), "no LIKE scan of the archive");
  // Earlier versions are not in the name list, so they are still matched as text.
  const all: any = await searchOpportunities(act, {include_archived: true, agency: "DLA Aviation", include_earlier_versions: true}, NOW, hist.db);
  assert.equal(all.archived_matches, 4);
});

test("SAM Explorer seeks the archived names too, with the same totals", async () => {
  const {act, hist, sql} = fixture();
  const get = async (path: string): Promise<any> => {
    const url = new URL(`https://sam.1102tools.com/api/explorer/${path}`);
    const res = await handleExplorerApi(new Request(url), url, act, [hist.db], null, "test");
    assert.equal(res.status, 200, path);
    return path.startsWith("export") ? res.text() : res.json();
  };
  assert.equal((await get("search?agency=DLA+Aviation&scope=archived")).total_matches, 2);
  assert.equal((await get("overview?agency=DLA+Aviation&scope=archived&naics_codes=541512")).archived_matches ?? 0, 0);
  assert.equal((await get("export.csv?agency=Bureau+of+Prisons&scope=archived")).trim().split("\r\n").length, 2);
  assert.ok(sql.some(q => q.includes("INDEXED BY arch_subtier_posted") && q.includes("o.sub_tier IN")));
  assert.ok(!sql.some(q => /LIKE \?/.test(q)), "no LIKE scan of the archive");
});
