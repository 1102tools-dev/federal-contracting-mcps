// The attachments file as the origin server has it, small and hand-made, and the
// R2 bucket and the D1 copy made from the same rows. Opportunity IDs are those of fixture.ts.
import {readFileSync} from "node:fs";
import {DatabaseSync} from "node:sqlite";
import {gzipSync} from "node:zlib";
import type {Bucket} from "../src/attachments.ts";
import {sqliteD1} from "../../shared/origin-node.ts";

const SCHEMA = `
CREATE TABLE files (file_id TEXT PRIMARY KEY, chars INTEGER NOT NULL, text TEXT NOT NULL);
CREATE TABLE attachments (
  opportunity_id INTEGER NOT NULL, position INTEGER NOT NULL, attachment_id TEXT NOT NULL, source TEXT NOT NULL, folder TEXT, name TEXT NOT NULL,
  description TEXT, mime TEXT, size_bytes INTEGER, created TEXT, url TEXT, status TEXT NOT NULL, reason TEXT, file_id TEXT REFERENCES files(file_id), chars INTEGER,
  PRIMARY KEY (opportunity_id, position)
);
CREATE INDEX attachments_file ON attachments(file_id);
CREATE VIRTUAL TABLE files_fts USING fts5(text, content='files', content_rowid='rowid', tokenize='unicode61 remove_diacritics 2');
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);`;

/** What the second and third layouts of the file add to each attachment. */
const LATER = ["folder_name", "created_at", "amendment", "marked_up", "announcement_rank", "page_state", "page_state_note", "replaced_by", "replaced_by_url", "updated"];

export const READ_AT = "2026-12-29T11:40:00Z";
/** A standard form attached to several opportunities, short enough to outrank every announcement that has its words. */
export const FORM = "Assurances for non-construction programs. Lobbying certification.";
/** 30,000 characters with "letter of intent" at 20,000 and an emoji, two units long, at the start. */
export const LONG = `\u{1F600}${"filler words here. ".repeat(1100)}`.slice(0, 20_001) + `A letter of intent is due first. ${"More words follow. ".repeat(600)}`.slice(0, 9999) + "\u{1F600}";

export interface Attachment {
  opportunity_id: number;
  name: string;
  text?: string;
  [column: string]: unknown;
}

export const ATTACHMENTS: Attachment[] = [
  {opportunity_id: 101, name: "Announcement.pdf", text: LONG, folder: "Full Announcement", mime: "application/pdf", size_bytes: 1000, created: "2026-11-01", description: "The whole announcement"},
  {opportunity_id: 101, name: "SF424B.pdf", text: FORM, folder: "Other Supporting Documents"},
  {opportunity_id: 101, name: "Map.png", status: "skipped", reason: "image", folder: "Other Supporting Documents"},
  {opportunity_id: 101, name: "announcement.PDF", text: "An older announcement about telehealth in clinics.", folder: "Other Supporting Documents"},
  {opportunity_id: 101, name: "SF424B again.pdf", text: FORM, folder: "Other Supporting Documents"},
  {opportunity_id: 102, name: "PAR.html", status: "pointer", reason: "points_to_other_site", folder: "Full Announcement"},
  {opportunity_id: 102, name: "NIH Guide: PAR", source: "nih_guide", url: "https://grants.nih.gov/par", text: "Telehealth. Telehealth services and a lobbying certification paragraph inside a much longer announcement about cancer care for patients."},
  {opportunity_id: 103, name: "Form.pdf", text: FORM, folder: "Full Announcement"},
  {opportunity_id: 104, name: "Form.pdf", text: FORM, folder: "Full Announcement"},
  {opportunity_id: 104, name: "Locked.pptx", status: "failed", reason: "something_new"},
  {opportunity_id: 104, name: "SF424.pdf", status: "no_text", reason: "fillable_form"},
  {opportunity_id: 105, name: "Forecast notes.docx", text: "Telehealth is planned, with lung screening.", folder: "Full Announcement"},
];

/** The attachments file at `path` (in memory by default), after a finished run. */
export function buildAttachments(path = ":memory:", rows = ATTACHMENTS, meta: Record<string, string> = {}): DatabaseSync {
  const db = new DatabaseSync(path);
  db.exec(SCHEMA);
  // Columns of the second layout, when the rows have them.
  for (const column of new Set(rows.flatMap(Object.keys))) if (LATER.includes(column)) db.exec(`ALTER TABLE attachments ADD COLUMN ${column}`);
  const next = new Map<number, number>();
  for (const {text, ...row} of rows) {
    const position = next.get(row.opportunity_id) ?? 0;
    next.set(row.opportunity_id, position + 1);
    const chars = text === undefined ? null : [...text].length;
    const file_id = text === undefined ? null : Buffer.from(text).toString("hex").slice(0, 64) + chars;
    if (file_id) db.prepare("INSERT OR IGNORE INTO files VALUES (?, ?, ?)").run(file_id, chars, text!);
    const all: Record<string, unknown> = {position, attachment_id: `${row.opportunity_id}${position}`, source: "grants_gov", url: `https://example.gov/${row.opportunity_id}/${position}`, status: "text", ...row, file_id, chars};
    db.prepare(`INSERT INTO attachments (${Object.keys(all).join(", ")}) VALUES (${Object.keys(all).map(() => "?").join(", ")})`).run(...(Object.values(all) as any[]));
  }
  db.exec("INSERT INTO files_fts (files_fts) VALUES ('rebuild')");
  const facts = {schema_version: "1", last_run_at: READ_AT, last_run_ok: "1", last_full_listing_at: "2026-12-27T11:40:00Z", opportunities_with_text: "5", files_with_text: "8", daily_file_date: "2026-12-29", ...meta};
  for (const [key, value] of Object.entries(facts)) db.prepare("INSERT INTO meta VALUES (?, ?)").run(key, value);
  return db;
}

export const attachmentsD1 = (db = buildAttachments()) => sqliteD1(() => db);

/** The bucket the same run writes; `log` lists the objects read. `status`: more for its status, or changes to it; `without`: a bundle that is not there. */
export function buildBucket(db = buildAttachments(), status: Record<string, unknown> = {}, without?: number): Bucket & {log: string[]} {
  const objects = new Map<string, Uint8Array>();
  const meta = Object.fromEntries((db.prepare("SELECT key, value FROM meta").all() as any[]).map(({key, value}) => [key, value]));
  const rows = db.prepare("SELECT a.*, f.text FROM attachments a LEFT JOIN files f USING (file_id) ORDER BY opportunity_id, position").all() as any[];
  for (const id of new Set(rows.map(row => row.opportunity_id as number))) {
    const attachments = rows.filter(row => row.opportunity_id === id).map(({file_id: _, ...row}) => row);
    objects.set(`opportunities/${id}.json.gz`, gzipSync(JSON.stringify({opportunity_id: id, updated_at: meta.last_run_at, attachments})));
  }
  objects.set("_status.json", Buffer.from(JSON.stringify({last_run_at: meta.last_run_at, last_run_ok: meta.last_run_ok === "1", opportunities: 5, files_with_text: 8, daily_file_date: meta.daily_file_date,
    schema_version: meta.schema_version, opportunity_ids: [...new Set(rows.map(row => row.opportunity_id))], ...status})));
  objects.delete(`opportunities/${without}.json.gz`);
  const log: string[] = [];
  return {log, get: async key => {
    log.push(key);
    const bytes = objects.get(key);
    return bytes ? {body: new Response(bytes as any).body} : null;
  }};
}

const FULL_SCHEMA = readFileSync(new URL("../attachments-schema.sql", import.meta.url), "utf8");
/** Every row of a table, put into another database's. */
function into(target: DatabaseSync, source: DatabaseSync, table: string): void {
  for (const row of source.prepare(`SELECT * FROM ${table}`).all() as Record<string, any>[]) {
    // Without what a row of the first layout does not have, so that the column's default stands.
    const given = Object.entries(row).filter(([, value]) => value !== null);
    target.prepare(`INSERT INTO ${table} (${given.map(([column]) => column).join(", ")}) VALUES (${given.map(() => "?").join(", ")})`).run(...given.map(([, value]) => value));
  }
}

/** The attachments file with today's tables (attachments-schema.sql), its index built whole as the job builds it. */
export function buildServed(rows = ATTACHMENTS, meta: Record<string, string> = {}): DatabaseSync {
  const db = new DatabaseSync(":memory:");
  db.exec(FULL_SCHEMA);
  const made = buildAttachments(":memory:", rows, {schema_version: "3", ...meta});
  for (const table of ["files", "attachments", "meta"]) into(db, made, table);
  db.exec("INSERT INTO files_fts (files_fts) VALUES ('rebuild')");
  return db;
}

/** The D1 copy of that file as the job leaves it after some days (deploy/origin/grants-gov-attachments/sync.py): the same tables, each text
 * indexed by itself, in another order, one of them changed since and one that is gone. */
export function buildCopy(served: DatabaseSync): DatabaseSync {
  const db = new DatabaseSync(":memory:");
  db.exec(FULL_SCHEMA);
  const unindex = (file: string) => db.prepare("INSERT INTO files_fts (files_fts, rowid, text) SELECT 'delete', rowid, text FROM files WHERE file_id = ?").run(file);
  const put = (file: string, chars: number, text: string) => {
    unindex(file);
    db.prepare("INSERT INTO files (file_id, chars, text) VALUES (?, ?, ?) ON CONFLICT (file_id) DO UPDATE SET chars = excluded.chars, text = excluded.text").run(file, chars, text);
    db.prepare("INSERT INTO files_fts (rowid, text) SELECT rowid, text FROM files WHERE file_id = ?").run(file);
  };
  put("gone", 31, "Telehealth that is here no more");
  const files = (served.prepare("SELECT file_id, chars, text FROM files").all() as any[]).reverse();
  if (files.length) put(files[0].file_id, 21, "Telehealth, once said");
  for (const {file_id, chars, text} of files) put(file_id, chars, text);
  unindex("gone");
  db.exec("DELETE FROM files WHERE file_id = 'gone'");
  for (const table of ["attachments", "meta"]) into(db, served, table);
  return db;
}
