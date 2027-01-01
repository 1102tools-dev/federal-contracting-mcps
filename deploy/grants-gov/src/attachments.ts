// The text of opportunities' attachments, read on a schedule and never when someone asks.
// The origin server reads it from a second SQLite file beside the main one
// (ATTACHMENTS_DB, src/origin.ts), which also has the word index search_attachments uses.
// The Worker, answering while that server cannot, reads one opportunity's bundle
// from R2 (ATTACHMENTS), and searches a D1 copy of that file (ATTACHMENTS_INDEX) with the
// same queries. A file, bucket or copy that is missing, empty or failing fails only a call
// that asks for what is in it: a search, or one attachment's text. Any other answer says so in a note.
import {ToolError, quoted, spaced} from "./args.ts";
import {NOTED_FILES, apart, isDoubtful, isIn, isNotIn, placesOf, plainText, type Exact} from "./exact.ts";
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
  /** The Worker's D1 copy of the attachments file, for searches only: one attachment's text comes whole from the bucket,
   * which is replaced an opportunity at a time and so can be read while the copy is being brought up to date. */
  ATTACHMENTS_INDEX?: Database;
}

/** Where attachments are searched. `copy`: in the Worker's D1 copy. The origin server's file is replaced whole; the copy is changed
 * in place, and has no last_run_at while that takes more than one transaction. */
export interface Index {
  db: Database;
  copy: boolean;
}
export const indexOf = ({ATTACHMENTS_DB: db, ATTACHMENTS_INDEX: copy}: AttachmentsEnv): Index | null => (db ? {db, copy: false} : copy ? {db: copy, copy: true} : null);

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

/** Whether attachments can be read: "none" before the first run, "failed" when a read fails,
 * "updating" when the file is laid out in a way this code does not know (another release's). */
export type State = "ok" | "none" | "failed" | "updating";

const COLUMNS = ["position", "source", "folder", "name", "description", "mime", "size_bytes", "created", "chars", "status", "reason", "url"] as const;

/** Shown only for the files that have them: a file made before they were added has none. */
const DETAILS = ["amendment", "marked_up", "page_state", "page_state_note", "replaced_by", "replaced_by_url"] as const;
/** The layouts of the attachments file, its status and its bundles this code reads; one that names none is the first. */
const LAYOUTS = ["1", "2", "3"];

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
/** A layout this code does not know. */
class Unknown extends Error {}
const missing = (error: unknown) => error instanceof NotLoaded || (error as {code?: unknown})?.code === "ENOENT" || /no such table/.test((error as Error)?.message ?? "");

/** Runs a read; a failure is logged as where it happened and nothing else, since error text can carry SQL or names. */
async function attempt<T>(where: string, read: () => Promise<T>): Promise<{state: "ok"; value: T} | {state: Exclude<State, "ok">}> {
  try {
    return {state: "ok", value: await read()};
  } catch (error) {
    if (missing(error)) return {state: "none"};
    const updating = error instanceof Unknown;
    console.log(JSON.stringify({event: "attachments_failed", where: updating ? "layout" : where}));
    return {state: updating ? "updating" : "failed"};
  }
}

/** How long before the copy is asked again: D1 turns a query away now and then. */
const COPY_PAUSE = 300;
/** The same for a search. In the copy it is tried twice, and whatever keeps it from being searched is one thing to the caller: not now. */
async function searching<T>({copy}: Index, read: () => Promise<T>): Promise<{state: "ok"; value: T} | {state: Exclude<State, "ok">}> {
  if (!copy) return attempt("search", read);
  let result = await attempt("copy", read);
  if (result.state === "failed") {
    await new Promise(resolve => setTimeout(resolve, COPY_PAUSE));
    result = await attempt("copy", read);
  }
  if (result.state === "none") console.log(JSON.stringify({event: "attachments_failed", where: "copy_not_loaded"}));
  return result.state === "ok" ? result : {state: "failed"};
}

const META = "SELECT key, value FROM meta";
function known(facts: Row | null): void {
  if (facts && !LAYOUTS.includes(String(facts.schema_version ?? LAYOUTS[0]))) throw new Unknown();
}
function loadedRun(rows: Row[]): Run {
  const meta = Object.fromEntries(rows.map(({key, value}) => [key, value]));
  known(meta);
  const run = runOf(meta);
  if (!run.readAt) throw new NotLoaded();
  return run;
}

/** Refuses the copy when it is no longer the one `run` was read from: what was read since may be of two days. */
async function sameRun(db: Database, run: Run): Promise<void> {
  if (loadedRun((await db.prepare(META).all()).results).readAt !== run.readAt) throw new Error("the attachments changed");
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

/** The last run, and the opportunities that have a bundle, when the status lists them. */
async function bucketRun(bucket: Bucket): Promise<{run: Run | null; ids: number[] | null}> {
  const status = await readObject(bucket, "_status.json", false);
  known(status);
  // Its "opportunities" counts bundles, with text or not, so it is not reported as those with text.
  return {run: status && runOf({...status, last_run_ok: status.last_run_ok ?? undefined}), ids: Array.isArray(status?.opportunity_ids) ? status.opportunity_ids : null};
}

// ---------- order and versions ----------

/** Files posted in an announcement folder that are not the announcement: forms, templates, questions and answers. */
const SIDE_NAME = /(?<![a-z])(?:faqs?|q ?& ?a|questions?|questionnaire|templates?|forms?|sf ?-?(?:\d{3}|lll)\w*|ed ?900\w*|cd ?511|sources sought|budgets?|checklist|fact sheet|webinar|attach(?:ment)?|appendix|special notice|summary of changes|instructions?|worksheet|terms and conditions|presentation|participant|certification)(?![a-z])|\.(?:xlsx?|pptx?|zip)$/i;
/** A copy with the changes marked in it; "no track changes" is a clean one. */
const MARKED_NAME = /redlin|(?<!\bno )\btrack(?:ed)? changes/i;
const ANNOUNCEMENT = ["Full Announcement", "Revised Full Announcement"];

/** Which announcement each file is (1 the newest, 2 the one before; null when it is not one) and whether it is a marked-up copy:
 * as the file says, or, in one made before it did, from the folder, the date and the name. */
function versions(files: Row[]): Map<Row, {rank: number | null; marked: boolean}> {
  if (files.some(file => file.announcement_rank !== undefined)) {
    return new Map(files.map(file => [file, {rank: file.announcement_rank ?? null, marked: file.marked_up === 1}]));
  }
  const words = (file: Row) => String(file.name).replaceAll("_", " ");
  const main = files.filter(file => ANNOUNCEMENT.includes(file.folder) && file.created && !SIDE_NAME.test(words(file)));
  const dates = [...new Set(main.map(file => file.created as string))].sort().reverse();
  return new Map(files.map(file => [file, {rank: main.includes(file) ? dates.indexOf(file.created) + 1 : null, marked: MARKED_NAME.test(words(file))}]));
}

/** An opportunity's files as they are shown and numbered: the newest announcement first, then the older ones, then the rest,
 * newest day first in each folder and as Grants.gov lists them within a day. A followed page stays right after the file that points to it. */
function inOrder(rows: Row[]): Row[] {
  const groups: Row[][] = [];
  for (const row of [...rows].sort((a, b) => a.position - b.position)) {
    const last = groups.at(-1);
    if (row.source !== "grants_gov" && last?.length === 1 && last[0].status === "pointer" && last[0].source === "grants_gov") last.push(row);
    else groups.push([row]);
  }
  const about = versions(groups.map(([head]) => head));
  const place = (folder: unknown) => (ANNOUNCEMENT.includes(folder as string) ? 0 : 1);
  const day = (row: Row): string => row.created ?? row.created_at?.slice(0, 10) ?? "";
  groups.sort(([a], [b]) => {
    const [x, y] = [about.get(a)!, about.get(b)!];
    return (x.rank ?? Infinity) - (y.rank ?? Infinity) || place(a.folder) - place(b.folder) || Number(x.marked) - Number(y.marked)
      || (x.rank === null ? day(b).localeCompare(day(a)) : 0) || a.position - b.position;
  });
  return groups.flatMap(group => group.map(row => {
    const {rank, marked} = about.get(group[0])!;
    return {...row, rank, marked};
  })).map((row, position) => ({...row, position}));
}

/** When the file was last changed, where that is known and is not the day it was added. */
export const updated = (file: Row) => (file.updated && file.updated !== file.created ? {updated: file.updated as string} : {});
/** The same for a sentence. A file replaced under its old entry keeps the date it was first added. */
const dated = (file: Row): string => {
  const dates = [...(file.created ? [`added ${file.created}`] : []), ...Object.values(updated(file)).map(day => `updated ${day}`)];
  return dates.length ? `, ${dates.join(" and ")}` : "";
};
const older = (file: Row): boolean => file.rank > 1;
/** The followed page of an opportunity that says the announcement has expired, was archived or was replaced; null when another page does not. */
export function outdatedPage(files: Row[]): Row | null {
  const pages = files.filter(({source}) => source !== "grants_gov");
  return pages.length && pages.every(({page_state}) => page_state) ? pages[0] : null;
}
const PAGE_STATES: Record<string, string> = {expired: "has expired", replaced: "has been replaced", archived: "is archived"};
/** What that page says, for an opportunity Grants.gov still lists. */
export function pageNote(page: Row, status: string): Note {
  const other = page.replaced_by ? `${page.replaced_by}${page.replaced_by_url ? ` (${page.replaced_by_url})` : ""}` : null;
  const says = PAGE_STATES[page.page_state] ?? "is no longer current";
  return note("page_out_of_date", `The agency's own page for this announcement (${page.url ?? "see its attachments"}) says it ${says}${other === null ? "" : page.page_state === "replaced" ? ` by ${other}` : ` and gives ${other} as its replacement`}. `
    + `Grants.gov still lists this opportunity as ${status === "forecasted" ? "a forecast" : "open"}, so check the agency's page${other === null ? "" : " and the replacement"} before applying.`);
}
/** Those pages, for some opportunities. An answer is complete without them, so a read that fails only says so to `failed`. */
export async function outdatedPages(env: AttachmentsEnv & {ATTACHMENTS_FAILED?: () => void}, ids: number[]): Promise<Map<number, Row>> {
  const db = env.ATTACHMENTS_DB;
  if (!db || !ids.length) return new Map();
  const result = await attempt("pages", async () => {
    const [meta, rows] = await db.batch([db.prepare(META), db.prepare("SELECT * FROM attachments WHERE opportunity_id IN (SELECT value FROM json_each(?)) AND source <> 'grants_gov'").bind(JSON.stringify(ids))]);
    loadedRun(meta.results);
    return rows.results;
  });
  if (result.state !== "ok") {
    if (result.state !== "none") env.ATTACHMENTS_FAILED?.();
    return new Map();
  }
  return new Map(ids.flatMap((id): [number, Row][] => {
    const page = outdatedPage(inOrder(result.value.filter(row => row.opportunity_id === id)));
    return page ? [[id, page]] : [];
  }));
}

/** The newest announcement of an opportunity that has older ones too, or null; the page it points to rather than the pointer. */
export function newest(files: Row[]): Row | null {
  if (!files.some(older)) return null;
  const current = files.filter(({rank}) => rank === 1);
  return current.find(({status, marked}) => status === "text" && !marked) ?? current[0] ?? null;
}

// ---------- one opportunity ----------

export interface Opened {
  state: State;
  run: Run | null;
  files: Row[];
  /** No bundle was found: whether the status says there should be one, or null when it does not say. */
  absent?: {expected: boolean | null};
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
        db.prepare("SELECT * FROM attachments WHERE opportunity_id = ? ORDER BY position").bind(id)]);
      return {run: loadedRun(meta.results), files: inOrder(rows.results)};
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
    const [{run, ids}, bundle] = await Promise.all([bucketRun(bucket), readObject(bucket, `opportunities/${id}.json.gz`, true)]);
    known(bundle);
    if (!run?.readAt && !bundle) throw new NotLoaded();
    return {run, files: inOrder((bundle?.attachments ?? []) as Row[]), ...(bundle ? {} : {absent: {expected: ids && ids.includes(id)}})};
  });
  if (result.state !== "ok") return {state: result.state, ...NOTHING};
  const {run, files, absent} = result.value;
  return {state: "ok", run, files, absent, textOf: async position => files.find(file => file.position === position)?.text ?? null};
}

// ---------- notes ----------

const NOT_LOADED = () => note("attachments_not_loaded", "Attachments are not loaded yet, so none can be listed, read or searched here. See the opportunity's Grants.gov page for them.");
const UNREADABLE = () => note("attachments_unavailable", "Attachments could not be read just now. Try again shortly, or see the opportunity's Grants.gov page. The rest of this answer is complete.");
const UPDATING = () => note("attachments_updating", "Attachments are being updated, so they cannot be listed, read or searched for the moment. Try again shortly, or see the opportunity's Grants.gov page.");
/** What an answer without attachments says about why. */
const unread = (state: Exclude<State, "ok">): Note => (state === "none" ? NOT_LOADED() : state === "updating" ? UPDATING() : UNREADABLE());
/** An attachment search that cannot be answered. An answer with no results would read as one that found nothing. */
export const searchFailed = (state: Exclude<State, "ok">): ToolError => new ToolError(state === "failed"
  ? note("attachment_search_unavailable", "Attachment search is unavailable right now. Try again shortly. search_grants still works, and get_grant still opens an opportunity's attachments.") : unread(state));
const askedBy = (args: Row): string => (args.attachment_index !== null ? "attachment_index" : "attachment_filename");
/** The same for one attachment's text. */
const textFailed = (state: Exclude<State, "ok">, args: Row, page: string): ToolError =>
  new ToolError(`${unread(state).replace(" The rest of this answer is complete.", "")} That page is ${page} (leave out ${askedBy(args)} to read the rest of the record here).`);

/** Why an attachment has no text, by the fixed reason stored with it; any other reason gets the general sentence. */
const REASONS: Record<string, string> = {
  image: "it is an image",
  password_protected: "it is password protected",
  too_large: "it is too large to read",
  download_failed: "it could not be downloaded when attachments were last read",
  empty: "the file is empty",
  fillable_form: "it is a fillable form that opens only in Adobe Reader",
  empty_form: "it is a fillable form with no wording that can be read",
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

const nameKey = (name: string) => spaced(name).normalize("NFC").trim().toLowerCase();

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

/** Whether a call asks for one attachment's text; refuses settings that need one. A blank name beside an index is one left out. */
export function asksForText(args: Row): boolean {
  if (args.attachment_filename !== null && !args.attachment_filename.trim() && (args.attachment_index !== null || args.attachment_filename === "")) args.attachment_filename = null;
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

export const noAttachments = (page: string, moreInformation: boolean): Note =>
  note("attachments_none", `No attachments were found for this opportunity when they were last checked. The full announcement may be on the agency's own site: see ${moreInformation ? "more_information and the" : "the"} Grants.gov page: ${page}`);

/** Whether a call asks for a part of an attachment after the first: its caller has the record already, or a search result. */
export const laterPart = (args: Row): boolean => args.attachment_offset > 0;

/** get_grant's attachments, the text asked for, and the notes on both. A later part has no list, and only the notes that bear on its text. */
export async function attachmentFields(env: AttachmentsEnv, grant: {id: number; status: string; lastUpdated: string | null; page: string; moreInformation: boolean}, args: Row, wanted: boolean):
  Promise<{fields: Record<string, Py>; notes: Note[]; first?: Note; failed: boolean}> {
  const {state, run, files, absent, textOf} = await openAttachments(env, grant.id);
  const none: Record<string, Py> = wanted ? {attachment_text: null} : {};
  const without = (why: Exclude<State, "ok">) => {
    if (wanted) throw textFailed(why, args, grant.page);
    return {fields: {attachments: null}, notes: [unread(why)], failed: why !== "none"};
  };
  if (state !== "ok") return without(state);
  const notes: Note[] = [];
  const open = grant.status === "posted" || grant.status === "forecasted";
  // A bundle that should be there, or may be, is not an opportunity without attachments.
  if (absent && absent.expected !== false && (open || absent.expected)) return without("failed");
  // As for a position that is not there: what was asked for cannot be given.
  if (wanted && !open && !files.length) {
    const setting = askedBy(args);
    throw new ToolError(`${setting} supports only open and forecasted opportunities: the text of attachments covers those only, and this one is ${grant.status}. `
      + `Open its attachments on its Grants.gov page: ${grant.page} (leave out ${setting} to read the rest of the record here).`);
  }
  // A daily file holds changes up to the day before its date, so one dated the day of the run's file came after it.
  if (open && run?.fileDate && grant.lastUpdated !== null && grant.lastUpdated >= run.fileDate) {
    notes.push(note("attachments_may_be_behind", `This opportunity was updated on ${grant.lastUpdated}, and its attachments may not have been read since. ${files.length ? "Newer ones may be missing here; see" : "If it has any, they are on"} its Grants.gov page: ${grant.page}`));
  } else if (!files.length) {
    notes.push(open ? noAttachments(grant.page, grant.moreInformation)
      : note("attachments_not_covered", `Attachments are read for open and forecasted opportunities only, so none are here for this one. See its Grants.gov page: ${grant.page}`));
  }
  const outdated = open ? outdatedPage(files) : null;
  // What a reader is to know before anything else.
  const first = outdated ? pageNote(outdated, grant.status) : undefined;
  const later = wanted && laterPart(args);
  const current = newest(files);
  // A later part says so only of an older version: the rest are not in its answer.
  if (current && (!later || older(choose(files, args).file))) {
    notes.push(note("attachment_versions", `This opportunity has more than one version of its announcement. The newest is the attachment at position ${current.position}: ${current.name}${dated(current)}. `
      + "Those marked older_version came before it: dates, amounts and rules in them may have changed since, so check the newest first. Some amendments only add to an older version."));
  }
  const list = files.map(file => ({
    ...Object.fromEntries(COLUMNS.map(column => [column, file[column] ?? null])),
    ...(file.folder_name && file.folder_name !== file.folder ? {folder_name: file.folder_name} : {}),
    ...Object.fromEntries(DETAILS.flatMap(column => (file[column] ? [[column, column === "marked_up" ? true : file[column]]] : []))),
    ...updated(file),
    ...(older(file) ? {older_version: true} : {}),
  }));
  // An empty list for an opportunity whose attachments are not read is not one that has none.
  const listed: Record<string, Py> = later ? {} : {attachments: {total: files.length, ...(open || files.length ? {} : {covered: false}), read_at: run?.readAt ?? null, files: list} as Py};
  if (!wanted || !files.length) return {fields: {...listed, ...none}, notes, first, failed: false};

  const {file, notes: chosen} = choose(files, args);
  notes.push(...chosen);
  const about = {position: file.position, name: file.name, status: file.status,
    // What the list says of it, for a part without one.
    ...(later ? {folder: file.folder ?? null, url: file.url ?? null, created: file.created ?? null, ...updated(file),
      ...(file.marked_up ? {marked_up: true} : {}), ...(file.page_state ? {page_state: file.page_state} : {}), ...(older(file) ? {older_version: true} : {})} : {})};
  const read = file.status === "text" ? await attempt("text", () => textOf(file.position)) : null;
  if (read && (read.state !== "ok" || read.value === null)) throw textFailed("failed", args, grant.page);
  if (!read) {
    const next = files[files.indexOf(file) + 1];
    const followed = file.status === "pointer" && next && next.source !== "grants_gov" && next.status === "text" ? ` The text of that page is the attachment at position ${next.position}.` : "";
    notes.push(note("attachment_has_no_text", `This attachment has no text here: ${whyNoText(file)}.${followed || ` Open the original${file.url ? `: ${file.url}` : ` on its Grants.gov page: ${grant.page}`}`}`));
    return {fields: {...listed, attachment_text: {...about, reason: file.reason ?? null, text: null}}, notes, first, failed: false};
  }
  const whole = (read as {value: string}).value;
  const total = lengthOf(whole);
  const offset: number = args.attachment_offset;
  const shown = part(whole, offset, args.attachment_max_chars);
  const end = offset + lengthOf(shown);
  const next = shown && end < total ? end : null;
  if (!shown && total) notes.push(note("attachment_offset_past_end", `attachment_offset ${offset} is past the end of this attachment, which has ${total} characters.`));
  else if (next !== null) notes.push(note("attachment_more_text", `Characters ${offset + 1} through ${end} of ${total}; ${total - end} remain. For the next part, call again with attachment_offset=${end}.`));
  return {fields: {...listed, attachment_text: {
    ...about, total_chars: total, offset, returned_chars: lengthOf(shown), remaining_chars: Math.max(0, total - end), next_offset: next, text: shown,
  }}, notes, first, failed: false};
}

// ---------- get_data_status ----------

export async function attachmentStatus(env: AttachmentsEnv): Promise<{status: Record<string, Py>; failed: boolean}> {
  const {ATTACHMENTS_DB: db, ATTACHMENTS: bucket} = env;
  const result = await attempt(db ? "database" : "bucket", async () => {
    const run = db ? loadedRun((await db.prepare(META).all()).results) : bucket ? (await bucketRun(bucket)).run : null;
    if (!run?.readAt) throw new NotLoaded();
    return run;
  });
  if (result.state !== "ok") return {status: {loaded: false, note: unread(result.state)}, failed: result.state !== "none"};
  const run = result.value;
  return {status: {
    loaded: true, last_read_at: run.readAt, last_read_complete: run.complete, based_on_file_date: run.fileDate,
    ...(run.fullListingAt ? {all_rechecked_at: run.fullListingAt} : {}),
    ...(run.opportunities === null ? {} : {opportunities_with_text: run.opportunities}), files_with_text: run.files,
    covers: "Open and forecasted opportunities",
  }, failed: false};
}

/** Hours without a good run, and days behind the opportunities' own file, before /health calls attachments stale. */
const STALE_HOURS = 36;
const STALE_FILE_DAYS = 1;

/** The attachments part of /health: "missing" when they cannot be read, whatever the reason. */
export async function attachmentHealth(env: AttachmentsEnv, fileDate: string | null): Promise<Record<string, Py>> {
  const {status} = await attachmentStatus(env);
  if (!status.loaded) return {status: "missing", last_read_at: null, based_on_file_date: null};
  const [readAt, based] = [status.last_read_at as string, status.based_on_file_date as string | null];
  const fresh = Date.now() - Date.parse(readAt) <= STALE_HOURS * 3_600_000
    && (fileDate === null || (based !== null && Date.parse(fileDate) - Date.parse(based) <= STALE_FILE_DAYS * 86_400_000));
  return {status: fresh ? "ok" : "stale", last_read_at: readAt, based_on_file_date: based};
}

// ---------- search ----------

/** Files listed for each opportunity found. */
const FILES_SHOWN = 3;
/** Words in a snippet; FTS5 allows 64. */
const SNIPPET_WORDS = 32;
/** Where a snippet starts or ends inside the text. Spelled out, since the text of a file can hold any single character. */
const CUT = "[1102tools:cut]";

export interface Found {
  id: number;
  files: Row[];
  /** Its matching files are all attached to a result ranked above it. */
  repeat: boolean;
}

/** `read`: the files that match by what their text says, and not by the index alone. */
export type Hits = {state: "ok"; run: Run; found: Map<number, Row[]>; read: Set<string>} | {state: Exclude<State, "ok">};

/** What to look for in every attachment: the query, and its words and those to leave out with what the index cannot tell of them. */
export interface Sought {
  match: string;
  exact: Exact[];
  without: {exact: Exact[]} | null;
}

const HITS = "WITH hits AS MATERIALIZED (SELECT rowid AS at, bm25(files_fts) AS score FROM files_fts WHERE files_fts MATCH ?) "
  + "SELECT a.opportunity_id, a.position, a.file_id, f.chars, hits.score FROM hits JOIN files f ON f.rowid = hits.at "
  + "JOIN attachments a ON a.file_id = f.file_id ORDER BY hits.score, a.opportunity_id DESC, a.position";
const FILES_WITH = "SELECT f.file_id, f.chars FROM files_fts JOIN files f ON f.rowid = files_fts.rowid WHERE files_fts MATCH ?";
/** Texts read at a time, and their characters together (one longer text is read alone): all of them are 100 MB, and the Worker has little memory. */
const TEXTS_AT_ONCE = 100;
const CHARS_AT_ONCE = 4_000_000;

/** Those of some files, given with their lengths, whose text passes; `fails`: a quicker look at it first. */
async function filesThat(db: Database, files: Map<string, number>, passes: (plain: string, text: string, file: string) => boolean, fails: (text: string, file: string) => boolean = () => false): Promise<Set<string>> {
  const kept = new Set<string>();
  const batches: string[][] = [];
  let room = 0;
  for (const [file, chars] of files) {
    if (!batches.length || batches.at(-1)!.length === TEXTS_AT_ONCE || chars > room) {
      batches.push([]);
      room = CHARS_AT_ONCE;
    }
    batches.at(-1)!.push(file);
    room -= chars;
  }
  for (const some of batches) {
    const {results} = await db.prepare("SELECT file_id, text FROM files WHERE file_id IN (SELECT value FROM json_each(?))").bind(JSON.stringify(some)).all();
    // The file was replaced by a new one since they were listed.
    if (results.length < some.length) throw new Error("the attachments changed");
    for (const {file_id, text} of results) if (!fails(text, file_id) && passes(plainText(text), text, file_id)) kept.add(file_id);
  }
  return kept;
}

const oneOf = (matches: string[]): string => `(${matches.join(" OR ")})`;

/** Every attachment that has every word, and none to leave out, best first. Where the index is not enough, it names the files that
 * could have a word, and their text is read. */
async function matching({match, exact, without}: Sought, db: Database): Promise<{run: Run; rows: Row[]; read: Set<string>}> {
  const doubtful = exact.filter(isDoubtful);
  const unwanted = without?.exact ?? [];
  const unwantedMaybe = unwanted.flatMap(({sure, maybe, noted}) => [...(noted ? sure : []), ...maybe.map(way => way.match)]);
  if (!doubtful.length && !unwanted.some(isDoubtful)) {
    const [meta, rows] = await db.batch([db.prepare(META), db.prepare(HITS).bind(match)]);
    return {run: loadedRun(meta.results), rows: rows.results, read: new Set()};
  }
  const leaveOut = unwanted.flatMap(({sure, noted}) => (noted ? [] : sure));
  const query = (ways: (term: Exact) => string[]) => `(${exact.map(term => oneOf(ways(term))).join(" AND ")})${leaveOut.length ? ` NOT ${oneOf(leaveOut)}` : ""}`;
  // Files with every word for certain, and files that may have.
  const certain = exact.every(({sure}) => sure.length) ? query(({sure}) => sure) : null;
  const unsure = exact.filter(({maybe}) => maybe.length);
  const possible = unsure.length ? query(term => [...(unsure.length > 1 || term !== unsure[0] ? term.sure : []), ...term.maybe.map(way => way.match)]) : null;
  const noted = certain !== null && doubtful.some(term => term.noted);
  const [meta, ...answers] = await db.batch([db.prepare(META), ...(certain ? [db.prepare(HITS).bind(certain)] : []), ...(possible ? [db.prepare(certain ? FILES_WITH : HITS).bind(possible)] : []),
    ...(unwantedMaybe.length ? [db.prepare(FILES_WITH).bind(oneOf(unwantedMaybe))] : []), ...(noted ? [db.prepare(FILES_WITH).bind(`${certain} AND (${NOTED_FILES})`)] : [])]);
  const run = loadedRun(meta.results);
  const next = () => answers.shift()!.results;
  const ids = (some: Row[]) => new Set(some.map(row => row.file_id as string));
  const rows = certain ? next() : [];
  const sure = ids(rows);
  const others = possible ? next().filter(row => !sure.has(row.file_id)) : [];
  const [suspects, withNotes] = [unwantedMaybe.length ? ids(next()) : new Set<string>(), noted ? ids(next()) : new Set<string>()];
  const toRead = new Map([...rows, ...others].filter(({file_id: file}) => !sure.has(file) || suspects.has(file) || withNotes.has(file)).map(({file_id, chars}): [string, number] => [file_id, chars]));
  // Of a file the index did not find for certain, a search with one such word knows that it does not have `sure`.
  const lone = (file: string) => doubtful.length === 1 && !sure.has(file);
  const having = await filesThat(db, toRead, (plain, _, file) => doubtful.every(term => isIn(lone(file) ? {...term, finds: []} : term, plain)) && !unwanted.some(term => isDoubtful(term) && isIn(term, plain)),
    (text, file) => doubtful.some(term => isNotIn(term, text, lone(file))));
  const read = new Set([...having].filter(file => !sure.has(file) || withNotes.has(file)));
  // Few searches find more than the index is certain of: only then are those scored.
  const scored = !certain ? others : [...read].some(file => !sure.has(file)) ? (await db.prepare(HITS).bind(possible!).all()).results.filter(row => !sure.has(row.file_id)) : [];
  const lacking = new Set([...toRead.keys()].filter(file => !having.has(file)));
  return {run, rows: [...rows, ...scored].filter(row => (sure.has(row.file_id) ? !lacking.has(row.file_id) : having.has(row.file_id))), read};
}

/** Every attachment whose text matches, by opportunity, best first. */
export async function findAttachments(index: Index, sought: Sought): Promise<Hits> {
  const result = await searching(index, () => matching(sought, index.db));
  if (result.state !== "ok") return result;
  const found = new Map<number, Row[]>();
  for (const row of result.value.rows) {
    const files = found.get(row.opportunity_id);
    if (!files) found.set(row.opportunity_id, [row]);
    // The same file listed twice under one opportunity.
    else if (!files.some(file => file.file_id === row.file_id)) files.push(row);
  }
  return {state: "ok", run: result.value.run, found, read: result.value.read};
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

type Words = Map<string, {snippet: string; offset: number | null}>;

/** One result's files to show, and the newest announcement when the opportunity has older ones too. */
export interface Shown {
  files: Row[];
  newest: Row | null;
  /** Its matching files that are not among those. */
  others: number[];
  /** The followed page that says it is out of date. */
  outdated: Row | null;
}

/** What to show for one page of results: each one's best matches, older versions of the announcement after the rest and
 * newest first, numbered as get_grant numbers them, with the words around each match and where they are.
 * `phrases`: the part of the search in quotes, which the words shown are to have in them. `hits`: what was found; its `read` are files whose text, not the index, says where. */
export async function shownMatches(index: Index, {match, exact}: Sought, phrases: string | null, page: Found[], {run, read: known}: Extract<Hits, {state: "ok"}>): Promise<{shown: Map<number, Shown>; words: Words} | null> {
  const {db, copy} = index;
  const result = await searching(index, async () => {
    // Also with no result to show: that answer is from more than one read too.
    if (!page.length) {
      if (copy) await sameRun(db, run);
      return {shown: new Map(), words: new Map()};
    }
    const {results} = await db.prepare("SELECT * FROM attachments WHERE opportunity_id IN (SELECT value FROM json_each(?))").bind(JSON.stringify(page.map(({id}) => id))).all();
    const shown = new Map(page.map(({id, files}): [number, Shown] => {
      const listed = inOrder(results.filter(row => row.opportunity_id === id));
      const matching = files.map(({file_id, score}) => {
        const file = listed.find(row => row.file_id === file_id);
        // The file was replaced by a new one between the two reads.
        if (!file) throw new Error("the attachments changed");
        return {...file, score} as Row;
      });
      const byMatch = (a: Row, b: Row) => a.score - b.score || a.position - b.position;
      matching.sort((a, b) => Number(older(a)) - Number(older(b)) || (older(a) ? a.position - b.position : Number(a.marked) - Number(b.marked) || byMatch(a, b)));
      return [id, {files: matching.slice(0, FILES_SHOWN), newest: newest(listed),
        others: matching.slice(FILES_SHOWN).map(({position}) => position as number).sort((a, b) => a - b), outdated: outdatedPage(listed)}];
    }));
    const all = [...new Set([...shown.values()].flatMap(({files}) => files.map(file => file.file_id as string)))];
    const ids = all.filter(id => !known.has(id));
    const read = async (query: string, wanted: string[]): Promise<Row[]> => (wanted.length ? (await db.prepare(
      `SELECT f.file_id, f.text, snippet(files_fts, 0, '', '', '${CUT}', ${SNIPPET_WORDS}) AS snippet FROM files_fts JOIN files f ON f.rowid = files_fts.rowid `
      + "WHERE files_fts MATCH ? AND files_fts.rowid IN (SELECT rowid FROM files WHERE file_id IN (SELECT value FROM json_each(?)))").bind(query, JSON.stringify(wanted)).all()).results : []);
    // The words shown are those with the most of the search's terms in them. Asked for several times over, a phrase outweighs the single words.
    const rows = phrases === null ? [] : await read(`(${match})${` AND (${phrases})`.repeat(PHRASE_WEIGHT)}`, ids);
    // The phrases were ones to leave out, or are in none of these.
    rows.push(...await read(match, ids.filter(id => !rows.some(row => row.file_id === id))));
    const words: Words = new Map(rows.map(row => [row.file_id as string, passage(row)]));
    const lengths = new Map(results.map(({file_id, chars}): [string, number] => [file_id, chars]));
    await filesThat(db, new Map(all.filter(id => known.has(id)).map(id => [id, lengths.get(id)!])), (plain, text, id) => Boolean(words.set(id, bestPassage(text, plain, exact))));
    if (copy) await sameRun(db, run);
    return {shown, words};
  });
  return result.state === "ok" ? result.value : null;
}
const PHRASE_WEIGHT = 8;

/** Words from a text as one line. */
const tidy = (words: string): string => words.replace(/[\s\u0000-\u001f\u007f]+/g, " ").replace(/[._]{4,}/g, "...").trim();

function passage({text, snippet}: Row): {snippet: string; offset: number | null} {
  const [start, end] = [snippet.startsWith(CUT), snippet.endsWith(CUT)];
  const words: string = snippet.slice(start ? CUT.length : 0, end ? -CUT.length : undefined);
  const at = text.indexOf(words);
  return {snippet: `${start ? "..." : ""}${tidy(words)}${end ? "..." : ""}`, offset: at < 0 ? null : lengthOf(text.slice(0, at))};
}

/** The same from a text that was looked through: the passage with the most of the words, those in quotes first. */
function bestPassage(text: string, plain: string, exact: Exact[]): {snippet: string; offset: number | null} {
  const weight = ({words}: Passage) => exact.reduce((sum, {word, quoted}) => sum + (words.has(word) ? quoted ? PHRASE_WEIGHT : 1 : 0), 0);
  const [best] = together(exact.flatMap(term => placesOf(term, plain).map(([from, to]) => ({from, to, word: term.word})))).sort((a, b) => weight(b) - weight(a) || a.from - b.from);
  if (!best) return {snippet: "", offset: null};
  const [start, end] = around(text, best);
  return {snippet: snippetOf(text, start, end), offset: lengthOf(text.slice(0, start))};
}
const snippetOf = (text: string, start: number, end: number): string => `${start ? "..." : ""}${tidy(text.slice(start, end))}${end < text.length ? "..." : ""}`;

// ---------- search inside one opportunity ----------

/** Passages an answer has room for, unless more are asked for of each attachment. */
const PASSAGES_SHOWN = 60;
/** The most characters from the first match of a passage to its last, and those shown before and after them. */
const PASSAGE_CHARS = 240;
const [BEFORE, AFTER] = [60, 100];
/** Around each match. Spelled out, as CUT is. */
const [OPEN_MARK, CLOSE_MARK] = ["[1102tools:<]", "[1102tools:>]"];

interface Passage {
  from: number;
  to: number;
  words: Set<string>;
}
interface Matching {
  file: Row;
  text: string;
  /** Those to choose from: none has a word to leave out. */
  passages: Passage[];
  /** How many more there were, left out for having one. */
  leftOut: number;
  /** How often each word is in the text, wherever the others are. */
  matches: Map<string, number>;
}
/** One opportunity's attachments, and every passage of theirs that has any of the words. */
export interface Inside {
  files: Row[];
  /** The different texts looked in. */
  searched: number;
  /** Attachments with the same text as an earlier one, `same`, by position. */
  repeated: {position: number; same: number}[];
  withoutText: Row[];
  matching: Matching[];
}

/** Where highlight() put its marks in a text. */
function marks(marked: string): [number, number][] {
  const [head, ...rest] = marked.split(OPEN_MARK);
  const spans: [number, number][] = [];
  let at = head.length;
  for (const piece of rest) {
    const length = piece.indexOf(CLOSE_MARK);
    spans.push([at, at + length]);
    at += piece.length - CLOSE_MARK.length;
  }
  return spans;
}

/** Matches close together are one passage. */
function together(spans: {from: number; to: number; word: string}[]): Passage[] {
  const passages: Passage[] = [];
  for (const {from, to, word} of spans.sort((a, b) => a.from - b.from || a.to - b.to)) {
    const last = passages.at(-1);
    if (last && to - last.from <= PASSAGE_CHARS) {
      last.to = Math.max(last.to, to);
      last.words.add(word);
    } else passages.push({from, to, words: new Set([word])});
  }
  return passages;
}

/** Every passage with any of the words, in one opportunity's attachments; only their own texts are read. `without`: the words to
 * leave out. A passage that shows one is left out, and not the whole attachment: an announcement of 100 pages has nearly every word somewhere. */
export async function insideAttachments(index: Index, words: Exact[], without: Exact[] | null, id: number): Promise<{state: "ok"; run: Run; inside: Inside} | {state: Exclude<State, "ok">}> {
  const {db, copy} = index;
  const result = await searching(index, async () => {
    const terms = [...words, ...(without ?? [])];
    const searched = terms.filter(({sure}) => sure.length);
    const first = [db.prepare(META), db.prepare("SELECT * FROM attachments WHERE opportunity_id = ?").bind(id),
      db.prepare("SELECT file_id, text FROM files WHERE file_id IN (SELECT file_id FROM attachments WHERE opportunity_id = ?)").bind(terms.length ? id : null)];
    const highlighted = searched.map(({sure}) => db.prepare(`SELECT f.file_id, highlight(files_fts, 0, '${OPEN_MARK}', '${CLOSE_MARK}') AS marked FROM files_fts JOIN files f ON f.rowid = files_fts.rowid `
        + "WHERE files_fts MATCH ? AND files_fts.rowid IN (SELECT rowid FROM files WHERE file_id IN (SELECT file_id FROM attachments WHERE opportunity_id = ?))").bind(sure.join(" OR "), id));
    // One batch, so the list, the texts and the run are of the same file. Each word's answer has the texts again, marked: the
    // Worker, with little memory, takes those one at a time and then makes sure that the copy is still the same.
    const [meta, rows, all, ...others] = await db.batch(copy ? first : [...first, ...highlighted]);
    const run = loadedRun(meta.results);
    const spansIn = ({results}: {results: Row[]}) => new Map(results.map((row): [string, [number, number][]] => [row.file_id, marks(row.marked)]));
    const marked = others.map(spansIn);
    if (copy) {
      for (const statement of highlighted) marked.push(spansIn(await statement.all()));
      await sameRun(db, run);
    }
    const texts = new Map<string, {text: string; spans: {from: number; to: number; word: string}[]; matches: Map<string, number>}>();
    const unwanted = new Map<string, [number, number][]>();
    for (const {file_id, text} of all.results) {
      const plain = plainText(text);
      const found = {text, spans: [] as {from: number; to: number; word: string}[], matches: new Map<string, number>()};
      terms.forEach((term, i) => {
        const spans = marked[searched.indexOf(term)]?.get(file_id) ?? [];
        // What the index found, but for the reader's own words; and what only the text tells.
        const places = apart([...spans.filter(([from, to]) => plain[from] !== " " && plain[to - 1] !== " "), ...placesOf(term, plain)]);
        if (!places.length) return;
        if (i >= words.length) unwanted.set(file_id, [...(unwanted.get(file_id) ?? []), ...places]);
        else {
          found.matches.set(term.word, places.length);
          for (const [from, to] of places) found.spans.push({from, to, word: term.word});
        }
      });
      if (found.matches.size) texts.set(file_id, found);
    }
    const found = new Map([...texts].map(([file, {text, spans, matches}]) => {
      const all = together(spans);
      const out = unwanted.get(file) ?? [];
      const passages = out.length ? all.filter(passage => {
        const [start, end] = around(text, passage);
        return !out.some(([from, to]) => from >= start && to <= end);
      }) : all;
      return [file, {text, matches, passages, leftOut: all.length - passages.length}];
    }));
    const files = inOrder(rows.results);
    const seen = new Map<string, Row>();
    const repeated: Inside["repeated"] = [];
    // The same text listed twice under one opportunity is read once.
    const read = files.filter(file => {
      if (file.status !== "text") return false;
      const first = seen.get(file.file_id);
      if (first) repeated.push({position: file.position, same: first.position});
      else seen.set(file.file_id, file);
      return !first;
    });
    return {run, inside: {
      files, searched: read.length, repeated,
      // A pointer whose page was read is that page.
      withoutText: files.filter(({status, source}, i) => status !== "text" && !(status === "pointer" && source === "grants_gov" && files[i + 1]?.source !== "grants_gov" && files[i + 1]?.status === "text")),
      matching: read.flatMap(file => (found.has(file.file_id) ? [{file, ...found.get(file.file_id)!}] : [])),
    }};
  });
  return result.state === "ok" ? {state: "ok", ...result.value} : result;
}

/** Which passages to show, `most` of each attachment at the most: one of each attachment, then one for each word it has, then those
 * with the most of the words, older versions and marked-up copies after the rest each time. */
export function choosePassages(all: Matching[], most: number): {chosen: Set<Passage>; total: number} {
  const chosen = new Set<Passage>();
  const room = Math.max(PASSAGES_SHOWN, most);
  const lists = [...all].sort((a, b) => Number(older(a.file) || a.file.marked) - Number(older(b.file) || b.file.marked));
  const count = new Map<Matching, number>();
  const take = (list: Matching, passage: Passage) => {
    const n = count.get(list) ?? 0;
    if (chosen.size >= room || n >= most || chosen.has(passage)) return;
    chosen.add(passage);
    count.set(list, n + 1);
  };
  const best = lists.map(list => ({list, passages: [...list.passages].sort((a, b) => b.words.size - a.words.size || a.from - b.from)}));
  for (const {list, passages} of best) take(list, passages[0]);
  for (const {list, passages} of best) {
    for (const word of new Set(passages.flatMap(({words}) => [...words]))) {
      if (!passages.some(passage => chosen.has(passage) && passage.words.has(word))) take(list, passages.find(({words}) => words.has(word))!);
    }
  }
  const rest = best.flatMap(({list, passages}, place) => passages.map(passage => ({list, passage, place})));
  rest.sort((a, b) => b.passage.words.size - a.passage.words.size || a.place - b.place);
  for (const {list, passage} of rest) take(list, passage);
  return {chosen, total: rest.length};
}

/** The attachments of one opportunity that have passages to show, as an answer gives them, in get_grant's order. */
export function insideFiles(matching: Matching[], words: string[], chosen: Set<Passage>): Py {
  return matching.map(({file, text, passages, leftOut, matches}) => {
    const wide = WIDE.test(text);
    let [at, characters] = [0, 0];
    return {
      position: file.position, name: file.name, folder: file.folder, source: file.source, created: file.created ?? null, ...updated(file), chars: file.chars,
      ...(file.marked_up ? {marked_up: true} : {}), ...(file.page_state ? {page_state: file.page_state} : {}), ...(older(file) ? {older_version: true} : {}),
      passages_found: passages.length,
      ...(leftOut ? {passages_left_out: leftOut} : {}),
      matches_by_word: Object.fromEntries(words.map(word => [word, matches.get(word) ?? 0])),
      passages: passages.filter(passage => chosen.has(passage)).map(passage => {
        const [start, end] = around(text, passage);
        // Counted on from the passage before, so a long text is gone through once.
        characters += start >= at && wide ? lengthOf(text.slice(at, start)) : start >= at ? start - at : -lengthOf(text.slice(start, at));
        at = start;
        return {match_offset: characters, words: words.filter(word => passage.words.has(word)), snippet: snippetOf(text, start, end)};
      }),
    };
  }) as Py;
}

/** A passage with some of the text on each side, whole words only. */
function around(text: string, {from, to}: Passage): [number, number] {
  let [start, end] = [Math.max(0, from - BEFORE), Math.min(text.length, to + AFTER)];
  if (start && /\S/.test(text[start - 1])) {
    const gap = text.slice(start, from).search(/\s/);
    start = gap < 0 ? from : start + gap;
  }
  start += text.slice(start, from).match(/^\s*/)![0].length;
  if (end < text.length && /\S/.test(text[end])) {
    const gap = text.slice(to, end).search(/\s\S*$/);
    end = gap < 0 ? to : to + gap;
  }
  return [start, end];
}

export function shownFiles({files}: Shown, words: Words, others: Map<string, number>): Py {
  return files.map(file => ({
    position: file.position, name: file.name, folder: file.folder, source: file.source, created: file.created ?? null, ...updated(file), chars: file.chars,
    ...(file.marked_up ? {marked_up: true} : {}), ...(file.page_state ? {page_state: file.page_state} : {}), ...(older(file) ? {older_version: true} : {}),
    match_offset: words.get(file.file_id)?.offset ?? null, snippet: words.get(file.file_id)?.snippet ?? null,
    ...(others.get(file.file_id)! > 1 ? {also_attached_to: others.get(file.file_id)! - 1} : {}),
  })) as Py;
}
