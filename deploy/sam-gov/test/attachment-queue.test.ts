// December 2026 sweep (attachments, owner-approved fixes): blank pages of a complete OCR file were flagged as
// "pages never OCRed"; drawing OCR noise was served as clean "ok_ocr"; get_data_status said nothing about
// attachment freshness or coverage; and get_opportunity answers stayed cached for up to an hour after new
// attachment text landed.
import assert from "node:assert/strict";
import test from "node:test";
import {gzipSync} from "node:zlib";
import {
  attachmentCoverage,
  buildAttachmentManifest,
  clearAttachmentBundleCache,
  pagesNeverRead,
  cleanAttachmentTextDetailed,
  type AttachmentsBucket,
  type RawAttachmentBundle,
} from "../src/attachments.ts";
import {handleMessage} from "../src/index.ts";

function bucket(objects: Record<string, unknown>, gzipped = new Set<string>()): AttachmentsBucket & {gets: string[]} {
  const gets: string[] = [];
  return {
    gets,
    async get(key: string) {
      gets.push(key);
      if (!(key in objects)) return null;
      const raw = Buffer.from(JSON.stringify(objects[key]), "utf8");
      const bytes = gzipped.has(key) ? gzipSync(raw) : raw;
      return {body: new ReadableStream<Uint8Array>({start(c) { c.enqueue(new Uint8Array(bytes)); c.close(); }})};
    },
  };
}

test("a complete OCR file from the current extractor is not flagged for its blank pages", () => {
  // 10 pages, all OCRed, 4 blank: the old check (5+ pages without text and 25%) does not apply.
  const text = [1, 2, 3, 4, 5, 6].map(n => `--- Page ${n} ---\nSHEET ${n}`).join("\n\n");
  const cleaned = cleanAttachmentTextDetailed(text);
  assert.equal(pagesNeverRead({pdf_pages: 12, scanned_pages: 12, extractor_version: 2}, cleaned), 0);
  // Files from before version 2 keep the check: their OCR could drop pages without a note.
  assert.equal(pagesNeverRead({pdf_pages: 12, scanned_pages: 12}, cleaned), 6);
  const bundle: RawAttachmentBundle = {notice_id: "x", files: [{filename: "Drawings.pdf", status: "ok_ocr", pdf_pages: 12, scanned_pages: 12, extractor_version: 2, text}]};
  assert.equal(buildAttachmentManifest(bundle).files[0].status, "ok_ocr");
});

const STATUS = {
  last_run_at: "2026-12-21T12:04:12Z", ok: true, notices_total: 9614, files_total: 43886, newest_posted_date: "2026-12-21",
  coverage_from: "2026-09-22", retention_days: 90, extractor_version: 2, queue_pending: 412, queue_oldest_days: 0.5,
  incomplete_notices: 3, files_to_reextract: 1900, bundles_unindexed: 5000, changed_at: "2026-12-21T12:04:12Z",
};

test("attachment coverage reports freshness, the oldest posted date kept and what is still being read", async () => {
  const now = new Date("2026-12-21T14:00:00Z");
  const cov: any = await attachmentCoverage(bucket({"_status.json": STATUS}), now);
  assert.equal(cov.available, true);
  assert.equal(cov.stale, false);
  assert.equal(cov.run_age_hours, 1.9);
  assert.equal(cov.coverage_from, "2026-09-22");
  assert.match(cov.coverage, /active notices posted in the last 90 days \(oldest kept: 2026-09-22\); attachments of archived notices/);
  assert.deepEqual(cov.retry_queue, {pending: 412, oldest_days: 0.5, incomplete_notices: 3, files_to_reextract: 1900, bundles_unindexed: 5000});
  assert.ok(cov.notes.some((n: string) => /412 notices on the retry queue, 3 with attachment links not read yet, 5000 older bundles/.test(n)), JSON.stringify(cov.notes));
  const late: any = await attachmentCoverage(bucket({"_status.json": {...STATUS, last_run_at: "2026-12-20T10:00:00Z"}}), now);
  assert.equal(late.stale, true);
  assert.ok(late.notes.some((n: string) => /last ran 28 hours ago/.test(n)));
  const bad: any = await attachmentCoverage(bucket({"_status.json": {...STATUS, ok: false, last_error: "r2_failed=2"}}), now);
  assert.ok(bad.stale && bad.notes.some((n: string) => /reported a problem: r2_failed=2/.test(n)));
  const none: any = await attachmentCoverage(bucket({}), now);
  assert.equal(none.available, false);
});

function countingDb() {
  const db = {queries: 0, prepare: (sql: string) => ({bind: () => ({all: async () => {
    if (/key = 'loaded_at'/.test(sql)) return {results: [{loaded_at: JSON.stringify("2026-12-21T04:16:07Z"), loading_started_at: null}]};
    db.queries++;
    if (/load_status/.test(sql) && /SELECT key, value/.test(sql)) return {results: [{key: "file_date", value: JSON.stringify("2026-12-21")}, {key: "loaded_at", value: JSON.stringify("2026-12-21T04:16:07Z")}]};
    return {results: [{file_date_json: JSON.stringify("2026-12-21"), related_json: "[]", related_total: 0, notice_id: null}]};
  }})})};
  return db;
}

function memoryCache() {
  const store = new Map<string, string>();
  return {
    store,
    match: async (key: Request) => (store.has(key.url) ? new Response(store.get(key.url)) : undefined),
    put: async (key: Request, response: Response) => { store.set(key.url, await response.text()); },
  };
}

const call = (name: string, args: Record<string, unknown>, id = 1) => ({jsonrpc: "2.0", id, method: "tools/call", params: {name, arguments: args}});

test("get_data_status includes attachment freshness and coverage", async () => {
  const db = countingDb();
  const res: any = await handleMessage(call("get_data_status", {}), {DB: db, ENTITY_DB: db, ATTACHMENTS_R2: bucket({"_status.json": STATUS})} as any);
  const att = res.result.structuredContent.attachments;
  assert.ok(att && att.available === true, JSON.stringify(res.result.structuredContent).slice(0, 500));
  assert.equal(att.newest_posted_date, "2026-12-21");
  assert.equal(att.retry_queue.pending, 412);
});

test("a cached get_opportunity answer is not served after new attachment text lands", async () => {
  clearAttachmentBundleCache();
  const db = countingDb();
  const cache = memoryCache();
  const objects: Record<string, unknown> = {"_status.json": {...STATUS}};
  const env: any = {DB: db, ENTITY_DB: db, ANSWER_CACHE: cache, RELEASE_SHA: "r1", ATTACHMENTS_R2: bucket(objects)};
  const id = "a".repeat(32);
  await handleMessage(call("get_opportunity", {notice_id: id}), env);
  const hit: any = {};
  await handleMessage(call("get_opportunity", {notice_id: id}, 2), env, hit);
  assert.equal(hit.cache, "hit");
  objects["_status.json"] = {...STATUS, changed_at: "2026-12-21T16:03:00Z"};
  const after: any = {};
  await handleMessage(call("get_opportunity", {notice_id: id}, 3), env, after);
  assert.equal(after.cache, "miss");
});
