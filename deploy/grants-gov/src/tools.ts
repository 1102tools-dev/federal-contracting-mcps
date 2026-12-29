// The four Grants.gov tools, answered from the SQLite database that
// scripts/load_grants_gov.py builds from Grants.gov's public daily file
// (schema.sql). A grant's status is not stored: it is worked out on every call
// from today's date in US Eastern time.
import CONTRACT from "../tools-contract.json" with {type: "json"};
import {matchAgencies, type Agency} from "./agencies.ts";
import {DataMissing, ToolError, quoted, validateArgs} from "./args.ts";
import {keywordQuery} from "./keywords.ts";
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

/** The reviewed tool definitions, unchanged. */
export const TOOLS = CONTRACT;

const MAX_OFFSET = 5000;
const MAX_NUMBER_MATCHES = 50;
const OPEN = ["posted", "forecasted"];
const STATUSES = ["posted", "forecasted", "closed", "archived"];
const INSTRUMENTS: Record<string, string> = {grant: "G", cooperative_agreement: "CA", procurement_contract: "PC", other: "O"};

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

function dateArg(value: string | null, field: string): string | null {
  if (value === null) return null;
  const text = value.trim();
  if (!/^\d{4}-\d{2}-\d{2}$/.test(text)) throw new ToolError(`${field} must use YYYY-MM-DD format, e.g. 2026-04-16 (got ${quoted(value)}).`);
  const parsed = new Date(`${text}T00:00:00Z`);
  if (Number.isNaN(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== text) {
    throw new ToolError(`${field}=${quoted(value)} isn't a real calendar date. Check the month and day (YYYY-MM-DD).`);
  }
  return text;
}

function dateRange(args: Row, from: string, to: string): [string | null, string | null] {
  const range: [string | null, string | null] = [dateArg(args[from], from), dateArg(args[to], to)];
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

/** Codes for a list of codes or names, or an error listing the valid ones. */
function codesFor(ref: Reference, kind: string, field: string, what: string, values: string[]): string[] {
  const labels = [...(ref.labels.get(kind) ?? [])].sort(([a], [b]) => (a < b ? -1 : 1));
  const plain = (text: string) => text.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, " ").trim();
  return [...new Set(values.map(value => {
    const text = value.trim();
    // A one-digit code is the two-digit one without its zero ("6" for "06").
    const code = /^\d$/.test(text) ? `0${text}` : text.toUpperCase();
    const found = labels.find(([known]) => known === code) ?? labels.find(([, label]) => plain(text) !== ""
      && [label, label.replace(/ \([^()]*(?:\([^()]*\)[^()]*)*\)$/, "")].some(name => plain(name) === plain(text)));
    if (!found) {
      throw new ToolError(`${field}: ${quoted(value)} is not a known ${what}. Use one of these codes or names: `
        + `${labels.map(([known, label]) => `${known} (${label})`).join("; ")}.`);
    }
    return found[0];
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

interface Query {
  match: string | null;
  conditions: Condition[];
  statuses: string[];
  notes: string[];
}

function buildQuery(args: Row, ref: Reference, today: string, defaultStatuses: boolean): Query {
  const notes: string[] = [];
  const conditions: Condition[] = [];
  const where = (sql: string, ...params: unknown[]) => conditions.push({sql, params});
  const listed = (table: string, codes: string[]) =>
    where(`g.id IN (SELECT grant_id FROM ${table} WHERE code IN (${codes.map(() => "?").join(", ")}))`, ...codes);

  let match: string | null = null;
  if (args.keywords !== null && args.keywords.trim() !== "") {
    const parsed = keywordQuery(args.keywords, ref.stemmed);
    match = parsed.match;
    notes.push(...parsed.notes);
  }
  const statuses: string[] = args.statuses;
  const status = statusSql(statuses, today);
  if (status) conditions.push(status);

  if (args.agency !== null && args.agency.trim() !== "") {
    const matched = matchAgencies(args.agency, ref.agencies);
    where("g.agency_code IN (SELECT value FROM json_each(?))", JSON.stringify(matched.codes));
    if (!matched.codes.length) {
      const top = [...(ref.labels.get("top_agency")?.keys() ?? [])].sort();
      notes.push(`No agency name or code matched ${quoted(args.agency)}. Try a department name, a sub-agency name or a code such as HHS-NIH11.`
        + (top.length ? ` Top-level codes: ${top.join(", ")}.` : ""));
    } else {
      const shown = matched.named.slice(0, 5).map(agency => `${agency.name ?? agency.code}${agency.topName && agency.topName !== agency.name ? `, ${agency.topName}` : ""} (${agency.code})`).join("; ");
      notes.push(`agency ${quoted(args.agency)} matched ${shown}${matched.named.length > 5 ? `; and ${matched.named.length - 5} more` : ""}`
        + `${matched.codes.length > matched.named.length ? ", with the offices under them" : ""}.`);
    }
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
  if (args.funding_instruments) listed("grant_instrument", args.funding_instruments.map((name: string) => INSTRUMENTS[name]));
  if (args.eligibility) {
    const codes = codesFor(ref, "eligibility", "eligibility", "applicant type", args.eligibility);
    listed("grant_eligibility", codes);
    if (!codes.includes("99") && ref.labels.get("eligibility")?.has("99")) {
      notes.push('Unrestricted opportunities, open to any type of applicant, are filed under code 99 and are not included here unless they also list a type asked for; add "99" to eligibility to include them.');
    }
  }
  if (args.categories) listed("grant_category", codesFor(ref, "category", "categories", "funding category", args.categories));

  const [postedFrom, postedTo] = dateRange(args, "posted_from", "posted_to");
  if (postedFrom) where("g.post_date >= ?", postedFrom);
  if (postedTo) where("g.post_date <= ?", postedTo);
  const [closingFrom, closingTo] = dateRange(args, "closing_from", "closing_to");
  if (closingFrom) where("g.close_date >= ?", closingFrom);
  if (closingTo) where("g.close_date <= ?", closingTo);
  if (closingFrom || closingTo) {
    notes.push(`closing_from and closing_to leave out opportunities with no close date${statuses.includes("forecasted") ? ", including forecasts, which have only an estimated one" : ""}.`);
  }
  if (args.min_award_ceiling !== null) {
    where("g.award_ceiling >= ?", args.min_award_ceiling);
    if (args.min_award_ceiling > 0) notes.push("min_award_ceiling leaves out opportunities whose award ceiling is blank or 0.");
  }
  if (args.cost_sharing !== null) where("g.cost_sharing = ?", args.cost_sharing ? 1 : 0);
  if (defaultStatuses) notes.push('Only open (posted) and forecasted opportunities are included; set statuses to include "closed" or "archived" ones.');
  return {match, conditions, statuses, notes};
}

/** "WHERE ..." and its values, keywords included as a condition on g.id. */
function whereSql(query: Query): Condition {
  const all = [...query.conditions];
  if (query.match !== null) all.push({sql: "g.id IN (SELECT rowid FROM grants_fts WHERE grants_fts MATCH ?)", params: [query.match]});
  return {sql: all.length ? ` WHERE ${all.map(c => c.sql).join(" AND ")}` : "", params: all.flatMap(c => c.params)};
}

// ---------- one opportunity's fields ----------

const SUMMARY_COLUMNS = "g.id, g.number, g.title, g.record_type, g.agency_code, g.agency_name, g.top_agency_code, g.top_agency_name, "
  + "g.post_date, g.close_date, g.archive_date, g.last_updated, g.close_date_explanation, g.est_post_date, g.est_close_date, "
  + "g.award_ceiling, g.award_floor, g.total_funding, g.expected_awards";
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

function summary({row, lists}: {row: Row; lists: Record<string, string[]>}, ref: Reference, today: string): Record<string, Py> {
  const status = statusOf(row, today);
  const notes: string[] = [];
  if (row.record_type === "forecast") {
    notes.push(`This is a forecast, not an open opportunity. Estimated posting date: ${row.est_post_date ?? "not given"}. Estimated close date: ${row.est_close_date ?? "not given"}.`);
  } else if (row.close_date === null) {
    notes.push(`No close date is given.${row.close_date_explanation ? ` The posting says: ${cut(row.close_date_explanation, 300)}` : ""}`);
  }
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
    archive_date: row.archive_date,
    last_updated: row.last_updated,
    funding_instruments: lists.instrument.map(code => labelOf(ref, "instrument", code)),
    categories: lists.category.map(code => labelOf(ref, "category", code)),
    eligibility: lists.eligibility.map(code => labelOf(ref, "eligibility", code)),
    assistance_listings: lists.cfda,
    award_ceiling: row.award_ceiling,
    award_floor: row.award_floor,
    total_program_funding: row.total_funding,
    expected_awards: row.expected_awards,
    link: `https://www.grants.gov/search-results-detail/${row.id}`,
    notes,
  };
}

// ---------- search_grants ----------

/** ORDER BY for each sort; relevance needs the keyword index in FROM. */
function orderSql(sort: string, today: string): Condition {
  switch (sort) {
    // Title, description, number, agency name, assistance listing.
    case "relevance": return {sql: "bm25(grants_fts, 10.0, 1.0, 5.0, 3.0, 3.0), g.id DESC", params: []};
    case "newest": return {sql: "g.post_date DESC, g.id DESC", params: []};
    case "largest_award": return {sql: "g.award_ceiling DESC, g.total_funding DESC, g.id DESC", params: []};
    // Upcoming dates first, then those with none (forecasts by their estimate), then past dates, latest first.
    default: return {
      sql: "CASE WHEN g.close_date >= ? THEN 0 WHEN g.close_date IS NULL THEN 1 ELSE 2 END, "
        + "CASE WHEN g.close_date >= ? THEN g.close_date END, CASE WHEN g.close_date IS NULL THEN COALESCE(g.est_close_date, '9999') END, g.close_date DESC, g.id DESC",
      params: [today, today],
    };
  }
}

async function searchGrants(db: Database, raw: Record<string, unknown>): Promise<Py> {
  const args = validateArgs("search_grants", raw);
  const today = easternToday();
  const ref = await reference(db);
  const query = buildQuery(args, ref, today, (raw.statuses ?? null) === null);
  const {limit, offset} = args;
  const sort: string = args.sort ?? (query.match !== null ? "relevance" : query.statuses.every(s => OPEN.includes(s)) ? "closing_soonest" : "newest");
  if (sort === "relevance" && query.match === null) throw new ToolError('sort "relevance" needs keywords. Add keywords, or use newest, closing_soonest or largest_award.');

  const where = whereSql(query);
  const order = orderSql(sort, today);
  const page = sort === "relevance"
    ? db.prepare(`SELECT g.id FROM grants_fts JOIN grants g ON g.id = grants_fts.rowid WHERE ${["grants_fts MATCH ?", ...query.conditions.map(c => c.sql)].join(" AND ")} ORDER BY ${order.sql} LIMIT ? OFFSET ?`)
      .bind(query.match, ...query.conditions.flatMap(c => c.params), limit, offset)
    : db.prepare(`SELECT g.id FROM grants g${where.sql} ORDER BY ${order.sql} LIMIT ? OFFSET ?`).bind(...where.params, ...order.params, limit, offset);
  const [count, ids] = await db.batch([db.prepare(`SELECT COUNT(*) AS n FROM grants g${where.sql}`).bind(...where.params), page]);
  const total = count.results[0].n as number;
  const found = await readGrants(db, ids.results.map(row => row.id), SUMMARY_COLUMNS);

  const notes = query.notes;
  const end = offset + found.length;
  const more = found.length > 0 && end < total;
  const nextOffset = more && end <= MAX_OFFSET ? end : null;
  if (nextOffset !== null) notes.unshift(`Showing ${offset + 1} through ${end} of ${total}; call again with offset=${end} for more.`);
  else if (more) notes.unshift(`Showing ${offset + 1} through ${end} of ${total}. Paging stops at offset ${MAX_OFFSET}; narrow the filters to see the rest.`);
  else if (!found.length && total > 0) notes.unshift(`offset ${offset} is past the last of ${total} matches.`);
  return {
    total_matches: total, returned: found.length, offset, next_offset: nextOffset, sort, data_as_of: ref.fileDate,
    results: found.map(grant => summary(grant, ref, today)), notes,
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

async function getGrant(db: Database, raw: Record<string, unknown>): Promise<Py> {
  const args = validateArgs("get_grant", raw);
  const number = args.opportunity_number?.trim() || null;
  if (args.opportunity_id !== null && number !== null) throw new ToolError("Pass opportunity_id or opportunity_number, not both.");
  if (args.opportunity_id === null && number === null) throw new ToolError("opportunity_id or opportunity_number is required.");
  const today = easternToday();
  const ref = await reference(db);
  const ids: number[] = number === null ? [args.opportunity_id] : await idsForNumber(db, number);
  if (ids.length > 1) {
    const found = await readGrants(db, ids.slice(0, MAX_NUMBER_MATCHES), SUMMARY_COLUMNS);
    const notes = [`${ids.length} records have this opportunity number. Call get_grant again with one record's opportunity_id.`];
    if (ids.length > found.length) notes.push(`Only the newest ${found.length} are listed.`);
    return {total_matches: ids.length, returned: found.length, data_as_of: ref.fileDate, results: found.map(grant => summary(grant, ref, today)), notes};
  }
  const [grant] = await readGrants(db, ids, "g.*");
  if (!grant) {
    const asked = number === null ? `ID ${args.opportunity_id}` : `number ${quoted(number)}`;
    throw new ToolError(`No opportunity with ${asked} is in Grants.gov's public daily file of ${ref.fileDate}. Check it against search_grants results.`);
  }
  const {row} = grant;
  const {notes, ...fields} = summary(grant, ref, today);
  if (row.opportunity_category_explanation) (notes as string[]).push(`Opportunity category explanation: ${row.opportunity_category_explanation}`);
  return {
    ...fields,
    description: row.description,
    eligibility_text: row.eligibility_text,
    category_explanation: row.category_explanation,
    close_date_explanation: row.close_date_explanation,
    cost_sharing: row.cost_sharing === null ? null : row.cost_sharing === 1,
    version: row.version,
    opportunity_category: row.opportunity_category === null ? null : labelOf(ref, "opportunity_category", row.opportunity_category),
    contact: {text: row.contact_text, email: row.contact_email, email_label: row.contact_email_label, name: row.contact_name, phone: row.contact_phone},
    more_information: {url: row.more_info_url, text: row.more_info_text},
    ...(row.record_type === "forecast" ? {forecast: {
      fiscal_year: row.fiscal_year,
      estimated_post_date: row.est_post_date,
      estimated_close_date: row.est_close_date,
      estimated_close_date_explanation: row.est_close_date_explanation,
      estimated_award_date: row.est_award_date,
      estimated_project_start_date: row.est_project_start_date,
    }} : {}),
    data_as_of: ref.fileDate,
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
  agency: {value: "g.top_agency_code", kind: "top_agency", what: "agency"},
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
  const [count, grouped] = await db.batch([
    db.prepare(group.side
      ? `SELECT COUNT(*) AS n, COUNT(*) - COALESCE(SUM(EXISTS (SELECT 1 FROM ${group.side} x WHERE x.grant_id = g.id)), 0) AS blank FROM grants g${where.sql}`
      : `SELECT COUNT(*) AS n, 0 AS blank FROM grants g${where.sql}`).bind(...where.params),
    db.prepare(`SELECT ${value} AS value, COUNT(*) AS n FROM grants g${group.side ? ` CROSS JOIN ${group.side} s ON s.grant_id = g.id` : ""}${where.sql} GROUP BY 1`)
      .bind(...own, ...where.params),
  ]);
  const names = args.group_by === "sub_agency" ? new Map(ref.agencies.map(agency => [agency.code, agency.name])) : null;
  // Years newest first; everything else largest first.
  const byYear = args.group_by === "posted_year";
  const rows = [...grouped.results].filter(row => row.value !== null).sort((a, b) =>
    (byYear ? 0 : b.n - a.n) || (byYear ? (a.value < b.value ? 1 : -1) : a.value < b.value ? -1 : 1));
  const shown = rows.slice(0, args.top);
  const other = rows.slice(args.top).reduce((sum, row) => sum + row.n, 0);
  const blank = (count.results[0].blank as number) + (grouped.results.find(row => row.value === null)?.n ?? 0);
  const notes = query.notes;
  if (rows.length > shown.length) notes.unshift(`Showing ${shown.length} of ${rows.length} groups; other_count is the total of the rest. Raise top (up to 100) or narrow the filters to see more.`);
  if (blank > 0) notes.unshift(`${blank} matching ${blank === 1 ? "opportunity gives" : "opportunities give"} no ${group.what} and ${blank === 1 ? "is" : "are"} in no group.`);
  if (group.side) notes.unshift("An opportunity that lists several values is counted under each, so the counts can add up to more than total_matches.");
  return {
    total_matches: count.results[0].n, group_by: args.group_by, distinct_values: rows.length,
    groups: shown.map(row => ({
      value: row.value, label: names ? names.get(row.value) ?? row.value : group.kind ? labelOf(ref, group.kind, row.value) : row.value, count: row.n,
    })),
    other_count: other, data_as_of: ref.fileDate, notes,
  };
}

// ---------- get_data_status ----------

async function getDataStatus(db: Database, raw: Record<string, unknown>): Promise<Py> {
  validateArgs("get_data_status", raw);
  const today = easternToday();
  const ref = await reference(db);
  const [statuses, posted] = await db.batch([
    db.prepare(`SELECT ${STATUS_CASE} AS status, COUNT(*) AS n FROM grants g GROUP BY 1`).bind(today, today),
    db.prepare("SELECT (SELECT MIN(post_date) FROM grants) AS first, (SELECT MAX(post_date) FROM grants) AS last"),
  ]);
  const counts = Object.fromEntries(statuses.results.map(row => [row.status, row.n as number]));
  const {first, last} = posted.results[0];
  return {
    file_date: ref.fileDate,
    loaded_at: ref.loadedAt,
    total_opportunities: statuses.results.reduce((sum, row) => sum + row.n, 0),
    totals_by_status: Object.fromEntries(STATUSES.map(status => [status, counts[status] ?? 0])),
    status_date: today,
    first_posting_year: first === null ? null : Number(first.slice(0, 4)),
    latest_posted_date: last,
    source: "Grants.gov's public daily file of all opportunity records (https://www.grants.gov/xml-extract)",
    limitations: [
      "Opportunity records only: no attachments, no application packages and no award results.",
      "The file comes out once a day, so a change made on Grants.gov today may not be here yet. Check the opportunity's Grants.gov page before relying on a date.",
      "Statuses are worked out from each record's dates and today's date in US Eastern time, and can differ by a few records from Grants.gov's own counts.",
      "Award amounts are shown as agencies entered them; 0 usually means no amount was stated.",
      "Forecasts carry estimated dates and amounts that agencies change.",
      "Applications are submitted on Grants.gov.",
    ],
    data_as_of: ref.fileDate,
  };
}

export const HANDLERS: Record<string, (db: Database, args: Record<string, unknown>) => Promise<Py>> = {
  get_data_status: getDataStatus,
  get_grant: getGrant,
  search_grants: searchGrants,
  summarize_grants: summarizeGrants,
};
