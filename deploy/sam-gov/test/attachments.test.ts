import assert from "node:assert/strict";
import test from "node:test";
import {gzipSync} from "node:zlib";
import {DatabaseSync} from "node:sqlite";
import {readFileSync} from "node:fs";
import {
  cleanAttachmentText,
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
