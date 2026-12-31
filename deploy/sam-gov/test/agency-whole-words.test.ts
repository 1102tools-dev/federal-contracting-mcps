// December 31, 2026: agency text was matched anywhere in a name, so "Labor" returned Air Force Research Laboratory (35
// notices, 5 of them Labor's) and "State" the UNITED STATES GOVERNMENT PUBLISHING OFFICE. Agency text now matches whole
// words, and everything a real name or abbreviation matched still does. Also here: a notice whose deadline is before
// its posted date is left out by default unless the year looks mistyped, and always with deadline_to.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {resetAgencyNameMemo} from "../src/agency-suggest.ts";
import {handleExplorerApi} from "../src/explorer-api.ts";
import {agencyListPredicate, agencyPredicate, exactArchivedAgency, searchOpportunities, summarizeOpportunities, type Database} from "../src/tools.ts";

const NOW = new Date("2026-12-31T12:00:00Z");
const DOD = "DEPT OF DEFENSE", ARMY = "DEPT OF THE ARMY", NAVY = "DEPT OF THE NAVY", USAF = "DEPT OF THE AIR FORCE";
const NAMES: [string, string | null, string | null][] = [
  ["LABOR, DEPARTMENT OF", "LABOR, DEPARTMENT OF", "DOL OFFICE"],
  [DOD, USAF, "AIR FORCE RESEARCH LABORATORY"],
  ["ENERGY, DEPARTMENT OF", "ENERGY, DEPARTMENT OF", "AMES LABORATORY - DOE CONTRACTOR"],
  ["STATE, DEPARTMENT OF", "STATE, DEPARTMENT OF", "AMERICAN EMBASSY ROME"],
  ["UNITED STATES GOVERNMENT PUBLISHING OFFICE", "UNITED STATES GOVERNMENT PUBLISHING OFFICE", "Customer Services"],
  [DOD, "US SPECIAL OPERATIONS COMMAND (USSOCOM)", "HQ USASOC"],
  [DOD, NAVY, "MSCHQ NORFOLK"],
  [DOD, NAVY, "NAVFACSYSCOM SOUTHEAST"],
  [DOD, NAVY, "NAVSEA HQ"],
  [DOD, ARMY, "W7M3 USPFO ACTIVITY GAANG 165"],
  [DOD, ARMY, "W075 ENDIST LOS ANGELES"],
  ["COMMERCE, DEPARTMENT OF", "NATIONAL OCEANIC AND ATMOSPHERIC ADMINISTRATION", "DEPT OF COMMERCE NOAA"],
  ["AGRICULTURE, DEPARTMENT OF", "FOREST SERVICE", "USDA-FS, CSA EAST 1"],
  ["AGRICULTURE, DEPARTMENT OF", "FOREST SERVICE", "USDA-FS, CSA EAST 12"],
  ["INTERIOR, DEPARTMENT OF THE", "US FISH AND WILDLIFE SERVICE", "FWS  GREAT PLAINS REGIONAL OFFICE"],
  [DOD, USAF, "FA8200  AFSC PZIMA"],
  ["COMMITTEE FOR PURCHASE FROM PEOPLE WHO ARE BLIND OR SEVERELY DISABLED", null, null],
];
const EXPECT: [string, number[]][] = [
  ["Labor", [0]], ["labor", [0]], ["Laboratory", [1, 2]], ["Research Lab", [1]], ["Lab", [1, 2]],
  ["State", [3]], ["United States", [4]], ["Customer Service", [4]],
  ["SOCOM", [5]], ["MSC", [6]], ["NAVFAC", [7]], ["NAVSEA", [8]], ["ANG", [9]], ["USACE", [10]], ["USPFO", [9]],
  ["National Oceanic and Atmospheric Admin", [11]], ["CSA EAST 1", [12]], ["CSA EAST 12", [13]],
  ["U.S. Fish & Wildlife Service", [14]], ["FWS Great Plains Region", [14]], ["Forest", [12, 13]],
  ["FA82", [15]], ["AFSC PZIM", [15]], ["Air Force", [1, 15]],
  ["Committee for Purchase from People Who Are Blind or Severely Disabled", [16]],
  ["Committee for Purchase from People Who Are Blind or Severely Disable", []],
  ["Blind or Severely", [16]], ["[Labor]", []], ["Labor*", []], ["???", []], ["*", []],
];

function fixture() {
  resetAgencyNameMemo();
  const raw = new DatabaseSync(":memory:");
  raw.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(JSON.stringify("2026-12-31T06:00:00Z"), JSON.stringify("2026-12-31"));
  const add = (n: number, [department, sub, office]: (typeof NAMES)[number], posted: string, deadline: string | null, type = "Solicitation") =>
    raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, department, sub_tier, office, posted_date, posted_at, response_deadline, response_deadline_utc, archive_date, is_latest, description, row_hash)
      VALUES (?, ?, 'T', ?, ?, ?, ?, ?, ?, ?, ?, '2027-06-01', 1, 'Work.', ?)`)
      .run(String(n).padStart(32, "0"), `S-${n}`, type, department, sub, office, posted, `${posted} 09:00:00`, deadline && `${deadline}T14:00:00-05:00`, deadline && `${deadline}T19:00:00Z`, `h${n}`);
  NAMES.forEach((name, n) => add(n, name, "2026-12-20", "2027-01-15"));
  const db: Database = {
    prepare(sql: string) {
      return {bind(...params: unknown[]) {
        return {async all<T = Record<string, unknown>>() {
          assert.ok(params.length <= 100, "D1 takes 100 parameters");
          for (const p of params) if (typeof p === "string" && /^[%*]/.test(p) && /LIKE|GLOB/.test(sql)) assert.ok(Buffer.byteLength(p) <= 50, `D1 refuses the pattern ${p}`);
          return {results: raw.prepare(sql).all(...(params as any[])) as T[]};
        }};
      }};
    },
    async batch(statements) { return Promise.all(statements.map(s => s.all())); },
  };
  return {raw, db, add};
}
const found = (result: any) => result.results.map((r: any) => Number(r.solicitation_number.slice(2))).sort((a: number, b: number) => a - b);

test("agency text matches whole words, in search, counts, the archive's names and the Explorer", async () => {
  const {raw, db} = fixture();
  for (const [agency, want] of EXPECT) {
    assert.deepEqual(found(await searchOpportunities(db, {agency, limit: 50}, NOW)), want, agency);
    const summary: any = await summarizeOpportunities(db, {agency, group_by: "agency"}, NOW);
    assert.equal(summary.total_matches, want.length, `${agency} counted`);
    const rows = (p: {sql: string; params: unknown[]}) => raw.prepare(`SELECT solicitation_number AS s FROM opportunities o WHERE ${p.sql}`).all(...(p.params as any[])).map((r: any) => Number(r.s.slice(2))).sort((a, b) => a - b);
    assert.deepEqual(rows(agencyPredicate(agency)), want, `${agency} predicate`);
    assert.deepEqual(rows(agencyListPredicate([agency, "Nowhere At All"])), want, `${agency} in a list`);
    const exact = exactArchivedAgency(agency, NAMES);
    if (exact) assert.deepEqual(rows(exact), want, `${agency} as exact names`);
    const url = new URL(`https://sam.1102tools.com/api/explorer/search?scope=active&agency=${encodeURIComponent(agency)}`);
    const body: any = await (await handleExplorerApi(new Request(url), url, db, [], null, "test")).json();
    assert.equal(body.total_matches, want.length, `${agency} in the Explorer`);
  }
});

test("a list of agencies and a miss still work with whole words", async () => {
  const {db} = fixture();
  const url = new URL("https://sam.1102tools.com/api/explorer/search?scope=active&agency=Labor,%20State");
  const body: any = await (await handleExplorerApi(new Request(url), url, db, [], null, "test")).json();
  assert.equal(body.total_matches, 2);
  const miss: any = await searchOpportunities(db, {agency: "Laborat"}, NOW);
  assert.equal(miss.total_matches, 0);
  assert.ok(miss.notes.some((n: string) => /closest current names are: .*LABORATORY/.test(n)), JSON.stringify(miss.notes));
});

test("the longest list of long names stays within D1's 100 parameters", () => {
  const p = agencyListPredicate(Array.from({length: 5}, (_, i) => `U.S. Bureau of Alcohol & Tobacco (${"ABCDE"[i]})`));
  assert.ok(p.params.length <= 100, String(p.params.length));
});

test("a deadline before the posted date is left out by default unless the year looks mistyped, and always with deadline_to", async () => {
  const {db, add} = fixture();
  add(50, NAMES[0], "2026-12-15", "2026-12-01"); // posted after closing
  add(51, NAMES[0], "2026-12-15", "2026-12-10", "Award Notice");
  add(52, NAMES[0], "2026-12-15", null);
  add(53, NAMES[0], "2026-12-15", "2026-01-12"); // the year is one too early
  add(54, NAMES[0], "2026-12-15", "2025-12-20"); // a year on is past too
  const search = async (args: object): Promise<any> => searchOpportunities(db, {agency: "Labor", limit: 50, ...args}, NOW);
  // The recent undated notice stays, and so does the mistyped year.
  const plain = await search({});
  assert.deepEqual(found(plain), [0, 51, 52, 53]);
  assert.ok(plain.notes.includes("Notices whose response deadline has passed and undated notices posted over a year ago are excluded (award notices and justifications are kept). A notice posted in the past 60 days whose deadline is before its posted date is kept if that deadline would fall in the next 60 days a year later, since the year is likely mistyped. Set include_past_deadlines to true to include them."));
  assert.deepEqual(found(await search({deadline_from: "2026-01-01"})), [0, 51, 53]);
  assert.deepEqual(found(await search({include_past_deadlines: true})), [0, 50, 51, 52, 53, 54]);
  const counted = async (args: object) => (await summarizeOpportunities(db, {group_by: "notice_type", agency: "Labor", ...args}, NOW) as any).total_matches;
  assert.deepEqual([await counted({}), await counted({include_past_deadlines: true}), await counted({deadline_to: "2027-01-31"})], [4, 6, 2]);
  const due = await search({deadline_to: "2027-01-31"});
  assert.deepEqual(found(due), [0, 51]); // award notices are kept, as the description says
  assert.ok(due.notes.includes("Notices whose response deadline has passed are excluded (award notices and justifications are kept). Set include_past_deadlines to true to include them."));
  assert.deepEqual(found(await search({deadline_from: "2026-12-31", deadline_to: "2027-01-31"})), [0]);
  assert.deepEqual(found(await search({deadline_to: "2027-01-31", include_past_deadlines: true})), [0, 50, 51, 53, 54]);
});
