import assert from "node:assert/strict";
import test from "node:test";
import {gzipSync} from "node:zlib";
import {DatabaseSync} from "node:sqlite";
import {readFileSync} from "node:fs";
import {
  cleanAttachmentText,
  clearAttachmentBundleCache,
  extractAttachmentFileSlice,
  fetchAttachmentBundle,
  type AttachmentsBucket,
  type RawAttachmentBundle,
} from "../src/attachments.ts";
import {handleExplorerApi} from "../src/explorer-api.ts";
import {handleMessage} from "../src/index.ts";
import type {Database} from "../src/tools.ts";

function fakeR2(bundles: Record<string, RawAttachmentBundle>): AttachmentsBucket {
  return {
    async get(key: string) {
      const bundle = bundles[key];
      if (!bundle) return null;
      const gz = gzipSync(Buffer.from(JSON.stringify(bundle), "utf8"));
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(new Uint8Array(gz));
          controller.close();
        },
      });
      return {body};
    },
  };
}

function sqliteDb(schemaFile: string): {raw: DatabaseSync; db: Database} {
  const raw = new DatabaseSync(":memory:");
  raw.exec(readFileSync(new URL(`../${schemaFile}`, import.meta.url), "utf8"));
  const db: Database = {
    prepare(sql: string) {
      const stmt = raw.prepare(sql);
      return {
        bind(...params: unknown[]) {
          return {
            async all<T>() {
              return {results: stmt.all(...(params as any[])) as T[]};
            },
          };
        },
      };
    },
  };
  return {raw, db};
}

const SAMPLE_ID = "7c1cb0a0510a411fa19afc1dbfbfdf72";
const SAMPLE_BUNDLE: RawAttachmentBundle = {
  notice_id: SAMPLE_ID,
  solicitation_number: "36C10B26Q0291",
  notice_type: "Solicitation",
  naics: "541512",
  posted_date: "2026-12-10",
  extracted_at: "2026-12-14T05:00:00Z",
  total_links: 2,
  files: [
    {
      filename: "SOW_Cyber.pdf",
      sha256: "abc123",
      status: "ok",
      chars: 250,
      pdf_pages: 2,
      scanned_pages: 0,
      text: "--- Page 1 ---\r\n\uf0a7 First item\n\n\n\n\uf0b7 Second item\n--- Page 2 ---\n\uf076 Third item " + "x".repeat(200),
    },
    {
      filename: "Pricing_Sheet.xlsx",
      sha256: "def456",
      status: "ok_ocr",
      chars: 32,
      pdf_pages: 0,
      scanned_pages: 0,
      text: "CLIN 0001: Support Services\n\n\n\nTotal",
    },
  ],
  skipped: [{filename: "huge.zip", reason: "unsupported"}],
};

test("cleanAttachmentText normalizes PDF bullet glyphs and collapses blank lines", () => {
  const out = cleanAttachmentText("\uf0a7 One\r\n\r\n\r\n\r\n\uf0b7 Two  \n\n\n\uf076 Three\n");
  assert.equal(out, "• One\n\n• Two\n\n• Three");
});

test("cleanAttachmentText strips NUL bytes from extracted text", () => {
  const out = cleanAttachmentText("\u0000Sec\u0000tion C\u0000\r\n\u0000Scope\u0000");
  assert.equal(out, "Section C\nScope");
  assert.ok(!out.includes("\u0000"));
});

test("fetchAttachmentBundle gunzips R2 object and returns null when missing", async () => {
  const bucket = fakeR2({[`notices/${SAMPLE_ID}.json.gz`]: SAMPLE_BUNDLE});
  const hit = await fetchAttachmentBundle(bucket, SAMPLE_ID.toUpperCase());
  assert.ok(hit);
  assert.equal(hit.files?.length, 2);
  const miss = await fetchAttachmentBundle(bucket, "0".repeat(32));
  assert.equal(miss, null);
});

test("extractAttachmentFileSlice supports page filtering and offset chunking", () => {
  const p1 = extractAttachmentFileSlice(SAMPLE_BUNDLE, {index: 0}, {pageStart: 1, pageEnd: 1});
  assert.ok(p1);
  assert.match(p1.text, /• First item/);
  assert.doesNotMatch(p1.text, /Third item/);

  const chunk1 = extractAttachmentFileSlice(SAMPLE_BUNDLE, {filename: "sow_cyber.pdf"}, {offset: 0, maxChars: 50});
  assert.ok(chunk1);
  assert.equal(chunk1.returned_chars, 50);
  assert.equal(chunk1.has_more, true);
  assert.equal(chunk1.next_offset, 50);
});

test("get_opportunity returns lightweight manifest by default and slices text on demand", async () => {
  const {raw, db} = sqliteDb("schema.sql");
  raw.prepare("INSERT INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(
    JSON.stringify("2026-12-14T00:00:00Z"),
    JSON.stringify("2026-12-14"),
  );
  raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'h1')`).run(
    SAMPLE_ID, "36C10B26Q0291", "Cyber Support", "Solicitation", "2026-12-10", "2026-12-10T12:00:00Z", "Full description.",
  );
  const bucket = fakeR2({[`notices/${SAMPLE_ID}.json.gz`]: SAMPLE_BUNDLE});
  const env: any = {DB: db, ENTITY_DB: db, ATTACHMENTS_R2: bucket, REQUEST_LIMITER: {limit: async () => ({success: true})}};

  // 1. Default manifest only (no text)
  const res1: any = await handleMessage({
    jsonrpc: "2.0", id: 1, method: "tools/call",
    params: {name: "get_opportunity", arguments: {notice_id: SAMPLE_ID}},
  }, env);
  const data1 = res1.result.structuredContent;
  assert.equal(data1.found, true);
  assert.equal(data1.attachments.total_files, 2);
  assert.equal(data1.attachments.files[0].filename, "SOW_Cyber.pdf");
  assert.equal("text" in data1.attachments.files[0], false);
  assert.equal(data1.attachment_text, undefined);

  // 2. Single file chunked
  const res2: any = await handleMessage({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: {name: "get_opportunity", arguments: {notice_id: SAMPLE_ID, attachment_index: 0, attachment_offset: 0, attachment_max_chars: 120}},
  }, env);
  const data2 = res2.result.structuredContent;
  assert.equal(data2.attachment_text.filename, "SOW_Cyber.pdf");
  assert.equal(data2.attachment_text.has_more, true);
  assert.equal(data2.attachment_text.next_offset, 120);
  assert.match(data2.attachment_text.text, /• First item/);

  // 3. Notice without R2 object -> attachments: null, never errors
  const otherId = "a".repeat(32);
  raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'h2')`).run(
    otherId, "SOL-NO-ATT", "No Attachments", "Solicitation", "2026-12-10", "2026-12-10T12:00:00Z", "Desc.",
  );
  const res3: any = await handleMessage({
    jsonrpc: "2.0", id: 3, method: "tools/call",
    params: {name: "get_opportunity", arguments: {notice_id: otherId}},
  }, env);
  assert.equal(res3.result.isError, undefined);
  assert.equal(res3.result.structuredContent.attachments, null);
});

test("Explorer API /api/explorer/attachments/:noticeId serves manifest, single file, all=1, and clean 200 unavailable", async () => {
  const {db} = sqliteDb("schema.sql");
  const bucket = fakeR2({[`notices/${SAMPLE_ID}.json.gz`]: SAMPLE_BUNDLE});
  const makeReq = (path: string) => new Request(`https://sam.1102tools.com${path}`, {headers: {Origin: "https://1102tools.com"}});

  // Manifest
  const r1 = await handleExplorerApi(makeReq(`/api/explorer/attachments/${SAMPLE_ID}`), new URL(`https://sam.1102tools.com/api/explorer/attachments/${SAMPLE_ID}`), db, [], null, "test", undefined, undefined, undefined, bucket);
  assert.equal(r1.status, 200);
  assert.equal(r1.headers.get("Access-Control-Allow-Origin"), "https://1102tools.com");
  const j1: any = await r1.json();
  assert.equal(j1.available, true);
  assert.equal(j1.total_files, 2);
  assert.equal("text" in j1.files[0], false);

  // Single file by index
  const r2 = await handleExplorerApi(makeReq(`/api/explorer/attachments/${SAMPLE_ID}?file=1`), new URL(`https://sam.1102tools.com/api/explorer/attachments/${SAMPLE_ID}?file=1`), db, [], null, "test", undefined, undefined, undefined, bucket);
  assert.equal(r2.status, 200);
  const j2: any = await r2.json();
  assert.equal(j2.file.filename, "Pricing_Sheet.xlsx");
  assert.equal(j2.file.text, "CLIN 0001: Support Services\n\nTotal");

  // Single file by filename
  const r2b = await handleExplorerApi(makeReq(`/api/explorer/attachments/${SAMPLE_ID}?file=SOW_Cyber.pdf`), new URL(`https://sam.1102tools.com/api/explorer/attachments/${SAMPLE_ID}?file=SOW_Cyber.pdf`), db, [], null, "test", undefined, undefined, undefined, bucket);
  assert.equal(r2b.status, 200);
  const j2b: any = await r2b.json();
  assert.equal(j2b.file.index, 0);
  assert.match(j2b.file.text, /• First item/);

  // All files
  const r3 = await handleExplorerApi(makeReq(`/api/explorer/attachments/${SAMPLE_ID}?all=1`), new URL(`https://sam.1102tools.com/api/explorer/attachments/${SAMPLE_ID}?all=1`), db, [], null, "test", undefined, undefined, undefined, bucket);
  assert.equal(r3.status, 200);
  const j3: any = await r3.json();
  assert.equal(j3.available, true);
  assert.equal(j3.truncated, false);
  assert.equal(j3.files.length, 2);
  assert.match(j3.files[0].text, /• First item/);
  assert.equal(j3.files[1].text, "CLIN 0001: Support Services\n\nTotal");

  // Missing notice -> clean 200 {available: false, files: []}
  const missingId = "f".repeat(32);
  const r4 = await handleExplorerApi(makeReq(`/api/explorer/attachments/${missingId}`), new URL(`https://sam.1102tools.com/api/explorer/attachments/${missingId}`), db, [], null, "test", undefined, undefined, undefined, bucket);
  assert.equal(r4.status, 200);
  const j4: any = await r4.json();
  assert.equal(j4.available, false);
  assert.deepEqual(j4.files, []);

  // Bad notice ID -> 400
  const r5 = await handleExplorerApi(makeReq(`/api/explorer/attachments/not-a-hex-id`), new URL(`https://sam.1102tools.com/api/explorer/attachments/not-a-hex-id`), db, [], null, "test", undefined, undefined, undefined, bucket);
  assert.equal(r5.status, 400);
});

test("in-isolate bundle cache avoids repeat R2 fetches", async () => {
  clearAttachmentBundleCache();
  let gets = 0;
  const base = fakeR2({[`notices/${SAMPLE_ID}.json.gz`]: SAMPLE_BUNDLE});
  const countingBucket: AttachmentsBucket = {
    async get(key: string) {
      gets += 1;
      return base.get(key);
    },
  };
  const [a, b] = await Promise.all([
    fetchAttachmentBundle(countingBucket, SAMPLE_ID, {useMemCache: true}),
    fetchAttachmentBundle(countingBucket, SAMPLE_ID, {useMemCache: true}),
  ]);
  assert.ok(a && b);
  assert.equal(gets, 2); // concurrent reads are not shared between requests
  const c = await fetchAttachmentBundle(countingBucket, SAMPLE_ID, {useMemCache: true});
  assert.ok(c);
  assert.equal(gets, 2);
  clearAttachmentBundleCache();
});

test("Explorer attachments API caches in edge cache, supports ETag 304, and varies CORS by Origin", async () => {
  const {db} = sqliteDb("schema.sql");
  let gets = 0;
  const base = fakeR2({[`notices/${SAMPLE_ID}.json.gz`]: SAMPLE_BUNDLE});
  const countingBucket: AttachmentsBucket = {
    async get(key: string) {
      gets += 1;
      return base.get(key);
    },
  };
  const store = new Map<string, Response>();
  const fakeCache = {
    async match(k: Request) {
      const hit = store.get(k.url);
      return hit ? hit.clone() : undefined;
    },
    async put(k: Request, r: Response) {
      store.set(k.url, r.clone());
    },
  };
  const url = new URL(`https://sam.1102tools.com/api/explorer/attachments/${SAMPLE_ID}?file=0&max_chars=50000`);
  const r1 = await handleExplorerApi(new Request(url, {headers: {Origin: "https://1102tools.com"}}), url, db, [], null, "test", fakeCache, undefined, undefined, countingBucket);
  assert.equal(r1.status, 200);
  assert.equal(r1.headers.get("X-1102tools-Cache"), "miss");
  assert.equal(r1.headers.get("Access-Control-Allow-Origin"), "https://1102tools.com");
  const etag = r1.headers.get("ETag");
  assert.ok(etag);
  assert.equal(gets, 1);

  // Second request from a different allowed Origin hits edge cache with its own CORS header and 0 R2 gets
  const r2 = await handleExplorerApi(new Request(url, {headers: {Origin: "https://preview.1102tools.pages.dev"}}), url, db, [], null, "test", fakeCache, undefined, undefined, countingBucket);
  assert.equal(r2.status, 200);
  assert.equal(r2.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(r2.headers.get("Access-Control-Allow-Origin"), "https://preview.1102tools.pages.dev");
  assert.equal(gets, 1);

  // Conditional request with matching ETag returns 304 Not Modified
  const r3 = await handleExplorerApi(new Request(url, {headers: {Origin: "https://1102tools.com", "If-None-Match": etag}}), url, db, [], null, "test", fakeCache, undefined, undefined, countingBucket);
  assert.equal(r3.status, 304);
  assert.equal(r3.headers.get("X-1102tools-Cache"), "hit");
  assert.equal(r3.headers.get("Access-Control-Allow-Origin"), "https://1102tools.com");
  assert.equal(gets, 1);
});

test("get_opportunity emits a single clean note when attachment_index is requested on a notice with no R2 bundle", async () => {
  const {raw, db} = sqliteDb("schema.sql");
  raw.prepare("INSERT INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(
    JSON.stringify("2026-12-14T00:00:00Z"),
    JSON.stringify("2026-12-14"),
  );
  const otherId = "b".repeat(32);
  raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'h3')`).run(
    otherId, "SOL-NO-ATT-2", "No Attachments 2", "Solicitation", "2026-12-10", "2026-12-10T12:00:00Z", "Desc.",
  );
  const bucket = fakeR2({});
  const env: any = {DB: db, ENTITY_DB: db, ATTACHMENTS_R2: bucket, REQUEST_LIMITER: {limit: async () => ({success: true})}};
  const res: any = await handleMessage({
    jsonrpc: "2.0", id: 9, method: "tools/call",
    params: {name: "get_opportunity", arguments: {notice_id: otherId, attachment_index: 0}},
  }, env);
  const notes: string[] = res.result.structuredContent.notes;
  assert.ok(notes.some(n => /No extracted attachments are available/i.test(n)));
  assert.equal(notes.some(n => /Attachments and amendment documents are not included/i.test(n)), false);
});

test("get_opportunity never reports an attachment with no extracted text as ok (December 2026 wage determinations)", async () => {
  // The extractor stored image-less scanned PDFs as status "ok" with no text; the manifest showed
  // {"chars": 0, "status": "ok"} and no note, so an AI read the wage determination as empty.
  clearAttachmentBundleCache();
  const id = "0122245936834314b50b8a19caf9b4c7";
  const {raw, db} = sqliteDb("schema.sql");
  raw.prepare("INSERT INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(
    JSON.stringify("2026-12-14T00:00:00Z"),
    JSON.stringify("2026-12-14"),
  );
  raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'h1')`).run(id, "W912EP27QA001", "Janitorial", "Solicitation", "2026-12-10", "2026-12-10 12:00:00", "Desc.");
  const bundle: RawAttachmentBundle = {
    notice_id: id,
    extracted_at: "2026-12-14T05:00:00Z",
    total_links: 2,
    files: [
      {filename: "SOW.pdf", status: "ok", chars: 40, pdf_pages: 1, scanned_pages: 0, text: "--- Page 1 ---\nThe contractor shall clean."},
      {filename: "Wage Determination_Service Contract Act WD 2015-4547.pdf", status: "ok", chars: 0, pdf_pages: 10, scanned_pages: 0, text: ""},
    ],
    skipped: [],
  };
  const env: any = {DB: db, ENTITY_DB: db, ATTACHMENTS_R2: fakeR2({[`notices/${id}.json.gz`]: bundle}), REQUEST_LIMITER: {limit: async () => ({success: true})}};
  const res: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id}}}, env);
  const data = res.result.structuredContent;
  assert.equal(data.attachments.files[0].status, "ok");
  assert.equal(data.attachments.files[1].status, "no_text_extracted");
  assert.ok(data.notes.some((n: string) => /No text could be extracted from 1 of 2 attachments.*Wage Determination_Service Contract Act WD 2015-4547\.pdf.*sam\.gov/.test(n)), JSON.stringify(data.notes));

  const res2: any = await handleMessage({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id, attachment_index: 1}}}, env);
  assert.equal(res2.result.structuredContent.attachment_text.status, "no_text_extracted");
  assert.equal(res2.result.structuredContent.attachment_text.text, "");
});

test("get_opportunity labels attachment text that is glyph codes (December 2026 sweep: 509 wage determinations)", async () => {
  // Fonts with no character map extracted as ~45,000 characters of \x01\x02\x03... and were served as
  // status "ok", so an AI was handed noise as a complete wage determination.
  clearAttachmentBundleCache();
  const id = "f76802fe5e284bd38a745225befc8c28";
  const glyphs = "\u0001\n\u0002\u0003\u0004\u0005\u0006\u0007\u0003\u0002\u0008 \u000b\u0004\u0003\u000c\u0003\u0007\u0003\u0002\r\u0005\u000e\u000b\u0007".repeat(40);
  const {raw, db} = sqliteDb("schema.sql");
  raw.prepare("INSERT INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(
    JSON.stringify("2026-12-20T00:00:00Z"),
    JSON.stringify("2026-12-20"),
  );
  raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'h1')`).run(id, "N6247827Q0011", "Custodial", "Solicitation", "2026-12-10", "2026-12-10 12:00:00", "Desc.");
  const symbol = [..."SEE ADDENDUM IS CHECKED"].map(c => c === " " ? " " : String.fromCharCode(0xf000 + c.charCodeAt(0))).join("");
  const bundle: RawAttachmentBundle = {
    notice_id: id,
    extracted_at: "2026-12-20T05:00:00Z",
    total_links: 4,
    files: [
      {filename: "PWS.pdf", status: "ok", chars: 60, pdf_pages: 1, scanned_pages: 0, text: "--- Page 1 ---\nThe contractor shall clean all restrooms daily."},
      {filename: "WD - 2015-5689 - Honolulu County.pdf", status: "ok", chars: 45234, pdf_pages: 2, scanned_pages: 0, text: `--- Page 1 ---\n${glyphs}\n\n--- Page 2 ---\n${glyphs}`},
      {filename: "Attach 6_FOOD DEFENSE CHECKLIST.pdf", status: "ok_ocr", chars: 9000, pdf_pages: 2, scanned_pages: 1, text: `--- Page 1 ---\nFOOD DEFENSE CHECKLIST March 19, 2020 BACKGROUND INFORMATION\n\n--- Page 2 ---\n${glyphs}`},
      {filename: "SF 1449.pdf", status: "ok", chars: 30, pdf_pages: 1, scanned_pages: 0, text: `--- Page 1 ---\n${symbol}`},
    ],
    skipped: [],
  };
  const env: any = {DB: db, ENTITY_DB: db, ATTACHMENTS_R2: fakeR2({[`notices/${id}.json.gz`]: bundle}), REQUEST_LIMITER: {limit: async () => ({success: true})}};
  const res: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id}}}, env);
  const data = res.result.structuredContent;
  assert.deepEqual(data.attachments.files.map((f: any) => f.status), ["ok", "no_text_extracted", "partly_unreadable", "ok"]);
  assert.equal(data.attachments.files[1].chars, 0);
  assert.ok(data.notes.some((n: string) => /No text could be extracted from 1 of 4 attachments.*WD - 2015-5689.*sam\.gov/.test(n)), JSON.stringify(data.notes));
  assert.ok(data.notes.some((n: string) => /Some pages of 1 of 4 attachments have no extracted text.*FOOD DEFENSE CHECKLIST.*sam\.gov/.test(n)), JSON.stringify(data.notes));

  const res2: any = await handleMessage({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id, attachment_index: 2}}}, env);
  const slice = res2.result.structuredContent.attachment_text;
  assert.equal(slice.status, "partly_unreadable");
  assert.match(slice.text, /^--- Page 1 ---\nFOOD DEFENSE CHECKLIST[\s\S]*--- Page 2 ---\n\[Unreadable text removed/);
  // Page ranges still work on cleaned text.
  const res2b: any = await handleMessage({jsonrpc: "2.0", id: 4, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id, attachment_index: 0}}}, env);
  assert.equal(res2b.result.structuredContent.attachment_text.text, "--- Page 1 ---\nThe contractor shall clean all restrooms daily.");
  assert.doesNotMatch(slice.text, /[\u0001-\u0008]/);

  // Symbol-encoded fonts (U+F000 + ASCII) are shifted back to readable text.
  const res3: any = await handleMessage({jsonrpc: "2.0", id: 3, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id, attachment_index: 3}}}, env);
  assert.match(res3.result.structuredContent.attachment_text.text, /SEE ADDENDUM IS CHECKED/);
});

test("cleanAttachmentText keeps readable text that has a few stray glyph codes or bullets", () => {
  const text = "--- Page 1 ---\n4.\u0003 Statutory Authority Permitting Other than Full and Open Competition: 41 U.S.C. 3304(a)(1).\n\uf0b7 The contractor shall provide all labor, materials and equipment.";
  const out = cleanAttachmentText(text);
  assert.match(out, /Statutory Authority/);
  assert.match(out, /• The contractor shall/);
  assert.doesNotMatch(out, /Unreadable text removed/);
});

test("get_opportunity flags PDFs whose image-less pages were never OCRed (December 2026 sweep: 768 files)", async () => {
  // Before December 21, 2026 the extractor OCRed only pages that listed an image and dropped the rest:
  // a 110-page solicitation kept 2 pages of text and was served as "ok".
  clearAttachmentBundleCache();
  const id = "5a0c3f0d8e2b4f6a9c1d2e3f4a5b6c7d";
  const {raw, db} = sqliteDb("schema.sql");
  raw.prepare("INSERT INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(
    JSON.stringify("2026-12-20T00:00:00Z"),
    JSON.stringify("2026-12-20"),
  );
  raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'h1')`).run(id, "W50S9E26BA002", "Repair", "Solicitation", "2026-12-10", "2026-12-10 12:00:00", "Desc.");
  const bundle: RawAttachmentBundle = {
    notice_id: id,
    extracted_at: "2026-12-14T05:00:00Z",
    total_links: 3,
    files: [
      {filename: "W50S9E26BA002 Solicitation.pdf", status: "ok", chars: 90, pdf_pages: 110, scanned_pages: 0, text: "--- Page 1 ---\nSOLICITATION, OFFER AND AWARD\n\n--- Page 2 ---\nSECTION B - SUPPLIES OR SERVICES"},
      // The current extractor tried OCR on every empty page (scanned_pages), so its blank pages are fine.
      {filename: "Scanned SOW.pdf", status: "ok_ocr", chars: 60, pdf_pages: 3, scanned_pages: 2, text: "--- Page 1 ---\nSTATEMENT OF WORK\n\n--- Page 2 ---\nThe contractor shall repair the roof."},
      {filename: "PWS.pdf", status: "ok", chars: 60, pdf_pages: 2, scanned_pages: 0, text: "--- Page 1 ---\nPerformance work statement\n\n--- Page 2 ---\nTasks"},
      // OCR was tried on all 10 pages but only 2 have text: pages lost to OCR time-outs, not blank.
      {filename: "Medical Staff Bylaws.pdf", status: "ok_ocr", chars: 60, pdf_pages: 10, scanned_pages: 10, text: "--- Page 1 ---\nBYLAWS\n\n--- Page 2 ---\nARTICLE I"},
    ],
    skipped: [],
  };
  const env: any = {DB: db, ENTITY_DB: db, ATTACHMENTS_R2: fakeR2({[`notices/${id}.json.gz`]: bundle}), REQUEST_LIMITER: {limit: async () => ({success: true})}};
  const res: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id}}}, env);
  const data = res.result.structuredContent;
  assert.deepEqual(data.attachments.files.map((f: any) => f.status), ["partly_unreadable", "ok_ocr", "ok", "partly_unreadable"]);
  assert.ok(data.notes.some((n: string) => /Some pages of 2 of 4 attachments have no extracted text.*W50S9E26BA002 Solicitation\.pdf; Medical Staff Bylaws\.pdf.*sam\.gov/.test(n)), JSON.stringify(data.notes));
  const res2: any = await handleMessage({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id, attachment_index: 0}}}, env);
  assert.equal(res2.result.structuredContent.attachment_text.status, "partly_unreadable");
});

test("get_opportunity says when a bundle stopped at the time limit or skipped files (December 2026 sweep: 205-link notice)", async () => {
  // A 205-link notice hit the per-notice time limit after 148 files. The answer said "9 of 148 attachments"
  // and nothing about the 56 links never read or the oversized drawing set, so the bundle looked complete.
  clearAttachmentBundleCache();
  const id = "69f715478a7e498ea844802a588fe4bd";
  const {raw, db} = sqliteDb("schema.sql");
  raw.prepare("INSERT INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(
    JSON.stringify("2026-12-20T00:00:00Z"),
    JSON.stringify("2026-12-20"),
  );
  raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'h1')`).run(id, "N4008527R0001", "HVAC repair", "Solicitation", "2026-12-20", "2026-12-20 12:00:00", "Desc.");
  const bundle: RawAttachmentBundle = {
    notice_id: id,
    extracted_at: "2026-12-21T04:04:00Z",
    total_links: 205,
    files: [
      {filename: "4153020.pdf", status: "ok_ocr", chars: 40, pdf_pages: 1, scanned_pages: 1, text: "--- Page 1 ---\nMECHANICAL DEMOLITION PLAN"},
      {filename: "SOW.pdf", status: "ok", chars: 30, pdf_pages: 1, scanned_pages: 0, text: "--- Page 1 ---\nStatement of work"},
    ],
    skipped: [
      {filename: "DrawingsAsOne.pdf", status: "skipped_oversized"},
      {status: "notice_time_capped", remaining_links: 56},
    ],
  };
  const env: any = {DB: db, ENTITY_DB: db, ATTACHMENTS_R2: fakeR2({[`notices/${id}.json.gz`]: bundle}), REQUEST_LIMITER: {limit: async () => ({success: true})}};
  const res: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id}}}, env);
  const notes: string[] = res.result.structuredContent.notes;
  assert.ok(notes.some(n => /56 more attachment links .*not read yet.*sam\.gov/.test(n)), JSON.stringify(notes));
  assert.ok(notes.some(n => /1 attachment could not be extracted.*DrawingsAsOne\.pdf.*attachments\.skipped/.test(n)), JSON.stringify(notes));

  // A link that failed for a temporary reason is named by its link number (December 2026 sweep: such links
  // were left out of the bundle entirely, so the answer read as complete).
  clearAttachmentBundleCache();
  const env3: any = {...env, ATTACHMENTS_R2: fakeR2({[`notices/${id}.json.gz`]: {...bundle, skipped: [{url_idx: 3, status: "transient_dl_http_503"}]}})};
  const res3: any = await handleMessage({jsonrpc: "2.0", id: 3, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id}}}, env3);
  const notes3: string[] = res3.result.structuredContent.notes;
  assert.ok(notes3.some(n => /1 attachment could not be extracted \(attachment link 4;/.test(n)), JSON.stringify(notes3));
  assert.ok(notes3.some(n => /temporary reason .*retried on later runs while the notice is active/.test(n)), JSON.stringify(notes3));

  // A complete bundle with nothing skipped gets no such notes.
  clearAttachmentBundleCache();
  const env2: any = {...env, ATTACHMENTS_R2: fakeR2({[`notices/${id}.json.gz`]: {...bundle, skipped: []}})};
  const res2: any = await handleMessage({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id}}}, env2);
  assert.ok(!res2.result.structuredContent.notes.some((n: string) => /not read yet|could not be extracted/.test(n)), JSON.stringify(res2.result.structuredContent.notes));
});

test("get_opportunity labels XFA forms and PDF portfolios whose text is only 'open in Adobe Reader' (December 2026 sweep: ~300 files)", async () => {
  // 197 cached dynamic (XFA) forms (DD 254s, CDRLs, Q&As) and ~110 PDF portfolios (DLA RFQs, CDRLs, drawings)
  // were "ok" with only the viewer's placeholder message as their text.
  clearAttachmentBundleCache();
  const id = "6c4f1244ccee458eb804997fa24b21c1";
  const {raw, db} = sqliteDb("schema.sql");
  raw.prepare("INSERT INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(
    JSON.stringify("2026-12-20T00:00:00Z"),
    JSON.stringify("2026-12-20"),
  );
  raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'h1')`).run(id, "SPRTA127Q2486", "Valve", "Solicitation", "2026-12-10", "2026-12-10 12:00:00", "Desc.");
  const xfa = "--- Page 1 ---\nPlease wait... \n  \nIf this message is not eventually replaced by the proper contents of the document, your PDF \nviewer may not be able to display this type of document. \n  \nYou can upgrade to the latest version of Adobe Reader for Windows®, Mac, or Linux® by \nvisiting  http://www.adobe.com/go/reader_download.";
  const portfolio = "--- Page 1 ---\nFor the best experience, open this PDF portfolio in  \nAcrobat X or Adobe Reader X, or later.  \nGet Adobe Reader Now!";
  const bundle: RawAttachmentBundle = {
    notice_id: id,
    extracted_at: "2026-12-14T05:00:00Z",
    total_links: 4,
    files: [
      {filename: "Attachment 2 - DD_254_Draft.pdf", status: "ok", chars: 713, pdf_pages: 1, scanned_pages: 0, text: xfa},
      {filename: "SPRTA1-27-Q-2486.pdf", status: "ok", chars: 131, pdf_pages: 1, scanned_pages: 0, text: portfolio},
      {filename: "Mixed.pdf", status: "ok", chars: 900, pdf_pages: 2, scanned_pages: 0, text: `--- Page 1 ---\nSECTION C - STATEMENT OF WORK\n\n${portfolio.replace("Page 1", "Page 2")}`},
      // What the fixed extractor stores for an XFA form: no placeholder, the form's text.
      {filename: "CDRL.pdf", status: "ok", chars: 200, pdf_pages: 1, scanned_pages: 0, text: "--- Page 1 ---\n[Dynamic (XFA) form: this page only tells viewers to open it in Adobe Reader; the form's text is under \"Form content\" below.]\n\n=== Form content (dynamic XFA form; layout not kept) ===\nCONTRACT DATA REQUIREMENTS LIST"},
    ],
    skipped: [],
  };
  const env: any = {DB: db, ENTITY_DB: db, ATTACHMENTS_R2: fakeR2({[`notices/${id}.json.gz`]: bundle}), REQUEST_LIMITER: {limit: async () => ({success: true})}};
  const res: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id}}}, env);
  const data = res.result.structuredContent;
  assert.deepEqual(data.attachments.files.map((f: any) => [f.status, f.chars > 0]), [
    ["no_text_extracted", false], ["no_text_extracted", false], ["partly_unreadable", true], ["ok", true]]);
  assert.ok(data.notes.some((n: string) => /No text could be extracted from 2 of 4 attachments.*Adobe Reader.*DD_254_Draft\.pdf; SPRTA1-27-Q-2486\.pdf.*sam\.gov/.test(n)), JSON.stringify(data.notes));
  assert.ok(data.notes.some((n: string) => /Some pages of 1 of 4 attachments.*Mixed\.pdf/.test(n)), JSON.stringify(data.notes));
  const res2: any = await handleMessage({jsonrpc: "2.0", id: 2, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id, attachment_index: 2}}}, env);
  const slice = res2.result.structuredContent.attachment_text;
  assert.equal(slice.status, "partly_unreadable");
  assert.match(slice.text, /SECTION C/);
  assert.match(slice.text, /only tells viewers to open the file in Adobe Reader/);
  assert.doesNotMatch(slice.text, /Get Adobe Reader Now/);
});

test("get_opportunity names attachments the extractor could not open at all (December 2026 sweep: .doc, .pptx, damaged files)", async () => {
  // 145 .doc, 121 .pptx, 41 .xls and 72 damaged or mislabeled DOCX/XLSX files sit in bundles with an error
  // status and no text; the notes counted only empty PDFs, so "No text ... from 1 of 4" read as the whole gap.
  clearAttachmentBundleCache();
  const id = "59ce2f3e4389418aa4204da4f4c102d6";
  const {raw, db} = sqliteDb("schema.sql");
  raw.prepare("INSERT INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(
    JSON.stringify("2026-12-20T00:00:00Z"),
    JSON.stringify("2026-12-20"),
  );
  raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'h1')`).run(id, "N6264926RA037", "Repair", "Solicitation", "2026-12-10", "2026-12-10 12:00:00", "Desc.");
  const bundle: RawAttachmentBundle = {
    notice_id: id,
    extracted_at: "2026-12-14T05:00:00Z",
    total_links: 5,
    files: [
      {filename: "RFP.pdf", status: "ok", chars: 40, pdf_pages: 1, scanned_pages: 0, text: "--- Page 1 ---\nSECTION L - INSTRUCTIONS"},
      {filename: "Scan.pdf", status: "needs_ocr", chars: 0, pdf_pages: 1, scanned_pages: 1, text: ""},
      {filename: "Attachment J2 - Past Performance Questionnaire.doc", status: "legacy_office_skipped:.doc", chars: 0, pdf_pages: 0, scanned_pages: 0, text: ""},
      {filename: "Product Description.docx", status: "docx_error:BadZipFile", chars: 0, pdf_pages: 0, scanned_pages: 0, text: ""},
      {filename: "Briefing.pptx", status: "legacy_office_skipped:.pptx", chars: 0, pdf_pages: 0, scanned_pages: 0, text: ""},
    ],
    skipped: [],
  };
  const env: any = {DB: db, ENTITY_DB: db, ATTACHMENTS_R2: fakeR2({[`notices/${id}.json.gz`]: bundle}), REQUEST_LIMITER: {limit: async () => ({success: true})}};
  const res: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id}}}, env);
  const notes: string[] = res.result.structuredContent.notes;
  assert.ok(notes.some(n => /No text could be extracted from 1 of 5 attachments.*Scan\.pdf/.test(n)), JSON.stringify(notes));
  assert.ok(notes.some(n => /3 of 5 attachments were not read at all.*Past Performance Questionnaire\.doc; Product Description\.docx; Briefing\.pptx.*sam\.gov/.test(n)), JSON.stringify(notes));
  assert.ok(!notes.some(n => /not read at all.*RFP\.pdf/.test(n)), JSON.stringify(notes));
});

test("get_opportunity says when OCR text reads as drawing noise (December 2026 sweep: 69f71547 drawings)", async () => {
  clearAttachmentBundleCache();
  const id = "69f71547aaaaaaaaaaaaaaaaaaaaaaaa";
  const {raw, db} = sqliteDb("schema.sql");
  raw.prepare("INSERT INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run(
    JSON.stringify("2026-12-20T00:00:00Z"),
    JSON.stringify("2026-12-20"),
  );
  raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, ?, ?, ?, ?, ?, 1, ?, 'h1')`).run(id, "N4008527R0001", "HVAC repair", "Solicitation", "2026-12-10", "2026-12-10 12:00:00", "Desc.");
  const bundle: RawAttachmentBundle = {
    notice_id: id,
    extracted_at: "2026-12-21T05:00:00Z",
    total_links: 2,
    files: [
      {filename: "SOW.pdf", status: "ok", chars: 40, pdf_pages: 1, scanned_pages: 0, text: "--- Page 1 ---\nSTATEMENT OF WORK"},
      {filename: "M-101.pdf", status: "ok_ocr_noisy", chars: 60, pdf_pages: 1, scanned_pages: 1, extractor_version: 2,
        text: "--- Page 1 ---\n| ae NR 18 2 Slo [Bly _ 0 : yt |\n\n--- [OCR text on page 1 looks like drawing or image noise (few real words); it is unreliable — open original on SAM.gov] ---"},
    ],
    skipped: [],
  };
  const env: any = {DB: db, ENTITY_DB: db, ATTACHMENTS_R2: fakeR2({[`notices/${id}.json.gz`]: bundle}), REQUEST_LIMITER: {limit: async () => ({success: true})}};
  const res: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_opportunity", arguments: {notice_id: id}}}, env);
  const sc = res.result.structuredContent;
  assert.equal(sc.attachments.files[1].status, "ok_ocr_noisy");
  assert.ok(sc.notes.some((n: string) => /OCR text of 1 of 2 attachments reads mostly as drawing or image noise.*M-101\.pdf/.test(n)), JSON.stringify(sc.notes));
  assert.ok(!sc.notes.some((n: string) => /not read at all/.test(n)), JSON.stringify(sc.notes));
});
