// SAM.gov entity data from the origin server's daily-updated copy (the monthly public file, with every
// registration replaced by SAM.gov's Entity Management API record), and D1's monthly copy as the labeled
// fallback. Each test names the December 2026 sweep finding it guards.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {handleMessage} from "../src/index.ts";
import {searchEntities, REGISTRATION_DATE_NOTE, SBA_GAP_FILTER_NOTE} from "../src/entity-tools.ts";
import {getPublicDataStatus} from "../src/exclusion-tools.ts";
import {ENTITY_ORIGIN_DEGRADED_NOTE} from "../src/entity-origin.ts";

const NOW = new Date("2026-12-21T15:00:00Z");
const UEI = "UFB4JBAB7365";

/** What the monthly file says (registration date = latest submission, no SBA certifications, no 27). */
const monthlyRecord = {
  entityRegistration: {ueiSAM: UEI, legalBusinessName: "1AXIUM, LLC", registrationStatus: "Active", registrationDate: "2026-04-29",
    activationDate: "2026-04-30", registrationExpirationDate: "2027-04-28", lastUpdateDate: "2026-03-20", exclusionStatusFlag: "N", publicDisplayFlag: "Y"},
  coreData: {businessTypes: {businessTypeList: [{businessTypeCode: "2X"}], sbaBusinessTypeList: []}},
};
/** What SAM.gov's Entity Management API says, as the origin loader stores it. */
const apiRecord = {
  entityRegistration: {...monthlyRecord.entityRegistration, registrationDate: "2019-05-14"},
  coreData: {businessTypes: {businessTypeList: [{businessTypeCode: "2X"}, {businessTypeCode: "27"}],
    sbaBusinessTypeList: [{sbaBusinessTypeCode: "A6", certificationEntryDate: "2020-02-10", certificationExitDate: "2030-02-09"}]}},
  source: "entity_api",
};

function entityDb(record: Record<string, any>, status: Record<string, unknown> = {}) {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../entity-schema.sql", import.meta.url), "utf8"));
  sqlite.exec("ALTER TABLE extract_status ADD COLUMN updates_through TEXT; ALTER TABLE extract_status ADD COLUMN api_backfill_at TEXT;");
  sqlite.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds,updates_through,api_backfill_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)")
    .run("entities", "SAM_PUBLIC_UTF-8_MONTHLY_V2_20261206.ZIP", "2026-12-06", "https://sam.gov/public", "2026-12-21T07:00:00Z", 1, String(status.sha ?? "sha"), 0, 0,
      (status.updates_through as string | undefined) ?? null, (status.api_backfill_at as string | undefined) ?? null);
  sqlite.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES (?,?,?,?,?,?,?,?,?)")
    .run("exclusions", "SAM_Exclusions_Public_Extract_V2_26354.ZIP", "2026-12-20", "https://sam.gov/x", "2026-12-21T07:00:00Z", 0, "xsha", 0, 0);
  const reg = record.entityRegistration;
  const codes = record.coreData.businessTypes;
  sqlite.prepare("INSERT INTO entities (entity_id,uei,legal_business_name,registration_status,registration_date,expiration_date,last_update_date,exclusion_status_flag,state,business_type_codes_json,sba_business_type_codes_json,naics_codes_json,record_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)")
    .run("e1", reg.ueiSAM, reg.legalBusinessName, reg.registrationStatus, reg.registrationDate, reg.registrationExpirationDate, reg.lastUpdateDate, reg.exclusionStatusFlag, "VA",
      JSON.stringify(codes.businessTypeList.map((b: any) => b.businessTypeCode)), JSON.stringify(codes.sbaBusinessTypeList.map((b: any) => b.sbaBusinessTypeCode)), "[]", JSON.stringify(record));
  for (const b of codes.businessTypeList) sqlite.prepare("INSERT INTO entity_business_types VALUES (?,?,?)").run("e1", b.businessTypeCode, "business");
  for (const b of codes.sbaBusinessTypeList) {
    sqlite.prepare("INSERT INTO entity_business_types VALUES (?,?,?)").run("e1", b.sbaBusinessTypeCode, "sba");
    sqlite.prepare("INSERT INTO entity_sba_certs VALUES (?,?,?,?,?,?,?)").run(b.sbaBusinessTypeCode, reg.registrationStatus, b.certificationExitDate ?? "", reg.legalBusinessName, reg.ueiSAM, "e1", "VA");
  }
  const db = {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => ({results: sqlite.prepare(sql).all(...values as any[]) as any[]})})})};
  return {db, sqlite};
}

test("registrationDate from the monthly file is labeled; SAM.gov's API date is served plain (UFB4JBAB7365 2026-04-29 vs 2019-05-14)", async () => {
  const monthly = (await searchEntities(entityDb(monthlyRecord).db, {uei: UEI}, NOW)).entityData[0].entityRegistration;
  assert.equal(monthly.registrationDate, "2026-04-29");
  assert.equal(monthly.registrationDateNote, REGISTRATION_DATE_NOTE);
  const api = (await searchEntities(entityDb(apiRecord, {updates_through: "2026-12-20"}).db, {uei: UEI}, NOW)).entityData[0].entityRegistration;
  assert.equal(api.registrationDate, "2019-05-14");
  assert.equal(api.registrationDateNote, undefined);
});

test("SAM.gov's API record lists business type 27 and SBA certifications with dates, and no monthly-file gap note", async () => {
  // Sweep: business type 27 differs from SAM.gov; the monthly file drops SBA certifications (registrations updated
  // March 18-30, 2026, and rare others such as HU6QZUXLELZ8), so HUBZone counts ran low.
  const monthly = (await searchEntities(entityDb(monthlyRecord).db, {uei: UEI}, NOW)).entityData[0];
  assert.ok(monthly.sbaCertificationNote, "monthly record updated 2026-03-20 keeps its gap note");
  const {db} = entityDb(apiRecord, {updates_through: "2026-12-20", api_backfill_at: "2026-12-21T07:00:00Z"});
  const api = (await searchEntities(db, {uei: UEI}, NOW)).entityData[0];
  assert.equal(api.sbaCertificationNote, undefined);
  assert.deepEqual(api.coreData.businessTypes.businessTypeList.map((b: any) => b.businessTypeCode), ["2X", "27"]);
  assert.equal(api.coreData.businessTypes.sbaBusinessTypeList[0].certificationEntryDate, "2020-02-10");
  const certified = await searchEntities(db, {sba_business_type_code: "A6"}, NOW);
  assert.equal(certified.totalRecords, 1);
  assert.ok(!certified.notes.includes(SBA_GAP_FILTER_NOTE), "no low-count warning once every registration is SAM.gov's API record");
  assert.ok((await searchEntities(entityDb(monthlyRecord).db, {sba_business_type_code: "A6"}, NOW)).notes.includes(SBA_GAP_FILTER_NOTE));
});

test("an active exclusion newer than the registration's flag is pointed out (EV5EP3N9F4X9, excluded 2026-12-18, flag N)", async () => {
  const {db, sqlite} = entityDb(apiRecord, {updates_through: "2026-12-20"});
  sqlite.prepare("INSERT INTO exclusions (exclusion_id,uei,name,record_status,activation_date) VALUES (?,?,?,?,?)").run("x1", UEI, "1AXIUM, LLC", "Active", "2026-12-18");
  const result = await searchEntities(db, {uei: UEI}, NOW);
  const reg = result.entityData[0].entityRegistration;
  assert.equal(reg.exclusionStatusFlag, "N", "the flag stays as SAM.gov's entity record gives it");
  assert.match(reg.exclusionStatusNote, /active exclusion for this UEI \(active since 2026-12-18\)/);
  assert.ok(result.notes.some((n: string) => /exclusionStatusNote/.test(n)));
  sqlite.prepare("UPDATE exclusions SET record_status='Inactive'").run();
  assert.equal((await searchEntities(db, {uei: UEI}, NOW)).entityData[0].entityRegistration.exclusionStatusNote, undefined);
});

test("the daily copy names its update date, is fresh by it, and words the expiration override for daily updates (XZ7NK4Z58W97)", async () => {
  const {db, sqlite} = entityDb(apiRecord, {updates_through: "2026-12-20"});
  const result: any = await searchEntities(db, {uei: UEI}, NOW);
  assert.equal(result.updates_through, "2026-12-20");
  assert.match(result.source, /Entity Management API/);
  assert.equal(result.stale, false, "the 2026-12-06 monthly file date no longer decides freshness");
  assert.ok(result.notes.some((n: string) => /changed since its 2026-12-06 monthly public file are updated daily from its Entity Management API, through 2026-12-20/.test(n)));
  assert.ok(result.notes.some((n: string) => /Other registrations, including their SBA certifications and some business types, are as of the monthly file/.test(n)));
  assert.ok(!result.notes.some((n: string) => /before relying on this monthly public extract/.test(n)));
  sqlite.prepare("UPDATE entities SET expiration_date='2026-12-21'").run();
  sqlite.prepare("UPDATE entities SET record_json=json_set(record_json,'$.entityRegistration.registrationExpirationDate','2026-12-21')").run();
  const expired: any = await searchEntities(db, {uei: UEI}, NOW);
  assert.match(expired.entityData[0].entityRegistration.registrationStatusNote, /updated through 2026-12-20.*after the next daily update/);
  const late: any = await searchEntities(db, {uei: UEI}, new Date("2026-12-24T12:00:00Z"));
  assert.equal(late.stale, true);
  assert.ok(late.notes.some((n: string) => /updated only through 2026-12-20/.test(n)));
  const status: any = await getPublicDataStatus(db, NOW);
  assert.equal(status.entities.stale, false);
  assert.ok(status.entities.notes.some((n: string) => /updated daily from its Entity Management API, through 2026-12-20/.test(n)));
});

test("only rows SAM.gov changed are said to be daily until a full API refresh has run; then every registration is", async () => {
  // Sweep (wave 3): the note said every registration came from SAM.gov's API while only about 57,000 of 913,000 did.
  const partial: any = await searchEntities(entityDb(apiRecord, {updates_through: "2026-12-20"}).db, {uei: UEI}, NOW);
  assert.match(partial.source, /monthly V2 extract, with registrations SAM.gov changed since updated daily/);
  assert.ok(!partial.notes.some((n: string) => /^Registrations come from SAM.gov's Entity Management API/.test(n)));
  const full: any = await searchEntities(entityDb(apiRecord, {updates_through: "2026-12-20", api_backfill_at: "2026-12-21T07:00:00Z"}).db, {uei: UEI}, NOW);
  assert.match(full.source, /^SAM.gov Entity Management API/);
  assert.ok(full.notes.some((n: string) => /^Registrations come from SAM.gov's Entity Management API, updated daily through 2026-12-20/.test(n)));
  assert.ok(!full.notes.some((n: string) => /as of the monthly file/.test(n)));
});

test("get_data_status leaves out the retired D1 copy's size and load time (4.36 GB shown for both kinds)", async () => {
  const {db, sqlite} = entityDb(apiRecord, {updates_through: "2026-12-20"});
  sqlite.exec("UPDATE extract_status SET database_bytes=4357341184, load_seconds=3962.563");
  const status: any = await getPublicDataStatus(db, NOW);
  for (const kind of ["entities", "exclusions"]) {
    assert.ok(!("database_bytes" in status[kind]), kind);
    assert.ok(!("load_seconds" in status[kind]), kind);
    assert.equal(status[kind].row_count, kind === "entities" ? 1 : 0);
  }
});

test("the quarantine note counts only skipped registrations missing from the copy (December 2026: 4 skipped, 3 back from the API)", async () => {
  const {db, sqlite} = entityDb(apiRecord, {updates_through: "2026-12-20"});
  sqlite.exec("UPDATE extract_status SET rejected_rows=4 WHERE kind='entities'");
  const quarantine = (uei: string) => sqlite.prepare("INSERT INTO entity_quarantine VALUES (?,?,?,?)").run(uei, "", "X LLC", "ambiguous_merged_registration");
  quarantine(UEI); // in the copy: SAM.gov's API supplied it
  const notes = async () => ((await getPublicDataStatus(db, NOW)) as any).entities.notes.join(" ");
  assert.doesNotMatch(await notes(), /quarantined|coverage is incomplete/);
  quarantine("RC9LFKC1MFU3");
  assert.match(await notes(), /1 malformed source row was quarantined and is missing from this hosted copy; coverage is incomplete\./);
  quarantine("QQQQQQQQQQQ1");
  assert.match(await notes(), /2 malformed source rows were quarantined and are missing/);
});

// ---- Worker wiring: origin first, D1 as the labeled fallback ----

/** A fetch that answers the origin query server's contract from a local SQLite database. */
function originFetch(sqlite: DatabaseSync, calls: string[], fail = false): typeof fetch {
  return (async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push(String(input));
    if (fail) return new Response("bad gateway", {status: 502});
    const body = JSON.parse(String(init?.body));
    const run = (s: {sql: string; params: unknown[]}) => ({results: sqlite.prepare(s.sql).all(...(s.params as any[]))});
    return Response.json(body.batch ? {batch: body.batch.map(run)} : run(body));
  }) as typeof fetch;
}

function memoryCache() {
  const store = new Map<string, string>();
  return {store, match: async (key: Request) => store.has(key.url) ? new Response(store.get(key.url)) : undefined,
    put: async (key: Request, response: Response) => { store.set(key.url, await response.text()); }};
}

const call = (args: Record<string, unknown>) => ({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "search_entities", arguments: args}});
const ORIGIN = {HISTORY_ORIGIN_URL: "https://sam-history-origin.example", ORIGIN_SECRET: "test-secret"};

test("with ENTITY_ORIGIN on, search_entities reads the origin's daily copy at /entities/query", async () => {
  const origin = entityDb(apiRecord, {updates_through: "2026-12-20", sha: "origin"}), d1 = entityDb(monthlyRecord);
  const calls: string[] = [];
  const env = {DB: d1.db, ENTITY_DB: d1.db, ...ORIGIN, ENTITY_ORIGIN: "on", ENTITY_ORIGIN_FETCH: originFetch(origin.sqlite, calls), ANSWER_CACHE: memoryCache()} as any;
  const response: any = await handleMessage(call({uei: UEI}), env);
  const data = response.result.structuredContent;
  assert.equal(data.entityData[0].entityRegistration.registrationDate, "2019-05-14");
  assert.equal(data.degraded, undefined);
  assert.ok(calls.length > 0 && calls.every(url => url === "https://sam-history-origin.example/entities/query"));
});

test("when the origin cannot answer, the answer is a temporarily-unavailable error and D1 is not read (no fallback since 2026-12-21)", async () => {
  const origin = entityDb(apiRecord);
  const calls: string[] = [], cache = memoryCache();
  const env = {DB: origin.db, ...ORIGIN, ENTITY_ORIGIN: "on", ENTITY_ORIGIN_FETCH: originFetch(origin.sqlite, calls, true), ANSWER_CACHE: cache} as any;
  const response: any = await handleMessage(call({uei: UEI}), env);
  assert.equal(response.result.isError, true);
  assert.match(response.result.content[0].text, /temporarily unavailable/);
  assert.ok(calls.length > 0);
  assert.equal(cache.store.size, 0);
});

test("without ENTITY_ORIGIN the Worker reads D1 only and never calls the origin for entities", async () => {
  const origin = entityDb(apiRecord), d1 = entityDb(monthlyRecord);
  const calls: string[] = [];
  const env = {DB: d1.db, ENTITY_DB: d1.db, ...ORIGIN, ENTITY_ORIGIN_FETCH: originFetch(origin.sqlite, calls)} as any;
  const response: any = await handleMessage(call({uei: UEI}), env);
  assert.equal(response.result.structuredContent.entityData[0].entityRegistration.registrationDate, "2026-04-29");
  assert.deepEqual(calls, []);
});
