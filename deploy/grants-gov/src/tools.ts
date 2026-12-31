// The Grants.gov tools, answered from the SQLite database that
// scripts/load_grants_gov.py builds from Grants.gov's public daily file
// (schema.sql), with the text of attachments from attachments.ts. A grant's status is not stored: it is worked out on every call
// from today's date in US Eastern time.
import CONTRACT from "../tools-contract.json" with {type: "json"};
import {PARTIAL, byDepartment, byOffice, countedTwice, listed as listedAgencies, matchAgencies, type Agency, type Match, type Unfiled} from "./agencies.ts";
import {FILED_ELSEWHERE} from "./agency-names.ts";
import {asksForText, attachmentFields, attachmentStatus, choosePassages, findAttachments, insideAttachments, insideFiles, laterPart, newest, noAttachments, outdatedPage, outdatedPages, pageNote, rank, searchFailed, shownFiles, shownMatches, updated, type AttachmentsEnv, type Inside} from "./attachments.ts";
import {DataMissing, INSTRUMENTS, ToolError, quoted, validateArgs} from "./args.ts";
import {doubleQuoted, keywordQuery} from "./keywords.ts";
import {listingTitles} from "./listings.ts";
import {note, noteCode, type Note} from "./notes.ts";
import type {Py} from "./pyjson.ts";

type Row = Record<string, any>;
export interface Statement {
  bind(...values: unknown[]): Statement;
  all<T = Row>(): Promise<{results: T[]}>;
}
export interface Database {
  prepare(sql: string): Statement;
  batch<T = Row>(statements: Statement[]): Promise<{results: T[]}[]>;
  /** D1 only: reads from the nearest copy, never older than what the session has read already. */
  withSession?(start: SessionStart): Database;
}
export type SessionStart = "first-unconstrained" | "first-primary";

/** Where attachments are read from, and what to call when a read of them fails, so the answer is not kept. */
export type ToolEnv = AttachmentsEnv & {ATTACHMENTS_FAILED?: () => void};

/** The reviewed tool definitions, unchanged. */
export const TOOLS = CONTRACT;

const MAX_OFFSET = 5000;
const MAX_NUMBER_MATCHES = 50;
const OPEN = ["posted", "forecasted"];
const STATUSES = ["posted", "forecasted", "closed", "archived"];
/** Award ceilings entered to fill the field: $0, $1 and all nines. From eight nines up; $99,999 and $999,999 are real limits ("under $100,000"). */
const PLACEHOLDERS = [1, 99_999_999, 999_999_999, 9_999_999_999, 99_999_999_999, 999_999_999_999];
/** The one reading of a ceiling that display, sort and filter share: stated or not, in SQL and for a row. */
const PLACEHOLDER_SQL = `g.award_ceiling IN (${PLACEHOLDERS.join(", ")})`;
const STATED_SQL = `(g.award_ceiling > 0 AND NOT ${PLACEHOLDER_SQL})`;
const isPlaceholder = (ceiling: number | null): boolean => ceiling !== null && PLACEHOLDERS.includes(ceiling);
const statedCeiling = (ceiling: number | null): number | null => (isPlaceholder(ceiling) ? null : ceiling || null);

// ---------- dates ----------

const EASTERN = new Intl.DateTimeFormat("en-CA", {timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit"});
const EASTERN_TIME = new Intl.DateTimeFormat("en-US", {timeZone: "America/New_York", hourCycle: "h23", hour: "2-digit", minute: "2-digit", second: "2-digit"});

/** Today's date in US Eastern time, YYYY-MM-DD. */
export const easternToday = (now = new Date()): string => EASTERN.format(now);

/** Seconds until the US Eastern date changes (exact in the day's last hours, which is all the caller uses). */
export function secondsLeftToday(now = new Date()): number {
  const [hours, minutes, seconds] = EASTERN_TIME.format(now).split(":").map(Number);
  return 86_400 - hours * 3600 - minutes * 60 - seconds;
}

/** Days the loaded file is behind today. Each day's file is dated that day and is loaded in the
 * morning, so until then, and all day when one comes late, the newest one is a day behind. */
const daysBehind = (fileDate: string, today: string) => Math.round((Date.parse(today) - Date.parse(fileDate)) / 86_400_000);
const STALE_DAYS = 2;

/** A sentence for an answer from an old file; none on a normal day. */
function staleNotes(fileDate: string, today: string): Note[] {
  const days = daysBehind(fileDate, today);
  return days < STALE_DAYS ? [] : [note("data_out_of_date", `This data is out of date: it is from Grants.gov's file of ${fileDate}, ${days} days ago, and a new file normally comes out every day. Newer opportunities and changes are missing; check Grants.gov.`)];
}

/** A year alone, as summarize_grants gives it, is its first day for a _from setting and its last for a _to one; `readAs` says so. */
function dateArg(value: string | null, field: string, readAs: Note[]): string | null {
  if (value === null) return null;
  let text = value.trim();
  if (/^(?:19|20)\d{2}$/.test(text)) {
    const year = text;
    text = `${year}-${field.endsWith("_from") ? "01-01" : "12-31"}`;
    readAs.push(note("dates_read_as", `${field} ${quoted(year)} was read as ${text}.`));
  }
  const year = Number(text.match(/^(\d{4})-\d{2}-\d{2}$/)?.[1] ?? 2000);
  if (year < 1900 || year > 2099) throw new ToolError(`${field}: the year is out of range (got ${quoted(value)}). Use a date from 1900-01-01 to 2099-12-31.`);
  if (/^\d{4}$/.test(text)) throw new ToolError(`${field}: the year is out of range (got ${quoted(value)}). Use a year from 1900 to 2099, or a date as YYYY-MM-DD.`);
  if (!/^\d{4}-\d{2}-\d{2}$/.test(text)) throw new ToolError(`${field} must use YYYY-MM-DD or YYYY format, e.g. 2026-04-16 or 2026 (got ${quoted(value)}).`);
  const parsed = new Date(`${text}T00:00:00Z`);
  if (Number.isNaN(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== text) {
    throw new ToolError(`${field}=${quoted(value)} isn't a real calendar date. Check the month and day (YYYY-MM-DD).`);
  }
  return text;
}

function dateRange(args: Row, from: string, to: string, readAs: Note[]): [string | null, string | null] {
  const range: [string | null, string | null] = [dateArg(args[from], from, readAs), dateArg(args[to], to, readAs)];
  if (range[0] && range[1] && range[0] > range[1]) throw new ToolError(`${from} must be on or before ${to} (got ${range[0]} and ${range[1]}).`);
  return range;
}

// ---------- the loaded file: dates, labels, agencies ----------

interface Reference {
  fileDate: string;
  loadedAt: string;
  labels: Map<string, Map<string, string>>;
  agencies: Agency[];
  /** The keyword index holds word stems: one built before it held whole words (keywords.ts). */
  stemmed: boolean;
}

/** Every agency code and its names, stepping from code to code in the grants_agency index and reading one record for each.
 * A GROUP BY reads every record, in every new Worker instance: seconds on a D1 that has been idle. */
export const AGENCIES_SQL = "WITH RECURSIVE codes(code) AS (SELECT MIN(agency_code) FROM grants "
  + "UNION ALL SELECT (SELECT MIN(agency_code) FROM grants WHERE agency_code > codes.code) FROM codes WHERE codes.code IS NOT NULL) "
  + "SELECT g.agency_code AS code, g.agency_name AS name, g.top_agency_code AS top, g.top_agency_name AS topName "
  + "FROM codes JOIN grants g ON g.id = (SELECT id FROM grants WHERE agency_code = codes.code LIMIT 1) ORDER BY 1";

/** One load's labels and agency list, kept until the file is loaded again. */
const references = new WeakMap<object, Reference>();
/** The database each session reads, so its reference is kept for the next session too. */
const databases = new WeakMap<object, Database>();

/** One call's session: its dates, labels and rows then never go back in time from one query to the next. A database without sessions is used as is. */
export function session(db: Database, start: SessionStart): Database {
  const opened = db.withSession?.(start);
  if (!opened) return db;
  databases.set(opened, db);
  return opened;
}

async function reference(db: Database): Promise<Reference> {
  const {results} = await db.prepare("SELECT key, value FROM meta UNION ALL SELECT 'index', sql FROM sqlite_master WHERE name = 'grants_fts'").all();
  const meta = Object.fromEntries(results.map(row => [row.key, row.value])) as Record<string, string | undefined>;
  if (meta.current !== "1" || !meta.file_date) throw new DataMissing();
  const fileDate = meta.file_date;
  const loadedAt = meta.loaded_at ?? "";
  const stemmed = /porter/.test(meta.index ?? "");
  const owner = databases.get(db) ?? db;
  const kept = references.get(owner);
  if (kept && kept.fileDate === fileDate && kept.loadedAt === loadedAt && kept.stemmed === stemmed) return kept;
  const [labelRows, agencyRows] = await db.batch([
    db.prepare("SELECT kind, code, label FROM labels"),
    db.prepare(AGENCIES_SQL),
  ]);
  const labels = new Map<string, Map<string, string>>();
  for (const {kind, code, label} of labelRows.results) {
    if (!labels.has(kind)) labels.set(kind, new Map());
    labels.get(kind)!.set(code, label);
  }
  const loaded = {fileDate, loadedAt, labels, agencies: agencyRows.results as Agency[], stemmed};
  references.set(owner, loaded);
  return loaded;
}

const labelOf = (ref: Reference, kind: string, code: string): string => ref.labels.get(kind)?.get(code) ?? code;

/** Everyday names of applicant types, as plain() writes them, and their codes. Names that could be anyone's (governments, schools) are refused with the list. */
const APPLICANTS: [RegExp, string[]][] = [
  [/^states?$|^state agenc(?:y|ies)$/, ["00"]],
  [/^count(?:y|ies)$/, ["01"]],
  [/^(?:cit(?:y|ies)|towns?|townships?|municipalit(?:y|ies)|city governments?|municipal governments?|cities (?:and|or) towns)$/, ["02"]],
  [/^(?:special districts?)$/, ["04"]],
  [/^local governments?$/, ["01", "02", "04"]],
  [/^(?:school districts?|public school districts?)$/, ["05"]],
  [/^(?:universit(?:y|ies)|colleges?|(?:universities and colleges|colleges and universities)|higher education|institutions? of higher education|higher education institutions?|academic institutions?|ihes?)$/, ["06", "20"]],
  [/^(?:public|state) (?:universit(?:y|ies)|colleges?|institutions? of higher education|(?:universities and colleges|colleges and universities))$/, ["06"]],
  [/^private (?:universit(?:y|ies)|colleges?|(?:universities and colleges|colleges and universities))$/, ["20"]],
  [/^(?:tribes?|tribal|indian tribes?|native american tribes?|tribal nations?)$/, ["07", "11"]],
  [/^(?:tribal governments?|federally recognized tribes?|federally recognized tribal governments?|native american tribal governments?)$/, ["07"]],
  [/^(?:tribal organizations?|native american tribal organizations?|other tribal organizations?)$/, ["11"]],
  [/^(?:public )?housing authorit(?:y|ies)$/, ["08"]],
  [/^(?:non ?profits?|not for profits?)(?: organi[sz]ations?)?$/, ["12", "13"]],
  [/^(?:non ?profits? )?501 ?c ?3s?(?: (?:organi[sz]ations?|non ?profits?))?$/, ["12"]],
  [/^(?:individuals?|people|persons?)$/, ["21"]],
  [/^(?:for profits?(?: (?:organi[sz]ations?|business(?:es)?|compan(?:y|ies)))?|business(?:es)?|compan(?:y|ies))$/, ["22", "23"]],
  [/^small business(?:es)?(?: concerns?)?$/, ["23"]],
  [/^others?$/, ["25"]],
  [/^unrestricted$/, ["99"]],
];

/** Codes for a list of codes or names, or an error listing the valid ones. `readAs` gets what was read some other way than as typed. */
function codesFor(ref: Reference, kind: string, field: string, what: string, values: string[], readAs: string[] = []): string[] {
  const labels = [...(ref.labels.get(kind) ?? [])].sort(([a], [b]) => (a < b ? -1 : 1));
  const plain = (text: string) => text.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, " ").trim();
  return [...new Set(values.flatMap(value => {
    const text = value.trim();
    // A one-digit code is the two-digit one without its zero ("6" for "06").
    const code = /^\d$/.test(text) ? `0${text}` : text.toUpperCase();
    const found = labels.find(([known]) => known === code) ?? labels.find(([, label]) => plain(text) !== ""
      && [label, label.replace(/ \([^()]*(?:\([^()]*\)[^()]*)*\)$/, "")].some(name => plain(name) === plain(text)));
    const named = found || kind !== "eligibility" ? undefined : APPLICANTS.find(([name]) => name.test(plain(text)))?.[1].filter(known => ref.labels.get(kind)?.has(known));
    const codes = found ? [found[0]] : named ?? [];
    if (codes.length && (!found || code !== text.toUpperCase())) readAs.push(`${quoted(text)} as ${codes.map(known => `${known} (${labelOf(ref, kind, known)})`).join(" and ")}`);
    if (!codes.length) {
      throw new ToolError(`${field}: ${quoted(value)} is not a known ${what}. Use one of these codes or names: `
        + `${labels.map(([known, label]) => `${known} (${label})`).join("; ")}.`);
    }
    return codes;
  }))];
}

// ---------- status ----------

/** A record's status on `today`; statusSql and STATUS_CASE say the same in SQL. */
export function statusOf(row: Row, today: string): string {
  if (row.archive_date !== null && row.archive_date < today) return "archived";
  if (row.record_type === "forecast") return "forecasted";
  return row.close_date !== null && row.close_date < today ? "closed" : "posted";
}

/** SQL for statusOf; binds today twice. */
const STATUS_CASE = "CASE WHEN g.archive_date < ? THEN 'archived' WHEN g.record_type = 'forecast' THEN 'forecasted' WHEN g.close_date < ? THEN 'closed' ELSE 'posted' END";

interface Condition {
  sql: string;
  params: unknown[];
  /** The codes of the applicant types it is for, if it is that filter. */
  applicants?: string[];
  /** The settings it is for, among those of search_attachments. */
  settings?: string[];
}

/** The condition for a set of statuses, written so the date indexes can serve it; null when every status is asked for. */
function statusSql(statuses: string[], today: string): Condition | null {
  if (STATUSES.every(status => statuses.includes(status))) return null;
  const inner: string[] = [];
  const params: unknown[] = [];
  if (statuses.includes("forecasted")) inner.push("g.record_type = 'forecast'");
  if (statuses.includes("closed") && statuses.includes("posted")) inner.push("g.record_type <> 'forecast'");
  else if (statuses.includes("closed")) {
    inner.push("(g.record_type <> 'forecast' AND g.close_date < ?)");
    params.push(today);
  } else if (statuses.includes("posted")) {
    inner.push("(g.record_type <> 'forecast' AND (g.close_date IS NULL OR g.close_date >= ?))");
    params.push(today);
  }
  const current = inner.length
    ? {sql: `(g.archive_date IS NULL OR g.archive_date >= ?) AND (${inner.join(" OR ")})`, params: [today, ...params]} : null;
  if (!statuses.includes("archived")) return current;
  return current ? {sql: `(g.archive_date < ? OR (${current.sql}))`, params: [today, ...current.params]} : {sql: "g.archive_date < ?", params: [today]};
}

// ---------- shared filters ----------

/** The condition for closing_from and closing_to. A forecast has no close date, so its estimated one counts, while it is still a
 * forecast. Each part of the OR starts from the columns of an index, so no combination of statuses reads the whole table. */
function closingSql(from: string | null, to: string | null, forecasts: boolean, today: string): Condition {
  const range = (column: string) => [...(from ? [`g.${column} >= ?`] : []), ...(to ? [`g.${column} <= ?`] : [])].join(" AND ");
  const dates = [from, to].filter(date => date !== null);
  if (!forecasts) return {sql: range("close_date"), params: dates};
  const estimated = `g.record_type = 'forecast' AND ${range("est_close_date")}`;
  return {sql: `((${range("close_date")}) OR (g.archive_date IS NULL AND ${estimated}) OR (g.archive_date >= ? AND ${estimated}))`, params: [...dates, ...dates, today, ...dates]};
}

interface Query {
  match: string | null;
  /** Numbers asked for as a percentage (keywords.ts). */
  percents: string[];
  conditions: Condition[];
  statuses: string[];
  notes: Note[];
  /** Notes for keywords that match nothing. */
  ifNone: Note[];
  /** The condition for the statuses, which is among the conditions too. */
  status: Condition | null;
  /** With a minimum or maximum award ceiling: every other condition, to count what the missing ceilings left out. */
  unpriced: Condition[] | null;
  /** The settings that ask for those ceilings, as the note names them. */
  ceilings: string;
  /** The agencies matched, if any were asked for. */
  agency: Match | null;
  /** Only these opportunities are looked at, one by one: their ids, as a JSON list. */
  among?: string;
}

const NO_CEILING = `(g.award_ceiling IS NULL OR g.award_ceiling = 0 OR ${PLACEHOLDER_SQL})`;

const inCodes = (codes: string[]): Condition => ({sql: "g.agency_code IN (SELECT value FROM json_each(?))", params: [JSON.stringify(codes)]});

/** The opportunities of an office with no code: under its parent's codes, those that name it or have one of its listings. */
function unfiledSql({office, codes}: Unfiled): Condition {
  const words = (text: string) => `"${text.replace(/[^\p{L}\p{N}]+/gu, " ").trim()}"`;
  const named = [office.short, office.name, ...office.also ?? []].map(words).join(" OR ");
  const own = inCodes(codes);
  return {sql: `${own.sql} AND g.id IN (SELECT rowid FROM grants_fts WHERE grants_fts MATCH ?${office.listings ? " UNION SELECT grant_id FROM grant_cfda WHERE number IN (SELECT value FROM json_each(?))" : ""})`,
    params: [...own.params, named, ...(office.listings ? [JSON.stringify(office.listings)] : [])]};
}

function agencySql(match: Match): Condition {
  const any = [...(match.whole.length || !match.unfiled.length ? [inCodes(match.whole)] : []), ...match.unfiled.map(unfiledSql)];
  return any.length === 1 ? any[0] : {sql: `(${any.map(({sql}) => `(${sql})`).join(" OR ")})`, params: any.flatMap(({params}) => params)};
}

function agencyNotes(text: string, match: Match, ref: Reference): Note[] {
  const asked = `agency ${quoted(text)}`;
  if (match.general) {
    return [note("agency_too_general", `${asked} is too general, so it matched nothing: many agencies have such words in their names. Give a full name, an abbreviation or a code, e.g. Forest Service, NIH or HHS-FDA.`)];
  }
  if (!match.codes.length) {
    const top = [...(ref.labels.get("top_agency")?.keys() ?? [])].sort();
    return [note("agency_not_matched", `No agency name or code matched ${quoted(text)}. Try a department name, a sub-agency name or a code such as HHS-NIH11.`
      + (top.length ? ` Top-level codes: ${top.join(", ")}.` : ""))];
  }
  const {named, whole, unfiled, remarks} = match;
  const notes: Note[] = [];
  const offices = whole.length > named.length ? `, with the offices under ${named.length === 1 ? "it" : "them"}` : "";
  if (match.list) {
    const names = [...(named.length ? [listedAgencies(named) + offices] : []), ...unfiled.map(({office}) => office.name)];
    notes.push(note("agency_list", [`${asked} was read as a list, and opportunities from any agency in it are included: ${names.join("; ")}.`,
      ...(match.unmatched.length ? [`Nothing matched ${match.unmatched.map(quoted).join(" or ")}.`] : []), ...remarks].join(" ")));
  } else if (named.length) {
    notes.push(note(remarks.includes(PARTIAL) ? "agency_partial_name" : named.length > 1 ? "agency_ambiguous" : "agency_matched", [`${asked} matched ${listedAgencies(named)}${offices}.`,
      ...(named.length > 1 ? ["For only one of these, use its code."] : []), ...remarks].join(" ")));
  }
  for (const {office, agencies} of unfiled) {
    const {length} = office.listings ?? [];
    const test = `name it${office.listings ? ` or have its assistance listing${length > 1 ? "s" : ""} (${office.listings.join(", ")})` : ""}`;
    const own = !named.length && !match.list ? remarks.map(remark => ` ${remark}`).join("") : "";
    notes.push(note("agency_without_code", `${office.name} (${office.short}) has no agency code on Grants.gov. ${agencies.length
      ? `Its opportunities are filed under ${listedAgencies(agencies)}; those that ${test} are included. Any that do not are missing: for everything filed there, use ${agencies.length > 1 ? "those codes" : "that code"}.`
      : `Opportunities of any agency that ${test} are included.`}${own}`));
  }
  return notes;
}

interface Ranges {
  posted: [string | null, string | null];
  closing: [string | null, string | null];
  /** 0 is no limit. */
  least: number;
  most: number;
}

/** The dates and award ceilings asked for, checked. */
function rangesOf(args: Row, readAs: Note[] = []): Ranges {
  const posted = dateRange(args, "posted_from", "posted_to", readAs);
  const closing = dateRange(args, "closing_from", "closing_to", readAs);
  const [least, most] = [args.min_award_ceiling ?? 0, args.max_award_ceiling ?? 0];
  if (most > 0 && least > most) throw new ToolError(`min_award_ceiling must not be more than max_award_ceiling (got ${least} and ${most}).`);
  return {posted, closing, least, most};
}

/** `picked`: the opportunities are few and known (`among`), so each one's codes are looked up rather than every opportunity with a code. */
function buildQuery(args: Row, ref: Reference, today: string, defaultStatuses: boolean, picked = false): Query {
  const notes: Note[] = [];
  const conditions: Condition[] = [];
  const where = (sql: string, ...params: unknown[]) => conditions.push({sql, params});
  const by = (...settings: string[]) => { conditions.at(-1)!.settings = settings; };
  const listed = (table: string, codes: string[]) =>
    where(picked ? `EXISTS (SELECT 1 FROM ${table} x WHERE x.grant_id = g.id AND x.code IN (${codes.map(() => "?").join(", ")}))`
      : `g.id IN (SELECT grant_id FROM ${table} WHERE code IN (${codes.map(() => "?").join(", ")}))`, ...codes);

  for (const [field, code] of [["keywords", "keywords_blank"], ["agency", "agency_blank"], ["assistance_listing", "listing_blank"]] as const) {
    if (args[field] !== null && args[field].trim() === "") notes.push(note(code, `${field} was blank, so it was left out of the search.`));
  }
  let match: string | null = null;
  let ifNone: Note[] = [];
  let percents: string[] = [];
  if (args.keywords !== null && args.keywords.trim() !== "") {
    const parsed = keywordQuery(args.keywords, ref.stemmed);
    ({match, ifNone, percents} = parsed);
    notes.push(...parsed.notes);
  }
  const statuses: string[] = args.statuses;
  const status = statusSql(statuses, today);
  if (status) conditions.push({...status, settings: ["statuses"]});

  let agency: Match | null = null;
  if (args.agency !== null && args.agency.trim() !== "") {
    agency = matchAgencies(args.agency, ref.agencies);
    conditions.push({...agencySql(agency), settings: ["agency"]});
    notes.push(...agencyNotes(args.agency, agency, ref));
  }
  if (args.assistance_listing !== null && args.assistance_listing.trim() !== "") {
    const listing = args.assistance_listing.trim().toUpperCase().replace(/^(?:CFDA|ALN)\s*/, "");
    if (!/^\d{2}(?:\.[0-9A-Z]{0,3})?$/.test(listing)) {
      throw new ToolError(`assistance_listing: ${quoted(args.assistance_listing)} is not a valid assistance listing number. `
        + "Use a number such as 93.103, or a two-digit prefix such as 93.");
    }
    // Every number that starts with it.
    const start = listing.length === 2 ? `${listing}.` : listing;
    where("g.id IN (SELECT grant_id FROM grant_cfda WHERE number >= ? AND number < ?)", start, `${start}~`);
  }
  if (args.funding_instruments) {
    const names = Object.keys(INSTRUMENTS);
    const given: string[] = args.funding_instruments.filter((value: string) => !names.includes(value));
    if (given.length) notes.push(note("instruments_read_as", `funding_instruments was read as: ${given.map(code => `${quoted(code)} as ${names.find(name => INSTRUMENTS[name] === code)}`).join("; ")}.`));
    listed("grant_instrument", [...new Set<string>(args.funding_instruments.map((value: string) => INSTRUMENTS[value] ?? value))]);
  }
  if (args.eligibility) {
    const readAs: string[] = [];
    const codes = codesFor(ref, "eligibility", "eligibility", "applicant type", args.eligibility, readAs);
    if (readAs.length) notes.push(note("eligibility_read_as", `eligibility was read as: ${readAs.join("; ")}.`));
    listed("grant_eligibility", codes);
    conditions.at(-1)!.applicants = codes;
    by("eligibility");
  }
  if (args.categories) listed("grant_category", codesFor(ref, "category", "categories", "funding category", args.categories));

  const {posted: [postedFrom, postedTo], closing: [closingFrom, closingTo], least, most} = rangesOf(args, notes);
  if (postedFrom) { where("g.post_date >= ?", postedFrom); by("posted_from"); }
  if (postedTo) { where("g.post_date <= ?", postedTo); by("posted_to"); }
  if (closingFrom || closingTo) {
    const forecasts = statuses.includes("forecasted");
    conditions.push(closingSql(closingFrom, closingTo, forecasts, today));
    by(...(closingFrom ? ["closing_from"] : []), ...(closingTo ? ["closing_to"] : []));
    notes.push(note("no_close_date_left_out", `closing_from and closing_to leave out opportunities with no close date.${forecasts ? " Forecasts have only an estimated close date, which can change; those whose estimate is in the range are included." : ""}`));
  }
  if (args.cost_sharing !== null) where("g.cost_sharing = ?", args.cost_sharing ? 1 : 0);
  // Last, so every other condition is in `unpriced`. "+" keeps the planner off the ceilings' index, which holds every archived
  // opportunity too: without those, the statuses' own index reads far fewer rows.
  const ceiling = (sql: string) => statuses.includes("archived") ? sql : sql.replaceAll("g.award_ceiling", "+g.award_ceiling");
  const unpriced = least > 0 || most > 0 ? [...conditions, {sql: ceiling(NO_CEILING), params: []}] : null;
  const limits = [...(least > 0 ? ["min_award_ceiling"] : []), ...(most > 0 ? ["max_award_ceiling"] : [])];
  if (unpriced) { where(ceiling(STATED_SQL)); by(...limits); }
  if (least > 0) { where(ceiling("g.award_ceiling >= ?"), least); by("min_award_ceiling"); }
  if (most > 0) { where(ceiling("g.award_ceiling <= ?"), most); by("max_award_ceiling"); }
  const ceilings = limits.join(" and ");
  if (defaultStatuses) notes.push(note("default_statuses", 'Only open (posted) and forecasted opportunities are included; set statuses to include "closed" or "archived" ones.'));
  return {match, percents, conditions, statuses, status, notes, ifNone, unpriced, ceilings, agency};
}

/** The opportunities to look at, as g. With `among`, CROSS JOIN reads those alone, whatever the planner thinks of the filters. */
const fromSql = ({among}: Query): string => among === undefined ? "FROM grants g" : "FROM json_each(?) j CROSS JOIN grants g ON g.id = j.value";

/** "WHERE ..." and the values of fromSql and it, keywords included as a condition on g.id. */
function whereSql(query: Query, conditions = query.conditions): Condition {
  const all = [...conditions];
  if (query.match !== null) all.push({sql: "g.id IN (SELECT rowid FROM grants_fts WHERE grants_fts MATCH ?)", params: [query.match]});
  return {sql: all.length ? ` WHERE ${all.map(c => c.sql).join(" AND ")}` : "", params: [...(query.among === undefined ? [] : [query.among]), ...all.flatMap(c => c.params)]};
}

const plural = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`;

/** Counts that go in the notes, read in the same batch as the answer. */
interface Extra {
  statement: Statement;
  /** Its note for the count, when that is not 0. */
  note?(n: number): Note;
  /** For a statement that counts more than one thing. */
  notes?(rows: Row[]): Note[];
}

/** What the applicant types asked for left out though it may be open to them: opportunities that list only "Others", whose
 * text says who can apply, and unrestricted ones. Every opportunity the other filters find is looked at once, by its ID. */
function applicantCount(db: Database, query: Query): Extra[] {
  const codes = query.conditions.find(({applicants}) => applicants)?.applicants;
  if (!codes || (codes.includes("25") && codes.includes("99"))) return [];
  const where = whereSql(query, query.conditions.filter(({applicants}) => !applicants));
  return [{
    statement: db.prepare(`SELECT (SELECT CASE WHEN MAX(e.code IN (${codes.map(() => "?").join(", ")})) THEN '' WHEN MAX(e.code = '99') THEN '99' WHEN COUNT(*) = 1 THEN MAX(e.code) ELSE '' END `
      + `FROM grant_eligibility e WHERE e.grant_id = g.id) AS only, COUNT(*) AS n ${fromSql(query)}${where.sql} GROUP BY 1`).bind(...codes, ...where.params),
    notes: rows => {
      const left = (code: string): number => rows.find(({only}) => only === code)?.n ?? 0;
      const [others, unrestricted] = [left("25"), left("99")];
      return [
        ...(others ? [note("others_left_out", `${plural(others, "more opportunity matches the rest of this search but lists", "more opportunities match the rest of this search but list")} only "Others" (code 25) as who can apply, so ${others === 1 ? "it is" : "they are"} not included. `
          + `The eligibility text often admits the type asked for: add "25" to eligibility to include ${others === 1 ? "it" : "them"}, then read eligibility_text in get_grant, or the announcement, to see who can apply.`)] : []),
        ...(unrestricted ? [note("unrestricted_left_out", `${plural(unrestricted, "more opportunity matches the rest of this search but is", "more opportunities match the rest of this search but are")} filed as Unrestricted (code 99), open to any type of applicant, so ${unrestricted === 1 ? "it is" : "they are"} not included; `
          + `add "99" to eligibility to include ${unrestricted === 1 ? "it" : "them"}.`)] : []),
      ];
    },
  }];
}

/** What a minimum or maximum award ceiling left out for having none. */
function unpricedCount(db: Database, query: Query): Extra[] {
  if (!query.unpriced) return [];
  const where = whereSql(query, query.unpriced);
  return [{
    statement: db.prepare(`SELECT COUNT(*) AS n ${fromSql(query)}${where.sql}`).bind(...where.params),
    note: n => note("min_ceiling_left_out_blanks", `${query.ceilings} left out ${plural(n, "opportunity that matches", "opportunities that match")} the other filters but ${n === 1 ? "gives" : "give"} no award ceiling (blank, $0, or a placeholder such as $1 or $999,999,999).`),
  }];
}

/** With the largest awards first, the matches moved to the end for a placeholder ceiling. */
function placeholderCount(db: Database, query: Query, sort: string): Extra[] {
  if (sort !== "largest_award") return [];
  const where = whereSql(query, [...query.conditions, {sql: PLACEHOLDER_SQL, params: []}]);
  return [{
    statement: db.prepare(`SELECT COUNT(*) AS n FROM grants g${where.sql}`).bind(...where.params),
    note: n => note("placeholder_ceilings_last", `${n} of the matches ${n === 1 ? "has an award ceiling that looks like a placeholder" : "have an award ceiling that looks like a placeholder"}, such as $1 or $999,999,999, so ${n === 1 ? "it was" : "they were"} sorted as not stated, after every stated ceiling.`),
  }];
}

/** Forecasts among the matches whose estimated close date has passed. */
function overdueCount(db: Database, query: Query, today: string, sort: string): Extra[] {
  if (!query.statuses.includes("forecasted")) return [];
  const where = whereSql(query, [...query.conditions,
    {sql: "g.record_type = 'forecast' AND g.est_close_date < ? AND (g.archive_date IS NULL OR g.archive_date >= ?)", params: [today, today]}]);
  return [{
    statement: db.prepare(`SELECT COUNT(*) AS n FROM grants g${where.sql}`).bind(...where.params),
    note: n => note("forecast_dates_passed", `${n} of the matches ${n === 1 ? "is a forecast whose estimated close date has" : "are forecasts whose estimated close dates have"} already passed. Grants.gov still lists ${n === 1 ? "it as a forecast" : "them as forecasts"}`
      + `${sort === "closing_soonest" ? `; ${n === 1 ? "it comes" : "they come"} after the opportunities with dates still ahead` : ""}.`),
  }];
}

/** Opportunities of the department asked for that Grants.gov files under another one's codes. */
function elsewhereCount(db: Database, query: Query): Extra[] {
  const whole = new Set(query.agency?.whole);
  return Object.entries(FILED_ELSEWHERE).filter(([top]) => whole.has(top)).map(([top, all]) => {
    const codes = all.filter(code => whole.has(code));
    const where = whereSql(query, [...query.conditions, inCodes(codes)]);
    return {
      statement: db.prepare(`SELECT COUNT(*) AS n ${fromSql(query)}${where.sql}`).bind(...where.params),
      note: n => note("agency_filed_elsewhere", `${n} of the matches ${n === 1 ? "is a" : "are"} ${ELSEWHERE_NAMES[top]} ${n === 1 ? "opportunity" : "opportunities"} that Grants.gov files under other departments' codes (${codes.join(", ")}).`),
    };
  });
}
const ELSEWHERE_NAMES: Record<string, string> = {ED: "Department of Education"};

const extraNotes = (extras: Extra[], results: {results: Row[]}[]) =>
  extras.flatMap(({note, notes}, i) => notes?.(results[i].results) ?? (results[i].results[0].n > 0 ? [note!(results[i].results[0].n)] : []));
/** Whether the agency asked for is none known, which its own note says. */
const noAgency = ({agency}: Query): boolean => agency !== null && !agency.codes.length && !agency.unfiled.length;
/** Why nothing matched: the keywords, or the other filters when the keywords alone find something. None when `extra` or the agency's note says it. */
async function noneNotes(db: Database, query: Query, total: number, extra: Note[]): Promise<Note[]> {
  if (total || extra.length || query.match === null || noAgency(query)) return [];
  if (!query.conditions.length) return query.ifNone;
  const {status} = query;
  const {results: [{n, current}]} = await db.prepare(`SELECT COUNT(*) AS n, ${status ? `COALESCE(SUM(${status.sql}), 0)` : "COUNT(*)"} AS current FROM grants g WHERE g.id IN (SELECT rowid FROM grants_fts WHERE grants_fts MATCH ?)`)
    .bind(...status?.params ?? [], query.match).all();
  if (!n) return query.ifNone;
  return [note("filters_none_matched", current ? `The keywords match ${plural(current, "opportunity", "opportunities")}${status ? " with the statuses searched" : ""}, but the other filters leave ${current === 1 ? "it" : "all of them"} out. Change or remove a filter rather than the keywords.`
    : `The keywords match ${plural(n, "opportunity", "opportunities")}, but none with the statuses searched. Change statuses to include ${n === 1 ? "it" : "them"}, or try other keywords.`)];
}

// ---------- text the file cuts off ----------

/** The most characters Grants.gov's file keeps of each text. */
const TEXT_LIMITS: Record<string, number> = {
  title: 255, description: 18000, eligibility_text: 4000, category_explanation: 2500, close_date_explanation: 4000, est_close_date_explanation: 4000,
  opportunity_category_explanation: 255, more_info_text: 250, more_info_url: 250,
};
/** What the answer calls them, where that differs. */
const FIELD_NAMES: Record<string, string> = {
  est_close_date_explanation: "estimated close date explanation", more_info_text: "more_information text", more_info_url: "more_information url",
  opportunity_category_explanation: "opportunity category explanation",
};
const ESCAPED: Record<string, number> = {"&": 5, "<": 4, ">": 4, '"': 6, "'": 6, "\n": 4};

/** Whether a text looks cut off at the file's limit. The limit counts the file's own spelling, where an
 * apostrophe or a dash can take seven characters, so the length there is estimated: a text within
 * 1 percent of the limit (2 percent for the long ones) that does not end like a sentence counts. */
export function maybeCut(column: string, text: string | null): boolean {
  const limit = TEXT_LIMITS[column];
  const least = limit * (limit > 255 ? 0.98 : 0.99);
  if (!text || text.length * 7 < least || /[.!?;:)\]"\u201d\u2019'>]$/.test(text)) return false;
  let length = 0;
  for (const letter of text) length += ESCAPED[letter] ?? (letter > "~" ? 7 : 1);
  return length >= least;
}

const pageOf = (id: number) => `https://www.grants.gov/search-results-detail/${id}`;

// ---------- one opportunity's fields ----------

const SUMMARY_COLUMNS = "g.id, g.number, g.title, g.record_type, g.agency_code, g.agency_name, g.top_agency_code, g.top_agency_name, "
  + "g.post_date, g.close_date, g.archive_date, g.last_updated, g.close_date_explanation, g.est_post_date, g.est_close_date, "
  + "g.award_ceiling, g.award_floor, g.total_funding, g.expected_awards, g.cost_sharing";
const SIDES = [["instrument", "code"], ["category", "code"], ["eligibility", "code"], ["cfda", "number"]] as const;

/** Full rows for some IDs, in the order given, with each one's listed values. */
async function readGrants(db: Database, ids: number[], columns: string): Promise<{row: Row; lists: Record<string, string[]>}[]> {
  if (!ids.length) return [];
  const list = JSON.stringify(ids);
  const [rows, ...sides] = await db.batch([
    db.prepare(`SELECT ${columns} FROM json_each(?) j JOIN grants g ON g.id = j.value`).bind(list),
    ...SIDES.map(([side, column]) =>
      db.prepare(`SELECT s.grant_id AS id, s.${column} AS value FROM json_each(?) j JOIN grant_${side} s ON s.grant_id = j.value ORDER BY s.grant_id, s.${column}`).bind(list)),
  ]);
  const byId = new Map(rows.results.map(row => [row.id as number, {row, lists: {instrument: [], category: [], eligibility: [], cfda: []} as Record<string, string[]>}]));
  sides.forEach((side, i) => {
    for (const {id, value} of side.results) byId.get(id)?.lists[SIDES[i][0]].push(value);
  });
  return ids.flatMap(id => byId.get(id) ?? []);
}

const cut = (text: string, length: number): string => {
  const points = [...text];
  return points.length <= length ? text : `${points.slice(0, length).join("").trimEnd()}...`;
};

const costSharing = (row: Row): boolean | null => (row.cost_sharing === null ? null : row.cost_sharing === 1);

function summary({row, lists}: {row: Row; lists: Record<string, string[]>}, ref: Reference, today: string): Record<string, Py> {
  const status = statusOf(row, today);
  const notes: Note[] = [];
  if (row.record_type === "forecast") {
    const passed = status === "forecasted" && row.est_close_date !== null && row.est_close_date < today;
    notes.push(note(passed ? "forecast_dates_passed" : "is_forecast", `This is a forecast, not an open opportunity. Estimated posting date: ${row.est_post_date ?? "not given"}. Estimated close date: ${row.est_close_date ?? "not given"}.`
      + (passed ? " That estimated close date has already passed, so this forecast may be out of date." : "")));
  } else if (row.close_date === null) {
    notes.push(note("no_close_date", `No close date is given.${row.close_date_explanation ? ` The posting says: ${cut(row.close_date_explanation, 300)}` : ""}`));
  }
  const ceiling = statedCeiling(row.award_ceiling);
  // A floor of $1 under a real ceiling is kept: it can be meant.
  const filledFloor = row.award_floor === 1 && ceiling === null;
  if (isPlaceholder(row.award_ceiling)) {
    const amount = `Grants.gov has $${row.award_ceiling.toLocaleString("en-US")} as the award ceiling`;
    notes.push(note("award_ceiling_placeholder", filledFloor ? `${amount} and $1 as the award floor, which look like placeholders, so award_ceiling and award_floor are null here: none stated.`
      : `${amount}, which looks like a placeholder, so award_ceiling is null here: none stated.`));
  } else if (filledFloor) {
    notes.push(note("award_ceiling_placeholder", "Grants.gov has $1 as the award floor, which looks like a placeholder, so award_floor is null here: none stated."));
  }
  if (maybeCut("title", row.title)) notes.push(note("text_may_be_cut", "The title may be cut off: Grants.gov's daily file limits its length. The full title is on the opportunity's Grants.gov page (link)."));
  return {
    opportunity_id: row.id,
    opportunity_number: row.number,
    title: row.title,
    status,
    record_type: row.record_type,
    agency: row.agency_name,
    agency_code: row.agency_code,
    top_agency: row.top_agency_name ?? row.top_agency_code,
    posted_date: row.post_date,
    close_date: row.close_date,
    // As get_grant's forecast object names them.
    ...(row.record_type === "forecast" ? {estimated_post_date: row.est_post_date, estimated_close_date: row.est_close_date} : {}),
    archive_date: row.archive_date,
    last_updated: row.last_updated,
    funding_instruments: lists.instrument.map(code => labelOf(ref, "instrument", code)),
    categories: lists.category.map(code => labelOf(ref, "category", code)),
    eligibility: lists.eligibility.map(code => labelOf(ref, "eligibility", code)),
    assistance_listings: lists.cfda,
    // Null is the one way to say that none is stated.
    award_ceiling: ceiling,
    award_floor: filledFloor ? null : row.award_floor,
    total_program_funding: row.total_funding,
    expected_awards: row.expected_awards,
    cost_sharing: costSharing(row),
    link: pageOf(row.id),
    notes,
  };
}

/** Several opportunities' fields, those whose own page says they are out of date marked. */
async function summaries(grants: {row: Row; lists: Record<string, string[]>}[], ref: Reference, today: string, env: ToolEnv): Promise<Record<string, Py>[]> {
  const made = grants.map(grant => summary(grant, ref, today));
  const open = made.filter(({status}) => OPEN.includes(status as string));
  const pages = await outdatedPages(env, open.map(({opportunity_id}) => opportunity_id as number));
  for (const fields of open) {
    const page = pages.get(fields.opportunity_id as number);
    if (page) (fields.notes as Note[]).unshift(pageNote(page, fields.status as string));
  }
  return made;
}

// ---------- search_grants ----------

/** How many of some percentages a text gives. "10 percent" is in the index, but it has no "%", so to it "10%" is any 10:
 * that is looked for in the texts themselves, which is slow, so only among PERCENT_READ matches or fewer. With
 * more, those with "10 percent" fill the first pages anyway. `where`: the search's conditions. */
function percentsSql(numbers: string[], where: Condition): Condition {
  // D1 takes patterns of 50 bytes at most.
  const said = numbers.filter(number => number.length <= 12).map((number): Condition => {
    const words = number.replace(/[^\d]+/g, " ");
    const signs = ["title", "description"].flatMap(column => [`${number}%`, `${number} %`].map(sign => ({column, sign})));
    return {
      sql: `CASE WHEN g.id IN (SELECT rowid FROM grants_fts WHERE grants_fts MATCH ?) THEN 1 WHEN (SELECT COUNT(*) FROM grants g${where.sql}) <= ${PERCENT_READ} THEN (${signs.map(({column}) => `CASE WHEN instr(g.${column}, ?) THEN ' ' || g.${column} GLOB ? END`).join(" OR ")}) END`,
      params: [`{title description} : ("${words} percent" OR "${words} per cent")`, ...where.params, ...signs.flatMap(({sign}) => [sign, `*[^0-9.,]${sign}*`])],
    };
  });
  const params = said.flatMap(condition => condition.params);
  // D1 takes 100 values at most. The order is a help, the answer is not to fail for it.
  if (where.params.length + params.length > 90) return {sql: "", params: []};
  // Not read, or a description left blank: null, which is no.
  return {sql: said.map(({sql}) => `COALESCE(${sql}, 0)`).join(" + "), params};
}

const PERCENT_READ = 1000;

/** ORDER BY for each sort; relevance needs the keyword index in FROM. */
function orderSql(sort: string, today: string, percents: string[], where: Condition): Condition {
  switch (sort) {
    // Title, description, number, agency name, assistance listing.
    case "relevance": {
      const said = percentsSql(percents, where);
      return {sql: `${said.sql ? `${said.sql} DESC, ` : ""}bm25(grants_fts, 10.0, 1.0, 5.0, 3.0, 3.0), g.id DESC`, params: said.params};
    }
    case "newest": return {sql: "g.post_date DESC, g.id DESC", params: []};
    // Ceilings that are stated, then placeholders and $0, then blank ones.
    case "largest_award": {
      return {sql: `CASE WHEN ${STATED_SQL} THEN g.award_ceiling END DESC, g.award_ceiling IS NULL, g.total_funding DESC, g.id DESC`, params: []};
    }
    // Upcoming dates first, then forecasts by an estimated date still ahead, then those with no date,
    // then forecasts whose estimated date has passed and past dates, latest first in each.
    default: return {
      sql: "CASE WHEN g.close_date >= ? THEN 0 WHEN g.close_date < ? THEN 4 WHEN g.est_close_date >= ? THEN 1 WHEN g.est_close_date IS NULL THEN 2 ELSE 3 END, "
        + "CASE WHEN g.close_date >= ? THEN g.close_date END, CASE WHEN g.close_date IS NULL AND g.est_close_date >= ? THEN g.est_close_date END, "
        + "COALESCE(g.close_date, g.est_close_date) DESC, g.id DESC",
      params: [today, today, today, today, today],
    };
  }
}

/** Below this many keyword matches, an answer says what the keywords are not matched against. */
const FEW_MATCHES = 10;
const ATTACHMENTS_NOTE = note("attachments_not_searched", "Keywords here are matched against titles, descriptions, opportunity numbers, agency names and assistance listing numbers, not attachments. "
  + "Grants.gov's own search also reads attachments, so it can find more (https://www.grants.gov/search-grants), and search_attachments here reads those of open and forecasted opportunities.");

async function searchGrants(db: Database, raw: Record<string, unknown>, env: ToolEnv = {}): Promise<Py> {
  const args = validateArgs("search_grants", raw);
  const today = easternToday();
  const ref = await reference(db);
  const query = buildQuery(args, ref, today, (raw.statuses ?? null) === null);
  const {limit, offset} = args;
  const sort: string = args.sort ?? (query.match !== null ? "relevance" : query.statuses.every(s => OPEN.includes(s)) ? "closing_soonest" : "newest");
  if (sort === "relevance" && query.match === null) throw new ToolError('sort "relevance" needs keywords. Add keywords, or use newest, closing_soonest or largest_award.');

  const where = whereSql(query);
  const order = orderSql(sort, today, query.percents, where);
  const page = sort === "relevance"
    ? db.prepare(`SELECT g.id FROM grants_fts JOIN grants g ON g.id = grants_fts.rowid WHERE ${["grants_fts MATCH ?", ...query.conditions.map(c => c.sql)].join(" AND ")} ORDER BY ${order.sql} LIMIT ? OFFSET ?`)
      .bind(query.match, ...query.conditions.flatMap(c => c.params), ...order.params, limit, offset)
    : db.prepare(`SELECT g.id FROM grants g${where.sql} ORDER BY ${order.sql} LIMIT ? OFFSET ?`).bind(...where.params, ...order.params, limit, offset);
  const extras = [...elsewhereCount(db, query), ...applicantCount(db, query), ...unpricedCount(db, query), ...overdueCount(db, query, today, sort), ...placeholderCount(db, query, sort)];
  const [count, ids, ...counted] = await db.batch([db.prepare(`SELECT COUNT(*) AS n FROM grants g${where.sql}`).bind(...where.params), page, ...extras.map(extra => extra.statement)]);
  const total = count.results[0].n as number;
  const found = await readGrants(db, ids.results.map(row => row.id), SUMMARY_COLUMNS);

  const extra = extraNotes(extras, counted);
  const notes = [...staleNotes(ref.fileDate, today), ...query.notes, ...extra, ...await noneNotes(db, query, total, extra)];
  if (query.match !== null && total < FEW_MATCHES) notes.push(ATTACHMENTS_NOTE);
  const end = offset + found.length;
  const more = found.length > 0 && end < total;
  const nextOffset = more && end <= MAX_OFFSET ? end : null;
  if (nextOffset !== null) notes.unshift(note("more_pages", `Showing ${offset + 1} through ${end} of ${total}; call again with offset=${end} for more.`));
  else if (more) notes.unshift(note("paging_limit", `Showing ${offset + 1} through ${end} of ${total}. Paging stops at offset ${MAX_OFFSET}; narrow the filters to see the rest.`));
  else if (!found.length && total > 0) notes.unshift(note("offset_past_end", `offset ${offset} is past the last of ${total} matches.`));
  return {
    total_matches: total, returned: found.length, offset, next_offset: nextOffset, sort, data_as_of: ref.fileDate,
    results: await summaries(found, ref, today, env), notes,
  };
}

// ---------- get_grant ----------

/** Letters and digits only, for numbers typed with other punctuation. */
const bare = (text: string) => text.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "");

async function idsForNumber(db: Database, number: string): Promise<number[]> {
  const words = number.replace(/[^\p{L}\p{N}]+/gu, " ").trim();
  if (!words) throw new ToolError(`opportunity_number ${quoted(number)} is not a valid opportunity number.`);
  const {results} = await db.prepare("SELECT g.id, g.number FROM grants_fts JOIN grants g ON g.id = grants_fts.rowid WHERE grants_fts MATCH ? ORDER BY g.post_date DESC, g.id DESC")
    .bind(`number : "${words}"`).all();
  const exact = results.filter(row => row.number.trim().toLowerCase() === number.toLowerCase());
  return (exact.length ? exact : results.filter(row => bare(row.number) === bare(number))).map(row => row.id);
}

/** The one opportunity a call names, by opportunity_id or opportunity_number; null when by neither. */
function named(args: Row): {id: number | null; number: string | null} | null {
  const number: string | null = args.opportunity_number?.trim() || null;
  if (args.opportunity_id !== null && number !== null) throw new ToolError("Pass opportunity_id or opportunity_number, not both.");
  return args.opportunity_id === null && number === null ? null : {id: args.opportunity_id, number};
}
const notInFile = (id: number | null, number: string | null, ref: Reference): ToolError =>
  new ToolError(`No opportunity with ${number === null ? `ID ${id}` : `number ${quoted(number)}`} is in Grants.gov's public daily file of ${ref.fileDate}. Check it against search_grants results.`);

const RECORD_LEFT_OUT = note("record_left_out", "The rest of this opportunity's record is left out when attachment_offset is above 0. For it, call get_grant with only the opportunity_id.");

async function getGrant(db: Database, raw: Record<string, unknown>, env: ToolEnv = {}): Promise<Py> {
  const args = validateArgs("get_grant", raw);
  const wanted = asksForText(args);
  const asked = named(args);
  if (!asked) throw new ToolError("opportunity_id or opportunity_number is required.");
  const {number} = asked;
  const today = easternToday();
  const ref = await reference(db);
  const ids: number[] = number === null ? [args.opportunity_id] : await idsForNumber(db, number);
  if (ids.length > 1) {
    const found = await readGrants(db, ids.slice(0, MAX_NUMBER_MATCHES), SUMMARY_COLUMNS);
    const notes = [...staleNotes(ref.fileDate, today), note("number_shared", `${ids.length} records have this opportunity number. Call get_grant again with one record's opportunity_id.${wanted ? ` ${args.attachment_index !== null ? "attachment_index" : "attachment_filename"} was not applied, since it is about one record's attachments: send it with that opportunity_id.` : ""}`)];
    if (ids.length > found.length) notes.push(note("number_list_cut", `Only the newest ${found.length} are listed.`));
    return {total_matches: ids.length, returned: found.length, data_as_of: ref.fileDate, results: await summaries(found, ref, today, env), notes};
  }
  const [grant] = await readGrants(db, ids, "g.*");
  if (!grant) throw notInFile(args.opportunity_id, number, ref);
  const {row} = grant;
  const {notes, ...fields} = summary(grant, ref, today);
  const about = {id: row.id, status: fields.status as string, lastUpdated: row.last_updated, page: pageOf(row.id), moreInformation: Boolean(row.more_info_url?.trim() || row.more_info_text?.trim())};
  if (wanted && laterPart(args)) {
    const attached = await attachmentFields(env, {...about, moreInformation: false}, args, wanted);
    return {
      opportunity_id: row.id, opportunity_number: row.number, title: row.title, status: about.status, agency: row.agency_name, close_date: row.close_date,
      ...(row.record_type === "forecast" ? {estimated_close_date: row.est_close_date} : {}), link: about.page,
      ...attached.fields,
      data_as_of: ref.fileDate,
      notes: [...staleNotes(ref.fileDate, today), ...(attached.first ? [attached.first] : []),
        ...(notes as Note[]).filter(text => /forecast/.test(noteCode(text))), ...attached.notes, RECORD_LEFT_OUT],
    };
  }
  if (row.opportunity_category_explanation) (notes as Note[]).push(note("category_explanation", `Opportunity category explanation: ${row.opportunity_category_explanation}`));
  const cutOff = Object.keys(TEXT_LIMITS).filter(column => column !== "title" && maybeCut(column, row[column]));
  if (cutOff.length) {
    (notes as Note[]).push(note("text_may_be_cut", `${cutOff.map(column => FIELD_NAMES[column] ?? column).join(", ")} may be cut off: Grants.gov's daily file limits the length of each text. The full text is on the opportunity's Grants.gov page: ${pageOf(row.id)}`));
  }
  const attached = await attachmentFields(env, about, args, wanted);
  if (attached.failed) env.ATTACHMENTS_FAILED?.();
  (notes as Note[]).push(...attached.notes);
  (notes as Note[]).unshift(...staleNotes(ref.fileDate, today), ...(attached.first ? [attached.first] : []));
  return {
    ...fields,
    description: row.description,
    eligibility_text: row.eligibility_text,
    category_explanation: row.category_explanation,
    close_date_explanation: row.close_date_explanation,
    version: row.version,
    opportunity_category: row.opportunity_category === null ? null : labelOf(ref, "opportunity_category", row.opportunity_category),
    contact: {text: row.contact_text, email: row.contact_email, email_label: row.contact_email_label, name: row.contact_name, phone: row.contact_phone,
      ...(row.record_type !== "forecast" && row.contact_name === null && row.contact_phone === null ? {note: note("contact_not_in_file", `Grants.gov's daily file has separate contact name and phone fields for forecasts only. If text does not give them, see the opportunity's Grants.gov page: ${pageOf(row.id)}`)} : {})},
    more_information: {url: row.more_info_url, text: row.more_info_text},
    ...(row.record_type === "forecast" ? {forecast: {
      fiscal_year: row.fiscal_year,
      estimated_post_date: row.est_post_date,
      estimated_close_date: row.est_close_date,
      estimated_close_date_explanation: row.est_close_date_explanation,
      estimated_award_date: row.est_award_date,
      estimated_project_start_date: row.est_project_start_date,
    }} : {}),
    ...attached.fields,
    data_as_of: ref.fileDate,
    notes,
  };
}

// ---------- search_attachments ----------

/** buildQuery's filters, all left out. */
const NO_FILTERS = {keywords: null, agency: null, assistance_listing: null, funding_instruments: null, eligibility: null, categories: null,
  posted_from: null, posted_to: null, closing_from: null, closing_to: null, min_award_ceiling: null, max_award_ceiling: null, cost_sharing: null};
/** The filters of search_attachments; `keywords` is for the attachments. */
const attachmentFilters = ({agency, eligibility, statuses, posted_from, posted_to, closing_from, closing_to, min_award_ceiling, max_award_ceiling}: Row): Row =>
  ({...NO_FILTERS, agency, eligibility, statuses, posted_from, posted_to, closing_from, closing_to, min_award_ceiling, max_award_ceiling});

/** What is in quotes in some keywords, as a query that any of it matches, or null. A phrase to leave out can be among
 * them: no attachment found has it, so it changes nothing. */
function quotedPart(keywords: string): string | null {
  const phrases = [...doubleQuoted(keywords).text.matchAll(/["\u201c\u201d]([^"\u201c\u201d]*)["\u201c\u201d]/g)].map(([, phrase]) => phrase).filter(phrase => /[\p{L}\p{N}]/u.test(phrase));
  return phrases.length ? phrases.map(phrase => `(${keywordQuery(`"${phrase}"`, false, "attachments").match})`).join(" OR ") : null;
}

/** Statuses whose attachments are not read, asked for in whatever form: said before the check that would only list the others. */
function refuseUncovered(statuses: unknown): void {
  if ((typeof statuses === "string" || Array.isArray(statuses)) && /\b(?:closed|archived)\b/i.test(String(statuses))) {
    throw new ToolError("'statuses' must be one of: posted, forecasted. The text of attachments covers open and forecasted opportunities only. "
      + "For a closed or archived one, find it with search_grants and open its attachments on its Grants.gov page (link).");
  }
}

const TEXT_ONLY = note("attachment_text_only", "Only the text of attachments is searched here, and many opportunities, most forecasts among them, have none. For titles and descriptions, use search_grants.");
/** For the opportunities listed that have older versions of their announcement too. */
const versionNotes = (n: number): Note[] => (n ? [note("attachment_versions", `${n} of the opportunities listed here ${n === 1 ? "has more than one version of its announcement" : "have more than one version of their announcement"}. newest_announcement names the newest, and matches marked older_version came before it: `
  + "dates, amounts and rules in them may have changed since, so check the newest first. Some amendments only add to an older version.")] : []);

/** What a result of search_attachments says of its opportunity. */
function attachedTo({row, lists}: {row: Row; lists: Record<string, string[]>}, about: {newest: Row | null; outdated: Row | null}, matching: number, ref: Reference, today: string): Record<string, Py> {
  return {
    opportunity_id: row.id, opportunity_number: row.number, title: row.title, status: statusOf(row, today), agency: row.agency_name, agency_code: row.agency_code,
    close_date: row.close_date, ...(row.record_type === "forecast" ? {estimated_close_date: row.est_close_date} : {}), eligibility: lists.eligibility.map(code => labelOf(ref, "eligibility", code)), cost_sharing: costSharing(row), link: pageOf(row.id),
    ...(about.outdated ? {notes: [pageNote(about.outdated, statusOf(row, today))]} : {}),
    matching_attachments: matching,
    ...(about.newest ? {newest_announcement: {position: about.newest.position, name: about.newest.name, created: about.newest.created ?? null, ...updated(about.newest)}} : {}),
  };
}

/** Words and phrases looked for in one call inside one opportunity: each is a search of its own. */
const MAX_WORDS = 10;
/** As in tools-contract.json. */
const DEFAULT_PASSAGES = 20;

/** "a", "a and b", "a, b and c". */
const inWords = (list: string[]): string => [...(list.length > 2 ? [list.slice(0, -2).join(", ")] : []), list.slice(-2).join(" and ")].join(", ");

/** The settings a named opportunity does not match, which leave nothing to search. */
async function unmatched(db: Database, query: Query, id: number): Promise<string[]> {
  if (!query.conditions.length) return [];
  const {results: [row]} = await db.prepare(`SELECT ${query.conditions.map(({sql}, i) => `(${sql}) AS c${i}`).join(", ")} FROM grants g WHERE g.id = ?`)
    .bind(...query.conditions.flatMap(({params}) => params), id).all();
  return [...new Set(query.conditions.flatMap(({settings}, i) => (row[`c${i}`] ? [] : settings ?? [])))];
}

/** Says so, and for applicant types and ceilings what the opportunity has instead, as a search of many says what those left out. */
function unmatchedNote(settings: string[], {row, lists}: {row: Row; lists: Record<string, string[]>}, ref: Reference): Note {
  const types = lists.eligibility.map(code => `${code} (${labelOf(ref, "eligibility", code)})`);
  return note("filters_none_matched", `This opportunity does not match the ${inWords(settings)} ${settings.length === 1 ? "filter" : "filters"}, so its attachments were not searched and nothing is shown. `
    + (settings.includes("eligibility") ? `${types.length ? `The applicant types it lists: ${types.join("; ")}.` : "It lists no applicant types."}${lists.eligibility.includes("25") ? " Its eligibility_text in get_grant says who the others are." : ""} ` : "")
    + (settings.some(setting => setting.endsWith("_award_ceiling")) && statedCeiling(row.award_ceiling) === null ? "It gives no award ceiling (blank, $0, or a placeholder such as $1 or $999,999,999). " : "")
    + `To search them, leave out ${settings.length === 1 ? "that filter" : "those filters"}.`);
}

/** search_attachments for one opportunity: every passage that has any of the words, by word, and which words are nowhere in it. */
async function searchInside(db: Database, args: Row, one: {id: number | null; number: string | null}, env: ToolEnv): Promise<Py> {
  // Any limit does no harm, and clients send the default.
  if (args.offset > 0) {
    throw new ToolError(`offset must be 0 with ${one.number === null ? "opportunity_id" : "opportunity_number"}: there is only one opportunity to list. For more passages from each attachment, raise max_passages. To read on in one, call get_grant with its attachment_index and attachment_offset.`);
  }
  const {words, exact, notes: keywordNotes, ifNone, without} = keywordQuery(args.keywords, false, "attachments", true);
  if (words.length > MAX_WORDS) throw new ToolError(`keywords has ${words.length} words and phrases. For one opportunity, use at most ${MAX_WORDS} in a call.`);
  rangesOf(args);
  if (!env.ATTACHMENTS_DB) {
    // Before the first read: D1 bills by rows read.
    env.ATTACHMENTS_FAILED?.();
    throw searchFailed("failed");
  }
  const today = easternToday();
  const ref = await reference(db);
  const ids = one.number === null ? [one.id!] : await idsForNumber(db, one.number);
  const grants = await readGrants(db, ids.slice(0, MAX_NUMBER_MATCHES), `${SUMMARY_COLUMNS}, g.more_info_url, g.more_info_text`);
  if (!grants.length) throw notInFile(one.id, one.number, ref);
  // As get_grant: which one is meant is for the caller to say.
  if (ids.length > 1) {
    const covered = grants.some(({row}) => OPEN.includes(statusOf(row, today)));
    throw new ToolError(`${ids.length} records have this opportunity number, so opportunity_id is required: ${ids.length > grants.length ? `the newest ${grants.length} are ` : ""}${grants.map(({row}) => `${row.id} (${statusOf(row, today)})`).join(", ")}. `
      + (covered ? "Call search_attachments again with the opportunity_id of an open or forecasted one." : "None is open or forecasted, and the text of attachments covers those only: call get_grant with an opportunity_id for its record and its Grants.gov page."));
  }
  const [grant] = grants;
  const {row} = grant;
  if (!OPEN.includes(statusOf(row, today))) {
    throw new ToolError(`The text of attachments covers open and forecasted opportunities only, and this one is ${statusOf(row, today)}. Open its attachments on its Grants.gov page: ${pageOf(row.id)}`);
  }
  const query = buildQuery(attachmentFilters(args), ref, today, false, true);
  const failing = await unmatched(db, query, row.id);
  const read = await insideAttachments(env.ATTACHMENTS_DB, failing.length ? [] : exact, failing.length || !without ? null : without.exact, row.id);
  if (read.state !== "ok") {
    if (read.state !== "none") env.ATTACHMENTS_FAILED?.();
    throw searchFailed(read.state);
  }
  const answer = (results: Py[], notes: Note[]): Py => ({
    total_matches: results.length, returned: results.length, offset: 0, next_offset: null, attachments_read_at: read.run.readAt, data_as_of: ref.fileDate,
    results, notes: [...staleNotes(ref.fileDate, today), ...notes, TEXT_ONLY],
  });
  if (failing.length) return answer([], [...keywordNotes, ...query.notes, unmatchedNote(failing, grant, ref)]);

  const {files, matching, searched, withoutText, repeated} = read.inside;
  const shown = matching.filter(({passages}) => passages.length);
  const {chosen, total} = choosePassages(shown, args.max_passages);
  const leftOut = matching.reduce((sum, file) => sum + file.leftOut, 0);
  // A word is found wherever it is, in a passage that is left out too.
  const absent = words.map(({word}) => word).filter(word => !matching.some(({matches}) => matches.get(word)));
  const hidden = words.map(({word}) => word).filter(word => !absent.includes(word) && !shown.some(({passages}) => passages.some(passage => passage.words.has(word))));
  const listed = (list: string[], by = ", ") => list.map(word => JSON.stringify(word)).join(by);
  const n = withoutText.length;
  return answer(shown.length ? [{
    ...attachedTo(grant, {newest: newest(files), outdated: outdatedPage(files)}, shown.length, ref, today),
    words_not_found: absent,
    attachments_searched: searched,
    attachments_without_text: withoutText.map(({position, name, reason}) => ({position, name, reason: reason ?? null})),
    attachments: insideFiles(shown, words.map(({word}) => word), chosen),
  }] : [], [
    ...(chosen.size < total ? [note("more_passages", `Showing ${chosen.size} of ${total} passages. Raise max_passages, or search for fewer words or a longer phrase, to see the rest.`)] : []),
    ...(absent.length && searched ? [note("words_not_found", `Not found in any of this opportunity's attachments that have text: ${listed(absent)}.`)] : []),
    ...(hidden.length ? [note("words_left_out", `Found only in passages that were left out: ${listed(hidden)}.`)] : []),
    ...(!files.length ? [noAttachments(pageOf(row.id), Boolean(row.more_info_url?.trim() || row.more_info_text?.trim()))]
      : n ? [note("attachments_without_text", `${n} of this opportunity's ${plural(files.length, "attachment", "attachments")} ${n === 1 ? "has" : "have"} no text here, so ${n === 1 ? "it was" : "they were"} not searched: `
        + `${n === 1 ? "position" : "positions"} ${inWords(withoutText.map(({position}) => String(position)))}. Open ${n === 1 ? "it" : "them"} on its Grants.gov page: ${pageOf(row.id)}`)] : []),
    ...(repeated.length ? [note("attachments_same_text", `${repeated.length} of this opportunity's ${files.length} attachments ${repeated.length === 1 ? "has" : "have"} the same text as another one, so that text was searched once: `
      + `${repeated.length === 1 ? "position" : "positions"} ${inWords(repeated.map(({position, same}) => `${position} (same as ${same})`))}.`)] : []),
    ...keywordNotes,
    // Here a minus leaves out passages, which the setting's description says of whole attachments.
    ...(without && matching.length ? [note("keywords_exclusion", leftOut
      ? `Passages that mention ${listed(without.words, " or ")} were left out: ${leftOut} of the ${total + leftOut} found. With one opportunity, a minus leaves out passages, not whole attachments, and matches_by_word still counts the words in them.`
      : `No passage found mentions ${listed(without.words, " or ")}, so none was left out. With one opportunity, a minus leaves out passages, not whole attachments.`)] : []),
    ...query.notes, ...(matching.length ? [] : ifNone),
    ...versionNotes(shown.length && newest(files) ? 1 : 0),
  ]);
}

async function searchAttachments(db: Database, raw: Record<string, unknown>, env: ToolEnv = {}): Promise<Py> {
  refuseUncovered(raw.statuses);
  const args = validateArgs("search_attachments", raw);
  const {limit, offset} = args;
  const one = named(args);
  if (one) return searchInside(db, args, one, env);
  // The default, sent by clients that send every setting, asks for nothing.
  if (args.max_passages !== DEFAULT_PASSAGES) throw new ToolError("max_passages requires opportunity_id or opportunity_number.");
  // The attachments' own index always holds whole words.
  const {notes: keywordNotes, ifNone, ...sought} = keywordQuery(args.keywords, false, "attachments");
  rangesOf(args);
  if (!env.ATTACHMENTS_DB) {
    // For as long as the origin server cannot answer, which can be a minute. Before the first read: D1 bills by rows read.
    env.ATTACHMENTS_FAILED?.();
    throw searchFailed("failed");
  }
  const today = easternToday();
  const ref = await reference(db);
  const query = buildQuery(attachmentFilters(args), ref, today, false, true);
  const hits = await findAttachments(env.ATTACHMENTS_DB, sought);
  if (hits.state !== "ok") {
    if (hits.state !== "none") env.ATTACHMENTS_FAILED?.();
    throw searchFailed(hits.state);
  }
  const filtered = {...query, among: JSON.stringify([...hits.found.keys()])};
  const where = whereSql(filtered);
  const extras = [...elsewhereCount(db, filtered), ...applicantCount(db, filtered), ...unpricedCount(db, filtered)];
  const [{results}, ...counted] = await db.batch([db.prepare(`SELECT g.id ${fromSql(filtered)}${where.sql}`).bind(...where.params), ...extras.map(({statement}) => statement)]);
  const extra = extraNotes(extras, counted);
  const ranked = rank(new Map(results.map(({id}) => [id as number, hits.found.get(id)!])));
  const total = ranked.length;
  const page = ranked.slice(offset, offset + limit);
  const [grants, matches] = await Promise.all([readGrants(db, page.map(({id}) => id), SUMMARY_COLUMNS), shownMatches(env.ATTACHMENTS_DB, sought, quotedPart(args.keywords), page, hits.read)]);
  if (!matches) {
    env.ATTACHMENTS_FAILED?.();
    throw searchFailed("failed");
  }
  // How many opportunities have each file, whatever the filters.
  const holders = new Map<string, number>();
  for (const files of hits.found.values()) for (const {file_id} of files) holders.set(file_id, (holders.get(file_id) ?? 0) + 1);

  const end = offset + page.length;
  const nextOffset = page.length && end < total && end <= MAX_OFFSET ? end : null;
  const versioned = [...matches.shown.values()].filter(({newest}) => newest).length;
  const repeats = ranked.filter(({repeat}) => repeat).length;
  const none = total || extra.length || noAgency(query) ? [] : !hits.found.size ? ifNone
    : [note("filters_none_matched", "The keywords match attachments, but the other filters leave out every opportunity that has them. Change or remove a filter rather than the keywords.")];
  const notes = [
    ...staleNotes(ref.fileDate, today),
    ...(nextOffset !== null ? [note("more_pages", `Showing ${offset + 1} through ${end} of ${total}; call again with offset=${end} for more.`)] : []),
    ...(!page.length && total ? [note("offset_past_end", `offset ${offset} is past the last of ${total} matches.`)] : []),
    ...keywordNotes, ...query.notes, ...extra, ...none,
    ...(repeats ? [note("attachments_shared", `${plural(repeats, "opportunity matches only through a file that is also attached to one", "opportunities match only through files that are also attached to ones")} ranked higher, such as a standard form; ${repeats === 1 ? "it comes" : "they come"} last.`)] : []),
    ...versionNotes(versioned),
    TEXT_ONLY,
  ];
  return {
    total_matches: total, returned: page.length, offset, next_offset: nextOffset, attachments_read_at: hits.run.readAt, data_as_of: ref.fileDate,
    results: page.flatMap((found): Py[] => {
      const grant = grants.find(({row}) => row.id === found.id);
      const shown = matches.shown.get(found.id)!;
      if (!grant) return [];
      return [{
        ...attachedTo(grant, shown, found.files.length, ref, today),
        attachments: shownFiles(shown, matches.words, holders),
        ...(shown.others.length ? {other_matching_positions: shown.others} : {}),
      }];
    }),
    notes,
  };
}

// ---------- summarize_grants ----------

interface Grouping {
  /** The column of the filtered grants to group by, or the side table that lists the values. */
  value: string;
  side?: string;
  kind?: string;
  what: string;
}

const GROUPS: Record<string, Grouping> = {
  // By code; summarizeGrants puts the codes together.
  agency: {value: "g.agency_code", what: "agency"},
  sub_agency: {value: "g.agency_code", what: "agency"},
  funding_instrument: {side: "grant_instrument", value: "s.code", kind: "instrument", what: "funding instrument"},
  eligibility: {side: "grant_eligibility", value: "s.code", kind: "eligibility", what: "applicant type"},
  category: {side: "grant_category", value: "s.code", kind: "category", what: "funding category"},
  status: {value: STATUS_CASE, what: "status"},
  posted_year: {value: "substr(g.post_date, 1, 4)", what: "posted date"},
  assistance_listing: {side: "grant_cfda", value: "s.number", what: "assistance listing"},
};

async function summarizeGrants(db: Database, raw: Record<string, unknown>): Promise<Py> {
  const args = validateArgs("summarize_grants", raw);
  const today = easternToday();
  const ref = await reference(db);
  const query = buildQuery(args, ref, today, (raw.statuses ?? null) === null);
  const where = whereSql(query);
  const group = GROUPS[args.group_by];
  // "+" keeps the planner on the filters' indexes rather than walking the grouped column's; with no filter that walk is the fast way.
  const value = group.side || !where.sql ? group.value : `+(${group.value})`;
  const own = group.value === STATUS_CASE ? [today, today] : [];
  const extras = [...elsewhereCount(db, query), ...applicantCount(db, query), ...unpricedCount(db, query)];
  const [count, grouped, ...counted] = await db.batch([
    db.prepare(group.side
      ? `SELECT COUNT(*) AS n, COUNT(*) - COALESCE(SUM(EXISTS (SELECT 1 FROM ${group.side} x WHERE x.grant_id = g.id)), 0) AS blank FROM grants g${where.sql}`
      : `SELECT COUNT(*) AS n, 0 AS blank FROM grants g${where.sql}`).bind(...where.params),
    db.prepare(`SELECT ${value} AS value, COUNT(*) AS n FROM grants g${group.side ? ` CROSS JOIN ${group.side} s ON s.grant_id = g.id` : ""}${where.sql} GROUP BY 1`)
      .bind(...own, ...where.params),
    ...extras.map(extra => extra.statement),
  ]);
  const total = count.results[0].n as number;
  const counts = new Map(grouped.results.filter(row => row.value !== null).map(row => [row.value as string, row.n as number]));
  const offices = args.group_by === "sub_agency" ? byOffice(counts, ref.agencies) : null;
  const departments = args.group_by === "agency" ? byDepartment(counts, ref.agencies) : null;
  const whole = offices ?? departments;
  // Opportunities counted under the department they belong to and the one they are filed under.
  const twice = countedTwice(whole ?? []).reduce((sum, code) => sum + (counts.get(code) ?? 0), 0);
  const rows: {value: string; label: string; count: number; part_of?: string | null}[] = offices
    ? offices.map(({code, name, count, part_of}) => ({value: code, label: name, count, part_of}))
    : departments ? departments.map(({code, name, count}) => ({value: code, label: name, count}))
    : [...counts].map(([value, count]) => ({value, label: group.kind ? labelOf(ref, group.kind, value) : value, count}));
  // Years newest first; everything else largest first.
  const byYear = args.group_by === "posted_year";
  rows.sort((a, b) => (byYear ? 0 : b.count - a.count) || (byYear ? (a.value < b.value ? 1 : -1) : a.value < b.value ? -1 : 1));
  const shown = rows.slice(0, args.top);
  if (args.group_by === "assistance_listing") {
    const titles = await listingTitles(db, shown.map(row => row.value));
    for (const row of shown) row.label = titles.get(row.value) ?? row.label;
  }
  const blank = (count.results[0].blank as number) + (grouped.results.find(row => row.value === null)?.n ?? 0);
  let other = rows.slice(args.top).reduce((sum, row) => sum + row.count, 0);
  if (whole) {
    // These groups overlap, so what none of the shown ones holds is counted by code.
    const values = new Set(shown.map(row => row.value));
    const covered = new Set(whole.filter(group => values.has(group.code)).flatMap(group => group.codes));
    other = [...counts].reduce((sum, [code, n]) => sum + (covered.has(code) ? 0 : n), 0);
  }
  const extra = extraNotes(extras, counted);
  const notes = [...query.notes, ...extra, ...await noneNotes(db, query, total, extra)];
  if (rows.length > shown.length) {
    notes.unshift(note("more_groups", `Showing ${shown.length} of ${rows.length} groups; other_count is ${whole ? "how many opportunities are in none of them" : "the total of the rest"}. Raise top (up to 100) or narrow the filters to see more.`));
  }
  if (blank > 0) notes.unshift(note("in_no_group", `${blank} matching ${blank === 1 ? "opportunity gives" : "opportunities give"} no ${group.what} and ${blank === 1 ? "is" : "are"} in no group.`));
  if (group.side) notes.unshift(note("counted_under_each", "An opportunity that lists several values is counted under each, so the counts can add up to more than total_matches."));
  if (args.group_by === "agency") notes.unshift(note("whole_departments", "Each group is a whole department or independent agency, with every office under it. "
    + (twice ? `${plural(twice, "Department of Education opportunity that Grants.gov files under another department is", "Department of Education opportunities that Grants.gov files under other departments are")} counted in both groups; no other is in two.` : "No opportunity is in two groups.")));
  if (offices) {
    notes.unshift(note("groups_overlap", `Each count includes the offices under that agency${query.agency?.unfiled.length ? "" : ", and is what search_grants finds for its code with the same filters"}. `
      + "Groups overlap: an opportunity is also counted in the group named in part_of, so don't add the counts together; total_matches is the total."
      + (twice ? " The Department of Education's count includes its opportunities that Grants.gov files under other departments." : "")));
  }
  notes.unshift(...staleNotes(ref.fileDate, today));
  return {
    total_matches: total, group_by: args.group_by, distinct_values: rows.length, groups: shown, other_count: other, data_as_of: ref.fileDate, notes,
  };
}

// ---------- get_data_status ----------

async function getDataStatus(db: Database, raw: Record<string, unknown>, env: ToolEnv = {}): Promise<Py> {
  validateArgs("get_data_status", raw);
  const today = easternToday();
  const ref = await reference(db);
  const [statuses, posted] = await db.batch([
    db.prepare(`SELECT ${STATUS_CASE} AS status, COUNT(*) AS n FROM grants g GROUP BY 1`).bind(today, today),
    db.prepare("SELECT (SELECT MIN(post_date) FROM grants) AS first, (SELECT MAX(post_date) FROM grants) AS last"),
  ]);
  const counts = Object.fromEntries(statuses.results.map(row => [row.status, row.n as number]));
  const {first, last} = posted.results[0];
  const [warning] = staleNotes(ref.fileDate, today);
  const attached = await attachmentStatus(env);
  if (attached.failed) env.ATTACHMENTS_FAILED?.();
  return {
    ...(warning ? {warning} : {}),
    file_date: ref.fileDate,
    loaded_at: ref.loadedAt,
    total_opportunities: statuses.results.reduce((sum, row) => sum + row.n, 0),
    totals_by_status: Object.fromEntries(STATUSES.map(status => [status, counts[status] ?? 0])),
    status_date: today,
    first_posting_year: first === null ? null : Number(first.slice(0, 4)),
    latest_posted_date: last,
    attachments: attached.status,
    source: "Grants.gov's public daily file of all opportunity records (https://www.grants.gov/xml-extract), and its attachments. This product uses the Grants.gov API but is not endorsed or certified by the U.S. Department of Health and Human Services.",
    limitations: [
      "Opportunity records and the text of attachments only: no application packages and no award results.",
      "Attachments are read for open and forecasted opportunities, on a schedule, so one added since last_read_at may not be here yet. Some have no text that can be read; get_grant says which and why.",
      "The file comes out once a day, so changes made on Grants.gov since file_date may not be here yet. Check the opportunity's Grants.gov page before relying on a date.",
      "Statuses are worked out from each record's dates and today's date in US Eastern time, and can differ by a few records from Grants.gov's own counts.",
      "Award amounts are shown as agencies entered them, and 0 usually means no amount was stated. An award_ceiling of null means none is stated: agencies leave it blank, or enter $0 or a placeholder such as $1 or $999,999,999. An award_floor of $1 with no ceiling stated is null too.",
      "The file has separate contact name and phone fields for forecasts only. For posted, closed and archived opportunities, see the contact text or the opportunity's Grants.gov page.",
      "The file limits the length of titles, descriptions and other long texts, and cuts off the rest. The full text is on the opportunity's Grants.gov page.",
      "search_grants and summarize_grants do not match keywords against attachments; search_attachments does, for open and forecasted opportunities. Grants.gov's own search reads attachments of all opportunities.",
      "Forecasts carry estimated dates and amounts that agencies change.",
      "Applications are submitted on Grants.gov.",
    ],
    data_as_of: ref.fileDate,
  };
}

export const HANDLERS: Record<string, (db: Database, args: Record<string, unknown>, env: ToolEnv) => Promise<Py>> = {
  get_data_status: getDataStatus,
  get_grant: getGrant,
  search_attachments: searchAttachments,
  search_grants: searchGrants,
  summarize_grants: summarizeGrants,
};
