import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {EXCLUSION_TOOL, getPublicDataStatus, searchExclusions} from "../src/exclusion-tools.ts";
import {ToolError} from "../src/tools.ts";

function database(loaded = true) {
  const sqlite = new DatabaseSync(":memory:");
  sqlite.exec(readFileSync(new URL("../entity-schema.sql", import.meta.url), "utf8"));
  const records = [
    {exclusion_id: "1", uei: "TESTUEI00001", cage_code: "A1B2C", name: "ACME GROUP", record_status: "Active", classification: "Firm", exclusion_program: "Reciprocal", country: "USA", state: "MD", termination_date: "2100-01-01"},
    {exclusion_id: "2", uei: "TESTUEI00001", cage_code: "A1B2C", name: "ACME GROUP", record_status: "Inactive", classification: "Firm", exclusion_program: "Procurement", country: "USA", state: "MD", termination_date: "2001-01-01", description: "Archived exclusion note", excluding_agency_code: "HHS"},
    {exclusion_id: "3", uei: "OTHERUEI0001", cage_code: "ZZZZZ", name: "ACME OTHER", record_status: "Inactive", classification: "Firm", country: "CAN", state: "ON"},
    {exclusion_id: "4", name: "100%_ LLC", record_status: "Active", classification: "Firm"},
  ];
  for (const row of records) {
    const keys = Object.keys(row);
    sqlite.prepare(`INSERT INTO exclusions (${keys.join(",")}) VALUES (${keys.map(() => "?").join(",")})`).run(...Object.values(row));
  }
  const native = {exclusionIdentification: {ueiSAM: "TESTUEI00001", entityName: "ACME GROUP", samNumber: "S4MRTEST"}, exclusionActions: {listOfActions: [{recordStatus: "Active", terminationType: "Indefinite"}]}};
  sqlite.prepare("UPDATE exclusions SET record_json = ? WHERE exclusion_id = '1'").run(JSON.stringify(native));
  if (loaded) {
    for (const [kind, file_name, row_count] of [["entities", "SAM_PUBLIC_UTF-8_MONTHLY_V2_20261001.ZIP", 25], ["exclusions", "SAM_Exclusions_Public_Extract_V2_26284.ZIP", 4]]) {
      sqlite.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES (?,?,?, ?,?,?,?,?,?)")
        .run(kind, file_name, "2026-10-11", "https://sam.gov/public", "2026-10-11T12:00:00Z", row_count, "fixture", 4096, 1);
    }
  }
  const plans: string[] = [];
  const db = {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => {
    if (sql.startsWith("WITH matches")) {
      plans.push(...sqlite.prepare(`EXPLAIN QUERY PLAN ${sql}`).all(...values as any[]).map(row => String(row.detail)));
    }
    return {results: sqlite.prepare(sql).all(...values as any[]) as any[]};
  }})})};
  return {db, sqlite, native, plans};
}

test("exclusion tool title and annotations declare read-only public search", () => {
  assert.equal(EXCLUSION_TOOL.name, "search_exclusions");
  assert.equal(EXCLUSION_TOOL.annotations.title, "Search Exclusions");
  assert.equal(EXCLUSION_TOOL.annotations.readOnlyHint, true);
});

test("UEI and CAGE checks preserve shared fields and include active and expired records", async () => {
  const {db, native} = database();
  const result = await searchExclusions(db, {uei: " testuei00001 "});
  assert.equal(result.totalRecords, 2);
  assert.equal(result.activeRecordsInFile, 1);
  assert.deepEqual(result.excludedEntity[0], native);
  assert.equal(result.excludedEntity[1].exclusionIdentification.entityName, "ACME GROUP");
  assert.equal(result.excludedEntity[1].exclusionIdentification.name, undefined);
  assert.equal(result.excludedEntity[1].exclusionPrimaryAddress.stateOrProvinceCode, "MD");
  assert.equal(result.excludedEntity[1].exclusionAddress, undefined);
  assert.deepEqual(result.excludedEntity[1].exclusionOtherInformation, {additionalComments: "Archived exclusion note"});
  assert.equal(result.excludedEntity[1].exclusionDetails.excludingAgencyName, undefined);
  assert.equal(result.excludedEntity[1].exclusionActions.listOfActions[0].recordStatus, "Inactive");
  assert.equal(result.excludedEntity[1].exclusionActions.listOfActions[0].terminationDate, "2001-01-01");
  assert.deepEqual((await searchExclusions(db, {cage_code: "a1b2c"})).excludedEntity, result.excludedEntity);
  assert.match(result.file_name, /^SAM_Exclusions_Public_Extract_V2_/);
  assert.equal(result.file_date, "2026-10-11");
  assert.match(result.notes.join(" "), /not a live SAM.gov clearance check/);
  assert.match(result.notes.join(" "), /inactive or terminated historical records may be absent/);
  assert.doesNotMatch(EXCLUSION_TOOL.description, /Includes active and inactive/);
});

test("name filters combine, paginate deterministically, and reject punctuation-only names", async () => {
  const {db} = database();
  assert.equal((await searchExclusions(db, {})).totalRecords, 4);
  const result = await searchExclusions(db, {entity_name: "acme", country: "usa", size: 1, page: 1});
  assert.equal(result.totalRecords, 2);
  assert.equal(result.excludedEntity.length, 1);
  assert.equal(result.excludedEntity[0].exclusionActions.listOfActions[0].recordStatus, "Inactive");
  await assert.rejects(searchExclusions(db, {entity_name: "%_"}), /meaningful name/);
  assert.equal((await searchExclusions(db, {uei: "TESTUEI00001", cage_code: "ZZZZZ"})).totalRecords, 0);
});

test("no matches never claim clearance, and missing data fails closed", async () => {
  const result = await searchExclusions(database().db, {uei: "NOTFOUND0001"});
  assert.equal(result.totalRecords, 0);
  assert.deepEqual(result.excludedEntity, []);
  assert.match(result.notes.join(" "), /does not establish eligibility or responsibility/);
  await assert.rejects(searchExclusions(database(false).db, {entity_name: "ACME"}), /has not been loaded/);
});

test("invalid identifiers, countries, controls, pagination and unknown properties reject before query", async () => {
  const {db} = database();
  for (const args of [{uei: "short"}, {uei: ""}, {cage_code: "123456"}, {country: "US"}, {entity_name: "a\u0000b"}, {size: 101}, {page: -1}, {classification: "Bogus"}, {free_text: "a*"}]) {
    await assert.rejects(searchExclusions(db, args), ToolError);
  }
});

test("data status reports both file dates, row counts and availability", async () => {
  const status = await getPublicDataStatus(database().db);
  assert.equal(status.entities.available, true);
  assert.equal(status.entities.row_count, 25);
  assert.equal(status.exclusions.row_count, 4);
  assert.equal(status.exclusions.file_date, "2026-10-11");
  assert.match(status.entities.notes.join(" "), /opted out/);
  assert.match(status.entities.notes.join(" "), /certification exit date/);
  assert.match(status.exclusions.notes.join(" "), /not a complete exclusion history/);
  assert.match(status.exclusions.notes.join(" "), /Confirm current exclusion status on SAM.gov/);
  const unloaded = await getPublicDataStatus(database(false).db);
  assert.equal(unloaded.entities.available, false);
  assert.equal(unloaded.exclusions.available, false);
});


test("default search never materializes the full matching records and missing DB fails clearly", async () => {
  const {db, plans} = database();
  const result = await searchExclusions(db, {});
  assert.equal(result.totalRecords, 4);
  assert.ok(plans.length > 0);
  assert.ok(!plans.some(plan => /MATERIALIZE matches/i.test(plan)), plans.join("\n"));
  await assert.rejects(searchExclusions(undefined, {}), ToolError);
  for (const code of [1, 2, 8, 11, 12, 31, 127]) {
    await assert.rejects(searchExclusions(db, {entity_name: `ACME${String.fromCharCode(code)}`}), /control character/);
  }
});


test("identifier lookups use ingestion indexes", async () => {
  const {db, plans} = database();
  await searchExclusions(db, {uei: "testuei00001"});
  assert.ok(plans.some(plan => /USING (?:COVERING )?INDEX exclusions_0/.test(plan)), plans.join("\n"));
  plans.length = 0;
  await searchExclusions(db, {cage_code: "a1b2c"});
  assert.ok(plans.some(plan => /USING (?:COVERING )?INDEX exclusions_1/.test(plan)), plans.join("\n"));
});

test("unfinished incremental exclusions refresh hides partial records until completion", async () => {
 const {db, sqlite} = database();
 sqlite.exec("INSERT INTO public_refresh_runs VALUES ('exclusions','applying','target','parser','{}',3,100,10,'2026-10','now','now','owner','later')");
 await assert.rejects(() => searchExclusions(db, {}), {message: "SAM.gov public exclusions data is refreshing. Try again in about 10 minutes; no exclusion determination can be made until then."});
 const during = await getPublicDataStatus(db);
 assert.equal(during.exclusions.available, false);
 assert.equal(during.exclusions.status, "refreshing");
 assert.ok(during.exclusions.notes.includes("SAM.gov public exclusions data is refreshing; try again in about 10 minutes. The listed source describes the last completed refresh."));
 assert.ok(!during.entities.notes.some((note: string) => /refreshing/.test(note)));
 assert.equal(during.entities.available, true);
 sqlite.exec("UPDATE public_refresh_runs SET state='complete'");
 assert.ok(await searchExclusions(db, {}));
 sqlite.close();
});

test("two-letter state filters seek exclusions_3 with or without country and use materialized counts + deferred rowid sort", async () => {
 const {db, sqlite, plans} = database();
 const withCountry = await searchExclusions(db, {state_province: "md", country: "usa"});
 assert.equal(withCountry.totalRecords, 2);
 assert.equal(withCountry.activeRecordsInFile, 1);
 assert.ok(plans.some(plan => plan.includes("exclusions_3")));
 plans.length = 0;
 const withoutCountry = await searchExclusions(db, {state_province: "md"});
 assert.equal(withoutCountry.totalRecords, 2);
 assert.equal(withoutCountry.activeRecordsInFile, 1);
 assert.ok(plans.some(plan => plan.includes("exclusions_3")));
 assert.ok(plans.some(plan => plan.includes("MATERIALIZE counts")));
 sqlite.prepare("UPDATE exclusions SET state='Ontario' WHERE exclusion_id='3'").run();
 assert.equal((await searchExclusions(db, {state_province: "ontario", country: "CAN"})).totalRecords, 1);
 sqlite.close();
});

test("SAM-6: search_exclusions caps page at 1000", async () => {
 const {db, sqlite} = database();
 await assert.rejects(() => searchExclusions(db, {page: 1001}), (err: unknown) => err instanceof ToolError && /0 to 1000/.test(err.message));
 const ok = await searchExclusions(db, {page: 1000});
 assert.equal(ok.page, 1000);
 sqlite.close();
});

test("exclusion program, classification, agency, and country filters use covering sort-order indexes", async () => {
 const {db, sqlite, plans} = database();
 for (const [args, idx] of [
  [{exclusion_program: "Procurement"}, "exclusions_program_name"],
  [{classification: "Firm"}, "exclusions_class_name"],
  [{excluding_agency_code: "HHS"}, "exclusions_agency_name"],
  [{country: "USA"}, "exclusions_country_name"],
 ] as [Record<string, unknown>, string][]) {
  plans.length = 0;
  const res = await searchExclusions(db, args);
  assert.ok(res.totalRecords >= 1);
  assert.ok(plans.some(p => p.includes(`USING COVERING INDEX ${idx}`)), `expected covering index ${idx} in plan for ${JSON.stringify(args)}: ${plans.join(" | ")}`);
 }
 sqlite.close();
});

test("Wave 7: 1-char exclusion name rejects before querying and unfiltered search uses extract_status.row_count without scanning counts CTE", async () => {
 const {db, sqlite, plans} = database();
 await assert.rejects(searchExclusions(db, {entity_name: "A"}), /at least 2 characters/);
 await assert.rejects(searchExclusions(db, {entity_name: "A LLC"}), /at least 2 characters/);
 plans.length = 0;
 const unfiltered = await searchExclusions(db, {});
 assert.equal(unfiltered.totalRecords, 4);
 assert.equal(unfiltered.activeRecordsInFile, undefined);
 assert.ok(!plans.some(p => /MATERIALIZE counts/i.test(p)), `unfiltered search should skip counts CTE: ${plans.join(" | ")}`);
 sqlite.close();
});

test("a person's name written Last, First finds the exclusion stored as First Middle Last", async () => {
  // December 2026: "Jones, Robert Edward" returned "No record matched" for the active exclusion of
  // Robert Edward Jones, and its close-name suggestions did not include him.
  const {db, sqlite} = database();
  sqlite.prepare("INSERT INTO exclusions (exclusion_id, name, first_name, middle_name, last_name, record_status, classification) VALUES (?,?,?,?,?,?,?)")
    .run("5", "Robert Edward Jones", "Robert", "Edward", "Jones", "Active", "Individual");
  for (const query of ["Jones, Robert Edward", "JONES, ROBERT", "Jones, Robert, Jr.", "Jones , Robert E."]) {
    const result = await searchExclusions(db, {entity_name: query});
    // Every word must be a whole word of the name: "Jr." and "E." are not in his record, so it is listed, not counted.
    assert.equal(result.totalRecords, ["Jones , Robert E.", "Jones, Robert, Jr."].includes(query) ? 0 : 1, query);
    assert.equal(result.listedRecords, query === "Jones , Robert E." ? 0 : 1, query);
    if (result.listedRecords) {
      assert.equal(result.excludedEntity[0].exclusionIdentification.lastName, "Jones");
      assert.match(result.notes[0], /read as "Last, First"/);
    }
  }
  // The First Last form still works, and a company name with a comma is not reordered.
  assert.equal((await searchExclusions(db, {entity_name: "Robert Jones"})).totalRecords, 1);
  const company = await searchExclusions(db, {entity_name: "Acme, Inc."});
  // "Inc" must be a whole word of the name too (as SAM.gov counts): the Acme records are listed, not counted.
  assert.deepEqual([company.totalRecords, company.listedRecords], [0, 3]);
  assert.doesNotMatch(company.notes.join(" "), /Last, First/);
});

test("a firm's own name comes first, ahead of names that only contain the letters", async () => {
  // December 2026: "ZTE" and "ZTE Corporation" matched 26 records listed A to Z, so the first page was
  // "ENRIQUE ANTONIO HERNANDEZ TERRY", "EYVAZ TECHNIC" and others; ZTE Corporation's active exclusion was on page 3.
  const {db, sqlite} = database();
  for (const [id, name, first, middle, last, classification] of [
    ["10", "ENRIQUE ANTONIO HERNANDEZ TERRY", "ENRIQUE", "ANTONIO HERNANDEZ", "TERRY", "Individual"],
    ["11", "EYVAZ TECHNIC", null, null, null, "Special Entity Designation"],
    ["12", "ZTE KANGXUN TELECOM CO., LTD.", null, null, null, "Firm"],
    ["13", "ZTE Corporation", null, null, null, "Firm"],
  ]) sqlite.prepare("INSERT INTO exclusions (exclusion_id, name, first_name, middle_name, last_name, record_status, classification) VALUES (?,?,?,?,?,?,?)")
    .run(id, name, first, middle, last, "Active", classification);
  for (const [query, direct] of [["ZTE", 2], ["ZTE Corporation", 1], ["zte corp.", 0], ["Z.T.E.", 0]] as [string, number][]) {
    // A short name or acronym matches at the start of a word: not "hernandeZ TErry" or "eyvaZ TEchnic" (below).
    // totalRecords counts names with every word whole ("corp" is not "Corporation"); the rest are listed after.
    const result = await searchExclusions(db, {entity_name: query, size: 2});
    assert.equal(result.totalRecords, direct, query);
    assert.equal(result.listedRecords, 2, query);
    assert.deepEqual(result.excludedEntity.map((e: any) => e.exclusionIdentification.entityName), ["ZTE Corporation", "ZTE KANGXUN TELECOM CO., LTD."], query);
  }
  // A person's full name ranks first too, written either way.
  sqlite.prepare("INSERT INTO exclusions (exclusion_id, name, first_name, middle_name, last_name, record_status, classification) VALUES (?,?,?,?,?,?,?)")
    .run("14", "ANNA TERRY", "ANNA", null, "TERRY", "Active", "Individual");
  for (const query of ["Enrique Terry", "Terry, Enrique"]) {
    const result = await searchExclusions(db, {entity_name: query});
    assert.equal(result.excludedEntity[0].exclusionIdentification.entityName, "ENRIQUE ANTONIO HERNANDEZ TERRY", query);
  }
  sqlite.close();
});

test("a U.S. state written out or a filter value no record uses never reads as a clean no-match", async () => {
  // December 2026: "Robert Edward Jones" with state_province "Texas" said "No record matched" for the
  // exclusion of Robert Edward Jones of El Paso, TX: the file stores U.S. states as USPS codes.
  const {db, sqlite} = database();
  const named = await searchExclusions(db, {entity_name: "Acme Group", state_province: "Maryland"});
  assert.equal(named.totalRecords, 2);
  assert.ok(named.notes.some((n: string) => /"Maryland" was searched as MD/.test(n)));
  assert.equal((await searchExclusions(db, {state_province: "new  york"})).totalRecords, 0);
  // A province stored as written still works; one no record uses is an error, not "No record matched".
  assert.equal((await searchExclusions(db, {state_province: "on"})).totalRecords, 1);
  await assert.rejects(searchExclusions(db, {entity_name: "Acme Group", state_province: "Narnia"}), (err: unknown) => err instanceof ToolError && /not used by any record/.test(err.message) && /USPS codes/.test(err.message));
  await assert.rejects(searchExclusions(db, {state_province: "XQ"}), /not used by any record/);
  // A real USPS code with no records is an ordinary no-match.
  assert.equal((await searchExclusions(db, {state_province: "OH"})).totalRecords, 0);
  // Agency codes: "Army" is not a code (the file writes USA); a real code that matches nothing here is fine.
  await assert.rejects(searchExclusions(db, {entity_name: "Acme Group", excluding_agency_code: "Army"}), (err: unknown) => err instanceof ToolError && /excluding_agency_code "Army" is not used/.test(err.message) && /USA \(Army\)/.test(err.message));
  assert.equal((await searchExclusions(db, {entity_name: "Acme Other", excluding_agency_code: "hhs"})).totalRecords, 0);
  assert.equal((await searchExclusions(db, {excluding_agency_code: "hhs"})).totalRecords, 1);
  await assert.rejects(searchExclusions(db, {entity_name: "Acme", country: "GER"}), /country "GER" is not used/);
  assert.equal((await searchExclusions(db, {entity_name: "Acme Other", country: "USA"})).totalRecords, 0);
  sqlite.close();
});

test("an acronym or short name matches whole words or word starts, never letters across a word break", async () => {
  // December 2026: "ZTE" matched "HERNANDEZ TERRY" and "EYVAZ TECHNIC" (letters across the space), so the total was
  // 26 against SAM.gov's 1.
  const {db, sqlite} = database();
  for (const [id, name, classification] of [["10", "ENRIQUE ANTONIO HERNANDEZ TERRY", "Individual"], ["11", "EYVAZ TECHNIC", "Firm"],
    ["12", "ZTE Corporation", "Firm"], ["13", "ZTEK HOLDINGS", "Firm"], ["14", "THE IBM GROUP", "Firm"], ["15", "LIBMAN STORES", "Firm"], ["16", "MOSAIC TRADING", "Firm"], ["17", "SAIC SERVICES", "Firm"]])
    sqlite.prepare("INSERT INTO exclusions (exclusion_id, name, record_status, classification) VALUES (?,?,?,?)").run(id, name, "Active", classification);
  const names = async (query: string) => (await searchExclusions(db, {entity_name: query, size: 100})).excludedEntity.map((e: any) => e.exclusionIdentification.entityName);
  assert.deepEqual(await names("ZTE"), ["ZTE Corporation", "ZTEK HOLDINGS"]);
  assert.deepEqual(await names("zte"), ["ZTE Corporation", "ZTEK HOLDINGS"]);
  assert.deepEqual(await names("IBM"), ["THE IBM GROUP"]);
  assert.deepEqual(await names("saic"), ["SAIC SERVICES"]);
  // Longer names still match inside words (partial names), as before.
  assert.deepEqual(await names("ernandez"), ["ENRIQUE ANTONIO HERNANDEZ TERRY"]);
  sqlite.close();
});

test("a record is found through its cross-reference names, marked as such and listed after name matches", async () => {
  // December 2026: "Huawei" missed Skycom Tech. Co., Limited, which the public file lists "(also HUAWEI DEVICE USA
  // INC., Huawei Technologies Co., Ltd., Huawei Device Co., Ltd.)".
  const {db, sqlite} = database();
  const insert = sqlite.prepare("INSERT INTO exclusions (exclusion_id, name, record_status, classification, country, record_json) VALUES (?,?,?,?,?,?)");
  const xref = (text: string | null) => JSON.stringify({exclusionIdentification: {entityName: "x"}, publicExtract: {crossReference: text}});
  insert.run("20", "Skycom Tech. Co., Limited", "Active", "Firm", "HKG", xref("(also HUAWEI DEVICE USA INC., Huawei Technologies Co., Ltd., Huawei Device Co., Ltd.)"));
  insert.run("21", "Huawei Technologies Co., Ltd.", "Active", "Firm", "CHN", xref(null));
  insert.run("22", "Aaron Lee Young", "Active", "Individual", "USA", xref("(also Young's Convalescent Service)"));
  const huawei = await searchExclusions(db, {entity_name: "Huawei"});
  assert.equal(huawei.totalRecords, 1);
  assert.equal(huawei.crossReferenceMatches, 1);
  assert.equal(huawei.listedRecords, 2);
  assert.deepEqual(huawei.excludedEntity.map((e: any) => e.matchedOn), ["name", "crossReference"]);
  assert.equal(huawei.excludedEntity[1].matchedName, "(also HUAWEI DEVICE USA INC., Huawei Technologies Co., Ltd., Huawei Device Co., Ltd.)");
  assert.ok(huawei.notes.some((n: string) => /1 record found only through SAM.gov cross-reference \("also"\) names \(crossReferenceMatches/.test(n)));
  const hkg = await searchExclusions(db, {entity_name: "Huawei Technologies", country: "HKG"});
  assert.deepEqual([hkg.totalRecords, hkg.crossReferenceMatches, hkg.listedRecords], [0, 1, 1]);
  assert.equal((await searchExclusions(db, {entity_name: "Youngs Convalescent Service"})).excludedEntity[0].matchedOn, "crossReference");
  // The "(also" wrapper is not a name, and a cross-reference name matches from the start of a word.
  assert.equal((await searchExclusions(db, {entity_name: "also"})).listedRecords, 0);
  assert.equal((await searchExclusions(db, {entity_name: "uawei Device"})).listedRecords, 0);
  assert.equal((await searchExclusions(db, {entity_name: "Skycom"})).excludedEntity[0].matchedOn, "name");
  sqlite.close();
});

test("a person's name written last name first without a comma finds the individual, not firms", async () => {
  // December 2026: "Jones Robert" found nothing for Robert Jones; only "Jones, Robert" was read as Last, First.
  const {db, sqlite} = database();
  const insert = sqlite.prepare("INSERT INTO exclusions (exclusion_id, name, first_name, middle_name, last_name, record_status, classification) VALUES (?,?,?,?,?,?,?)");
  insert.run("30", "Robert Edward Jones", "Robert", "Edward", "Jones", "Active", "Individual");
  insert.run("31", "ROBERT JONES CONSULTING", null, null, null, "Active", "Firm");
  insert.run("32", "JONES ROBERT TRUCKING", null, null, null, "Active", "Firm");
  sqlite.prepare("INSERT INTO exclusions (exclusion_id, name, record_status, classification, record_json) VALUES (?,?,?,?,?)")
    .run("33", "RJ HOLDINGS LLC", "Active", "Firm", JSON.stringify({exclusionIdentification: {entityName: "RJ HOLDINGS LLC"}, publicExtract: {crossReference: "(also Robert Jones)"}}));
  const result = await searchExclusions(db, {entity_name: "Jones Robert"});
  // Every name holding both words counts, in any order (as SAM.gov counts); a firm listing him in its
  // cross-reference names is listed after them, marked, and not counted.
  assert.deepEqual(result.excludedEntity.map((e: any) => [e.exclusionIdentification.entityName, e.matchedOn]),
    [["JONES ROBERT TRUCKING", "name"], ["Robert Edward Jones", "name"], ["ROBERT JONES CONSULTING", "name"], ["RJ HOLDINGS LLC", "crossReference"]]);
  assert.deepEqual([result.totalRecords, result.crossReferenceMatches, result.listedRecords], [3, 1, 4]);
  assert.equal((await searchExclusions(db, {entity_name: "Robert Jones"})).totalRecords, 3);
  assert.equal((await searchExclusions(db, {entity_name: "Jones Robert", classification: "Firm"})).totalRecords, 2);
  sqlite.close();
});

test("a state filter says how many records it left out because their state is blank or in the city field", async () => {
  // December 2026: "Huawei" in CHN with state_province "Guangdong" found 0 of 7 records and said nothing: the file has
  // their state blank, or the province in the city field. SAM.gov's own search finds 0 too; the answer now says so.
  const {db, sqlite} = database();
  const insert = sqlite.prepare("INSERT INTO exclusions (exclusion_id, name, record_status, classification, country, state, city) VALUES (?,?,?,?,?,?,?)");
  insert.run("40", "HUAWEI INVESTMENT & HOLDING CO., LTD.", "Active", "Special Entity Designation", "CHN", "SHENZHEN", "GUANGDONG");
  insert.run("41", "Huawei Technologies Co., Ltd.", "Active", "Firm", "CHN", null, "Shenzhen");
  insert.run("42", "Huawei Device Co., Ltd.", "Active", "Firm", "CHN", "Guangdong", "Dongguan");
  insert.run("43", "Wenbin Deng", "Active", "Individual", "CHN", "Guangdong", "Shenzhen");
  const result = await searchExclusions(db, {entity_name: "Huawei", country: "CHN", state_province: "Guangdong"});
  assert.equal(result.totalRecords, 1);
  assert.match(result.notes[0], /^2 more records match the other filters but have no state\/province in the file, or "Guangdong" in the city field/);
  const none = await searchExclusions(db, {entity_name: "Huawei Technologies", state_province: "Guangdong"});
  assert.equal(none.totalRecords, 0);
  assert.match(none.notes[0], /^1 more record matches the other filters/);
  // No other filter: a state search alone does not count the rest of the file.
  assert.ok(!(await searchExclusions(db, {state_province: "Guangdong"})).notes.some((n: string) => /more record/.test(n)));
  sqlite.close();
});

test("totalRecords counts names holding every word whole, as SAM.gov counts; partial and cross-reference matches are listed after, counted apart", async () => {
  // December 2026: SAM.gov's exclusion name search counts a record when its own name has every word of the query as
  // a whole word (any order; punctuation and hyphens break words): DJI 1, Sberbank 93, "Ayvazyan Richard" 1. Our
  // total also counted letters inside longer words (Djibril for DJI), names run together ("SBER BANK") and
  // cross-reference names, so the counts disagreed.
  const {db, sqlite} = database();
  const insert = sqlite.prepare("INSERT INTO exclusions (exclusion_id, name, first_name, middle_name, last_name, record_status, classification, record_json) VALUES (?,?,?,?,?,?,?,?)");
  const xref = (name: string, text: string) => JSON.stringify({exclusionIdentification: {entityName: name}, publicExtract: {crossReference: text}});
  for (const [id, name, first, middle, last, status, cls, json] of [
    ["50", "SZ DJI TECHNOLOGY CO., LTD.", null, null, null, "Active", "Firm", null],
    ["51", "Djibril Abdul KAREEM", "Djibril", "Abdul", "KAREEM", "Active", "Individual", null],
    ["52", "SBERBANK CAPITAL LLC", null, null, null, "Active", "Firm", null],
    ["53", "BPS-SBERBANK", null, null, null, "Inactive", "Firm", null],
    ["54", "SBER BANK", null, null, null, "Active", "Firm", null],
    ["55", "OAO SBERBANKA", null, null, null, "Active", "Firm", null],
    ["56", "SAVINGS BANK OF RUSSIA", null, null, null, "Active", "Firm", xref("SAVINGS BANK OF RUSSIA", "(also SBERBANK ROSSII)")],
    ["57", "Richard Ayvazyan", "Richard", null, "Ayvazyan", "Active", "Individual", null],
    ["58", "Top Quality Contracting", null, null, null, "Active", "Firm", xref("Top Quality Contracting", "(also Richard Ayvazyan)")],
  ] as (string | null)[][]) insert.run(id, name, first, middle, last, status, cls, json);
  const ask = (entity_name: string, more: Record<string, unknown> = {}) => searchExclusions(db, {entity_name, ...more}) as Promise<any>;
  const dji = await ask("DJI");
  assert.deepEqual([dji.totalRecords, dji.partialWordMatches, dji.crossReferenceMatches, dji.listedRecords], [1, 1, 0, 2]);
  assert.deepEqual(dji.excludedEntity.map((e: any) => e.matchedOn), ["name", "partialWord"]);
  const sber = await ask("Sberbank");
  assert.deepEqual([sber.totalRecords, sber.activeRecordsInFile, sber.partialWordMatches, sber.crossReferenceMatches, sber.listedRecords], [2, 1, 2, 1, 5]);
  assert.deepEqual(sber.excludedEntity.map((e: any) => [e.exclusionIdentification.entityName, e.matchedOn]), [
    ["SBERBANK CAPITAL LLC", "name"], ["BPS-SBERBANK", "name"], ["OAO SBERBANKA", "partialWord"], ["SBER BANK", "partialWord"], ["SAVINGS BANK OF RUSSIA", "crossReference"]]);
  assert.match(sber.notes.join(" "), /totalRecords counts the 2 records whose own name has every word of "Sberbank" as a whole word.*2 records whose name matches only partly \(partialWordMatches.*1 record found only through SAM.gov cross-reference.*listedRecords is all 5/);
  // Paging walks the combined list, direct matches first; the counts stay the same on every page.
  const second = await ask("Sberbank", {size: 2, page: 1});
  assert.deepEqual(second.excludedEntity.map((e: any) => e.matchedOn), ["partialWord", "partialWord"]);
  assert.deepEqual([second.totalRecords, second.listedRecords], [2, 5]);
  assert.deepEqual((await ask("Sberbank", {size: 2, page: 2})).excludedEntity.map((e: any) => e.matchedOn), ["crossReference"]);
  for (const query of ["Richard Ayvazyan", "Ayvazyan Richard", "AYVAZYAN, Richard"]) {
    const r = await ask(query);
    assert.deepEqual([r.totalRecords, r.crossReferenceMatches, r.listedRecords], [1, 1, 2], query);
  }
  // Only partial matches: no direct match is counted, but the answer is not "no record matched".
  const partial = await ask("Djib");
  assert.deepEqual([partial.totalRecords, partial.listedRecords, partial.summary], [0, 1, undefined]);
  sqlite.close();
});
