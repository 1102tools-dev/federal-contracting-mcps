import assert from "node:assert/strict";
import test from "node:test";
import {gzipSync} from "node:zlib";
import {DatabaseSync} from "node:sqlite";
import {readFileSync} from "node:fs";
import {
  buildAttachmentAllFiles,
  buildAttachmentManifest,
  CHECKBOX_NOTE,
  cleanAttachmentTextDetailed,
  extractAttachmentFileSlice,
  IMAGE_PAGE_TEXT,
  OLDER_READER_NOTE,
  UNREADABLE_PAGE_TEXT,
  type RawAttachmentFile,
} from "../src/attachments.ts";
import {boxHealth} from "../src/box-first.ts";
import {handleMessage} from "../src/index.ts";

/** One file's notes, the same in the manifest entry and with its text. */
function notesOf(file: Partial<RawAttachmentFile>): string[] | undefined {
  const bundle = {notice_id: "a", files: [{filename: "f", status: "ok", ...file}]};
  const slice = extractAttachmentFileSlice(bundle, {index: 0}, {offset: 5, maxChars: 100})!;
  const entry = buildAttachmentManifest(bundle).files[0];
  assert.deepEqual(entry.notes, slice.notes);
  assert.equal("notes" in slice, slice.notes !== undefined);
  return slice.notes;
}

const PAGES = "--- Page 1 ---\nWage determination\n\n--- Page 2 ---\nOccupation codes and rates";

test("a file with pages read by OCR says how many", () => {
  assert.deepEqual(notesOf({status: "ok_ocr", pdf_pages: 5, scanned_pages: 2, text: PAGES}),
    ["[2 of this file's 5 pages were read from images, and this text does not say which. Check figures against the original file.]"]);
  for (const status of ["ok_ocr", "ok_ocr_noisy", "ok_ocr_partial"]) {
    assert.deepEqual(notesOf({status, pdf_pages: 2, scanned_pages: 2, text: PAGES}),
      ["[2 of this file's 2 pages were read from images, and this text does not say which. Check figures against the original file.]"]);
  }
});

test("a scanned file whose pages say so themselves needs no note on the file", () => {
  const labeled = PAGES.replace(/ ---\n/g, ` ---\n${IMAGE_PAGE_TEXT}\n`);
  assert.equal(notesOf({status: "ok_ocr", pdf_pages: 2, scanned_pages: 2, text_rev: 1, text: labeled}), undefined);
  assert.match(cleanAttachmentTextDetailed(labeled).text, /^--- Page 1 ---\n\[This page was read from an image\. Check figures/);
  // Corrected, but with only some pages scanned: no labels, so the note stays. Words that only quote the label change nothing.
  for (const text of [PAGES, `${PAGES}\n${IMAGE_PAGE_TEXT}`]) {
    assert.match(notesOf({status: "ok_ocr", pdf_pages: 5, scanned_pages: 2, text_rev: 1, text})![0], /^\[2 of this file's 5 pages/);
  }
});

test("pages stored with the unreadable-page text count as unreadable, as when the server put it there", () => {
  const codes = "\u0001\u0002\u0003\u0004\u0005 ".repeat(10);
  const statusOf = (text: string) => buildAttachmentManifest({notice_id: "a", files: [{filename: "f.pdf", status: "ok", pdf_pages: 2, text}]}).files[0].status;
  for (const [first, status] of [["Readable", "partly_unreadable"], [codes, "no_text_extracted"]]) {
    const text = `--- Page 1 ---\n${first}\n\n--- Page 2 ---\n${codes}`;
    const stored = text.replaceAll(codes, UNREADABLE_PAGE_TEXT);
    assert.deepEqual(cleanAttachmentTextDetailed(stored), cleanAttachmentTextDetailed(text));
    assert.deepEqual([statusOf(stored), statusOf(text)], [status, status]);
  }
  assert.deepEqual(cleanAttachmentTextDetailed(UNREADABLE_PAGE_TEXT), cleanAttachmentTextDetailed(codes));
});

test("no OCR note without OCR text or without page counts", () => {
  assert.equal(notesOf({status: "ok", pdf_pages: 2, scanned_pages: 0, text: PAGES}), undefined);
  // OCR tried two blank pages and read nothing.
  assert.equal(notesOf({status: "ok", pdf_pages: 4, scanned_pages: 2, text: PAGES}), undefined);
  assert.equal(notesOf({status: "ok_ocr", text: PAGES}), undefined);
  assert.equal(notesOf({status: "ok_ocr", pdf_pages: 2, scanned_pages: 0, text: PAGES}), undefined);
  assert.equal(notesOf({status: "ok_ocr", pdf_pages: 2, scanned_pages: 2, text: ""}), undefined);
});

const SF30 = `--- Page 1 ---
AMENDMENT OF SOLICITATION/MODIFICATION OF CONTRACT
11. THIS ITEM ONLY APPLIES TO AMENDMENTS OF SOLICITATIONS
The above numbered solicitation is amended as set forth in Item 14. The hour and date specified for receipt of Offers
is extended.
is not extended.
(X)
13. THIS ITEM APPLIES ONLY TO MODIFICATIONS OF CONTRACTS/ORDERS.
STANDARD FORM 30 (REV. 11/2016)`;
const SF1449 = `--- Page 1 ---
SOLICITATION/CONTRACT/ORDER FOR COMMERCIAL PRODUCTS AND COMMERCIAL SERVICES
OFFEROR TO COMPLETE BLOCKS 12, 17, 23, 24, & 30
10. THIS ACQUISITION IS
UNRESTRICTED OR
SET ASIDE:
STANDARD FORM 1449 (REV. 11/2021)`;
const DD254 = `--- Page 1 ---
DEPARTMENT OF DEFENSE
CONTRACT SECURITY CLASSIFICATION SPECIFICATION
2. THIS SPECIFICATION IS FOR: (X and complete as applicable.)
10. CONTRACTOR WILL REQUIRE ACCESS TO:`;

test("SF 30, SF 1449 and DD 254 say the checked boxes are not shown", () => {
  assert.equal(CHECKBOX_NOTE, "[This form has checkboxes. This text lists every option and does not show which boxes are checked. Open the original file to see the selections.]");
  for (const text of [SF30, SF1449, DD254]) assert.deepEqual(notesOf({text}), [CHECKBOX_NOTE]);
});

test("a document that only names a form gets no checkbox note", () => {
  for (const text of [
    "Offerors shall complete the SF 1449 and return Standard Form 30 for each amendment.",
    "Submit Standard Form 1449, Solicitation/Contract/Order for Commercial Items. This acquisition is unrestricted or set aside.",
    "Acknowledge each SF 30, Amendment of Solicitation/Modification of Contract. The DD Form 254, Contract Security Classification Specification, is Attachment 4.",
    `${"Statement of work. ".repeat(400)}\n${SF1449}`,
  ]) assert.equal(notesOf({text}), undefined, text.slice(0, 60));
});

test("a form whose text does show its marks gets no checkbox note", () => {
  assert.equal(notesOf({text: SF30.replace("is extended.", "[X] is extended.")}), undefined);
  assert.equal(notesOf({text: SF30.replace("is not extended.", "\u2612 is not extended.")}), undefined);
  assert.equal(notesOf({text: SF1449.replace("UNRESTRICTED OR", "X UNRESTRICTED OR")}), undefined);
  assert.equal(notesOf({text: `${DD254}\n\n=== Form content (dynamic XFA form; layout not kept) ===\nNo: 0\nYes: 1`}), undefined);
});

const down = (text: string, by: number) => text.replace(/[!-~]/g, ch => String.fromCharCode(ch.charCodeAt(0) - by));
const SENTENCE = "Remove and salvage headgates. The Contractor shall provide all work required for the project and submit the schedule with each page. ";

test("pages of coded letters are hidden with the unreadable-page text", () => {
  assert.match(down(SENTENCE, 29), /^5HPRYH DQG VDOYDJH KHDGJDWHV/);
  for (const by of [28, 29]) {
    const out = cleanAttachmentTextDetailed(`--- Page 1 ---\nREADABLE FIRST PAGE\n\n--- Page 2 ---\n${down(SENTENCE.repeat(3), by).replace(/[\u0001-\u001f]/g, "")}`);
    assert.equal(out.text, `--- Page 1 ---\nREADABLE FIRST PAGE\n\n--- Page 2 ---\n${UNREADABLE_PAGE_TEXT}`);
    assert.equal(out.unreadable_pages, 1);
  }
  // Letters that stand for other letters with no fixed step, on a page with a few control characters.
  const scrambled = `${"LNEDNL jTSFGDL BCGVJW KLDCN BCDFGHK ".repeat(12)}\u0001\u0002\u0003\u0004\u0005`;
  assert.equal(cleanAttachmentTextDetailed(`--- Page 1 ---\nREADABLE\n--- Page 2 ---\n${scrambled}`).unreadable_pages, 1);
});

test("a page of words with control codes is shown with spaces for them", () => {
  const spaceless = "Appendix A\u0003\nExisting\u0003Site\u0003Information,\u0003Final\u0003Report\u0003(Part\u00032)\nProposed\u0003parking\u0003layout\u0003shown\u0003in\u0003blue";
  const footer = down("Downloaded by library patron on 5 May 2026. ", 28).replace(/ /g, "\u0004").repeat(2);
  for (const page of [spaceless, `${SENTENCE.repeat(3)}\n${footer}`]) {
    const shown = page.replace(/[\u0001-\u0008\u000e-\u001f]/g, " ").replace(/ +\n/g, "\n").trim();
    assert.deepEqual(cleanAttachmentTextDetailed(`--- Page 1 ---\n${page}`), {text: `--- Page 1 ---\n${shown}`, unreadable_pages: 0, page_markers: 1});
    assert.deepEqual(cleanAttachmentTextDetailed(page), {text: shown, unreadable_pages: 0, page_markers: 0});
  }
  // A coded page with a few lines of words stays hidden.
  assert.equal(cleanAttachmentTextDetailed(`${down(SENTENCE.repeat(3), 29)}\n${SENTENCE}`).text, "");
  assert.equal(cleanAttachmentTextDetailed(`${SENTENCE}\n${"\u0001\u0002\u0003".repeat(100)}`).text, "");
});

test("drawings, part tables, equipment tables and partly coded pages stay", () => {
  for (const page of [
    "WSHP-101B WSHP-102B MTR-52211 VFD RSPH-MCC-P1 (3) 400 MCM #1/0 GRD FCU-124 4.3LPM 18CHWS 18CHWR ".repeat(20),
    "1280011826304EK DISPLAY,ELECTRONICS 848 SCMG 422 SCMS B001 BLDG 20286 RM 101A XEROX BGCRU0AGACA17J ".repeat(20),
    "EPP and IAW DQG are acronyms in this plan. The Contractor shall submit the EPP and the plan for each project. ".repeat(5),
    `${SENTENCE.repeat(3)} ${down("the Contractor shall and for with", 28)}`,
  ]) {
    const text = `--- Page 1 ---\n${page}`;
    assert.deepEqual(cleanAttachmentTextDetailed(text), {text: text.trim(), unreadable_pages: 0, page_markers: 1});
  }
});

const sheet = (name: string, rows: number, limit = "1,000", row = "Item | 5 | EA") =>
  `=== Sheet: ${name} ===\n${`${row}\n`.repeat(rows)}... [truncated >${limit} rows]`;
const tooLong = (what: string) => [`[This file is too long to be read whole. Left out: ${what}. Open the original on SAM.gov.]`];

test("a long workbook says which rows and sheets were left out", () => {
  assert.deepEqual(notesOf({text: sheet("Items", 1001)}), tooLong("rows after 1,000 on sheet Items"));
  assert.deepEqual(notesOf({text: `${sheet("CY 2023", 501, "500")}\n\n=== Sheet: Notes ===\nOne row\n\n${sheet("CY 2024", 460, "500")}\n\n${sheet("Blank", 7, "500")}`}),
    tooLong("rows after 500 on 2 sheets (CY 2023; CY 2024)"));
  assert.deepEqual(notesOf({text: `=== Sheet: A ===\nx\n\n${sheet("B", 1001)}\n\n... [truncated: 4 additional sheets omitted — open original on SAM.gov]`}),
    tooLong("rows after 1,000 on sheet B, and the last 4 sheets"));
  assert.deepEqual(notesOf({text: ["A", "B", "C", "D", "E", "F", "G"].map(n => sheet(n, 1001)).join("\n\n")}),
    tooLong("rows after 1,000 on 7 sheets (A; B; C; D; E; and 2 more)"));
});

test("a short sheet marked truncated gets no note", () => {
  assert.equal(notesOf({text: sheet("Template", 6)}), undefined);
  assert.equal(notesOf({text: sheet("Price Proposal", 313)}), undefined);
  // 300 rows whose cells hold four lines each.
  assert.equal(notesOf({text: sheet("Q and A", 300, "1,000", "1 | Question\nline\nline\nline")}), undefined);
  assert.equal(notesOf({text: "=== Sheet: Items ===\nItem | 5 | EA"}), undefined);
});

test("a Word or Excel file still on the older reader says so, judged by its own version", () => {
  assert.equal(OLDER_READER_NOTE, "[This file was read by an older reader and is waiting to be read again. Tables may appear after the other text, text in boxes or form fields may be missing, and spreadsheet values may not line up with their headings.]");
  const text = "Statement of work";
  for (const filename of ["a.docx", "B.DOCX", "c.doc", "d.xls", "e.xlsx", "f.xlsm", "g.rtf", "x.zip/h.docx"]) {
    for (const extractor_version of [undefined, 1, 2]) assert.deepEqual(notesOf({filename, extractor_version, text}), [OLDER_READER_NOTE], filename);
    assert.equal(notesOf({filename, extractor_version: 3, text}), undefined);
    // Tried and kept: SAM.gov no longer has the file, or the new reading failed. It is not waiting.
    assert.equal(notesOf({filename, extractor_version: 2, reread_tried: 3, text}), undefined);
    assert.equal(notesOf({filename, extractor_version: 2, status: "encrypted_office_file", text: ""}), undefined);
  }
  for (const filename of ["a.pdf", "b.pptx", "c.txt", "d.html", "docx", "e.xlsb"]) assert.equal(notesOf({filename, extractor_version: 2, text}), undefined, filename);
  assert.equal(notesOf({filename: "really a pdf.docx", extractor_version: 2, pdf_pages: 3, text}), undefined);
  // One bundle with files of both readers.
  const files = [2, 3, 2].map((extractor_version, i) => ({filename: `${i}.docx`, status: "ok", extractor_version, text}));
  assert.deepEqual(buildAttachmentManifest({notice_id: "a", files}).files.map(f => f.notes), [[OLDER_READER_NOTE], undefined, [OLDER_READER_NOTE]]);
  // What else such a text cannot show is still said.
  assert.deepEqual(notesOf({filename: "Items.xlsx", extractor_version: 2, text: sheet("Items", 1001)}), [OLDER_READER_NOTE, ...tooLong("rows after 1,000 on sheet Items")]);
});

test("the scanned note depends on the page labels, whatever the file is called or which reader read it", () => {
  const scanned = {status: "ok_ocr", pdf_pages: 2, scanned_pages: 2, extractor_version: 2};
  const plain = "--- Page 1 ---\nStatement of work\n\n--- Page 2 ---\nPrices";
  const labeled = plain.replace(/(--- Page \d ---\n)/g, `$1${IMAGE_PAGE_TEXT}\n`);
  for (const filename of ["a.pdf", "really a pdf.docx"]) {
    assert.equal(notesOf({...scanned, filename, text: plain})?.length, 1, filename);
    assert.equal(notesOf({...scanned, filename, text: labeled, text_rev: 1}), undefined, filename);
  }
});

test("a PDF is judged by its reader only for what its text says itself, and never waits to be read again in a note", () => {
  const scanned = {filename: "Amendment 0002.pdf", status: "ok_ocr", pdf_pages: 2, scanned_pages: 2, text: "--- Page 1 ---\nStatement of work\n\n--- Page 2 ---\nPrices"};
  // Read by the older reader, tried again or not: the note on the file, and nothing on the reader.
  const note = ["[2 of this file's 2 pages were read from images, and this text does not say which. Check figures against the original file.]"];
  for (const file of [{}, {extractor_version: 2}, {extractor_version: 2, reread_tried: 3}]) assert.deepEqual(notesOf({...scanned, ...file}), note);
  // The newer reader keeps a page's own few words when its image says no more: such a page has no label and needs no note.
  for (const status of ["ok_ocr", "ok_ocr_noisy", "ok_ocr_partial", "partly_unreadable"]) assert.equal(notesOf({...scanned, status, extractor_version: 3}), undefined, status);
  assert.deepEqual(notesOf({...scanned, status: "ok", scanned_pages: 0, extractor_version: 2, text: SF30}), [CHECKBOX_NOTE]);
  assert.equal(notesOf({...scanned, status: "ok", scanned_pages: 0, extractor_version: 3, text: `${CHECKBOX_NOTE}\n${SF30}`}), undefined);
});

test("a file of the newer reader gets no second note, only what was cut at its end", () => {
  for (const text of [SF30, `${CHECKBOX_NOTE}\n${SF30}`, sheet("Items", 1001), `=== Sheet: A ===\n1 | 2`]) assert.equal(notesOf({filename: "f.docx", extractor_version: 3, text}), undefined);
  assert.equal(notesOf({filename: "f.pdf", extractor_version: 3, status: "ok_ocr", pdf_pages: 5, scanned_pages: 2, text: PAGES}), undefined);
  const [cut] = tooLong("2,957 rows of the sheet Items; 1 row of the sheet More");
  const file = {filename: "Items.xlsx", extractor_version: 3, status: "ok_cut", text: `=== Sheet: Items ===\n${"Item | 5\n".repeat(200)}\n${cut}`};
  assert.deepEqual(notesOf(file), [cut]);
  const bundle = {notice_id: "a", files: [file]};
  assert.equal(buildAttachmentManifest(bundle).files[0].status, "ok_cut");
  // Not beside the part of the text that ends with it.
  const whole = extractAttachmentFileSlice(bundle, {index: 0}, {maxChars: 100_000})!;
  assert.ok(whole.text.endsWith(cut) && whole.notes === undefined && !whole.has_more);
  const [all] = buildAttachmentAllFiles(bundle).files;
  assert.ok(all.text.endsWith(cut) && all.notes === undefined);
  assert.deepEqual(buildAttachmentAllFiles(bundle, undefined, 500).files[0].notes, [cut]);
  // The words of the note within a text that is not cut are only words.
  assert.equal(notesOf({...file, status: "ok"}), undefined);
});

test("get_opportunity gives the same notes from the origin server and from Cloudflare", async () => {
  const id = "ab".repeat(16);
  const raw = new DatabaseSync(":memory:");
  raw.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  raw.prepare("INSERT INTO load_status (key, value) VALUES ('loaded_at', ?), ('file_date', ?)").run('"2026-12-20T00:00:00Z"', '"2026-12-20"');
  raw.prepare(`INSERT INTO opportunities (notice_id, solicitation_number, title, notice_type, posted_date, posted_at, is_latest, description, row_hash)
    VALUES (?, 'X1', 'T', 'Solicitation', '2026-12-10', '2026-12-10 12:00:00', 1, 'Desc.', 'h')`).run(id);
  const db: any = {prepare: (sql: string) => ({bind: (...v: any[]) => ({all: async () => ({results: raw.prepare(sql).all(...v)})})})};
  const gz = gzipSync(JSON.stringify({notice_id: id, files: [
    {filename: "SF30.pdf", status: "ok_ocr", pdf_pages: 1, scanned_pages: 1, text: SF30},
    {filename: "Items.xlsx", status: "ok", text: sheet("Items", 1001)},
    {filename: "SOW.pdf", status: "ok", pdf_pages: 2, scanned_pages: 0, text: PAGES},
  ]}));
  const asked = {origin: 0, r2: 0};
  const env = (up: boolean): any => ({
    DB: db, ENTITY_DB: db, REQUEST_LIMITER: {limit: async () => ({success: true})},
    NOTICES_ORIGIN: "on", HISTORY_ORIGIN_URL: "https://origin.test", ORIGIN_SECRET: "s",
    NOTICES_ORIGIN_FETCH: async (url: string) => {
      if (!up || !url.includes("/attachments/")) return new Response("busy", {status: 503});
      asked.origin++;
      return new Response(gz);
    },
    ATTACHMENTS_R2: {get: async () => {asked.r2++; return {body: new Response(gz).body};}},
  });
  const answers = [];
  for (const up of [true, false]) {
    boxHealth.downUntil = 0;
    const calls = [];
    for (const args of [{notice_id: id}, {notice_id: id, attachment_index: 0}]) {
      const res: any = await handleMessage({jsonrpc: "2.0", id: 1, method: "tools/call", params: {name: "get_opportunity", arguments: args}}, env(up));
      calls.push(res.result.structuredContent);
    }
    answers.push(calls);
  }
  assert.ok(asked.origin >= 2 && asked.r2 >= 2, JSON.stringify(asked));
  assert.deepEqual(answers[0], answers[1]);
  const [manifest, text] = answers[0];
  assert.deepEqual(manifest.attachments.files.map((f: any) => f.notes?.length), [2, 2, undefined]);
  assert.equal(text.attachment_text.notes[1], CHECKBOX_NOTE);
});
