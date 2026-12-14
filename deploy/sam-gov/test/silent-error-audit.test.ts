import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import {gzipSync} from "node:zlib";
import {DatabaseSync} from "node:sqlite";
import {test} from "node:test";
import {handleMessage} from "../src/index.ts";
import {
  buildAttachmentManifest,
  clearAttachmentBundleCache,
  extractAttachmentFileSlice,
  type AttachmentsBucket,
  type RawAttachmentBundle,
} from "../src/attachments.ts";
import {searchEntities} from "../src/entity-tools.ts";
import {normalizedName} from "../src/name-matching.ts";
import {
  getDataStatus,
  getOpportunity,
  searchOpportunities,
  summarizeOpportunities,
  ToolError,
  type Database,
} from "../src/tools.ts";

function sqliteDb(schemaFile: string): {raw: DatabaseSync; db: Database} {
  const raw = new DatabaseSync(":memory:");
  raw.exec(readFileSync(new URL(`../${schemaFile}`, import.meta.url), "utf8"));
  const db: Database = {
    prepare(sql: string) {
      return {
        bind(...params: unknown[]) {
          return {
            async all<T = Record<string, unknown>>() {
              return {results: raw.prepare(sql).all(...(params as any[])) as T[]};
            },
          };
        },
      };
    },
    async batch(statements) {
      return Promise.all(statements.map(s => s.all()));
    },
  };
  return {raw, db};
}

function seedActive(raw: DatabaseSync, fileDate = "2026-12-14") {
  raw.prepare("INSERT OR REPLACE INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(
    JSON.stringify(`${fileDate}T00:00:00Z`),
    JSON.stringify(fileDate),
  );
}

function seedHistory(raw: DatabaseSync, fileDate = "2026-12-14") {
  raw.prepare("INSERT OR REPLACE INTO history_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?), ('retention_cutoff_posted_date', ?), ('earliest_posted_date', ?), ('latest_posted_date', ?)").run(
    JSON.stringify(`${fileDate}T00:00:00Z`),
    JSON.stringify(fileDate),
    JSON.stringify("2020-12-14"),
    JSON.stringify("2021-01-01"),
    JSON.stringify(fileDate),
  );
}

function fakeR2(entries: Record<string, RawAttachmentBundle>): AttachmentsBucket {
  return {
    async get(key: string) {
      const bundle = entries[key];
      if (!bundle) return null;
      const gz = gzipSync(Buffer.from(JSON.stringify(bundle), "utf8"));
      return {
        body: new ReadableStream({
          start(c) {
            c.enqueue(new Uint8Array(gz));
            c.close();
          },
        }),
      };
    },
  };
}

test("fix 1: string-form array filters with include_archived do not bypass archive filtering", async () => {
  const {raw: actRaw, db: actDb} = sqliteDb("schema.sql");
  const {raw: histRaw, db: histDb} = sqliteDb("history-schema.sql");
  seedActive(actRaw);
  seedHistory(histRaw);
  actRaw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, department, posted_date, posted_at, response_deadline, response_deadline_utc, naics_code, psc_code, set_aside_code, is_latest, description, row_hash)
    VALUES ('${"1".repeat(32)}', 'SOL-1', 'Active 541511', 'Solicitation', 'DEPT A', '2026-12-10', '2026-12-10 10:00:00', '2026-12-30T17:00:00Z', '2026-12-30T17:00:00Z', '541511', 'D302', '8A', 1, 'desc', 'h1')`).run();
  histRaw.prepare(`INSERT INTO archived_opportunities (notice_id, solicitation_number, title, notice_type, department, posted_date, posted_at, archived_on, naics_code, psc_code, set_aside_code, is_latest, source_file, description, row_hash)
    VALUES ('${"2".repeat(32)}', 'SOL-2', 'Arch 541511', 'Solicitation', 'DEPT A', '2025-05-01', '2025-05-01 10:00:00', '2025-06-01', '541511', 'D302', '8A', 1, 'FY2025.csv', 'desc', 'h2'),
           ('${"3".repeat(32)}', 'SOL-3', 'Arch Other', 'Award Notice', 'DEPT B', '2025-05-02', '2025-05-02 10:00:00', '2025-06-02', '236220', 'Y1AA', 'SBA', 1, 'FY2025.csv', 'desc', 'h3')`).run();
  // Seed a huge unfiltered rollup so bypassing filtering would be obvious
  histRaw.prepare("INSERT INTO history_status (key, value) VALUES ('explorer_overview_rollup', ?)").run(
    JSON.stringify({total: 999999, agency: [{value: "DEPT B", count: 999999}], notice_type: [{value: "Award Notice", count: 999999}]}),
  );

  const now = new Date("2026-12-14T12:00:00Z");
  const strSearch = await searchOpportunities(actDb, {include_archived: true, naics_codes: "541511"}, now, histDb);
  const arrSearch = await searchOpportunities(actDb, {include_archived: true, naics_codes: ["541511"]}, now, histDb);
  assert.equal(strSearch.archived_matches, 1);
  assert.equal(strSearch.total_matches, 2);
  assert.equal(strSearch.total_matches, arrSearch.total_matches);

  const strSum = await summarizeOpportunities(actDb, {group_by: "agency", include_archived: true, naics_codes: "541511"}, now, histDb);
  const arrSum = await summarizeOpportunities(actDb, {group_by: "agency", include_archived: true, naics_codes: ["541511"]}, now, histDb);
  assert.equal(strSum.archived_matches, 1);
  assert.equal(strSum.total_matches, 2);
  assert.deepEqual(strSum.groups, arrSum.groups);
});

test("fix 2: search_entities supports 2-5 digit prefix range matching on primary_naics and any_naics", async () => {
  const {raw, db} = sqliteDb("entity-schema.sql");
  raw.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES (?,?,?,?,?,?,?,?,?)")
    .run("entities", "e.zip", "2026-12-01", "https://sam.gov", "2026-12-01T00:00:00Z", 3, "sha", 1, 1);
  raw.prepare("INSERT INTO entities (entity_id,uei,legal_business_name,registration_status,primary_naics) VALUES ('e1','UEI000000001','Alpha IT','Active','541511'),('e2','UEI000000002','Beta Cyber','Active','541512'),('e3','UEI000000003','Gamma Consulting','Active','541611')").run();
  raw.prepare("INSERT INTO entity_naics (entity_id, code) VALUES ('e1','541511'),('e2','541512'),('e3','541611'),('e3','541519')").run();

  const now = new Date("2026-12-14T12:00:00Z");
  const primaryPrefix = await searchEntities(db, {primary_naics: "5415"}, now);
  assert.equal(primaryPrefix.totalRecords, 2);
  assert.deepEqual(primaryPrefix.entityData.map((e: any) => e.entityRegistration.ueiSAM), ["UEI000000001", "UEI000000002"]);

  const anyPrefix = await searchEntities(db, {any_naics: "5415"}, now);
  assert.equal(anyPrefix.totalRecords, 3);
});

test("fix 3: get_opportunity propagates R2 errors on attachment reads and emits degraded note on manifest", async () => {
  clearAttachmentBundleCache();
  const {raw: actRaw, db: actDb} = sqliteDb("schema.sql");
  const {raw: histRaw, db: histDb} = sqliteDb("history-schema.sql");
  seedActive(actRaw);
  seedHistory(histRaw);
  const nid = "a".repeat(32);
  actRaw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, 'SOL-R2', 'R2 Test', 'Solicitation', '2026-12-10', '2026-12-10T12:00:00Z', 1, 'desc', 'h1')`).run(nid);
  const failingR2: AttachmentsBucket = {
    async get() {
      throw new Error("R2 503 Service Unavailable");
    },
  };
  const now = new Date("2026-12-14T12:00:00Z");

  // With historyDb: specific attachment request must throw ToolError
  await assert.rejects(
    () => getOpportunity(actDb, {notice_id: nid, attachment_index: 0}, now, histDb, undefined, failingR2),
    (err: unknown) => err instanceof ToolError && /temporarily unavailable/i.test(err.message),
  );
  // Without historyDb: specific attachment request must also throw ToolError
  await assert.rejects(
    () => getOpportunity(actDb, {notice_id: nid, attachment_index: 0}, now, undefined, undefined, failingR2),
    (err: unknown) => err instanceof ToolError && /temporarily unavailable/i.test(err.message),
  );
  // Manifest request (no attachment_index): returns degraded note, not "No extracted attachments are available"
  const manifestRes: any = await getOpportunity(actDb, {notice_id: nid}, now, histDb, undefined, failingR2);
  assert.equal(manifestRes.attachments, null);
  assert.ok(manifestRes.notes.some((n: string) => /temporarily unavailable/i.test(n)));
  assert.equal(manifestRes.notes.some((n: string) => /No extracted attachments are available/i.test(n)), false);
});

test("fix 4: search_opportunities warns when OR/NOT operators are dropped or symbols stripped to 1 char", async () => {
  const {raw, db} = sqliteDb("schema.sql");
  seedActive(raw);
  raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, response_deadline, response_deadline_utc, is_latest, description, row_hash)
    VALUES ('${"1".repeat(32)}', 'SOL-1', 'Cloud AWS C++', 'Solicitation', '2026-12-10', '2026-12-10 10:00:00', '2026-12-30T17:00:00Z', '2026-12-30T17:00:00Z', 1, 'cloud aws c programming', 'h1')`).run();
  const now = new Date("2026-12-14T12:00:00Z");

  const notRes = await searchOpportunities(db, {keywords: "cloud NOT aws"}, now);
  assert.ok(notRes.notes.some(n => /Boolean operator \(NOT\).*ignored.*AND/i.test(n)));

  const andRes = await searchOpportunities(db, {keywords: "cloud AND aws"}, now);
  assert.equal(andRes.notes.some(n => /Boolean operator/i.test(n)), false);

  const symRes = await searchOpportunities(db, {keywords: "C++"}, now);
  assert.ok(symRes.notes.some(n => /Special characters were stripped.*C\+\+/i.test(n)));
});

test("fix 5: summarize_opportunities falls back to live GROUP BY when overview rollup is capped", async () => {
  const {raw: actRaw, db: actDb} = sqliteDb("schema.sql");
  const {raw: histRaw, db: histDb} = sqliteDb("history-schema.sql");
  seedActive(actRaw);
  seedHistory(histRaw);
  histRaw.prepare(`INSERT INTO archived_opportunities (notice_id, solicitation_number, title, notice_type, department, posted_date, posted_at, archived_on, is_latest, source_file, description, row_hash)
    VALUES ('${"1".repeat(32)}', 'S1', 'T1', 'Solicitation', 'DEPT A', '2025-01-01', '2025-01-01 00:00:00', '2025-02-01', 1, 'f', 'd', 'h1'),
           ('${"2".repeat(32)}', 'S2', 'T2', 'Solicitation', 'DEPT B', '2025-01-02', '2025-01-02 00:00:00', '2025-02-02', 1, 'f', 'd', 'h2'),
           ('${"3".repeat(32)}', 'S3', 'T3', 'Solicitation', 'DEPT C', '2025-01-03', '2025-01-03 00:00:00', '2025-02-03', 1, 'f', 'd', 'h3')`).run();
  // Simulate a capped rollup where agency only lists 2 of 3 rows (sum=2 < total=3)
  histRaw.prepare("INSERT INTO history_status (key, value) VALUES ('explorer_overview_rollup', ?)").run(
    JSON.stringify({total: 3, agency: [{value: "DEPT A", count: 1}, {value: "DEPT B", count: 1}], notice_type: [{value: "Solicitation", count: 3}]}),
  );

  const res = await summarizeOpportunities(actDb, {group_by: "agency", include_archived: true}, new Date("2026-12-14T12:00:00Z"), histDb);
  assert.equal(res.archived_matches, 3);
  assert.equal(res.distinct_values, 3);
});

test("fix 6: hourly UTC cache bucket rolls over get_opportunity across hour boundary", async (t) => {
  t.mock.timers.enable({apis: ["Date"], now: new Date("2026-12-14T09:59:30Z")});
  const store = new Map<string, string>();
  const cache = {
    match: async (k: Request) => store.has(k.url) ? new Response(store.get(k.url)!) : undefined,
    put: async (k: Request, r: Response) => { store.set(k.url, await r.text()); },
  };
  const {raw, db} = sqliteDb("schema.sql");
  seedActive(raw);
  const env: any = {DB: db, ENTITY_DB: db, ANSWER_CACHE: cache, RELEASE_SHA: "r1"};
  const req = {jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: "0".repeat(32)}}};

  const t1: any = {};
  await handleMessage(req, env, t1);
  assert.equal(t1.cache, "miss");
  const t2: any = {};
  await handleMessage(req, env, t2);
  assert.equal(t2.cache, "hit");

  // Advance 1 minute across 10:00:00Z UTC hour boundary -> must miss
  t.mock.timers.tick(60_000);
  const t3: any = {};
  await handleMessage(req, env, t3);
  assert.equal(t3.cache, "miss");
});

test("fix 7: search_opportunities SQL and JS deadline sort align with include_archived + include_past_deadlines", async () => {
  const {raw: actRaw, db: actDb} = sqliteDb("schema.sql");
  const {raw: histRaw, db: histDb} = sqliteDb("history-schema.sql");
  seedActive(actRaw);
  seedHistory(histRaw);
  // Upcoming active deadline (should rank #1), past active deadline, and archived notice
  actRaw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, response_deadline, response_deadline_utc, is_latest, description, row_hash)
    VALUES ('${"1".repeat(32)}', 'S-UP', 'Upcoming', 'Solicitation', '2026-12-01', '2026-12-01 10:00:00', '2026-12-20T17:00:00Z', '2026-12-20T17:00:00Z', 1, 'd', 'h1'),
           ('${"2".repeat(32)}', 'S-PAST', 'Past Active', 'Solicitation', '2026-12-12', '2026-12-12 10:00:00', '2026-12-13T17:00:00Z', '2026-12-13T17:00:00Z', 1, 'd', 'h2')`).run();
  histRaw.prepare(`INSERT INTO archived_opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, archived_on, is_latest, source_file, description, row_hash)
    VALUES ('${"3".repeat(32)}', 'S-ARCH', 'Archived', 'Solicitation', '2026-12-11', '2026-12-11 10:00:00', '2026-12-12', 1, 'f', 'd', 'h3')`).run();

  const res = await searchOpportunities(actDb, {include_archived: true, include_past_deadlines: true, sort: "deadline"}, new Date("2026-12-14T12:00:00Z"), histDb);
  assert.deepEqual(res.results.map(r => r.solicitation_number), ["S-UP", "S-PAST", "S-ARCH"]);
});

test("fix 8: get_data_status propagates historyDb failure and get_opportunity flags degraded sibling queries", async () => {
  const {raw: actRaw, db: actDb} = sqliteDb("schema.sql");
  seedActive(actRaw);
  const brokenHist: Database = {
    prepare() {
      return {bind() { return {async all() { throw new Error("D1_ERROR: history offline"); }}; }};
    },
  };
  await assert.rejects(() => getDataStatus(actDb, {}, new Date("2026-12-14T12:00:00Z"), brokenHist), /D1_ERROR/);

  // Secondary sibling query failure on get_opportunity emits degraded note
  const nid = "c".repeat(32);
  actRaw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, 'SOL-SIB', 'Main', 'Solicitation', '2026-12-10', '2026-12-10 10:00:00', 1, 'd', 'h1')`).run(nid);
  const {raw: histRaw, db: histDb} = sqliteDb("history-schema.sql");
  seedHistory(histRaw);
  let histCalls = 0;
  const flakyOlder: Database = {
    prepare(sql: string) {
      return {
        bind(...params: unknown[]) {
          return {
            async all<T>() {
              histCalls++;
              if (histCalls > 1) throw new Error("D1_ERROR: sibling lookup failed");
              return histDb.prepare(sql).bind(...params).all<T>();
            },
          };
        },
      };
    },
  };
  const opp: any = await getOpportunity(actDb, {notice_id: nid}, new Date("2026-12-14T12:00:00Z"), histDb, flakyOlder);
  assert.ok(opp.notes.some((n: string) => /temporarily unavailable/i.test(n)));
});

test("fix 9: possibleNameMatches emits degraded note on index error and flags 500-row trigram cap", async () => {
  const {raw: entRaw, db: entDb} = sqliteDb("entity-schema.sql");
  entRaw.prepare("INSERT INTO extract_status (kind,file_name,file_date,source_url,loaded_at,row_count,sha256,database_bytes,load_seconds) VALUES (?,?,?,?,?,?,?,?,?)")
    .run("entities", "e.zip", "2026-12-01", "https://sam.gov", "2026-12-01T00:00:00Z", 505, "sha1", 1, 1);
  entRaw.prepare("INSERT INTO entities (entity_id,uei,legal_business_name,registration_status) VALUES ('e0','UEI000000000','Zeta Systems','Active')").run();

  const brokenIdx: Database = {
    prepare() { return {bind() { return {async all() { throw new Error("D1_ERROR: index down"); }}; }}; },
  };
  const deg: any = await searchEntities(entDb, {legal_business_name: "Zeta Systemz"}, new Date("2026-12-14T12:00:00Z"), brokenIdx);
  assert.equal(deg.possibleMatchDegraded, true);
  assert.match(deg.possibleMatchNote, /temporarily unavailable/i);

  // Simulate 500-row trigram cap hit on anchor 0
  const pairs500 = Array.from({length: 500}, (_, i) => [i + 1, 0]);
  const cappedIdx: Database = {
    prepare(sql: string) {
      return {
        bind() {
          return {
            async all<T>() {
              if (/AS pairs/.test(sql)) {
                return {results: [{sha256: "sha1", loaded_at: "2026-12-01T00:00:00Z", pairs: JSON.stringify(pairs500)}] as T[]};
              }
              return {results: [{sha256: "sha1", loaded_at: "2026-12-01T00:00:00Z", ids: "[]"}] as T[]};
            },
          };
        },
      };
    },
  };
  const capped: any = await searchEntities(entDb, {legal_business_name: "Zeta Systemz"}, new Date("2026-12-14T12:00:00Z"), cappedIdx);
  assert.equal(capped.possibleMatchCandidatesTruncated, true);
});

test("fix 10: agency wildcard escaping, attachment offset/max_chars validation, sol change LIMIT, and manifest chars", async () => {
  const {raw: actRaw, db: actDb} = sqliteDb("schema.sql");
  const {raw: histRaw, db: histDb} = sqliteDb("history-schema.sql");
  seedActive(actRaw);
  seedHistory(histRaw);
  const nid = "d".repeat(32);
  const sibId = "e".repeat(32);
  actRaw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, department, posted_date, posted_at, response_deadline, response_deadline_utc, is_latest, description, row_hash)
    VALUES (?, 'SOL-EDGE', 'Edge Notice', 'Solicitation', 'DEPT OF DEFENSE', '2026-12-10', '2026-12-10 10:00:00', '2026-12-30T17:00:00Z', '2026-12-30T17:00:00Z', 1, 'desc', 'h1')`).run(nid);
  // Insert 55 sibling changes (newer) + 1 change for primary nid (older)
  for (let i = 0; i < 55; i++) {
    histRaw.prepare(`INSERT INTO opportunity_changes (notice_id, solicitation_number, detected_date, detected_at, changed_fields, old_values, new_values)
      VALUES (?, 'SOL-EDGE', '2026-12-12', '2026-12-12T00:00:00Z', ?, '{}', '{}')`).run(sibId, JSON.stringify([`f${i}`]));
  }
  histRaw.prepare(`INSERT INTO opportunity_changes (notice_id, solicitation_number, detected_date, detected_at, changed_fields, old_values, new_values)
    VALUES (?, 'SOL-EDGE', '2026-12-11', '2026-12-11T00:00:00Z', '["response_deadline"]', '{}', '{}')`).run(nid);

  const now = new Date("2026-12-14T12:00:00Z");
  // 10a: agency "%" and "_" must not match DEPT OF DEFENSE
  assert.equal((await searchOpportunities(actDb, {agency: "%"}, now)).total_matches, 0);
  assert.equal((await searchOpportunities(actDb, {agency: "_"}, now)).total_matches, 0);

  // 10b: attachment_offset / attachment_max_chars without file selector rejected
  await assert.rejects(
    () => getOpportunity(actDb, {notice_id: nid, attachment_offset: 100}, now, histDb),
    (err: unknown) => err instanceof ToolError && /require attachment_index or attachment_filename/i.test(err.message),
  );
  await assert.rejects(
    () => getOpportunity(actDb, {notice_id: nid, attachment_max_chars: 500}, now, histDb),
    (err: unknown) => err instanceof ToolError && /require attachment_index or attachment_filename/i.test(err.message),
  );

  // 10b continued + 10d: manifest chars matches cleaned total_chars, and offset >= total_chars adds EOF note
  const rawBundle: RawAttachmentBundle = {
    notice_id: nid,
    files: [{filename: "sow.pdf", chars: 999, text: "Line 1\r\n\r\n\r\n\r\nLine 2   "}],
  };
  const manifest = buildAttachmentManifest(rawBundle, nid);
  const slice = extractAttachmentFileSlice(rawBundle, {index: 0})!;
  assert.equal(manifest.files[0].chars, slice.total_chars);

  const bucket = fakeR2({[`notices/${nid}.json.gz`]: rawBundle});
  const eofRes: any = await getOpportunity(actDb, {notice_id: nid, attachment_index: 0, attachment_offset: 500}, now, histDb, undefined, bucket);
  assert.equal(eofRes.attachment_text.returned_chars, 0);
  assert.ok(eofRes.notes.some((n: string) => /at or past the end/i.test(n)));

  // 10c: lookup by solicitation_number still returns primary notice's change despite 55 newer sibling changes
  const solRes: any = await getOpportunity(actDb, {solicitation_number: "SOL-EDGE"}, now, histDb);
  assert.equal(solRes.revision_history.length, 1);
  assert.deepEqual(solRes.revision_history[0].changed_fields, ["response_deadline"]);
});
