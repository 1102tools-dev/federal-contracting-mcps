// The trigram name index only narrows candidates; results must equal the
// unindexed search, and a stale or missing index must be ignored.
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {searchEntities} from "../src/entity-tools.ts";
import {searchExclusions} from "../src/exclusion-tools.ts";
import {MAX_TRIGRAM_TERMS, normalizedName, trigramMatch} from "../src/name-matching.ts";

function adapter(sqlite: DatabaseSync, log: string[] = []) {
  return {prepare: (sql: string) => ({bind: (...values: unknown[]) => ({all: async () => {
    log.push(sql);
    return {results: sqlite.prepare(sql).all(...values as any[]) as any[]};
  }})})};
}

function databases(indexSha = "sha", xrefMarker = true) {
  const source = new DatabaseSync(":memory:");
  source.exec(readFileSync(new URL("../entity-schema.sql", import.meta.url), "utf8"));
  for (const kind of ["entities", "exclusions"]) source.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES (?,?,?,?,?,?,?,?,?)").run(kind, "file.zip", "2026-10-11", "https://sam.gov/public", "2026-10-11T10:00:00Z", 3, "sha", 1, 1);
  const names: [string, string | null][] = [["Booz Allen Hamilton Inc.", null], ["Allen & Sons LLC", "Hamilton Allen"], ["Acme Widgets", "Allen Federal"], ["Unrelated Co", null]];
  names.forEach(([legal, dba], i) => source.prepare("INSERT INTO entities (entity_id,uei,legal_business_name,dba_name,registration_status) VALUES (?,?,?,?,?)").run(`e${i}`, `UEI00000000${i}`, legal, dba, "Active"));
  const people: [string | null, string | null, string | null, string | null][] = [[null, "Allen", "Q", "Smith"], ["Allen Industries", null, null, null], [null, "Mary", null, "Hamilton"]];
  people.forEach(([name, first, middle, last], i) => source.prepare("INSERT INTO exclusions (exclusion_id,name,first_name,middle_name,last_name,record_status) VALUES (?,?,?,?,?,?)").run(`x${i}`, name, first, middle, last, "Active"));
  source.prepare("INSERT INTO exclusions (exclusion_id,name,record_status,classification,record_json) VALUES (?,?,?,?,?)").run("x3", "Widget Holdings", "Active", "Firm", JSON.stringify({publicExtract: {crossReference: "(also Hamilton Allen Partners)"}}));
  const index = new DatabaseSync(":memory:");
  index.exec(readFileSync(new URL("../name-index-schema.sql", import.meta.url), "utf8"));
  for (const row of source.prepare("SELECT rowid AS r, legal_business_name AS a, dba_name AS b FROM entities").all() as any[]) index.prepare("INSERT INTO entities_name_index(rowid,legal,dba) VALUES (?,?,?)").run(row.r, normalizedName(row.a ?? ""), normalizedName(row.b ?? ""));
  for (const row of source.prepare("SELECT rowid AS r, name AS a, coalesce(first_name,'')||' '||coalesce(middle_name,'')||' '||coalesce(last_name,'') AS b, coalesce(first_name,'')||' '||coalesce(last_name,'') AS c, replace(json_extract(record_json,'$.publicExtract.crossReference'),'(also ','') AS d FROM exclusions").all() as any[]) index.prepare("INSERT INTO exclusions_name_index(rowid,name,full_name,short_name,xref) VALUES (?,?,?,?,?)").run(row.r, normalizedName(row.a ?? ""), normalizedName(row.b), normalizedName(row.c), normalizedName(row.d ?? ""));
  for (const kind of ["entities", "exclusions", ...(xrefMarker ? ["exclusions_xref"] : [])]) index.prepare("INSERT INTO name_index_status VALUES (?,?,?,?,datetime('now'))").run(kind, indexSha, "2026-10-11T10:00:00Z", 3);
  return {source, index};
}

// file_age_hours comes from the clock, so two runs can differ by 0.01 when an
// age boundary passes between them; it isn't what this test compares.
const strip = (result: any) => ({...result, notes: undefined, file_age_hours: undefined});

test("indexed entity and exclusion name searches equal the unindexed results", async () => {
  const {source, index} = databases();
  for (const name of ["allen", "Hamilton", "booz allen", "Allen Federal", "acme", "nothing here", "allen&sons"]) {
    const log: string[] = [];
    const indexed = await searchEntities(adapter(source, log), {legal_business_name: name}, undefined, adapter(index));
    assert.deepEqual(strip(indexed), strip(await searchEntities(adapter(source), {legal_business_name: name})), name);
    if (trigramMatch(name) && indexed.totalRecords) assert.match(log[0], /json_each/, name);
    assert.deepEqual(strip(await searchExclusions(adapter(source), {entity_name: name}, undefined, adapter(index))), strip(await searchExclusions(adapter(source), {entity_name: name})), name);
  }
  assert.deepEqual((await searchEntities(adapter(source), {legal_business_name: "allen"}, undefined, adapter(index))).entityData.map((e: any) => e.entityRegistration.legalBusinessName).sort(),
    ["Acme Widgets", "Allen & Sons LLC", "Booz Allen Hamilton Inc."]);
});

test("an exclusions index without cross-reference names is not used, so those matches are never missed", async () => {
  // December 2026: the index gained each record's cross-reference names. An index from before (no exclusions_xref
  // row) cannot find Widget Holdings ("also Hamilton Allen Partners"); the search then reads the table itself.
  for (const marked of [true, false]) {
    const {source, index} = databases("sha", marked);
    const log: string[] = [];
    const result = await searchExclusions(adapter(source, log), {entity_name: "Hamilton Allen"}, undefined, adapter(index));
    assert.deepEqual(result.excludedEntity.map((e: any) => e.matchedOn ?? "name"), ["crossReference"], String(marked));
    assert.equal(/json_each\(\?\) AS c CROSS JOIN exclusions/.test(log.find(sql => sql.includes("matched_names"))!), marked, String(marked));
  }
});

test("an index built for another source generation, or a missing index, is not used", async () => {
  const {source, index} = databases("older-sha");
  const log: string[] = [];
  const result = await searchEntities(adapter(source, log), {legal_business_name: "allen"}, undefined, adapter(index));
  assert.equal(result.totalRecords, 3);
  assert.equal(log.length, 2);
  assert.doesNotMatch(log[1], /json_each\(\?\)\)/);
  const broken = {prepare: () => { throw new Error("no such table"); }};
  // Allen Industries and Allen Q Smith, and Widget Holdings listed after them through its cross-reference name.
  const allen = await searchExclusions(adapter(source), {entity_name: "allen"}, undefined, broken as any);
  assert.deepEqual([allen.totalRecords, allen.crossReferenceMatches, allen.listedRecords], [2, 1, 3]);
});

test("short queries skip the index and long queries cap trigram term count", () => {
  assert.equal(trigramMatch("ab"), undefined);
  assert.equal(trigramMatch("Co, Inc."), undefined);
  assert.equal(trigramMatch("abcd"), '"abc" AND "bcd"');
  const longQuery = "advanced aerospace defense cyber logistics consulting engineering enterprise systems federal integration solutions";
  const match = trigramMatch(longQuery)!;
  const terms = match.split(" AND ");
  assert.equal(terms.length, MAX_TRIGRAM_TERMS);
  assert.equal(terms[0], '"adv"');
});

test("possibleNameMatches finds real contractors on 1-char typos despite >500 common 3-char prefix decoys", async () => {
  const {source, index} = databases();
  const insertEnt = source.prepare("INSERT INTO entities (entity_id,uei,legal_business_name,dba_name,registration_status) VALUES (?,?,?,?,?)");
  const insertIdx = index.prepare("INSERT INTO entities_name_index(rowid,legal,dba) VALUES (?,?,?)");
  // Insert 550 decoys sharing "pal", "car", "man", "tec" 3-char prefixes BEFORE the real targets
  // so single-trigram LIMIT 500 would truncate before reaching the real rows.
  for (let i = 0; i < 550; i++) {
    const id = `decoy-${i}`;
    const name = `Palace Cargo Manor Tech ${i} LLC`;
    const r = insertEnt.run(id, `DEC${String(i).padStart(9, "0")}`, name, null, "Active");
    insertIdx.run(r.lastInsertRowid, normalizedName(name), "");
  }
  const targets = [
    {uei: "PALANTIR0001", legal: "Palantir Technologies Inc", typo: "Palantr Technologies"},
    {uei: "CARAHSOFT001", legal: "Carahsoft Technology Corp", typo: "Carahsoft Technlogy"},
    {uei: "MANTECH00001", legal: "ManTech International Corp", typo: "ManTech Internatonal"},
  ];
  for (const t of targets) {
    const r = insertEnt.run(`real-${t.uei}`, t.uei, t.legal, null, "Active");
    insertIdx.run(r.lastInsertRowid, normalizedName(t.legal), "");
  }
  for (const t of targets) {
    const idxLog: string[] = [];
    const res = await searchEntities(adapter(source), {legal_business_name: t.typo}, undefined, adapter(index, idxLog));
    assert.equal(res.totalRecords, 0);
    // D1 enforces <= 5 terms in compound SELECTs; verify UNION ALL stays <= 4 anchors.
    for (const sql of idxLog) {
      assert.ok((sql.match(/UNION ALL/g)?.length ?? 0) <= 3, `too many UNION ALL terms for D1: ${sql}`);
    }
    const ueis = ((res as any).possibleMatches ?? []).map((m: any) => m.uei);
    assert.ok(ueis.includes(t.uei), `expected ${t.uei} in possibleMatches for "${t.typo}", got ${JSON.stringify(ueis)}`);
  }
});
