// The text of opportunities' attachments, read on a schedule and never when someone asks.
// The origin server reads it from a second SQLite file beside the main one
// (ATTACHMENTS_DB, src/origin.ts), which also has the word index search_attachments uses.
// The Worker, answering while that server cannot, reads one opportunity's bundle
// from R2 (ATTACHMENTS) and has no index, so it cannot search. A file or a
// bucket that is missing, empty or failing never fails a call: the answer says so.
import {ToolError, quoted} from "./args.ts";
import {note, type Note} from "./notes.ts";
import type {Py} from "./pyjson.ts";
import type {Database} from "./tools.ts";

type Row = Record<string, any>;

/** What the Worker reads of an R2 bucket. */
export interface Bucket {
  get(key: string): Promise<{body: ReadableStream | null} | null>;
}

export interface AttachmentsEnv {
  /** The origin server's attachments file. */
  ATTACHMENTS_DB?: Database;
  /** The Worker's bucket: opportunities/<id>.json.gz and _status.json. */
  ATTACHMENTS?: Bucket;
}

/** When attachments were last read, and what they hold. */
export interface Run {
  readAt: string | null;
  complete: boolean | null;
  fullListingAt: string | null;
  opportunities: number | null;
  files: number | null;
  /** The date of the daily file the run was based on. */
  fileDate: string | null;
}

/** Whether attachments can be read: "none" before the first run, "failed" when a read fails. */
export type State = "ok" | "none" | "failed";

const COLUMNS = ["position", "source", "folder", "name", "description", "mime", "size_bytes", "created", "chars", "status", "reason", "url"] as const;

const number = (value: unknown): number | null => (value === undefined || value === null || value === "" || !Number.isFinite(Number(value)) ? null : Number(value));
const text = (value: unknown): string | null => (typeof value === "string" && value ? value : null);

function runOf(meta: Row): Run {
  return {
    readAt: text(meta.last_run_at), complete: meta.last_run_ok === undefined ? null : String(meta.last_run_ok) === "1" || meta.last_run_ok === true,
    fullListingAt: text(meta.last_full_listing_at), opportunities: number(meta.opportunities_with_text), files: number(meta.files_with_text),
    fileDate: text(meta.daily_file_date),
  };
}

/** No file yet, or one with no tables or no finished run in it. */
class NotLoaded extends Error {}
const missing = (error: unknown) => error instanceof NotLoaded || (error as {code?: unknown})?.code === "ENOENT" || /no such table/.test((error as Error)?.message ?? "");

/** Runs a read; a failure is logged as where it happened and nothing else, since error text can carry SQL or names. */
async function attempt<T>(where: string, read: () => Promise<T>): Promise<{state: "ok"; value: T} | {state: "none" | "failed"}> {
  try {
    return {state: "ok", value: await read()};
  } catch (error) {
    if (missing(error)) return {state: "none"};
    console.log(JSON.stringify({event: "attachments_failed", where}));
    return {state: "failed"};
  }
}

const META = "SELECT key, value FROM meta";
function loadedRun(rows: Row[]): Run {
  const run = runOf(Object.fromEntries(rows.map(({key, value}) => [key, value])));
  if (!run.readAt) throw new NotLoaded();
  return run;
}

// ---------- R2 ----------

/** How long the Worker waits for R2, each time. */
const BUCKET_MS = 3000;

async function readObject(bucket: Bucket, key: string, zipped: boolean): Promise<Row | null> {
  const read = async (): Promise<Row | null> => {
    const object = await bucket.get(key);
    if (!object?.body) return null;
    return await new Response(zipped ? object.body.pipeThrough(new DecompressionStream("gzip") as any) : object.body).json() as Row;
  };
  for (let attempt = 0; ; attempt++) {
    let timer: ReturnType<typeof setTimeout> | undefined;
    try {
      return await Promise.race([read(), new Promise<never>((_, reject) => { timer = setTimeout(() => reject(new Error("R2 timed out")), BUCKET_MS); })]);
    } catch (error) {
      if (attempt) throw error;
    } finally {
      clearTimeout(timer);
    }
  }
}

async function bucketRun(bucket: Bucket): Promise<Run | null> {
  const status = await readObject(bucket, "_status.json", false);
  // Its "opportunities" counts bundles, with text or not, so it is not reported as those with text.
  return status && runOf({...status, last_run_ok: status.last_run_ok ?? undefined});
}

// ---------- one opportunity ----------

export interface Opened {
  state: State;
  run: Run | null;
  files: Row[];
  /** The text of the attachment at `position`, if it has one. */
  textOf(position: number): Promise<string | null>;
}

const NOTHING = {run: null, files: [], textOf: async () => null};

/** An opportunity's attachments, without their text. */
export async function openAttachments(env: AttachmentsEnv, id: number): Promise<Opened> {
  const {ATTACHMENTS_DB: db, ATTACHMENTS: bucket} = env;
  if (db) {
    const result = await attempt("database", async () => {
      // One batch, so the list and the run are of the same file.
      const [meta, rows] = await db.batch([db.prepare(META),
        db.prepare(`SELECT ${COLUMNS.join(", ")}, file_id FROM attachments WHERE opportunity_id = ? ORDER BY position`).bind(id)]);
      return {run: loadedRun(meta.results), files: rows.results};
    });
    if (result.state !== "ok") return {state: result.state, ...NOTHING};
    const {run, files} = result.value;
    return {state: "ok", run, files, textOf: async position => {
      const {results} = await db.prepare("SELECT text FROM files WHERE file_id = ?").bind(files.find(file => file.position === position)?.file_id ?? null).all();
      return results[0]?.text ?? null;
    }};
  }
  if (!bucket) return {state: "none", ...NOTHING};
  const result = await attempt("bucket", async () => {
    const [run, bundle] = await Promise.all([bucketRun(bucket), readObject(bucket, `opportunities/${id}.json.gz`, true)]);
    if (!run?.readAt && !bundle) throw new NotLoaded();
    return {run, files: [...(bundle?.attachments ?? []) as Row[]].sort((a, b) => a.position - b.position)};
  });
  if (result.state !== "ok") return {state: result.state, ...NOTHING};
  const {run, files} = result.value;
  return {state: "ok", run, files, textOf: async position => files.find(file => file.position === position)?.text ?? null};
}

// ---------- notes ----------

export const NOT_LOADED = () => note("attachments_not_loaded", "Attachments are not loaded yet, so none can be listed, read or searched here. See the opportunity's Grants.gov page for them.");
const UNREADABLE = () => note("attachments_unavailable", "Attachments could not be read just now. Try again shortly, or see the opportunity's Grants.gov page. The rest of this answer is complete.");
export const SEARCH_UNAVAILABLE = () => note("attachment_search_unavailable", "Attachment search is unavailable right now. Try again shortly. search_grants still works, and get_grant still opens an opportunity's attachments.");

/** Why an attachment has no text, by the fixed reason stored with it; any other reason gets the general sentence. */
const REASONS: Record<string, string> = {
  image: "it is an image",
  password_protected: "it is password protected",
  too_large: "it is too large to read",
  download_failed: "it could not be downloaded when attachments were last read",
  empty: "the file is empty",
  fillable_form: "it is a fillable form that opens only in Adobe Reader",
  no_text_found: "no text was found in it",
  media: "it is an audio or video file",
  unsupported_type: "its type of file is not read",
  unreadable: "it could not be read",
  took_too_long: "it took too long to read",
  points_to_other_site: "it only points to a page on another site",
  page_not_read: "the page it points to could not be read when attachments were last read",
  blocked_by_site_rules: "the site it points to does not allow the page to be read automatically",
};
const whyNoText = ({status, reason}: Row): string => {
  if (typeof reason === "string" && Object.hasOwn(REASONS, reason)) return REASONS[reason];
  if (status === "pointer") return REASONS.points_to_other_site;
  if (status === "failed") return "it could not be downloaded or read";
  return status === "no_text" ? "no text was found in it" : "its type of file is not read";
};

// ---------- text, a part at a time ----------

/** Characters as people count them: offsets and lengths are the same whichever way the text is read, and no character is split. */
const WIDE = /[\ud800-\udfff]/;
export const lengthOf = (value: string): number => (WIDE.test(value) ? [...value].length : value.length);
const part = (value: string, from: number, count: number): string => (WIDE.test(value) ? [...value].slice(from, from + count).join("") : value.slice(from, from + count));

const nameKey = (name: string) => name.normalize("NFC").trim().toLowerCase();

/** The file asked for, by its position or name; a refusal that lists what there is. */
function choose(files: Row[], args: Row): {file: Row; notes: Note[]} {
  if (args.attachment_index !== null) {
    const file = files.find(({position}) => position === args.attachment_index);
    if (!file) {
      throw new ToolError(`attachment_index ${args.attachment_index} is out of range: this opportunity has ${files.length === 1 ? "one attachment, at position 0" : `${files.length} attachments, at positions 0 to ${files.length - 1}`}.`);
    }
    return {file, notes: []};
  }
  const asked: string = args.attachment_filename;
  const exact = files.filter(({name}) => name === asked);
  const found = exact.length ? exact : files.filter(({name}) => nameKey(name) === nameKey(asked));
  if (!found.length) {
    const names = files.slice(0, 40).map(({position, name}) => `${position}: ${name}`).join("; ");
    throw new ToolError(`attachment_filename ${quoted(asked)} is not a valid name for this opportunity's attachments. Use one of these names, or its number as attachment_index: ${names}.`);
  }
  const file = found.find(({status}) => status === "text") ?? found[0];
  return {file, notes: found.length === 1 ? [] : [note("attachment_name_shared",
    `${found.length} attachments of this opportunity have this name, at positions ${found.map(({position}) => position).join(", ")}; this is the one at ${file.position}. Use attachment_index for another.`)]};
}

/** Whether a call asks for one attachment's text; refuses settings that need one. */
export function asksForText(args: Row): boolean {
  if (args.attachment_index !== null && args.attachment_filename !== null) throw new ToolError("Pass attachment_index or attachment_filename, not both.");
  if (args.attachment_filename !== null && !args.attachment_filename.trim()) throw new ToolError("attachment_filename cannot be empty. Use a name from the attachments list, or attachment_index.");
  const asked = args.attachment_index !== null || args.attachment_filename !== null;
  // The defaults, sent by clients that send every setting, ask for nothing.
  if (!asked && (args.attachment_offset !== 0 || args.attachment_max_chars !== DEFAULT_CHARS)) {
    throw new ToolError("attachment_offset and attachment_max_chars require attachment_index or attachment_filename.");
  }
  return asked;
}
const DEFAULT_CHARS = 12_000;

/** get_grant's attachments, the text asked for, and the notes on both. */
export async function attachmentFields(env: AttachmentsEnv, grant: {id: number; status: string; lastUpdated: string | null; page: string}, args: Row, wanted: boolean):
  Promise<{fields: Record<string, Py>; notes: Note[]; failed: boolean}> {
  const {state, run, files, textOf} = await openAttachments(env, grant.id);
  const none: Record<string, Py> = wanted ? {attachment_text: null} : {};
  if (state !== "ok") return {fields: {attachments: null, ...none}, notes: [state === "none" ? NOT_LOADED() : UNREADABLE()], failed: state === "failed"};
  const notes: Note[] = [];
  const open = grant.status === "posted" || grant.status === "forecasted";
  if (open && run?.fileDate && grant.lastUpdated !== null && grant.lastUpdated > run.fileDate) {
    notes.push(note("attachments_may_be_behind", `This opportunity was updated on ${grant.lastUpdated}, after its attachments were last checked, so newer attachments may be missing here: ${grant.page}`));
  } else if (!files.length) {
    notes.push(open ? note("attachments_none", `No attachments were found for this opportunity when they were last checked. The full announcement may be on the agency's own site: see more_information and the Grants.gov page: ${grant.page}`)
      : note("attachments_not_covered", `Attachments are read for open and forecasted opportunities only, so none are here for this one. See its Grants.gov page: ${grant.page}`));
  }
  const list = files.map(file => Object.fromEntries(COLUMNS.map(column => [column, file[column] ?? null])));
  const attachments = {total: files.length, read_at: run?.readAt ?? null, files: list} as Py;
  if (!wanted || !files.length) return {fields: {attachments, ...none}, notes, failed: false};

  const {file, notes: chosen} = choose(files, args);
  notes.push(...chosen);
  const about = {position: file.position, name: file.name, status: file.status};
  const read = file.status === "text" ? await attempt("text", () => textOf(file.position)) : null;
  if (read && (read.state !== "ok" || read.value === null)) {
    return {fields: {attachments, attachment_text: null}, notes: [...notes, UNREADABLE()], failed: true};
  }
  if (!read) {
    const next = files[files.indexOf(file) + 1];
    const followed = file.status === "pointer" && next && next.source !== "grants_gov" && next.status === "text" ? ` The text of that page is the attachment at position ${next.position}.` : "";
    notes.push(note("attachment_has_no_text", `This attachment has no text here: ${whyNoText(file)}.${followed || ` Open the original${file.url ? `: ${file.url}` : ` on its Grants.gov page: ${grant.page}`}`}`));
    return {fields: {attachments, attachment_text: {...about, reason: file.reason ?? null, text: null}}, notes, failed: false};
  }
  const whole = (read as {value: string}).value;
  const total = lengthOf(whole);
  const offset: number = args.attachment_offset;
  const shown = part(whole, offset, args.attachment_max_chars);
  const end = offset + lengthOf(shown);
  const next = shown && end < total ? end : null;
  if (!shown && total) notes.push(note("attachment_offset_past_end", `attachment_offset ${offset} is past the end of this attachment, which has ${total} characters.`));
  else if (next !== null) notes.push(note("attachment_more_text", `Characters ${offset + 1} through ${end} of ${total}; ${total - end} remain. For the next part, call again with attachment_offset=${end}.`));
  return {fields: {attachments, attachment_text: {
    ...about, total_chars: total, offset, returned_chars: lengthOf(shown), remaining_chars: Math.max(0, total - end), next_offset: next, text: shown,
  }}, notes, failed: false};
}

// ---------- get_data_status ----------

export async function attachmentStatus(env: AttachmentsEnv): Promise<{status: Record<string, Py>; failed: boolean}> {
  const {ATTACHMENTS_DB: db, ATTACHMENTS: bucket} = env;
  const result = await attempt(db ? "database" : "bucket", async () => {
    const run = db ? loadedRun((await db.prepare(META).all()).results) : bucket ? await bucketRun(bucket) : null;
    if (!run?.readAt) throw new NotLoaded();
    return run;
  });
  if (result.state !== "ok") return {status: {loaded: false, note: result.state === "none" ? NOT_LOADED() : UNREADABLE()}, failed: result.state === "failed"};
  const run = result.value;
  return {status: {
    loaded: true, last_read_at: run.readAt, last_read_complete: run.complete, based_on_file_date: run.fileDate,
    ...(run.fullListingAt ? {all_rechecked_at: run.fullListingAt} : {}),
    ...(run.opportunities === null ? {} : {opportunities_with_text: run.opportunities}), files_with_text: run.files,
    covers: "Open and forecasted opportunities",
  }, failed: false};
}

// ---------- search ----------

/** Files listed for each opportunity found. */
const FILES_SHOWN = 3;
/** Words in a snippet; FTS5 allows 64. */
const SNIPPET_WORDS = 32;
const [CUT, ON, OFF] = ["\u0003", "\u0001", "\u0002"];

export interface Found {
  id: number;
  files: Row[];
  /** Its matching files are all attached to a result ranked above it. */
  repeat: boolean;
}

export type Hits = {state: "ok"; run: Run; found: Map<number, Row[]>} | {state: "none" | "failed"};

/** Every attachment whose text matches, by opportunity, best first. */
export async function findAttachments(db: Database, match: string): Promise<Hits> {
  const result = await attempt("search", async () => {
    const [meta, rows] = await db.batch([db.prepare(META), db.prepare(
      "WITH hits AS MATERIALIZED (SELECT rowid AS at, bm25(files_fts) AS score FROM files_fts WHERE files_fts MATCH ?) "
      + "SELECT a.opportunity_id, a.position, a.name, a.folder, a.source, a.chars, a.url, a.file_id, hits.score FROM hits JOIN files f ON f.rowid = hits.at "
      + "JOIN attachments a ON a.file_id = f.file_id ORDER BY hits.score, a.opportunity_id DESC, a.position").bind(match)]);
    return {run: loadedRun(meta.results), rows: rows.results};
  });
  if (result.state !== "ok") return result;
  const found = new Map<number, Row[]>();
  for (const row of result.value.rows) {
    const files = found.get(row.opportunity_id);
    if (!files) found.set(row.opportunity_id, [row]);
    // The same file listed twice under one opportunity.
    else if (!files.some(file => file.file_id === row.file_id)) files.push(row);
  }
  return {state: "ok", run: result.value.run, found};
}

/** Best match first, each file speaking for one opportunity only: those that match just by a file already counted for
 * another (a standard form, or an announcement shared by several) come after the rest. */
export function rank(found: Map<number, Row[]>): Found[] {
  const pairs = [...found].flatMap(([id, files]) => files.map(file => ({id, file})));
  pairs.sort((a, b) => a.file.score - b.file.score || b.id - a.id || a.file.position - b.file.position);
  const claimed = new Set<string>();
  const placed = new Set<number>();
  for (const {id, file} of pairs) {
    if (placed.has(id) || claimed.has(file.file_id)) continue;
    placed.add(id);
    claimed.add(file.file_id);
  }
  const later = new Set(pairs.map(({id}) => id).filter(id => !placed.has(id)));
  return [...[...placed].map(id => ({id, files: found.get(id)!, repeat: false})), ...[...later].map(id => ({id, files: found.get(id)!, repeat: true}))];
}

/** The files to show for one page of results, each with the words around its best match and where they are. */
export async function snippets(db: Database, match: string, page: Found[]): Promise<Map<string, {snippet: string; offset: number}> | null> {
  const ids = [...new Set(page.flatMap(({files}) => files.slice(0, FILES_SHOWN).map(file => file.file_id)))];
  if (!ids.length) return new Map();
  const result = await attempt("search", async () => (await db.prepare(
    `SELECT f.file_id, f.text, snippet(files_fts, 0, '${ON}', '${OFF}', '${CUT}', ${SNIPPET_WORDS}) AS snippet FROM files_fts JOIN files f ON f.rowid = files_fts.rowid `
    + "WHERE files_fts MATCH ? AND files_fts.rowid IN (SELECT rowid FROM files WHERE file_id IN (SELECT value FROM json_each(?)))").bind(match, JSON.stringify(ids)).all()).results);
  if (result.state !== "ok") return null;
  return new Map(result.value.map(row => {
    const raw = (row.snippet as string).replaceAll(ON, "").replaceAll(OFF, "");
    const words = raw.replaceAll(CUT, "");
    const at = Math.max(0, row.text.indexOf(words));
    const plain = `${raw.startsWith(CUT) ? "..." : ""}${words.replace(/\s+/g, " ").replace(/[._]{4,}/g, "...").trim()}${raw.endsWith(CUT) ? "..." : ""}`;
    return [row.file_id as string, {snippet: plain, offset: lengthOf(row.text.slice(0, at))}];
  }));
}

export function shownFiles({files}: Found, words: Map<string, {snippet: string; offset: number}>, others: Map<string, number>): Py {
  return files.slice(0, FILES_SHOWN).map(file => ({
    position: file.position, name: file.name, folder: file.folder, source: file.source, chars: file.chars,
    match_offset: words.get(file.file_id)?.offset ?? null, snippet: words.get(file.file_id)?.snippet ?? null,
    ...(others.get(file.file_id)! > 1 ? {also_attached_to: others.get(file.file_id)! - 1} : {}),
  })) as Py;
}
