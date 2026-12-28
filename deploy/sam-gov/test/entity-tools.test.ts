import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {ENTITY_TOOL, searchEntities, TOTAL_RECORDS_CAP, TOTAL_RECORDS_NOTE} from "../src/entity-tools.ts";

function database(loaded = true) {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../entity-schema.sql", import.meta.url), "utf8"));
  if (loaded) sqlite.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES (?,?,?,?,?,?,?,?,?)").run("entities", "SAM_PUBLIC_UTF-8_MONTHLY_V2_20261001.ZIP", "2026-10-01", "https://sam.gov/public", "2026-10-11T10:00:00Z", 3, "sha", 12345, 2);
  for (const [uei, name, status, primary, state, cage] of [
    ["ABCDEFGHIJK1", "Alpha Systems LLC", "Active", "541512", "VA", "1ABCD"],
    ["ABCDEFGHIJK2", "Beta Alpha Systems", "Inactive", "541511", "CA", "2ABCD"],
    ["ABCDEFGHIJK3", "Alpha_100% Incorporated", "Active", "541512", "VA", "3ABCD"],
  ]) {
    sqlite.prepare("INSERT INTO entities (entity_id,uei,legal_business_name,registration_status,primary_naics,state,cage_code,naics_codes_json,business_type_codes_json,sba_business_type_codes_json) VALUES (?,?,?,?,?,?,?,?,?,?)").run(uei + "-record",uei,name,status,primary,state,cage,'["541511","541512"]','["QF","NB"]','["XX"]');
    for (const code of ["541511", "541512"]) sqlite.prepare("INSERT INTO entity_naics VALUES (?,?)").run(uei + "-record", code);
    for (const [code, kind] of [["QF", "business"], ["NB", "business"], ["XX", "sba"]]) sqlite.prepare("INSERT INTO entity_business_types VALUES (?,?,?)").run(uei + "-record", code, kind);
  }
  const queries: {sql: string; values: unknown[]}[] = [];
  const db = {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => {
    queries.push({sql,values});
    return {results: sqlite.prepare(sql).all(...values as any[]) as any[]};
  }})})};
  return {db, sqlite, queries};
}

test("entity tool has directory title, read-only metadata and bounded paging", () => {
  assert.equal(ENTITY_TOOL.annotations.title, "Search Entities");
  assert.equal(ENTITY_TOOL.annotations.readOnlyHint, true);
  assert.equal(ENTITY_TOOL.inputSchema.properties.size.maximum, 50);
});

test("socioeconomic questions can map plain language to the correct labeled filters", () => {
  const fields = ENTITY_TOOL.inputSchema.properties;
  assert.match(fields.business_type_code.description, /8W=Women-Owned Small Business/);
  assert.match(fields.business_type_code.description, /A2=Woman-Owned Business/);
  assert.match(fields.business_type_code.description, /QF=Service-Disabled Veteran-Owned Business/);
  assert.match(fields.business_type_code.description, /NB=Native American Owned/);
  assert.match(fields.sba_business_type_code.description, /A9=SBA-Certified Women-Owned Small Business/);
  assert.match(fields.sba_business_type_code.description, /A0=SBA-Certified Economically Disadvantaged Women-Owned Small Business/);
  assert.match(fields.sba_business_type_code.description, /XX=SBA Certified HUBZone Firm/);
  assert.match(fields.sba_business_type_code.description, /A4=.*No longer Active/);
  assert.match(ENTITY_TOOL.description, /registration and socioeconomic questions/);
  assert.match(ENTITY_TOOL.description, /sbaSmallBusiness; 2X means for-profit, not small/);
});

test("search defaults Active, but UEI/CAGE lookups retain expired registrations", async () => {
  const {db} = database();
  assert.equal((await searchEntities(db, {})).totalRecords, 2);
  const result = await searchEntities(db, {uei: "abcdefghijk2"});
  assert.equal(result.entityData[0].entityRegistration.registrationStatus, "Inactive");
  assert.equal((await searchEntities(db, {cage_code: "2abcd"})).totalRecords, 1);
  assert.equal((await searchEntities(db, {uei: "ABCDEFGHIJK2", registration_status: "A"})).totalRecords, 0);
});

test("local shared filters combine and distinguish primary from any NAICS", async () => {
  const {db} = database();
  const args = {any_naics: 541511, state_code: "va", business_type_code: "nb", sba_business_type_code: "xx"};
  assert.equal((await searchEntities(db, args)).totalRecords, 2);
  assert.equal((await searchEntities(db, {...args, primary_naics: "541511"})).totalRecords, 0);
  assert.equal((await searchEntities(db, {registration_status: "E", legal_business_name: "Alpha"})).totalRecords, 1);
});

test("name matching removes punctuation without interpreting SQL wildcards", async () => {
  const {db} = database();
  assert.equal((await searchEntities(db, {legal_business_name: "100%"})).totalRecords, 1);
  assert.equal((await searchEntities(db, {legal_business_name: "Alpha_"})).totalRecords, 2);
  assert.equal((await searchEntities(db, {legal_business_name: "' OR 1=1 --"})).totalRecords, 0);
});

test("literal entity names fit the input contract without D1's 50-byte LIKE limit", async () => {
  const {db, sqlite} = database();
  // Enforce the documented D1 limit in the real SQLite test backend.
  sqlite.function("like", {varargs: true}, (pattern: any) => {
    assert.ok(Buffer.byteLength(String(pattern)) <= 50, "D1 LIKE pattern exceeds 50 bytes");
    return 0;
  });
  for (const name of ["Long Legal Company Name ".repeat(4) + "100%_\\LLC", "A".repeat(200), "é".repeat(30) + " ASCII_%\\LLC"]) {
    sqlite.prepare("UPDATE entities SET legal_business_name=? WHERE uei=?").run(name, "ABCDEFGHIJK1");
    const result = await searchEntities(db, {legal_business_name: name.toLowerCase()});
    assert.equal(result.totalRecords, 1);
    assert.equal(result.entityData[0].entityRegistration.ueiSAM, "ABCDEFGHIJK1");
  }
});

test("source metadata and both caveats accompany no matches and unloaded responses", async () => {
  const result = await searchEntities(database().db, {uei: "XXXXXXXXXXXX"});
  assert.equal(result.file_name, "SAM_PUBLIC_UTF-8_MONTHLY_V2_20261001.ZIP");
  assert.equal(result.file_date, "2026-10-01");
  assert.match(result.notes.join(" "), /opted out of public display/);
  assert.match(result.notes.join(" "), /Confirm current registration status on SAM.gov/);
  const empty = await searchEntities(database(false).db, {});
  assert.equal(empty.status, "not_loaded");
  assert.equal(empty.file_name, null);
  assert.equal(empty.entityData.length, 0);
});

test("public record JSON preserves every shared field and filters sections", async () => {
  const {db, sqlite} = database();
  const record = {entityRegistration: {ueiSAM: "ABCDEFGHIJK1", legalBusinessName: "Alpha Systems LLC", registrationStatus: "Active"}, coreData: {physicalAddress: {city: "Reston"}}, assertions: {goodsAndServices: {naicsList: [{naicsCode: "541512", sbaSmallBusiness: "Y"}]}}};
  sqlite.prepare("UPDATE entities SET record_json=? WHERE uei=?").run(JSON.stringify(record), "ABCDEFGHIJK1");
  assert.deepEqual((await searchEntities(db, {uei: "ABCDEFGHIJK1", include_sections: ["All"]})).entityData[0], record);
  assert.deepEqual((await searchEntities(db, {uei: "ABCDEFGHIJK1", include_sections: ["assertions"]})).entityData[0], {entityRegistration: record.entityRegistration, assertions: record.assertions});
});

test("active registration with a past 8(a) exit date is not presented as current certification", async () => {
  const {db, sqlite} = database();
  const record = {entityRegistration: {ueiSAM: "ABCDEFGHIJK1", registrationStatus: "Active"}, coreData: {businessTypes: {sbaBusinessTypeList: [{sbaBusinessTypeCode: "A6", certificationExitDate: "2021-01-03"}]}}};
  sqlite.prepare("UPDATE entities SET record_json=? WHERE uei=?").run(JSON.stringify(record), "ABCDEFGHIJK1");
  sqlite.prepare("INSERT INTO entity_business_types VALUES (?,?,?)").run("ABCDEFGHIJK1-record", "A6", "sba");
  const result = await searchEntities(db, {uei: "ABCDEFGHIJK1", sba_business_type_code: "A6"});
  assert.equal(result.entityData[0].coreData.businessTypes.sbaBusinessTypeList[0].lapsed, true);
  assert.equal(result.entityData[0].sbaCertificationStatus[0].lapsed, true);
  assert.equal(result.entityData[0].coreData.businessTypes.sbaBusinessTypeList[0].certificationExitDate, "2021-01-03");
  assert.match(result.notes.join(" "), /not that an SBA certification is current/);
  assert.match(result.notes.join(" "), /certificationExitDate/);
  assert.match(result.notes.join(" "), /confirm current certification with SBA/);
});

test("paging is stable, SQL bounds results and identifier/NAICS/state filters use indexes", async () => {
  const {db, sqlite, queries} = database();
  const a = await searchEntities(db, {size: 1, page: 0});
  const b = await searchEntities(db, {size: 1, page: 1});
  assert.notEqual(a.entityData[0].entityRegistration.ueiSAM, b.entityData[0].entityRegistration.ueiSAM);
  await searchEntities(db, {uei: "ABCDEFGHIJK1", state_code: "VA", any_naics: "541512"});
  const query = queries.at(-1)!;
  assert.match(query.sql, /LIMIT \? OFFSET \?/);
  const plan = sqlite.prepare("EXPLAIN QUERY PLAN " + query.sql).all(...query.values as any[]) as any[];
  assert.match(plan.map(r => r.detail).join(" "), /INDEX/);
  assert.doesNotMatch(plan.map(r => r.detail).join(" "), /SCAN e\b/);
});

test("invalid arguments fail before querying and SBA codes redirect to the right field", async () => {
  for (const args of [{uei: "short"}, {cage_code: "too-long"}, {uei: " "}, {size: 51}, {page: 1001}, {page: -1}, {primary_naics: "5415!"}, {registration_status: "A,E"}, {state_code: "1A"}, {sba_business_type_code: "QF"}, {include_sections: ["pointsOfContact"]}, {free_text: "unsupported"}, {legal_business_name: "a\nb"}]) {
    const {db, queries} = database();
    await assert.rejects(searchEntities(db, args));
    assert.equal(queries.length, 0);
  }
  await assert.rejects(searchEntities(database().db, {business_type_code: "A6"}), /sba_business_type_code instead/);
});

test("a swap immediately after the query cannot mix entity rows with a newer source date", async () => {
  const {db, sqlite, queries} = database();
  const swapping = {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => {
    const result = await db.prepare(sql).bind(...values).all();
    sqlite.exec("UPDATE extract_status SET file_date='2026-11-01'; UPDATE entities SET legal_business_name='Replacement generation'");
    return result;
  }})})};
  const result = await searchEntities(swapping, {uei: "ABCDEFGHIJK1"});
  assert.equal(queries.length, 1);
  assert.equal(result.file_date, "2026-10-01");
  assert.equal(result.entityData[0].entityRegistration.legalBusinessName, "Alpha Systems LLC");
  assert.match(queries[0].sql, /WITH matches AS NOT MATERIALIZED/);
  assert.match(queries[0].sql, /s\.\* FROM extract_status/);
});

test("only searches matching a quarantined company get its note, and missing database gives a corrective ToolError", async () => {
  const {db, sqlite} = database();
  sqlite.exec("UPDATE extract_status SET rejected_rows=2");
  sqlite.exec("INSERT INTO entity_quarantine VALUES ('QQQQQQQQQQQ1','7WTV1','SC INDUSTRIAL SALES, LLC','ambiguous_merged_registration'), ('QQQQQQQQQQQ2','','VOSTOCK LLC','unescaped_pipe_expanded_row')");
  const note = /malformed record for SC INDUSTRIAL SALES, LLC \(UEI QQQQQQQQQQQ1\)/;
  for (const args of [{uei: "qqqqqqqqqqq1"}, {cage_code: "7wtv1"}, {legal_business_name: "SC Industrial Sales"}]) {
    const result = await searchEntities(db, args);
    assert.equal(result.totalRecords, 0);
    assert.match(result.notes.join(" "), note);
    assert.doesNotMatch(result.notes.join(" "), /VOSTOCK|quarantined/);
  }
  for (const args of [{}, {legal_business_name: "Alpha"}, {uei: "ABCDEFGHIJK1"}, {cage_code: "QQQQQ"}]) {
    assert.doesNotMatch((await searchEntities(db, args)).notes.join(" "), /malformed|quarantined/);
  }
  sqlite.exec("DROP TABLE entity_quarantine");
  assert.doesNotMatch((await searchEntities(db, {uei: "QQQQQQQQQQQ1"})).notes.join(" "), /malformed/);
  await assert.rejects(searchEntities(undefined as any, {}), /public entity data is unavailable/);
});

test("a quarantined monthly-file record SAM.gov's API has since supplied gets no 'not in this copy' note (December 2026: 3 of 4 back)", async () => {
  const {db, sqlite} = database();
  sqlite.exec("UPDATE extract_status SET rejected_rows=2");
  // ABCDEFGHIJK1 is in the copy (the API supplied it); QQQQQQQQQQQ1 is still missing.
  sqlite.exec("INSERT INTO entity_quarantine VALUES ('ABCDEFGHIJK1','1ABCD','Alpha Systems LLC','ambiguous_merged_registration'), ('QQQQQQQQQQQ1','7WTV1','SC INDUSTRIAL SALES, LLC','ambiguous_merged_registration')");
  for (const args of [{uei: "ABCDEFGHIJK1"}, {cage_code: "1ABCD"}, {legal_business_name: "Alpha Systems"}]) {
    const result = await searchEntities(db, args);
    assert.ok(result.totalRecords >= 1);
    assert.doesNotMatch(result.notes.join(" "), /malformed|so it is not included here/, JSON.stringify(args));
  }
  assert.match((await searchEntities(db, {uei: "QQQQQQQQQQQ1"})).notes.join(" "), /malformed record for SC INDUSTRIAL SALES, LLC/);
  // A daily API update that could not be read still says so: the copy keeps the older version.
  sqlite.exec("UPDATE entity_quarantine SET reason='entity_api_unreadable_record' WHERE uei='ABCDEFGHIJK1'");
  assert.match((await searchEntities(db, {uei: "ABCDEFGHIJK1"})).notes.join(" "), /couldn't be read; this shows the last good version/);
});

test("registrations sharing a UEI retain separate CAGE, NAICS and certification matches", async () => {
  const {db, sqlite} = database();
  sqlite.prepare("INSERT INTO entities (entity_id,uei,cage_code,legal_business_name,registration_status,primary_naics) VALUES (?,?,?,?,?,?)")
    .run("second-registration", "ABCDEFGHIJK1", "9ABCD", "Alpha Systems LLC", "Active", "236220");
  sqlite.prepare("INSERT INTO entity_naics (entity_id,code) VALUES (?,?)").run("second-registration", "236220");
  sqlite.prepare("INSERT INTO entity_business_types (entity_id,code,kind) VALUES (?,?,?)").run("second-registration", "A9", "sba");
  const lookup = await searchEntities(db, {uei: "ABCDEFGHIJK1"});
  assert.equal(lookup.totalRecords, 2);
  assert.deepEqual(lookup.entityData.map(row => row.entityRegistration.cageCode), ["1ABCD", "9ABCD"]);
  assert.equal((await searchEntities(db, {cage_code: "9ABCD", any_naics: "541512"})).totalRecords, 0);
  assert.equal((await searchEntities(db, {cage_code: "9ABCD", sba_business_type_code: "XX"})).totalRecords, 0);
  assert.equal((await searchEntities(db, {uei: "ABCDEFGHIJK1", any_naics: "236220", sba_business_type_code: "A9"})).totalRecords, 1);
  const page = await searchEntities(db, {uei: "ABCDEFGHIJK1", size: 1, page: 1});
  assert.equal(page.entityData[0].entityRegistration.cageCode, "9ABCD");
});

test("unfiltered discovery does not materialize full entity records for counting", async () => {
  const {db, sqlite, queries} = database();
  await searchEntities(db, {});
  const query = queries[0];
  const plan = sqlite.prepare("EXPLAIN QUERY PLAN " + query.sql).all(...query.values as any[]) as any[];
  const details = plan.map(row => row.detail).join("\n");
  assert.doesNotMatch(details, /MATERIALIZE matches/);
  assert.match(details, /COVERING INDEX/);
  assert.match(details, /SEARCH e USING INDEX entities_status_name/);
  assert.doesNotMatch(details, /TEMP B-TREE/);
  assert.match(query.sql, /e\.registration_status = \?/);
  assert.equal(query.values[0], "Active");
});

test("legacy cached NAICS aliases normalize to the official API key without changing flags", async () => {
  const {db, sqlite} = database();
  const cached = {entityRegistration: {ueiSAM: "ABCDEFGHIJK1"}, assertions: {goodsAndServices: {naicsList: [
    {naicsCode: "541512", naicsSmallBusinessIndicator: "Y", isPrimary: "Y"},
    {naicsCode: "541511", naicsSmallBusinessIndicator: "N", isPrimary: "N"},
    {naicsCode: "236220", naicsSmallBusinessIndicator: "N", sbaSmallBusiness: "Y", isPrimary: "N"},
    {naicsCode: "541519", naicsSmallBusinessIndicator: "E", isPrimary: "N"},
    {naicsCode: "541513", naicsSmallBusinessIndicator: null, isPrimary: "N"},
    {naicsCode: "541514", naicsSmallBusinessIndicator: "", isPrimary: "N"},
  ]}}};
  sqlite.prepare("UPDATE entities SET record_json=? WHERE uei=?").run(JSON.stringify(cached), "ABCDEFGHIJK1");
  const result = await searchEntities(db, {uei: "ABCDEFGHIJK1", include_sections: ["assertions"]});
  assert.deepEqual(result.entityData[0].assertions.goodsAndServices.naicsList, [
    {naicsCode: "541512", sbaSmallBusiness: "Y", isPrimary: "Y"},
    {naicsCode: "541511", sbaSmallBusiness: "N", isPrimary: "N"},
    {naicsCode: "236220", sbaSmallBusiness: "Y", isPrimary: "N"},
    {naicsCode: "541519", isPrimary: "N"},
    {naicsCode: "541513", isPrimary: "N"},
    {naicsCode: "541514", isPrimary: "N"},
  ]);
  assert.doesNotMatch(JSON.stringify(result), /naicsSmallBusinessIndicator/);
  assert.match((sqlite.prepare("SELECT record_json FROM entities WHERE uei=?").get("ABCDEFGHIJK1") as any).record_json, /naicsSmallBusinessIndicator/);
});

test("a NAICS code with size-standard exceptions loaded before exception flags were read is not claimed small", async () => {
  // December 2026: Booz Allen Hamilton (CAGE 17038) was served sbaSmallBusiness "Y" for 541330, 541519 and
  // 541715 because the loader read the extract's E (has exceptions) as small; SAM.gov says N under every standard.
  const {db, sqlite} = database();
  const legacy = {entityRegistration: {ueiSAM: "ABCDEFGHIJK1"}, assertions: {goodsAndServices: {primaryNaics: "541512", naicsList: [
    {naicsCode: "541330", sbaSmallBusiness: "Y", naicsException: "Y"},
    {naicsCode: "541512", sbaSmallBusiness: "N"},
  ]}}};
  sqlite.prepare("UPDATE entities SET record_json=? WHERE uei=?").run(JSON.stringify(legacy), "ABCDEFGHIJK1");
  const fixed = {entityRegistration: {ueiSAM: "ABCDEFGHIJK3"}, assertions: {goodsAndServices: {primaryNaics: "541512", naicsList: [
    {naicsCode: "541519", sbaSmallBusiness: "N", naicsException: "Y", sizeStandardExceptions: [{exception: 1, sbaSmallBusiness: "N"}, {exception: 2, sbaSmallBusiness: "Y"}]},
  ]}}};
  sqlite.prepare("UPDATE entities SET record_json=? WHERE uei=?").run(JSON.stringify(fixed), "ABCDEFGHIJK3");
  const result = await searchEntities(db, {uei: "ABCDEFGHIJK1", include_sections: ["assertions"]});
  const list = result.entityData[0].assertions.goodsAndServices.naicsList;
  assert.equal(list[0].naicsCode, "541330");
  assert.equal(Object.hasOwn(list[0], "sbaSmallBusiness"), false);
  assert.equal(list[0].naicsException, "Y");
  assert.match(list[0].sbaSmallBusinessNote, /size-standard exceptions/);
  assert.deepEqual(list[1], {naicsCode: "541512", sbaSmallBusiness: "N"});
  assert.ok(result.notes.some((n: string) => /size-standard exceptions/.test(n) && /SAM\.gov/.test(n)));
  const current = await searchEntities(db, {uei: "ABCDEFGHIJK3", include_sections: ["assertions"]});
  assert.deepEqual(current.entityData[0].assertions.goodsAndServices.naicsList, fixed.assertions.goodsAndServices.naicsList);
  assert.ok(!current.notes.some((n: string) => /size-standard exceptions/.test(n)));
  sqlite.close();
});

test("registrations last updated March 18-30, 2026 warn that SAM.gov's file may leave out their SBA certifications", async () => {
  // December 2026: SAM.gov's monthly file has no SBA certification for most registrations last updated March 18-30,
  // 2026, though SAM.gov shows them (WOSB updated 03-18: 70 on SAM.gov, 1 in the file; MT Coatings HU6QZUXLELZ8
  // A9 since 2022, Oceanetics KZGBQ7W1GRC5 HUBZone). An empty SBA list read as "not certified" was wrong.
  const {db, sqlite} = database();
  const record = (uei: string, lastUpdateDate: string, sba: unknown[]) => JSON.stringify({entityRegistration: {ueiSAM: uei, registrationStatus: "Active", lastUpdateDate},
    coreData: {businessTypes: {businessTypeList: [{businessTypeCode: "8W"}], sbaBusinessTypeList: sba}}});
  sqlite.prepare("UPDATE entities SET record_json=?, last_update_date=? WHERE uei=?").run(record("ABCDEFGHIJK1", "2026-03-18", []), "2026-03-18", "ABCDEFGHIJK1");
  sqlite.prepare("UPDATE entities SET record_json=?, last_update_date=? WHERE uei=?").run(record("ABCDEFGHIJK3", "2026-03-31", []), "2026-03-31", "ABCDEFGHIJK3");
  const inWindow = await searchEntities(db, {uei: "ABCDEFGHIJK1"});
  assert.match(inWindow.entityData[0].sbaCertificationNote, /March 18.30, 2026/);
  assert.match(inWindow.entityData[0].sbaCertificationNote, /SAM\.gov/);
  assert.ok(inWindow.notes.some((n: string) => /SBA certification/.test(n) && /March 18.30, 2026/.test(n)));
  // Sections without coreData still carry the warning.
  const regOnly = await searchEntities(db, {uei: "ABCDEFGHIJK1", include_sections: ["entityRegistration"]});
  assert.match(regOnly.entityData[0].sbaCertificationNote, /March 18.30, 2026/);
  const outside = await searchEntities(db, {uei: "ABCDEFGHIJK3"});
  assert.equal(Object.hasOwn(outside.entityData[0], "sbaCertificationNote"), false);
  assert.ok(!outside.notes.some((n: string) => /March 18.30, 2026/.test(n)));
  // An SBA-code search says the list can miss certified firms SAM.gov shows.
  const filtered = await searchEntities(db, {sba_business_type_code: "XX", state_code: "VA"});
  assert.ok(filtered.notes.some((n: string) => /can miss/.test(n) && /March 18.30, 2026/.test(n)));
  sqlite.close();
});

test("unfinished incremental entities refresh hides partial records until completion", async () => {
 const {db, sqlite} = database();
 sqlite.exec("INSERT INTO public_refresh_runs VALUES ('entities','applying','target','parser','{}',3,100,10,'2026-10','now','now','owner','later')");
 await assert.rejects(() => searchEntities(db, {}), {message: "SAM.gov public entity data is refreshing. Try again in about 30 minutes; confirm current registration on SAM.gov."});
 sqlite.exec("UPDATE public_refresh_runs SET state='complete'");
 assert.ok(await searchEntities(db, {}));
 sqlite.close();
});

test("broad searches cap the total at 1,000 but page through every match in the same order", async () => {
  const {db, sqlite} = database();
  const insert = sqlite.prepare("INSERT INTO entities (entity_id,uei,legal_business_name,dba_name,registration_status,state,naics_codes_json,business_type_codes_json,sba_business_type_codes_json) VALUES (?,?,?,?,?,?,'[]','[]','[]')");
  for (let i = 0; i < TOTAL_RECORDS_CAP + 5; i++) {
    const uei = "BROAD" + String(i).padStart(7, "0");
    // Every 97th registration is found by its DBA name only, which ranks ahead of legal-name matches.
    insert.run(uei + "-record", uei, i % 97 ? `Zeta ${i} Solutions LLC` : `Zeta ${i} Group`, i % 97 ? null : "Zeta Solutions", "Active", "TX");
  }
  const capped = await searchEntities(db, {state_code: "TX"});
  assert.equal(capped.totalRecords, TOTAL_RECORDS_CAP);
  assert.equal(capped.totalRecordsCapped, true);
  assert.equal(capped.totalRecordsNote, TOTAL_RECORDS_NOTE);
  assert.equal((await searchEntities(db, {state_code: "VA"})).totalRecordsCapped, undefined);
  // Names: the page order matches sorting every match, and pages reach past the cap.
  const all = (sqlite.prepare("SELECT uei, dba_name FROM entities WHERE registration_status='Active' AND state='TX' ORDER BY CASE WHEN dba_name IS NULL THEN 3 ELSE 2 END, legal_business_name COLLATE NOCASE, uei, entity_id").all() as any[]).map(r => r.uei);
  for (const page of [0, 1, 100]) {
    const result = await searchEntities(db, {legal_business_name: "solutions", state_code: "TX", page});
    assert.equal(result.totalRecords, TOTAL_RECORDS_CAP);
    assert.deepEqual(result.entityData.map((e: any) => e.entityRegistration.ueiSAM), all.slice(page * 10, page * 10 + 10));
  }
});

test("selective entity filters suppress entities_status_name and composite indexes eliminate temp B-trees", async () => {
  const {db, sqlite, queries} = database();
  // Composite sort-order indexes handle state-only, purpose-only, and state + exact 6-digit primary_naics
  // with zero temp B-tree and zero entities_status_name scan.
  const highCardDb = {
    prepare: (sql: string) => ({
      bind: (...values: unknown[]) => ({
        all: async () => {
          queries.push({sql, values});
          if (/SELECT COUNT\(\*\) AS n FROM \(SELECT 1 FROM/.test(sql)) return {results: [{n: 50000}]};
          return {results: sqlite.prepare(sql).all(...values as any[]) as any[]};
        },
      }),
    }),
  };
  for (const [args, expectedIndex, targetDb] of [
    [{primary_naics: "541512", state_code: "VA"}, /entities_state_naics/, db],
    [{state_code: "VA"}, /entities_state_status_name/, db],
    [{state_code: "VA", business_type_code: "QF"}, /entities_state_status_name/, highCardDb],
    [{state_code: "VA", purpose_of_registration: "Z1", business_type_code: "QF"}, /entities_state_status_name|entities_purpose_status/, highCardDb],
    [{purpose_of_registration: "Z3"}, /entities_purpose_status/, db],
  ] as [Record<string, unknown>, RegExp, typeof db][]) {
    queries.length = 0;
    await searchEntities(targetDb, args);
    const q = queries.at(-1)!;
    const plan = (sqlite.prepare("EXPLAIN QUERY PLAN " + q.sql).all(...q.values as any[]) as any[])
      .map(r => r.detail)
      .join("\n");
    assert.match(plan, expectedIndex);
    assert.doesNotMatch(plan, /entities_status_name/);
    assert.doesNotMatch(plan, /TEMP B-TREE/);
  }
  const cases: Record<string, unknown>[] = [
    {primary_naics: "5415", state_code: "VA"},
    {any_naics: "541512", state_code: "VA"},
    {sba_business_type_code: "XX"},
  ];
  for (const args of cases) {
    queries.length = 0;
    const res = await searchEntities(db, args);
    assert.equal(res.totalRecords, 2);
    assert.deepEqual(
      res.entityData.map((e: any) => e.entityRegistration.ueiSAM),
      ["ABCDEFGHIJK1", "ABCDEFGHIJK3"],
    );
    const q = queries.at(-1)!;
    assert.match(q.sql, /\+e\.registration_status = \?/);
    const plan = (sqlite.prepare("EXPLAIN QUERY PLAN " + q.sql).all(...q.values as any[]) as any[])
      .map(r => r.detail)
      .join("\n");
    assert.doesNotMatch(plan, /entities_status_name/);
  }
  // Paging with selective filter returns exact deterministic slices.
  const p0 = await searchEntities(db, {primary_naics: "541512", state_code: "VA", size: 1, page: 0});
  const p1 = await searchEntities(db, {primary_naics: "541512", state_code: "VA", size: 1, page: 1});
  assert.equal(p0.entityData[0].entityRegistration.ueiSAM, "ABCDEFGHIJK1");
  assert.equal(p1.entityData[0].entityRegistration.ueiSAM, "ABCDEFGHIJK3");
  // Sparse single filters (0-row or small sets) probe cardinality and flip to selectiveFilter
  // so they never walk all 825k Active rows via entities_status_name.
  for (const args of [{business_type_code: "A3"}, {primary_naics: "99"}, {any_naics: "99"}]) {
    queries.length = 0;
    const empty = await searchEntities(db, args);
    assert.equal(empty.totalRecords, 0);
    const main = queries.at(-1)!;
    assert.match(main.sql, /\+e\.registration_status = \?/);
    const plan = (sqlite.prepare("EXPLAIN QUERY PLAN " + main.sql).all(...main.values as any[]) as any[])
      .map(r => r.detail)
      .join("\n");
    assert.doesNotMatch(plan, /entities_status_name/);
  }
  // High-cardinality single filters (probe > cap) stay on entities_status_name for fast page 0,
  // and business_type_code uses EXISTS so common codes like 2X never materialize 660k-row IN lists.
  for (const args of [{business_type_code: "QF"}, {primary_naics: "54"}]) {
    queries.length = 0;
    await searchEntities(highCardDb, args);
    const main = queries.at(-1)!;
    assert.doesNotMatch(main.sql, /\+e\.registration_status = \?/);
    if ("business_type_code" in args) {
      assert.match(main.sql, /EXISTS \(SELECT 1 FROM entity_business_types bt/);
      const plan = (sqlite.prepare("EXPLAIN QUERY PLAN " + main.sql).all(...main.values as any[]) as any[])
        .map(r => r.detail)
        .join("\n");
      assert.doesNotMatch(plan, /LIST SUBQUERY/);
    }
  }
  // Unindexed name search with state_code or primary_naics does NOT force INDEXED BY entities_dba_name.
  queries.length = 0;
  const named = await searchEntities(db, {legal_business_name: "Alpha", state_code: "VA"});
  assert.equal(named.totalRecords, 2);
  assert.doesNotMatch(queries[0].sql, /INDEXED BY entities_dba_name/);
  // SBA search uses deferred-rowid sort (record_json not copied into temp B-tree) and preserves active -> unknown -> lapsed order.
  sqlite.prepare("INSERT INTO entity_business_types VALUES (?,?,?)").run("ABCDEFGHIJK1-record", "A6", "sba");
  sqlite.prepare("INSERT INTO entity_business_types VALUES (?,?,?)").run("ABCDEFGHIJK3-record", "A6", "sba");
  sqlite.prepare("UPDATE entities SET record_json=? WHERE uei=?").run(
    JSON.stringify({entityRegistration: {ueiSAM: "ABCDEFGHIJK1", legalBusinessName: "Alpha Systems LLC"}, coreData: {businessTypes: {sbaBusinessTypeList: [{sbaBusinessTypeCode: "A6", certificationExitDate: "2020-01-01"}]}}}),
    "ABCDEFGHIJK1",
  );
  sqlite.prepare("UPDATE entities SET record_json=? WHERE uei=?").run(
    JSON.stringify({entityRegistration: {ueiSAM: "ABCDEFGHIJK3", legalBusinessName: "Alpha_100% Incorporated"}, coreData: {businessTypes: {sbaBusinessTypeList: [{sbaBusinessTypeCode: "A6", certificationExitDate: "2035-01-01"}]}}}),
    "ABCDEFGHIJK3",
  );
  queries.length = 0;
  const sbaRes = await searchEntities(db, {sba_business_type_code: "A6"}, new Date("2026-12-16T00:00:00Z"));
  assert.deepEqual(sbaRes.entityData.map((e: any) => e.entityRegistration.ueiSAM), ["ABCDEFGHIJK3", "ABCDEFGHIJK1"]);
  assert.match(queries.at(-1)!.sql, /JOIN entities e ON e\.rowid = k\.matched_rowid/);
  // Zero-match name search combined with selective / EXISTS filters runs possibleNameMatches cleanly
  // and still enforces correlated business-type and NAICS predicates.
  const fuzzy = await searchEntities(db, {legal_business_name: "Alpha Systms", primary_naics: "541512", state_code: "VA", business_type_code: "QF", any_naics: "541511"});
  assert.equal(fuzzy.totalRecords, 0);
  assert.ok(Array.isArray((fuzzy as any).possibleMatches) && (fuzzy as any).possibleMatches.length >= 1);
  const fuzzyMismatch = await searchEntities(db, {legal_business_name: "Alpha Systms", state_code: "VA", business_type_code: "2X"});
  assert.equal(fuzzyMismatch.totalRecords, 0);
  assert.deepEqual((fuzzyMismatch as any).possibleMatches, []);
});

test("Wave 3: unindexed name+SBA drives from SBA index, 2-char names tighten GLOB, broad 4-digit any_naics avoids IN, and state+purpose avoids temp B-tree", async () => {
  const {db, sqlite, queries} = database();
  // 1. Unindexed name + SBA uses IN (drives from entity_business_types), not EXISTS + full entities scan.
  queries.length = 0;
  const sbaName = await searchEntities(db, {legal_business_name: "Alpha", sba_business_type_code: "XX"});
  assert.equal(sbaName.totalRecords, 2);
  assert.match(queries[0].sql, /e\.entity_id IN \(SELECT entity_id FROM entity_business_types WHERE kind = \? AND code = \?\)/);
  const sbaPlan = (sqlite.prepare("EXPLAIN QUERY PLAN " + queries[0].sql).all(...queries[0].values as any[]) as any[])
    .map(r => r.detail).join("\n");
  assert.doesNotMatch(sbaPlan, /SCAN e\b/);
  // 2. 2-char name ("GE Corp" -> "ge") uses tight GLOB (never "*g*e*") and still matches "GE", "G.E.", "G. E." without false positives on "Technologies".
  sqlite.prepare("INSERT INTO entities (entity_id,uei,legal_business_name,registration_status,state,naics_codes_json,business_type_codes_json,sba_business_type_codes_json) VALUES (?,?,?,?,?,'[]','[]','[]')")
    .run("ge-1", "GE0000000001", "G.E. Power Systems Inc", "Active", "VA");
  sqlite.prepare("INSERT INTO entities (entity_id,uei,legal_business_name,registration_status,state,naics_codes_json,business_type_codes_json,sba_business_type_codes_json) VALUES (?,?,?,?,?,'[]','[]','[]')")
    .run("ge-2", "GE0000000002", "Global Technologies Solutions LLC", "Active", "VA");
  queries.length = 0;
  const geRes = await searchEntities(db, {legal_business_name: "GE Corp"});
  assert.deepEqual(geRes.entityData.map((e: any) => e.entityRegistration.ueiSAM), ["GE0000000001"]);
  assert.ok(!queries[0].values.includes("*g*e*"), "2-char GLOB must not use broad *g*e*");
  // 3. High-cardinality 4-digit any_naics (probe > 15000) stays on EXISTS + entities_status_name instead of 200k-row IN list.
  const highCardDb = {
    prepare: (sql: string) => ({
      bind: (...values: unknown[]) => ({
        all: async () => {
          queries.push({sql, values});
          if (/SELECT COUNT\(\*\) AS n FROM \(SELECT 1 FROM/.test(sql)) return {results: [{n: 50000}]};
          return {results: sqlite.prepare(sql).all(...values as any[]) as any[]};
        },
      }),
    }),
  };
  queries.length = 0;
  await searchEntities(highCardDb, {any_naics: "5415"});
  const anyMain = queries.at(-1)!;
  assert.match(anyMain.sql, /EXISTS \(SELECT 1 FROM entity_naics en/);
  assert.doesNotMatch(anyMain.sql, /\+e\.registration_status = \?/);
  // 4. state_code + purpose_of_registration uses covering composite index without temp B-tree.
  queries.length = 0;
  await searchEntities(db, {state_code: "VA", purpose_of_registration: "Z1"});
  const spPlan = (sqlite.prepare("EXPLAIN QUERY PLAN " + queries[0].sql).all(...queries[0].values as any[]) as any[])
    .map(r => r.detail).join("\n");
  assert.match(spPlan, /entities_state_status_name|entities_purpose_status/);
  assert.doesNotMatch(spPlan, /TEMP B-TREE/);
});

test("Wave 4: SBA+any_naics probes any_naics via EXISTS, broad NAICS+business stays on entities_status_name, and name+purpose skips nationwide DBA scan", async () => {
  const {db, sqlite, queries} = database();
  // 1. any_naics + sba_business_type_code drives from SBA (IN) and probes entity_naics via EXISTS.
  queries.length = 0;
  const sbaAny = await searchEntities(db, {any_naics: "5415", sba_business_type_code: "XX"});
  assert.equal(sbaAny.totalRecords, 2);
  assert.match(queries[0].sql, /EXISTS \(SELECT 1 FROM entity_naics en/);
  assert.match(queries[0].sql, /e\.entity_id IN \(SELECT entity_id FROM entity_business_types WHERE kind = \? AND code = \?\)/);
  // 2. High-cardinality 4-digit any_naics + business_type_code (and 3-digit primary_naics + business_type_code)
  // stays on entities_status_name + EXISTS instead of materializing a 200k-row IN list.
  const highCardDb = {
    prepare: (sql: string) => ({
      bind: (...values: unknown[]) => ({
        all: async () => {
          queries.push({sql, values});
          if (/SELECT COUNT\(\*\) AS n FROM \(SELECT 1 FROM/.test(sql)) return {results: [{n: 50000}]};
          return {results: sqlite.prepare(sql).all(...values as any[]) as any[]};
        },
      }),
    }),
  };
  for (const args of [{any_naics: "5415", business_type_code: "QF"}, {primary_naics: "541", business_type_code: "QF"}]) {
    queries.length = 0;
    await searchEntities(highCardDb, args);
    const main = queries.at(-1)!;
    assert.doesNotMatch(main.sql, /\+e\.registration_status = \?/);
    if ("any_naics" in args) assert.match(main.sql, /EXISTS \(SELECT 1 FROM entity_naics en/);
  }
  // 3. Unindexed name + purpose_of_registration uses single cand scan (no forced INDEXED BY entities_dba_name).
  queries.length = 0;
  await searchEntities(db, {legal_business_name: "Alpha", purpose_of_registration: "Z1"});
  assert.doesNotMatch(queries[0].sql, /INDEXED BY entities_dba_name/);
});

test("Wave 7: 1-char name guard, bounded broad name scan, rare business+state/purpose probe, 6-digit any_naics probe, and name+SBA deferred sort", async () => {
  const {db, sqlite, queries} = database();
  // 1. 1-char name queries reject before querying D1.
  for (const bad of ["A", "A LLC", "Z."]) {
    queries.length = 0;
    await assert.rejects(searchEntities(db, {legal_business_name: bad}), /at least 2 characters/);
    assert.equal(queries.length, 0);
  }
  // 2. Broad/2-char unindexed name queries (including with purpose="Z2") bound name_raw via LIMIT and avoid full 900k scan.
  queries.length = 0;
  await searchEntities(db, {legal_business_name: "Alpha", purpose_of_registration: "Z2"});
  assert.match(queries[0].sql, /LIMIT 1001/);
  // 3. Rare business_type_code (A3) combined with state or purpose probes entity_business_types and drives via IN.
  for (const args of [{business_type_code: "A3", purpose_of_registration: "Z2"}, {business_type_code: "A3", state_code: "CA"}]) {
    queries.length = 0;
    const res = await searchEntities(db, args);
    assert.equal(res.totalRecords, 0);
    const main = queries.at(-1)!;
    assert.match(main.sql, /e\.entity_id IN \(SELECT entity_id FROM entity_business_types WHERE kind = \? AND code = \?\)/);
    assert.match(main.sql, /\+e\.registration_status = \?/);
  }
  // 4. High-cardinality 6-digit any_naics (alone or with state_code) uses EXISTS + covering sort-order index without +e.registration_status.
  const highCardDb = {
    prepare: (sql: string) => ({
      bind: (...values: unknown[]) => ({
        all: async () => {
          queries.push({sql, values});
          if (/SELECT COUNT\(\*\) AS n FROM \(SELECT 1 FROM/.test(sql)) return {results: [{n: 50000}]};
          return {results: sqlite.prepare(sql).all(...values as any[]) as any[]};
        },
      }),
    }),
  };
  for (const [args, idx] of [
    [{any_naics: "541511"}, /entities_status_name/],
    [{any_naics: "541511", state_code: "VA"}, /entities_state_status_name/],
  ] as [Record<string, unknown>, RegExp][]) {
    queries.length = 0;
    await searchEntities(highCardDb, args);
    const main = queries.at(-1)!;
    assert.match(main.sql, /EXISTS \(SELECT 1 FROM entity_naics en/);
    assert.doesNotMatch(main.sql, /\+e\.registration_status = \?/);
    const plan = (sqlite.prepare("EXPLAIN QUERY PLAN " + main.sql).all(...main.values as any[]) as any[])
      .map(r => r.detail).join("\n");
    assert.match(plan, idx);
    assert.doesNotMatch(plan, /TEMP B-TREE/);
  }
  // 5. name + sba uses deferred-rowid sort (record_json not copied into temp B-tree) and skips json_each when certificationExitDate is absent.
  sqlite.prepare("INSERT INTO entity_business_types VALUES (?,?,?)").run("ABCDEFGHIJK1-record", "A6", "sba");
  sqlite.prepare("INSERT INTO entity_business_types VALUES (?,?,?)").run("ABCDEFGHIJK3-record", "A6", "sba");
  sqlite.prepare("UPDATE entities SET record_json=? WHERE uei=?").run(
    JSON.stringify({entityRegistration: {ueiSAM: "ABCDEFGHIJK1", legalBusinessName: "Alpha Systems LLC"}, coreData: {businessTypes: {sbaBusinessTypeList: [{sbaBusinessTypeCode: "A6", certificationExitDate: "2020-01-01"}]}}}),
    "ABCDEFGHIJK1",
  );
  sqlite.prepare("UPDATE entities SET record_json=? WHERE uei=?").run(
    JSON.stringify({entityRegistration: {ueiSAM: "ABCDEFGHIJK3", legalBusinessName: "Alpha_100% Incorporated"}, coreData: {businessTypes: {sbaBusinessTypeList: [{sbaBusinessTypeCode: "A6", certificationExitDate: "2035-01-01"}]}}}),
    "ABCDEFGHIJK3",
  );
  queries.length = 0;
  const sbaNamed = await searchEntities(db, {legal_business_name: "Alpha", sba_business_type_code: "A6"}, new Date("2026-12-16T00:00:00Z"));
  assert.deepEqual(sbaNamed.entityData.map((e: any) => e.entityRegistration.ueiSAM), ["ABCDEFGHIJK3", "ABCDEFGHIJK1"]);
  assert.match(queries.at(-1)!.sql, /JOIN entities e ON e\.rowid = k\.matched_rowid/);
  assert.match(queries[0].sql, /instr\(record_json, 'certificationExitDate'\) = 0/);
  assert.match(queries[0].sql, /FROM matched_keys LIMIT 1001/);
});

test("Wave 9: entity_sba_certs and entity_naics_sorted covering WITHOUT ROWID fast paths", async () => {
  const {db, sqlite, queries} = database();
  sqlite.prepare("INSERT INTO entity_sba_certs VALUES (?,?,?,?,?,?,?)").run("A6", "Active", "2020-01-01", "Alpha Systems LLC", "ABCDEFGHIJK1", "ABCDEFGHIJK1-record", "VA");
  sqlite.prepare("INSERT INTO entity_sba_certs VALUES (?,?,?,?,?,?,?)").run("A6", "Active", "2035-01-01", "Alpha_100% Incorporated", "ABCDEFGHIJK3", "ABCDEFGHIJK3-record", "VA");
  sqlite.prepare("INSERT INTO entity_sba_certs VALUES (?,?,?,?,?,?,?)").run("A6", "Active", "", "Beta Tech LLC", "ABCDEFGHIJK2", "ABCDEFGHIJK2-record", "MD");
  sqlite.prepare("INSERT INTO entity_naics_sorted VALUES (?,?,?,?,?,?)").run("541511", "Active", "Alpha Systems LLC", "ABCDEFGHIJK1", "ABCDEFGHIJK1-record", "VA");
  sqlite.prepare("INSERT INTO entity_naics_sorted VALUES (?,?,?,?,?,?)").run("541511", "Active", "Beta Tech LLC", "ABCDEFGHIJK2", "ABCDEFGHIJK2-record", "MD");

  // 1. SBA query hits entity_sba_certs in 1 query with zero json_each and preserves active -> unknown -> lapsed order
  queries.length = 0;
  const sbaRes = await searchEntities(db, {sba_business_type_code: "A6"}, new Date("2026-12-16T00:00:00Z"));
  assert.equal(queries.length, 1);
  assert.match(queries[0].sql, /FROM entity_sba_certs/);
  assert.doesNotMatch(queries[0].sql, /json_each/);
  assert.deepEqual(sbaRes.entityData.map((e: any) => e.entityRegistration.ueiSAM), ["ABCDEFGHIJK3", "ABCDEFGHIJK2", "ABCDEFGHIJK1"]);
  const sbaPlan = sqlite.prepare(`EXPLAIN QUERY PLAN ${queries[0].sql}`).all(...queries[0].values).map((r: any) => r.detail).join("\n");
  assert.match(sbaPlan, /SEARCH entity_sba_certs USING PRIMARY KEY \(code=\? AND registration_status=\?\)/);

  // 2. 6-digit any_naics (+ optional state) hits entity_naics_sorted in 1 query with zero temp B-tree and zero countCap
  queries.length = 0;
  const naicsRes = await searchEntities(db, {any_naics: "541511", state_code: "VA"});
  assert.equal(queries.length, 1);
  assert.match(queries[0].sql, /FROM entity_naics_sorted/);
  assert.deepEqual(naicsRes.entityData.map((e: any) => e.entityRegistration.ueiSAM), ["ABCDEFGHIJK1"]);
  const naicsPlan = sqlite.prepare(`EXPLAIN QUERY PLAN ${queries[0].sql}`).all(...queries[0].values).map((r: any) => r.detail).join("\n");
  assert.match(naicsPlan, /SEARCH entity_naics_sorted USING PRIMARY KEY \(code=\? AND registration_status=\?\)/);
  assert.doesNotMatch(naicsPlan.split("SCAN k")[0], /USE TEMP B-TREE FOR ORDER BY/);

  // 3. Unindexed broad name search includes a prefix seek arm so exact/prefix matches are never dropped by scanCap
  queries.length = 0;
  await searchEntities(db, {legal_business_name: "Alpha"});
  assert.match(queries[0].sql, /e\.legal_business_name >= \? COLLATE NOCASE AND e\.legal_business_name < \? COLLATE NOCASE/);
});

test("a registration listed Active whose expiration date passed since the file is shown as Inactive, with a note", async () => {
  // December 2026: PRODAR, INC. (VJU2RFTHHQV8) expired 2026-12-10 and is Inactive on SAM.gov, but the
  // 2026-12-06 monthly file lists it Active; the tool served "Active" with a past expiration date.
  const {db, sqlite} = database();
  sqlite.prepare("UPDATE entities SET expiration_date=? WHERE uei=?").run("2026-12-10", "ABCDEFGHIJK1");
  sqlite.prepare("UPDATE entities SET expiration_date=? WHERE uei=?").run("2027-09-23", "ABCDEFGHIJK3");
  const now = new Date("2026-12-21T04:00:00Z");
  const result = await searchEntities(db, {uei: "ABCDEFGHIJK1"}, now);
  const reg = result.entityData[0].entityRegistration;
  assert.equal(reg.registrationStatus, "Inactive");
  assert.match(reg.registrationStatusNote, /expired on 2026-12-10/);
  assert.ok(result.notes.some((n: string) => /passed its registrationExpirationDate/.test(n)));
  const current = await searchEntities(db, {uei: "ABCDEFGHIJK3"}, now);
  assert.equal(current.entityData[0].entityRegistration.registrationStatus, "Active");
  assert.equal(current.entityData[0].entityRegistration.registrationStatusNote, undefined);
  assert.ok(!current.notes.some((n: string) => /registrationExpirationDate/.test(n)));
  // The day before the expiration date (US Eastern) is still active: 2026-12-21 03:00 UTC is 2026-12-20 in Eastern time.
  sqlite.prepare("UPDATE entities SET expiration_date=? WHERE uei=?").run("2026-12-21", "ABCDEFGHIJK1");
  assert.equal((await searchEntities(db, {uei: "ABCDEFGHIJK1"}, new Date("2026-12-21T03:00:00Z"))).entityData[0].entityRegistration.registrationStatus, "Active");
});

test("a registration is shown as Inactive on its expiration date itself (US Eastern)", async () => {
  // 2026-12-21 08:30 UTC: 7 MOUNTAINS GSU JV 1 LLC (WDK8ZNLSLXK4), expiring 2026-12-21, was Inactive on SAM.gov
  // (as were all five sampled registrations expiring that day), but the tool served it as Active.
  const {db, sqlite} = database();
  sqlite.prepare("UPDATE entities SET expiration_date=? WHERE uei=?").run("2026-12-21", "ABCDEFGHIJK1");
  const result = await searchEntities(db, {uei: "ABCDEFGHIJK1"}, new Date("2026-12-21T08:30:00Z"));
  assert.equal(result.entityData[0].entityRegistration.registrationStatus, "Inactive");
  assert.match(result.entityData[0].entityRegistration.registrationStatusNote, /expired on 2026-12-21/);
  // Summer dates use Eastern daylight time: 03:30 UTC on 2027-07-01 is still 2027-06-30 in Eastern time.
  sqlite.prepare("UPDATE entities SET expiration_date=? WHERE uei=?").run("2027-07-01", "ABCDEFGHIJK1");
  assert.equal((await searchEntities(db, {uei: "ABCDEFGHIJK1"}, new Date("2027-07-01T03:30:00Z"))).entityData[0].entityRegistration.registrationStatus, "Active");
  assert.equal((await searchEntities(db, {uei: "ABCDEFGHIJK1"}, new Date("2027-07-01T04:30:00Z"))).entityData[0].entityRegistration.registrationStatus, "Inactive");
});
