// December 2026 P2/P3 fixes (asked for by the owner): time-zone labels on posting times, revision-history
// times and zone-less deadlines; the US Eastern date for SBA certification exits; clear errors for made-up
// state codes; and notes on past-deadline and justification filters that say what they keep.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {getOpportunity, searchOpportunities, summarizeOpportunities, type Database} from "../src/tools.ts";
import {certificationLapsed, searchEntities} from "../src/entity-tools.ts";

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
const id = (n: number) => n.toString(16).padStart(32, "0");

function insert(raw: DatabaseSync, table: string, row: Record<string, unknown>) {
  const columns = Object.keys(row);
  raw.prepare(`INSERT INTO ${table} (${columns.join(", ")}) VALUES (${columns.map(() => "?").join(", ")})`).run(...(Object.values(row) as any[]));
}

function notice(n: number, fields: Record<string, unknown> = {}) {
  return {
    notice_id: id(n), title: `Notice ${n}`, solicitation_number: `SOL-${n}`, department: "DEPT OF DEFENSE",
    sub_tier: "DEFENSE ADVANCED RESEARCH PROJECTS AGENCY  (DARPA)", office: "DEF ADVANCED RESEARCH PROJECTS AGCY",
    posted_at: "2026-12-14 10:00:00", posted_date: "2026-12-14", notice_type: "Solicitation", archive_date: "2027-01-31",
    response_deadline: "2027-01-15T14:00:00-05:00", response_deadline_utc: "2027-01-15T19:00:00Z",
    naics_code: "541715", office_state: "VA", description: "Research.", row_hash: `h${n}`, is_latest: 1,
    ...fields,
  };
}

function fixture() {
  const act = sqliteDb("schema.sql");
  const hist = sqliteDb("history-schema.sql");
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(JSON.stringify("2026-12-21T06:00:00Z"), JSON.stringify("2026-12-21"));
  hist.raw.prepare("INSERT OR REPLACE INTO history_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?), ('retention_cutoff_posted_date', ?), ('retention_window', ?)").run(
    JSON.stringify("2026-12-21T06:21:00Z"), JSON.stringify("2026-12-21"), JSON.stringify("2020-12-21"), JSON.stringify("6 years rolling"));
  // DARPA-SN-27-19 style: SAM.gov's file gives the deadline with no time zone.
  insert(act.raw, "opportunities", notice(1, {solicitation_number: "DARPA-SN-27-19", response_deadline: "2026-12-23T14:00:00", response_deadline_utc: "2026-12-23T19:00:00Z"}));
  // A notice with a zoned deadline.
  insert(act.raw, "opportunities", notice(2));
  // A Mexico City office (office_state DF is in the real data).
  insert(act.raw, "opportunities", notice(3, {office_state: "DF"}));
  // A justification of each type.
  insert(act.raw, "opportunities", notice(4, {notice_type: "Justification", response_deadline: null, response_deadline_utc: null}));
  insert(act.raw, "opportunities", notice(5, {notice_type: "Justification and Approval (J&A)", posted_at: "2018-05-01 09:00:00", posted_date: "2018-05-01", response_deadline: null, response_deadline_utc: null}));

  // Revision history for notice 6: an earlier archived version (6 -> 7) and an in-place edit on 7.
  insert(act.raw, "opportunities", notice(7, {solicitation_number: "HR001127R0001", posted_at: "2026-07-14 10:00:00", posted_date: "2026-07-14"}));
  insert(hist.raw, "archived_opportunities", {...notice(6, {solicitation_number: "HR001127R0001", posted_at: "2026-06-01 09:30:00", posted_date: "2026-06-01", is_latest: 0}), archived_on: "2026-07-14", source_file: "x.csv"});
  const change = (fields: Record<string, unknown>) => ({
    solicitation_number: "HR001127R0001", department: "DEPT OF DEFENSE", sub_tier: "DEFENSE ADVANCED RESEARCH PROJECTS AGENCY  (DARPA)",
    office: "DEF ADVANCED RESEARCH PROJECTS AGCY", naics_code: "541715", changed_fields: '["title"]', old_values: '{"title":"a"}', new_values: '{"title":"b"}', ...fields,
  });
  // Version edit: the loader stores the new version's posting time (US Eastern) with a Z.
  insert(hist.raw, "opportunity_changes", change({notice_id: id(7), detected_date: "2026-07-14", detected_at: "2026-07-14T10:00:00Z"}));
  // In-place edit: the loader stores the load time, already UTC.
  insert(hist.raw, "opportunity_changes", change({notice_id: id(7), detected_date: "2026-12-20", detected_at: "2026-12-20T06:12:00Z", changed_fields: '["description"]'}));
  return {act: act.db, hist: hist.db};
}

test("posted_at carries its US Eastern offset and revision-history times are true UTC", async () => {
  const {act, hist} = fixture();
  const res: any = await getOpportunity(act, {notice_id: id(7)}, NOW, hist);
  assert.equal(res.posted_at, "2026-07-14T10:00:00-04:00");
  const byDate = Object.fromEntries(res.revision_history.map((r: any) => [r.detected_date, r.detected_at]));
  assert.equal(byDate["2026-07-14"], "2026-07-14T14:00:00Z", "version edit: 10:00 Eastern daylight is 14:00 UTC");
  assert.equal(byDate["2026-12-20"], "2026-12-20T06:12:00Z", "in-place edit: already UTC, unchanged");

  const winter: any = await getOpportunity(act, {notice_id: id(1)}, NOW, hist);
  assert.equal(winter.posted_at, "2026-12-14T10:00:00-05:00");
});

test("zone-less deadlines are marked with the time zone they are read in", async () => {
  const {act, hist} = fixture();
  const s: any = await searchOpportunities(act, {agency: "DARPA"}, NOW, hist);
  const zoneless = s.results.find((r: any) => r.notice_id === id(1));
  const zoned = s.results.find((r: any) => r.notice_id === id(2));
  assert.equal(zoneless.response_deadline, "2026-12-23T14:00:00", "the published value is unchanged");
  assert.equal(zoneless.response_deadline_assumed_zone, "US Eastern (-05:00)");
  assert.equal(zoned.response_deadline_assumed_zone, undefined);
  assert.ok(s.notes.some((n: string) => /response_deadline_assumed_zone/.test(n) && /no time zone/.test(n)), JSON.stringify(s.notes));

  const g: any = await getOpportunity(act, {notice_id: id(1)}, NOW, hist);
  assert.equal(g.response_deadline_assumed_zone, "US Eastern (-05:00)");
  assert.ok(g.notes.some((n: string) => /without a time zone/.test(n) && /US Eastern \(-05:00\)/.test(n)), JSON.stringify(g.notes));
});

test("SBA certification exits are compared with today's US Eastern date", () => {
  // 03:00 UTC on 12-21 is still 12-20 in US Eastern: a 12-20 exit date has not lapsed yet.
  const lateEvening = new Date("2026-12-21T03:00:00Z");
  assert.equal(certificationLapsed("2026-12-20", lateEvening), false);
  assert.equal(certificationLapsed("2026-12-19", lateEvening), true);
});

test("made-up state codes give a clear error; real codes with no match stay a normal no-match", async () => {
  const {act, hist} = fixture();
  for (const key of ["office_state", "place_of_performance_state"]) {
    await assert.rejects(searchOpportunities(act, {[key]: "XX"}, NOW, hist), new RegExp(`${key} "XX" is not a US state`));
    await assert.rejects(summarizeOpportunities(act, {group_by: "agency", [key]: "xx"}, NOW, hist), new RegExp(`${key} "XX" is not a US state`));
    const wy: any = await searchOpportunities(act, {[key]: "WY"}, NOW, hist);
    assert.equal(wy.total_matches, 0);
    const ae: any = await searchOpportunities(act, {[key]: "AE"}, NOW, hist);
    assert.equal(ae.total_matches, 0);
  }
  // A foreign office code that is in SAM.gov's data still answers.
  const df: any = await searchOpportunities(act, {office_state: "DF"}, NOW, hist);
  assert.equal(df.total_matches, 1);
});

function entityDb() {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../entity-schema.sql", import.meta.url), "utf8"));
  sqlite.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES (?,?,?,?,?,?,?,?,?)").run("entities", "SAM_PUBLIC_UTF-8_MONTHLY_V2_20261206.ZIP", "2026-12-06", "https://sam.gov/public", "2026-12-07T10:00:00Z", 2, "sha", 1, 1);
  for (const [uei, name, state] of [["ABCDEFGHIJK1", "Alpha Systems LLC", "VA"], ["ABCDEFGHIJK2", "Ontario Widgets Inc", "ON"]]) {
    sqlite.prepare("INSERT INTO entities (entity_id,uei,legal_business_name,registration_status,primary_naics,state,cage_code,naics_codes_json,business_type_codes_json,sba_business_type_codes_json) VALUES (?,?,?,?,?,?,?,?,?,?)").run(uei + "-r", uei, name, "Active", "541512", state, null, "[]", "[]", "[]");
  }
  return {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => ({results: sqlite.prepare(sql).all(...values as any[]) as any[]})})})};
}

test("entity state_code: made-up codes error, real US codes with no match and foreign province codes still answer", async () => {
  const db = entityDb();
  await assert.rejects(searchEntities(db as any, {state_code: "XX"}), /state_code "XX" is not a US state/);
  assert.equal((await searchEntities(db as any, {state_code: "WY"})).totalRecords, 0);
  assert.equal((await searchEntities(db as any, {state_code: "ON"})).totalRecords, 1);
});

test("the past-deadline note says what is left out by default", async () => {
  const {act, hist} = fixture();
  const s: any = await searchOpportunities(act, {}, NOW, hist);
  assert.ok(s.notes.includes("Notices whose response deadline has passed and undated notices posted over a year ago are excluded (award notices and justifications are kept). A notice posted in the past 60 days whose deadline is before its posted date is kept if that deadline would fall in the next 60 days a year later, since the year is likely mistyped. Set include_past_deadlines to true to include them."), JSON.stringify(s.notes));
});

test("notice_types Justification says the older Justification and Approval (J&A) type is separate", async () => {
  const {act, hist} = fixture();
  const s: any = await searchOpportunities(act, {notice_types: ["Justification"]}, NOW, hist);
  assert.equal(s.total_matches, 1, "answers are unchanged");
  assert.ok(s.notes.some((n: string) => /"Justification and Approval \(J&A\)"/.test(n) && /notice_types/.test(n)), JSON.stringify(s.notes));
  const both: any = await searchOpportunities(act, {notice_types: ["Justification", "Justification and Approval (J&A)"]}, NOW, hist);
  assert.equal(both.total_matches, 2);
  assert.ok(!both.notes.some((n: string) => /is a separate type/.test(n)), JSON.stringify(both.notes));
  const sum: any = await summarizeOpportunities(act, {group_by: "notice_type", notice_types: ["Justification"]}, NOW, hist);
  assert.ok(sum.notes.some((n: string) => /"Justification and Approval \(J&A\)"/.test(n)), JSON.stringify(sum.notes));
});

test("revision-history times are converted for versions beyond the 20 related notices listed", async () => {
  const act = sqliteDb("schema.sql");
  const hist = sqliteDb("history-schema.sql");
  act.raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES ('file_date', ?)").run(JSON.stringify("2026-12-21"));
  hist.raw.prepare("INSERT OR REPLACE INTO history_status (key, value) VALUES ('file_date', ?)").run(JSON.stringify("2026-12-21"));
  const sol = "47QTCB22R0001";
  insert(act.raw, "opportunities", notice(100, {solicitation_number: sol, posted_at: "2026-10-16 14:40:29", posted_date: "2026-10-16"}));
  for (let n = 1; n <= 25; n++) {
    const day = String(n).padStart(2, "0");
    insert(hist.raw, "archived_opportunities", {...notice(100 + n, {solicitation_number: sol, posted_at: `2024-01-${day} 09:00:00`, posted_date: `2024-01-${day}`, is_latest: 0}), archived_on: "2024-02-01", source_file: "x.csv"});
    insert(hist.raw, "opportunity_changes", {notice_id: id(100 + n), solicitation_number: sol, detected_date: `2024-01-${day}`, detected_at: `2024-01-${day}T09:00:00Z`,
      department: "DEPT OF DEFENSE", sub_tier: "DEFENSE ADVANCED RESEARCH PROJECTS AGENCY  (DARPA)", changed_fields: '["title"]', old_values: "{}", new_values: "{}"});
  }
  const res: any = await getOpportunity(act.db, {notice_id: id(100)}, NOW, hist.db);
  assert.equal(res.revision_history.length, 25);
  for (const r of res.revision_history) assert.equal(r.detected_at, `${r.detected_date}T14:00:00Z`, JSON.stringify(r));
});
